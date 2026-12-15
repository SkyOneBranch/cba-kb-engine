"""KnowledgeDataset core loader and MCP tool dispatcher (REQ-269 M2)."""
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
from .verification_and_search import _VerificationAndSearchMixin


class KnowledgeDataset(_EntityAndRosterMixin, _GamesAndDossierMixin, _VerificationAndSearchMixin, _AnalyticsAndPacksMixin):
    """Read-only tiered knowledge dataset loaded from directory, shards, or bundle tarball."""

    def __init__(
        self,
        *,
        persons: List[Dict[str, Any]],
        bio_profiles: Dict[str, Dict[str, Any]],
        organizations: List[Dict[str, Any]],
        master_rows: Optional[List[Dict[str, Any]]] = None,
        season_stats: List[Dict[str, Any]],
        game_logs: List[Dict[str, Any]],
        stories: List[Dict[str, Any]],
        roster_ledger: List[Dict[str, Any]],
        registration_time_slices: List[Dict[str, Any]],
        coach_role_facets: Dict[str, Any],
        overseas_tenures: List[Dict[str, Any]],
        youth_tenures: List[Dict[str, Any]],
        coverage_ledger: Dict[str, Any],
        operational_checkpoint: Dict[str, Any],
        shenzhen_pilot_context: Dict[str, Any],
        club_contexts: Optional[Dict[str, Dict[str, Any]]] = None,
        social_profiles: Optional[List[Dict[str, Any]]] = None,
        social_posts: Optional[List[Dict[str, Any]]] = None,
        demand_ledger_path: Optional[Path | str] = None,
        identity_links: IdentityLinks | None = None,
        official_events: OfficialEvents | None = None,
        rulesets: Sequence[Mapping] = (),
        supports_official_events: bool = False,
        published_projection_view: Optional[Dict[str, Any]] = None,
        canonical_facts: Optional[List[Dict[str, Any]]] = None,
        foreign_rows: Optional[List[Dict[str, Any]]] = None,
        pinyin_lookup: Optional[Mapping[str, Any]] = None,
        active_status_reconcile_signals: Optional[Mapping[str, Any]] = None,
        club_season_standings: Optional[List[Dict[str, Any]]] = None,
        club_honors: Optional[Mapping[str, Any]] = None,
        evidence_docs: Optional[List[Dict[str, Any]]] = None,
        changes_ledger: Optional[Mapping[str, Any]] = None,
        match_results: Optional[List[Dict[str, Any]]] = None,
        physical_combine_metrics: Optional[List[Dict[str, Any]]] = None,
        person_relationships: Optional[List[Dict[str, Any]]] = None,
        resolver_decisions: Optional[List[Dict[str, Any]]] = None,
        unmerge_rows: Optional[List[Dict[str, Any]]] = None,
        withheld_anomalies: Optional[List[Dict[str, Any]]] = None,
        verified_evidence_shas: Optional[Set[str]] = None,
        content_envelopes: Optional[List[Dict[str, Any]]] = None,
        news_articles: Optional[List[Dict[str, Any]]] = None,
        grassroots_registrations_2025: Optional[List[Dict[str, Any]]] = None,
        external_entity_ids: Optional[Mapping[str, Mapping[str, Any]]] = None,
        roster_change_events: Optional[List[Dict[str, Any]]] = None,
        _from_disk_cache: bool = False,
    ) -> None:
        # Deduplicate persons by person_uid so cross-club shards never split lifetime PERS-*
        dedup_persons: List[Dict[str, Any]] = []
        person_by_uid: Dict[str, Dict[str, Any]] = {}
        for p in persons:
            if not isinstance(p, Mapping):
                continue
            uid = str(p.get("person_uid") or "").strip()
            if not uid:
                dedup_persons.append(dict(p))
                continue
            if uid not in person_by_uid:
                p_copy = copy.deepcopy(dict(p))
                person_by_uid[uid] = p_copy
                dedup_persons.append(p_copy)
            else:
                existing = person_by_uid[uid]
                ex_tenures = existing.setdefault("role_tenures", [])
                for t in p.get("role_tenures") or ():
                    if t not in ex_tenures:
                        ex_tenures.append(copy.deepcopy(t))
                ex_aliases = existing.setdefault("aliases", [])
                for a in p.get("aliases") or ():
                    if a not in ex_aliases:
                        ex_aliases.append(a)

        self.persons = dedup_persons
        self.bio_profiles = bio_profiles
        self.organizations = organizations
        self.master_rows = list(master_rows or [])
        self.foreign_rows = list(foreign_rows or [])
        self.published_projection_view = copy.deepcopy(published_projection_view) if isinstance(published_projection_view, Mapping) else {}
        self.canonical_facts = [copy.deepcopy(dict(f)) for f in (canonical_facts or ()) if isinstance(f, Mapping)]
        norm_season, norm_games = _normalize_and_bridge_stats_records(
            season_stats, game_logs, dedup_persons, organizations, identity_links
        )
        from .stats_bridge import deduplicate_game_log_rows

        norm_games = deduplicate_game_log_rows(norm_games)
        from ..game_stats import compute_match_key_players
        from ..phase2_guardrails import (
            filter_sourced_relationships,
            resolve_grassroots_bridges,
            withhold_and_flag_implausible_official_numbers,
        )
        from ..refresh_inputs import deduplicate_match_results, deduplicate_stats

        norm_games = deduplicate_stats(norm_games, games=True)
        clean_bios, clean_combines, clean_games, auto_anomalies = withhold_and_flag_implausible_official_numbers(
            bio_profiles, physical_combine_metrics or (), norm_games
        )
        self.bio_profiles = clean_bios
        self.season_stats = norm_season
        self.game_logs = clean_games
        self.physical_combine_metrics = clean_combines
        self.person_relationships = filter_sourced_relationships(person_relationships or ())
        self.withheld_anomalies = list(withheld_anomalies or auto_anomalies)
        self.grassroots_bridges = resolve_grassroots_bridges(
            resolver_decisions or (),
            unmerge_rows or (),
            frozenset(verified_evidence_shas or ()),
        )
        self._raw_match_results = [copy.deepcopy(dict(m)) for m in (match_results or ()) if isinstance(m, Mapping)]
        self._raw_physical_combine_metrics = [
            copy.deepcopy(dict(c)) for c in (physical_combine_metrics or ()) if isinstance(c, Mapping)
        ]
        dedup_matches = deduplicate_match_results(self._raw_match_results, organizations=organizations)
        public_games_for_kp = [g for g in self.game_logs if stat_visible_to_tier(g, "public")]
        for m_row in dedup_matches:
            if str(m_row.get("status") or "").strip().upper() == "FINAL":
                m_row["key_players"] = compute_match_key_players(m_row, public_games_for_kp)
        self.match_results = dedup_matches
        self.stories = stories
        self.roster_ledger = roster_ledger
        self.registration_time_slices = registration_time_slices
        self.coach_role_facets = coach_role_facets
        self.overseas_tenures = overseas_tenures
        self.youth_tenures = youth_tenures
        self.coverage_ledger = coverage_ledger
        self.operational_checkpoint = operational_checkpoint
        self.shenzhen_pilot_context = shenzhen_pilot_context
        self.club_contexts = club_contexts if club_contexts is not None else (
            {"ORG-CBA-SHENZHEN": dict(shenzhen_pilot_context)} if shenzhen_pilot_context else {}
        )
        self.social_profiles = list(social_profiles or [])
        self.social_posts = list(social_posts or [])
        self.content_envelopes = list(content_envelopes or [])
        self.news_articles = list(news_articles or [])
        self.grassroots_registrations_2025 = list(grassroots_registrations_2025 or [])
        self.external_entity_ids: Dict[str, Dict[str, Any]] = {str(k): dict(v) for k, v in (external_entity_ids or {}).items() if isinstance(v, Mapping)}
        self.roster_change_events: List[Dict[str, Any]] = [dict(r) for r in (roster_change_events or ()) if isinstance(r, Mapping)]
        self._runtime_sqlite_path: Optional[Path] = None
        self._runtime_sqlite_sha256: Optional[str] = None
        self.club_season_standings = list(club_season_standings or [])
        self.club_honors = dict(club_honors or {})
        if demand_ledger_path is not None:
            self.demand_ledger_path: Optional[Path] = Path(demand_ledger_path)
        else:
            env_ledger = os.environ.get("CBA_KB_DEMAND_LEDGER_PATH", "").strip()
            self.demand_ledger_path = Path(env_ledger) if env_ledger else None

        self._person_by_uid = person_by_uid
        self.pinyin_lookup: Dict[str, Any] = copy.deepcopy(dict(pinyin_lookup)) if isinstance(pinyin_lookup, Mapping) else {}
        self.active_status_reconcile_signals: Dict[str, Any] = (
            copy.deepcopy(dict(active_status_reconcile_signals))
            if isinstance(active_status_reconcile_signals, Mapping)
            else {}
        )
        self.club_registry = ClubRegistry(self.organizations, pinyin_lookup=self.pinyin_lookup or None)
        self._person_by_pinyin: Dict[str, List[str]] = {}
        self._person_by_initials: Dict[str, List[str]] = {}
        self._build_person_pinyin_indexes()
        self.by_person_uid: Mapping[str, Dict[str, Any]] = MappingProxyType(person_by_uid)
        self.by_org_id: Mapping[str, Dict[str, Any]] = MappingProxyType(
            {
                str(o.get("organization_id")): o
                for o in self.organizations
                if isinstance(o, Mapping) and o.get("organization_id")
            }
        )
        self.by_org_season: Mapping[Tuple[str, str], Tuple[Dict[str, Any], ...]] = self._build_org_season_index()
        self._demand_miss_counts: Dict[Tuple[str, str], int] = {}
        self.identity_links = identity_links
        self.official_events = official_events or OfficialEvents({})
        self.rulesets = rulesets
        self.supports_official_events = supports_official_events
        self.published_demands: list[dict] = []
        self._loaded_demand_ids: dict[str, set[str]] = {}
        self.shard_manifest_sha256: str | None = None
        self.shard_club_count: int | None = None
        self._cutoff: HistoricalCutoff | None = None
        self._raw_season_stats = season_stats
        self._raw_game_logs = game_logs
        self.changes_ledger: Dict[str, Any] = dict(changes_ledger) if isinstance(changes_ledger, Mapping) else {}
        if evidence_docs is not None:
            _raw_ev_docs: List[Dict[str, Any]] = [dict(d) for d in evidence_docs if isinstance(d, Mapping)]
            if not _from_disk_cache:
                for _ed in _raw_ev_docs:
                    if (
                        _ed.get("schema") != "cba-kb.evidence-doc.v1"
                        and "original_verified" not in _ed
                        and _ed.get("public_export_allowed") is True
                        and str(_ed.get("visibility") or "").strip().lower() == "public_safe"
                        and str(_ed.get("source_url") or "").strip().startswith("https://")
                        and str(_ed.get("origin_source_key") or "").strip()
                    ):
                        _ed["original_verified"] = True
            self.evidence_docs: List[Dict[str, Any]] = _raw_ev_docs
        else:
            from ..evidence_search import build_evidence_corpus_records

            self.evidence_docs = build_evidence_corpus_records(
                stories=self.stories,
                club_honors=self.club_honors,
            )
        # Re-enforce story/event public_export_allowed revocation state onto evidence_docs
        # without stripping authorized non-public tier access when only mcp_public was revoked (F1)
        if self.evidence_docs and self.stories:
            story_by_id: Dict[str, Mapping[str, Any]] = {
                str(st.get("story_id")): st
                for st in self.stories
                if isinstance(st, Mapping) and st.get("story_id")
            }
            for doc in self.evidence_docs:
                st_id = str(doc.get("story_id") or "").strip()
                if st_id and st_id in story_by_id:
                    st_row = story_by_id[st_id]
                    st_vis = str(st_row.get("visibility") or "").strip().lower()
                    vp = st_row.get("visibility_policy")
                    if st_vis == "internal_full":
                        doc["visibility"] = "internal_full"
                        doc["public_export_allowed"] = False
                    elif st_vis == "club_media" and str(doc.get("visibility") or "").lower() == "public_safe":
                        doc["visibility"] = "club_media"
                        doc["public_export_allowed"] = False
                    if (
                        not record_visible_to_tier(st_row, "public")
                        or (isinstance(vp, Mapping) and vp.get("public_export_allowed") is False)
                    ):
                        doc["public_export_allowed"] = False
                        rev_chs = [str(c).strip() for c in (doc.get("revoked_channels") or ()) if str(c).strip()]
                        if "mcp_public" not in rev_chs:
                            rev_chs.append("mcp_public")
                        doc["revoked_channels"] = rev_chs

    def _build_person_pinyin_indexes(self) -> None:
        """Cross-index v0.7.9 `pinyin_lookup.json['persons']` against registered PERS-* identities."""
        persons_pl = self.pinyin_lookup.get("persons") if isinstance(self.pinyin_lookup, Mapping) else None
        if not isinstance(persons_pl, Mapping):
            return
        uids_by_name: Dict[str, List[str]] = {}
        for p in self.persons:
            uid = str(p.get("person_uid") or "").strip()
            if not uid:
                continue
            for nm in (p.get("canonical_name"), *(p.get("aliases") or ())):
                norm_nm = _normalize_text(nm)
                if norm_nm:
                    uids_by_name.setdefault(norm_nm, [])
                    if uid not in uids_by_name[norm_nm]:
                        uids_by_name[norm_nm].append(uid)
        for p_name, entry in persons_pl.items():
            if not isinstance(p_name, str) or not isinstance(entry, Mapping):
                continue
            matched_uids = uids_by_name.get(_normalize_text(p_name), [])
            if not matched_uids:
                continue
            fp = _normalize_text(entry.get("full_pinyin"))
            ini = _normalize_text(entry.get("initials"))
            for uid in matched_uids:
                if fp and len(fp) >= 2:
                    lst = self._person_by_pinyin.setdefault(fp, [])
                    if uid not in lst:
                        lst.append(uid)
                if ini and len(ini) >= 2:
                    lst = self._person_by_initials.setdefault(ini, [])
                    if uid not in lst:
                        lst.append(uid)

    def _build_org_season_index(self) -> Mapping[Tuple[str, str], Tuple[Dict[str, Any], ...]]:
        """Build read-only `(organization_id, season)` index across roster_ledger, master_rows, and foreign_rows."""
        acc: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for source_tag, collection in (
            ("roster_ledger", self.roster_ledger),
            ("master_rows", self.master_rows),
            ("foreign_rows", self.foreign_rows),
        ):
            for row in collection:
                if not isinstance(row, Mapping):
                    continue
                oid_k = str(row.get("organization_id") or "").strip()
                if not oid_k:
                    res_o = self.club_registry.resolve_strict(row.get("club") or row.get("club_official"))
                    if res_o.is_resolved and res_o.organization_id:
                        oid_k = res_o.organization_id
                seas_k = str(row.get("season") or "").strip()
                if oid_k and seas_k:
                    acc.setdefault((oid_k, seas_k), []).append(
                        {"_index_source": source_tag, **row}
                    )
        return MappingProxyType({k: tuple(v) for k, v in acc.items()})

    @property
    def release_id(self) -> str:
        return str(self.operational_checkpoint.get("release_id") or "unknown")

    @property
    def code_commit(self) -> str:
        return str(self.operational_checkpoint.get("code_commit") or "unknown")

    @property
    def observed_until(self) -> str:
        return str(
            self.operational_checkpoint.get("observed_until")
            or self.coverage_ledger.get("observed_until")
            or "unknown"
        )

    @property
    def entity_count(self) -> int:
        return len(self.persons) + len(self.organizations)

    @property
    def generation_id(self) -> str:
        if self.shard_manifest_sha256:
            return f"gen-{self.shard_manifest_sha256[:12]}"
        digest = hashlib.sha256(
            json.dumps(
                {
                    "release_id": self.release_id,
                    "observed_until": self.observed_until,
                    "persons": len(self.persons),
                    "stories": len(self.stories),
                    "master_rows": len(self.master_rows),
                    "foreign_rows": len(self.foreign_rows),
                    "season_stats": len(self.season_stats),
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        return f"gen-{digest[:12]}"

    @classmethod
    def _from_file_map(
        cls,
        files: Mapping[str, bytes],
        *,
        demand_ledger_path: Optional[Path | str] = None,
        audited_shards: bool = False,
        chunks_manifest_attested: bool = False,
        from_engine_shard: Optional[bool] = None,
    ) -> "KnowledgeDataset":
        persons: List[Dict[str, Any]] = []
        bio_profiles: Dict[str, Dict[str, Any]] = {}
        organizations: List[Dict[str, Any]] = []
        master_rows: List[Dict[str, Any]] = []
        foreign_rows: List[Dict[str, Any]] = []
        season_stats: List[Dict[str, Any]] = []
        game_logs: List[Dict[str, Any]] = []
        cross_season_game_logs: List[Dict[str, Any]] = []
        stories: List[Dict[str, Any]] = []
        roster_ledger: List[Dict[str, Any]] = []
        registration_time_slices: List[Dict[str, Any]] = []
        coach_role_facets: Dict[str, Any] = {}
        overseas_tenures: List[Dict[str, Any]] = []
        youth_tenures: List[Dict[str, Any]] = []
        coverage_ledger: Dict[str, Any] = {}
        operational_checkpoint: Dict[str, Any] = {}
        shenzhen_pilot_context: Dict[str, Any] = {}
        club_contexts: Dict[str, Dict[str, Any]] = {}
        social_profiles: List[Dict[str, Any]] = []
        social_posts: List[Dict[str, Any]] = []
        pinyin_lookup: Dict[str, Any] = {}
        active_status_reconcile_signals: Dict[str, Any] = {}
        club_season_standings: List[Dict[str, Any]] = []
        club_honors: Dict[str, Any] = {}
        evidence_docs: Optional[List[Dict[str, Any]]] = None
        changes_ledger: Optional[Dict[str, Any]] = None
        match_results: List[Dict[str, Any]] = []
        physical_combine_metrics: List[Dict[str, Any]] = []
        person_relationships: List[Dict[str, Any]] = []
        resolver_decisions: List[Dict[str, Any]] = []
        unmerge_rows: List[Dict[str, Any]] = []
        withheld_anomalies: List[Dict[str, Any]] = []
        content_envelopes: List[Dict[str, Any]] = []
        news_articles: List[Dict[str, Any]] = []
        grassroots_registrations_2025: List[Dict[str, Any]] = []
        ext_ids_map: Dict[str, Dict[str, Any]] = {}
        rce_rows: List[Dict[str, Any]] = []

        for rel_path in sorted(files.keys()):
            data = files[rel_path]
            posix = PurePosixPath(rel_path.replace("\\", "/"))
            fname = posix.name
            fname_low = fname.lower()
            parent_names = {p.lower() for p in posix.parts[:-1]}

            if fname_low == "person_registry.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict) and isinstance(parsed.get("persons"), list):
                    persons.extend(p for p in parsed["persons"] if isinstance(p, dict))
                elif isinstance(parsed, list):
                    persons.extend(p for p in parsed if isinstance(p, dict))
            elif fname_low == "person_bio_profiles.json":
                parsed = _parse_json_bytes(data)
                raw_profiles = parsed.get("profiles") if isinstance(parsed, dict) and "profiles" in parsed else parsed
                if isinstance(raw_profiles, dict):
                    for uid, prof in raw_profiles.items():
                        if isinstance(prof, dict):
                            bio_profiles[str(uid)] = prof
                elif isinstance(raw_profiles, list):
                    for prof in raw_profiles:
                        if isinstance(prof, dict) and prof.get("person_uid"):
                            bio_profiles[str(prof["person_uid"])] = prof
            elif fname_low == "organization_profiles.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict) and isinstance(parsed.get("organizations"), list):
                    organizations.extend(o for o in parsed["organizations"] if isinstance(o, dict))
                elif isinstance(parsed, list):
                    organizations.extend(o for o in parsed if isinstance(o, dict))
            elif fname_low in ("master_rows.jsonl", "master_rows.json"):
                master_rows.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("foreign_rows.jsonl", "foreign_rows.json"):
                foreign_rows.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "master.csv" or (fname_low.endswith(".csv") and ("domestic" in fname_low or "foreign" in fname_low)):
                master_rows.extend(_parse_csv_bytes(data))
            elif "game_logs" in parent_names and (fname_low.endswith(".json") or fname_low.endswith(".jsonl")):
                game_logs.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low.startswith("season_stats") and (fname_low.endswith(".json") or fname_low.endswith(".jsonl")):
                season_stats.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("story_records.jsonl", "story_records.json"):
                stories.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("club_season_roster_ledger.jsonl", "club_season_roster_ledger.json"):
                roster_ledger.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("registration_time_slices.jsonl", "registration_time_slices.json"):
                registration_time_slices.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "coach_role_facets.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    coach_role_facets = parsed
            elif fname_low in ("person_overseas_tenures.jsonl", "person_overseas_tenures.json"):
                overseas_tenures.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("youth_national_tenures.jsonl", "youth_national_tenures.json"):
                youth_tenures.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "coverage_ledger.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    coverage_ledger = parsed
            elif fname_low == "operational_checkpoint.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    operational_checkpoint = parsed
            elif fname_low == "shenzhen_pilot_context.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    shenzhen_pilot_context = parsed
                    oid = str(parsed.get("organization_id") or "ORG-CBA-SHENZHEN")
                    club_contexts.setdefault(oid, {}).update(parsed)
            elif fname_low in ("club_context.json", "club_pack.json"):
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    oid = str(parsed.get("organization_id") or "").strip()
                    if not oid and len(posix.parts) >= 2:
                        oid = posix.parts[-2]
                    if oid:
                        club_contexts.setdefault(oid, {}).update(parsed)
            elif fname_low == "social_profiles.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict) and isinstance(parsed.get("profiles"), list):
                    social_profiles.extend(p for p in parsed["profiles"] if isinstance(p, dict))
                elif isinstance(parsed, list):
                    social_profiles.extend(p for p in parsed if isinstance(p, dict))
            elif fname_low in ("social_posts.jsonl", "social_posts.json"):
                social_posts.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("content_envelopes.jsonl", "content_envelopes.json"):
                content_envelopes.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("news_articles.jsonl", "news_articles.json"):
                news_articles.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("foreign_rows.jsonl", "foreign_rows.json"):
                foreign_rows.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "pinyin_lookup.json":
                try:
                    parsed = _parse_json_bytes(data)
                    if isinstance(parsed, dict):
                        pinyin_lookup = parsed
                except (ValueError, UnicodeDecodeError):
                    pinyin_lookup = {}
            elif fname_low in ("club_season_standings.jsonl", "club_season_standings.json"):
                club_season_standings.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "club_honors.json":
                try:
                    parsed = _parse_json_bytes(data)
                    if isinstance(parsed, dict):
                        club_honors = parsed
                except (ValueError, UnicodeDecodeError):
                    club_honors = {}
            elif fname_low in ("evidence_corpus.jsonl", "evidence_corpus.json"):
                evidence_docs = _parse_json_or_jsonl_bytes(data)
            elif fname_low == "changes_ledger.json":
                try:
                    parsed = _parse_json_bytes(data)
                    if isinstance(parsed, dict):
                        changes_ledger = parsed
                except (ValueError, UnicodeDecodeError):
                    changes_ledger = {}
            elif fname_low in ("match_results.jsonl", "match_results.json"):
                match_results.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("physical_combine_metrics.jsonl", "physical_combine_metrics.json"):
                physical_combine_metrics.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("grassroots_registrations_2025.jsonl", "grassroots_registrations_2025.json"):
                grassroots_registrations_2025.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "external_entity_ids.jsonl":
                for _er in _parse_json_or_jsonl_bytes(data):
                    if isinstance(_er, Mapping) and _er.get("person_uid"):
                        ext_ids_map[str(_er["person_uid"]).strip()] = dict(_er)
            elif fname_low == "roster_change_events.jsonl":
                rce_rows.extend(dict(_rr) for _rr in _parse_json_or_jsonl_bytes(data) if isinstance(_rr, Mapping))
            elif "game_logs_by_season" in parent_names and fname_low.endswith(".jsonl"):
                cross_season_game_logs.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("person_relationships.jsonl", "person_relationships.json"):
                person_relationships.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("resolver_decisions.jsonl", "resolver_decisions.json"):
                resolver_decisions.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("identity_unmerge_ledger.jsonl", "identity_unmerge_ledger.json"):
                unmerge_rows.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("withheld_anomalies.jsonl", "withheld_anomalies.json"):
                withheld_anomalies.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "active_status_reconcile_signals.json":
                try:
                    parsed = _parse_json_bytes(data)
                    if isinstance(parsed, dict):
                        active_status_reconcile_signals = parsed
                except (ValueError, UnicodeDecodeError):
                    active_status_reconcile_signals = {}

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

        game_logs = deduplicate_game_log_rows(game_logs, cross_season_game_logs)
        dataset = cls(
            persons=persons,
            bio_profiles=bio_profiles,
            organizations=organizations,
            master_rows=master_rows,
            foreign_rows=foreign_rows,
            pinyin_lookup=pinyin_lookup or None,
            active_status_reconcile_signals=active_status_reconcile_signals or None,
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
            official_events=OfficialEvents(files, verified),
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
            person_relationships=person_relationships,
            resolver_decisions=resolver_decisions,
            unmerge_rows=unmerge_rows,
            withheld_anomalies=withheld_anomalies,
            content_envelopes=content_envelopes,
            news_articles=news_articles,
            grassroots_registrations_2025=grassroots_registrations_2025,
            external_entity_ids=ext_ids_map,
            roster_change_events=rce_rows,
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
        )

        dataset.audited_shards = bool(audited_shards)
        if audited_shards and "demand_receipts.jsonl" in files:
            dataset.published_demands = [
                row for row in jsonl_rows(normalize_demand_receipts(files["demand_receipts.jsonl"]))
                if row["stage"] == "PUBLISHED" and row["status"] == "SUCCEEDED" and row.get("result_ref")
            ]
        return dataset

    @classmethod
    def from_data_dir(
        cls,
        data_dir: Path | str,
        *,
        demand_ledger_path: Optional[Path | str] = None,
    ) -> "KnowledgeDataset":
        from ..file_handoff import (
            legacy_collector_digest, pin_snapshot, read_member, snapshot_paths, validate_originals, verified_snapshot,
        )

        root = Path(data_dir)
        if not root.is_dir() and not root.is_symlink():
            raise ValueError(f"DATA_DIR_NOT_FOUND: {root}")
        root = pin_snapshot(root)
        paths = sorted(snapshot_paths(root))
        source_manifest, verified = verified_snapshot(root, paths)
        files: Dict[str, bytes] = {
            rel: verified[rel] if source_manifest else read_member(root, rel)
            for rel in paths if rel not in ("manifest.json", ".identity-links.lock") and not _is_forbidden_bundle_path(rel)
        }
        legacy_collector_digest(files.get("collector_shard_manifest.json"))
        validate_originals(files, allow_legacy_txt_gap=source_manifest is None)
        return cls._from_file_map(
            files,
            demand_ledger_path=demand_ledger_path,
            chunks_manifest_attested=bool(source_manifest and "evidence_chunks.jsonl" in verified),
            from_engine_shard=False,
        )

    @classmethod
    def from_sharded_dir(
        cls,
        shard_dir: Path | str,
        *,
        clubs: Optional[Sequence[str]] = None,
        demand_ledger_path: Optional[Path | str] = None,
        load_internal_overlay: bool = True,
    ) -> "KnowledgeDataset":
        from ..club_sharding import _load_manifest_members, _local_manifest, _parse_manifest

        root = Path(shard_dir)
        blob = _local_manifest(root)
        manifest = _parse_manifest(blob)
        files = _load_manifest_members(root, manifest, clubs, load_internal_overlay=load_internal_overlay)
        if _local_manifest(root) != blob:
            raise ValueError("SHARD_MANIFEST_CHANGED_DURING_LOAD")
        dataset = cls._from_shard_snapshot(
            files, manifest, blob, local_output=root.parent if root.name == "shards" else None,
            demand_ledger_path=demand_ledger_path, clubs=clubs, shard_dir=root,
        )
        if isinstance(files, dict):
            files.clear()
        del files, blob, manifest
        gc.collect()
        dataset.record_loaded_supply()
        return dataset

    load_from_shards = from_sharded_dir
    from_shards = from_sharded_dir

    @classmethod
    def _from_shard_snapshot(cls, files, manifest, blob, *, local_output, demand_ledger_path, clubs, shard_dir=None):
        from ..club_sharding import (
            _INTERNAL_OVERLAY_FILENAME,
            _is_attested,
            find_shard_attestation_key,
            refresh_attestation_key,
        )

        has_overlay = shard_dir is not None and (Path(shard_dir) / _INTERNAL_OVERLAY_FILENAME).exists()
        bound_key = (
            find_shard_attestation_key(shard_dir, manifest=manifest, allow_sibling_fallback=False)
            if shard_dir is not None
            else refresh_attestation_key(local_output)
        )
        instance_attested = _is_attested(manifest, bound_key)
        if bound_key is not None and not instance_attested:
            raise ValueError("INVALID_ENGINE_SHARD_ATTESTATION")
        legacy_public_attested = False
        if bound_key is None and shard_dir is not None and not has_overlay:
            fallback_key = find_shard_attestation_key(shard_dir, manifest=manifest, allow_sibling_fallback=True)
            legacy_public_attested = _is_attested(manifest, fallback_key)
        dataset = cls._from_file_map(
            files,
            demand_ledger_path=demand_ledger_path,
            audited_shards=instance_attested,
            from_engine_shard=True,
        )
        if isinstance(files, dict):
            files.clear()
        del files
        dataset.instance_attested = bool(instance_attested)
        if legacy_public_attested and not instance_attested:
            dataset.audited_shards = True
        dataset.shard_manifest_sha256 = hashlib.sha256(blob).hexdigest()
        dataset._publication_rights_root = local_output
        dataset._shard_dir = Path(shard_dir) if shard_dir is not None else None
        dataset._publication_rights_generation = manifest.get("public_rights_generation")
        if not dataset.public_rights_current():
            raise ValueError("PUBLIC_SCOPE_BLOCKED")
        dataset.shard_club_count = len(set(clubs)) if clubs else len(manifest.get("shards") or {})
        expected_sq_sha = manifest.get("runtime_index_sha256")
        sq_base = Path(local_output) if local_output is not None else (Path(shard_dir).parent if shard_dir is not None else None)
        sq_candidate = (sq_base / "runtime_index.sqlite3") if sq_base is not None else None
        if sq_candidate is not None and (sq_candidate.is_file() or expected_sq_sha):
            from ..runtime_sqlite import verify_and_open_runtime_sqlite_ro

            if sq_candidate.is_file():
                _conn = verify_and_open_runtime_sqlite_ro(sq_candidate, expected_sha256=expected_sq_sha)
                _conn.close()
                dataset._runtime_sqlite_path = sq_candidate
                dataset._runtime_sqlite_sha256 = str(expected_sq_sha) if expected_sq_sha else None
            elif expected_sq_sha and local_output is not None:
                raise ValueError("RUNTIME_INDEX_SHA256_MISMATCH")
        gc.collect()
        return dataset

    def public_rights_current(self) -> bool:
        from ..club_sharding import local_public_rights_generation

        output = getattr(self, "_publication_rights_root", None)
        if output is None:
            return True
        try:
            return local_public_rights_generation(output) == self._publication_rights_generation
        except (OSError, ValueError):
            return False

    @classmethod
    def from_bundle_tarball(
        cls,
        tarball_path: Path | str,
        *,
        max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
        max_extracted_bytes: int = DEFAULT_MAX_EXTRACTED_BYTES,
        max_members: int = DEFAULT_MAX_MEMBERS,
    ) -> "KnowledgeDataset":
        path = Path(tarball_path)
        if not path.is_file():
            raise ValueError(f"BUNDLE_TARBALL_NOT_FOUND: {path}")
        compressed_size = path.stat().st_size
        if compressed_size > max_compressed_bytes:
            raise ValueError(
                f"TARBALL_COMPRESSED_SIZE_EXCEEDED: {compressed_size} > {max_compressed_bytes}"
            )

        files: Dict[str, bytes] = {}
        total_extracted = 0
        member_count = 0

        with tarfile.open(path, "r:*") as tf:
            for member in tf:
                member_count += 1
                if member_count > max_members:
                    raise ValueError(f"TARBALL_TOO_MANY_MEMBERS: > {max_members}")

                if (
                    member.issym()
                    or member.islnk()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise ValueError(f"UNSAFE_TAR_MEMBER_TYPE: {member.name!r}")

                clean_name = _validate_tar_member_name(member.name)

                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError(f"UNSUPPORTED_TAR_MEMBER: {member.name!r}")
                if member.size < 0 or member.size > max_extracted_bytes:
                    raise ValueError(f"TARBALL_MEMBER_TOO_LARGE: {member.name!r}")

                extracted_stream = tf.extractfile(member)
                if extracted_stream is None:
                    continue

                buf = io.BytesIO()
                while True:
                    chunk = extracted_stream.read(65536)
                    if not chunk:
                        break
                    total_extracted += len(chunk)
                    if total_extracted > max_extracted_bytes:
                        raise ValueError(
                            f"TARBALL_EXTRACTED_SIZE_EXCEEDED: > {max_extracted_bytes}"
                        )
                    buf.write(chunk)
                files[clean_name] = buf.getvalue()

        return cls._from_file_map(files)

    def _attach_mcp_envelope(self, result: Dict[str, Any], tool_name: str) -> Dict[str, Any]:
        out = dict(result)
        out.setdefault("generation_id", self.generation_id)
        out.setdefault("observed_until", self.observed_until)
        cov_status = str(
            out.get("coverage_status")
            or self.coverage_ledger.get("coverage_status")
            or self.operational_checkpoint.get("coverage_status")
            or "OBSERVED_UNTIL_HORIZON"
        )
        out["coverage_status"] = cov_status
        default_ep = {
            "kb_status": "FACT",
            "resolve_entity": "FACT",
            "get_person_dossier": "MIXED_FACT_AND_STATEMENT",
            "get_club_roster": "FACT",
            "query_stats_and_games": "FACT",
            "verify_statement": "STATEMENT_VERIFICATION",
            "query_official_events": "FACT",
            "search_evidence": "ATTRIBUTED_STATEMENT",
            "read_evidence": "ATTRIBUTED_STATEMENT",
            "list_changes": "FACT",
            "get_game_dossier": "MIXED_FACT_AND_STATEMENT",
            "get_player_form": "FACT",
            "get_team_profile": "FACT",
            "get_research_pack": "MIXED_FACT_AND_STATEMENT",
            "resolve_assertions": "FACT",
        }.get(tool_name, "FACT")
        out.setdefault("epistemic_status", default_ep)
        out.setdefault("truncated", bool(out.get("next_cursor") is not None))
        out.setdefault("next_cursor", None)
        if "next_read_hints" not in out:
            hints: List[Dict[str, Any]] = []
            if tool_name == "search_evidence" and (out.get("matches") or []):
                first = out["matches"][0]
                hints.append(
                    {
                        "tool": "read_evidence",
                        "arguments": {
                            "source_id": first.get("source_id"),
                            "paragraph_index": first.get("paragraph_index", 0),
                            "context_window": 1,
                        },
                    }
                )
            elif tool_name == "kb_status":
                hints.append({"tool": "list_changes", "arguments": {"since_generation_id": self.generation_id}})
            out["next_read_hints"] = hints
        return out

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        dispatch = {
            "kb_status": self.tool_kb_status,
            "resolve_entity": self.tool_resolve_entity,
            "get_person_dossier": self.tool_get_person_dossier,
            "get_club_roster": self.tool_get_club_roster,
            "query_stats_and_games": self.tool_query_stats_and_games,
            "verify_statement": self.tool_verify_statement,
            "query_official_events": self.tool_query_official_events,
            "search_evidence": self.tool_search_evidence,
            "read_evidence": self.tool_read_evidence,
            "list_changes": self.tool_list_changes,
            "get_game_dossier": self.tool_get_game_dossier,
            "get_player_form": self.tool_get_player_form,
            "get_team_profile": self.tool_get_team_profile,
            "get_research_pack": self.tool_get_research_pack,
            "resolve_assertions": self.tool_resolve_assertions,
        }
        handler = dispatch.get(tool_name)
        if handler is None or (tool_name == "query_official_events" and not self.supports_official_events):
            raise KeyError(f"Unknown tool: {tool_name}")

        # Enforce additionalProperties: false from TIERED_TOOL_DEFINITIONS
        tool_def = next(t for t in TIERED_TOOL_DEFINITIONS if t["name"] == tool_name)
        allowed_keys = set(tool_def["inputSchema"].get("properties", {}).keys())
        extra_keys = set(arguments.keys()) - allowed_keys
        if extra_keys:
            raise ValueError(f"Unexpected arguments for {tool_name}: {sorted(extra_keys)}")

        # Unconditional revocation check: never allow stale Dataset generation bypass even when expected_generation_id matches (F7)
        if not self.public_rights_current():
            raise ValueError("GENERATION_REVOKED_RESTART_REQUIRED")

        exp_gen = arguments.get("expected_generation_id")
        if exp_gen is not None and str(exp_gen).strip():
            exp_clean = str(exp_gen).strip()
            if exp_clean != self.generation_id:
                revoked_gens = set(self.changes_ledger.get("revoked_generations") or ())
                if (
                    exp_clean in revoked_gens
                    or bool(self.changes_ledger.get("revoked_since_prior"))
                    or not self.public_rights_current()
                ):
                    raise ValueError("GENERATION_REVOKED_RESTART_REQUIRED")
                raise ValueError("GENERATION_MISMATCH_RELOAD_DETECTED")

        call_args = {k: v for k, v in arguments.items() if k != "expected_generation_id"}

        if "as_of" in call_args and tool_name in _HISTORICAL_TOOLS:
            cutoff = parse_as_of(call_args["as_of"])
            view, gaps = self._historical_view(cutoff, tool_name, call_args, auth_context.effective_tier)
            result = getattr(view, handler.__name__)(call_args, auth_context)
            out = self._attach_mcp_envelope({**result, "effective_as_of": cutoff.label, "gap_count": gaps}, tool_name)
        else:
            out = self._attach_mcp_envelope(handler(call_args, auth_context), tool_name)
        if not self.public_rights_current():
            raise ValueError("GENERATION_REVOKED_RESTART_REQUIRED")
        return out
