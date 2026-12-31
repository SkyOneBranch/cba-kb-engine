"""Collector, staff, stats, story, notice, and retired-jersey projections (REQ-269 M1)."""
from __future__ import annotations

import csv
from collections import Counter, defaultdict
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..canonical_projection import (
    AtomicContractGroup,
    CanonicalRegistrationFact,
    PublishedProjectionView,
    build_lineage_accounting_ledger,
    classify_person_age_status,
    display_role_zh,
    extract_atomic_contract_group,
    ingest_ten_year_domestic_corpus,
    is_minor_person,
    normalize_coach_role_code,
    normalize_registration_status_zh,
    validate_display_slot_value,
    validate_public_html_visible_text,
)
from ..club_card_builder import build_club_panorama_card
from ..club_sharding import (
    build_sharded_bundle,
    local_public_rights_generation,
    refresh_attestation_key,
    refresh_rights_path,
)
from ..common import atomic, canonical_json_bytes, publish_directory
from ..demand_ledger import ingest_demand_receipts, normalize_demand_receipts
from ..file_handoff import legacy_collector_digest, pin_snapshot, read_member, snapshot_paths, validate_originals
from ..identity_links import EVIDENCE_RECEIPT, IdentityLinks, evidence_row_fingerprint, jsonl_bytes, jsonl_rows, original_verified
from ..kc_visibility import project_bio_without_evidence_digests
from ..mcp_domains.tier_guardrails import HARD_LOCKED_GUARDRAIL_KEYS
from ..mcp_tools import (
    _normalize_and_bridge_stats_records,
    _parse_json_or_jsonl_bytes,
    project_public_stat_row,
    record_visible_to_tier,
    stat_visible_to_tier,
)
from ..official_events import OfficialEvents
from ..person_card_builder import _build_candidate_pool, build_person_card
from ..refresh_inputs import (
    COLLECTOR_ROWS,
    CONTROLS,
    OPERATIONAL_METADATA_FILES,
    _url_host,
    assemble_business_files,
    collector_accounts,
    deduplicate_stats,
    inspect_domain_admission,
    json_objects,
    read_input,
    registration_key,
    registration_projection,
    registration_rows,
    resolve_identity_merges,
    rewrite_rows_uid,
    tree_hash,
    trusted_controls,
    verified_evidence,
)
from ..refresh_publish import (
    INVENTORY,
    RECEIPT,
    REGISTRATIONS,
    RefreshPublication,
    applies,
    audit_content,
    digest_tree,
    identifier_hash,
    persist_operations,
    portal_inventory,
    read_json,
    receipt_fields,
    registration_record_id,
    site_pages,
    story_inventory,
    story_merges,
    utc_now,
    write_json,
)
from ..social_workbench import apply_social_workbench_csv, ingest_social_feed_batch
from ..static_site_builder import _assert_no_redacted_links, build_multi_club_public_site
from ..story_record import cluster_and_merge_stories, is_hollow_story_template
from ..stub_hygiene import assert_no_synthetic_stubs

from .anchoring import _legacy_registration, _normalize_role_tenures, _tenure_key
from .audits_and_gates import _load_table_rows, _old_business, _read_json_if_exists, _should_skip_source_rel
from .freshness_and_noop import _HEX64_RE_REFRESH

_FORBIDDEN_MEDIA_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".mp3", ".wav", ".m4a", ".aac")
_FORBIDDEN_SECRET_NAMES = ("mcp_acl", ".credentials", "client_secret", "token.json")
_TRACKING_PATTERNS = ("xsec_token=", "utm_", "share_id=", "sec_uid=")
_BARE_PLAYER_RE = re.compile(r"(?:>|\s)PLAYER(?:<|\s|$)")

def _promote_and_cluster_stories(staging: Path) -> tuple[list, list]:
    story_files = [p for p in (staging / "story_records.jsonl", staging / "story_records.json") if p.is_file()]
    if not story_files:
        return [], []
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
    return clustered, story_merges(promoted, clustered)

