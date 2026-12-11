"""Human-curated social media workbench & safe projection (REQ-251 P0-E2).

100% Python stdlib, 0 crawlers, 0 audio/video files, 0 tracking query params.
- `export_social_workbench_csv`: idempotent CSV export from `person_registry`,
  excluding `CHRONICLER` and unverified minors, preserving human-filled rows.
- `clean_social_url_and_share_text`: strips Douyin/Xiaohongshu share-text prose
  and tracking parameters (`xsec_token`, `share_id`, `utm_*`, `sec_uid`, etc.).
- `bind_social_account` & `apply_social_workbench_csv`: enforces
  `FAN_REPOST_WARNING`, `IMPERSONATOR` hard block, and `WITHDRAWN` takedown.
- `validate_social_post` & `project_social_for_person`: enforces 5 career topic
  categories, `SELF_STATEMENT` vs `CLUB_OFFICIAL_ANNOUNCEMENT` epistemic boundary,
  and `DERIVED_TRANSCRIPT` quarantine when `transcript_human_confirmed` is False.
"""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .common import atomic
from .person_registry import classify_person_category

WORKBENCH_SCHEMA = "cba-kb.social-workbench.v1"
SOCIAL_PROFILES_SCHEMA = "cba-kb.social-profiles.v1"
SOCIAL_POST_SCHEMA = "cba-kb.social-post.v1"

WORKBENCH_CSV_COLUMNS: tuple[str, ...] = (
    "person_uid",
    "canonical_name",
    "club",
    "entity_role",
    "platform",
    "account_handle_or_id",
    "clean_profile_url",
    "raw_input_or_share_text",
    "verification_badge",
    "account_status",
    "operator_type",
    "content_focus_summary",
    "notes",
)

VALID_PLATFORMS = frozenset({"DOUYIN", "XIAOHONGSHU", "WEIBO"})
VALID_ACCOUNT_STATUSES = frozenset({
    "HUMAN_VERIFIED",
    "CANDIDATE_UNVERIFIED",
    "CANDIDATE_PENDING_HUMAN_CHECK",
    "IMPERSONATOR",
    "WITHDRAWN",
    "NONE",
})
VALID_OPERATOR_TYPES = frozenset({
    "CLUB_OFFICIAL_BLUE_V",
    "ATHLETE_SELF",
    "COACH_SELF",
    "FAN_REPOST_WARNING",
    "MEDIA_OUTLET",
})
VALID_TOPIC_CATEGORIES = frozenset({
    "INJURY_RECOVERY",
    "TRAINING_MATCH",
    "SIGNING_DEPARTURE_NOTE",
    "TEAMMATE_COACH_INTERACTION",
    "EARLY_CAREER_MEMORY",
})
TOPIC_CATEGORY_LABELS_ZH: Dict[str, str] = {
    "INJURY_RECOVERY": "伤病康复",
    "TRAINING_MATCH": "特训比赛",
    "SIGNING_DEPARTURE_NOTE": "签约离队感言",
    "TEAMMATE_COACH_INTERACTION": "队友教练互动",
    "EARLY_CAREER_MEMORY": "早年履历",
}
VALID_EPISTEMIC_SOURCE_KINDS = frozenset({
    "CLUB_OFFICIAL_ANNOUNCEMENT",
    "FIRST_PARTY_POST_SPAN",
    "SELF_STATEMENT",
    "DERIVED_TRANSCRIPT",
})
FORBIDDEN_MEDIA_EXTENSIONS = frozenset({
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".mp3", ".wav", ".m4a", ".aac",
})
_TRACKING_PARAM_EXACT = frozenset({
    "xsec_token",
    "xsec_source",
    "share_id",
    "sec_uid",
    "u_code",
    "did",
    "iid",
    "app",
    "source",
    "share_from",
    "timestamp",
    "xhsshare",
    "apptime",
})
_FAN_REPOST_KEYWORDS = ("粉丝", "后援会", "搬运", "剪辑", "球迷")
_PRIVATE_LIFE_KEYWORDS = ("家庭住址", "私宅", "身份证", "手机号", "父母住址", "配偶隐私")
_URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\"'，。；：！？（）【】]+")


class SocialWorkbenchError(ValueError):
    """Raised when a social account or post violates safety, media, or schema rules."""


