"""One-shot idempotent Data Plane refresh CLI & audit gate (REQ-252 P0-E3).

100% Python stdlib.
Assembles clean active staging (skipping historical *freeze*/REQ* archives),
promotes & clusters stories, applies social workbench & feed batches, bridges
and flattens collector-native nested stats/game_logs to PERS-*, rebuilds club
panorama cards + person cards + PUBLIC_SAFE static site for all configured
clubs, builds sharded & single bundles, runs deterministic cleanroom/stub/link/
media/tracking audits, and emits a redacted `refresh_receipt.json`.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import shutil
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .club_card_builder import build_club_panorama_card
from .club_sharding import build_sharded_bundle
from .common import atomic
from .mcp_tools import _normalize_and_bridge_stats_records, _parse_json_or_jsonl_bytes
from .social_workbench import apply_social_workbench_csv, ingest_social_feed_batch
from .static_site_builder import build_public_site
from .story_record import cluster_and_merge_stories, is_hollow_story_template
from .stub_hygiene import assert_no_synthetic_stubs

REFRESH_RECEIPT_SCHEMA = "cba-kb.instance-refresh-receipt.v1"

_FORBIDDEN_MEDIA_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".mp3", ".wav", ".m4a", ".aac")
_FORBIDDEN_SECRET_NAMES = ("mcp_acl", ".credentials", "client_secret", "token.json")
_TRACKING_PATTERNS = ("xsec_token=", "utm_", "share_id=", "sec_uid=")
_BARE_PLAYER_RE = re.compile(r"(?:>|\s)PLAYER(?:<|\s|$)")


def _should_skip_source_rel(rel: str) -> bool:
    parts = PurePosixPath(rel.replace("\\", "/")).parts
    for p in parts[:-1]:
        low = p.lower()
        if "freeze" in low or low.startswith("req") or low in (".git", "__pycache__", ".credentials", "inbox", "raw"):
            return True
    name_low = parts[-1].lower()
    if any(name_low.endswith(ext) for ext in _FORBIDDEN_MEDIA_EXTS):
        return True
    if any(kw in name_low for kw in _FORBIDDEN_SECRET_NAMES):
        return True
    return False


def _read_json_if_exists(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _promote_and_cluster_stories(staging: Path) -> int:
    story_files = [p for p in (staging / "story_records.jsonl", staging / "story_records.json") if p.is_file()]
    if not story_files:
        return 0
    raw_stories: List[Dict[str, Any]] = []
    for sf in story_files:
        raw_stories.extend(_parse_json_or_jsonl_bytes(sf.read_bytes()))

    promoted: List[Dict[str, Any]] = []
    for s in raw_stories:
        item = dict(s)
        status = str(item.get("review_status") or item.get("verification_status") or item.get("status") or "").strip().upper()
        if status == "SOURCED_CANDIDATE":
            has_anchor = bool(item.get("quote_anchors") or item.get("quote_anchor") or item.get("canonical_source"))
            hollow = any(is_hollow_story_template(item.get(k)) for k in ("title", "summary", "organization_summary"))
            if has_anchor and not hollow:
                item["review_status"] = "VERIFIED"
                if "verification_status" in item:
                    item["verification_status"] = "VERIFIED"
        promoted.append(item)

    clustered = cluster_and_merge_stories(promoted)
    out_jsonl = staging / "story_records.jsonl"
    atomic(out_jsonl, "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in clustered).encode("utf-8"))
    if (staging / "story_records.json").is_file() and staging / "story_records.json" != out_jsonl:
        (staging / "story_records.json").unlink()
    return len(clustered)


def _discover_configured_clubs(staging: Path, organizations: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    orgs_by_id: Dict[str, Dict[str, Any]] = {}
    for o in organizations:
        if isinstance(o, Mapping) and o.get("organization_id"):
            orgs_by_id[str(o["organization_id"]).strip()] = dict(o)

    discovered: List[Dict[str, Any]] = []
    clubs_dir = staging / "clubs"
    if clubs_dir.is_dir():
        for sub in sorted(clubs_dir.iterdir()):
            if not sub.is_dir():
                continue
            oid = sub.name
            pack_path = sub / "club_pack.json"
            ctx_path = sub / "club_context.json"
            prof = dict(orgs_by_id.get(oid) or {})
            if pack_path.is_file():
                pack = json.loads(pack_path.read_text(encoding="utf-8"))
                if isinstance(pack, Mapping):
                    prof.setdefault("organization_id", str(pack.get("organization_id") or oid))
                    prof.setdefault("canonical_name", str(pack.get("canonical_name") or oid))
                    prof.setdefault("short_name", str(pack.get("short_name") or pack.get("canonical_name") or oid))
            elif ctx_path.is_file():
                ctx = json.loads(ctx_path.read_text(encoding="utf-8"))
                if isinstance(ctx, Mapping):
                    prof.setdefault("organization_id", str(ctx.get("organization_id") or oid))
                    prof.setdefault("canonical_name", str(ctx.get("club_name") or oid))
                    prof.setdefault("short_name", str(ctx.get("club_name") or oid))
            else:
                prof.setdefault("organization_id", oid)
                prof.setdefault("canonical_name", oid)
                prof.setdefault("short_name", oid)
            discovered.append(prof)
    elif orgs_by_id:
        for oid in sorted(orgs_by_id):
            discovered.append(orgs_by_id[oid])
    return discovered


def _build_minimal_person_card(person: Mapping[str, Any]) -> Dict[str, Any]:
    uid = str(person.get("person_uid") or "").strip()
    cname = str(person.get("canonical_name") or uid).strip()
    club = str(person.get("current_club") or person.get("primary_club") or "").strip()
    role = str(person.get("primary_role") or "PLAYER").strip()
    role_zh = {"PLAYER": "球员", "HEAD_COACH": "主教练", "COACH": "教练"}.get(role, "成员")
    md = f"# {cname}\n\n- 身份：{role_zh}\n- 所属俱乐部：{club or '未知'}\n"
    return {
        "schema": "cba-kb.person-card.v1",
        "visibility": "public_safe",
        "person_uid": uid,
        "canonical_name": cname,
        "club": club,
        "card_style": "wiki_v241",
        "person_profile": dict(person),
        "markdown": md,
        "citations": [],
    }


def _write_single_bundle_tarball(staging: Path, dest_tar: Path) -> str:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for path in sorted(staging.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                rel = path.relative_to(staging).as_posix()
                data = path.read_bytes()
                ti = tarfile.TarInfo(name=rel)
                ti.size = len(data)
                ti.mtime = 0
                ti.uid = 0
                ti.gid = 0
                ti.mode = 0o644
                ti.type = tarfile.REGTYPE
                tf.addfile(ti, io.BytesIO(data))
    payload = buf.getvalue()
    dest_tar.parent.mkdir(parents=True, exist_ok=True)
    atomic(dest_tar, payload)
    return hashlib.sha256(payload).hexdigest()


def _run_deterministic_audits(
    *,
    staging: Path,
    public_site_dir: Path,
    shards_dir: Path,
    broken_links_total: int,
    reject_synthetic_stubs: bool,
) -> Dict[str, Any]:
    if reject_synthetic_stubs:
        assert_no_synthetic_stubs(staging, label="staging")
        assert_no_synthetic_stubs(public_site_dir, label="public_site")
        assert_no_synthetic_stubs(shards_dir, label="shards")

    for root in (staging, public_site_dir, shards_dir):
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            low = p.name.lower()
            if any(low.endswith(ext) for ext in _FORBIDDEN_MEDIA_EXTS):
                raise ValueError(f"AUDIT_FORBIDDEN_MEDIA_FILE:{p.name}")
            if any(kw in low for kw in _FORBIDDEN_SECRET_NAMES):
                raise ValueError(f"AUDIT_FORBIDDEN_SECRET_FILE:{p.name}")
            if low.endswith((".html", ".md", ".json", ".jsonl")):
                text = p.read_text(encoding="utf-8", errors="replace")
                text_low = text.lower()
                for tp in _TRACKING_PATTERNS:
                    if tp in text_low:
                        raise ValueError(f"AUDIT_TRACKING_PARAM_LEAK:{tp}@{p.name}")
                if low.endswith((".html", ".md")) and _BARE_PLAYER_RE.search(text):
                    raise ValueError(f"AUDIT_BARE_ENGLISH_PLAYER:{p.name}")

    if broken_links_total > 0:
        raise ValueError(f"AUDIT_BROKEN_INTERNAL_LINKS:{broken_links_total}")

    return {
        "cleanroom_ok": True,
        "anti_stub_ok": bool(reject_synthetic_stubs),
        "broken_links": 0,
        "bare_english_player": 0,
        "tracking_params": 0,
        "audio_video_files": 0,
    }


def refresh_instance_shards(
    instance_dir: Path | str,
    output_dir: Path | str,
    *,
    reject_synthetic_stubs: bool = True,
    build_single_bundle: bool = True,
    reference_year: int = 2026,
) -> Dict[str, Any]:
    """One-shot idempotent Data Plane pipeline: staging -> cards/site -> shards -> audits."""
    inst = Path(instance_dir)
    out = Path(output_dir)
    if not inst.is_dir():
        raise ValueError(f"INSTANCE_DIR_NOT_FOUND:{inst}")

    staging = out / "staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)

    # 1. Assemble clean active staging (skipping *freeze* / REQ* / secrets / media)
    copied_files = 0
    for path in sorted(inst.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(inst).as_posix()
        if _should_skip_source_rel(rel):
            continue
        dest = staging / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(path.read_bytes())
        copied_files += 1

    # 2. Story candidate promotion & clustering
    story_count = _promote_and_cluster_stories(staging)

    # 3. Social workbench & feed batch application
    wb_csv = staging / "social_accounts_workbench.csv"
    profiles_out = staging / "social_profiles.json"
    if wb_csv.is_file():
        apply_social_workbench_csv(wb_csv, output_path=profiles_out, reject_synthetic_stubs=reject_synthetic_stubs)
    feeds_dir = inst / "inbox" / "social_feeds"
    if feeds_dir.is_dir():
        ingest_social_feed_batch(
            feeds_dir,
            output_posts_path=staging / "social_posts.jsonl",
            profiles_path=profiles_out if profiles_out.is_file() else None,
            reject_synthetic_stubs=reject_synthetic_stubs,
        )

    # 4. Deterministic season_stats & game_logs PERS-* bridge & flatten
    reg_doc = _read_json_if_exists(staging / "person_registry.json", {})
    persons = reg_doc.get("persons") if isinstance(reg_doc, dict) else (reg_doc if isinstance(reg_doc, list) else [])
    org_doc = _read_json_if_exists(staging / "organization_profiles.json", {})
    organizations = org_doc.get("organizations") if isinstance(org_doc, dict) else (org_doc if isinstance(org_doc, list) else [])

    raw_season_stats: List[Dict[str, Any]] = []
    for sf in sorted(staging.glob("season_stats*.json*")):
        raw_season_stats.extend(_parse_json_or_jsonl_bytes(sf.read_bytes()))
        sf.unlink()

    raw_game_logs: List[Dict[str, Any]] = []
    glogs_dir = staging / "game_logs"
    if glogs_dir.is_dir():
        for gf in sorted(glogs_dir.glob("*.json*")):
            raw_game_logs.extend(_parse_json_or_jsonl_bytes(gf.read_bytes()))
            gf.unlink()

    norm_season, norm_games = _normalize_and_bridge_stats_records(
        raw_season_stats, raw_game_logs, persons, organizations
    )
    if norm_season:
        atomic(
            staging / "season_stats.jsonl",
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in norm_season).encode("utf-8"),
        )
    if norm_games:
        glogs_dir.mkdir(parents=True, exist_ok=True)
        atomic(
            glogs_dir / "game_logs.jsonl",
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in norm_games).encode("utf-8"),
        )

    # 5. Rebuild club panorama cards + person cards + PUBLIC_SAFE static site
    clubs = _discover_configured_clubs(staging, organizations)
    checkpoint = _read_json_if_exists(staging / "operational_checkpoint.json", {})
    observed_until = str(checkpoint.get("observed_until") or "2026-11-28")
    stories = _parse_json_or_jsonl_bytes((staging / "story_records.jsonl").read_bytes()) if (staging / "story_records.jsonl").is_file() else []
    roster_ledger = _parse_json_or_jsonl_bytes((staging / "club_season_roster_ledger.jsonl").read_bytes()) if (staging / "club_season_roster_ledger.jsonl").is_file() else []

    cards_dir = out / "cards"
    public_site_root = out / "public_site"
    broken_links_total = 0
    club_ids: List[str] = []

    for idx, org in enumerate(clubs):
        oid = str(org.get("organization_id") or "").strip()
        cname = str(org.get("short_name") or org.get("canonical_name") or oid).strip()
        if not oid:
            continue
        club_ids.append(oid)
        club_card = build_club_panorama_card(
            cname,
            organization_profile=org,
            story_records=stories,
            roster_ledger=roster_ledger,
            visibility="public_safe",
            card_style="wiki_v241",
            person_registry={"persons": persons},
            output_dir=cards_dir / oid,
            observed_until=observed_until,
        )
        org_tokens = {
            str(x).strip().casefold()
            for x in (oid, org.get("canonical_name"), org.get("short_name"), *(org.get("aliases") or ()))
            if x and str(x).strip()
        }
        p_cards = [
            _build_minimal_person_card(p)
            for p in persons
            if isinstance(p, Mapping)
            and (
                str(p.get("current_club") or "").strip().casefold() in org_tokens
                or str(p.get("primary_club") or "").strip().casefold() in org_tokens
            )
        ]
        site_dir = public_site_root if idx == 0 else (public_site_root / "clubs" / oid)
        site_receipt = build_public_site(
            club_card=club_card,
            person_cards=p_cards,
            output_dir=site_dir,
            site_title=f"{cname} · CBA-KB",
            observed_until=observed_until,
            story_records=stories,
        )
        broken_links_total += int(site_receipt.get("broken_internal_links") or 0)

    # 6. Build sharded bundle + optional single tarball
    shards_dir = out / "shards"
    manifest = build_sharded_bundle(staging, shards_dir, reject_synthetic_stubs=reject_synthetic_stubs)
    single_sha: Optional[str] = None
    if build_single_bundle:
        single_sha = _write_single_bundle_tarball(staging, out / "instance_bundle.tar.gz")

    # 7. Deterministic audits (fail-closed)
    audit_summary = _run_deterministic_audits(
        staging=staging,
        public_site_dir=public_site_root,
        shards_dir=shards_dir,
        broken_links_total=broken_links_total,
        reject_synthetic_stubs=reject_synthetic_stubs,
    )

    # 8. Redacted refresh receipt
    receipt = {
        "schema": REFRESH_RECEIPT_SCHEMA,
        "release_id": str(checkpoint.get("release_id") or "unknown"),
        "observed_until": observed_until,
        "copied_files": copied_files,
        "story_count": story_count,
        "season_stats_count": len(norm_season),
        "game_logs_count": len(norm_games),
        "clubs": club_ids,
        "shard_manifest_sha256": hashlib.sha256((shards_dir / "shard_manifest.json").read_bytes()).hexdigest(),
        "single_bundle_sha256": single_sha,
        "audit_passed": True,
        "audits": audit_summary,
        "reference_year": reference_year,
    }
    atomic(
        out / "refresh_receipt.json",
        (json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return receipt
