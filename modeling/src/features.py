"""Leakage-free feature engineering (B-2B-03) and independent 3-branch sample counting."""

from __future__ import annotations

import numpy as np
import pandas as pd

from .data import (
    HORIZON_MINUTES,
    SESSION_START_MINUTES,
    SLOT_STEP_MINUTES,
    shift_slot,
)

FORBIDDEN_EXACT_COLUMNS: frozenset[str] = frozenset(
    {
        "ci",
        "target_ci",
        "ci_raw",
        "oneway",
        "road_closure",
        "freeflow_speed_kmh",
        "paired_speed_coverage",
        "signal_reason_codes",
        "ci_ready",
        "model_ready",
        "needs_review",
        "ci_status",
        "model_status",
        "technical_status",
        "closure_status",
        "quality_reason_codes",
        "ci_policy_resolution_used",
        "weather_gap_s",
        "weather_grid_distance_m",
        "observation_id",
        "target_observation_id",
        "processing_run_id",
        "source_snapshot_id",
        "study_id",
        "valid_speed",
        "valid_ci",
        "valid_weather",
        "valid_all_metrics",
        "is_missed_slot",
        "is_partial_slot",
        "is_domain_violation",
        "target_valid_ci",
    }
)

NUMERIC_FEATURE_COLUMNS: list[str] = [
    # Calendar (continuous)
    "minutes_since_1600",
    "target_minutes_since_1600",
    "time_sin",
    "time_cos",
    "is_weekend",
    # Static + engineered static (signal_density_per_km computed from signal_count & segment_length_m)
    "segment_length_m",
    "lanes_mean",
    "junction_count",
    "signal_count",
    "signal_density_per_km",
    # Intraday CI lags & rolling (strictly <= t - delay_min)
    "ci_lag_1",
    "ci_lag_2",
    "ci_lag_3",
    "ci_last_avail",
    "ci_obs_age_min",
    "ci_roll_mean_15m",
    "ci_roll_std_15m",
    "ci_delta_10m",
    # 4-state intraday availability indicators + 3-lag indicator
    "ind_session_start",
    "ind_missing_early_session",
    "ind_missing_exact_has_older",
    "ind_has_exact_lag",
    "ind_has_all_3_lags",
    # Spatial context (other 11 routes at exact t - delay_min)
    "cluster_ci_mean_avail",
    "route_vs_cluster_diff",
    # Weather at exact t - delay_min (no summing repeated 900s windows)
    "precip_avail_mm",
    "is_raining_avail",
    # Strictly causal past-day history (< local_date within train fold)
    "hist_ci_route_slot_mean",
    "hist_has_prior_day",
]

CATEGORICAL_FEATURE_COLUMNS: list[str] = [
    "segment_direction_id",
    "road_type",
    "weather_group_avail",
]

ALL_FEATURE_COLUMNS: list[str] = NUMERIC_FEATURE_COLUMNS + CATEGORICAL_FEATURE_COLUMNS


def assert_no_forbidden_columns(columns: list[str] | pd.Index) -> None:
    col_set = set(columns)
    leaked = col_set & FORBIDDEN_EXACT_COLUMNS
    coverage_leaked = {c for c in col_set if c.endswith("_coverage")}
    bad = leaked | coverage_leaked
    if bad:
        raise AssertionError(f"Forbidden/leakage columns detected in X: {sorted(bad)}")


def _map_weather_group(code: float) -> str:
    if pd.isna(code):
        return "missing"
    c = int(code)
    if c in (0, 1, 2, 3):
        return "clear_cloudy"
    if c in (51, 53, 55):
        return "drizzle"
    if c in (80, 81, 95):
        return "rain_storm"
    return "other"


