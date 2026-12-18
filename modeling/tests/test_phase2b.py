"""Unit and anti-leakage verification tests for DS111 Phase 2B (B-2B-06)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from modeling.src.data import (
    EXPECTED_ANALYTICAL_SHA256,
    PHASE2B_FOLDS,
    build_target_samples,
    load_analytical_csv,
    sha256_file,
    split_fold_masks,
)
from modeling.src.features import (
    ALL_FEATURE_COLUMNS,
    add_causal_history_features,
    assert_no_forbidden_columns,
    build_base_features,
    count_independent_branches,
)


def resolve_train_csv_path() -> Path | None:
    """Resolve Phase 2A analytical.csv from HCM_TRAFFIC_TRAIN_CSV env var or standard local paths."""
    env_val = os.environ.get("HCM_TRAFFIC_TRAIN_CSV", "").strip()
    if env_val:
        candidate = Path(env_val)
        if not candidate.is_file():
            raise FileNotFoundError(
                f"HCM_TRAFFIC_TRAIN_CSV points to missing file: {candidate}"
            )
        actual_sha = sha256_file(candidate)
        if actual_sha != EXPECTED_ANALYTICAL_SHA256:
            raise ValueError(
                f"HCM_TRAFFIC_TRAIN_CSV SHA-256 mismatch: {actual_sha} != {EXPECTED_ANALYTICAL_SHA256}"
            )
        return candidate

    for fallback in (
        REPO_ROOT.parent / "hcm_traffic_test" / "phase2a" / "analytical.csv",
        REPO_ROOT / ".local" / "phase2a" / "analytical.csv",
    ):
        if fallback.is_file() and sha256_file(fallback) == EXPECTED_ANALYTICAL_SHA256:
            return fallback
    return None


TRAIN_CSV_PATH = resolve_train_csv_path()


def _make_synthetic_grid() -> pd.DataFrame:
    """Create a minimal 2-day x 2-route x 8-slot synthetic table for offline unit tests."""
    slots = ["16:00", "16:05", "16:10", "16:15", "16:20", "16:25", "16:30", "16:35"]
    records = []
    obs_i = 0
    for d, dt in [("2026-11-22", "weekend"), ("2026-11-24", "weekday")]:
        for r, sc, ln in [("R1__A_TO_B", 2, 1000.0), ("R2__A_TO_B", 4, 800.0)]:
            for idx, s in enumerate(slots):
                obs_i += 1
                # Make 2026-11-24 16:15 missing on R1 to test exact-timestamp lookup without row shift
                is_miss = d == "2026-11-24" and r == "R1__A_TO_B" and s == "16:15"
                ci_val = np.nan if is_miss else round(0.2 + 0.02 * idx + (0.05 if r == "R2__A_TO_B" else 0.0), 4)
                records.append(
                    {
                        "observation_id": f"obs_{obs_i}",
                        "local_date": d,
                        "time_slot": s,
                        "slot_minutes": 16 * 60 + 5 * idx,
                        "day_type": dt,
                        "segment_direction_id": r,
                        "road_type": "primary",
                        "segment_length_m": ln,
                        "lanes_mean": 2.0,
                        "junction_count": 10.0,
                        "signal_count": float(sc),
                        "ci": ci_val,
                        "current_speed_kmh": 20.0 if not is_miss else np.nan,
                        "precipitation_mm": 0.0,
                        "weather_code": 1.0,
                        "valid_ci": not is_miss,
                        "valid_speed": not is_miss,
                        "valid_weather": True,
                        "valid_all_metrics": not is_miss,
                        "is_missed_slot": False,
                        "is_partial_slot": False,
                        "is_domain_violation": False,
                    }
                )
    return pd.DataFrame(records)


class TestSyntheticBoundariesAndLeakage(unittest.TestCase):
    def test_missing_timestamp_exact_lookup_no_row_shift(self):
        raw = _make_synthetic_grid()
        samples, _ = build_target_samples(raw, horizon_minutes=15)
        feat = build_base_features(raw, samples, delay_minutes=5)

        # At 2026-11-24 R1 t=16:20 (d=5m): t-5m is 16:15 (missing!), t-10m is 16:10 (valid)
        row = feat[
            (feat["local_date"] == "2026-11-24")
            & (feat["segment_direction_id"] == "R1__A_TO_B")
            & (feat["time_slot"] == "16:20")
        ].iloc[0]

        self.assertTrue(pd.isna(row["ci_lag_1"]), "Exact lag t-5m (16:15) must remain NaN, never row-shifted")
        self.assertAlmostEqual(row["ci_lag_2"], 0.24, places=6)
        self.assertAlmostEqual(row["ci_last_avail"], 0.24, places=6)
        self.assertAlmostEqual(row["ci_obs_age_min"], 10.0, places=6)
        self.assertEqual(row["ind_missing_exact_has_older"], 1.0)
        self.assertEqual(row["ind_has_exact_lag"], 0.0)

    def test_no_overnight_or_missing_day_bridging(self):
        raw = _make_synthetic_grid()
        samples, _ = build_target_samples(raw, horizon_minutes=15)
        feat = build_base_features(raw, samples, delay_minutes=5)

        # 2026-11-24 R2 16:00 (target 16:15 valid) must NOT borrow 2026-11-22 16:35
        row = feat[
            (feat["local_date"] == "2026-11-24")
            & (feat["segment_direction_id"] == "R2__A_TO_B")
            & (feat["time_slot"] == "16:00")
        ].iloc[0]
        self.assertEqual(row["ind_session_start"], 1.0)
        self.assertTrue(pd.isna(row["ci_lag_1"]))
        self.assertTrue(pd.isna(row["ci_last_avail"]))
        self.assertTrue(pd.isna(row["cluster_ci_mean_avail"]))
        self.assertTrue(pd.isna(row["precip_avail_mm"]))

    def test_engineered_signal_density_and_forbidden_columns(self):
        raw = _make_synthetic_grid()
        samples, _ = build_target_samples(raw, horizon_minutes=15)
        feat = build_base_features(raw, samples, delay_minutes=5)
        # R2 has signal_count=4, length=800m -> 5.0 signals/km
        r2 = feat[feat["segment_direction_id"] == "R2__A_TO_B"].iloc[0]
        self.assertAlmostEqual(r2["signal_density_per_km"], 5.0, places=6)
        self.assertNotIn("signal_density_per_km", raw.columns)

        assert_no_forbidden_columns(ALL_FEATURE_COLUMNS)
        for bad_col in ["ci_raw", "valid_ci", "oneway", "road_closure", "target_valid_coverage", "model_ready"]:
            with self.assertRaises(AssertionError):
                assert_no_forbidden_columns(ALL_FEATURE_COLUMNS + [bad_col])

    def test_first_day_causal_history_has_no_prior_day(self):
        raw = _make_synthetic_grid()
        samples, _ = build_target_samples(raw, horizon_minutes=15)
        feat = build_base_features(raw, samples, delay_minutes=5)
        with_hist = add_causal_history_features(raw, feat)

        day1 = with_hist[with_hist["local_date"] == "2026-11-22"]
        day2 = with_hist[with_hist["local_date"] == "2026-11-24"]
        self.assertTrue(day1["hist_ci_route_slot_mean"].isna().all())
        self.assertTrue((day1["hist_has_prior_day"] == 0.0).all())
        self.assertTrue(day2["hist_ci_route_slot_mean"].notna().all())
        self.assertTrue((day2["hist_has_prior_day"] == 1.0).all())


@unittest.skipUnless(
    TRAIN_CSV_PATH is not None,
    "Set HCM_TRAFFIC_TRAIN_CSV to Phase 2A analytical.csv to run real-dataset tests",
)
class TestPhase2BRealDatasetInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert TRAIN_CSV_PATH is not None
        cls.raw_df = load_analytical_csv(TRAIN_CSV_PATH, verify_phase2a=True)
        cls.samples, cls.target_counts = build_target_samples(cls.raw_df, horizon_minutes=15)
        cls.feat_5 = build_base_features(cls.raw_df, cls.samples, delay_minutes=5)
        cls.feat_10 = build_base_features(cls.raw_df, cls.samples, delay_minutes=10)

    def test_session_boundaries_and_3_independent_branches(self):
        self.assertEqual(self.target_counts["initial_keys"], 6216)
        self.assertEqual(self.target_counts["candidate_keys"], 5712)
        self.assertEqual(self.target_counts["valid_target_samples"], 5501)
        self.assertEqual(self.samples["time_slot"].min(), "16:00")
        self.assertEqual(self.samples["time_slot"].max(), "18:45")
        self.assertFalse(self.samples["time_slot"].isin(["18:50", "18:55", "19:00"]).any())

        b5 = count_independent_branches(self.feat_5)
        self.assertEqual(b5["exact_lag_1"], 5106)
        self.assertEqual(b5["any_intraday_avail"], 5301)
        self.assertEqual(b5["all_3_exact_lags"], 4430)

        b10 = count_independent_branches(self.feat_10)
        self.assertEqual(b10["exact_lag_1"], 4937)
        self.assertEqual(b10["any_intraday_avail"], 5136)
        self.assertEqual(b10["all_3_exact_lags"], 4275)

    def test_missed_slot_2026_11_26_1600_handling(self):
        day26 = self.feat_5[self.feat_5["local_date"] == "2026-11-26"]
        self.assertEqual(len(day26), 396)
        # At t=16:05 on 2026-11-26, 16:00 was missed across all 12 routes -> ind_missing_early_session == 1
        slot_1605 = day26[day26["time_slot"] == "16:05"]
        self.assertTrue((slot_1605["ind_missing_early_session"] == 1.0).all())
        self.assertTrue(slot_1605["ci_last_avail"].isna().all())

    def test_folds_non_overlapping_and_exact_counts(self):
        expected_eval = {1: 1179, 2: 1175, 3: 794}
        total = 0
        for fold in PHASE2B_FOLDS:
            tr_m, ev_m = split_fold_masks(self.samples, fold)
            tr_days = set(self.samples.loc[tr_m, "local_date"])
            ev_days = set(self.samples.loc[ev_m, "local_date"])
            self.assertTrue(tr_days.isdisjoint(ev_days))
            self.assertLess(max(tr_days), min(ev_days))
            self.assertNotIn("2026-11-23", tr_days)
            self.assertNotIn("2026-11-23", ev_days)
            self.assertEqual(int(ev_m.sum()), expected_eval[fold.fold_id])
            total += int(ev_m.sum())
        self.assertEqual(total, 3148)

    def test_causal_perturbation_after_cutoff_keeps_features_identical(self):
        """Mutate ALL dynamic values strictly after t - d on target day & future days; X at t must not change."""
        target_day = "2026-11-27"
        origin_slot = "17:30"
        origin_min = 17 * 60 + 30
        fold = PHASE2B_FOLDS[0]  # train: 19-25/11, eval: 26-28/11

        for delay in (5, 10):
            cutoff_min = origin_min - delay
            perturbed = self.raw_df.copy()
            future_mask = (
                (perturbed["local_date"] > target_day)
                | (
                    (perturbed["local_date"] == target_day)
                    & (perturbed["slot_minutes"] > cutoff_min)
                )
            )
            perturbed.loc[future_mask, "ci"] = 0.9999
            perturbed.loc[future_mask, "current_speed_kmh"] = 1.1111
            perturbed.loc[future_mask, "precipitation_mm"] = 99.9
            perturbed.loc[future_mask, "weather_code"] = 95.0

            orig_feat = build_base_features(self.raw_df, self.samples, delay_minutes=delay)
            pert_feat = build_base_features(perturbed, self.samples, delay_minutes=delay)

            raw_tr_orig = self.raw_df[self.raw_df["local_date"] <= fold.train_end]
            raw_tr_pert = perturbed[perturbed["local_date"] <= fold.train_end]

            orig_slice = orig_feat[
                (orig_feat["local_date"] == target_day) & (orig_feat["time_slot"] == origin_slot)
            ].reset_index(drop=True)
            pert_slice = pert_feat[
                (pert_feat["local_date"] == target_day) & (pert_feat["time_slot"] == origin_slot)
            ].reset_index(drop=True)

            orig_full = add_causal_history_features(raw_tr_orig, orig_slice)[ALL_FEATURE_COLUMNS]
            pert_full = add_causal_history_features(raw_tr_pert, pert_slice)[ALL_FEATURE_COLUMNS]

            pd.testing.assert_frame_equal(
                orig_full,
                pert_full,
                check_exact=True,
                obj=f"Features at {target_day} {origin_slot} (delay={delay}m) leaked future data!",
            )


if __name__ == "__main__":
    unittest.main()
