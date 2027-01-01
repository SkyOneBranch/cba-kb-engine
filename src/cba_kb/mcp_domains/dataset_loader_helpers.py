"""Dataset file-map loader helper for KnowledgeDataset (ENG-298-E1 refactor)."""
from __future__ import annotations
import copy
import gc
import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from ..club_registry import ClubRegistry
from ..common import canonical_json_bytes
from ..demand_ledger import DEMAND_LEDGER_SCHEMA, load_demand_ledger, normalize_demand_receipts
from ..identity_links import EVIDENCE_RECEIPT, HEX_DIGEST, IdentityLinks, SYSTEMS, evidence_verified, jsonl_rows
from ..known_time import HistoricalCutoff, parse_as_of
from ..official_events import OfficialEvents
from ..mcp_auth import AuthContext, tier_allows_internal, tier_visibility
from .definitions import (
    DEFAULT_MAX_COMPRESSED_BYTES,
    DEFAULT_MAX_EXTRACTED_BYTES,
    DEFAULT_MAX_MEMBERS,
    DEFAULT_PUBLIC_GAME_LOGS_CAP,
    TIERED_TOOL_DEFINITIONS,
    _HISTORICAL_TOOLS,
    _INTERNAL_FILE_EXT_RE,
    _INTERNAL_MARKER_SUBSTRINGS,
)
from .entity_and_roster import _EntityAndRosterMixin
from .games_and_dossier import _GamesAndDossierMixin
from .stats_bridge import (
    _ActiveRosterDict,
    _is_forbidden_bundle_path,
    _normalize_and_bridge_stats_records,
    _normalize_text,
    _parse_csv_bytes,
    _parse_json_bytes,
    _parse_json_or_jsonl_bytes,
    _validate_tar_member_name,
)
from .tier_guardrails import _sanitize_value_for_tier, record_visible_to_tier, stat_visible_to_tier
from .analytics_and_packs import _AnalyticsAndPacksMixin
from .dataset_optional_domains import (
    TRACKED_DATASET_ATTRS,
    bridge_active_foreign_rows_to_persons,
    wrap_tracked_container,
    extract_optional_domain_rows,
    extract_verified_bundle_tarball_files,
    parse_core_dataset_files,
    populate_person_pinyin_indexes,
    query_dataset_injury_events,
)
from .verification_and_search import _VerificationAndSearchMixin