def build_base_features(
    raw_df: pd.DataFrame,
    samples: pd.DataFrame,
    *,
    delay_minutes: int = 5,
    horizon_minutes: int = HORIZON_MINUTES,
    available_at_col: str | None = None,
) -> pd.DataFrame:
    """
    Build all non-fold-dependent features strictly using raw_df observations at <= t - delay_minutes.
    If available_at_col (float minutes-from-midnight, e.g. 16*60 + 6 + 3/60 for 16:06:03) is provided,
    an observation is only visible at decision time t if BOTH obs_slot <= t - delay_minutes AND
    obs_available_at <= t_minutes.
    Every lag is looked up by exact (local_date, segment_direction_id, timestamp) on the full grid.
    Never mutates raw_df; computes signal_density_per_km as an engineered static feature.
    """
    if delay_minutes not in (5, 10):
        raise ValueError(f"Unsupported delay_minutes={delay_minutes}; expected 5 or 10")

    out = samples[
        [
            "observation_id",
            "target_observation_id",
            "local_date",
            "time_slot",
            "target_slot",
            "slot_minutes",
            "day_type",
            "segment_direction_id",
            "road_type",
            "segment_length_m",
            "lanes_mean",
            "junction_count",
            "signal_count",
            "target_ci",
        ]
    ].copy()

    # Calendar (continuous encoding)
    out["minutes_since_1600"] = (out["slot_minutes"] - SESSION_START_MINUTES).astype(float)
    target_min = out["slot_minutes"] + horizon_minutes
    out["target_minutes_since_1600"] = (target_min - SESSION_START_MINUTES).astype(float)
    angle = 2.0 * np.pi * target_min.astype(float) / 1440.0
    out["time_sin"] = np.sin(angle)
    out["time_cos"] = np.cos(angle)
    out["is_weekend"] = (out["day_type"] == "weekend").astype(float)

    # Engineered static feature (not in analytical.csv; does not modify source dataset)
    out["signal_density_per_km"] = 1000.0 * out["signal_count"] / out["segment_length_m"]

    # Build fast exact lookup dicts from raw_df (full grid, only valid measurements)
    # Values store (measurement, avail_min) where avail_min is -inf when available_at_col is None
    use_avail = available_at_col is not None and available_at_col in raw_df.columns
    valid_ci_map: dict[tuple[str, str, str], tuple[float, float]] = {}
    valid_weather_map: dict[tuple[str, str, str], tuple[float, float, float]] = {}
    # Per (date, route) sorted list of (slot_minutes, ci, avail_min) with valid_ci == True
    route_day_ci: dict[tuple[str, str], list[tuple[int, float, float]]] = {}
    # Per (date, time_slot) dict of route -> (ci, avail_min) with valid_ci == True
    slot_day_ci: dict[tuple[str, str], dict[str, tuple[float, float]]] = {}

    for row in raw_df.itertuples(index=False):
        d = row.local_date
        r = row.segment_direction_id
        s = row.time_slot
        sm = int(row.slot_minutes)
        av = float(getattr(row, available_at_col)) if use_avail else -np.inf
        if np.isnan(av):
            av = np.inf
        if bool(row.valid_ci) and pd.notna(row.ci):
            ci_val = float(row.ci)
            valid_ci_map[(d, r, s)] = (ci_val, av)
            route_day_ci.setdefault((d, r), []).append((sm, ci_val, av))
            slot_day_ci.setdefault((d, s), {})[r] = (ci_val, av)
        if bool(row.valid_weather) and pd.notna(row.precipitation_mm) and pd.notna(row.weather_code):
            valid_weather_map[(d, r, s)] = (float(row.precipitation_mm), float(row.weather_code), av)

    # Ensure sorted by slot_minutes
    for k in route_day_ci:
        route_day_ci[k].sort(key=lambda x: x[0])

    n = len(out)
    ci_lag_1 = np.full(n, np.nan)
    ci_lag_2 = np.full(n, np.nan)
    ci_lag_3 = np.full(n, np.nan)
    ci_last_avail = np.full(n, np.nan)
    ci_obs_age_min = np.full(n, np.nan)
    ci_roll_mean_15m = np.full(n, np.nan)
    ci_roll_std_15m = np.full(n, np.nan)
    ci_delta_10m = np.full(n, np.nan)

    ind_session_start = np.zeros(n, dtype=float)
    ind_missing_early_session = np.zeros(n, dtype=float)
    ind_missing_exact_has_older = np.zeros(n, dtype=float)
    ind_has_exact_lag = np.zeros(n, dtype=float)
    ind_has_all_3_lags = np.zeros(n, dtype=float)

    cluster_ci_mean_avail = np.full(n, np.nan)
    route_vs_cluster_diff = np.full(n, np.nan)

    precip_avail_mm = np.full(n, np.nan)
    is_raining_avail = np.full(n, np.nan)
    weather_group_avail: list[str] = ["missing"] * n

    def _lookup_ci(d_: str, r_: str, slot_: str | None, t_dec: float) -> float:
        if slot_ is None:
            return np.nan
        rec = valid_ci_map.get((d_, r_, slot_))
        if rec is None or rec[1] > t_dec:
            return np.nan
        return rec[0]

    for idx, row in enumerate(out.itertuples(index=False)):
        d = row.local_date
        r = row.segment_direction_id
        s = row.time_slot
        t_min = int(row.slot_minutes)
        t_dec = float(t_min)
        cutoff_min = t_min - delay_minutes

        # Exact timestamp lags: t-d, t-d-5, t-d-10
        s1 = shift_slot(s, -delay_minutes)
        s2 = shift_slot(s, -(delay_minutes + SLOT_STEP_MINUTES))
        s3 = shift_slot(s, -(delay_minutes + 2 * SLOT_STEP_MINUTES))

        v1 = _lookup_ci(d, r, s1, t_dec)
        v2 = _lookup_ci(d, r, s2, t_dec)
        v3 = _lookup_ci(d, r, s3, t_dec)

        ci_lag_1[idx] = v1
        ci_lag_2[idx] = v2
        ci_lag_3[idx] = v3

        valid_window = [v for v in (v1, v2, v3) if not np.isnan(v)]
        if valid_window:
            ci_roll_mean_15m[idx] = float(np.mean(valid_window))
        if len(valid_window) >= 2:
            ci_roll_std_15m[idx] = float(np.std(valid_window, ddof=1))
        if not np.isnan(v1) and not np.isnan(v3):
            ci_delta_10m[idx] = v1 - v3
        if len(valid_window) == 3:
            ind_has_all_3_lags[idx] = 1.0

        # Most recent available intraday CI <= t - delay_minutes (and available_at <= t)
        last_ci = np.nan
        last_age = np.nan
        if cutoff_min >= SESSION_START_MINUTES:
            for obs_min, obs_ci, obs_av in reversed(route_day_ci.get((d, r), [])):
                if obs_min <= cutoff_min and obs_av <= t_dec:
                    last_ci = obs_ci
                    last_age = float(t_min - obs_min)
                    break

        ci_last_avail[idx] = last_ci
        ci_obs_age_min[idx] = last_age

        # 4 mutually exclusive availability regime indicators (B-2B-03)
        if cutoff_min < SESSION_START_MINUTES:
            ind_session_start[idx] = 1.0
        elif np.isnan(last_ci):
            ind_missing_early_session[idx] = 1.0
        elif np.isnan(v1):
            ind_missing_exact_has_older[idx] = 1.0
        else:
            ind_has_exact_lag[idx] = 1.0

        # Spatial context: other 11 routes at exact t - delay_minutes (and available_at <= t)
        if s1 is not None:
            others = [
                val
                for other_r, (val, av) in slot_day_ci.get((d, s1), {}).items()
                if other_r != r and av <= t_dec
            ]
            if others:
                c_mean = float(np.mean(others))
                cluster_ci_mean_avail[idx] = c_mean
                if not np.isnan(last_ci):
                    route_vs_cluster_diff[idx] = last_ci - c_mean

        # Weather at exact t - delay_minutes (no summing repeated 900s windows)
        if s1 is not None and (d, r, s1) in valid_weather_map:
            p_val, w_code, w_av = valid_weather_map[(d, r, s1)]
            if w_av <= t_dec:
                precip_avail_mm[idx] = p_val
                is_raining_avail[idx] = 1.0 if p_val > 0.0 else 0.0
                weather_group_avail[idx] = _map_weather_group(w_code)

    out["ci_lag_1"] = ci_lag_1
    out["ci_lag_2"] = ci_lag_2
    out["ci_lag_3"] = ci_lag_3
    out["ci_last_avail"] = ci_last_avail
    out["ci_obs_age_min"] = ci_obs_age_min
    out["ci_roll_mean_15m"] = ci_roll_mean_15m
    out["ci_roll_std_15m"] = ci_roll_std_15m
    out["ci_delta_10m"] = ci_delta_10m

    out["ind_session_start"] = ind_session_start
    out["ind_missing_early_session"] = ind_missing_early_session
    out["ind_missing_exact_has_older"] = ind_missing_exact_has_older
    out["ind_has_exact_lag"] = ind_has_exact_lag
    out["ind_has_all_3_lags"] = ind_has_all_3_lags

    out["cluster_ci_mean_avail"] = cluster_ci_mean_avail
    out["route_vs_cluster_diff"] = route_vs_cluster_diff

    out["precip_avail_mm"] = precip_avail_mm
    out["is_raining_avail"] = is_raining_avail
    out["weather_group_avail"] = weather_group_avail

    # Sanity check: 4 regime flags are mutually exclusive and exhaustive
    regime_sum = (
        out["ind_session_start"]
        + out["ind_missing_early_session"]
        + out["ind_missing_exact_has_older"]
        + out["ind_has_exact_lag"]
    )
    assert np.all(regime_sum == 1.0), "4-state availability indicators must sum to 1"

    return out


