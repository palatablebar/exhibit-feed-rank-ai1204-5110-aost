"""Closing countdown half-life weighting and new-exhibition cold-start protection engine for M5.

Policy guardrails (temporal-timeliness escalation hardening):

* Cold-start backfill from the M4 overflow pool is a *quota-gated swap*: a
  promoted new exhibit may only replace a non-protected selected exhibit when
  the post-swap per-theme counts never exceed the M6 Hamilton target quota
  (``ThemeMixReport.target_theme_quota``). Themes without quota headroom cannot
  be injected by the cold-start curve, so the issued theme distribution stays
  faithful to the curator quota.
* Exhibits that M2 judged as abstained / high-uncertainty (``ScoredExhibit
  .abstained``) never receive closing or cold-start boosts: a rejection must
  not be stacked with timeliness privileges.
* When a hall's live occupancy approaches its effective cap, the closing
  urgency boost is downgraded by a headroom-proportional crowd factor, and a
  hard no-leap cap prevents a crowd-pressured closing exhibit from jumping
  ahead of a higher-base-scored exhibit in a healthier hall ("不得越级排头").
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Any, Mapping, Sequence

from exhibit_feed_rank.theme_window_mixer.contracts import (
    MixedExhibitItem,
    ThemeMixReport,
)

from .contracts import (
    ClosingScheduleResult,
    DecayCurveConfig,
    ScheduleRankedExhibit,
)


# Guard reason tags surfaced in ScheduleRankedExhibit.boost_guard_reasons / audit lists.
REASON_ABSTAINED_CLOSING_SUPPRESSED = "abstained_uncertainty_closing_boost_suppressed"
REASON_ABSTAINED_COLD_SUPPRESSED = "abstained_uncertainty_cold_start_boost_suppressed"
REASON_CROWD_CLOSING_DOWNGRADED = "crowd_pressure_closing_boost_downgraded"
REASON_CROWD_RANK_LEAP_CAPPED = "crowd_pressure_rank_leap_cap"


def compute_closing_urgency_boost(days_to_close: float, config: DecayCurveConfig) -> float:
    """Exponential half-life boost favoring exhibitions nearing closure without exploding near 0."""
    if not math.isfinite(days_to_close) or days_to_close <= 0.0:
        return 0.0
    half_life = max(0.5, float(config.closing_half_life_days))
    max_boost = max(0.0, float(config.closing_max_boost))
    if days_to_close <= config.urgent_horizon_days:
        elapsed = max(0.0, days_to_close - 1.0)
        raw = max_boost * (0.5 ** (elapsed / half_life))
        return max(0.0, min(max_boost, raw))
    # Smooth tail beyond urgent horizon so boundary at urgent_horizon_days is continuous
    boundary_val = max_boost * (0.5 ** (max(0.0, config.urgent_horizon_days - 1.0) / half_life))
    tail_days = days_to_close - config.urgent_horizon_days
    tail = boundary_val * math.exp(-tail_days / (half_life * 2.0))
    return max(0.0, tail)


def compute_cold_start_boost(
    days_since_open: float,
    daily_impressions: int,
    config: DecayCurveConfig,
) -> tuple[float, bool]:
    """Compute exposure-floor boost for newly opened exhibitions under daily impression floor."""
    if not math.isfinite(days_since_open) or days_since_open < 0.0:
        return 0.0, False
    if days_since_open > config.cold_start_window_days:
        return 0.0, False
    floor = max(1, int(config.cold_start_impression_floor))
    if daily_impressions >= floor:
        return 0.0, False
    deficit_ratio = max(0.0, min(1.0, 1.0 - (max(0, daily_impressions) / float(floor))))
    age_factor = max(0.0, min(1.0, 1.0 - (days_since_open / (config.cold_start_window_days + 1.0))))
    boost = config.cold_start_max_boost * deficit_ratio * (0.4 + 0.6 * age_factor)
    return max(0.0, min(config.cold_start_max_boost, boost)), True


def compute_crowd_closing_factor(
    hall_occupancy_ratio: float,
    config: DecayCurveConfig,
) -> tuple[float, bool]:
    """Downgrade multiplier for the closing boost under near-capacity hall crowding.

    Returns ``(factor, pressured)``. Occupancy at or below
    ``crowd_pressure_start_ratio`` keeps the full boost (factor 1.0). Across the
    pressure zone the factor decays linearly with remaining headroom down to
    ``crowd_boost_min_factor`` at full capacity, so the closing privilege is
    always attenuated (never silently zeroed unless the configured floor is 0).
    """
    if not math.isfinite(hall_occupancy_ratio) or hall_occupancy_ratio <= 0.0:
        return 1.0, False
    start = max(0.0, min(0.999, float(config.crowd_pressure_start_ratio)))
    floor_factor = max(0.0, min(1.0, float(config.crowd_boost_min_factor)))
    if hall_occupancy_ratio <= start:
        return 1.0, False
    rho = min(1.0, max(start, hall_occupancy_ratio))
    span = max(1e-9, 1.0 - start)
    pressure = max(0.0, min(1.0, (rho - start) / span))
    factor = 1.0 - (1.0 - floor_factor) * pressure
    return max(floor_factor, min(1.0, factor)), True


def _window_theme_count(themes: Sequence[str], theme: str, window_size: int) -> int:
    if window_size <= 1 or not themes:
        return 0
    return sum(1 for t in themes[-(window_size - 1) :] if t == theme)


def _check_window_preserved(
    themes: Sequence[str],
    window_size: int,
    max_per_theme: int,
) -> bool:
    if window_size <= 1 or len(themes) <= 1:
        return True
    for start in range(len(themes)):
        end = min(len(themes), start + window_size)
        counts: dict[str, int] = {}
        for t in themes[start:end]:
            counts[t] = counts.get(t, 0) + 1
            if counts[t] > max_per_theme:
                return False
    return True


def _theme_counts(items: Sequence[ScheduleRankedExhibit]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item.theme] = counts.get(item.theme, 0) + 1
    return counts


def _quota_limit(target_quota: Mapping[str, int], theme: str) -> int:
    # A theme absent from the Hamilton allocation has zero guaranteed slots.
    return max(0, int(target_quota.get(theme, 0)))


def swap_respects_theme_quota(
    slate: Sequence[ScheduleRankedExhibit],
    candidate: ScheduleRankedExhibit,
    drop: ScheduleRankedExhibit,
    target_quota: Mapping[str, int],
) -> bool:
    """Return True iff replacing ``drop`` with ``candidate`` keeps every theme within quota."""
    counts = _theme_counts(slate)
    counts[drop.theme] = counts.get(drop.theme, 0) - 1
    counts[candidate.theme] = counts.get(candidate.theme, 0) + 1
    for theme, count in counts.items():
        if count < 0 or count > _quota_limit(target_quota, theme):
            return False
    return True


class ClosingDecayBoostEngine:
    """Applies temporal urgency and cold-start floor curves while maintaining theme window constraints."""

    def __init__(self, config: DecayCurveConfig | None = None) -> None:
        self.config = config or DecayCurveConfig()

    def _score_candidate(self, mixed: MixedExhibitItem) -> ScheduleRankedExhibit:
        cand = mixed.arbitrated.scored.candidate
        title = cand.title if cand is not None else mixed.exhibit_id
        days_to_close = cand.days_to_close if cand is not None else 30.0
        days_since_open = cand.days_since_open if cand is not None else 15.0
        daily_impressions = cand.daily_impressions if cand is not None else 2000

        closing_curve = compute_closing_urgency_boost(days_to_close, self.config)
        cold_curve, cold_eligible = compute_cold_start_boost(
            days_since_open=days_since_open,
            daily_impressions=daily_impressions,
            config=self.config,
        )
        is_closing_soon = 0.0 < days_to_close <= self.config.urgent_horizon_days

        occupancy = float(mixed.arbitrated.decision.hall_occupancy_ratio)
        crowd_factor, crowd_pressured = compute_crowd_closing_factor(occupancy, self.config)

        abstained = bool(mixed.arbitrated.scored.abstained)
        reasons: list[str] = []
        applied_closing = closing_curve
        applied_cold = cold_curve

        if abstained:
            # M2 判作退拒的高不确定展项：任何时效提权都不得叠加。
            if applied_closing > 0.0:
                reasons.append(REASON_ABSTAINED_CLOSING_SUPPRESSED)
            if applied_cold > 0.0:
                reasons.append(REASON_ABSTAINED_COLD_SUPPRESSED)
            applied_closing = 0.0
            applied_cold = 0.0
        elif crowd_pressured and applied_closing > 0.0:
            # 展厅逼近容量上限：闭展加分按客流余量降级。
            applied_closing = closing_curve * crowd_factor
            reasons.append(REASON_CROWD_CLOSING_DOWNGRADED)

        final_score = mixed.blended_score + applied_closing + applied_cold

        return ScheduleRankedExhibit(
            rank_position=0,
            exhibit_id=mixed.exhibit_id,
            title=title,
            theme=mixed.theme,
            hall_id=mixed.hall_id,
            recall_channel=mixed.recall_channel,
            base_mixed_score=mixed.blended_score,
            closing_boost=applied_closing,
            cold_start_boost=applied_cold,
            final_schedule_score=final_score,
            days_to_close=days_to_close,
            days_since_open=days_since_open,
            daily_impressions=daily_impressions,
            is_closing_soon=is_closing_soon,
            # Protection is only considered granted when the guarded boost is actually applied.
            is_cold_start_protected=applied_cold > 0.0,
            policy_version=mixed.policy_version,
            mixed_item=mixed,
            closing_boost_curve=closing_curve,
            cold_start_boost_curve=cold_curve if cold_eligible else 0.0,
            crowd_occupancy_ratio=occupancy,
            crowd_boost_factor=crowd_factor if crowd_pressured else 1.0,
            boost_guard_reasons=tuple(reasons),
        )

    def _apply_crowd_rank_leap_cap(
        self,
        slate: Sequence[ScheduleRankedExhibit],
    ) -> list[ScheduleRankedExhibit]:
        """Cap crowd-downgraded closing boosts so pressured items cannot leap safer higher-base peers.

        A crowd-pressured item may at most reach (but not cross) the base score of
        the weakest higher-base-scored exhibit whose hall is not under crowd
        pressure. Items that already lead the base ordering are untouched.
        """
        if not self.config.enforce_crowd_rank_leap_guard:
            return list(slate)

        healthy_bases = [
            item.base_mixed_score
            for item in slate
            if REASON_CROWD_CLOSING_DOWNGRADED not in item.boost_guard_reasons
            and REASON_ABSTAINED_CLOSING_SUPPRESSED not in item.boost_guard_reasons
        ]
        capped: list[ScheduleRankedExhibit] = []
        for item in slate:
            pressured = REASON_CROWD_CLOSING_DOWNGRADED in item.boost_guard_reasons
            if not pressured or item.closing_boost <= 0.0:
                capped.append(item)
                continue
            higher_healthy = [b for b in healthy_bases if b > item.base_mixed_score + 1e-9]
            if not higher_healthy:
                capped.append(item)
                continue
            ceiling = min(higher_healthy) - 1e-9
            max_closing = max(0.0, ceiling - item.base_mixed_score - item.cold_start_boost)
            if item.closing_boost <= max_closing + 1e-12:
                capped.append(item)
                continue
            new_closing = max(0.0, min(item.closing_boost, max_closing))
            new_final = item.base_mixed_score + new_closing + item.cold_start_boost
            reasons = tuple(item.boost_guard_reasons) + (REASON_CROWD_RANK_LEAP_CAPPED,)
            capped.append(
                replace(
                    item,
                    closing_boost=new_closing,
                    final_schedule_score=new_final,
                    boost_guard_reasons=reasons,
                )
            )
        return capped

    def _window_aware_reorder(
        self,
        scored_pool: list[ScheduleRankedExhibit],
        window_size: int,
        max_per_theme: int,
    ) -> list[ScheduleRankedExhibit]:
        remaining = sorted(
            scored_pool,
            key=lambda it: (-it.final_schedule_score, it.days_to_close, it.exhibit_id),
        )
        ordered: list[ScheduleRankedExhibit] = []
        themes: list[str] = []

        while remaining:
            pick_idx: int | None = None
            for idx, item in enumerate(remaining):
                if _window_theme_count(themes, item.theme, window_size) < max_per_theme:
                    pick_idx = idx
                    break
            if pick_idx is None:
                pick_idx = 0
            chosen = remaining.pop(pick_idx)
            ordered.append(chosen)
            themes.append(chosen.theme)
        return ordered

    def _quota_gated_cold_backfill(
        self,
        selected_scored: list[ScheduleRankedExhibit],
        overflow_scored: list[ScheduleRankedExhibit],
        target_quota: Mapping[str, int],
        needed_cold: int,
    ) -> tuple[list[ScheduleRankedExhibit], list[str], list[str], dict[str, Any]]:
        """Promote eligible cold-start overflow exhibits via quota-safe swaps.

        Returns the new slate, promoted ids, blocked candidate ids, and a guard
        audit report. Every accepted swap is verified against the Hamilton theme
        quota *after* the swap; protected cold-start selected items are never
        used as replacement victims.
        """
        slate = list(selected_scored)
        promoted_ids: list[str] = []
        blocked_ids: list[str] = []

        candidates = sorted(
            [it for it in overflow_scored if it.is_cold_start_protected],
            key=lambda it: (-it.final_schedule_score, it.daily_impressions, it.exhibit_id),
        )

        for candidate in candidates:
            if len(promoted_ids) >= max(0, needed_cold):
                break
            legal_drops = [
                drop
                for drop in slate
                if not drop.is_cold_start_protected
                and swap_respects_theme_quota(slate, candidate, drop, target_quota)
            ]
            if not legal_drops:
                # Quota headroom (or a legal same-theme replacement) is missing:
                # never force the cold-start show past the curator distribution.
                blocked_ids.append(candidate.exhibit_id)
                continue

            def _drop_key(drop: ScheduleRankedExhibit) -> tuple[int, float, str]:
                # Prefer sacrificing non-closing, lowest-score unprotected items;
                # closing-soon items are the last resort among legal victims.
                return (0 if not drop.is_closing_soon else 1, drop.final_schedule_score, drop.exhibit_id)

            drop = min(legal_drops, key=_drop_key)
            slate = [it for it in slate if it.exhibit_id != drop.exhibit_id]
            slate.append(candidate)
            promoted_ids.append(candidate.exhibit_id)

        counts_after = _theme_counts(slate)
        all_themes = set(counts_after) | set(target_quota)
        theme_quota_status = {
            str(theme): {
                "actual": int(counts_after.get(theme, 0)),
                "quota": _quota_limit(target_quota, theme),
                "within": counts_after.get(theme, 0) <= _quota_limit(target_quota, theme),
            }
            for theme in sorted(all_themes)
        }
        within_quota = all(status["within"] for status in theme_quota_status.values())
        report: dict[str, Any] = {
            "checked": True,
            "target_theme_quota": {str(k): int(v) for k, v in target_quota.items()},
            "counts_before": _theme_counts(selected_scored),
            "counts_after": counts_after,
            "theme_quota_status": theme_quota_status,
            "promoted_ids": list(promoted_ids),
            "blocked_cold_start_ids": list(blocked_ids),
            "within_theme_quota": within_quota,
        }
        return slate, promoted_ids, blocked_ids, report

    def apply(self, mix_report: ThemeMixReport) -> ClosingScheduleResult:
        if not mix_report.items:
            return ClosingScheduleResult(
                policy_version=mix_report.policy_version,
                ranked_items=(),
                closing_soon_count=0,
                cold_start_protected_count=0,
                window_preserved=True,
                window_size=mix_report.window_size,
                max_per_theme_in_window=mix_report.max_per_theme_in_window,
                total_slots=mix_report.total_slots,
                cold_start_promoted_ids=(),
                quota_guard_report={"checked": True, "within_theme_quota": True, "promoted_ids": [], "blocked_cold_start_ids": []},
            )

        selected_scored = [self._score_candidate(item) for item in mix_report.items]
        overflow_scored = [self._score_candidate(item) for item in mix_report.overflow_items]
        target_quota = dict(mix_report.target_theme_quota)

        # Cold-start exposure floor preservation, now gated by the M6 theme quota
        # and by the uncertainty/ crowd guards evaluated during scoring.
        current_cold = sum(1 for it in selected_scored if it.is_cold_start_protected)
        needed_cold = max(0, self.config.min_cold_start_slots - current_cold)

        selected_scored, promoted_ids, blocked_cold_ids, quota_guard_report = self._quota_gated_cold_backfill(
            selected_scored=selected_scored,
            overflow_scored=overflow_scored,
            target_quota=target_quota,
            needed_cold=needed_cold,
        )

        # No-leap safety cap for crowd-pressured closing privileges on the final slate.
        guarded_scored = self._apply_crowd_rank_leap_cap(selected_scored)

        reordered = self._window_aware_reorder(
            guarded_scored,
            window_size=mix_report.window_size,
            max_per_theme=mix_report.max_per_theme_in_window,
        )

        final_items: list[ScheduleRankedExhibit] = []
        for pos, item in enumerate(reordered, start=1):
            final_items.append(
                ScheduleRankedExhibit(
                    rank_position=pos,
                    exhibit_id=item.exhibit_id,
                    title=item.title,
                    theme=item.theme,
                    hall_id=item.hall_id,
                    recall_channel=item.recall_channel,
                    base_mixed_score=item.base_mixed_score,
                    closing_boost=item.closing_boost,
                    cold_start_boost=item.cold_start_boost,
                    final_schedule_score=item.final_schedule_score,
                    days_to_close=item.days_to_close,
                    days_since_open=item.days_since_open,
                    daily_impressions=item.daily_impressions,
                    is_closing_soon=item.is_closing_soon,
                    is_cold_start_protected=item.is_cold_start_protected,
                    policy_version=item.policy_version,
                    mixed_item=item.mixed_item,
                    closing_boost_curve=item.closing_boost_curve,
                    cold_start_boost_curve=item.cold_start_boost_curve,
                    crowd_occupancy_ratio=item.crowd_occupancy_ratio,
                    crowd_boost_factor=item.crowd_boost_factor,
                    boost_guard_reasons=item.boost_guard_reasons,
                )
            )

        themes_final = [it.theme for it in final_items]
        window_ok = _check_window_preserved(
            themes_final,
            window_size=mix_report.window_size,
            max_per_theme=mix_report.max_per_theme_in_window,
        )

        suppressed_ids = tuple(
            it.exhibit_id
            for it in final_items
            if REASON_ABSTAINED_CLOSING_SUPPRESSED in it.boost_guard_reasons
            or REASON_ABSTAINED_COLD_SUPPRESSED in it.boost_guard_reasons
        )
        crowd_downgraded_ids = tuple(
            it.exhibit_id
            for it in final_items
            if REASON_CROWD_CLOSING_DOWNGRADED in it.boost_guard_reasons
        )

        return ClosingScheduleResult(
            policy_version=mix_report.policy_version,
            ranked_items=tuple(final_items),
            closing_soon_count=sum(1 for it in final_items if it.is_closing_soon),
            cold_start_protected_count=sum(1 for it in final_items if it.is_cold_start_protected),
            window_preserved=window_ok,
            window_size=mix_report.window_size,
            max_per_theme_in_window=mix_report.max_per_theme_in_window,
            total_slots=mix_report.total_slots,
            cold_start_promoted_ids=tuple(promoted_ids),
            blocked_cold_start_ids=tuple(blocked_cold_ids),
            boost_suppressed_ids=suppressed_ids,
            crowd_downgraded_ids=crowd_downgraded_ids,
            quota_guard_report=quota_guard_report,
        )
