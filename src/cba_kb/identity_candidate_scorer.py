"""League-wide explainable identity candidate scorer (REQ-275 ENG-275-E4).

Read-only CLI helper: scores UNDECIDED rows against known PERS-* records using
name, exact YYYY-MM-DD birth_date (Wikidata/whitepaper), height_cm, and club
timeline overlap. Emits a .draft.jsonl file for manual human signing; NEVER
auto-merges or mutates person_registry.json.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence


def _norm(val: Any) -> str:
    return str(val or "").strip().casefold()


def _parse_height(val: Any) -> Optional[float]:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
        return float(val)
    if isinstance(val, str):
        s = val.strip().replace("cm", "").strip()
        try:
            v = float(s)
            return v if v > 0 else None
        except ValueError:
            return None
    return None


def _person_orgs(person: Mapping[str, Any]) -> set[str]:
    orgs: set[str] = set()
    for k in ("organization_id", "primary_organization_id"):
        v = str(person.get(k) or "").strip()
        if v:
            orgs.add(v)
    for t in person.get("role_tenures") or ():
        if isinstance(t, Mapping) and t.get("organization_id"):
            orgs.add(str(t["organization_id"]).strip())
    return orgs


def score_unresolved_identity_candidates(
    *,
    undecided_rows: Sequence[Mapping[str, Any]],
    persons: Sequence[Mapping[str, Any]],
    bio_profiles: Mapping[str, Mapping[str, Any]],
    external_entity_ids: Mapping[str, Mapping[str, Any]] = (),  # type: ignore[assignment]
    min_score: float = 0.25,
) -> List[Dict[str, Any]]:
    """Score unresolved rows against known persons with explainable feature breakdown."""
    ext_map: Mapping[str, Mapping[str, Any]] = external_entity_ids if isinstance(external_entity_ids, Mapping) else {}
    results: List[Dict[str, Any]] = []
    cand_seq = 0
    for idx, row in enumerate(undecided_rows or ()):
        if not isinstance(row, Mapping):
            continue
        r_name = _norm(row.get("player") or row.get("player_name") or row.get("canonical_name"))
        if not r_name:
            continue
        r_bday = str(row.get("birth_date") or "").strip()
        r_height = _parse_height(row.get("height_cm"))
        r_org = str(row.get("organization_id") or "").strip()
        r_key = str(row.get("record_key") or f"UNDECIDED-{idx:04d}").strip()

        scored_for_row: List[Dict[str, Any]] = []
        for p in persons or ():
            if not isinstance(p, Mapping):
                continue
            uid = str(p.get("person_uid") or "").strip()
            if not uid or uid.upper().startswith("PERS-GRASS-"):
                continue
            p_names = {_norm(p.get("canonical_name"))} | {_norm(a) for a in (p.get("aliases") or ()) if a}
            name_score = 0.40 if r_name in p_names else 0.0
            if name_score == 0.0:
                continue

            bio = bio_profiles.get(uid) or {}
            ext = ext_map.get(uid) or {}
            p_bday = str(bio.get("birth_date") or ext.get("birth_date") or p.get("birth_date") or "").strip()
            if r_bday and p_bday:
                bday_score = 0.35 if r_bday == p_bday else -0.25
            else:
                bday_score = 0.0

            p_height = _parse_height(bio.get("height_cm") or p.get("height_cm"))
            if r_height is not None and p_height is not None:
                diff = abs(r_height - p_height)
                height_score = 0.10 if diff <= 2.0 else (0.04 if diff <= 5.0 else -0.10)
            else:
                height_score = 0.0

            p_orgs = _person_orgs(p)
            club_score = 0.15 if (r_org and r_org in p_orgs) else 0.0

            total = round(max(0.0, min(1.0, name_score + bday_score + height_score + club_score)), 4)
            if total >= min_score:
                cand_seq += 1
                scored_for_row.append(
                    {
                        "candidate_id": f"CAND-275-{cand_seq:05d}",
                        "source_row_key": r_key,
                        "source_player_name": str(row.get("player") or row.get("player_name") or ""),
                        "source_season": row.get("season"),
                        "source_organization_id": r_org or None,
                        "target_person_uid": uid,
                        "target_canonical_name": str(p.get("canonical_name") or ""),
                        "score": total,
                        "score_breakdown": {
                            "name_match": name_score,
                            "birth_date_match": bday_score,
                            "height_match": height_score,
                            "club_timeline_match": club_score,
                        },
                        "requires_human_signature": True,
                        "auto_merged": False,
                    }
                )
        scored_for_row.sort(key=lambda item: (-item["score"], item["target_person_uid"]))
        results.extend(scored_for_row[:3])
    return results


def export_scored_identity_candidates_file(
    input_dir: Path | str,
    output_path: Path | str,
    *,
    min_score: float = 0.25,
) -> Dict[str, Any]:
    """Read-only export of scored UNDECIDED identity candidates to a .draft.jsonl file."""
    in_dir = Path(input_dir).resolve()
    out_file = Path(output_path)
    if not out_file.name.lower().endswith(".draft.jsonl"):
        raise ValueError(f"INVALID_CANDIDATE_DRAFT_OUTPUT_SUFFIX: must end with .draft.jsonl ({out_file.name})")
    resolved_out = out_file.resolve()
    _AUTHORITATIVE_NAMES = frozenset({
        "person_registry.json", "organization_profiles.json", "identity_registry.json",
        "person_bio_profiles.json", "master_rows.jsonl", "foreign_rows.jsonl",
        "club_season_roster_ledger.jsonl", "external_entity_ids.jsonl", "roster_change_events.jsonl",
    })
    if resolved_out.name.lower() in _AUTHORITATIVE_NAMES or (
        resolved_out.parent == in_dir and resolved_out.exists()
    ):
        raise ValueError(f"REFUSE_OVERWRITE_AUTHORITATIVE_FILE: {out_file}")
    if out_file.exists() or out_file.is_symlink():
        raise ValueError(f"REFUSE_OVERWRITE_EXISTING_FILE: {out_file}")

    persons: List[Dict[str, Any]] = []
    reg_path = in_dir / "person_registry.json"
    if reg_path.is_file():
        reg_doc = json.loads(reg_path.read_text(encoding="utf-8"))
        persons = [dict(p) for p in (reg_doc.get("persons") or []) if isinstance(p, Mapping)]

    bio_profiles: Dict[str, Dict[str, Any]] = {}
    bio_path = in_dir / "person_bio_profiles.json"
    if bio_path.is_file():
        bio_doc = json.loads(bio_path.read_text(encoding="utf-8"))
        profs = bio_doc.get("profiles")
        if isinstance(profs, list):
            for pr in profs:
                if isinstance(pr, Mapping) and pr.get("person_uid"):
                    bio_profiles[str(pr["person_uid"]).strip()] = dict(pr)
        elif isinstance(profs, Mapping):
            for k, pr in profs.items():
                if isinstance(pr, Mapping):
                    bio_profiles[str(k).strip()] = dict(pr)

    ext_ids: Dict[str, Dict[str, Any]] = {}
    ext_path = in_dir / "external_entity_ids.jsonl"
    if ext_path.is_file():
        for ln in ext_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                if isinstance(obj, Mapping) and obj.get("person_uid"):
                    ext_ids[str(obj["person_uid"]).strip()] = dict(obj)

    undecided: List[Dict[str, Any]] = []
    master_path = in_dir / "master_rows.jsonl"
    if master_path.is_file():
        for ln in master_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                if isinstance(obj, Mapping) and str(obj.get("identity_track") or "").strip().upper() == "UNDECIDED":
                    undecided.append(dict(obj))

    candidates = score_unresolved_identity_candidates(
        undecided_rows=undecided,
        persons=persons,
        bio_profiles=bio_profiles,
        external_entity_ids=ext_ids,
        min_score=min_score,
    )
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in candidates),
        encoding="utf-8",
    )
    return {
        "undecided_rows_scanned": len(undecided),
        "candidates_exported": len(candidates),
        "output_filename": out_file.name,
        "auto_merged": False,
    }
