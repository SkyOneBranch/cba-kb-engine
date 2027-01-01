"""Immutable refresh inputs, historical assembly, and Collector projections."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from hashlib import sha256
import csv
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import tarfile
from typing import Any, Mapping
from urllib.parse import urlsplit

from .canonical_projection import (
    normalize_coach_role_code,
    normalize_registration_status_zh,
    resolve_atomic_contract_rows,
    validate_iso_date_or_none,
)
from .common import (
    _coerce_int_metric,
    atomic,
    canonical_json_bytes,
    coerce_int_metric,
    is_empty_bio_value,
    merge_non_empty_bio_fields,
)
from .file_handoff import CONTRACT_VERSION_02X, original_digest, read_member, snapshot_paths, verified_snapshot
from .identity_links import jsonl_bytes
from .mcp_tools import _parse_json_or_jsonl_bytes
from .social_workbench import clean_social_url_and_share_text

CONTROLS = {"coverage_scope.json", "public_rights_revocations.jsonl", "source_deletions.jsonl"}
COLLECTOR_ROWS = {"registration_roster.jsonl", "social_accounts.jsonl"}
OPERATIONAL_METADATA_FILES = {
    "domain_coverage.json",
    "runs.jsonl",
    "operational_checkpoint.json",
}
MAX_SHARED_CORE_MEMBER_BYTES = 50 * 1024 * 1024
MAX_SHARED_CORE_TOTAL_BYTES = 256 * 1024 * 1024
MAX_SHARED_CORE_MEMBERS = 5000

CONSUMABLE_DOMAIN_CONTRACTS: dict[str, dict[str, Any]] = {
    "organization_profiles.json": {
        "contract_family": "0.2.x",
        "required_fields": ("organizations",),
        "optional_fields": ("schema",),
        "merge_strategy": "array_by_key",
        "array_field": "organizations",
        "key_field": "organization_id",
        "historical": True,
    },
    "person_registry.json": {
        "contract_family": "0.2.x",
        "required_fields": ("persons",),
        "optional_fields": ("schema",),
        "merge_strategy": "array_by_key",
        "array_field": "persons",
        "key_field": "person_uid",
        "historical": True,
    },
    "person_bio_profiles.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("profiles", "schema"),
        "merge_strategy": "array_by_key",
        "array_field": "profiles",
        "key_field": "person_uid",
        "historical": True,
    },
    "person_bio_profiles.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("person_uid",),
        "optional_fields": ("birth_date", "height_cm", "weight_kg", "evidence_refs"),
        "merge_strategy": "table_by_key",
        "key_field": "person_uid",
        "historical": True,
    },
    "bio_profiles.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("profiles", "schema"),
        "merge_strategy": "array_by_key",
        "array_field": "profiles",
        "key_field": "person_uid",
        "historical": True,
    },
    "social_profiles.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("profiles", "schema"),
        "merge_strategy": "array_by_key",
        "array_field": "profiles",
        "key_field": None,
        "historical": True,
    },
    "club_season_roster_ledger": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("person_uid", "organization_id", "season", "registration_type", "contract_category", "status"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "master_rows": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("record_key", "person_uid", "season", "organization_id", "contract_category"),
        "merge_strategy": "table_by_key",
        "key_field": "record_key",
        "historical": True,
    },
    "foreign_rows": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("record_key", "person_uid", "player_zh", "season", "status_code", "identity_track"),
        "merge_strategy": "table_by_key",
        "key_field": "record_key",
        "historical": True,
    },
    "registration_time_slices": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("record_id", "person_uid", "organization_id", "season"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "registration_roster.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("organization_id", "season", "registration_type"),
        "optional_fields": ("person_uid", "canonical_name", "status", "published_at", "effective_at", "contract_category", "raw_sha256", "source_url"),
        "merge_strategy": "collector_rows",
        "historical": False,
    },
    "staff_snapshots": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("organization_id", "season", "person_uid", "role"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "team_staff_snapshots": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("organization_id", "season", "person_uid", "role"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "story_records": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("story_id", "title", "source_url", "raw_sha256"),
        "merge_strategy": "table_by_key",
        "key_field": "story_id",
        "historical": True,
    },
    "official_events": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("event_id", "revision_id", "source_url", "raw_sha256"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "social_posts": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("platform", "post_id", "person_uid", "organization_id"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "social_posts_index.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("platform", "post_id"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "social_accounts.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("organization_id", "platform"),
        "optional_fields": ("profile_url", "status", "raw_sha256"),
        "merge_strategy": "collector_rows",
        "historical": False,
    },
    "social_focus.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("schema", "focus"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "social_accounts_workbench.csv": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": (),
        "merge_strategy": "replace",
        "historical": False,
    },
    "overseas_tenures": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("person_uid", "organization_name", "tenure_type"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "person_overseas_tenures": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("person_uid", "organization_name", "tenure_type"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "external_entity_ids.jsonl": {
        "contract_family": "3.1",
        "required_fields": (),
        "optional_fields": ("person_uid", "wikidata_qid", "nationality", "birth_place", "fiba_id", "realgm_id", "proballers_id", "basketball_reference_id"),
        "merge_strategy": "table_by_key",
        "key_field": "person_uid",
        "historical": True,
    },
    "roster_change_events.jsonl": {
        "contract_family": "3.1",
        "required_fields": (),
        "optional_fields": ("event_id", "person_uid", "organization_id", "event_type", "effective_date", "season"),
        "merge_strategy": "table_by_key",
        "key_field": "event_id",
        "historical": True,
    },
    "injury_availability_events.jsonl": {
        "contract_family": "3.3",
        "required_fields": (),
        "optional_fields": (
            "event_id",
            "person_uid",
            "player_name",
            "organization_id",
            "season",
            "event_date",
            "availability_code",
            "epistemic_basis",
            "authority_tier",
            "source_url",
            "raw_sha256",
            "summary_zh",
        ),
        "merge_strategy": "table_by_key",
        "key_field": "event_id",
        "historical": True,
    },
    "source_health.json": {
        "contract_family": "3.1",
        "required_fields": (),
        "optional_fields": ("schema", "collector_version", "observed_until", "domain_slo", "domain_freshness"),
        "historical": False,
    },
    "quarantined_games.jsonl": {
        "contract_family": "3.6",
        "required_fields": (),
        "optional_fields": (
            "game_id",
            "season",
            "game_date",
            "home_org_id",
            "away_org_id",
            "home_team",
            "away_team",
            "quarantine_reason",
            "source_provider",
        ),
        "merge_strategy": "replace",
        "key_field": "game_id",
        "historical": False,
    },
    "game_logs_by_season": {
        "contract_family": "3.1",
        "required_fields": (),
        "optional_fields": ("game_id", "season", "game_date", "person_uid"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "youth_national_tenures": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("person_uid", "organization_name"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "ruleset_versions": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("season", "ruleset"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "identity_links": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("link_id", "external_system", "external_id", "person_uid"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "identity_unmerge_ledger": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("link_id", "source_uid", "target_uid", "status", "operated_at"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "match_results": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("game_id", "season", "game_date", "status", "home_team", "away_team", "home_score", "away_score"),
        "merge_strategy": "table_by_key",
        "key_field": "game_id",
        "historical": True,
    },
    "match_results.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("game_id", "season", "game_date", "status", "home_team", "away_team", "home_score", "away_score", "quarter_scores"),
        "merge_strategy": "table_by_key",
        "key_field": "game_id",
        "historical": True,
    },
    "content_envelopes.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": (
            "envelope_id",
            "source_channel",
            "account_type",
            "author_name",
            "published_at",
            "title",
            "short_excerpt",
            "source_url",
            "mentioned_clubs",
            "mentioned_persons",
            "explicit_game_id",
            "sensitivity_domain",
        ),
        "merge_strategy": "table_by_key",
        "key_field": "envelope_id",
        "historical": True,
    },
    "fan_pulse.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": (
            "pulse_id", "record_id", "game_id", "person_uid", "subject_name", "player_name",
            "organization_id", "club", "season", "phase", "card_tag_zh", "summary_zh",
            "sentiment", "fan_rating", "channel", "observed_at", "epistemic_status", "evidence_grade",
        ),
        "merge_strategy": "replace",
        "historical": False,
    },
    "data/fan_pulse.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": (
            "pulse_id", "record_id", "game_id", "person_uid", "subject_name", "player_name",
            "organization_id", "club", "season", "phase", "card_tag_zh", "summary_zh",
            "sentiment", "fan_rating", "channel", "observed_at", "epistemic_status", "evidence_grade",
        ),
        "merge_strategy": "replace",
        "historical": False,
    },
    "career_calibration_ledger.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("person_uid", "provider_player_id", "player_id", "player_name", "organization_id", "scope", "career_scope", "metric", "delta", "calibration_delta", "status", "evidence_status", "note_zh", "calibration_note_zh", "reason"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "data/career_calibration_ledger.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("person_uid", "provider_player_id", "player_id", "player_name", "organization_id", "scope", "career_scope", "metric", "delta", "calibration_delta", "status", "evidence_status", "note_zh", "calibration_note_zh", "reason"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "news_articles.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": (
            "record_id",
            "envelope_id",
            "title",
            "summary",
            "short_excerpt",
            "published_at",
            "source_url",
            "url",
            "author_name",
            "mentioned_clubs",
            "sensitivity_domain",
        ),
        "merge_strategy": "table_by_key",
        "key_field": "record_id",
        "historical": True,
    },
    "physical_combine_metrics": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("record_id", "person_uid", "season", "height_cm", "wingspan_cm", "standing_reach_cm", "body_fat_pct"),
        "merge_strategy": "table_by_key",
        "key_field": "record_id",
        "historical": True,
    },
    "physical_combine_metrics.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("record_id", "person_uid", "season", "height_cm", "wingspan_cm", "standing_reach_cm", "body_fat_pct"),
        "merge_strategy": "table_by_key",
        "key_field": "record_id",
        "historical": True,
    },
    "person_relationships": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("record_id", "person_uid", "source_type", "raw_sha256", "quote_span"),
        "merge_strategy": "table_by_key",
        "key_field": "record_id",
        "historical": True,
    },
    "person_relationships.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("record_id", "person_uid", "source_type", "raw_sha256", "quote_span"),
        "merge_strategy": "table_by_key",
        "key_field": "record_id",
        "historical": True,
    },
    "resolver_decisions": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("decision_id", "decision", "source_uid", "target_uid", "evidence_sha256", "signed_by", "signed_at"),
        "merge_strategy": "table_by_key",
        "key_field": "decision_id",
        "historical": True,
    },
    "resolver_decisions.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("decision_id", "decision", "source_uid", "target_uid", "evidence_sha256", "signed_by", "signed_at"),
        "merge_strategy": "table_by_key",
        "key_field": "decision_id",
        "historical": True,
    },
    "identity_registry.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("players", "record_links", "schema"),
        "merge_strategy": "replace",
        "historical": True,
    },
    "career_stats": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("person_uid", "season", "season_stats", "game_logs"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "season_stats": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("record_id", "person_uid", "season", "points", "raw_sha256"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "game_logs": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("record_id", "person_uid", "game_date", "raw_sha256"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "coach_role_facets": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("clubs", "facets", "organization_id"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "coverage_ledger": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("records",),
        "merge_strategy": "replace",
        "historical": False,
    },
    "club_season_standings.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("organization_id", "season"),
        "optional_fields": ("wins", "losses", "reg_rank", "playoff_finish", "playoff_finish_code"),
        "merge_strategy": "replace",
        "historical": True,
    },
    "club_honors.json": {
        "contract_family": "0.2.x",
        "required_fields": ("clubs",),
        "optional_fields": ("schema", "generated_at", "summary"),
        "merge_strategy": "replace",
        "historical": True,
    },
    "retired_jerseys_sourced.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("organization_id", "jersey_number", "player_name", "source_url", "raw_sha256"),
        "optional_fields": ("schema", "note", "retired_year", "quote_span", "record_id"),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "historical_head_coaches_sourced.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("organization_id", "coach_name", "raw_sha256", "quote_span"),
        "optional_fields": (
            "schema", "record_id", "tenure_season_start", "tenure_season_end",
            "role_code", "person_uid", "source_url", "source_page",
        ),
        "merge_strategy": "table_by_key",
        "historical": True,
    },
    "evidence_chunks.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("chunk_id", "text", "visibility"),
        "optional_fields": (
            "schema", "doc_uid", "revision_family_id", "title", "raw_sha256", "text_sha256",
            "source_page", "paragraph_index", "published_at", "captured_at", "source_url",
            "authority_tier", "epistemic_status", "usage_rights_stage", "origin_source_key",
            "organization_ids", "person_uids", "applicable_domains", "effective_from", "effective_to",
        ),
        "merge_strategy": "table_by_key",
        "key_field": "chunk_id",
        "historical": True,
    },
    "grassroots_registrations_2025.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("person_uid", "canonical_name"),
        "optional_fields": (
            "schema", "record_id", "gender", "birth_year", "birth_date", "is_minor",
            "discipline", "season", "registering_unit", "dual_registering_unit",
            "visibility", "raw_sha256", "source_page",
        ),
        "merge_strategy": "table_by_key",
        "key_field": "person_uid",
        "historical": True,
    },
    "active_status_reconcile_signals.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("schema", "signals"),
        "merge_strategy": "replace",
        "historical": True,
    },
    "pinyin_lookup.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("schema", "entries"),
        "merge_strategy": "replace",
        "historical": True,
    },
    "foreigner_origins.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("person_uid", "nationality", "raw_sha256"),
        "merge_strategy": "replace",
        "historical": True,
    },
    "unified_captures.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("capture_id", "person_uid", "source_url", "raw_sha256"),
        "merge_strategy": "replace",
        "historical": True,
    },
    "unresolved_registrations.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("person_uid", "organization_id", "season"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "demand_receipts.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("query", "miss_reason"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "shenzhen_pilot_context.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("organization_id", "coach_role_facets"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "coverage_scope.json": {
        "contract_family": "0.2.x",
        "required_fields": ("schema", "scopes"),
        "optional_fields": (),
        "merge_strategy": "control",
        "historical": False,
    },
    "public_rights_revocations.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("schema", "operation_id", "domain", "record_id", "organization_id", "channels", "operated_at", "raw_sha256"),
        "optional_fields": ("source_url",),
        "merge_strategy": "control",
        "historical": False,
    },
    "source_deletions.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": ("schema", "operation_id", "domain", "record_id", "organization_id", "operated_at", "raw_sha256"),
        "optional_fields": ("source_url",),
        "merge_strategy": "control",
        "historical": False,
    },
    "story_candidates.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("candidate_id", "title"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "negative_receipts.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("receipt_id", "expires_at"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "trusted_seed_attestation.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("schema", "attestation"),
        "merge_strategy": "replace",
        "historical": False,
    },
    "operational_checkpoint.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("release_id", "observed_until", "target_season", "freshness", "code_commit"),
        "merge_strategy": "metadata",
        "historical": False,
    },
    "domain_coverage.json": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("schema", "freshness"),
        "merge_strategy": "metadata",
        "historical": False,
    },
    "runs.jsonl": {
        "contract_family": "0.2.x",
        "required_fields": (),
        "optional_fields": ("checked_at", "last_success_at", "source_health"),
        "merge_strategy": "metadata",
        "historical": False,
    },
}
_HISTORY_ARRAYS = {
    "organization_profiles.json": ("organizations", "organization_id"),
    "person_registry.json": ("persons", "person_uid"),
    "person_bio_profiles.json": ("profiles", "person_uid"),
    "bio_profiles.json": ("profiles", "person_uid"),
    "social_profiles.json": ("profiles", None),
}
_HISTORY_TABLES = {
    "club_season_roster_ledger", "master_rows", "domestic_registrations", "foreign_rows", "registration_time_slices",
    "staff_snapshots", "team_staff_snapshots", "story_records", "official_events", "social_posts",
    "overseas_tenures", "person_overseas_tenures", "youth_national_tenures", "ruleset_versions",
    "identity_links", "identity_unmerge_ledger", "career_stats", "person_bio_profiles",
}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_SEASON = re.compile(r"(\d{4})-(\d{4})")
_CBA_HOSTS = {"cbaleague.com", "www.cbaleague.com", "server.cbaleague.com", "data-server.cbaleague.com"}


def tree_hash(index):
    return sha256(canonical_json_bytes(index)).hexdigest()


_SKIP_ADMISSION_FILES = {
    "manifest.json",
    "shard_manifest.json",
    "collector_shard_manifest.json",
    ".identity-links.lock",
    "shared_core.tar.gz",
    "evidence_receipts.json",
}


def unpack_shared_core_tar(tar_bytes: bytes | None) -> dict[str, bytes]:
    """Safely stream and unpack regular files from shared_core.tar.gz into an in-memory map."""
    if not tar_bytes:
        return {}
    unpacked: dict[str, bytes] = {}
    total_bytes = 0
    member_count = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            for member in tf:
                member_count += 1
                if member_count > MAX_SHARED_CORE_MEMBERS:
                    raise ValueError("SHARED_CORE_MEMBER_LIMIT_EXCEEDED")
                raw_name = member.name
                if "\\" in raw_name or "\x00" in raw_name or ":" in raw_name or raw_name.startswith("/"):
                    raise ValueError("INVALID_SHARED_CORE_PATH")
                raw_parts = raw_name.split("/")
                if member.isdir() and len(raw_parts) > 1 and raw_parts[-1] == "":
                    raw_parts = raw_parts[:-1]
                if raw_parts and raw_parts[0] == ".":
                    raw_parts = raw_parts[1:]
                    if not raw_parts:
                        if member.isdir():
                            total_bytes += 512
                            if total_bytes > MAX_SHARED_CORE_TOTAL_BYTES:
                                raise ValueError("SHARED_CORE_ARCHIVE_TOO_LARGE")
                            continue
                        raise ValueError("INVALID_SHARED_CORE_PATH")
                if not raw_parts or any(p in ("", ".", "..") for p in raw_parts):
                    raise ValueError("INVALID_SHARED_CORE_PATH")
                if member.isdir():
                    total_bytes += 512
                    if total_bytes > MAX_SHARED_CORE_TOTAL_BYTES:
                        raise ValueError("SHARED_CORE_ARCHIVE_TOO_LARGE")
                    continue
                if not member.isreg() or member.issym() or member.islnk():
                    raise ValueError("INVALID_SHARED_CORE_MEMBER")
                if member.size < 0 or member.size > MAX_SHARED_CORE_MEMBER_BYTES:
                    raise ValueError("SHARED_CORE_MEMBER_TOO_LARGE")
                total_bytes += 512 + member.size
                if total_bytes > MAX_SHARED_CORE_TOTAL_BYTES:
                    raise ValueError("SHARED_CORE_ARCHIVE_TOO_LARGE")
                norm = "/".join(raw_parts)
                rel = norm[5:] if norm.startswith("data/") else norm
                if not rel or rel in _SKIP_ADMISSION_FILES:
                    continue
                if rel in unpacked:
                    raise ValueError("DUPLICATE_SHARED_CORE_MEMBER")
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ValueError("INVALID_SHARED_CORE_MEMBER")
                payload = extracted.read(MAX_SHARED_CORE_MEMBER_BYTES + 1)
                if len(payload) > MAX_SHARED_CORE_MEMBER_BYTES:
                    raise ValueError("SHARED_CORE_MEMBER_TOO_LARGE")
                unpacked[rel] = payload
    except tarfile.TarError as exc:
        raise ValueError("INVALID_SHARED_CORE_ARCHIVE") from exc
    return unpacked


def match_domain_contract(relative_path: str) -> str | None:
    """Return the matching key in CONSUMABLE_DOMAIN_CONTRACTS, or None if unknown."""
    norm = relative_path.replace("\\", "/").lstrip("./")
    if norm in _SKIP_ADMISSION_FILES:
        return None
    if norm.startswith(("evidence/", "inbox/", "shards/")):
        return None
    p = PurePosixPath(norm)
    fname = p.name
    stem = p.stem
    if norm in CONSUMABLE_DOMAIN_CONTRACTS:
        return norm
    if fname in CONSUMABLE_DOMAIN_CONTRACTS:
        return fname
    if stem in CONSUMABLE_DOMAIN_CONTRACTS:
        return stem
    if fname.startswith("season_stats") and p.suffix in {".json", ".jsonl"}:
        return "season_stats"
    if "game_logs" in p.parts[:-1] and p.suffix in {".json", ".jsonl"}:
        return "game_logs"
    if "game_logs_by_season" in p.parts[:-1] and p.suffix in {".json", ".jsonl"}:
        return "game_logs_by_season"
    if p.parts and p.parts[0] == "clubs" and fname in {"club_pack.json", "club_context.json"}:
        return "organization_profiles.json"
    if stem == "domestic_registrations":
        return "master_rows"
    if p.suffix == ".csv" and ("注册" in norm or "registration" in norm.lower() or stem in {"master", "foreign_rows", "master_rows"}):
        return "master_rows"
    if norm == "player_identity/identity_registry.json":
        return "identity_registry.json"
    return None


@dataclass(frozen=True)
class RefreshInput:
    path: Path
    files: dict[str, bytes]
    manifest_sha: str | None
    version: str
    batch_id: str | None
    unpacked_files: dict[str, bytes] = field(default_factory=dict)

    def expanded_files(self) -> dict[str, bytes]:
        if self.unpacked_files:
            return {**self.unpacked_files, **self.files}
        tar_blob = self.files.get("shared_core.tar.gz")
        if tar_blob:
            return {**unpack_shared_core_tar(tar_blob), **self.files}
        return dict(self.files)

    def digest(self):
        return tree_hash({name: sha256(blob).hexdigest() for name, blob in self.files.items()})

    def assert_unchanged(self):
        names = sorted(snapshot_paths(self.path))
        if set(names) != self.files.keys() or any(
            read_member(self.path, name) != self.files[name] for name in names
        ):
            raise ValueError("REFRESH_INPUT_CHANGED")


def read_input(root):
    paths = sorted(snapshot_paths(root))
    manifest_sha, verified = verified_snapshot(root, paths)
    files = {name: verified[name] if name in verified else read_member(root, name) for name in paths}
    manifest = json.loads(files["manifest.json"]) if manifest_sha else {}
    unpacked = unpack_shared_core_tar(files.get("shared_core.tar.gz"))
    return RefreshInput(
        root, files, manifest_sha,
        manifest.get("contract_version") or manifest.get("schema_version") or "legacy",
        manifest.get("batch_id"),
        unpacked,
    )


def _validate_admitted_contract(rel: str, blob: bytes, contract_key: str) -> None:
    """Verify admitted domain payload structure and declared required_fields."""
    if contract_key == "demand_receipts.jsonl":
        # Demand receipts use line-tolerant diagnostic parsing in downstream quarantine.
        return
    contract = CONSUMABLE_DOMAIN_CONTRACTS.get(contract_key)
    if not contract:
        return
    p = PurePosixPath(rel)
    fname = p.name
    required = tuple(contract.get("required_fields") or ())
    if p.suffix == ".json":
        try:
            parsed = json.loads(blob.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"CONTRACT_VALIDATION_FAILED:{rel}") from exc
        if fname in {"club_pack.json", "club_context.json"}:
            if not isinstance(parsed, dict):
                raise ValueError(f"CONTRACT_VALIDATION_FAILED:{rel}")
            return
        if required:
            if not isinstance(parsed, dict):
                raise ValueError(f"CONTRACT_VALIDATION_FAILED:{rel}")
            for req_field in required:
                if req_field not in parsed or parsed[req_field] is None:
                    raise ValueError(f"CONTRACT_VALIDATION_FAILED:{rel}")
                if isinstance(parsed[req_field], str) and not parsed[req_field].strip():
                    raise ValueError(f"CONTRACT_VALIDATION_FAILED:{rel}")
            array_field = contract.get("array_field")
            if array_field and array_field in required and not isinstance(parsed[array_field], list):
                raise ValueError(f"CONTRACT_VALIDATION_FAILED:{rel}")
            if "scopes" in required and not isinstance(parsed.get("scopes"), list):
                raise ValueError(f"CONTRACT_VALIDATION_FAILED:{rel}")
            if "clubs" in required and not isinstance(parsed.get("clubs"), (dict, list)):
                raise ValueError(f"CONTRACT_VALIDATION_FAILED:{rel}")
        elif not isinstance(parsed, (dict, list)):
            raise ValueError(f"CONTRACT_VALIDATION_FAILED:{rel}")
    elif p.suffix == ".jsonl":
        err = "REGISTRATION_INPUT_INVALID" if contract_key == "registration_roster.jsonl" else f"CONTRACT_VALIDATION_FAILED:{rel}"
        try:
            text = blob.decode("utf-8")
        except UnicodeError as exc:
            raise ValueError(err) from exc
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(err) from exc
            if not isinstance(row, dict):
                raise ValueError(err)
            for req_field in required:
                val = row.get(req_field)
                if (req_field not in row or val is None) and contract_key == "registration_roster.jsonl" and req_field == "registration_type":
                    val = row.get("role")
                if val is None:
                    raise ValueError(err)
                if isinstance(val, str) and not val.strip():
                    raise ValueError(err)
                if isinstance(val, (list, dict)) and not val:
                    raise ValueError(err)


def inspect_domain_admission(source: RefreshInput) -> dict[str, Any]:
    """Classify admitted vs unsupported domains against CONSUMABLE_DOMAIN_CONTRACTS."""
    expanded = source.expanded_files()
    admitted: list[str] = []
    unsupported: list[str] = []
    for rel in sorted(expanded):
        if rel in _SKIP_ADMISSION_FILES or rel.startswith(("evidence/", "inbox/", "shards/")):
            continue
        contract_key = match_domain_contract(rel)
        if contract_key is not None:
            _validate_admitted_contract(rel, expanded[rel], contract_key)
            admitted.append(rel)
        else:
            unsupported.append(rel)
    version = str(source.version or "legacy")
    schema_family = "0.2.x" if CONTRACT_VERSION_02X.fullmatch(version) else version
    return {
        "schema_family": schema_family,
        "contract_version": version,
        "admitted_domains": admitted,
        "unsupported_domains": unsupported,
    }


def json_objects(blob, error):
    if blob is None:
        return []
    try:
        rows = [json.loads(line) for line in blob.splitlines() if line.strip()]
    except (ValueError, UnicodeError):
        raise ValueError(error) from None
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError(error)
    return rows


def _valid_id(value, prefix=""):
    return isinstance(value, str) and value.startswith(prefix) and _ID.fullmatch(value) is not None


def _valid_season(value):
    match = _SEASON.fullmatch(value) if isinstance(value, str) else None
    return bool(match and int(match[2]) == int(match[1]) + 1)


def _instant(value):
    if not isinstance(value, str):
        raise ValueError("INVALID_EFFECTIVE_TIME")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("INVALID_EFFECTIVE_TIME")
    return instant.astimezone(timezone.utc).isoformat()


def _registration_time(value):
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value).isoformat()
    return _instant(value)


def _same_registration_time(left, right):
    if left is None or right is None:
        return left == right
    return left == right or ((len(left) == 10 or len(right) == 10) and left[:10] == right[:10])


def _registration_order(row):
    return row.get("effective_at") or "", row.get("published_at") or ""


def _legacy_registration_time(row):
    try:
        return _registration_time(row.get("effective_at") or row.get("published_at") or row.get("known_time"))
    except ValueError:
        return None


def _url_host(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme == "https" and not url.username and not url.password and url.port in (None, 443):
            return url.hostname
    except ValueError:
        pass
    return None


def _authority(url, *, control=False):
    host = _url_host(url)
    if host is None:
        return False
    settings = os.environ.get("CBA_KB_REFRESH_AUTHORITY_HOSTS", "")
    configured = {part.strip().lower() for part in settings.split(",") if part.strip()}
    # .test is reserved for offline transport fixtures. It never grants trust
    # to an unconfigured production source.
    if configured:
        return host in configured
    if host.endswith(".test"):
        return True
    return not control and host in _CBA_HOSTS


def trusted_controls(source, name):
    files_map = source.expanded_files() if hasattr(source, "expanded_files") else source.files
    blob = files_map.get(name)
    if blob is None or source.manifest_sha is None:
        return []
    code = "INVALID_REFRESH_CONTROL"
    if name == "coverage_scope.json":
        try:
            document = json.loads(blob)
            rows = document["scopes"]
            if document["schema"] != "cba-kb.coverage-scope.v1" or not isinstance(rows, list):
                raise ValueError(code)
        except (ValueError, KeyError, TypeError, UnicodeError):
            raise ValueError(code) from None
    else:
        rows = json_objects(blob, code)
    return [
        row for row in rows if isinstance(row, dict)
        and _authority(row.get("source_url"), control=True)
        and verified_evidence(source, row.get("raw_sha256"))
    ]


def verified_evidence(source, digest):
    files_map = source.expanded_files() if hasattr(source, "expanded_files") else source.files
    return isinstance(digest, str) and any(
        original_digest(name) == digest and sha256(blob).hexdigest() == digest
        for name, blob in files_map.items() if name.startswith("evidence/")
    )


def _is_historical(name):
    contract_key = match_domain_contract(name)
    if contract_key and CONSUMABLE_DOMAIN_CONTRACTS.get(contract_key, {}).get("historical"):
        return True
    path = Path(name)
    return (
        name in _HISTORY_ARRAYS or path.stem in _HISTORY_TABLES
        or path.name.startswith("season_stats") or "game_logs" in path.parts[:-1]
        or (path.parts[0] == "clubs" and path.name in {"club_pack.json", "club_context.json"})
        or (path.suffix == ".csv" and ("注册" in name or "registration" in name.lower() or path.stem in {"master", "foreign_rows", "master_rows"}))
    )


def _array_values(doc, field):
    rows = doc.get(field, []) if isinstance(doc, dict) else doc
    if field == "profiles" and isinstance(rows, dict):
        return [dict(value, person_uid=value.get("person_uid") or key)
                for key, value in rows.items() if isinstance(value, dict)]
    return rows if isinstance(rows, list) else []


def _history_key(name, row, field):
    if field and row.get(field):
        return row[field]
    if name == "social_profiles.json":
        subject = row.get("organization_id") or row.get("person_uid")
        return (subject, row.get("platform"), row.get("account_handle_or_id") or row.get("clean_profile_url"))
    return canonical_json_bytes(row)


def _merge_array(name, old, new):
    field, key = _HISTORY_ARRAYS[name]
    rows = {}
    is_bio = name in ("person_bio_profiles.json", "bio_profiles.json")
    for doc in (json.loads(old), json.loads(new)):
        for row in _array_values(doc, field):
            if not isinstance(row, dict):
                continue
            identifier = _history_key(name, row, key)
            previous = rows.get(identifier, {})
            if is_bio:
                merged = merge_non_empty_bio_fields(previous, row)
            else:
                merged = {**previous, **row}
                for histories in ("record_links", "role_tenures", "aliases", "provider_player_ids", "linked_player_uids"):
                    if histories in previous and histories in row:
                        members = {canonical_json_bytes(x): x for x in previous[histories] + row[histories]}
                        merged[histories] = list(members.values())
            rows[identifier] = merged
    doc = json.loads(new)
    return canonical_json_bytes({**(doc if isinstance(doc, dict) else {}), field: list(rows.values())})


def _row_key(name, row):
    path = Path(name)
    stem = path.stem
    if stem in {"injury_availability_events", "roster_change_events"}:
        return row.get("event_id")
    if stem == "official_events":
        return (row.get("event_id"), row.get("revision_id")) if row.get("event_id") else None
    if stem == "social_posts":
        return (row.get("platform"), row.get("post_id")) if row.get("post_id") else None
    if stem == "story_records":
        return row.get("story_id")
    if stem == "match_results":
        return row.get("game_id")
    if stem == "resolver_decisions":
        return row.get("decision_id")
    if stem in {"master_rows", "domestic_registrations", "foreign_rows"}:
        return row.get("record_key")
    return row.get("record_id")


def _merge_csv(old, new):
    rows = {}
    columns = {}
    for blob in (old, new):
        reader = csv.DictReader(io.StringIO(blob.decode("utf-8-sig"), newline=""))
        for row in reader:
            if None in row:
                raise ValueError("INVALID_HISTORICAL_CSV")
            rows[row.get("record_key") or canonical_json_bytes(row)] = row
        columns.update(dict.fromkeys(reader.fieldnames or ()))
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=list(columns), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows.values())
    return stream.getvalue().encode("utf-8")


def _expand_history_source(item) -> dict[str, bytes]:
    if hasattr(item, "expanded_files"):
        return item.expanded_files()
    if isinstance(item, Mapping):
        tar_blob = item.get("shared_core.tar.gz")
        if tar_blob:
            return {**unpack_shared_core_tar(tar_blob), **item}
        return dict(item)
    return {}


def assemble_business_files(latest, history, previous):
    """Keep previous business inputs and merge named domains from read-only roots."""
    files = {}
    latest_files = latest.expanded_files() if hasattr(latest, "expanded_files") else dict(latest.files)
    history_maps = [_expand_history_source(item) for item in history]
    for source in (*previous, *history_maps, latest_files):
        is_latest = source is latest_files
        for name, blob in source.items():
            if not name.startswith(("evidence/", "inbox/", "shards/")) and name not in _SKIP_ADMISSION_FILES:
                contract_key = match_domain_contract(name)
                if contract_key is None:
                    continue
            else:
                contract_key = None
            if not is_latest and not _is_historical(name):
                continue
            contract = CONSUMABLE_DOMAIN_CONTRACTS.get(contract_key or "", {})
            strategy = contract.get("merge_strategy")
            old = files.get(name)
            if old is not None and old != blob and name in _HISTORY_ARRAYS:
                blob = _merge_array(name, old, blob)
            elif old is not None and old != blob and _is_historical(name) and Path(name).suffix == ".csv":
                blob = _merge_csv(old, blob)
            elif (
                old is not None and old != blob and _is_historical(name)
                and strategy != "replace"
                and Path(name).suffix in {".json", ".jsonl"}
                and Path(name).name not in {"club_pack.json", "club_context.json"}
            ):
                if Path(name).stem == "match_results":
                    merged_matches = deduplicate_match_results(
                        _parse_json_or_jsonl_bytes(old) + _parse_json_or_jsonl_bytes(blob)
                    )
                    blob = (jsonl_bytes(merged_matches) if name.endswith(".jsonl")
                            else canonical_json_bytes(merged_matches))
                elif name.endswith(".jsonl") or (old.lstrip().startswith(b"[") and blob.lstrip().startswith(b"[")):
                    existing = {}
                    for row in _parse_json_or_jsonl_bytes(old) + _parse_json_or_jsonl_bytes(blob):
                        existing[_row_key(name, row) or canonical_json_bytes(row)] = row
                    blob = (jsonl_bytes(list(existing.values())) if name.endswith(".jsonl")
                            else canonical_json_bytes(list(existing.values())))
            files[name] = blob
    grouped = defaultdict(list)
    for name, value in files.items():
        if Path(name).stem == "story_records":
            grouped["story_records.jsonl"].extend(_parse_json_or_jsonl_bytes(value))
    if grouped:
        for name in ("story_records.json", "story_records.jsonl"):
            files.pop(name, None)
        files["story_records.jsonl"] = jsonl_bytes(list({
            row.get("story_id") or canonical_json_bytes(row): row
            for row in grouped["story_records.jsonl"]
        }.values()))
    return files


def registration_rows(source, people, orgs, quarantine, *, uid_remap=None):
    owner_by_id = defaultdict(set)
    for uid, profile in people.items():
        ids = list(profile.get("provider_player_ids") or [])
        for single_key in ("cba_player_id", "provider_player_id"):
            sv = profile.get(single_key)
            if sv is not None and str(sv).strip():
                ids.append(sv)
        for link in profile.get("record_links") or []:
            key = link.get("record_key", "") if isinstance(link, dict) else ""
            if isinstance(key, str) and key.startswith("cba_player_id:") and link.get("link_status", "same") == "same":
                ids.append(key.partition(":")[2])
        for pid in ids:
            owner_by_id[str(pid)].add(uid)
    remap = uid_remap or {}
    output = []
    # Un-manifested history/seed dirs must not expand shared_core.tar.gz for registration_roster.jsonl,
    # otherwise unverified historical copies conflict with verified source rows (REQ-265-1).
    if getattr(source, "manifest_sha", None) is None:
        files_map = source.files
    else:
        files_map = source.expanded_files() if hasattr(source, "expanded_files") else source.files
    for row in json_objects(files_map.get("registration_roster.jsonl"), "REGISTRATION_INPUT_INVALID"):
        raw_uid, org = row.get("person_uid"), row.get("organization_id")
        uid = remap.get(raw_uid, raw_uid) if isinstance(raw_uid, str) else raw_uid
        pid = row.get("provider_player_id")
        if type(pid) not in (str, int):
            pid = None
        verified_owners = owner_by_id.get(str(pid), set())
        if not uid and len(verified_owners) == 1:
            uid = next(iter(verified_owners))
        if (not _valid_id(uid, "PERS-") or not _valid_id(org, "ORG-") or org not in orgs
                or (verified_owners and verified_owners != {uid})):
            quarantine["REGISTRATION_IDENTITY_OR_SCOPE"] += 1
            continue
        raw_role = str(row.get("role") or "").strip()
        kind = row.get("registration_type") or (
            "DOMESTIC" if raw_role.upper() == "PLAYER" else ("STAFF" if raw_role else None)
        )
        season = row.get("season")
        if not raw_role and kind in {"DOMESTIC", "FOREIGN"}:
            raw_role = "PLAYER"
        role = normalize_coach_role_code(raw_role) if kind == "STAFF" else raw_role.upper()
        name = row.get("canonical_name") or row.get("player_name")
        if (kind not in {"DOMESTIC", "FOREIGN", "STAFF"} or not _valid_season(season)
                or not role or (kind == "STAFF") == (role == "PLAYER")
                or not isinstance(name, str) or not name.strip()):
            quarantine["REGISTRATION_FIELD_INVALID"] += 1
            continue
        try:
            published = _registration_time(row.get("published_at"))
            effective = _registration_time(row.get("effective_at")) or published
        except ValueError:
            quarantine["REGISTRATION_TIME_INVALID"] += 1
            continue
        raw_status_text = str(row.get("registration_status_raw") or "").strip()
        status = str(row.get("status") or "REGISTERED").upper()
        if raw_status_text == "预注册完成" and status in {"REGISTERED", "ACTIVE", "PRE_REGISTERED", ""}:
            status = "PRE_REGISTERED"
        if status not in {"ACTIVE", "REGISTERED", "PRE_REGISTERED", "CANCELLED", "CANCELED", "WAIVED", "TRANSFERRED", "DELETED"}:
            quarantine["REGISTRATION_STATUS_UNKNOWN"] += 1
            continue
        url = row.get("source_url")
        evidenced = verified_evidence(source, row.get("raw_sha256"))
        rights = row.get("rights")
        visible = row.get("visibility")
        public = evidenced and source.manifest_sha is not None and _authority(url) and (
            (isinstance(rights, dict) and rights.get("public_export_allowed") is True and visible == "public_safe")
            or ("rights" not in row and "visibility" not in row)
        )
        if not public:
            quarantine["REGISTRATION_PUBLIC_RIGHTS_UNVERIFIED"] += 1
        try:
            valid_to = _registration_time(row.get("valid_to"))
        except ValueError:
            quarantine["REGISTRATION_TIME_INVALID"] += 1
            continue
        if valid_to and (not effective or valid_to <= effective or _same_registration_time(valid_to, effective)):
            quarantine["REGISTRATION_INVALID_INTERVAL"] += 1
            continue
        if status not in {"REGISTERED", "ACTIVE", "PRE_REGISTERED"} and (not effective or not evidenced or not _authority(url)):
            quarantine["REGISTRATION_OPERATION_UNVERIFIED"] += 1
            continue
        norm_status_code, display_status = normalize_registration_status_zh(status, raw_status_text)
        raw_prio = row.get("source_priority")
        try:
            source_priority = int(raw_prio) if raw_prio is not None else 100
        except (TypeError, ValueError):
            source_priority = 100
        row_dict = dict(
            person_uid=uid, organization_id=org, season=season, role=role, registration_type=kind,
            canonical_name=name.strip(), source_url=url if _url_host(url) else None,
            effective_at=effective, published_at=published, valid_to=valid_to, status=status,
            display_status=display_status,
            registration_status_raw=raw_status_text or display_status,
            registration_stage=str(row.get("registration_stage") or "").strip() or None,
            registration_method=str(row.get("registration_method") or "").strip() or None,
            contract_category=str(row.get("contract_category") or "").strip() or None,
            contract_expires_on=validate_iso_date_or_none(row.get("contract_expires_on")),
            contract_term_raw=str(row.get("contract_term_raw") or row.get("contract_term_official") or "").strip() or None,
            former_club_raw=str(row.get("former_club_raw") or row.get("former_club") or "").strip() or None,
            notice_deadline_raw=str(row.get("notice_deadline_raw") or row.get("notice_deadline") or "").strip() or None,
            remarks=str(row.get("remarks") or "").strip() or None,
            source_priority=source_priority,
            field_states=dict(row.get("field_states")) if isinstance(row.get("field_states"), dict) else {},
            public=public, producer_player_id=str(pid) if isinstance(pid, (str, int)) and pid else None,
            evidence_sha256=row.get("raw_sha256") if evidenced else None,
            record_id=row.get("record_id") if _valid_id(row.get("record_id")) else None,
        )
        for opt_k in ("player_en", "position", "jersey_number", "nationality", "birth_year"):
            ov = row.get(opt_k)
            if ov is not None and str(ov).strip():
                row_dict[opt_k] = ov.strip() if isinstance(ov, str) else ov
        output.append(row_dict)
    return output


def registration_scope(row):
    return (
        row.get("organization_id"),
        row.get("season"),
        row.get("role") or "PLAYER",
        row.get("registration_type"),
    )


def registration_key(row):
    return (*registration_scope(row), row.get("person_uid"))


def _calendar_cutoff(value):
    try:
        return _instant(value)
    except ValueError:
        return datetime.combine(date.fromisoformat(value), time.max, timezone.utc).isoformat()


def _staff_evidence_key(row):
    if (row.get("registration_type") != "STAFF" or row.get("status") not in {"REGISTERED", "ACTIVE"}
            or not row.get("public") or not row.get("evidence_sha256") or not row.get("source_url")):
        return None
    return canonical_json_bytes({key: value for key, value in row.items() if key != "person_uid"})


def _replayed_staff_assertions(old, incoming):
    identities = []
    for rows in (old, incoming):
        grouped = defaultdict(set)
        for row in rows:
            key = _staff_evidence_key(row)
            if key is not None:
                grouped[key].add(row["person_uid"])
        identities.append(grouped)
    previous, current = identities
    # The same singleton evidence can be replayed with a regenerated identifier.
    # Do not merge identity records or suppress two IDs asserted in the same batch.
    return {key for key, uids in current.items() if len(uids) == len(previous.get(key, ())) == 1
            and uids != previous[key]}


def registration_projection(
    old,
    incoming,
    legacy,
    scopes,
    observed_until,
    quarantine,
    identity_links=None,
    *,
    conflicts_out=None,
    dispositions_out=None,
):
    cutoff = _calendar_cutoff(observed_until)
    replayed = _replayed_staff_assertions(old, incoming)
    retained_staff = [row for row in old if _staff_evidence_key(row) in replayed]
    if replayed:
        quarantine["STAFF_ASSERTION_REPLAY"] += len(replayed)
        incoming = [row for row in incoming if _staff_evidence_key(row) not in replayed]
    facts = {canonical_json_bytes(row): row for row in [*old, *incoming]}
    blocked = {}
    for scope in scopes:
        if scope.get("domain") != "registration" or scope.get("status") != "AUTHORITATIVE_COMPLETE":
            continue
        try:
            until = _instant(scope.get("effective_at"))
        except ValueError:
            quarantine["COVERAGE_TIME_INVALID"] += 1
            continue
        if until > cutoff or not all(registration_scope(scope)):
            continue
        incoming_keys = {registration_key(row) for row in [*incoming, *retained_staff]
                         if row["public"] and (not row.get("effective_at") or row["effective_at"] <= until)}
        for row in [*old, *legacy]:
            key = registration_key(row)
            when = _legacy_registration_time(row)
            if (registration_scope(row) == registration_scope(scope) and key not in incoming_keys
                    and when and when <= until and (len(when) != 10 or when != until[:10])):
                closed = dict(row, status="CANCELLED", effective_at=until, published_at=until,
                              valid_to=None, reason="AUTHORITATIVE_ABSENCE")
                facts[canonical_json_bytes(closed)] = closed

    by_key = defaultdict(list)
    for row in facts.values():
        if all(value <= cutoff for value in _registration_order(row)):
            by_key[registration_key(row)].append(row)
    current = {}
    for key, revisions in by_key.items():
        newest = max(revisions, key=_registration_order)
        moment = newest.get("effective_at")
        latest = [row for row in revisions if
                  _same_registration_time(row.get("effective_at"), moment) and (
                      _registration_order(row) == _registration_order(newest)
                      or (moment and (len(moment) == 10 or len(row["effective_at"]) == 10))
                  )]
        allowed = [row for row in latest if row["status"] in {"REGISTERED", "ACTIVE", "PRE_REGISTERED"}]
        if dispositions_out is not None:
            latest_ids = {id(r) for r in latest}
            for rev in revisions:
                if id(rev) not in latest_ids:
                    rid = rev.get("record_id") or f"reg:{rev.get('person_uid')}:{rev.get('effective_at')}"
                    dispositions_out.append((rid, "TEMPORAL_SUPERSEDED", rev.get("evidence_sha256") or ""))
        if any(row.get("reason") == "AUTHORITATIVE_ABSENCE" for row in latest):
            blocked[key] = "AUTHORITATIVE_ABSENCE"
            continue
        if len(allowed) != len(latest):
            if allowed:
                quarantine["REGISTRATION_CONFLICT"] += 1
                blocked[key] = "REGISTRATION_CONFLICT"
            else:
                reasons = {
                    row.get("reason") or ("SOURCE_DELETED" if row["status"] == "DELETED" else "REGISTRATION_CANCELLED")
                    for row in latest
                }
                blocked[key] = next(iter(reasons)) if len(reasons) == 1 else "REGISTRATION_CANCELLED"
            continue
        if len({row["canonical_name"] for row in allowed}) != 1:
            quarantine["REGISTRATION_CONFLICT"] += 1
            blocked[key] = "REGISTRATION_CONFLICT"
            continue
        public_allowed = [row for row in allowed if row["public"]]
        if public_allowed and len(public_allowed) != len(allowed):
            allowed = public_allowed
        if len({(row["canonical_name"], row["public"]) for row in allowed}) != 1:
            quarantine["REGISTRATION_CONFLICT"] += 1
            blocked[key] = "REGISTRATION_CONFLICT"
            continue
        if len(allowed) > 1:
            row, row_conflicts, row_disps = resolve_atomic_contract_rows(allowed)
            if conflicts_out is not None and row_conflicts:
                conflicts_out.extend(c.to_dict() for c in row_conflicts)
            if dispositions_out is not None and row_disps:
                for rid, disp in row_disps:
                    dispositions_out.append((rid, disp, row.get("evidence_sha256") or ""))
        else:
            row = allowed[0]
        if row.get("valid_to") and row["valid_to"] <= cutoff:
            blocked[key] = "REGISTRATION_INTERVAL_ENDED"
        elif not row["public"]:
            # An untrusted revision may not erase an independently authorized assertion.
            valid = [prior for prior in revisions if prior["public"] and prior["status"] in {"REGISTERED", "ACTIVE", "PRE_REGISTERED"}
                     and (not prior.get("valid_to") or prior["valid_to"] > cutoff)]
            if valid:
                current[key] = max(valid, key=_registration_order)
            else:
                blocked[key] = "REGISTRATION_RIGHTS_UNVERIFIED"
        elif (identity_links and row.get("producer_player_id")
              and identity_links.manages("CBA_PLAYER_ID", row["producer_player_id"])
              and identity_links.lookup("CBA_PLAYER_ID", row["producer_player_id"]) != {row["person_uid"]}):
            blocked[key] = "IDENTITY_UNMERGED"
        else:
            current[key] = row
    positions = defaultdict(list)
    for key, row in current.items():
        positions[(row["season"], row["role"], row["person_uid"])].append(key)
    for keys in positions.values():
        newest = max(keys, key=lambda key: _registration_order(current[key]))
        when = current[newest]["effective_at"]
        tied = [key for key in keys if _same_registration_time(current[key]["effective_at"], when)]
        if len({key[0] for key in tied}) > 1:
            quarantine["REGISTRATION_CONFLICT"] += len(tied)
            tied = []
        for key in keys:
            if key not in tied:
                blocked[key] = "REGISTRATION_TRANSFERRED" if tied else "REGISTRATION_CONFLICT"
                del current[key]
    return list(facts.values()), current, blocked


def collector_accounts(source, orgs, people, quarantine, *, require_manifest: bool = True):
    profiles = []
    files_map = source.expanded_files() if hasattr(source, "expanded_files") else source.files
    for row in json_objects(files_map.get("social_accounts.jsonl"), "SOCIAL_ACCOUNTS_INPUT_INVALID"):
        if row.get("status") != "VERIFIED":
            quarantine["SOCIAL_SLOT_NOT_VERIFIED"] += 1
            continue
        org, person = row.get("organization_id"), row.get("person_uid")
        platform = {
            "DOUYIN": "DOUYIN",
            "XHS": "XIAOHONGSHU",
            "XIAOHONGSHU": "XIAOHONGSHU",
            "WEIBO": "WEIBO",
        }.get(row.get("platform"))
        url = clean_social_url_and_share_text(row.get("profile_url") or "")
        host = _url_host(url)
        rights = row.get("rights")
        has_rights = isinstance(rights, dict) and rights.get("public_export_allowed") is True
        operator = (row.get("operator_type") or "ATHLETE_SELF") if person else "CLUB_OFFICIAL_BLUE_V"
        correct_subject = ((not person and org in orgs and row.get("badge") == "OFFICIAL_CLUB_BLUE_V")
                           or (person in people and operator in {"ATHLETE_SELF", "COACH_SELF"}))
        try:
            verified_at = _instant(row.get("verified_at"))
        except ValueError:
            verified_at = None
        expected_hosts = {
            "DOUYIN": {"www.douyin.com", "douyin.com"},
            "XIAOHONGSHU": {"www.xiaohongshu.com", "xiaohongshu.com"},
            "WEIBO": {"weibo.com", "www.weibo.com", "m.weibo.cn"},
        }
        if ((require_manifest and source.manifest_sha is None) or not correct_subject or not has_rights
                or row.get("visibility") != "public_safe"
                or host not in expected_hosts.get(platform, ()) or not verified_at
                or not isinstance(row.get("platform_uid"), str) or not row["platform_uid"]
                or not verified_evidence(source, row.get("raw_sha256"))):
            quarantine["SOCIAL_PUBLIC_RIGHTS_OR_PROOF_UNVERIFIED"] += 1
            continue
        profiles.append(dict(
            person_uid=person or org, organization_id=org, platform=platform,
            account_handle_or_id=row["platform_uid"], clean_profile_url=url,
            verification_badge=row.get("badge") or "", operator_type=operator,
            account_status="HUMAN_VERIFIED", verification_source="COLLECTOR_VERIFIED",
            verified_at=verified_at,
        ))
    return profiles


def deduplicate_stats(rows, *, games=False, merges=None):
    dimensions = ("person_uid", "competition", "season")
    dimensions += (("game_id", "team_id") if games else ("match_type", "scope", "team_id"))
    dimensions += ("semantic_grain",)
    records = {}
    def _dim_val(r, name):
        if not games and name == "match_type":
            v = r.get("competition_phase") if r.get("competition_phase") is not None else (
                r.get("match_type") if r.get("match_type") is not None else r.get("phase")
            )
            if v is None:
                return None
            su = str(v).strip().upper()
            if su in ("PLAYOFFS", "PLAYOFF", "2", "季后赛"):
                return "PLAYOFFS"
            if su in ("REGULAR", "REGULAR_SEASON", "1", "常规赛"):
                return "REGULAR"
            return str(v)
        return r.get(name)

    for row in rows:
        grain = tuple(_dim_val(row, name) for name in dimensions)
        identifier = row.get("record_id")
        if identifier:
            # IDs are only interchangeable within the same fact. Keep unresolved legacy keys.
            identity = grain if grain[0] else (row.get("player_name"), *grain[1:])
            key = ("record", identifier, identity)
        elif all(value is not None for value in grain):
            key = ("grain", grain)
        else:
            key = canonical_json_bytes(row)
        records[key] = row
    for key, row in list(records.items()):
        if (not isinstance(key, tuple) or key[0] != "record" or key not in records
                or not row.get("person_uid") or any(value is None for value in key[2])):
            continue
        target_id = row.get("supersedes_record_id")
        target_key = ("record", target_id, key[2])
        target = records.get(target_key) if target_id and target_id != key[1] else None
        if target:
            # Supersession cannot remove an unrelated or differently scoped historical fact.
            del records[target_key]
            if merges is not None:
                merges.append((target, row))

    if games:
        _STAT_COMPLETENESS_FIELDS = (
            "points", "rebounds", "assists", "minutes_played",
            "field_goals_made", "field_goals_attempted",
            "three_point_made", "three_point_attempted",
            "free_throws_made", "free_throws_attempted",
        )

        def _row_completeness(r: Mapping[str, Any]) -> tuple[int, int]:
            m = r.get("metrics")
            non_null = sum(1 for v in m.values() if v is not None) if isinstance(m, Mapping) else 0
            non_null += sum(1 for fld in _STAT_COMPLETENESS_FIELDS if r.get(fld) is not None)
            has_hyphen = 1 if "-" in str(r.get("season") or "") else 0
            return (non_null, has_hyphen)

        by_natural: dict[tuple[Any, ...], tuple[Any, dict[str, Any]]] = {}
        for key, row in list(records.items()):
            p_ident = row.get("person_uid") or row.get("provider_player_id") or row.get("player_name")
            gid = row.get("game_id")
            if not (p_ident and gid):
                continue
            nat = (
                str(p_ident),
                str(row.get("competition") or "CBA"),
                str(gid),
            )
            prev_pair = by_natural.get(nat)
            if prev_pair is None:
                by_natural[nat] = (key, row)
                continue
            prev_key, prev_row = prev_pair
            cur_ts = str(row.get("captured_at") or (row.get("provenance") or {}).get("captured_at") or "")
            prev_ts = str(prev_row.get("captured_at") or (prev_row.get("provenance") or {}).get("captured_at") or "")
            cur_legacy = str(row.get("record_id") or "").startswith("legacy-")
            prev_legacy = str(prev_row.get("record_id") or "").startswith("legacy-")
            if cur_ts != prev_ts:
                take_cur = cur_ts > prev_ts
            elif cur_legacy != prev_legacy:
                take_cur = prev_legacy and not cur_legacy
            else:
                take_cur = _row_completeness(row) >= _row_completeness(prev_row)
            if take_cur:
                del records[prev_key]
                by_natural[nat] = (key, row)
                if merges is not None:
                    merges.append((prev_row, row))
            else:
                del records[key]
                if merges is not None:
                    merges.append((row, prev_row))
    else:
        def _season_row_completeness(r: Mapping[str, Any]) -> tuple[int, int, int]:
            st = r.get("season_totals")
            st_cnt = sum(1 for v in st.values() if v is not None) if isinstance(st, Mapping) else 0
            sz = r.get("shot_zones")
            sz_cnt = sum(1 for v in sz.values() if v is not None) if isinstance(sz, Mapping) else 0
            top_cnt = sum(1 for v in r.values() if v is not None)
            return (st_cnt, sz_cnt, top_cnt)

        by_nat_season: dict[tuple[Any, ...], tuple[Any, dict[str, Any]]] = {}
        for key, row in list(records.items()):
            p_ident = row.get("person_uid") or row.get("provider_player_id") or row.get("player_name")
            sea = row.get("season")
            if not (p_ident and sea):
                continue
            nat_s = (
                str(p_ident),
                str(row.get("competition") or "CBA"),
                str(sea),
                str(_dim_val(row, "match_type") or "REGULAR"),
                str(row.get("scope") or ""),
                str(row.get("team_id") or row.get("club") or ""),
                str(row.get("semantic_grain") or ""),
            )
            prev_pair = by_nat_season.get(nat_s)
            if prev_pair is None:
                by_nat_season[nat_s] = (key, row)
                continue
            prev_key, prev_row = prev_pair
            if row.get("record_id") and prev_row.get("record_id") and row.get("record_id") != prev_row.get("record_id"):
                continue
            cur_ts = str(row.get("captured_at") or (row.get("provenance") or {}).get("captured_at") or "")
            prev_ts = str(prev_row.get("captured_at") or (prev_row.get("provenance") or {}).get("captured_at") or "")
            if cur_ts != prev_ts:
                take_cur = cur_ts > prev_ts
            else:
                take_cur = _season_row_completeness(row) >= _season_row_completeness(prev_row)
            if take_cur:
                del records[prev_key]
                by_nat_season[nat_s] = (key, row)
                if merges is not None:
                    merges.append((prev_row, row))
            else:
                del records[key]
                if merges is not None:
                    merges.append((row, prev_row))
    return list(records.values())


def deduplicate_match_results(rows, *, organizations=None):
    """Normalize clubs, preserve None for unplayed scores, and fold match_results by game_id."""
    from .club_registry import ClubRegistry

    registry = ClubRegistry(organizations=organizations) if organizations else ClubRegistry.builtin()
    by_gid: dict[str, dict[str, Any]] = {}
    for raw in rows or ():
        if not isinstance(raw, Mapping):
            continue
        row = dict(raw)
        gid = str(row.get("game_id") or "").strip()
        if not gid:
            continue
        season = str(row.get("season") or "").strip() or None
        for side in ("home", "away"):
            oid_key = f"{side}_org_id"
            team_key = f"{side}_team"
            name_key = f"{side}_team_name"
            cand = str(row.get(oid_key) or row.get(team_key) or row.get(name_key) or "").strip()
            if cand:
                res = registry.resolve_strict(cand, season=season)
                if res.status == "RESOLVED" and res.organization_id:
                    row[oid_key] = res.organization_id
        status = str(row.get("status") or "").strip().upper()
        if status in ("SCHEDULED", "POSTPONED"):
            row["home_score"] = None
            row["away_score"] = None
            row["quarter_scores"] = None
            row["quarter_scores_status"] = "MISSING"
        elif row.get("quarter_scores") is not None:
            from .game_stats import normalize_quarter_scores

            norm_qs, qs_status = normalize_quarter_scores(
                row.get("quarter_scores"),
                home_score=row.get("home_score"),
                away_score=row.get("away_score"),
            )
            row["quarter_scores"] = norm_qs
            row["quarter_scores_status"] = qs_status
        prev = by_gid.get(gid)
        if prev is None:
            by_gid[gid] = row
            continue
        prev_status = str(prev.get("status") or "").strip().upper()
        if status == "FINAL" and prev_status != "FINAL":
            by_gid[gid] = row
        elif prev_status == "FINAL" and status != "FINAL":
            continue
        else:
            from .known_time import known_instant

            cur_ts = str(row.get("captured_at") or "").strip()
            prev_ts = str(prev.get("captured_at") or "").strip()
            cur_dt = known_instant(cur_ts)
            prev_dt = known_instant(prev_ts)
            if cur_dt is not None and prev_dt is not None:
                newer_or_equal = cur_dt >= prev_dt
            else:
                newer_or_equal = cur_ts >= prev_ts
            if row.get("supersedes_record_id") or newer_or_equal:
                by_gid[gid] = row
    return sorted(by_gid.values(), key=lambda r: (str(r.get("game_date") or ""), str(r.get("game_id") or "")), reverse=True)


def _season_start_year(season: str | None) -> int | None:
    if not isinstance(season, str):
        return None
    m = _SEASON.search(season.strip())
    return int(m.group(1)) if m else None


def _build_org_lookup(organizations: list[dict]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for org in organizations:
        if not isinstance(org, dict):
            continue
        oid = str(org.get("organization_id") or "").strip()
        if not oid:
            continue
        for val in (oid, org.get("canonical_name"), org.get("short_name"), org.get("cba_team_id"), *(org.get("aliases") or ())):
            if val and str(val).strip():
                lookup[str(val).strip().casefold()] = oid
    return lookup


def _split_strong_id(sid: str) -> tuple[str, str] | None:
    if ":" not in sid:
        return None
    sys_name, _, ext_id = sid.partition(":")
    sys_up = sys_name.strip().upper()
    ext_s = ext_id.strip()
    if not sys_up or not ext_s:
        return None
    return sys_up, ext_s


def _person_strong_ids(
    person: dict,
    extra_pids: set[str],
    ext_links_by_uid: dict[str, set[str]],
    revoked_keys: set[tuple[str, str, str]] = frozenset(),
) -> set[str]:
    uid = str(person.get("person_uid") or "").strip()
    candidates: set[str] = set(extra_pids)
    for single_key in ("cba_player_id", "provider_player_id"):
        sv = person.get(single_key)
        if sv is not None and str(sv).strip():
            candidates.add(f"cba_player_id:{str(sv).strip()}")
    for pid in person.get("provider_player_ids") or ():
        if pid is not None and str(pid).strip():
            candidates.add(f"cba_player_id:{str(pid).strip()}")
    for link in person.get("record_links") or ():
        if isinstance(link, dict) and link.get("link_status", "same") == "same":
            key = str(link.get("record_key") or "").strip()
            if key:
                candidates.add(key)
    candidates.update(ext_links_by_uid.get(uid, ()))

    filtered: set[str] = set()
    for sid in candidates:
        parsed = _split_strong_id(sid)
        if parsed is not None and (parsed[0], parsed[1], uid) in revoked_keys:
            continue
        filtered.add(sid)
    return filtered


def resolve_identity_merges(
    persons: list[dict],
    reg_rows: list[dict],
    organizations: list[dict],
    identity_links: object | None = None,
    unmerge_rows: list[dict] | None = None,
    *,
    seed_uids: set[str] | None = None,
) -> tuple[list[dict], dict[str, str], list[dict], list[dict], list[dict]]:
    """REQ-257-E1 three-tier deterministic identity resolution (P1 -> P2 -> P3).

    Returns:
        (merged_persons, uid_remap, merge_ledger, filtered_reg_rows, unresolved_registrations)
    """
    seed_set = set(seed_uids or ())
    org_lookup = _build_org_lookup(organizations)

    blocked_pairs: set[frozenset[str]] = set()
    revoked_keys: set[tuple[str, str, str]] = set()
    for row in unmerge_rows or ():
        if not isinstance(row, dict):
            continue
        u1 = row.get("person_uid")
        u2 = row.get("target_person_uid") or row.get("source_person_uid")
        if isinstance(u1, str) and isinstance(u2, str) and u1.startswith("PERS-") and u2.startswith("PERS-") and u1 != u2:
            blocked_pairs.add(frozenset((u1, u2)))
        sys_name, ext_id = row.get("external_system"), row.get("external_id")
        if isinstance(sys_name, str) and isinstance(ext_id, str) and isinstance(u1, str) and u1.startswith("PERS-"):
            revoked_keys.add((sys_name.strip().upper(), ext_id.strip(), u1))

    if identity_links is not None:
        for rkey in getattr(identity_links, "_revocations", ()):
            if isinstance(rkey, tuple) and len(rkey) == 3:
                revoked_keys.add((str(rkey[0]).upper(), str(rkey[1]), str(rkey[2])))

    ext_links_by_uid: dict[str, set[str]] = defaultdict(set)
    if identity_links is not None:
        for (sys_name, ext_id), link_rows in getattr(identity_links, "_by_external", {}).items():
            for lr in link_rows:
                uid = lr.get("person_uid")
                if uid and (str(sys_name).upper(), str(ext_id), uid) not in revoked_keys:
                    ext_links_by_uid[uid].add(f"{sys_name}:{ext_id}".casefold())

    reg_pids_by_uid: dict[str, set[str]] = defaultdict(set)
    reg_tenures_by_uid: dict[str, list[tuple[str, str, int | None]]] = defaultdict(list)
    for row in reg_rows:
        if not isinstance(row, dict):
            continue
        uid = str(row.get("person_uid") or "").strip()
        if not uid.startswith("PERS-"):
            continue
        pid = row.get("provider_player_id")
        if pid is not None and str(pid).strip() and ("CBA_PLAYER_ID", str(pid).strip(), uid) not in revoked_keys:
            reg_pids_by_uid[uid].add(f"cba_player_id:{str(pid).strip()}")
        oid = org_lookup.get(str(row.get("organization_id") or row.get("club") or "").strip().casefold(), "")
        role = str(row.get("role") or "PLAYER").strip().upper()
        yr = _season_start_year(row.get("season"))
        if oid:
            reg_tenures_by_uid[uid].append((oid, role, yr))

    by_uid: dict[str, dict] = {}
    for p in persons:
        if isinstance(p, dict) and str(p.get("person_uid") or "").startswith("PERS-"):
            by_uid[p["person_uid"]] = dict(p)

    def _pick_canonical(uids: set[str]) -> str:
        return min(uids, key=lambda u: (0 if u in seed_set else 1, u))

    uid_remap: dict[str, str] = {}
    merge_ledger: list[dict] = []
    cluster_members: dict[str, set[str]] = {uid: {uid} for uid in by_uid}

    def _resolve_root(uid: str) -> str:
        seen = set()
        cur = uid
        while cur in uid_remap and cur not in seen:
            seen.add(cur)
            cur = uid_remap[cur]
        return cur

    def _can_merge_roots(root_a: str, root_b: str) -> bool:
        if root_a == root_b:
            return False
        members_a = cluster_members.get(root_a, {root_a})
        members_b = cluster_members.get(root_b, {root_b})
        has_grass_a = any(str(u).startswith("PERS-GRASS-") for u in members_a)
        has_grass_b = any(str(u).startswith("PERS-GRASS-") for u in members_b)
        if has_grass_a != has_grass_b:
            return False
        for ua in members_a:
            for ub in members_b:
                if frozenset((ua, ub)) in blocked_pairs:
                    return False
        return True

    def _merge_roots(src_root: str, dst_root: str) -> None:
        uid_remap[src_root] = dst_root
        cluster_members.setdefault(dst_root, {dst_root}).update(cluster_members.get(src_root, {src_root}))

    # P1: Strong External ID merge (and block revoked-ID pairs from P2 re-merge)
    by_ext_id: dict[str, set[str]] = defaultdict(set)
    for uid, p in by_uid.items():
        for sid in _person_strong_ids(p, reg_pids_by_uid.get(uid, set()), ext_links_by_uid, revoked_keys):
            by_ext_id[sid.casefold()].add(uid)

    for sys_up, ext_s, revoked_uid in revoked_keys:
        owners = by_ext_id.get(f"{sys_up}:{ext_s}".casefold(), set())
        for owner_uid in owners:
            if owner_uid != revoked_uid:
                blocked_pairs.add(frozenset((revoked_uid, owner_uid)))

    for sid, group in sorted(by_ext_id.items()):
        if len(group) < 2:
            continue
        canonical = _pick_canonical(group)
        for uid in sorted(group):
            src_root = _resolve_root(uid)
            dst_root = _resolve_root(canonical)
            if src_root == dst_root:
                continue
            if not _can_merge_roots(src_root, dst_root):
                continue
            _merge_roots(src_root, dst_root)
            merge_ledger.append({
                "tier": "P1_STRONG_EXTERNAL_ID",
                "source_person_uid": src_root,
                "target_person_uid": dst_root,
                "evidence_key": sid,
            })

    # Helper to get normalized (org_id, role, season_year) tenures for a canonical uid
    def _uid_tenures(uid: str) -> list[tuple[str, str, int | None]]:
        items: list[tuple[str, str, int | None]] = []
        p = by_uid.get(uid, {})
        for t in p.get("role_tenures") or ():
            if not isinstance(t, dict):
                continue
            oid = org_lookup.get(str(t.get("organization_id") or t.get("club") or t.get("organization_name") or "").strip().casefold(), "")
            role = str(t.get("role") or p.get("primary_role") or "PLAYER").strip().upper()
            yr = _season_start_year(t.get("season") or t.get("season_start") or t.get("season_end"))
            if oid:
                items.append((oid, role, yr))
        items.extend(reg_tenures_by_uid.get(uid, ()))
        return items

    # P2: Same-club (incl. aliases) + same-role + adjacent-season unique real-name merge
    # (for entities where at least one side lacks a strong external ID)
    active_roots = sorted({_resolve_root(u) for u in by_uid})
    by_name: dict[str, list[str]] = defaultdict(list)
    for u in active_roots:
        name = str((by_uid.get(u) or {}).get("canonical_name") or "").strip()
        if name:
            by_name[name].append(u)

    for name, group in sorted(by_name.items()):
        if len(group) < 2:
            continue
        # Separate into those with strong IDs and those without
        for src_uid in list(group):
            src_root = _resolve_root(src_uid)
            src_p = by_uid.get(src_root, {})
            if str(src_p.get("status") or "").strip().upper() == "RETIRED":
                continue
            src_sids = _person_strong_ids(src_p, reg_pids_by_uid.get(src_root, set()), ext_links_by_uid, revoked_keys)
            if src_sids:
                continue
            src_tenures = _uid_tenures(src_root)
            if not src_tenures:
                continue
            candidates: set[str] = set()
            for dst_uid in group:
                dst_root = _resolve_root(dst_uid)
                if not _can_merge_roots(src_root, dst_root):
                    continue
                dst_p = by_uid.get(dst_root, {})
                if str(dst_p.get("status") or "").strip().upper() == "RETIRED":
                    continue
                dst_sids = _person_strong_ids(dst_p, reg_pids_by_uid.get(dst_root, set()), ext_links_by_uid, revoked_keys)
                if not dst_sids and (src_root in seed_set) == (dst_root in seed_set):
                    continue
                dst_tenures = _uid_tenures(dst_root)
                for oid1, r1, y1 in src_tenures:
                    if r1 != "PLAYER":
                        continue
                    for oid2, r2, y2 in dst_tenures:
                        if oid1 == oid2 and r1 == r2 and y1 is not None and y2 is not None and abs(y1 - y2) <= 1:
                            candidates.add(dst_root)
            if len(candidates) == 1:
                partner = next(iter(candidates))
                canonical = _pick_canonical({src_root, partner})
                other = partner if canonical == src_root else src_root
                if _can_merge_roots(other, canonical):
                    _merge_roots(other, canonical)
                    merge_ledger.append({
                        "tier": "P2_SAME_CLUB_ADJACENT_SEASON",
                        "source_person_uid": other,
                        "target_person_uid": canonical,
                        "canonical_name": name,
                    })

    # Flatten uid_remap
    uid_remap = {u: _resolve_root(t) for u, t in uid_remap.items() if _resolve_root(t) != u}

    # Rebuild merged persons list
    merged_by_uid: dict[str, dict] = {}
    for uid in sorted(by_uid):
        target = uid_remap.get(uid, uid)
        src_p = by_uid[uid]
        if target not in merged_by_uid:
            merged_by_uid[target] = dict(by_uid.get(target, src_p), person_uid=target)
        dst_p = merged_by_uid[target]
        if uid != target:
            for list_field in ("aliases", "provider_player_ids", "record_links", "role_tenures", "roles"):
                combined = list(dst_p.get(list_field) or []) + list(src_p.get(list_field) or [])
                if combined:
                    deduped = {canonical_json_bytes(x): x for x in combined}
                    dst_p[list_field] = list(deduped.values())

    # P3: Cross-club homonym isolation for unbridged registration rows without strong external ID
    # Only isolate when multiple DISTINCT person_uids share the same canonical_name across different clubs.
    known_name_org_uids: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for uid, p in merged_by_uid.items():
        name = str(p.get("canonical_name") or "").strip()
        if not name:
            continue
        for t in p.get("role_tenures") or ():
            if isinstance(t, dict):
                oid = org_lookup.get(str(t.get("organization_id") or t.get("club") or "").strip().casefold(), "")
                if oid:
                    known_name_org_uids[name][oid].add(uid)
    for row in reg_rows:
        if not isinstance(row, dict):
            continue
        uid = uid_remap.get(str(row.get("person_uid") or ""), str(row.get("person_uid") or ""))
        name = str(row.get("canonical_name") or "").strip()
        oid = org_lookup.get(str(row.get("organization_id") or row.get("club") or "").strip().casefold(), "")
        if name and oid and uid:
            known_name_org_uids[name][oid].add(uid)

    filtered_reg_rows: list[dict] = []
    unresolved_registrations: list[dict] = []
    isolated_uids: set[str] = set()
    for row in reg_rows:
        if not isinstance(row, dict):
            continue
        uid = uid_remap.get(str(row.get("person_uid") or ""), str(row.get("person_uid") or ""))
        name = str(row.get("canonical_name") or "").strip()
        oid = org_lookup.get(str(row.get("organization_id") or row.get("club") or "").strip().casefold(), "")
        pid = row.get("provider_player_id")
        has_strong_id = (pid is not None and bool(str(pid).strip())) or bool(
            _person_strong_ids(merged_by_uid.get(uid, {}), set(), ext_links_by_uid, revoked_keys)
        )
        other_org_uids = {
            other_oid: uids - {uid}
            for other_oid, uids in known_name_org_uids.get(name, {}).items()
            if other_oid != oid and (uids - {uid})
        }
        if name and other_org_uids and not has_strong_id:
            unresolved_registrations.append({
                **row,
                "person_uid": uid,
                "resolution_tier": "P3_CROSS_CLUB_HOMONYM_ISOLATED",
                "conflicting_organizations": sorted(other_org_uids),
            })
            if uid.startswith("PERS-") and uid not in seed_set:
                isolated_uids.add(uid)
            continue
        filtered_reg_rows.append({**row, "person_uid": uid} if uid else row)

    for uid in isolated_uids:
        merged_by_uid.pop(uid, None)

    return list(merged_by_uid.values()), uid_remap, merge_ledger, filtered_reg_rows, unresolved_registrations


def rewrite_rows_uid(rows: list[dict], uid_remap: dict[str, str]) -> list[dict]:
    """Rewrite person_uid / player_uid / person_uids / participants[].person_uid using uid_remap."""
    if not uid_remap:
        return rows
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            out.append(row)
            continue
        updated = dict(row)
        for key in ("person_uid", "player_uid"):
            val = updated.get(key)
            if isinstance(val, str) and val in uid_remap:
                updated[key] = uid_remap[val]
        if isinstance(updated.get("person_uids"), list):
            updated["person_uids"] = [
                uid_remap.get(u, u) if isinstance(u, str) else u
                for u in updated["person_uids"]
            ]
        if isinstance(updated.get("participants"), list):
            updated["participants"] = [
                {**p, "person_uid": uid_remap.get(p["person_uid"], p["person_uid"])}
                if isinstance(p, dict) and isinstance(p.get("person_uid"), str)
                else p
                for p in updated["participants"]
            ]
        out.append(updated)
    return out