def reject_forbidden_media_path(path_or_url: Any) -> None:
    """Hard-block any audio/video file extension from entering KB or cloud bundles."""
    if not isinstance(path_or_url, str):
        return
    clean = urlsplit(path_or_url.strip()).path.lower() if "://" in path_or_url else path_or_url.strip().lower()
    for ext in FORBIDDEN_MEDIA_EXTENSIONS:
        if clean.endswith(ext):
            raise SocialWorkbenchError(f"FORBIDDEN_AUDIO_VIDEO_ASSET:{ext}")


def clean_social_url_and_share_text(raw_input: str) -> str:
    """Extract URL from Douyin/Xiaohongshu share text and strip all tracking params."""
    if not isinstance(raw_input, str) or not raw_input.strip():
        return ""
    text = raw_input.strip()
    m = _URL_EXTRACT_RE.search(text)
    url = m.group(0) if m else text
    reject_forbidden_media_path(url)
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAM_EXACT
    ]
    clean_query = urlencode(kept_params)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc
    path = parsed.path
    host = (parsed.hostname or "").lower()
    if host in ("m.douyin.com", "iesdouyin.com", "www.iesdouyin.com"):
        m_share = re.fullmatch(r"/share/(user|video|note)/([^/]+)/?", path)
        if m_share:
            netloc = "www.douyin.com"
            path = f"/{m_share.group(1)}/{m_share.group(2)}"
    return urlunsplit((scheme, netloc, path, clean_query, ""))


def detect_fan_repost_warning(handle_or_id: str, summary: str = "") -> bool:
    """Return True if account name or summary suggests a fan/repost account."""
    combined = f"{handle_or_id or ''} {summary or ''}"
    return any(kw in combined for kw in _FAN_REPOST_KEYWORDS)


def export_social_workbench_csv(
    person_registry: Mapping[str, Any],
    output_path: Path | str,
    *,
    reference_year: int = 2026,
) -> Dict[str, Any]:
    """Idempotently export pre-filled social workbench CSV excluding CHRONICLER & minors."""
    out = Path(output_path)
    existing_by_key: Dict[tuple[str, str], Dict[str, str]] = {}
    if out.is_file():
        with out.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                uid = str(row.get("person_uid") or "").strip()
                plat = str(row.get("platform") or "").strip().upper()
                if uid:
                    existing_by_key[(uid, plat)] = {col: str(row.get(col) or "") for col in WORKBENCH_CSV_COLUMNS}

    rows: List[Dict[str, str]] = []
    exported_uids: List[str] = []
    for p in person_registry.get("persons") or ():
        if not isinstance(p, Mapping):
            continue
        if classify_person_category(p) == "CHRONICLER":
            continue
        birth_year = p.get("birth_year")
        if isinstance(birth_year, int) and not isinstance(birth_year, bool):
            if (reference_year - birth_year) < 18:
                continue
        uid = str(p.get("person_uid") or "").strip()
        if not uid:
            continue
        cname = str(p.get("canonical_name") or "").strip()
        club = str(p.get("current_club") or p.get("primary_club") or "").strip()
        role = str(p.get("primary_role") or "PLAYER").strip()

        # Preserve any existing human-filled rows for this person
        matched_existing = [v for (k_uid, _), v in existing_by_key.items() if k_uid == uid]
        if matched_existing:
            rows.extend(matched_existing)
        else:
            rows.append({
                "person_uid": uid,
                "canonical_name": cname,
                "club": club,
                "entity_role": role,
                "platform": "",
                "account_handle_or_id": "",
                "clean_profile_url": "",
                "raw_input_or_share_text": "",
                "verification_badge": "",
                "account_status": "NONE",
                "operator_type": "",
                "content_focus_summary": "",
                "notes": "",
            })
        exported_uids.append(uid)

    out.parent.mkdir(parents=True, exist_ok=True)
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(WORKBENCH_CSV_COLUMNS), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    atomic(out, buf.getvalue().encode("utf-8"))
    return {
        "schema": WORKBENCH_SCHEMA,
        "output_path": str(out),
        "exported_count": len(exported_uids),
        "row_count": len(rows),
    }


