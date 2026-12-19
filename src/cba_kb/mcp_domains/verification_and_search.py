"""Statement verification, full-text search, evidence reading, and changes ledger handlers (REQ-269 M2)."""
from __future__ import annotations

import copy
import re
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..known_time import HistoricalCutoff, known_instant, parse_as_of
from ..mcp_auth import AuthContext, tier_allows_internal, tier_allows_quote_spans
from .definitions import _ALL_DOSSIER_SECTIONS, _SEASON_RE, _SENTENCE_SPLIT_RE, _YOUTH_STAGE_LABELS_ZH
from .stats_bridge import _normalize_and_bridge_stats_records, _normalize_text
from .tier_guardrails import (
    _extract_https_urls,
    _sanitize_value_for_tier,
    record_visible_to_tier,
    standings_visible_to_tier,
    stat_visible_to_tier,
)


class _VerificationAndSearchMixin:
    """Domain methods for statement verification, evidence search/read, and changes."""

    def _known_club_names(self) -> List[Tuple[str, str]]:
        """Return list of (alias_or_name, canonical_display) sorted longest-first."""
        pairs: List[Tuple[str, str]] = []
        seen: Set[str] = set()
        for org in self.organizations:
            display = str(org.get("short_name") or org.get("canonical_name") or "")
            for n in [org.get("canonical_name"), org.get("short_name"), *(org.get("aliases") or ())]:
                if isinstance(n, str) and n.strip() and n.strip() not in seen:
                    seen.add(n.strip())
                    pairs.append((n.strip(), display))
        for p in self.persons:
            for key in ("primary_club", "current_club"):
                val = str(p.get(key) or "").strip()
                if val and val not in seen:
                    seen.add(val)
                    pairs.append((val, val))
        for r in self.master_rows:
            val = str(r.get("club") or "").strip()
            if val and val not in seen:
                seen.add(val)
                pairs.append((val, val))
        pairs.sort(key=lambda item: len(item[0]), reverse=True)
        return pairs

    def _find_person_in_sentence(
        self,
        sentence: str,
        person_hint: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        if person_hint:
            p, _ = self._resolve_single_person(
                person_uid=person_hint if person_hint in self._person_by_uid else None,
                name=None if person_hint in self._person_by_uid else person_hint,
            )
            if p is not None:
                return p
        for p in self.persons:
            cname = str(p.get("canonical_name") or "").strip()
            if cname and cname in sentence:
                return p
            for alias in p.get("aliases") or ():
                a = str(alias or "").strip()
                if a and len(a) >= 2 and a in sentence:
                    return p
        return None

    def _verify_single_sentence(
        self,
        sentence: str,
        *,
        person_hint: Optional[str],
        club_hint: Optional[str],
        season_hint: Optional[str],
        tier: str,
    ) -> Dict[str, Any]:
        allow_quotes = tier_allows_quote_spans(tier)
        season_match = _SEASON_RE.search(sentence)
        season = season_match.group(0) if season_match else (season_hint or "")

        subject = self._find_person_in_sentence(sentence, person_hint)
        filters = {"person_uid": subject["person_uid"]} if subject is not None else {}
        if not filters and club_hint:
            clubs = [
                org["organization_id"] for org in self.organizations
                if org.get("organization_id") and any(
                    self._club_matches(org.get(field), club_hint)
                    for field in ("organization_id", "short_name", "canonical_name")
                )
            ]
            if len(clubs) == 1:
                filters["organization_id"] = clubs[0]
        if filters:
            if season:
                filters["season"] = season
            notices, _ = self.official_events.select(filters, tier, self._cutoff)
            if subject is None:
                notices = [row for row in notices if not row.get("person_uids")]
            normalized = sentence.strip().rstrip("。！？")
            match = next((row for row in notices if normalized == row["summary"].strip().rstrip("。！？")), None)
            if match is not None:
                peers = [
                    row for row in notices if row["event_domain"] == match["event_domain"]
                    and row["occurred_date"] == match["occurred_date"]
                    and row["organization_ids"] == match["organization_ids"]
                ]
                disputed = any(
                    row.get("details") != match.get("details")
                    or row["summary"].strip().rstrip("。！？") != normalized
                    for row in peers
                )
                return {
                    "sentence": sentence, "verdict": "MULTI_SOURCE_DISCREPANCY" if disputed else "VERIFIED_MATCH",
                    "citations": list(dict.fromkeys(row["source_url"] for row in peers)),
                }

        # 1) Check 3-facet coaching staff (coach_role_facets.json)
        if any(kw in sentence for kw in ("主教练", "主帅", "执教", "教练")):
            clubs_facets = (
                self.coach_role_facets.get("clubs")
                if isinstance(self.coach_role_facets, Mapping)
                else None
            )
            if isinstance(clubs_facets, Mapping):
                for c_name, c_data in clubs_facets.items():
                    if not isinstance(c_data, Mapping):
                        continue
                    if (club_hint and self._club_matches(c_name, club_hint)) or (c_name in sentence) or any(
                        al in sentence for al in self._club_aliases_for(c_name) if len(al) >= 2
                    ):
                        reg = c_data.get("official_registered_head_coach") or {}
                        ann = c_data.get("club_announced_head_coach") or {}
                        act = c_data.get("acting_or_on_court_head_coach") or {}
                        reg_name = str(reg.get("name") or "").strip()
                        act_name = str(act.get("name") or "").strip()
                        cites = _extract_https_urls(c_data)

                        if act_name and act_name in sentence and reg_name and act_name != reg_name:
                            return {
                                "sentence": sentence,
                                "verdict": "MULTI_SOURCE_DISCREPANCY",
                                "reason": str(
                                    c_data.get("discrepancy_note")
                                    or f"官方注册主教练为{reg_name}，而{act_name}为临场执行主教练。"
                                ),
                                "citations": cites,
                            }
                        if reg_name and reg_name in sentence:
                            return {
                                "sentence": sentence,
                                "verdict": "VERIFIED_MATCH",
                                "reason": f"官方注册主教练确为{reg_name}。",
                                "citations": cites,
                            }

        # 2) Resolve person for registration / stories / youth / overseas checks
        person = self._find_person_in_sentence(sentence, person_hint)
        if person is not None:
            uid = str(person["person_uid"])

            # 2a) Club affiliation check (MASTER.csv, roster_ledger, role_tenures)
            mentioned_clubs: List[str] = []
            for alias, canonical_disp in self._known_club_names():
                if alias in sentence and canonical_disp not in mentioned_clubs:
                    mentioned_clubs.append(canonical_disp)

            if mentioned_clubs and any(
                kw in sentence for kw in ("效力", "注册", "加盟", "所属", "赛季", "队", "俱乐部")
            ):
                canonical_clubs: Set[str] = set()
                cites: List[str] = []
                for row in self.master_rows:
                    if str(row.get("person_uid") or "") == uid:
                        if not season or str(row.get("season") or "") == season:
                            canonical_clubs.add(str(row.get("club") or ""))
                for entry in self.roster_ledger:
                    if str(entry.get("person_uid") or "") == uid:
                        if not season or str(entry.get("season") or "") == season:
                            canonical_clubs.add(str(entry.get("club") or ""))
                for tenure in person.get("role_tenures") or ():
                    if isinstance(tenure, Mapping):
                        canonical_clubs.add(str(tenure.get("organization_name") or ""))
                        cites.extend(_extract_https_urls(tenure))
                if not canonical_clubs and person.get("current_club"):
                    canonical_clubs.add(str(person["current_club"]))

                canonical_clubs.discard("")
                if canonical_clubs:
                    matched_any = any(
                        any(self._club_matches(cc, mc) for cc in canonical_clubs)
                        for mc in mentioned_clubs
                    )
                    if matched_any:
                        return {
                            "sentence": sentence,
                            "verdict": "VERIFIED_MATCH",
                            "reason": f"与权威注册/档案记录一致（{', '.join(sorted(canonical_clubs))}）。",
                            "citations": cites,
                        }
                    return {
                        "sentence": sentence,
                        "verdict": "CONTRADICTS_CANONICAL_DATA",
                        "reason": (
                            f"陈述提及 {', '.join(mentioned_clubs)}，但权威记录显示为 "
                            f"{', '.join(sorted(canonical_clubs))}。"
                        ),
                        "citations": cites,
                    }

            # 2b) Youth national tenure check
            youth_rows = [y for y in self.youth_tenures if str(y.get("person_uid") or "") == uid]
            for y in youth_rows:
                comp = str(y.get("competition_or_program") or "")
                stage = str(y.get("participation_stage") or "")
                stage_zh = _YOUTH_STAGE_LABELS_ZH.get(stage, "")
                if comp and (comp in sentence or (stage_zh and stage_zh in sentence)):
                    return {
                        "sentence": sentence,
                        "verdict": "VERIFIED_MATCH",
                        "reason": f"与国字号/青年赛事记录一致（{comp}：{stage_zh or stage}）。",
                        "citations": _extract_https_urls(y),
                    }

            # 2c) Overseas tenure check
            overseas_rows = [
                o for o in self.overseas_tenures
                if str(o.get("person_uid") or "") == uid
                and (
                    tier_allows_internal(tier)
                    or (
                        o.get("rights_verified") is not False
                        and o.get("rights_tier") == "D01_FACTUAL_INDEX_ONLY"
                        and any(
                            isinstance(r, Mapping)
                            and bool(r.get("raw_sha256"))
                            and r.get("evidence_verification") != "UNVERIFIED_MISSING_RAW_SHA256"
                            for r in (
                                list(o.get("evidence_refs") or [])
                                + ([o["evidence_ref"]] if isinstance(o.get("evidence_ref"), Mapping) else [])
                            )
                        )
                    )
                )
            ]
            for o in overseas_rows:
                org_name = str(o.get("organization_name") or "")
                league = str(o.get("league_name") or "")
                if (org_name and org_name in sentence) or (league and league in sentence):
                    return {
                        "sentence": sentence,
                        "verdict": "VERIFIED_MATCH",
                        "reason": f"与 D-01 海外经历事实索引一致（{league} / {org_name}）。",
                        "citations": _extract_https_urls(o),
                    }

            # 2d) StoryRecord check (with tier-controlled quote_anchors)
            for s in self.stories:
                parts = s.get("participants") or []
                if not any(isinstance(pt, Mapping) and str(pt.get("person_uid") or "") == uid for pt in parts):
                    continue
                pub_allowed = (
                    isinstance(s.get("visibility_policy"), Mapping)
                    and s["visibility_policy"].get("public_export_allowed") is True
                )
                if not tier_allows_internal(tier) and not pub_allowed:
                    continue

                corpus_parts = [
                    str(s.get("title") or ""),
                    str(s.get("organization_summary") or ""),
                ]
                for pt in parts:
                    if isinstance(pt, Mapping):
                        corpus_parts.append(str(pt.get("public_perspective_summary") or ""))
                corpus = " ".join(corpus_parts)

                # Compute CJK 2-gram overlap between sentence and story summary
                sent_clean = re.sub(r"\s+", "", sentence)
                corp_clean = re.sub(r"\s+", "", corpus)
                if len(sent_clean) >= 4:
                    sent_grams = {sent_clean[i : i + 2] for i in range(len(sent_clean) - 1)}
                    corp_grams = {corp_clean[i : i + 2] for i in range(len(corp_clean) - 1)}
                    overlap = len(sent_grams & corp_grams) / max(1, len(sent_grams))
                    if overlap >= 0.45:
                        claim_out: Dict[str, Any] = {
                            "sentence": sentence,
                            "verdict": "VERIFIED_MATCH",
                            "reason": f"与归档报道《{s.get('title') or ''}》一致。",
                            "citations": _extract_https_urls(s.get("canonical_source")),
                        }
                        if allow_quotes and s.get("quote_anchors"):
                            claim_out["quote_anchors"] = copy.deepcopy(s["quote_anchors"])
                        return claim_out

            # 2e) Social post self-claim check (SELF_CLAIM_MATCH)
            for sp in self.social_posts:
                if str(sp.get("person_uid") or "") != uid:
                    continue
                if str(sp.get("status") or "ACTIVE").upper() == "WITHDRAWN":
                    continue
                ep_kind = str(sp.get("epistemic_source_kind") or "").upper()
                if ep_kind == "DERIVED_TRANSCRIPT" and not sp.get("transcript_human_confirmed"):
                    if tier == "public":
                        continue
                sp_text = str(sp.get("summary_or_quote") or "")
                sent_clean = re.sub(r"\s+", "", sentence)
                sp_clean = re.sub(r"\s+", "", sp_text)
                if len(sent_clean) >= 4 and len(sp_clean) >= 4:
                    sent_grams = {sent_clean[i : i + 2] for i in range(len(sent_clean) - 1)}
                    sp_grams = {sp_clean[i : i + 2] for i in range(len(sp_clean) - 1)}
                    overlap = len(sent_grams & sp_grams) / max(1, len(sent_grams))
                    if overlap >= 0.35:
                        cat = str(sp.get("topic_category") or "").upper()
                        if self.demand_ledger_path is not None and cat in (
                            "INJURY_RECOVERY",
                            "SIGNING_DEPARTURE_NOTE",
                        ):
                            from ..demand_ledger import record_demand_miss

                            record_demand_miss(
                                self.demand_ledger_path,
                                query_key=f"{person.get('canonical_name', '')}:{cat}",
                                miss_reason="SOCIAL_EARLY_SIGNAL_UNCONFIRMED_OFFICIALLY",
                                signal_kind=cat,
                            )
                        return {
                            "sentence": sentence,
                            "verdict": "SELF_CLAIM_MATCH",
                            "reason": "该说法与当事人在核验社媒发布的个人动态一致（SELF_STATEMENT），但尚无 CBA 官方或俱乐部公告确认，引用时须注明系本人社媒表态。",
                            "citations": [str(sp.get("clean_post_url") or "")],
                        }

        # 3) Fallback: no canonical basis
        return {
            "sentence": sentence,
            "verdict": "UNVERIFIED_NO_BASIS",
            "reason": "知识库当前快照中无支持或反驳该陈述的权威证据。",
            "citations": [],
        }

    def tool_verify_statement(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        statement = str(arguments.get("statement") or "").strip()
        if not statement:
            raise ValueError("Missing required argument: statement")

        person_hint = str(arguments.get("person_hint") or "").strip() or None
        club_hint = str(arguments.get("club_hint") or "").strip() or None
        season_hint = str(arguments.get("season") or "").strip() or None

        raw_sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(statement) if s.strip()]
        if not raw_sentences:
            raw_sentences = [statement]

        claims = [
            self._verify_single_sentence(
                sent,
                person_hint=person_hint,
                club_hint=club_hint,
                season_hint=season_hint,
                tier=tier,
            )
            for sent in raw_sentences
        ]

        verdicts = [c["verdict"] for c in claims]
        if "CONTRADICTS_CANONICAL_DATA" in verdicts:
            overall = "CONTRADICTS_CANONICAL_DATA"
        elif "MULTI_SOURCE_DISCREPANCY" in verdicts:
            overall = "MULTI_SOURCE_DISCREPANCY"
        elif all(v == "VERIFIED_MATCH" for v in verdicts):
            overall = "VERIFIED_MATCH"
        elif "SELF_CLAIM_MATCH" in verdicts:
            overall = "SELF_CLAIM_MATCH"
        else:
            overall = "UNVERIFIED_NO_BASIS"

        result = {
            "statement": statement,
            "verdict": overall,
            "claims": claims,
            "effective_tier": tier,
        }
        return _sanitize_value_for_tier(result, tier)

    # ------------------------------------------------------------------
    # Unified Dispatcher
    # ------------------------------------------------------------------
    def _historical_view(self, cutoff: HistoricalCutoff, tool: str, args: Mapping, tier: str) -> tuple["KnowledgeDataset", int]:
        view = copy.copy(self)
        view._cutoff = cutoff
        view.demand_ledger_path = None
        view.published_projection_view = {}
        view.materialized_analytics = None
        view._runtime_sqlite_path = None
        view._runtime_sqlite_sha256 = None
        gaps = 0

        person_uid = args.get("person_uid") or args.get("person_hint")
        person_name = _normalize_text(args.get("name"))
        club = args.get("club") or args.get("club_hint")
        season = args.get("season") or args.get("season_hint")
        mode = args.get("mode", "season_stats")
        sections = args.get("sections", _ALL_DOSSIER_SECTIONS)
        relevant = {
            "get_person_dossier": {"persons"},
            "get_club_roster": {"organizations", "roster_ledger", "registration_time_slices", "master_rows", "club_contexts"},
            "query_stats_and_games": (
                {"season_stats"}
                if mode == "season_stats"
                else (
                    {"match_results", "club_season_standings"}
                    if mode == "matches"
                    else (
                        {"club_season_standings"}
                        if mode == "standings"
                        else (
                            {"match_results", "club_season_standings", "game_logs", "season_stats"}
                            if mode == "daily_slate"
                            else (
                                {"match_results", "game_logs", "master_rows", "foreign_rows"}
                                if mode == "team_leaders"
                                else {"game_logs"}
                            )
                        )
                    )
                )
            ),
            "verify_statement": set(),
            "get_team_profile": {"match_results", "game_logs", "roster_change_events", "injury_availability_events"},
            "get_player_form": {"match_results", "game_logs", "injury_availability_events"},
            "get_research_pack": {"match_results", "game_logs", "injury_availability_events", "roster_change_events"},
        }.get(tool, set())
        if tool == "get_person_dossier":
            section_sources = {
                "summary": ("role_tenures",), "bio": ("bio_profiles",),
                "career_stats": ("season_stats",), "recent_games": ("game_logs",),
                "stories": ("stories",), "overseas": ("overseas_tenures",), "youth_national": ("youth_tenures",),
                "social": ("social_profiles", "social_posts"),
                "references": ("bio_profiles", "season_stats", "overseas_tenures", "youth_tenures", "stories"),
            }
            relevant.update(source for section in sections for source in section_sources.get(str(section), ()))

        def visible(row: Mapping) -> bool:
            visibility = row.get("visibility")
            return (
                visibility in (None, "public_safe")
                or (visibility == "club_media" and tier != "public")
                or (visibility == "internal_full" and tier_allows_internal(tier))
            )

        def allows_gap(row: Mapping, source: str) -> bool:
            if source not in relevant:
                return False
            if source in ("stories", "social_profiles", "social_posts") and not tier_allows_internal(tier):
                policy = row.get("visibility_policy")
                if source != "stories" or not isinstance(policy, Mapping) or policy.get("public_export_allowed") is not True:
                    return False
            if person_uid and row.get("person_uid") != person_uid:
                if source != "stories" or not any(
                    isinstance(subject, Mapping) and subject.get("person_uid") == person_uid
                    for subject in row.get("participants") or ()
                ):
                    return False
            if person_name:
                names = (row.get("player_name"), row.get("canonical_name"), row.get("name"))
                if person_name not in {_normalize_text(name) for name in names}:
                    return False
            if club and not any(self._club_matches(row.get(key), club) for key in (
                "club", "organization_id", "club_id", "short_name", "canonical_name",
            )):
                return False
            if season and row.get("season") != season and source not in ("organizations", "club_contexts", "persons", "bio_profiles"):
                return False
            return (
                source == "club_season_standings"
                or not args.get("match_type")
                or row.get("match_type") == args["match_type"]
            )

        def available(rows: Iterable[dict], source: str = "") -> list[dict]:
            nonlocal gaps
            kept = []
            for row in rows:
                if not visible(row):
                    continue
                instant = row.get("known_time")
                if cutoff.includes(instant):
                    kept.append(row)
                elif known_instant(instant) is None and allows_gap(row, source):
                    gaps += 1
            return kept

        for attribute in (
            "organizations", "master_rows", "stories", "roster_ledger", "registration_time_slices",
            "overseas_tenures", "youth_tenures", "social_profiles", "social_posts",
        ):
            setattr(view, attribute, available(getattr(self, attribute), attribute))
        view.canonical_facts = [
            f for f in self.canonical_facts
            if cutoff.includes(f.get("known_time") or f.get("published_at"))
            and cutoff.includes(f.get("effective_at") or f.get("published_at"))
            and (
                tier_allows_internal(tier)
                or (f.get("public_export_allowed") is True and f.get("visibility") == "public_safe")
            )
        ]
        fact_uids_at_cutoff = {
            str(f.get("person_uid") or "") for f in view.canonical_facts if f.get("person_uid")
        }
        # Re-resolve each entity's effective state at `cutoff` (reconstructing pre-cancellation active rosters)
        grouped_at_cutoff: Dict[tuple, List[Dict[str, Any]]] = {}
        for f in view.canonical_facts:
            k = (
                f.get("organization_id"),
                f.get("season"),
                f.get("role") or "PLAYER",
                f.get("registration_type") or "DOMESTIC",
                f.get("person_uid"),
            )
            grouped_at_cutoff.setdefault(k, []).append(f)

        cancelled_keys_at_cutoff: set[tuple] = set()
        reconstructed_active_rows: List[Dict[str, Any]] = []
        orgs_by_oid = {
            str(o.get("organization_id") or ""): o
            for o in self.organizations
            if isinstance(o, Mapping) and o.get("organization_id")
        }
        for k, f_list in grouped_at_cutoff.items():
            max_eff = max(
                (str(f.get("effective_at") or ""), str(f.get("published_at") or ""))
                for f in f_list
            )
            latest_list = [
                f for f in f_list
                if (str(f.get("effective_at") or ""), str(f.get("published_at") or "")) == max_eff
            ]
            if len(latest_list) > 1:
                from ..canonical_projection import resolve_atomic_contract_rows

                flat_cands = [
                    {**f, **(f.get("contract") if isinstance(f.get("contract"), Mapping) else {})}
                    for f in latest_list
                ]
                win_row, _, _ = resolve_atomic_contract_rows(flat_cands)
                winner_f = {
                    **win_row,
                    "contract": {
                        "contract_category": win_row.get("contract_category"),
                        "contract_expires_on": win_row.get("contract_expires_on"),
                        "contract_term_raw": win_row.get("contract_term_raw"),
                        "registration_stage": win_row.get("registration_stage"),
                        "registration_method": win_row.get("registration_method"),
                        "former_club_raw": win_row.get("former_club_raw"),
                    },
                }
            else:
                winner_f = latest_list[0]
            st_code = str(winner_f.get("status_code") or "").upper()
            vt_k = winner_f.get("valid_to")
            is_expired_at_cutoff = bool(vt_k and cutoff.includes(vt_k))
            oid_k, season_k, role_k, kind_k, uid_k = k
            if st_code in {"CANCELLED", "CANCELED", "DELETED"} or is_expired_at_cutoff:
                cancelled_keys_at_cutoff.add((oid_k, season_k, uid_k))
            elif st_code in {"REGISTERED", "ACTIVE", "PRE_REGISTERED"} and kind_k == "DOMESTIC":
                c_map = winner_f.get("contract") if isinstance(winner_f.get("contract"), Mapping) else {}
                org_obj = orgs_by_oid.get(str(oid_k or ""), {})
                club_label = str(org_obj.get("canonical_name") or org_obj.get("short_name") or oid_k or "")
                reconstructed_active_rows.append(
                    {
                        "person_uid": uid_k,
                        "player_uid": uid_k,
                        "player": winner_f.get("canonical_name"),
                        "player_name": winner_f.get("canonical_name"),
                        "canonical_name": winner_f.get("canonical_name"),
                        "organization_id": oid_k,
                        "club": club_label,
                        "club_official": club_label,
                        "organization_name": club_label,
                        "season": season_k,
                        "role": role_k,
                        "registration_type": kind_k,
                        "status_code": st_code,
                        "display_status": winner_f.get("display_status"),
                        "registration_status": winner_f.get("display_status"),
                        "contract_category": c_map.get("contract_category"),
                        "contract_expires_on": c_map.get("contract_expires_on"),
                        "contract_term_raw": c_map.get("contract_term_raw"),
                        "registration_stage": c_map.get("registration_stage"),
                        "registration_method": c_map.get("registration_method"),
                        "former_club_raw": c_map.get("former_club_raw"),
                        "effective_at": winner_f.get("effective_at"),
                        "published_at": winner_f.get("published_at"),
                        "known_time": winner_f.get("known_time"),
                        "visibility": winner_f.get("visibility"),
                    }
                )

        if cancelled_keys_at_cutoff or reconstructed_active_rows:
            reconstructed_keys = {
                (r.get("organization_id"), r.get("season"), r.get("person_uid"))
                for r in reconstructed_active_rows
            }
            kept_master = [
                m for m in view.master_rows
                if (m.get("organization_id"), m.get("season"), m.get("person_uid") or m.get("player_uid"))
                not in (cancelled_keys_at_cutoff | reconstructed_keys)
            ]
            view.master_rows = kept_master + reconstructed_active_rows
            if cancelled_keys_at_cutoff:
                view.roster_ledger = [
                    r for r in view.roster_ledger
                    if (r.get("organization_id"), r.get("season"), r.get("person_uid") or r.get("player_uid"))
                    not in cancelled_keys_at_cutoff
                ]
        avail_persons = available(self.persons, "persons")
        avail_uids = {str(p.get("person_uid") or "") for p in avail_persons}
        for p in self.persons:
            puid = str(p.get("person_uid") or "")
            if puid and puid in fact_uids_at_cutoff and puid not in avail_uids:
                avail_persons.append(p)
                avail_uids.add(puid)
        def _collect_claim_fields(rec: Mapping) -> list[str]:
            return sorted({
                str(cl.get("field") or cl.get("attribute") or cl.get("kind") or "").strip().lower()
                for cl in (rec.get("origin_claims") or ())
                if isinstance(cl, Mapping) and str(cl.get("field") or cl.get("attribute") or cl.get("kind") or "").strip()
            })

        view.persons = [
            {**person, "role_tenures": available(
                ({**row, "person_uid": person.get("person_uid")} for row in person.get("role_tenures") or ()
                 if isinstance(row, Mapping)),
                "role_tenures",
             ),
             "aliases": [
                 name for alias in person.get("aliases") or ()
                 for name in ([alias] if isinstance(alias, str) else
                              [alias.get("alias")] if isinstance(alias, Mapping)
                              and cutoff.includes(alias.get("known_time")) else [])
                 if isinstance(name, str)
             ],
             "_origin_claim_fields": _collect_claim_fields(person),
             "origin_claims": [
                 cl for cl in (person.get("origin_claims") or ())
                 if isinstance(cl, Mapping) and cutoff.includes(cl.get("known_time"))
             ],
             "current_club": None, "primary_club": None}
            for person in avail_persons
        ]
        view._person_by_uid = {person["person_uid"]: person for person in view.persons if person.get("person_uid")}
        view.bio_profiles = {
            row["person_uid"]: {
                **row,
                "_origin_claim_fields": _collect_claim_fields(row),
                "origin_claims": [
                    cl for cl in (row.get("origin_claims") or ())
                    if isinstance(cl, Mapping) and cutoff.includes(cl.get("known_time"))
                ],
            }
            for row in available(
                ({**bio, "person_uid": uid} for uid, bio in self.bio_profiles.items()), "bio_profiles",
            )
        }
        view.coach_role_facets = self.coach_role_facets if cutoff.includes(self.coach_role_facets.get("known_time")) else {}
        view.club_contexts = {
            oid: context for oid, context in self.club_contexts.items()
            if available([{**context, "organization_id": oid}], "club_contexts")
        }
        view.shenzhen_pilot_context = {}
        view.season_stats, raw_hist_games = _normalize_and_bridge_stats_records(
            available(self._raw_season_stats, "season_stats"), available(self._raw_game_logs, "game_logs"), view.persons,
            view.organizations, self.identity_links, cutoff,
        )
        from ..game_stats import compute_match_key_players
        from ..phase2_guardrails import withhold_and_flag_implausible_official_numbers
        from ..refresh_inputs import deduplicate_match_results, deduplicate_stats

        dedup_hist_games = deduplicate_stats(raw_hist_games, games=True)
        avail_combines = available(getattr(self, "_raw_physical_combine_metrics", ()), "physical_combine_metrics")
        _, clean_hist_combines, clean_hist_games, _ = withhold_and_flag_implausible_official_numbers(
            {}, avail_combines, dedup_hist_games
        )
        view.game_logs = clean_hist_games
        view.physical_combine_metrics = clean_hist_combines

        raw_matches_src = getattr(self, "_raw_match_results", ()) or ()
        cutoff_matches = []
        for mr in raw_matches_src:
            if not isinstance(mr, Mapping):
                continue
            kt = mr.get("known_time") or mr.get("captured_at") or mr.get("game_date")
            if kt is None or not str(kt).strip():
                if "match_results" in relevant:
                    gaps += 1
                continue
            kt_s = str(kt).strip()
            if len(kt_s) == 10 and kt_s[4] == "-":
                kt_s = f"{kt_s}T00:00:00Z"
            if known_instant(kt_s) is None or not cutoff.includes(kt_s):
                if "match_results" in relevant:
                    gaps += 1
                continue
            cutoff_matches.append(mr)
        dedup_hist_matches = deduplicate_match_results(cutoff_matches, organizations=view.organizations)
        hist_kp_by_gid: Dict[str, List[Dict[str, Any]]] = {}
        for g in view.game_logs:
            if stat_visible_to_tier(g, "public"):
                gk = str(g.get("game_id") or "").strip()
                if gk:
                    hist_kp_by_gid.setdefault(gk, []).append(g)
        for m_row in dedup_hist_matches:
            if str(m_row.get("status") or "").strip().upper() == "FINAL":
                m_row["key_players"] = compute_match_key_players(
                    m_row, hist_kp_by_gid.get(str(m_row.get("game_id") or "").strip(), ()),
                )
        view.match_results = dedup_hist_matches
        view.foreign_rows = available(self.foreign_rows, "foreign_rows")
        hist_standings: List[Dict[str, Any]] = []
        for sr in getattr(self, "club_season_standings", ()) or ():
            if not isinstance(sr, Mapping) or not standings_visible_to_tier(sr, tier):
                continue
            kt_sr = sr.get("known_time") or sr.get("published_at") or sr.get("captured_at") or sr.get("as_of_date") or sr.get("observed_until")
            if kt_sr is None or not str(kt_sr).strip():
                if allows_gap(sr, "club_season_standings"):
                    gaps += 1
                continue
            kt_sr_s = str(kt_sr).strip()
            if len(kt_sr_s) == 10 and kt_sr_s[4] == "-":
                kt_sr_s = f"{kt_sr_s}T00:00:00Z"
            if known_instant(kt_sr_s) is None or not cutoff.includes(kt_sr_s):
                if known_instant(kt_sr_s) is None and allows_gap(sr, "club_season_standings"):
                    gaps += 1
                continue
            hist_standings.append(dict(sr))
        view.club_season_standings = hist_standings
        from .causal_views import cutoff_inclusive_ymd, row_within_historical_cutoff

        cutoff_ymd = cutoff_inclusive_ymd(cutoff)
        for _ev_attr in ("injury_availability_events", "raw_injury_availability_events", "roster_change_events"):
            setattr(view, _ev_attr, [
                dict(ev) for ev in (getattr(self, _ev_attr, ()) or ())
                if isinstance(ev, Mapping) and row_within_historical_cutoff(ev, cutoff, cutoff_ymd)
            ])
        view.by_person_uid = MappingProxyType(view._person_by_uid)
        view.by_org_id = MappingProxyType({
            str(o.get("organization_id")): o for o in view.organizations if isinstance(o, Mapping) and o.get("organization_id")
        })
        view.by_org_season = view._build_org_season_index()
        return view, gaps

    def _ruleset_version(self, season: str) -> str:
        from .rulesets_and_slo import resolve_ruleset_version

        return resolve_ruleset_version(
            self.rulesets,
            season,
            cutoff=self._cutoff,
            fallback_observed_until=getattr(self, "observed_until", None),
        )

    def tool_search_evidence(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        from ..evidence_search import search_evidence_corpus

        docs_pool = self.evidence_docs
        sqlite_path = getattr(self, "_runtime_sqlite_path", None)
        if sqlite_path is not None:
            from ..runtime_sqlite import query_evidence_docs_ro

            docs_pool = query_evidence_docs_ro(
                sqlite_path,
                query=str(args.get("query") or ""),
                tier=auth_context.effective_tier,
                expected_sha256=getattr(self, "_runtime_sqlite_sha256", None),
                limit=int(args.get("limit") or 10),
            )
        return search_evidence_corpus(
            docs_pool,
            str(args.get("query") or ""),
            tier=auth_context.effective_tier,
            club_registry=self.club_registry,
            persons=self.persons,
            pinyin_lookup=self.pinyin_lookup,
            limit=int(args.get("limit") or 10),
            cursor=args.get("cursor"),
            applicable_domain=args.get("applicable_domain"),
            active_on_date=args.get("active_on_date"),
            authority_tier=args.get("authority_tier"),
            club=args.get("club"),
        )

    def tool_read_evidence(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        from ..evidence_search import read_evidence_paragraphs

        sid = str(args.get("source_id") or args.get("evidence_id") or "").strip()
        eff_cutoff = parse_as_of(args["as_of"]) if args.get("as_of") else self._cutoff
        return read_evidence_paragraphs(
            self.evidence_docs,
            source_id=sid,
            tier=auth_context.effective_tier,
            paragraph_index=args.get("paragraph_index"),
            source_page=args.get("source_page"),
            page_number=args.get("page_number"),
            context_window=int(args.get("context_window") if args.get("context_window") is not None else 1),
            cutoff=eff_cutoff,
        )

    def tool_list_changes(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        from ..evidence_search import query_changes_ledger

        revoked_override: Dict[str, set[str]] = {}
        vis_override: Dict[str, str] = {}
        del_override: set[str] = set()
        vis_rank = {"internal_full": 0, "club_media": 1, "public_safe": 2}

        def _set_stricter_vis(key: str, raw_vis: Any) -> None:
            v = str(raw_vis or "").strip().lower()
            if v not in vis_rank:
                return
            if key not in vis_override or vis_rank[v] < vis_rank[vis_override[key]]:
                vis_override[key] = v

        for doc in self.evidence_docs or ():
            if not isinstance(doc, Mapping):
                continue
            if doc.get("story_id"):
                dkey = f"stories:{str(doc['story_id']).strip()}"
            elif doc.get("event_id"):
                dkey = f"official_events:{str(doc['event_id']).strip()}"
            else:
                continue
            if doc.get("deleted") is True:
                del_override.add(dkey)
            chs = {str(c).strip() for c in (doc.get("revoked_channels") or ()) if str(c).strip()}
            if doc.get("revoked") is True:
                chs.update({"mcp_public", "club_media", "public_site"})
            if doc.get("public_export_allowed") is False:
                chs.add("mcp_public")
            if chs:
                revoked_override.setdefault(dkey, set()).update(chs)
            _set_stricter_vis(dkey, doc.get("visibility"))

        for st in self.stories or ():
            if not isinstance(st, Mapping) or not st.get("story_id"):
                continue
            skey = f"stories:{str(st['story_id']).strip()}"
            vp = st.get("visibility_policy")
            if isinstance(vp, Mapping) and vp.get("public_export_allowed") is False:
                revoked_override.setdefault(skey, set()).add("mcp_public")
            _set_stricter_vis(skey, st.get("visibility"))

        from .news_signals_and_facts import build_team_names_context

        result = query_changes_ledger(
            self.changes_ledger,
            tier=auth_context.effective_tier,
            current_generation_id=self.generation_id,
            club_registry=self.club_registry,
            since_generation_id=args.get("since_generation_id"),
            domain=args.get("domain"),
            club=args.get("club"),
            limit=int(args.get("limit") or 50),
            cursor=args.get("cursor"),
            revoked_channels_override=revoked_override,
            visibility_override=vis_override,
            deleted_keys_override=del_override,
        )
        for bucket_key in ("newly_occurred_changes", "historical_backfills_and_corrections", "changes"):
            rows_b = result.get(bucket_key)
            if isinstance(rows_b, list):
                for ch_item in rows_b:
                    if isinstance(ch_item, dict):
                        oids_c = [
                            str(x).strip()
                            for x in (
                                *(ch_item.get("organization_ids") or ()),
                                ch_item.get("home_org_id"),
                                ch_item.get("away_org_id"),
                            )
                            if x and str(x).strip()
                        ]
                        ch_sea = str(ch_item.get("season") or "").strip() or None
                        ch_item["team_names"] = {
                            oid_c: ctx_tn
                            for oid_c in dict.fromkeys(oids_c)
                            if (ctx_tn := build_team_names_context(self, oid_c, season=ch_sea)) is not None
                        }
        return _sanitize_value_for_tier(result, auth_context.effective_tier)

    def list_evidence_resources(self, auth_context: AuthContext) -> List[Dict[str, Any]]:
        from ..evidence_search import tier_can_access_doc

        resources: List[Dict[str, Any]] = []
        for doc in self.evidence_docs:
            if not tier_can_access_doc(doc, auth_context.effective_tier):
                continue
            sid = str(doc.get("source_id") or "").strip()
            if not sid:
                continue
            resources.append(
                {
                    "uri": f"cba-kb://evidence/{sid}",
                    "name": str(doc.get("title") or sid),
                    "mimeType": "text/plain",
                    "description": f"{doc.get('epistemic_status') or 'ATTRIBUTED_STATEMENT'}",
                }
            )
        return resources

    def read_evidence_resource(self, uri: str, auth_context: AuthContext) -> Dict[str, Any]:
        from ..evidence_search import tier_can_access_doc

        prefix = "cba-kb://evidence/"
        raw_uri = str(uri or "").strip()
        if not raw_uri.startswith(prefix):
            raise ValueError("RESOURCE_NOT_FOUND_OR_FORBIDDEN")
        sid = raw_uri[len(prefix) :].strip()
        for doc in self.evidence_docs:
            if str(doc.get("source_id") or "").strip() == sid:
                if not tier_can_access_doc(doc, auth_context.effective_tier):
                    # Uniform error for non-existent & forbidden docs to prevent existence side-channel (F4)
                    raise ValueError("RESOURCE_NOT_FOUND_OR_FORBIDDEN")
                paras = [str(p) for p in (doc.get("paragraphs") or ()) if str(p).strip()]
                text = "\n\n".join(paras) if paras else str(doc.get("title") or "")
                return {
                    "uri": raw_uri,
                    "mimeType": "text/plain",
                    "text": text,
                }
        raise ValueError("RESOURCE_NOT_FOUND_OR_FORBIDDEN")
