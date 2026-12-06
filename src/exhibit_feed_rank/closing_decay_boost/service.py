"""Service facade for M5 closing_decay_boost."""

from __future__ import annotations

from typing import Mapping

from exhibit_feed_rank.theme_window_mixer.contracts import ThemeMixReport

from .contracts import ClosingScheduleResult, DecayCurveConfig
from .decay_curve import (
    ClosingDecayBoostEngine,
    compute_closing_urgency_boost,
    compute_cold_start_boost,
    compute_crowd_closing_factor,
)


class ClosingDecayBoostService:
    """Public service facade for closing countdown half-life boost and cold-start floor curves."""

    def __init__(self, config: DecayCurveConfig | None = None) -> None:
        self._config = config or DecayCurveConfig()
        self._engine = ClosingDecayBoostEngine(config=self._config)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, float | int]) -> "ClosingDecayBoostService":
        cfg = DecayCurveConfig(
            closing_half_life_days=float(raw.get("closing_half_life_days", 5.0)),
            closing_max_boost=float(raw.get("closing_max_boost", 0.28)),
            urgent_horizon_days=float(raw.get("urgent_horizon_days", 14.0)),
            cold_start_window_days=float(raw.get("cold_start_window_days", 7.0)),
            cold_start_impression_floor=int(raw.get("cold_start_impression_floor", 1500)),
            cold_start_max_boost=float(raw.get("cold_start_max_boost", 0.18)),
            min_cold_start_slots=int(raw.get("min_cold_start_slots", 1)),
            crowd_pressure_start_ratio=float(raw.get("crowd_pressure_start_ratio", 0.85)),
            crowd_boost_min_factor=float(raw.get("crowd_boost_min_factor", 0.25)),
            enforce_crowd_rank_leap_guard=bool(raw.get("enforce_crowd_rank_leap_guard", True)),
        )
        return cls(config=cfg)

    @property
    def config(self) -> DecayCurveConfig:
        return self._config

    def apply_temporal_boost(self, mix_report: ThemeMixReport) -> ClosingScheduleResult:
        return self._engine.apply(mix_report)

    def preview_closing_boost(self, days_to_close: float) -> float:
        return compute_closing_urgency_boost(days_to_close, self._config)

    def preview_cold_start_boost(self, days_since_open: float, daily_impressions: int) -> tuple[float, bool]:
        return compute_cold_start_boost(days_since_open, daily_impressions, self._config)

    def preview_crowd_closing_factor(self, hall_occupancy_ratio: float) -> tuple[float, bool]:
        return compute_crowd_closing_factor(hall_occupancy_ratio, self._config)