def bind_social_account(
    *,
    person_uid: str,
    canonical_name: str,
    platform: str,
    account_handle_or_id: str,
    raw_input_or_share_text: str,
    operator_type: str = "ATHLETE_SELF",
    account_status: str = "HUMAN_VERIFIED",
    verification_badge: str = "",
    content_focus_summary: str = "",
    club: str = "",
    notes: str = "",
) -> Dict[str, Any]:
    """Clean, validate, and bind a single social account with anti-impersonator & fan guards."""
    plat = str(platform or "").strip().upper()
    if plat not in VALID_PLATFORMS:
        raise SocialWorkbenchError(f"INVALID_SOCIAL_PLATFORM:{platform}")
    status = str(account_status or "").strip().upper()
    if status not in VALID_ACCOUNT_STATUSES:
        raise SocialWorkbenchError(f"INVALID_ACCOUNT_STATUS:{account_status}")
    if status == "IMPERSONATOR":
        raise SocialWorkbenchError("IMPERSONATOR_ACCOUNT_BLOCKED")
    op_type = str(operator_type or "").strip().upper()
    if op_type and op_type not in VALID_OPERATOR_TYPES:
        raise SocialWorkbenchError(f"INVALID_OPERATOR_TYPE:{operator_type}")

    clean_url = clean_social_url_and_share_text(raw_input_or_share_text)
    warning: Optional[str] = None
    if detect_fan_repost_warning(account_handle_or_id, content_focus_summary):
        warning = "FAN_REPOST_WARNING"
        if status == "HUMAN_VERIFIED":
            status = "CANDIDATE_UNVERIFIED"
        if op_type != "FAN_REPOST_WARNING":
            op_type = "FAN_REPOST_WARNING"

    return {
        "person_uid": str(person_uid).strip(),
        "canonical_name": str(canonical_name).strip(),
        "club": str(club).strip(),
        "platform": plat,
        "account_handle_or_id": str(account_handle_or_id).strip(),
        "clean_profile_url": clean_url,
        "verification_badge": str(verification_badge).strip(),
        "account_status": status,
        "operator_type": op_type or "ATHLETE_SELF",
        "content_focus_summary": str(content_focus_summary).strip(),
        "notes": str(notes).strip(),
        "warning": warning,
    }