def build_dataset_from_file_map(
    cls,
    files: Mapping[str, bytes],
    *,
    demand_ledger_path: Optional[Path | str] = None,
    audited_shards: bool = False,
    chunks_manifest_attested: bool = False,
    from_engine_shard: Optional[bool] = None,
) -> "KnowledgeDataset":
    _core = parse_core_dataset_files(files)
    persons, bio_profiles, organizations = _core["persons"], _core["bio_profiles"], _core["organizations"]
    master_rows, foreign_rows = _core["master_rows"], _core["foreign_rows"]
    season_stats, game_logs, stories = _core["season_stats"], _core["game_logs"], _core["stories"]
    roster_ledger, registration_time_slices = _core["roster_ledger"], _core["registration_time_slices"]
    coach_role_facets, overseas_tenures, youth_tenures = _core["coach_role_facets"], _core["overseas_tenures"], _core["youth_tenures"]
    coverage_ledger, operational_checkpoint = _core["coverage_ledger"], _core["operational_checkpoint"]
    shenzhen_pilot_context, club_contexts = _core["shenzhen_pilot_context"], _core["club_contexts"]
    social_profiles, social_posts, pinyin_lookup = _core["social_profiles"], _core["social_posts"], _core["pinyin_lookup"]
    club_season_standings, club_honors = _core["club_season_standings"], _core["club_honors"]
    evidence_docs, changes_ledger = _core["evidence_docs"], _core["changes_ledger"]
    match_results, physical_combine_metrics = _core["match_results"], _core["physical_combine_metrics"]
    content_envelopes, news_articles = _core["content_envelopes"], _core["news_articles"]

    from ..file_handoff import original_digest

    verified = frozenset()
    if audited_shards and EVIDENCE_RECEIPT in files:
        entries = json.loads(files[EVIDENCE_RECEIPT])
        if not isinstance(entries, list) or not all(isinstance(entry, str) and HEX_DIGEST.fullmatch(entry) for entry in entries):
            raise ValueError("INVALID_ORIGINALS_RECEIPT")
        verified = frozenset(entries)
    v_shas = {
        original_digest(k)
        for k, b in files.items()
        if k.startswith("evidence/") and original_digest(k) and hashlib.sha256(b).hexdigest() == original_digest(k)
    }
    if not audited_shards or evidence_docs is None:
        from ..evidence_search import build_evidence_corpus_records

        ev_rows = _parse_json_or_jsonl_bytes(files["official_events.jsonl"]) if "official_events.jsonl" in files else []
        ev_chunks = _parse_json_or_jsonl_bytes(files["evidence_chunks.jsonl"]) if "evidence_chunks.jsonl" in files else []
        rev_rows: List[Mapping[str, Any]] = []
        for _rk in ("public_rights_revocations.jsonl", "revocations.jsonl"):
            if _rk in files:
                rev_rows.extend(r for r in _parse_json_or_jsonl_bytes(files[_rk]) if isinstance(r, Mapping))
        del_rows: List[Mapping[str, Any]] = []
        for _dk in ("source_deletions.jsonl", "deletions.jsonl"):
            if _dk in files:
                del_rows.extend(r for r in _parse_json_or_jsonl_bytes(files[_dk]) if isinstance(r, Mapping))
        has_rev_control = any(k in files for k in ("public_rights_revocations.jsonl", "revocations.jsonl"))
        has_del_control = any(k in files for k in ("source_deletions.jsonl", "deletions.jsonl"))
        is_engine_shard = (
            bool(from_engine_shard)
            if from_engine_shard is not None
            else any(
                k in files
                for k in (
                    "operational_checkpoint.json",
                    "changes_ledger.json",
                    "shard_manifest.json",
                    "attested_evidence_chunks.json",
                )
            )
        )
        controls_complete = (has_rev_control and has_del_control) if is_engine_shard else True
        if is_engine_shard:
            attested_fps: set[str] = set()
            if audited_shards and controls_complete and "attested_evidence_chunks.json" in files:
                try:
                    parsed_att = json.loads(files["attested_evidence_chunks.json"].decode("utf-8"))
                    if isinstance(parsed_att, list) and all(
                        isinstance(x, str) and HEX_DIGEST.fullmatch(x) for x in parsed_att
                    ):
                        attested_fps = set(parsed_att)
                except (UnicodeDecodeError, ValueError):
                    attested_fps = set()
            ev_chunks_for_build: List[Any] = [
                {
                    **dict(r),
                    "_manifest_attested": (
                        hashlib.sha256(canonical_json_bytes(dict(r))).hexdigest() in attested_fps
                    ),
                }
                if isinstance(r, Mapping)
                else r
                for r in ev_chunks
            ]
            chunks_attested = False
        else:
            ev_chunks_for_build = list(ev_chunks)
            chunks_attested = bool((audited_shards or chunks_manifest_attested) and controls_complete)
        cp_attested_shas = (
            {
                str(s).strip().lower()
                for s in (operational_checkpoint.get("verified_evidence_shas") or ())
                if isinstance(s, str) and len(s.strip()) == 64
            }
            if audited_shards
            else set()
        )
        evidence_docs = build_evidence_corpus_records(
            stories=stories,
            official_events_rows=ev_rows,
            evidence_files=files,
            club_honors=club_honors,
            verified_shas=(v_shas | cp_attested_shas),
            validated_rows=verified,
            revocations=rev_rows,
            deletions=del_rows,
            evidence_chunks=ev_chunks_for_build,
            chunks_manifest_attested=chunks_attested,
        )

    from .stats_bridge import deduplicate_game_log_rows

    _off_ev_obj = OfficialEvents(files, verified)
    _opt = extract_optional_domain_rows(files, official_events=_off_ev_obj)
    game_logs = deduplicate_game_log_rows(game_logs, _opt["cross_season_game_logs"])
    from .domain_freshness import extract_health_and_quarantined_from_files
    _sh_doc, _qg_rows = extract_health_and_quarantined_from_files(files, jsonl_parser=jsonl_rows)
    dataset = cls(
        persons=persons,
        bio_profiles=bio_profiles,
        organizations=organizations,
        master_rows=master_rows,
        foreign_rows=foreign_rows,
        pinyin_lookup=pinyin_lookup or None,
        active_status_reconcile_signals=_opt["active_status_reconcile_signals"] or None,
        club_season_standings=club_season_standings,
        club_honors=club_honors,
        evidence_docs=evidence_docs,
        _from_disk_cache=True,
        changes_ledger=changes_ledger,
        season_stats=season_stats,
        game_logs=game_logs,
        stories=stories,
        roster_ledger=roster_ledger,
        registration_time_slices=registration_time_slices,
        coach_role_facets=coach_role_facets,
        overseas_tenures=overseas_tenures,
        youth_tenures=youth_tenures,
        coverage_ledger=coverage_ledger,
        operational_checkpoint=operational_checkpoint,
        shenzhen_pilot_context=shenzhen_pilot_context,
        club_contexts=club_contexts,
        social_profiles=social_profiles,
        social_posts=social_posts,
        demand_ledger_path=demand_ledger_path,
        identity_links=IdentityLinks(files, verified) if "identity_links.jsonl" in files or "identity_unmerge_ledger.jsonl" in files else None,
        official_events=_off_ev_obj,
        supports_official_events=(
            "official_events.jsonl" in files or bool(operational_checkpoint.get("official_events_enabled"))
            or any(bool(context.get("seasons")) for context in club_contexts.values())
        ),
        rulesets=[
            row for row in jsonl_rows(files.get("ruleset_versions.jsonl", b""))
            if (
                evidence_verified(files, row, "evidence_sha256", verified)
                or evidence_verified(files, row, "raw_sha256", verified)
                or bool(row.get("policy_id"))
                or bool(row.get("ruleset_id"))
            )
        ],
        match_results=match_results,
        physical_combine_metrics=physical_combine_metrics,
        person_relationships=_opt["person_relationships"],
        foreigner_origins=_opt["foreigner_origins"],
        retired_jerseys_sourced=_opt["retired_jerseys_sourced"],
        historical_head_coaches_sourced=_opt["historical_head_coaches_sourced"],
        unified_captures=_opt["unified_captures"],
        resolver_decisions=_opt["resolver_decisions"],
        unmerge_rows=_opt["unmerge_rows"],
        withheld_anomalies=_opt["withheld_anomalies"],
        content_envelopes=content_envelopes,
        news_articles=news_articles,
        grassroots_registrations_2025=_opt["grassroots_registrations_2025"],
        external_entity_ids=_opt["external_entity_ids"],
        roster_change_events=_opt["roster_change_events"],
        injury_availability_events=_opt["injury_availability_events"],
        raw_injury_availability_events=_opt["raw_injury_availability_events"],
        _has_v33_injury_extension=_opt["has_v33_injury_extension"],
        verified_evidence_shas=(
            v_shas | {
                str(s).strip().lower()
                for s in (operational_checkpoint.get("verified_evidence_shas") or ())
                if isinstance(s, str) and len(s.strip()) == 64
            }
            if audited_shards
            else v_shas
        ),
        published_projection_view=(
            json.loads(files["published_projection_view.json"].decode("utf-8"))
            if "published_projection_view.json" in files
            else None
        ),
        canonical_facts=(
            (lambda obj: obj.get("facts", obj) if isinstance(obj, dict) else obj)(
                json.loads(files["canonical_facts.json"].decode("utf-8"))
            )
            if "canonical_facts.json" in files
            else None
        ),
        materialized_analytics=(
            json.loads(files["materialized_analytics_v1.json"].decode("utf-8"))
            if "materialized_analytics_v1.json" in files
            else None
        ),
        source_health=_sh_doc,
        quarantined_games=_qg_rows,
    )

    dataset.audited_shards = bool(audited_shards)
    if audited_shards and "demand_receipts.jsonl" in files:
        dataset.published_demands = [
            row for row in jsonl_rows(normalize_demand_receipts(files["demand_receipts.jsonl"]))
            if row["stage"] == "PUBLISHED" and row["status"] == "SUCCEEDED" and row.get("result_ref")
        ]
    return dataset
