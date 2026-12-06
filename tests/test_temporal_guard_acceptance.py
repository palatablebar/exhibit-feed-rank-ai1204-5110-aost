"""Entry-level acceptance tests for the temporal-timeliness guardrail hardening.

Every scenario here is verified through the existing 临展排序 entry points:

* ``MuseumRankPipeline.run_rerank`` (the shared M1-M7 orchestration used by the
  ``cli rerank`` command and the HTTP ``POST /api/rerank`` route),
* the CLI ``rerank`` subcommand with a JSON payload file,
* the HTTP ``/api/rerank`` route.

The four business invariants from the task statement are asserted end-to-end:

1. cold-start backfill never pushes the issued theme share above the M6 quota;
2. M2-abstained high-uncertainty exhibits stack neither closing nor cold boost;
3. near-capacity halls get downgraded closing boosts and cannot leap to the head;
4. the full ledger reconciliation still passes.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from exhibit_feed_rank.cli import (
    MuseumRankPipeline,
    default_policy_config_path,
    default_sample_path,
    main as cli_main,
)
from exhibit_feed_rank.server import create_server


def _write_policy(tmp_dir: Path, name: str, **overrides) -> Path:
    """Clone the shipped policy config and apply top-level / temporal overrides."""
    cfg = json.loads(default_policy_config_path().read_text(encoding="utf-8"))
    for key, value in overrides.items():
        if key in cfg:
            cfg[key] = value
        else:
            cfg["temporal_curve"][key] = value
    path = tmp_dir / f"{name}.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _candidate(exhibit_id: str, theme: str, hall_id: str, **overrides) -> dict:
    candidate = {
        "exhibit_id": exhibit_id,
        "title": exhibit_id,
        "theme": theme,
        "hall_id": hall_id,
        "recall_channel": "editorial",
        "channel_raw_score": 80.0,
        "historical_ctr": 0.22,
        "booking_rate": 0.34,
        "avg_dwell_minutes": 35.0,
        "walk_minutes_from_gate": 7.0,
        "days_to_close": 30.0,
        "days_since_open": 40.0,
        "daily_impressions": 4000,
        "hall_live_visitors": 50,
        "hall_capacity": 200,
        "is_emergency_closed": False,
        "curator_priority_tier": 0,
        "requires_timed_entry": False,
        "audio_guide_available": True,
    }
    candidate.update(overrides)
    return candidate


def _digital_visitor() -> dict:
    return {
        "visitor_id": "vis_guard_accept",
        "preferred_themes": ["digital_art"],
        "recent_theme_history": ["digital_art", "digital_art"],
        "recent_dwell_minutes": [40.0, 42.0],
        "max_walk_minutes": 20.0,
        "is_member": True,
        "party_size": 1,
    }


def _quota_blocked_payload() -> dict:
    """3 quota slots (cal/bron/cer = 1 each, digital quota 0) + weak cold digital overflow."""
    return {
        "visitor": _digital_visitor(),
        "candidates": [
            _candidate("s_cal_strong", "calligraphy", "hall_cal", channel_raw_score=92.0,
                       historical_ctr=0.30, booking_rate=0.45),
            _candidate("s_bron_strong", "bronze", "hall_bron", channel_raw_score=88.0,
                       historical_ctr=0.28, booking_rate=0.42),
            _candidate("s_cer_strong", "ceramic", "hall_cer", channel_raw_score=85.0,
                       historical_ctr=0.26, booking_rate=0.40),
            _candidate("e_cold_digital_blocked", "digital_art", "hall_dig",
                       recall_channel="collaborative", channel_raw_score=0.72,
                       historical_ctr=0.20, booking_rate=0.30,
                       days_to_close=45.0, days_since_open=2.0, daily_impressions=250,
                       hall_live_visitors=30, hall_capacity=220),
        ],
    }


def _same_theme_swap_payload() -> dict:
    """4 quota buckets incl. digital=1; mature digital D fills it, cold digital E overflows."""
    return {
        "visitor": _digital_visitor(),
        "candidates": [
            _candidate("A_cal", "calligraphy", "h_cal", channel_raw_score=95.0,
                       historical_ctr=0.34, booking_rate=0.52),
            _candidate("B_bron", "bronze", "h_bron", channel_raw_score=92.0,
                       historical_ctr=0.30, booking_rate=0.46),
            _candidate("C_cer", "ceramic", "h_cer", channel_raw_score=90.0,
                       historical_ctr=0.28, booking_rate=0.42),
            _candidate("D_dig_mature", "digital_art", "h_dig", channel_raw_score=88.0,
                       historical_ctr=0.26, booking_rate=0.40,
                       days_since_open=30.0, daily_impressions=3200,
                       hall_live_visitors=40, hall_capacity=220),
            _candidate("E_dig_cold", "digital_art", "h_dig2", channel_raw_score=60.0,
                       historical_ctr=0.24, booking_rate=0.38, avg_dwell_minutes=34.0,
                       days_to_close=45.0, days_since_open=2.0, daily_impressions=250,
                       hall_live_visitors=20, hall_capacity=220),
        ],
    }


def _crowd_payload() -> dict:
    """Four distinct themes; the closing-tomorrow digital show sits at 92/100 occupancy."""
    return {
        "visitor": {
            "visitor_id": "vis_crowd_accept",
            "preferred_themes": ["calligraphy", "bronze", "ceramic", "digital_art"],
            "recent_theme_history": ["calligraphy", "calligraphy", "bronze", "ceramic", "digital_art"],
            "recent_dwell_minutes": [46.0, 44.0, 40.0, 36.0, 42.0],
            "max_walk_minutes": 20.0,
            "is_member": True,
            "party_size": 1,
        },
        "candidates": [
            _candidate("safe_leader_call", "calligraphy", "hall_safe_big", channel_raw_score=96.0,
                       historical_ctr=0.34, booking_rate=0.56, avg_dwell_minutes=46.0,
                       walk_minutes_from_gate=5.0, days_to_close=40.0, days_since_open=25.0,
                       daily_impressions=3000, hall_live_visitors=60, hall_capacity=300),
            _candidate("safe_bron_mid", "bronze", "hall_bron_ok", channel_raw_score=90.0,
                       historical_ctr=0.26, booking_rate=0.40, days_to_close=22.0,
                       days_since_open=20.0, daily_impressions=3000,
                       hall_live_visitors=60, hall_capacity=160),
            _candidate("safe_cer_mid", "ceramic", "hall_cer_ok", channel_raw_score=88.0,
                       historical_ctr=0.24, booking_rate=0.38, days_to_close=18.0,
                       days_since_open=22.0, daily_impressions=2800,
                       hall_live_visitors=50, hall_capacity=150),
            _candidate("crowded_closing_digital", "digital_art", "hall_tiny_crowd",
                       channel_raw_score=60.0, historical_ctr=0.22, booking_rate=0.34,
                       avg_dwell_minutes=36.0, walk_minutes_from_gate=6.0,
                       days_to_close=1.0, days_since_open=50.0, daily_impressions=4000,
                       hall_live_visitors=92, hall_capacity=100),
        ],
    }


class TestRerankEntryGuardAcceptance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="guard_accept_")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _pipeline(self, policy_path: Path, db_name: str = "rank.db") -> MuseumRankPipeline:
        return MuseumRankPipeline(
            db_path=self.tmp / db_name,
            policy_config_path=policy_path,
        )

    def test_quota_blocked_cold_backfill_through_pipeline_entry(self) -> None:
        policy = _write_policy(
            self.tmp, "quota_block",
            total_slots=3, window_size=3, max_per_theme_in_window=1,
            theme_weights={"calligraphy": 0.34, "bronze": 0.33, "ceramic": 0.33, "digital_art": 0.0},
        )
        result = self._pipeline(policy, "block.db").run_rerank(_quota_blocked_payload())

        schedule = result["schedule"]
        self.assertEqual(result["theme_quota_allocation"]["allocations"]["digital_art"], 0)
        self.assertEqual(schedule["cold_start_promoted_ids"], [])
        self.assertEqual(schedule["blocked_cold_start_ids"], ["e_cold_digital_blocked"])
        ranked_ids = [item["exhibit_id"] for item in schedule["ranked_items"]]
        self.assertEqual(ranked_ids, ["s_cal_strong", "s_bron_strong", "s_cer_strong"])
        self.assertTrue(schedule["quota_guard"]["within_theme_quota"])
        self.assertTrue(result["reconciliation"]["all_passed"])
        # Final issued shares never exceed the Hamilton quota buckets.
        target = result["reconciliation"]["target_theme_quota"]
        actual = result["reconciliation"]["actual_theme_counts"]
        for theme, count in actual.items():
            self.assertLessEqual(count, target.get(theme, 0), f"{theme} issued {count} > quota {target.get(theme, 0)}")

    def test_quota_safe_same_theme_cold_promotion_through_pipeline_entry(self) -> None:
        policy = _write_policy(
            self.tmp, "quota_swap",
            total_slots=4, window_size=3, max_per_theme_in_window=1,
            theme_weights={"calligraphy": 0.30, "bronze": 0.25, "ceramic": 0.25, "digital_art": 0.20},
        )
        result = self._pipeline(policy, "swap.db").run_rerank(_same_theme_swap_payload())

        schedule = result["schedule"]
        self.assertEqual(schedule["cold_start_promoted_ids"], ["E_dig_cold"])
        ranked_by_id = {item["exhibit_id"]: item for item in schedule["ranked_items"]}
        self.assertIn("E_dig_cold", ranked_by_id)
        self.assertNotIn("D_dig_mature", ranked_by_id)
        self.assertGreater(ranked_by_id["E_dig_cold"]["cold_start_boost"], 0.0)
        guard = schedule["quota_guard"]
        self.assertTrue(guard["within_theme_quota"])
        self.assertEqual(guard["counts_after"]["digital_art"], guard["target_theme_quota"]["digital_art"])
        self.assertTrue(schedule["window_preserved"])
        self.assertTrue(result["reconciliation"]["all_passed"])

    def test_abstained_degraded_sample_items_have_zero_temporal_boosts(self) -> None:
        payload = json.loads(default_sample_path("exhibit_candidates_degraded.json").read_text(encoding="utf-8"))
        result = self._pipeline(default_policy_config_path(), "degraded.db").run_rerank(payload)

        schedule = result["schedule"]
        by_id = {item["exhibit_id"]: item for item in schedule["ranked_items"]}
        for exhibit_id in (
            "exh_deg_valid_digital",       # high entropy abstention + closing-soon
            "exh_deg_valid_cold_bronze",  # low confidence abstention + cold start
            "exh_deg_extreme_nan",         # degraded inputs abstention + both curves
        ):
            item = by_id[exhibit_id]
            self.assertEqual(item["closing_boost"], 0.0, exhibit_id)
            self.assertEqual(item["cold_start_boost"], 0.0, exhibit_id)
            self.assertFalse(item["is_cold_start_protected"], exhibit_id)
            self.assertIn("abstained_uncertainty", " ".join(item["boost_guard_reasons"]))
        self.assertIn("exh_deg_valid_digital", schedule["boost_suppressed_ids"])
        self.assertIn("exh_deg_valid_cold_bronze", schedule["boost_suppressed_ids"])
        self.assertIn("exh_deg_extreme_nan", schedule["boost_suppressed_ids"])
        self.assertGreaterEqual(result["ctr_summary"]["abstained_count"], 1)
        self.assertTrue(result["reconciliation"]["all_passed"])

    def test_crowd_near_cap_closing_boost_downgraded_and_not_top(self) -> None:
        policy = _write_policy(self.tmp, "crowd", total_slots=8, window_size=3, max_per_theme_in_window=1)
        result = self._pipeline(policy, "crowd.db").run_rerank(_crowd_payload())

        schedule = result["schedule"]
        items = schedule["ranked_items"]
        self.assertEqual(items[0]["exhibit_id"], "safe_leader_call")
        crowded = next(item for item in items if item["exhibit_id"] == "crowded_closing_digital")
        self.assertGreater(crowded["rank_position"], 1)
        self.assertAlmostEqual(crowded["crowd_occupancy_ratio"], 0.92, places=2)
        self.assertAlmostEqual(crowded["crowd_boost_factor"], 0.65, places=2)
        self.assertAlmostEqual(crowded["closing_boost_curve"], 0.28, places=6)
        self.assertGreater(crowded["closing_boost"], 0.0)
        self.assertLess(crowded["closing_boost"], crowded["closing_boost_curve"])
        self.assertIn("crowd_pressure_closing_boost_downgraded", crowded["boost_guard_reasons"])
        self.assertEqual(schedule["crowd_downgraded_ids"], ["crowded_closing_digital"])
        self.assertEqual(schedule["boost_suppressed_ids"], [])
        self.assertTrue(schedule["window_preserved"])
        self.assertTrue(result["reconciliation"]["all_passed"])

    def test_http_rerank_entry_returns_guard_audit(self) -> None:
        policy = _write_policy(
            self.tmp, "http_block",
            total_slots=3, window_size=3, max_per_theme_in_window=1,
            theme_weights={"calligraphy": 0.34, "bronze": 0.33, "ceramic": 0.33, "digital_art": 0.0},
        )
        server = create_server(
            host="127.0.0.1", port=0,
            db_path=self.tmp / "http.db",
            policy_config_path=policy,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/rerank",
                data=json.dumps(_quota_blocked_payload(), ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["reconciliation"]["all_passed"])
            self.assertEqual(body["schedule"]["blocked_cold_start_ids"], ["e_cold_digital_blocked"])
            self.assertEqual(body["schedule"]["cold_start_promoted_ids"], [])
            self.assertTrue(body["schedule"]["quota_guard"]["within_theme_quota"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_rerank_entry_applies_quota_guard(self) -> None:
        policy = _write_policy(
            self.tmp, "cli_block",
            total_slots=3, window_size=3, max_per_theme_in_window=1,
            theme_weights={"calligraphy": 0.34, "bronze": 0.33, "ceramic": 0.33, "digital_art": 0.0},
        )
        payload_path = self.tmp / "cli_payload.json"
        payload_path.write_text(json.dumps(_quota_blocked_payload(), ensure_ascii=False), encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main([
                "--policy-config", str(policy),
                "--db", str(self.tmp / "cli.db"),
                "rerank",
                "--input", str(payload_path),
            ])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["schedule"]["blocked_cold_start_ids"], ["e_cold_digital_blocked"])
        self.assertEqual(data["schedule"]["cold_start_promoted_ids"], [])
        self.assertTrue(data["reconciliation"]["all_passed"])


if __name__ == "__main__":
    unittest.main()