def apply_social_workbench_csv(
    csv_path: Path | str,
    *,
    output_path: Optional[Path | str] = None,
    reject_synthetic_stubs: bool = False,
) -> Dict[str, Any]:
    """Apply human-curated workbench CSV into sanitized `social_profiles.json`."""
    p = Path(csv_path)
    if not p.is_file():
        raise SocialWorkbenchError(f"WORKBENCH_CSV_NOT_FOUND:{p.name}")

    profiles: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    skipped_withdrawn = 0

    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            status = str(row.get("account_status") or "NONE").strip().upper()
            if status in ("NONE", ""):
                continue
            if status == "WITHDRAWN":
                skipped_withdrawn += 1
                continue
            if status == "IMPERSONATOR":
                raise SocialWorkbenchError(
                    f"IMPERSONATOR_ACCOUNT_BLOCKED:{row.get('person_uid')}"
                )
            plat = str(row.get("platform") or "").strip().upper()
            if not plat:
                continue
            raw_in = str(row.get("raw_input_or_share_text") or row.get("clean_profile_url") or "").strip()
            bound = bind_social_account(
                person_uid=str(row.get("person_uid") or "").strip(),
                canonical_name=str(row.get("canonical_name") or "").strip(),
                platform=plat,
                account_handle_or_id=str(row.get("account_handle_or_id") or "").strip(),
                raw_input_or_share_text=raw_in,
                operator_type=str(row.get("operator_type") or "ATHLETE_SELF").strip(),
                account_status=status,
                verification_badge=str(row.get("verification_badge") or "").strip(),
                content_focus_summary=str(row.get("content_focus_summary") or "").strip(),
                club=str(row.get("club") or "").strip(),
                notes=str(row.get("notes") or "").strip(),
            )
            if bound.get("warning"):
                warnings.append({
                    "person_uid": bound["person_uid"],
                    "warning": bound["warning"],
                    "account_handle_or_id": bound["account_handle_or_id"],
                })
            profiles.append(bound)

    if reject_synthetic_stubs:
        from .stub_hygiene import assert_no_synthetic_stubs

        assert_no_synthetic_stubs(profiles, label="social_profiles")

    payload = {
        "schema": SOCIAL_PROFILES_SCHEMA,
        "profiles": profiles,
        "warnings": warnings,
        "withdrawn_count": skipped_withdrawn,
    }
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic(out, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return payload


def validate_social_post(post: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate a `cba-kb.social-post.v1` record enforcing media, privacy, and epistemic rules."""
    if not isinstance(post, Mapping):
        raise SocialWorkbenchError("SOCIAL_POST_OBJECT_REQUIRED")
    schema = str(post.get("schema") or "").strip()
    if schema != SOCIAL_POST_SCHEMA:
        raise SocialWorkbenchError(f"INVALID_SOCIAL_POST_SCHEMA:{schema}")

    post_id = str(post.get("post_id") or "").strip()
    if not post_id:
        raise SocialWorkbenchError("POST_ID_REQUIRED")

    plat = str(post.get("platform") or "").strip().upper()
    if plat not in VALID_PLATFORMS:
        raise SocialWorkbenchError(f"INVALID_SOCIAL_PLATFORM:{plat}")

    raw_url = str(post.get("clean_post_url") or "").strip()
    reject_forbidden_media_path(raw_url)
    clean_url = clean_social_url_and_share_text(raw_url)
    if not clean_url:
        raise SocialWorkbenchError("VALID_CLEAN_POST_URL_REQUIRED")

    cat = str(post.get("topic_category") or "").strip().upper()
    if cat not in VALID_TOPIC_CATEGORIES:
        raise SocialWorkbenchError(f"INVALID_TOPIC_CATEGORY:{cat}")

    ep_kind = str(post.get("epistemic_source_kind") or "").strip().upper()
    if ep_kind not in VALID_EPISTEMIC_SOURCE_KINDS:
        raise SocialWorkbenchError(f"INVALID_EPISTEMIC_SOURCE_KIND:{ep_kind}")

    summary = str(post.get("summary_or_quote") or "").strip()
    if not summary:
        raise SocialWorkbenchError("SUMMARY_OR_QUOTE_REQUIRED")
    if any(kw in summary for kw in _PRIVATE_LIFE_KEYWORDS):
        raise SocialWorkbenchError("PRIVATE_LIFE_OR_ADDRESS_REJECTED")

    status = str(post.get("status") or "ACTIVE").strip().upper()
    if status not in ("ACTIVE", "WITHDRAWN"):
        raise SocialWorkbenchError(f"INVALID_POST_STATUS:{status}")

    confirmed = post.get("transcript_human_confirmed") is True
    return {
        "schema": SOCIAL_POST_SCHEMA,
        "post_id": post_id,
        "person_uid": str(post.get("person_uid") or "").strip() or None,
        "organization_id": str(post.get("organization_id") or "").strip() or None,
        "platform": plat,
        "clean_post_url": clean_url,
        "published_at": str(post.get("published_at") or "").strip(),
        "topic_category": cat,
        "topic_category_zh": TOPIC_CATEGORY_LABELS_ZH[cat],
        "epistemic_source_kind": ep_kind,
        "summary_or_quote": summary,
        "transcript_human_confirmed": confirmed,
        "status": status,
        "raw_sha256": str(post.get("raw_sha256") or "").strip().lower(),
    }


def _public_social_rights(row: Mapping[str, Any]) -> bool:
    if "rights" in row:
        rights = row["rights"]
        if not isinstance(rights, Mapping) or rights.get("public_export_allowed") is not True:
            return False
    return row.get("visibility", "public_safe") == "public_safe"


def project_social_for_person(
    person_uid: str,
    *,
    profiles: Sequence[Mapping[str, Any]] = (),
    posts: Sequence[Mapping[str, Any]] = (),
    visibility: str = "public_safe",
) -> Dict[str, Any]:
    """Project verified social accounts and career posts for a person with epistemic & tier rules."""
    is_public = visibility == "public_safe"
    uid = str(person_uid or "").strip()

    accounts: List[Dict[str, Any]] = []
    for raw_acc in profiles or ():
        if not isinstance(raw_acc, Mapping):
            continue
        if str(raw_acc.get("person_uid") or "").strip() != uid:
            continue
        status = str(raw_acc.get("account_status") or "").strip().upper()
        if status in ("WITHDRAWN", "IMPERSONATOR", "NONE"):
            continue
        if is_public and (status != "HUMAN_VERIFIED" or not _public_social_rights(raw_acc)):
            continue
        accounts.append({
            "platform": str(raw_acc.get("platform") or "").upper(),
            "account_handle_or_id": str(raw_acc.get("account_handle_or_id") or "").strip(),
            "clean_profile_url": clean_social_url_and_share_text(
                str(raw_acc.get("clean_profile_url") or "")
            ),
            "verification_badge": str(raw_acc.get("verification_badge") or "").strip(),
            "account_status": status,
            "operator_type": str(raw_acc.get("operator_type") or "").strip(),
            "content_focus_summary": str(raw_acc.get("content_focus_summary") or "").strip(),
        })

    projected_posts: List[Dict[str, Any]] = []
    for raw_post in posts or ():
        if not isinstance(raw_post, Mapping):
            continue
        if is_public and not _public_social_rights(raw_post):
            continue
        try:
            validated = validate_social_post(raw_post)
        except SocialWorkbenchError:
            continue
        if validated["person_uid"] != uid:
            continue
        if validated["status"] == "WITHDRAWN":
            continue
        if (
            is_public
            and validated["epistemic_source_kind"] == "DERIVED_TRANSCRIPT"
            and not validated["transcript_human_confirmed"]
        ):
            continue

        is_club_official = validated["epistemic_source_kind"] == "CLUB_OFFICIAL_ANNOUNCEMENT"
        ep_tag = (
            "[俱乐部官方蓝V · CLUB_OFFICIAL]"
            if is_club_official
            else "[本人社媒动态 · SELF_STATEMENT]"
        )
        projected_posts.append({
            **{key: value for key, value in validated.items() if key != "raw_sha256" or not is_public},
            "epistemic_tag": ep_tag,
            "is_self_statement": not is_club_official,
        })

    projected_posts.sort(key=lambda x: (x.get("published_at") or "", x.get("post_id") or ""), reverse=True)
    return {
        "accounts": accounts,
        "posts": projected_posts,
    }


def project_social_for_organization(
    organization_id_or_club: str,
    *,
    club_tokens: Sequence[str] = (),
    profiles: Sequence[Mapping[str, Any]] = (),
    posts: Sequence[Mapping[str, Any]] = (),
    visibility: str = "public_safe",
) -> Dict[str, Any]:
    """Project verified official blue-V social accounts and posts for a club/organization."""
    is_public = visibility == "public_safe"
    org_key = str(organization_id_or_club or "").strip()
    tokens_norm = {
        str(t).strip().casefold()
        for t in (org_key, *(club_tokens or ()))
        if t and str(t).strip()
    }

    accounts: List[Dict[str, Any]] = []
    seen_acc: set[tuple[str, str]] = set()
    for raw_acc in profiles or ():
        if not isinstance(raw_acc, Mapping):
            continue
        op_type = str(raw_acc.get("operator_type") or "").strip().upper()
        if op_type != "CLUB_OFFICIAL_BLUE_V":
            continue
        acc_org = str(raw_acc.get("organization_id") or "").strip()
        acc_uid = str(raw_acc.get("person_uid") or "").strip()
        acc_club = str(raw_acc.get("club") or "").strip()
        acc_cname = str(raw_acc.get("canonical_name") or "").strip()
        candidate_tokens = {
            t.casefold()
            for t in (acc_org, acc_uid, acc_club, acc_cname)
            if t
        }
        if not (tokens_norm & candidate_tokens):
            continue
        status = str(raw_acc.get("account_status") or "").strip().upper()
        if status in ("WITHDRAWN", "IMPERSONATOR", "NONE"):
            continue
        if is_public and (status != "HUMAN_VERIFIED" or not _public_social_rights(raw_acc)):
            continue
        plat = str(raw_acc.get("platform") or "").upper()
        clean_url = clean_social_url_and_share_text(str(raw_acc.get("clean_profile_url") or ""))
        dedup_key = (plat, clean_url or str(raw_acc.get("account_handle_or_id") or "").strip())
        if dedup_key in seen_acc:
            continue
        seen_acc.add(dedup_key)
        accounts.append({
            "platform": plat,
            "account_handle_or_id": str(raw_acc.get("account_handle_or_id") or "").strip(),
            "clean_profile_url": clean_url,
            "verification_badge": str(raw_acc.get("verification_badge") or "").strip(),
            "account_status": status,
            "operator_type": op_type,
            "content_focus_summary": str(raw_acc.get("content_focus_summary") or "").strip(),
        })

    projected_posts: List[Dict[str, Any]] = []
    for raw_post in posts or ():
        if not isinstance(raw_post, Mapping):
            continue
        if is_public and not _public_social_rights(raw_post):
            continue
        try:
            validated = validate_social_post(raw_post)
        except SocialWorkbenchError:
            continue
        p_org = str(validated.get("organization_id") or "").strip()
        p_uid = str(validated.get("person_uid") or "").strip()
        if not ({t.casefold() for t in (p_org, p_uid) if t} & tokens_norm):
            continue
        if validated["status"] == "WITHDRAWN":
            continue
        if (
            is_public
            and validated["epistemic_source_kind"] == "DERIVED_TRANSCRIPT"
            and not validated["transcript_human_confirmed"]
        ):
            continue
        is_club_official = validated["epistemic_source_kind"] == "CLUB_OFFICIAL_ANNOUNCEMENT"
        projected_posts.append({
            **{key: value for key, value in validated.items() if key != "raw_sha256" or not is_public},
            "epistemic_tag": "[俱乐部官方蓝V · CLUB_OFFICIAL]" if is_club_official else "[本人社媒动态 · SELF_STATEMENT]",
            "is_self_statement": not is_club_official,
        })

    projected_posts.sort(key=lambda x: (x.get("published_at") or "", x.get("post_id") or ""), reverse=True)
    return {
        "organization_id": org_key,
        "accounts": accounts,
        "posts": projected_posts,
    }


def extract_early_social_demand_signals(
    posts: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Return early injury/signing signals from social posts that warrant official-source follow-up."""
    signals: List[Dict[str, Any]] = []
    for raw in posts or ():
        if not isinstance(raw, Mapping):
            continue
        cat = str(raw.get("topic_category") or "").strip().upper()
        status = str(raw.get("status") or "ACTIVE").strip().upper()
        if status == "ACTIVE" and cat in ("INJURY_RECOVERY", "SIGNING_DEPARTURE_NOTE"):
            signals.append({
                "person_uid": raw.get("person_uid"),
                "topic_category": cat,
                "published_at": raw.get("published_at"),
                "post_id": raw.get("post_id"),
            })
    return signals


_HUMAN_LOCKED_STATUSES = frozenset({"HUMAN_VERIFIED", "IMPERSONATOR", "WITHDRAWN"})


def _load_person_registry_arg(person_registry: Path | str | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(person_registry, Mapping):
        return person_registry
    return json.loads(Path(person_registry).read_text(encoding="utf-8"))


def _load_candidates_arg(candidates: Path | str | Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(candidates, (str, Path)):
        return [dict(c) for c in candidates if isinstance(c, Mapping)]
    p = Path(candidates)
    if not p.is_file():
        raise SocialWorkbenchError(f"CANDIDATES_FILE_NOT_FOUND:{p.name}")
    if p.suffix.lower() == ".csv":
        with p.open("r", encoding="utf-8-sig", newline="") as fh:
            return [dict(r) for r in csv.DictReader(fh)]
    raw = p.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if raw.startswith("[") or raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("candidates"), list):
                return [dict(c) for c in parsed["candidates"] if isinstance(c, Mapping)]
            if isinstance(parsed, list):
                return [dict(c) for c in parsed if isinstance(c, Mapping)]
            if isinstance(parsed, dict):
                return [parsed]
        except ValueError:
            pass
    out: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        obj = json.loads(s)
        if isinstance(obj, Mapping):
            out.append(dict(obj))
    return out


def merge_social_candidates_into_workbench(
    workbench_path: Path | str,
    candidates: Path | str | Sequence[Mapping[str, Any]],
    person_registry: Path | str | Mapping[str, Any],
    *,
    output_path: Optional[Path | str] = None,
    reference_year: int = 2026,
) -> Dict[str, Any]:
    """Idempotently merge batch social account candidates without overwriting human decisions."""
    wb_file = Path(workbench_path)
    reg = _load_person_registry_arg(person_registry)
    if not wb_file.is_file():
        export_social_workbench_csv(reg, wb_file, reference_year=reference_year)

    eligible_by_uid: Dict[str, Dict[str, Any]] = {}
    uid_by_name: Dict[str, List[str]] = {}
    skipped_ineligible = 0
    for p in reg.get("persons") or ():
        if not isinstance(p, Mapping):
            continue
        uid = str(p.get("person_uid") or "").strip()
        if not uid:
            continue
        if classify_person_category(p) == "CHRONICLER":
            skipped_ineligible += 1
            continue
        birth_year = p.get("birth_year")
        if isinstance(birth_year, str) and birth_year.strip().isdigit():
            birth_year = int(birth_year.strip())
        if isinstance(birth_year, int) and not isinstance(birth_year, bool):
            if (reference_year - birth_year) < 18:
                skipped_ineligible += 1
                continue
        eligible_by_uid[uid] = dict(p)
        for nm in (p.get("canonical_name"), *(p.get("aliases") or ())):
            key = str(nm or "").strip().casefold()
            if key:
                uid_by_name.setdefault(key, []).append(uid)

    rows: List[Dict[str, str]] = []
    with wb_file.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            rows.append({col: str(row.get(col) or "") for col in WORKBENCH_CSV_COLUMNS})

    row_index_by_uid_plat: Dict[tuple[str, str], int] = {}
    locked_uids: set[str] = set()
    preserved_human_decisions = 0
    for idx, r in enumerate(rows):
        uid = r.get("person_uid", "").strip()
        plat = r.get("platform", "").strip().upper()
        st = r.get("account_status", "").strip().upper()
        if uid:
            row_index_by_uid_plat[(uid, plat)] = idx
        if st in _HUMAN_LOCKED_STATUSES and uid:
            locked_uids.add(uid)
            preserved_human_decisions += 1

    cand_list = _load_candidates_arg(candidates)
    merged_count = 0
    fan_warnings = 0

    for cand in cand_list:
        uid = str(cand.get("person_uid") or "").strip()
        if not uid:
            cname = str(cand.get("canonical_name") or cand.get("name") or "").strip().casefold()
            matches = uid_by_name.get(cname, [])
            if len(matches) == 1:
                uid = matches[0]
            elif len(matches) > 1:
                c_club = str(cand.get("club") or "").strip().casefold()
                filtered = [
                    m for m in matches
                    if c_club and c_club in str(eligible_by_uid[m].get("current_club") or "").casefold()
                ]
                if len(filtered) == 1:
                    uid = filtered[0]
        if not uid or uid not in eligible_by_uid:
            continue
        if uid in locked_uids:
            continue

        plat = str(cand.get("platform") or "").strip().upper()
        if plat not in VALID_PLATFORMS:
            continue
        raw_in = str(cand.get("raw_input_or_share_text") or cand.get("clean_profile_url") or "").strip()
        clean_url = clean_social_url_and_share_text(raw_in)
        handle = str(cand.get("account_handle_or_id") or cand.get("handle") or "").strip()
        focus = str(cand.get("content_focus_summary") or "").strip()
        op_type = str(cand.get("operator_type") or "ATHLETE_SELF").strip().upper()
        status = "CANDIDATE_PENDING_HUMAN_CHECK"
        if detect_fan_repost_warning(handle, focus):
            op_type = "FAN_REPOST_WARNING"
            status = "CANDIDATE_UNVERIFIED"
            fan_warnings += 1

        person = eligible_by_uid[uid]
        new_row = {
            "person_uid": uid,
            "canonical_name": str(person.get("canonical_name") or "").strip(),
            "club": str(person.get("current_club") or person.get("primary_club") or "").strip(),
            "entity_role": str(person.get("primary_role") or "PLAYER").strip(),
            "platform": plat,
            "account_handle_or_id": handle,
            "clean_profile_url": clean_url,
            "raw_input_or_share_text": raw_in,
            "verification_badge": str(cand.get("verification_badge") or "").strip(),
            "account_status": status,
            "operator_type": op_type,
            "content_focus_summary": focus,
            "notes": str(cand.get("notes") or "").strip(),
        }

        if (uid, plat) in row_index_by_uid_plat:
            idx = row_index_by_uid_plat[(uid, plat)]
            if rows[idx].get("account_status", "").strip().upper() not in _HUMAN_LOCKED_STATUSES:
                rows[idx] = new_row
                merged_count += 1
        elif (uid, "") in row_index_by_uid_plat:
            idx = row_index_by_uid_plat.pop((uid, ""))
            if rows[idx].get("account_status", "").strip().upper() not in _HUMAN_LOCKED_STATUSES:
                rows[idx] = new_row
                row_index_by_uid_plat[(uid, plat)] = idx
                merged_count += 1
        else:
            row_index_by_uid_plat[(uid, plat)] = len(rows)
            rows.append(new_row)
            merged_count += 1

    import io

    dest = Path(output_path) if output_path is not None else wb_file
    dest.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(WORKBENCH_CSV_COLUMNS), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    atomic(dest, buf.getvalue().encode("utf-8"))
    return {
        "schema": WORKBENCH_SCHEMA,
        "output_path": str(dest),
        "merged_count": merged_count,
        "preserved_human_decisions": preserved_human_decisions,
        "skipped_ineligible": skipped_ineligible,
        "fan_warnings": fan_warnings,
        "row_count": len(rows),
    }


def generate_content_focus_summary(posts: Sequence[Mapping[str, Any]]) -> str:
    """Generate an objective, non-promotional content focus summary from 5 career topic counts."""
    counts: Dict[str, int] = {}
    for p in posts or ():
        if not isinstance(p, Mapping):
            continue
        if str(p.get("status") or "ACTIVE").strip().upper() == "WITHDRAWN":
            continue
        cat = str(p.get("topic_category") or "").strip().upper()
        if cat in TOPIC_CATEGORY_LABELS_ZH:
            counts[cat] = counts.get(cat, 0) + 1
    if not counts:
        return ""
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    parts = [f"{TOPIC_CATEGORY_LABELS_ZH[cat]}（{cnt}篇）" for cat, cnt in ordered]
    return "近期已收录动态主要涵盖：" + "、".join(parts)


def _load_feed_records(feeds_input: Path | str | Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(feeds_input, (str, Path)):
        return [dict(x) for x in feeds_input if isinstance(x, Mapping)]
    p = Path(feeds_input)
    files: List[Path]
    if p.is_dir():
        files = sorted(
            f for f in p.rglob("*")
            if f.is_file() and not f.is_symlink() and f.suffix.lower() in (".json", ".jsonl")
        )
    elif p.is_file():
        files = [p]
    else:
        raise SocialWorkbenchError(f"SOCIAL_FEEDS_INPUT_NOT_FOUND:{p.name}")

    records: List[Dict[str, Any]] = []
    for f in files:
        raw = f.read_text(encoding="utf-8").strip()
        if not raw:
            continue
        if f.suffix.lower() == ".json":
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("posts"), list):
                records.extend(dict(x) for x in parsed["posts"] if isinstance(x, Mapping))
            elif isinstance(parsed, list):
                records.extend(dict(x) for x in parsed if isinstance(x, Mapping))
            elif isinstance(parsed, dict):
                records.append(parsed)
        else:
            for line in raw.splitlines():
                s = line.strip()
                if not s:
                    continue
                obj = json.loads(s)
                if isinstance(obj, Mapping):
                    records.append(dict(obj))
    return records


def ingest_social_feed_batch(
    feeds_input: Path | str | Sequence[Mapping[str, Any]],
    *,
    output_posts_path: Optional[Path | str] = None,
    profiles_path: Optional[Path | str] = None,
    reject_synthetic_stubs: bool = False,
) -> Dict[str, Any]:
    """Batch-validate & sanitize social posts, and auto-fill empty content_focus_summary."""
    raw_records = _load_feed_records(feeds_input)
    by_post_id: Dict[str, Dict[str, Any]] = {}
    quarantined_transcripts = 0

    for rec in raw_records:
        validated = validate_social_post(rec)
        if rec.get("transcript_engine"):
            validated["transcript_engine"] = str(rec["transcript_engine"]).strip()
        if (
            validated["epistemic_source_kind"] == "DERIVED_TRANSCRIPT"
            and not validated["transcript_human_confirmed"]
        ):
            quarantined_transcripts += 1
        by_post_id[validated["post_id"]] = validated

    posts = [by_post_id[k] for k in sorted(by_post_id.keys())]
    if reject_synthetic_stubs:
        from .stub_hygiene import assert_no_synthetic_stubs

        assert_no_synthetic_stubs(posts, label="social_posts")

    if output_posts_path is not None:
        out_p = Path(output_posts_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        body = "".join(json.dumps(p, ensure_ascii=False) + "\n" for p in posts)
        atomic(out_p, body.encode("utf-8"))

    summaries_generated = 0
    if profiles_path is not None and Path(profiles_path).is_file():
        prof_file = Path(profiles_path)
        prof_doc = json.loads(prof_file.read_text(encoding="utf-8"))
        profiles_list = prof_doc.get("profiles") if isinstance(prof_doc, dict) else prof_doc
        if isinstance(profiles_list, list):
            posts_by_uid: Dict[str, List[Dict[str, Any]]] = {}
            for post in posts:
                uid = str(post.get("person_uid") or "").strip()
                if uid:
                    posts_by_uid.setdefault(uid, []).append(post)
            for prof in profiles_list:
                if not isinstance(prof, dict):
                    continue
                if str(prof.get("account_status") or "").strip().upper() != "HUMAN_VERIFIED":
                    continue
                if str(prof.get("content_focus_summary") or "").strip():
                    continue
                uid = str(prof.get("person_uid") or "").strip()
                auto_sum = generate_content_focus_summary(posts_by_uid.get(uid, ()))
                if auto_sum:
                    prof["content_focus_summary"] = auto_sum
                    summaries_generated += 1
            atomic(prof_file, (json.dumps(prof_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    return {
        "schema": SOCIAL_POST_SCHEMA,
        "ingested_count": len(posts),
        "quarantined_transcripts": quarantined_transcripts,
        "summaries_generated": summaries_generated,
    }
