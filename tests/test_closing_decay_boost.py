"""Unit tests for M5 closing_decay_boost, including temporal-timeliness guardrails."""

from __future__ import annotations

import unittest

from exhibit_feed_rank.booking_ctr_scorer.contracts import ScoredExhibit
from exhibit_feed_rank.closing_decay_boost import (
    ClosingDecayBoostService,
    DecayCurveConfig,
)
from exhibit_feed_rank.closing_decay_boost.decay_curve import (
    REASON_ABSTAINED_COLD_SUPPRESSED,
    REASON_ABSTAINED_CLOSING_SUPPRESSED,
    REASON_CROWD_RANK_LEAP_CAPPED,
    REASON_CROWD_CLOSING_DOWNGRADED,
    compute_crowd_closing_factor,
)
from exhibit_feed_rank.crowd_cap_arbiter.contracts import (
    ArbitratedExhibit,
    ArbitrationAction,
    ArbitrationDecision,
)
from exhibit_feed_rank.gallery_feature_pack.contracts import ExhibitCandidate
from exhibit_feed_rank.theme_window_mixer.contracts import (
    MixedExhibitItem,
    ThemeMixReport,
)


def _make_mixed(
    exhibit_id: str,
    theme: str,
    blended_score: float,
    days_to_close: float,
    days_since_open: float,
    daily_impressions: int,
    slot_index: int = 1,
    policy_version: int = 1,
    abstained: bool = False,
    hall_live_visitors: int = 50,
    hall_capacity: int = 180,
    occupancy_ratio: float | None = None,
) -> MixedExhibitItem:
    cand = ExhibitCandidate(
        exhibit_id=exhibit_id,
        title=f"Title {exhibit_id}",
        theme=theme,
        hall_id="hall_east_01",
        recall_channel="editorial",
        channel_raw_score=80.0,
        historical_ctr=0.20,
        booking_rate=0.35,
        avg_dwell_minutes=35.0,
        walk_minutes_from_gate=6.0,
        days_to_close=days_to_close,
        days_since_open=days_since_open,
        daily_impressions=daily_impressions,
        hall_live_visitors=hall_live_visitors,
        hall_capacity=hall_capacity,
    )
    scored = ScoredExhibit(
        exhibit_id=exhibit_id,
        theme=theme,
        hall_id="hall_east_01",
        recall_channel="editorial",
        channel_raw_score=80.0,
        raw_logit=0.4,
        calibrated_logit=0.3,
        booking_prob=blended_score,
        ranking_attention_weight=0.2,
        uncertainty_entropy=0.8,
        abstained=abstained,
        abstention_reason="low_calibrated_confidence" if abstained else None,
        quality_flags=("cold_visitor_history",) if abstained else (),
        candidate=cand,
    )
    if occupancy_ratio is None:
        occupancy_ratio = hall_live_visitors / float(hall_capacity) if hall_capacity > 0 else 1.0
    decision = ArbitrationDecision(
        exhibit_id=exhibit_id,
        hall_id="hall_east_01",
        action=ArbitrationAction.DEMOTE if abstained else ArbitrationAction.ALLOW,
        winning_rule="P5_LOW_CONFIDENCE_DEMOTE" if abstained else "P9_DEFAULT_ALLOW",
        winning_priority=40 if abstained else 0,
        triggered_rules=() if not abstained else (),
        conflict_resolved=False,
        adjusted_score=blended_score,
        effective_hall_cap=hall_capacity,
        hall_live_visitors=hall_live_visitors,
        hall_occupancy_ratio=occupancy_ratio,
        policy_version=policy_version,
        reason="ok",
    )
    arb = ArbitratedExhibit(scored=scored, decision=decision)
    return MixedExhibitItem(
        slot_index=slot_index,
        exhibit_id=exhibit_id,
        theme=theme,
        hall_id="hall_east_01",
        recall_channel="editorial",
        raw_channel_score=80.0,
        calibrated_channel_score=0.5,
        arbitrated_ctr_score=blended_score,
        blended_score=blended_score,
        window_theme_count=1,
        quota_bucket_used=1,
        quota_bucket_limit=2,
        diversity_deferred=False,
        policy_version=policy_version,
        arbitrated=arb,
    )