def count_independent_branches(featured_df: pd.DataFrame) -> dict[str, int]:
    """
    Count the 3 independent (non-sequential) branches on valid target samples (B-2B-02):
    - exact_lag_1: valid CI at exact t - d
    - any_intraday_avail: valid CI at any slot in [16:00, t - d] same day
    - all_3_exact_lags: valid CI at all 3 exact lags (t-d, t-d-5, t-d-10)
    """
    return {
        "valid_targets": int(len(featured_df)),
        "exact_lag_1": int(featured_df["ci_lag_1"].notna().sum()),
        "any_intraday_avail": int(featured_df["ci_last_avail"].notna().sum()),
        "all_3_exact_lags": int((featured_df["ind_has_all_3_lags"] == 1.0).sum()),
        "session_start_no_history": int((featured_df["ind_session_start"] == 1.0).sum()),
        "missing_early_session": int((featured_df["ind_missing_early_session"] == 1.0).sum()),
        "missing_exact_has_older": int((featured_df["ind_missing_exact_has_older"] == 1.0).sum()),
        "weather_avail": int(featured_df["precip_avail_mm"].notna().sum()),
    }


def add_causal_history_features(
    raw_train_fold: pd.DataFrame,
    target_df: pd.DataFrame,
) -> pd.DataFrame:
    """
    Compute strictly causal historical mean CI for each row in target_df using ONLY
    raw_train_fold rows with local_date < row.local_date and valid_ci == True.

    Hierarchical fallback (all strictly < local_date within raw_train_fold):
      (route, target_slot, day_type) -> (route, target_slot) -> (route, day_type) -> (route) -> global_past_mean
    If no prior day exists in raw_train_fold (e.g., first day 2026-11-19), sets
    hist_ci_route_slot_mean = NaN and hist_has_prior_day = 0.0 (B-2B-03).
    """
    out = target_df.copy()
    valid_hist = raw_train_fold[raw_train_fold["valid_ci"] & raw_train_fold["ci"].notna()][
        ["local_date", "segment_direction_id", "time_slot", "day_type", "ci"]
    ].copy()

    hist_vals = np.full(len(out), np.nan)
    has_prior = np.zeros(len(out), dtype=float)

    # Group by unique target date so we compute lookup tables once per unique date
    unique_dates = sorted(out["local_date"].unique())
    date_to_indices = out.groupby("local_date").indices

    for d in unique_dates:
        idxs = date_to_indices[d]
        past = valid_hist[valid_hist["local_date"] < d]
        if past.empty:
            continue

        global_mean = float(past["ci"].mean())
        m_r_s_dt = past.groupby(["segment_direction_id", "time_slot", "day_type"])["ci"].mean().to_dict()
        m_r_s = past.groupby(["segment_direction_id", "time_slot"])["ci"].mean().to_dict()
        m_r_dt = past.groupby(["segment_direction_id", "day_type"])["ci"].mean().to_dict()
        m_r = past.groupby("segment_direction_id")["ci"].mean().to_dict()

        for pos in idxs:
            r = out.iat[pos, out.columns.get_loc("segment_direction_id")]
            ts = out.iat[pos, out.columns.get_loc("target_slot")]
            dt = out.iat[pos, out.columns.get_loc("day_type")]

            val = m_r_s_dt.get((r, ts, dt))
            if val is None:
                val = m_r_s.get((r, ts))
            if val is None:
                val = m_r_dt.get((r, dt))
            if val is None:
                val = m_r.get(r)
            if val is None:
                val = global_mean

            hist_vals[pos] = float(val)
            has_prior[pos] = 1.0

    out["hist_ci_route_slot_mean"] = hist_vals
    out["hist_has_prior_day"] = has_prior
    return out