def _verified_notices(
    staging: Path,
    *,
    source: Any = None,
    history: Sequence[Any] = (),
) -> tuple[IdentityLinks | None, list[dict]]:
    evidence_dir = staging / "evidence"
    inputs = {}
    if evidence_dir.is_dir():
        for relative in snapshot_paths(evidence_dir):
            inputs[f"evidence/{relative}"] = read_member(evidence_dir, relative)
    validate_originals(inputs)

    collector_digests: set[str] = set()
    instance_digests: set[str] = set()
    for item in history:
        for rel in getattr(item, "files", {}) or {}:
            if rel.startswith("evidence/"):
                stem = Path(rel).stem.lower()
                if len(stem) == 64:
                    collector_digests.add(stem)
    if source is not None:
        is_collector_src = getattr(source, "manifest_sha", None) is not None
        target_set = collector_digests if is_collector_src else instance_digests
        for rel in getattr(source, "files", {}) or {}:
            if rel.startswith("evidence/"):
                stem = Path(rel).stem.lower()
                if len(stem) == 64:
                    target_set.add(stem)

    collector_raw_verified: list[str] = []
    instance_seed_verified: list[str] = []
    for filename, field in (
        ("official_events.jsonl", "raw_sha256"),
        ("identity_links.jsonl", "evidence_sha256"),
        ("ruleset_versions.jsonl", "evidence_sha256"),
    ):
        path = staging / filename
        if not path.is_file():
            continue
        inputs[filename] = path.read_bytes()
        for row in jsonl_rows(inputs[filename]):
            digest = str(row.get(field) or "").strip().lower()
            if original_verified(inputs, row.get(field)):
                fp = evidence_row_fingerprint(row)
                if digest in instance_digests and digest not in collector_digests:
                    instance_seed_verified.append(fp)
                else:
                    collector_raw_verified.append(fp)

    collector_raw_verified = sorted(set(collector_raw_verified))
    instance_seed_verified = sorted(set(instance_seed_verified) - set(collector_raw_verified))
    fingerprints = sorted(set(collector_raw_verified) | set(instance_seed_verified))
    if fingerprints:
        atomic(staging / EVIDENCE_RECEIPT, json.dumps(fingerprints).encode("utf-8"))
    attestation_doc = {
        "schema": "cba-kb.trusted-seed-attestation.v1",
        "collector_raw_verified": collector_raw_verified,
        "instance_seed_verified": instance_seed_verified,
        "total_verified": len(fingerprints),
    }
    atomic(
        staging / "trusted_seed_attestation.json",
        (json.dumps(attestation_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    if evidence_dir.is_dir():
        shutil.rmtree(evidence_dir)
    audit = staging / "identity_unmerge_ledger.jsonl"
    if audit.is_file():
        inputs[audit.name] = audit.read_bytes()
    links = IdentityLinks(inputs) if "identity_links.jsonl" in inputs or audit.name in inputs else None
    return links, OfficialEvents(inputs).select({}, "public")[0]


def _append_notices(card: dict, notices: list[dict]) -> None:
    if notices:
        lines = ["", "## 官方通告", ""]
        for notice in notices:
            summary = str(notice["summary"]).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
            summary = " ".join(summary.splitlines())
            url = notice["source_url"].replace("(", "%28").replace(")", "%29")
            lines.append(f'- {summary} [公告来源]({url})')
        card["markdown"] = card["markdown"].rstrip() + "\n" + "\n".join(lines) + "\n"
        payload = card["markdown"].encode("utf-8")
        card["card_sha256"] = hashlib.sha256(payload).hexdigest()
        if card.get("card_path"):
            atomic(Path(card["card_path"]), payload)


def _append_registration_sources(card, rows):
    sources = sorted({
        (row["season"], row["source_url"])
        for row in rows if row.get("collector_registration") and row.get("source_url")
    })
    if not sources:
        return
    lines = ["", "## 注册资料来源", ""]
    for season, url in sources:
        safe_url = url.replace("(", "%28").replace(")", "%29").replace("<", "%3C").replace(">", "%3E")
        lines.append(f"- [{season} 注册资料]({safe_url})")
    card["markdown"] = card["markdown"].rstrip() + "\n" + "\n".join(lines) + "\n"
    payload = card["markdown"].encode("utf-8")
    card["card_sha256"] = hashlib.sha256(payload).hexdigest()
    if card.get("card_path"):
        atomic(Path(card["card_path"]), payload)

def _apply_collector_projection(
    source, history, out, previous, staging, observed_until, target_season, persons, clubs, ledger,
    master, foreign, staff, accounts, identity_links, quarantine, revocations, deletions,
    *, uid_remap: Mapping[str, str] = (), isolated_uids: set[str] = frozenset(),
    conflicts_out: list | None = None, dispositions_out: list | None = None,
    canonical_facts_out: list | None = None,
):
    people = {row["person_uid"]: row for row in persons if isinstance(row, dict) and row.get("person_uid")}
    orgs = {row["organization_id"]: row for row in clubs if row.get("organization_id")}
    prior = rewrite_rows_uid(read_json(previous / REGISTRATIONS, []), dict(uid_remap))
    transitions = []
    historical_rows = [
        row
        for item in history for row in registration_rows(item, people, orgs, quarantine, uid_remap=uid_remap)
        if row["person_uid"] not in isolated_uids
    ]
    incoming = [
        row
        for row in registration_rows(source, people, orgs, quarantine, uid_remap=uid_remap)
        if row["person_uid"] not in isolated_uids
    ]
    for reg_r in (*historical_rows, *incoming):
        for slot_key in (
            "canonical_name",
            "registration_stage",
            "registration_method",
            "contract_category",
            "contract_term_raw",
            "former_club_raw",
            "notice_deadline_raw",
            "registration_status_raw",
            "remarks",
        ):
            validate_display_slot_value(reg_r.get(slot_key), slot_name=f"registration.{slot_key}")
    coverage = trusted_controls(source, "coverage_scope.json")
    if "coverage_scope.json" in source.files and not coverage:
        quarantine["COVERAGE_PROOF_UNVERIFIED"] += 1
    reg_conflicts: list = conflicts_out if conflicts_out is not None else []
    reg_dispositions: list = dispositions_out if dispositions_out is not None else []
    if prior or historical_rows or incoming or coverage:
        legacy = [_legacy_registration(row) for row in ledger if not row.get("collector_registration")]
        facts, effective, inactive = registration_projection(
            prior + historical_rows, incoming, legacy, coverage, observed_until, quarantine, identity_links,
            conflicts_out=reg_conflicts, dispositions_out=reg_dispositions,
        )
        write_json(out / REGISTRATIONS, facts)
        # Build Canonical Fact Layer temporal facts (strictly preserving public visibility & revocation boundary)
        c_facts: list[dict] = []
        for idx_f, f_row in enumerate(facts):
            st_code, disp_st = normalize_registration_status_zh(
                f_row.get("status"), f_row.get("registration_status_raw"),
            )
            f_org = str(f_row.get("organization_id") or "")
            f_season = str(f_row.get("season") or "")
            f_kind = str(f_row.get("registration_type") or "DOMESTIC")
            f_uid = str(f_row.get("person_uid") or "")
            f_rec_id = f_row.get("record_id") or registration_record_id(f_org, f_season, f_kind, f_uid)
            is_revoked_or_deleted = any(
                applies(op, "registration", f_rec_id, (f_org,))
                or applies(op, "person", f_uid, (f_org,))
                or (str(op.get("domain") or "").lower() == "persons" and str(op.get("record_id") or "") == f_uid)
                for op in [*revocations, *deletions]
            )
            is_public_fact = bool(f_row.get("public")) and not is_revoked_or_deleted
            grp = extract_atomic_contract_group(f_row)
            cf = CanonicalRegistrationFact(
                fact_id=str(f_row.get("record_id") or f"FACT-{idx_f}-{f_uid}"),
                person_uid=f_uid,
                canonical_name=str(f_row.get("canonical_name") or ""),
                organization_id=f_org,
                season=f_season,
                role=str(f_row.get("role") or "PLAYER"),
                registration_type=f_kind,
                status_code=st_code,
                display_status=disp_st,
                published_at=f_row.get("published_at"),
                effective_at=f_row.get("effective_at"),
                valid_to=f_row.get("valid_to"),
                known_time=f_row.get("published_at") or f_row.get("effective_at"),
                contract=grp,
                visibility="public_safe" if is_public_fact else "internal_full",
                public_export_allowed=is_public_fact,
                evidence_refs=tuple(f_row.get("evidence_refs") or ([f_row["evidence_sha256"]] if f_row.get("evidence_sha256") else [])),
            )
            c_facts.append(cf.to_dict())
        if canonical_facts_out is not None:
            canonical_facts_out.extend(c_facts)
        write_json(out / "canonical_facts.json", {"schema": "cba-kb.canonical-facts.v1", "facts": c_facts})
        write_json(staging / "canonical_facts.json", {"schema": "cba-kb.canonical-facts.v1", "facts": c_facts})
        if reg_conflicts:
            conflict_doc = {"schema": "cba-kb.field-conflicts.v1", "conflicts": reg_conflicts}
            write_json(out / "field_conflicts.json", conflict_doc)
            write_json(staging / "field_conflicts.json", conflict_doc)
        for (org, season, _role, kind, uid), reason in inactive.items():
            if reason not in {"REGISTRATION_CONFLICT", "REGISTRATION_RIGHTS_UNVERIFIED"}:
                transitions.append(dict(domain="registration", record_id=registration_record_id(org, season, kind, uid),
                                        organization_id=org, reason=reason))
        managed_keys = set(effective) | set(inactive)
        ledger[:] = [row for row in legacy if registration_key(row) not in managed_keys]
        inactive_foreign_specs: list[tuple[str, str, str, str]] = []
        name_by_uid = {
            str(p.get("person_uid") or ""): str(p.get("canonical_name") or "").strip()
            for p in people.values()
            if isinstance(p, Mapping) and p.get("person_uid")
        }
        for f_fact in facts:
            if isinstance(f_fact, Mapping) and f_fact.get("person_uid") and f_fact.get("canonical_name"):
                name_by_uid.setdefault(str(f_fact["person_uid"]), str(f_fact["canonical_name"]).strip())
        for (i_org, i_season, _i_role, i_kind, i_uid), i_reason in inactive.items():
            if i_kind == "FOREIGN":
                inactive_foreign_specs.append((
                    str(i_org or ""),
                    str(i_season or ""),
                    str(i_uid or ""),
                    name_by_uid.get(str(i_uid or ""), "").casefold(),
                ))
        prior_foreign_len = len(foreign)

        def _matches_inactive_foreign(row: Mapping[str, Any]) -> bool:
            r_uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
            r_season = str(row.get("season") or "").strip()
            r_org = str(row.get("organization_id") or "").strip()
            if not r_org:
                r_club = str(row.get("club") or row.get("club_official") or "").strip()
                if r_club:
                    for o_id, o_obj in orgs.items():
                        c_names = {
                            str(x or "").strip()
                            for x in (o_obj.get("canonical_name"), o_obj.get("short_name"), *(o_obj.get("aliases") or ()))
                            if x
                        }
                        if r_club in c_names:
                            r_org = o_id
                            break
            if (r_org, r_season, row.get("role") or "PLAYER", "FOREIGN", r_uid) in managed_keys:
                return True
            r_name = str(
                row.get("player_zh") or row.get("player_name") or row.get("canonical_name") or ""
            ).strip().casefold()
            for i_org, i_season, i_uid, i_name in inactive_foreign_specs:
                if r_org == i_org and r_season == i_season:
                    if (r_uid and r_uid == i_uid) or (not r_uid and r_name and i_name and r_name == i_name):
                        return True
            return False

        foreign[:] = [row for row in foreign if not _matches_inactive_foreign(row)]
        foreign_dirty = len(foreign) != prior_foreign_len
        latest = {}
        for key, row in effective.items():
            uid = row["person_uid"]
            record_id = row.get("record_id") or registration_record_id(key[0], key[1], key[3], uid)
            if any(
                applies(op, "registration", record_id, (key[0],))
                or applies(op, "person", uid, (key[0],))
                or (str(op.get("domain") or "").lower() == "persons" and str(op.get("record_id") or "") == uid)
                for op in [*revocations, *deletions]
            ):
                transitions.append(dict(domain="registration",
                                        record_id=registration_record_id(key[0], key[1], key[3], uid),
                                        organization_id=key[0], reason="REGISTRATION_RESTRICTED_OR_DELETED"))
                continue
            org = orgs.get(row["organization_id"])
            if org is None:
                continue
            person = people.get(uid)
            if person is None:
                person = {"person_uid": uid, "canonical_name": row["canonical_name"], "status": "ACTIVE",
                          "aliases": [], "role_tenures": []}
                people[uid] = person
                persons.append(person)
            org_id, kind, role, season = (
                row["organization_id"], row["registration_type"], row["role"], row["season"],
            )
            canonical_club_label = org.get("canonical_name") or org.get("short_name") or org_id
            label = org.get("short_name") or canonical_club_label
            st_code, display_status = normalize_registration_status_zh(
                row.get("status"), row.get("registration_status_raw"),
            )
            data = {
                "person_uid": uid, "player_uid": uid, "organization_id": org_id, "club": canonical_club_label,
                "club_id": org_id, "club_official": canonical_club_label, "organization_name": canonical_club_label,
                "season": season, "role": role, "registration_type": kind,
                "source_url": row["source_url"], "published_at": row["published_at"],
                "effective_at": row["effective_at"], "known_time": row["published_at"],
                "registration_status": display_status,
                "registration_status_raw": row.get("registration_status_raw") or display_status,
                "display_status": display_status,
                "status_code": st_code,
                "registration_stage": row.get("registration_stage"),
                "registration_method": row.get("registration_method"),
                "contract_category": row.get("contract_category"),
                "contract_expires_on": row.get("contract_expires_on"),
                "contract_term_raw": row.get("contract_term_raw"),
                "former_club_raw": row.get("former_club_raw"),
                "notice_deadline_raw": row.get("notice_deadline_raw"),
                "remarks": row.get("remarks"),
                "field_states": dict(row.get("field_states")) if isinstance(row.get("field_states"), Mapping) else {},
                "source_priority": row.get("source_priority", 100),
                "collector_registration": True,
            }
            ledger.append(dict(
                data, status="ACTIVE", player_name=row["canonical_name"],
                movement_category="FOREIGN_REGISTERED" if kind == "FOREIGN" else "REGISTERED",
            ))
            if kind == "STAFF":
                role_zh = display_role_zh(role)
                staff.append(dict(data, person_name=row["canonical_name"], role=role, listed_role_raw=role_zh))
            elif kind == "FOREIGN":
                f_row_proj = dict(data, player_zh=row["canonical_name"])
                for _fk_opt in ("player_en", "position", "jersey_number", "nationality", "birth_year"):
                    if row.get(_fk_opt) is not None and str(row.get(_fk_opt)).strip():
                        f_row_proj[_fk_opt] = row[_fk_opt]
                if "player_en" in f_row_proj:
                    from ..canonical_projection import clean_foreign_english_name

                    f_row_proj["player_en"] = clean_foreign_english_name(
                        f_row_proj["player_en"], zh_name=row["canonical_name"]
                    )
                foreign.append(f_row_proj)
                foreign_dirty = True
            else:
                master.append(dict(data, player=row["canonical_name"]))
            if season == target_season:
                latest[uid] = canonical_club_label
            tenures = person.setdefault("role_tenures", [])
            tenure = {
                "organization_id": org_id, "organization_name": canonical_club_label, "role": role,
                "season_start": season, "season_end": season,
                "display_status": display_status,
                "contract_category": row.get("contract_category"),
                "contract_expires_on": row.get("contract_expires_on"),
            }
            tenure_key = _tenure_key(tenure)
            if not any(_tenure_key(existing) == tenure_key for existing in tenures):
                tenures.append(tenure)
        for (i_org, i_season, i_role, i_kind, i_uid), reason in inactive.items():
            if i_kind == "FOREIGN":
                ledger.append({
                    "person_uid": i_uid,
                    "player_uid": i_uid,
                    "organization_id": i_org,
                    "season": i_season,
                    "role": i_role,
                    "registration_type": "FOREIGN",
                    "player_name": name_by_uid.get(str(i_uid or ""), ""),
                    "status": "CANCELLED" if reason == "REGISTRATION_CANCELLED" else "DEPARTED",
                    "display_status": "取消注册" if reason == "REGISTRATION_CANCELLED" else "离队",
                    "movement_category": "REGISTRATION_CANCELLED" if reason == "REGISTRATION_CANCELLED" else "DEPARTED_OR_TRANSFERRED",
                    "collector_registration": True,
                })
        for row in legacy:
            key = registration_key(row)
            if key in inactive:
                reason = inactive[key]
                if reason == "REGISTRATION_CANCELLED":
                    ledger.append(dict(
                        row, status="CANCELLED", display_status="取消注册",
                        registration_status="取消注册", movement_category="REGISTRATION_CANCELLED",
                    ))
                else:
                    ledger.append(dict(row, status="DEPARTED", movement_category="DEPARTED_OR_TRANSFERRED"))
        managed = {row["person_uid"] for row in facts}
        for uid in managed & people.keys():
            person = people[uid]
            person["current_club"] = latest.get(uid)
            _normalize_role_tenures(person, organizations=clubs)
        atomic(staging / "club_season_roster_ledger.jsonl", jsonl_bytes(ledger))
        if foreign_dirty or (staging / "foreign_rows.jsonl").is_file():
            atomic(staging / "foreign_rows.jsonl", jsonl_bytes(foreign))
        registry = _read_json_if_exists(staging / "person_registry.json", {})
        write_json(staging / "person_registry.json", {
            **(registry if isinstance(registry, dict) else {"schema": "cba-kb.person-registry.v1"}),
            "persons": persons,
        })
    else:
        managed = set()

    if not isinstance(accounts, dict):
        return managed, transitions
    provided = [
        {**row, "person_uid": uid_remap.get(row["person_uid"], row["person_uid"])}
        for item in [*history, source]
        for row in collector_accounts(item, orgs, people, quarantine, require_manifest=(item is source))
    ]
    if provided or revocations or deletions:
        def account_key(row):
            return (row.get("person_uid") or row.get("organization_id"), row.get("platform"),
                    row.get("account_handle_or_id"))
        profiles = {account_key(row): row for row in [*accounts.get("profiles", []), *provided]}
        accounts["profiles"] = [row for row in profiles.values() if not any(
            applies(op, "social_account", row.get("account_handle_or_id"),
                    (row.get("organization_id"), row.get("person_uid")))
            for op in [*revocations, *deletions]
        )]
        accounts.setdefault("schema", "cba-kb.social-profiles.v1")
        write_json(staging / "social_profiles.json", accounts)
    return managed, transitions


def _apply_staff_projection(staging, clubs, snapshots, *, extra_inputs=()):
    org_ids = {str(org.get("cba_team_id")): org["organization_id"] for org in clubs if org.get("cba_team_id")}
    normalized = {}
    for row in snapshots + _load_table_rows(staging, ("team_staff_snapshots.jsonl",), ()):
        org = row.get("organization_id") or org_ids.get(str(row.get("team_id")))
        if not org or not row.get("season"):
            continue
        members = row.get("staff") if isinstance(row.get("staff"), list) else [row]
        for member in members:
            if not isinstance(member, dict):
                continue
            name = member.get("person_name") or member.get("name")
            role = member.get("listed_role_raw") or member.get("role")
            if not name or not role:
                continue
            role_code = normalize_coach_role_code(role)
            role_zh = display_role_zh(role_code)
            key = (org, row["season"], member.get("person_uid") or name, role_code)
            normalized[key] = dict(member, person_name=name, organization_id=org, season=row["season"],
                                   role=role_code, listed_role_raw=role_zh, league_listed_role=role_zh,
                                   source_url=member.get("source_url") or row.get("source_url"))
    snapshots[:] = list(normalized.values())
    facets = _read_json_if_exists(staging / "coach_role_facets.json", {})
    if not isinstance(facets, dict):
        facets = {}
    by_club = facets.setdefault("clubs", {})

    def _non_empty_val(v: Any) -> bool:
        s = str(v or "").strip()
        return bool(s) and s.upper() != "OBSERVED_EMPTY"

    def _merge_facet_entry(base_row: Mapping[str, Any], incoming_row: Mapping[str, Any]) -> Dict[str, Any]:
        b_uid = str(base_row.get("person_uid") or "").strip()
        i_uid = str(incoming_row.get("person_uid") or "").strip()
        if b_uid and i_uid and b_uid != i_uid:
            raise ValueError(f"CONFLICTING_STAFF_PERSON_UID:{b_uid}!={i_uid}")
        merged = dict(base_row)
        for k, v in incoming_row.items():
            if v is not None and (not isinstance(v, str) or _non_empty_val(v)):
                merged[k] = v
        # Never let an incoming projection wipe out institutional discrepancy or club appointment fields
        for keep_k in (
            "person_uid",
            "league_listed_role",
            "club_appointed_role",
            "gameday_acting_role",
            "discrepancy_code",
            "discrepancy_explanation",
            "evidence_refs",
        ):
            if _non_empty_val(base_row.get(keep_k)) and not _non_empty_val(incoming_row.get(keep_k)):
                merged[keep_k] = base_row[keep_k]
        if base_row.get("has_institutional_discrepancy") or incoming_row.get("has_institutional_discrepancy"):
            merged["has_institutional_discrepancy"] = True
        return merged

    def _ingest_external_facet_rows(doc: Any, *, default_oid: str = "") -> None:
        if not isinstance(doc, Mapping):
            return
        ext_rows: List[Tuple[str, Mapping[str, Any]]] = []
        for cf in doc.get("facets") or ():
            if isinstance(cf, Mapping):
                coid = str(cf.get("organization_id") or default_oid).strip()
                if coid:
                    ext_rows.append((coid, cf))
        for cf in doc.get("coach_role_facets") or ():
            if isinstance(cf, Mapping):
                coid = str(cf.get("organization_id") or doc.get("organization_id") or default_oid).strip()
                if coid:
                    ext_rows.append((coid, cf))
        if isinstance(doc.get("clubs"), Mapping):
            for coid_k, cval in doc["clubs"].items():
                if isinstance(cval, Mapping):
                    for cf in cval.get("staff") or ():
                        if isinstance(cf, Mapping):
                            coid = str(cf.get("organization_id") or coid_k).strip()
                            if coid:
                                ext_rows.append((coid, cf))
        for coid, cf in ext_rows:
            club_entry = by_club.setdefault(coid, {})
            staff_list = list(club_entry.get("staff") or ())
            staff_list.append(dict(cf))
            club_entry["staff"] = staff_list

    _pilot_staged = _read_json_if_exists(staging / "shenzhen_pilot_context.json", None)
    if _pilot_staged is not None:
        _ingest_external_facet_rows(_pilot_staged)
    for _item in extra_inputs or ():
        _hfiles = _item.expanded_files() if hasattr(_item, "expanded_files") else _item.files
        for _fname in ("coach_role_facets.json", "shenzhen_pilot_context.json"):
            _raw_b = _hfiles.get(_fname)
            if _raw_b:
                try:
                    _ingest_external_facet_rows(json.loads(_raw_b.decode("utf-8")))
                except (ValueError, UnicodeDecodeError):
                    pass

    all_orgs = set(by_club.keys()) | {key[0] for key in normalized}
    for org_id in sorted(all_orgs):
        club = by_club.setdefault(org_id, {})
        staff: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        by_name_season: Dict[Tuple[str, Any, str], List[Tuple[Any, ...]]] = defaultdict(list)
        for row in club.get("staff") or ():
            if isinstance(row, dict):
                r_code = normalize_coach_role_code(
                    row.get("listed_role_raw") or row.get("league_listed_role") or row.get("role")
                )
                id_tok = row.get("person_uid") or row.get("person_name") or row.get("name")
                key = (org_id, row.get("season"), id_tok, r_code)
                staff[key] = _merge_facet_entry(staff[key], row) if key in staff else dict(row)
                nm_tok = str(row.get("person_name") or row.get("name") or "").strip().casefold()
                if nm_tok and key not in by_name_season[(org_id, row.get("season"), nm_tok)]:
                    by_name_season[(org_id, row.get("season"), nm_tok)].append(key)
        for key, row in normalized.items():
            if key[0] != org_id:
                continue
            if key in staff:
                staff[key] = _merge_facet_entry(staff[key], row)
            else:
                nm_tok = str(row.get("person_name") or "").strip().casefold()
                row_uid = str(row.get("person_uid") or "").strip()
                alt_keys = by_name_season.get((org_id, row.get("season"), nm_tok), [])
                matched_alt = next(
                    (
                        ak for ak in alt_keys
                        if not (
                            row_uid
                            and str(staff[ak].get("person_uid") or "").strip()
                            and str(staff[ak].get("person_uid") or "").strip() != row_uid
                        )
                        and (
                            ak[3] == key[3]
                            or (not _non_empty_val(staff[ak].get("league_listed_role")) and not _non_empty_val(staff[ak].get("listed_role_raw")))
                        )
                    ),
                    None,
                )
                if matched_alt is not None:
                    staff[matched_alt] = _merge_facet_entry(staff[matched_alt], row)
                else:
                    staff[key] = dict(row)
        club["staff"] = list(staff.values())
    deduplicate_coach_role_facets_and_guard_players(facets)
    write_json(staging / "coach_role_facets.json", facets)


def _stats_inputs(files, *, collector=None):
    seasons, games = [], []
    for name, blob in sorted(files.items()):
        path = Path(name)
        if path.suffix not in {".json", ".jsonl"} or _should_skip_source_rel(name):
            continue
        career = path.stem == "career_stats"
        if collector is not None and career != collector:
            continue
        if len(path.parts) == 1 and (career or path.stem.startswith("season_stats")):
            for item in _parse_json_or_jsonl_bytes(blob):
                if isinstance(item, Mapping) and ("season_stats" in item or "game_logs" in item):
                    if isinstance(item.get("season_stats"), list):
                        seasons.extend(r for r in item["season_stats"] if isinstance(r, Mapping))
                    if isinstance(item.get("game_logs"), list):
                        games.extend(r for r in item["game_logs"] if isinstance(r, Mapping))
                else:
                    seasons.append(item)
        elif path.parent == Path("game_logs"):
            games.extend(_parse_json_or_jsonl_bytes(blob))
    return seasons, games


def _project_stats(
    source, history, previous, persons, organizations, identity_links, revocations, deletions,
    *, uid_remap: Mapping[str, str] = (),
):
    prior = _stats_inputs(_old_business(previous))
    historical = [_stats_inputs(item.files, collector=False) for item in history]
    strict_history = [_stats_inputs(item.files, collector=True) for item in history]
    if source.manifest_sha is None:
        historical.append(_stats_inputs(source.files, collector=False))
        latest = _stats_inputs(source.files, collector=True)
    else:
        latest = _stats_inputs(source.files)
    legacy = [rewrite_rows_uid([row for tables in historical for row in tables[index]], dict(uid_remap)) for index in (0, 1)]
    collector = [rewrite_rows_uid([row for tables in [*strict_history, latest] for row in tables[index]], dict(uid_remap)) for index in (0, 1)]
    prior = (rewrite_rows_uid(prior[0], dict(uid_remap)), rewrite_rows_uid(prior[1], dict(uid_remap)))
    historical_rows = _normalize_and_bridge_stats_records(*legacy, persons, organizations, identity_links)
    prior_rows = _normalize_and_bridge_stats_records(
        *prior, persons, organizations, identity_links, allow_name_bridge=False,
    )
    incoming = _normalize_and_bridge_stats_records(
        *collector, persons, organizations, identity_links, allow_name_bridge=False,
    )

    org_by_team = {}
    for org in organizations:
        oid = org.get("organization_id")
        for value in (oid, org.get("cba_team_id"), org.get("canonical_name"), org.get("short_name")):
            if value and oid:
                org_by_team[str(value)] = oid

    aliases_by_target: dict[str, set[str]] = defaultdict(set)
    for src_u, dst_u in uid_remap.items():
        aliases_by_target[dst_u].add(src_u)

    outputs, audit = [], []
    for index, domain in enumerate(("season_stats", "game_logs")):
        candidates = [*prior_rows[index], *historical_rows[index],
                      *(row for row in incoming[index] if row.get("person_uid"))]
        for row in candidates:
            if not row.get("person_uid"):
                row["unresolved_refresh_identity"] = True

        def record_key(row):
            return row.get("record_id") or identifier_hash(row)

        def disposition(kind, key, reason, target=None, *, person_uid=None, organization_id=None):
            entry = dict(domain=domain, disposition=kind, source_keys=[key], target_key=target, reason=reason)
            if person_uid:
                entry["person_uid"] = person_uid
            if organization_id:
                entry["organization_id"] = organization_id
            audit.append(entry)

        admitted = []
        for row in candidates:
            identifier = record_key(row)
            orgs = {org_by_team.get(str(row.get(field))) for field in ("organization_id", "team_id", "club")}
            puid = row.get("person_uid")
            match_ids = [cand for cand in (identifier, puid, *aliases_by_target.get(puid, ()), "*") if cand]
            operations = [
                op for op in [*deletions, *revocations]
                if any(applies(op, domain, mid, orgs) for mid in match_ids)
            ]
            if operations:
                restricted = any("channels" in op for op in operations)
                disposition(
                    "RESTRICTED" if restricted else "WITHDRAWN",
                    identifier,
                    "PUBLIC_RIGHTS_REVOKED" if restricted else "SOURCE_DELETED",
                    person_uid=str(puid or "").strip() or None,
                    organization_id=next((str(o) for o in orgs if o), None),
                )
            else:
                admitted.append(row)

        merges = []
        result = deduplicate_stats(admitted, games=index == 1, merges=merges)
        for original, replacement in merges:
            disposition("MERGED", record_key(original), "EQUIVALENT_STATS_GRAIN", record_key(replacement))
        old = {record_key(row): row for row in prior[index]}
        for row in result:
            key = record_key(row)
            if key in old:
                unchanged = old[key] == row
                disposition("RETAINED" if unchanged else "UPDATED", key,
                            "SAME_RECORD" if unchanged else "NORMALIZED_REVISION", key)
            else:
                disposition("ADDED", key, "HISTORICAL_OR_COLLECTOR_RECORD", key)
        retained = {record_key(row) for row in prior_rows[index]}
        for row in prior[index]:
            key = record_key(row)
            if row.get("record_id") and key not in retained:
                disposition("WITHDRAWN", key, "IDENTITY_UNMERGED")
        outputs.append(result)
    return outputs[0], outputs[1], audit

def _synthesize_retired_jerseys_into_honors(
    staging: Path,
    club_honors_doc: Optional[Dict[str, Any]],
    organizations: Sequence[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Incrementally merge verified retired_jerseys_sourced.jsonl rows into club_honors.json."""
    sourced_path = next((p for p in (staging / "retired_jerseys_sourced.jsonl", staging / "data" / "retired_jerseys_sourced.jsonl") if p.is_file()), staging / "retired_jerseys_sourced.jsonl")
    if not sourced_path.is_file():
        return club_honors_doc
    rows = _parse_json_or_jsonl_bytes(sourced_path.read_bytes())
    if not rows:
        return club_honors_doc

    from ..club_registry import ClubRegistry
    registry = ClubRegistry(organizations=organizations) if organizations else ClubRegistry.builtin()
    org_names = {
        str(o.get("organization_id") or "").strip(): str(o.get("canonical_name") or o.get("short_name") or "")
        for o in organizations
        if isinstance(o, Mapping) and o.get("organization_id")
    }

    doc: Dict[str, Any] = dict(club_honors_doc) if isinstance(club_honors_doc, Mapping) else {
        "schema": "cba-kb.club-honors.v1",
        "clubs": {},
        "summary": {},
    }
    clubs_map: Dict[str, Any] = dict(doc.get("clubs") or {}) if isinstance(doc.get("clubs"), Mapping) else {}
    added_count = 0

    for row in rows:
        if not isinstance(row, Mapping):
            continue
        url = str(row.get("source_url") or "").strip()
        raw_sha = str(row.get("raw_sha256") or "").strip()
        jersey_num = str(row.get("jersey_number") or "").strip()
        player_name = str(row.get("player_name") or "").strip()
        explicit_quote = str(row.get("quote_span") or "").strip()
        explicit_note = str(row.get("note") or "").strip()
        if not explicit_quote:
            if not (str(row.get("schema") or "").strip() == "cba-kb.retired-jersey-sourced.v1" and "quote_span" not in row and explicit_note):
                continue
        effective_quote = explicit_quote or explicit_note
        if _url_host(url) is None or not _HEX64_RE_REFRESH.fullmatch(raw_sha) or not jersey_num or not player_name or not effective_quote:
            continue
        raw_org = str(row.get("organization_id") or row.get("club") or row.get("club_name") or "").strip()
        if not raw_org:
            continue
        res = registry.resolve_strict(raw_org)
        oid = res.organization_id if (res.status == "RESOLVED" and res.organization_id) else raw_org
        if not oid.startswith("ORG-"):
            continue
        club_entry = dict(clubs_map.get(oid) or {
            "organization_id": oid,
            "canonical_club_name": org_names.get(oid, oid),
            "championship_count": 0,
            "championships": [],
            "major_individual_awards": [],
            "retired_jerseys": [],
        })
        existing_rj = list(club_entry.get("retired_jerseys") or ())
        seen_rj = {
            (str(x.get("jersey_number") or "").strip(), str(x.get("player_name") or "").strip())
            for x in existing_rj
            if isinstance(x, Mapping)
        }
        if (jersey_num, player_name) not in seen_rj:
            existing_rj.append({
                "jersey_number": jersey_num,
                "player_name": player_name,
                "note": explicit_note or effective_quote,
                "quote_span": effective_quote,
                "source_url": url,
                "raw_sha256": raw_sha,
            })
            club_entry["retired_jerseys"] = existing_rj
            clubs_map[oid] = club_entry
            added_count += 1

    if added_count > 0 or sourced_path.is_file():
        doc["clubs"] = clubs_map
        summary_block = dict(doc.get("summary") or {}) if isinstance(doc.get("summary"), Mapping) else {}
        total_rj = sum(
            len(c.get("retired_jerseys") or ())
            for c in clubs_map.values()
            if isinstance(c, Mapping)
        )
        summary_block["sourced_retired_jerseys_count"] = max(
            int(summary_block.get("sourced_retired_jerseys_count") or 0),
            total_rj,
        )
        doc["summary"] = summary_block
        atomic(staging / "club_honors.json", json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8"))
    return doc


def _synthesize_historical_head_coaches_into_honors(
    staging: Path,
    club_honors_doc: Optional[Dict[str, Any]],
    organizations: Sequence[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Incrementally merge verified historical_head_coaches_sourced.jsonl rows into club_honors.json."""
    sourced_path = next((p for p in (staging / "historical_head_coaches_sourced.jsonl", staging / "data" / "historical_head_coaches_sourced.jsonl") if p.is_file()), staging / "historical_head_coaches_sourced.jsonl")
    if not sourced_path.is_file():
        return club_honors_doc
    rows = _parse_json_or_jsonl_bytes(sourced_path.read_bytes())
    if not rows:
        return club_honors_doc

    from ..club_registry import ClubRegistry
    registry = ClubRegistry(organizations=organizations) if organizations else ClubRegistry.builtin()
    org_names = {
        str(o.get("organization_id") or "").strip(): str(o.get("canonical_name") or o.get("short_name") or "")
        for o in organizations
        if isinstance(o, Mapping) and o.get("organization_id")
    }

    doc: Dict[str, Any] = dict(club_honors_doc) if isinstance(club_honors_doc, Mapping) else {
        "schema": "cba-kb.club-honors.v1",
        "clubs": {},
        "summary": {},
    }
    clubs_map: Dict[str, Any] = dict(doc.get("clubs") or {}) if isinstance(doc.get("clubs"), Mapping) else {}
    added_count = 0

    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw_sha = str(row.get("raw_sha256") or "").strip()
        quote_span = str(row.get("quote_span") or "").strip()
        coach_name = str(row.get("coach_name") or "").strip()
        url = str(row.get("source_url") or "").strip()
        if _url_host(url) is None or not _HEX64_RE_REFRESH.fullmatch(raw_sha) or not quote_span or not coach_name:
            continue
        raw_org = str(row.get("organization_id") or row.get("club") or row.get("club_name") or "").strip()
        if not raw_org:
            continue
        res = registry.resolve_strict(raw_org)
        oid = res.organization_id if (res.status == "RESOLVED" and res.organization_id) else raw_org
        if not oid.startswith("ORG-"):
            continue
        club_entry = dict(clubs_map.get(oid) or {
            "organization_id": oid,
            "canonical_club_name": org_names.get(oid, oid),
            "championship_count": 0,
            "championships": [],
            "major_individual_awards": [],
            "retired_jerseys": [],
            "historical_head_coaches": [],
        })
        existing_hhc = list(club_entry.get("historical_head_coaches") or ())
        seen_hhc = {
            (
                str(x.get("coach_name") or "").strip(),
                str(x.get("tenure_season_start") or "").strip(),
                str(x.get("tenure_season_end") or "").strip(),
            )
            for x in existing_hhc
            if isinstance(x, Mapping)
        }
        key = (
            coach_name,
            str(row.get("tenure_season_start") or "").strip(),
            str(row.get("tenure_season_end") or "").strip(),
        )
        if key not in seen_hhc:
            existing_hhc.append({
                "record_id": row.get("record_id"),
                "organization_id": oid,
                "coach_name": coach_name,
                "person_uid": row.get("person_uid"),
                "tenure_season_start": row.get("tenure_season_start"),
                "tenure_season_end": row.get("tenure_season_end"),
                "role_code": str(row.get("role_code") or "HEAD_COACH").strip().upper(),
                "quote_span": quote_span,
                "source_url": url or None,
                "raw_sha256": raw_sha,
                "source_page": row.get("source_page"),
            })
            club_entry["historical_head_coaches"] = existing_hhc
            clubs_map[oid] = club_entry
            added_count += 1

    if added_count > 0 or sourced_path.is_file():
        doc["clubs"] = clubs_map
        summary_block = dict(doc.get("summary") or {}) if isinstance(doc.get("summary"), Mapping) else {}
        summary_block["sourced_historical_head_coaches_count"] = sum(
            len(c.get("historical_head_coaches") or ())
            for c in clubs_map.values()
            if isinstance(c, Mapping)
        )
        doc["summary"] = summary_block
        atomic(staging / "club_honors.json", json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8"))
    return doc


def deduplicate_coach_role_facets_and_guard_players(
    facets_doc: Dict[str, Any],
    *,
    master_rows: Sequence[Mapping[str, Any]] = (),
) -> bool:
    """REQ-273 E2: Secondary lossless staff dedup + active-player concurrent coach role guard.

    Returns True if facets_doc was mutated.
    """
    if not isinstance(facets_doc, dict) or not isinstance(facets_doc.get("clubs"), dict):
        return False

    def _non_empty(v: Any) -> bool:
        s = str(v or "").strip()
        return bool(s) and s.upper() != "OBSERVED_EMPTY"

    inactive_st = {"CANCELLED", "CANCELED", "DELETED", "REVOKED", "UNREGISTERED", "WAIVED", "TRANSFERRED", "INACTIVE"}
    active_uids: Dict[Tuple[str, str], set[str]] = defaultdict(set)
    active_name_uids: Dict[Tuple[str, str, str], set[str]] = defaultdict(set)
    active_uidless_names: Dict[Tuple[str, str], set[str]] = defaultdict(set)
    for mr in master_rows or ():
        if not isinstance(mr, Mapping):
            continue
        if mr.get("is_current_active") is False:
            continue
        st = str(mr.get("status") or mr.get("registration_status") or "").strip().upper()
        if st in inactive_st:
            continue
        oid = str(mr.get("organization_id") or "").strip()
        sea = str(mr.get("season") or "").strip()
        if not oid:
            continue
        st_code = str(mr.get("status_code") or "").strip().upper()
        if st_code in inactive_st:
            continue
        uid = str(mr.get("person_uid") or mr.get("player_uid") or "").strip()
        if uid:
            active_uids[(oid, sea)].add(uid)
        for nk in ("player_name", "canonical_name", "player_zh", "name"):
            nm = str(mr.get(nk) or "").strip().casefold()
            if nm:
                if uid:
                    active_name_uids[(oid, sea, nm)].add(uid)
                else:
                    active_uidless_names[(oid, sea)].add(nm)

    def _merge_two(base: Mapping[str, Any], inc: Mapping[str, Any]) -> Dict[str, Any]:
        merged = dict(base)
        for k, v in inc.items():
            if v is not None and (not isinstance(v, str) or _non_empty(v)):
                if not _non_empty(merged.get(k)):
                    merged[k] = v
                elif k in ("role", "listed_role_raw", "league_listed_role") and not _non_empty(base.get(k)):
                    merged[k] = v
        for keep_k in (
            "person_uid",
            "league_listed_role",
            "club_appointed_role",
            "gameday_acting_role",
            "discrepancy_code",
            "discrepancy_explanation",
            "evidence_refs",
            "source_url",
        ):
            if _non_empty(base.get(keep_k)) and not _non_empty(merged.get(keep_k)):
                merged[keep_k] = base[keep_k]
            elif _non_empty(inc.get(keep_k)) and not _non_empty(merged.get(keep_k)):
                merged[keep_k] = inc[keep_k]
        merged_refs: List[Any] = []
        seen_ref_keys: set[str] = set()
        for src_refs in (base.get("evidence_refs"), inc.get("evidence_refs")):
            if isinstance(src_refs, list):
                for ref in src_refs:
                    rkey = json.dumps(ref, sort_keys=True, ensure_ascii=False) if isinstance(ref, (dict, list)) else str(ref)
                    if rkey not in seen_ref_keys:
                        seen_ref_keys.add(rkey)
                        merged_refs.append(ref)
        if merged_refs:
            merged["evidence_refs"] = merged_refs
        if base.get("has_institutional_discrepancy") or inc.get("has_institutional_discrepancy"):
            merged["has_institutional_discrepancy"] = True
        return merged

    mutated = False
    for org_id, club_data in facets_doc["clubs"].items():
        if not isinstance(club_data, dict) or not isinstance(club_data.get("staff"), list):
            continue
        orig_staff = club_data["staff"]
        club_default_season = str(club_data.get("season") or "").strip()
        merged_rows: List[Dict[str, Any]] = []
        uid_index: Dict[Tuple[str, str], int] = {}
        name_index: Dict[Tuple[str, str], int] = {}

        for raw in orig_staff:
            if not isinstance(raw, Mapping):
                continue
            row = dict(raw)
            sea = str(row.get("season") or club_default_season).strip()
            uid = str(row.get("person_uid") or "").strip()
            nm = str(row.get("person_name") or row.get("name") or "").strip().casefold()

            # Guard: active domestic player concurrently serving on staff cannot be promoted to HEAD_COACH
            # unless an explicit head coach appointment is present.
            # Confirmed UIDs never collide by name with a different confirmed UID (N01).
            key_pairs = [(org_id, sea)] + ([(org_id, "")] if not sea else [])
            if uid:
                is_active_player = any(uid in active_uids.get(kp, set()) for kp in key_pairs) or (
                    bool(nm)
                    and any(
                        nm in active_uidless_names.get(kp, set())
                        and len(active_name_uids.get((kp[0], kp[1], nm), set()) - {uid}) == 0
                        for kp in key_pairs
                    )
                )
            else:
                is_active_player = bool(nm) and any(
                    (
                        nm in active_uidless_names.get(kp, set())
                        and len(active_name_uids.get((kp[0], kp[1], nm), set())) <= 1
                    )
                    or len(active_name_uids.get((kp[0], kp[1], nm), set())) == 1
                    for kp in key_pairs
                )
            if is_active_player and not row.get("explicit_head_coach_appointment"):
                r_code = normalize_coach_role_code(
                    row.get("role") or row.get("listed_role_raw") or row.get("league_listed_role")
                )
                if r_code == "HEAD_COACH":
                    row["role"] = "ASSISTANT_COACH"
                    row["listed_role_raw"] = display_role_zh("ASSISTANT_COACH")
                    row["league_listed_role"] = display_role_zh("ASSISTANT_COACH")
                    if str(row.get("club_appointed_role") or "").strip().upper() == "HEAD_COACH":
                        row["club_appointed_role"] = "ASSISTANT_COACH"
                    mutated = True

            target_idx: Optional[int] = None
            if uid and (sea, uid) in uid_index:
                target_idx = uid_index[(sea, uid)]
            elif nm and (sea, nm) in name_index:
                cand_idx = name_index[(sea, nm)]
                cand_uid = str(merged_rows[cand_idx].get("person_uid") or "").strip()
                if not (uid and cand_uid and uid != cand_uid):
                    target_idx = cand_idx

            if target_idx is not None:
                merged_rows[target_idx] = _merge_two(merged_rows[target_idx], row)
                new_uid = str(merged_rows[target_idx].get("person_uid") or "").strip()
                if new_uid:
                    uid_index[(sea, new_uid)] = target_idx
                if nm:
                    name_index[(sea, nm)] = target_idx
                mutated = True
            else:
                new_idx = len(merged_rows)
                merged_rows.append(row)
                if uid:
                    uid_index[(sea, uid)] = new_idx
                if nm:
                    name_index[(sea, nm)] = new_idx

        if len(merged_rows) != len(orig_staff) or merged_rows != orig_staff:
            club_data["staff"] = merged_rows
            mutated = True
    return mutated