def _report(
    items: tuple[MixedExhibitItem, ...],
    overflow: tuple[MixedExhibitItem, ...] = (),
    target_quota: dict[str, int] | None = None,
    total_slots: int = 4,
    window_size: int = 3,
    max_per_theme: int = 1,
    policy_version: int = 1,
) -> ThemeMixReport:
    counts: dict[str, int] = {}
    for item in items:
        counts[item.theme] = counts.get(item.theme, 0) + 1
    return ThemeMixReport(
        policy_version=policy_version,
        window_size=window_size,
        max_per_theme_in_window=max_per_theme,
        total_slots=total_slots,
        target_theme_quota=dict(target_quota or {}),
        actual_theme_counts=counts,
        items=items,
        overflow_items=overflow,
        window_violations=0,
        channel_stats=(),
    )


class TestClosingDecayBoost(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ClosingDecayBoostService(
            DecayCurveConfig(
                closing_half_life_days=5.0,
                closing_max_boost=0.28,
                urgent_horizon_days=14.0,
                cold_start_window_days=7.0,
                cold_start_impression_floor=1500,
                cold_start_max_boost=0.18,
                min_cold_start_slots=1,
            )
        )

    def test_closing_boost_half_life_monotonic_decay(self) -> None:
        b1 = self.service.preview_closing_boost(1.0)
        b6 = self.service.preview_closing_boost(6.0)
        b11 = self.service.preview_closing_boost(11.0)
        b30 = self.service.preview_closing_boost(30.0)
        self.assertAlmostEqual(b1, 0.28, places=6)
        self.assertAlmostEqual(b6, 0.14, places=6)
        self.assertAlmostEqual(b11, 0.07, places=6)
        self.assertGreater(b11, b30)
        self.assertEqual(self.service.preview_closing_boost(0.0), 0.0)

    def test_cold_start_boost_applies_only_to_new_low_exposure_exhibits(self) -> None:
        boost_new, protected_new = self.service.preview_cold_start_boost(2.0, 300)
        boost_mature, protected_mature = self.service.preview_cold_start_boost(15.0, 300)
        boost_popular, protected_popular = self.service.preview_cold_start_boost(2.0, 2500)
        self.assertTrue(protected_new)
        self.assertGreater(boost_new, 0.05)
        self.assertFalse(protected_mature)
        self.assertEqual(boost_mature, 0.0)
        self.assertFalse(protected_popular)
        self.assertEqual(boost_popular, 0.0)

    def test_closing_soon_exhibit_overtakes_long_running_exhibit(self) -> None:
        long_run = _make_mixed("exh_long", "calligraphy", 0.62, days_to_close=40.0, days_since_open=25.0, daily_impressions=4000, slot_index=1)
        urgent = _make_mixed("exh_urgent", "bronze", 0.56, days_to_close=2.0, days_since_open=50.0, daily_impressions=4000, slot_index=2)
        report = ThemeMixReport(
            policy_version=1,
            window_size=3,
            max_per_theme_in_window=1,
            total_slots=4,
            target_theme_quota={"calligraphy": 2, "bronze": 2},
            actual_theme_counts={"calligraphy": 1, "bronze": 1},
            items=(long_run, urgent),
            overflow_items=(),
            window_violations=0,
            channel_stats=(),
        )
        schedule = self.service.apply_temporal_boost(report)
        self.assertEqual(schedule.ranked_items[0].exhibit_id, "exh_urgent")
        self.assertTrue(schedule.ranked_items[0].is_closing_soon)
        self.assertEqual(schedule.closing_soon_count, 1)

    def test_temporal_reorder_preserves_sliding_window_theme_diversity(self) -> None:
        # Two calligraphy exhibits both close in 2 days, but window_size=3 max=1 forbids placing them adjacent
        c1 = _make_mixed("c1", "calligraphy", 0.65, days_to_close=1.5, days_since_open=40.0, daily_impressions=3000, slot_index=1)
        c2 = _make_mixed("c2", "calligraphy", 0.63, days_to_close=2.0, days_since_open=40.0, daily_impressions=3000, slot_index=2)
        b1 = _make_mixed("b1", "bronze", 0.55, days_to_close=25.0, days_since_open=20.0, daily_impressions=3000, slot_index=3)
        k1 = _make_mixed("k1", "ceramic", 0.52, days_to_close=25.0, days_since_open=20.0, daily_impressions=3000, slot_index=4)
        report = ThemeMixReport(
            policy_version=2,
            window_size=3,
            max_per_theme_in_window=1,
            total_slots=4,
            target_theme_quota={"calligraphy": 2, "bronze": 1, "ceramic": 1},
            actual_theme_counts={"calligraphy": 2, "bronze": 1, "ceramic": 1},
            items=(c1, b1, k1, c2),
            overflow_items=(),
            window_violations=0,
            channel_stats=(),
        )
        schedule = self.service.apply_temporal_boost(report)
        self.assertTrue(schedule.window_preserved)
        self.assertEqual([it.theme for it in schedule.ranked_items][:3], ["calligraphy", "bronze", "ceramic"])
        self.assertEqual(schedule.ranked_items[3].exhibit_id, "c2")

    def test_cold_start_promotion_blocked_when_theme_quota_has_no_headroom(self) -> None:
        # Regression for the reported defect: an overflow cold-start digital exhibit
        # whose theme has zero Hamilton quota must NOT be swapped into the final slate,
        # even though min_cold_start_slots=1 and the curve would grant a boost.
        selected = (
            _make_mixed("m1", "calligraphy", 0.70, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=1),
            _make_mixed("m2", "bronze", 0.60, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=2),
            _make_mixed("m3", "ceramic", 0.50, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=3),
        )
        overflow = (
            _make_mixed("new_digital", "digital_art", 0.45, days_to_close=45.0, days_since_open=2.0, daily_impressions=250, slot_index=4),
        )
        report = _report(
            selected,
            overflow=overflow,
            target_quota={"calligraphy": 1, "bronze": 1, "ceramic": 1},
            total_slots=3,
        )
        schedule = self.service.apply_temporal_boost(report)
        ranked_ids = [it.exhibit_id for it in schedule.ranked_items]
        self.assertNotIn("new_digital", ranked_ids)
        self.assertEqual(schedule.cold_start_promoted_ids, ())
        self.assertIn("new_digital", schedule.blocked_cold_start_ids)
        self.assertEqual(schedule.cold_start_protected_count, 0)
        self.assertTrue(schedule.quota_guard_report["within_theme_quota"])
        self.assertEqual(
            schedule.quota_guard_report["counts_after"],
            {"calligraphy": 1, "bronze": 1, "ceramic": 1},
        )
        # The unprotected low-score ceramic remains the weakest ranked item.
        self.assertEqual(ranked_ids, ["m1", "m2", "m3"])

    def test_cold_start_promotes_into_theme_quota_headroom(self) -> None:
        # Quota-safe backfill: digital_art owns one Hamilton slot that no selected
        # exhibit occupies, so the overflow cold newcomer may replace the weakest
        # unprotected selected exhibit and the post-swap distribution stays within quota.
        selected = (
            _make_mixed("m1", "calligraphy", 0.70, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=1),
            _make_mixed("m2", "bronze", 0.60, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=2),
            _make_mixed("m3", "ceramic", 0.50, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=3),
        )
        overflow = (
            _make_mixed("new_digital", "digital_art", 0.45, days_to_close=45.0, days_since_open=2.0, daily_impressions=250, slot_index=4),
        )
        report = _report(
            selected,
            overflow=overflow,
            target_quota={"calligraphy": 1, "bronze": 1, "ceramic": 1, "digital_art": 1},
            total_slots=4,
        )
        schedule = self.service.apply_temporal_boost(report)
        ranked_ids = [it.exhibit_id for it in schedule.ranked_items]
        self.assertIn("new_digital", ranked_ids)
        # The weakest unprotected selected exhibit (m3 ceramic) is the swap victim.
        self.assertNotIn("m3", ranked_ids)
        self.assertEqual(schedule.cold_start_promoted_ids, ("new_digital",))
        self.assertEqual(schedule.cold_start_protected_count, 1)
        counts = schedule.quota_guard_report["counts_after"]
        for theme, quota in schedule.quota_guard_report["target_theme_quota"].items():
            self.assertLessEqual(counts.get(theme, 0), quota)
        self.assertTrue(schedule.quota_guard_report["within_theme_quota"])
        self.assertTrue(schedule.window_preserved)

    def test_cold_start_promotion_uses_same_theme_swap_when_bucket_full(self) -> None:
        # The digital quota bucket is already filled by a mature digital exhibit;
        # a cold digital overflow item can only enter by replacing that same-theme
        # incumbent (net theme count unchanged) -- never by overflowing the bucket.
        selected = (
            _make_mixed("m1", "calligraphy", 0.70, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=1),
            _make_mixed("m2", "bronze", 0.62, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=2),
            _make_mixed("m3", "ceramic", 0.55, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=3),
            _make_mixed("d_mature", "digital_art", 0.66, days_to_close=40.0, days_since_open=30.0, daily_impressions=3200, slot_index=4),
        )
        overflow = (
            _make_mixed("e_dig_cold", "digital_art", 0.45, days_to_close=45.0, days_since_open=2.0, daily_impressions=250, slot_index=5),
        )
        quota = {"calligraphy": 1, "bronze": 1, "ceramic": 1, "digital_art": 1}
        report = _report(selected, overflow=overflow, target_quota=quota, total_slots=4)
        schedule = self.service.apply_temporal_boost(report)
        ranked_ids = [it.exhibit_id for it in schedule.ranked_items]
        self.assertIn("e_dig_cold", ranked_ids)
        self.assertNotIn("d_mature", ranked_ids)
        self.assertEqual(schedule.cold_start_promoted_ids, ("e_dig_cold",))
        counts = schedule.quota_guard_report["counts_after"]
        self.assertEqual(counts["digital_art"], 1)
        self.assertTrue(schedule.quota_guard_report["within_theme_quota"])

    def test_abstained_high_uncertainty_item_receives_no_temporal_boost(self) -> None:
        # M2 退拒 (abstained) items must not stack either closing or cold-start privilege.
        uncertain = _make_mixed(
            "uncertain_hot_new", "ceramic", 0.30,
            days_to_close=1.0, days_since_open=2.0, daily_impressions=200,
            abstained=True,
        )
        normal = _make_mixed(
            "normal_peer", "calligraphy", 0.55,
            days_to_close=30.0, days_since_open=30.0, daily_impressions=3000,
            slot_index=2,
        )
        report = _report((normal, uncertain), target_quota={"calligraphy": 1, "ceramic": 1}, total_slots=2)
        schedule = self.service.apply_temporal_boost(report)
        by_id = {it.exhibit_id: it for it in schedule.ranked_items}
        blocked = by_id["uncertain_hot_new"]
        self.assertEqual(blocked.closing_boost, 0.0)
        self.assertEqual(blocked.cold_start_boost, 0.0)
        self.assertGreater(blocked.closing_boost_curve, 0.0)
        self.assertGreater(blocked.cold_start_boost_curve, 0.0)
        self.assertFalse(blocked.is_cold_start_protected)
        self.assertIn(REASON_ABSTAINED_CLOSING_SUPPRESSED, blocked.boost_guard_reasons)
        self.assertIn(REASON_ABSTAINED_COLD_SUPPRESSED, blocked.boost_guard_reasons)
        self.assertIn("uncertain_hot_new", schedule.boost_suppressed_ids)
        # The normal peer keeps its own curve-based boosts untouched.
        self.assertEqual(by_id["normal_peer"].boost_guard_reasons, ())

    def test_abstained_overflow_cold_item_is_never_promoted(self) -> None:
        selected = (
            _make_mixed("m1", "calligraphy", 0.70, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000),
            _make_mixed("m2", "bronze", 0.60, days_to_close=30.0, days_since_open=25.0, daily_impressions=4000, slot_index=2),
        )
        overflow = (
            _make_mixed(
                "abstained_cold", "digital_art", 0.45,
                days_to_close=45.0, days_since_open=2.0, daily_impressions=250,
                slot_index=3, abstained=True,
            ),
        )
        report = _report(
            selected, overflow=overflow,
            target_quota={"calligraphy": 1, "bronze": 1, "digital_art": 1},
            total_slots=2,
        )
        schedule = self.service.apply_temporal_boost(report)
        self.assertEqual(schedule.cold_start_promoted_ids, ())
        self.assertNotIn("abstained_cold", [it.exhibit_id for it in schedule.ranked_items])

    def test_crowd_factor_full_below_pressure_zone_and_decays_at_cap(self) -> None:
        cfg = self.service.config
        factor, pressured = compute_crowd_closing_factor(0.50, cfg)
        self.assertEqual(factor, 1.0)
        self.assertFalse(pressured)
        factor, pressured = compute_crowd_closing_factor(0.85, cfg)
        self.assertEqual(factor, 1.0)
        self.assertFalse(pressured)
        factor, pressured = compute_crowd_closing_factor(0.92, cfg)
        self.assertAlmostEqual(factor, 0.65, places=6)
        self.assertTrue(pressured)
        factor, pressured = compute_crowd_closing_factor(1.0, cfg)
        self.assertAlmostEqual(factor, 0.25, places=6)
        self.assertTrue(pressured)
        # Non-finite / zero occupancy degrades safely to full factor.
        factor, pressured = compute_crowd_closing_factor(float("nan"), cfg)
        self.assertEqual(factor, 1.0)
        self.assertFalse(pressured)

    def test_crowded_closing_boost_is_downgraded_and_cannot_leap_safer_leader(self) -> None:
        # Crowded bronze challenger: high closing curve (d2c=1 -> full 0.28) at
        # rho=0.95 (factor 0.5 -> 0.14 scaled), but its base 0.80 sits below the
        # healthy calligraphy leader base 0.90. The no-leap cap binds and the
        # safer higher-base exhibit must remain rank #1.
        safe_leader = _make_mixed(
            "safe_leader", "calligraphy", 0.90,
            days_to_close=40.0, days_since_open=25.0, daily_impressions=3000,
            slot_index=1, hall_live_visitors=60, hall_capacity=300,
        )
        crowded = _make_mixed(
            "crowded_closer", "bronze", 0.80,
            days_to_close=1.0, days_since_open=50.0, daily_impressions=4000,
            slot_index=2, hall_live_visitors=95, hall_capacity=100, occupancy_ratio=0.95,
        )
        report = _report((safe_leader, crowded), target_quota={"calligraphy": 1, "bronze": 1}, total_slots=2)
        schedule = self.service.apply_temporal_boost(report)
        ranked = schedule.ranked_items
        self.assertEqual(ranked[0].exhibit_id, "safe_leader")
        challenger = ranked[1]
        self.assertEqual(challenger.exhibit_id, "crowded_closer")
        self.assertAlmostEqual(challenger.closing_boost_curve, 0.28, places=6)
        self.assertAlmostEqual(challenger.crowd_boost_factor, 0.5, places=6)
        # Scaled-only value would be 0.14; the leap cap tightens it to the base gap (~0.10).
        self.assertLess(challenger.closing_boost, 0.14)
        self.assertLess(challenger.closing_boost, challenger.closing_boost_curve)
        self.assertIn(REASON_CROWD_CLOSING_DOWNGRADED, challenger.boost_guard_reasons)
        self.assertIn(REASON_CROWD_RANK_LEAP_CAPPED, challenger.boost_guard_reasons)
        self.assertIn("crowded_closer", schedule.crowd_downgraded_ids)
        self.assertTrue(schedule.window_preserved)

    def test_crowded_base_leader_keeps_downgraded_boost_without_leap_cap(self) -> None:
        # When the crowd-pressured exhibit already leads on base score, no cross-tier
        # cap applies; only the occupancy downgrade reduces its closing boost and it
        # may legitimately remain rank #1.
        crowded_leader = _make_mixed(
            "crowded_leader", "bronze", 0.95,
            days_to_close=1.0, days_since_open=50.0, daily_impressions=5000,
            slot_index=1, hall_live_visitors=95, hall_capacity=100, occupancy_ratio=0.95,
        )
        safe_weak = _make_mixed(
            "safe_weak", "calligraphy", 0.80,
            days_to_close=40.0, days_since_open=30.0, daily_impressions=3000,
            slot_index=2, hall_live_visitors=30, hall_capacity=300,
        )
        report = _report((crowded_leader, safe_weak), target_quota={"bronze": 1, "calligraphy": 1}, total_slots=2)
        schedule = self.service.apply_temporal_boost(report)
        self.assertEqual(schedule.ranked_items[0].exhibit_id, "crowded_leader")
        leader = schedule.ranked_items[0]
        self.assertAlmostEqual(leader.closing_boost, 0.14, places=6)
        self.assertIn(REASON_CROWD_CLOSING_DOWNGRADED, leader.boost_guard_reasons)
        self.assertNotIn(REASON_CROWD_RANK_LEAP_CAPPED, leader.boost_guard_reasons)

    def test_crowd_guard_can_be_disabled_via_config(self) -> None:
        service = ClosingDecayBoostService(
            DecayCurveConfig(
                closing_max_boost=0.28,
                crowd_pressure_start_ratio=0.85,
                crowd_boost_min_factor=0.25,
                enforce_crowd_rank_leap_guard=False,
            )
        )
        safe_leader = _make_mixed("safe_leader", "calligraphy", 0.90, days_to_close=40.0,
                                 days_since_open=25.0, daily_impressions=3000,
                                 hall_live_visitors=60, hall_capacity=300)
        crowded = _make_mixed("crowded_closer", "bronze", 0.80, days_to_close=1.0,
                              days_since_open=50.0, daily_impressions=4000,
                              hall_live_visitors=95, hall_capacity=100, occupancy_ratio=0.95)
        report = _report((safe_leader, crowded), target_quota={"calligraphy": 1, "bronze": 1}, total_slots=2)
        schedule = service.apply_temporal_boost(report)
        challenger = next(it for it in schedule.ranked_items if it.exhibit_id == "crowded_closer")
        # Factor downgrade still applies; the pairwise leap cap is switched off.
        self.assertAlmostEqual(challenger.closing_boost, 0.14, places=6)
        self.assertNotIn(REASON_CROWD_RANK_LEAP_CAPPED, challenger.boost_guard_reasons)

    def test_empty_mix_report_returns_safe_empty_schedule(self) -> None:
        report = ThemeMixReport(
            policy_version=1,
            window_size=3,
            max_per_theme_in_window=1,
            total_slots=8,
            target_theme_quota={},
            actual_theme_counts={},
            items=(),
            overflow_items=(),
            window_violations=0,
            channel_stats=(),
        )
        schedule = self.service.apply_temporal_boost(report)
        self.assertEqual(schedule.ranked_items, ())
        self.assertTrue(schedule.window_preserved)

    def test_from_mapping_builds_configured_service(self) -> None:
        svc = ClosingDecayBoostService.from_mapping(
            {"closing_half_life_days": 3.0, "closing_max_boost": 0.35, "min_cold_start_slots": 2}
        )
        self.assertEqual(svc.config.closing_half_life_days, 3.0)
        self.assertEqual(svc.config.min_cold_start_slots, 2)


if __name__ == "__main__":
    unittest.main()
