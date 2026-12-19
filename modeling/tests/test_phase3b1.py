"""Phase 3B.1 verification tests: 26/11 latency fixture, fit independence, reproducibility, and ML_CSV_v1 contract."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from modeling.src.data import (
    PHASE2B_FOLDS,
    build_target_samples,
    load_analytical_csv,
    split_fold_masks,
)
from modeling.src.features import (
    ALL_FEATURE_COLUMNS,
    add_causal_history_features,
    build_base_features,
)
from modeling.src.models import build_ridge_pipeline, fit_hybrid_alpha
from modeling.src.phase3b1 import (
    HGB_GRID,
    RF_GRID,
    RIDGE_GRID,
    SEED,
    evaluate_single_model_across_folds,
    export_phase3b1_bundle,
    prepare_fold_frames,
    verify_ml_csv_v1_bundle,
)
from modeling.tests.test_phase2b import resolve_train_csv_path

TRAIN_CSV_PATH = resolve_train_csv_path()


def _make_26_11_latency_fixture(avail_1600_min: float = 16 * 60 + 6 + 3 / 60) -> pd.DataFrame:
    """
    Synthetic 12-route fixture per KIEM_THU.md:
    - Prior fit day 2026-11-25 (complete, arrived on time) to establish deterministic H.
    - Target day 2026-11-26: 16:00 has interim updated at avail_1600_min (default 16:06:03),
      decision at 16:05, target at 16:20 with 12 valid synthetic labels.
    """
    routes = [f"P_route_{i:02d}__A_TO_B" for i in range(12)]
    slots = ["16:00", "16:05", "16:10", "16:15", "16:20"]
    rows = []
    obs_id = 0
    for d, dt in [("2026-11-25", "weekday"), ("2026-11-26", "weekday")]:
        for r_idx, r in enumerate(routes):
            for s_idx, s in enumerate(slots):
                obs_id += 1
                sm = 16 * 60 + 5 * s_idx
                # Prior day arrives within 1 min; 2026-11-26 16:00 arrives at avail_1600_min
                if d == "2026-11-26" and s == "16:00":
                    av = avail_1600_min
                else:
                    av = float(sm) + 0.5
                ci_val = round(0.25 + 0.02 * r_idx + 0.01 * s_idx + (0.05 if d == "2026-11-26" else 0.0), 4)
                rows.append(
                    {
                        "observation_id": f"fix_{obs_id}",
                        "local_date": d,
                        "time_slot": s,
                        "slot_minutes": sm,
                        "available_at_min": av,
                        "day_type": dt,
                        "segment_direction_id": r,
                        "road_type": "primary",
                        "segment_length_m": 1000.0,
                        "lanes_mean": 2.0,
                        "junction_count": 15.0,
                        "signal_count": 2.0,
                        "ci": ci_val,
                        "current_speed_kmh": 18.0,
                        "precipitation_mm": 0.4,
                        "weather_code": 51.0,
                        "valid_ci": True,
                        "valid_speed": True,
                        "valid_weather": True,
                        "valid_all_metrics": True,
                        "is_missed_slot": False,
                        "is_partial_slot": False,
                        "is_domain_violation": False,
                    }
                )
    return pd.DataFrame(rows)


class TestLatencyFixture26Nov(unittest.TestCase):
    def test_26_11_arrival_160603_hidden_at_1605_and_distinct_from_t10(self):
        raw = _make_26_11_latency_fixture(avail_1600_min=16 * 60 + 6 + 3 / 60)  # 16:06:03
        samples, _ = build_target_samples(raw, horizon_minutes=15)

        # 1. Fixed cutoff t-5 (ignoring arrival time): 16:00 IS visible at 16:05
        feat_fixed = build_base_features(raw, samples, delay_minutes=5, available_at_col=None)
        f_1605_fixed = feat_fixed[
            (feat_fixed["local_date"] == "2026-11-26") & (feat_fixed["time_slot"] == "16:05")
        ]
        self.assertEqual(len(f_1605_fixed), 12)
        self.assertTrue(f_1605_fixed["ci_lag_1"].notna().all())

        # 2. Arrival-time availability at 16:05 (16:06:03 > 16:05): 16:00 MUST be unobserved
        feat_avail = build_base_features(
            raw, samples, delay_minutes=5, available_at_col="available_at_min"
        )
        f_1605_avail = feat_avail[
            (feat_avail["local_date"] == "2026-11-26") & (feat_avail["time_slot"] == "16:05")
        ].reset_index(drop=True)
        self.assertEqual(len(f_1605_avail), 12)
        self.assertTrue(f_1605_avail["ci_lag_1"].isna().all())
        self.assertTrue(f_1605_avail["ci_last_avail"].isna().all())
        self.assertTrue(f_1605_avail["cluster_ci_mean_avail"].isna().all())
        self.assertTrue(f_1605_avail["precip_avail_mm"].isna().all())
        self.assertTrue((f_1605_avail["ind_missing_early_session"] == 1.0).all())

        # 3. Contrast with t-10 at 16:05 (cutoff 15:55 < 16:00): session_start, no overnight bridge
        feat_t10 = build_base_features(
            raw, samples, delay_minutes=10, available_at_col="available_at_min"
        )
        f_1605_t10 = feat_t10[
            (feat_t10["local_date"] == "2026-11-26") & (feat_t10["time_slot"] == "16:05")
        ]
        self.assertEqual(len(f_1605_t10), 12)
        self.assertTrue((f_1605_t10["ind_session_start"] == 1.0).all())
        self.assertTrue(f_1605_t10["ci_last_avail"].isna().all())

        # 4. With deterministic H from prior day 2026-11-25: B1_raw skips 12, B1_fallback & B3 use H
        raw_prior = raw[raw["local_date"] == "2026-11-25"]
        ev_df = add_causal_history_features(raw_prior, f_1605_avail)
        self.assertTrue(ev_df["hist_ci_route_slot_mean"].notna().all())
        p_ev = ev_df["ci_last_avail"].to_numpy()
        h_ev = ev_df["hist_ci_route_slot_mean"].to_numpy()
        self.assertTrue(np.isnan(p_ev).all())  # B1_raw produces 0/12 predictions
        b1_fb = np.where(np.isnan(p_ev), h_ev, p_ev)
        b3 = np.where(np.isnan(p_ev), h_ev, 0.65 * p_ev + 0.35 * h_ev)
        np.testing.assert_allclose(b1_fb, h_ev)
        np.testing.assert_allclose(b3, h_ev)

        # 5. Mutating late-arriving 16:00 content AND mutating target Y (16:20) leaves X unchanged
        mut = raw.copy()
        mut.loc[(mut["local_date"] == "2026-11-26") & (mut["time_slot"] == "16:00"), "ci"] = 0.999
        mut.loc[(mut["local_date"] == "2026-11-26") & (mut["time_slot"] == "16:00"), "precipitation_mm"] = 50.0
        mut.loc[(mut["local_date"] == "2026-11-26") & (mut["time_slot"] == "16:20"), "ci"] = 0.111
        mut_samples, _ = build_target_samples(mut, horizon_minutes=15)
        mut_feat = build_base_features(
            mut, mut_samples, delay_minutes=5, available_at_col="available_at_min"
        )
        mut_1605 = add_causal_history_features(
            mut[mut["local_date"] == "2026-11-25"],
            mut_feat[
                (mut_feat["local_date"] == "2026-11-26") & (mut_feat["time_slot"] == "16:05")
            ].reset_index(drop=True),
        )
        pd.testing.assert_frame_equal(
            ev_df[ALL_FEATURE_COLUMNS], mut_1605[ALL_FEATURE_COLUMNS], check_exact=True
        )

    def test_boundary_available_exact_t_vs_after_t(self):
        # Exact t = 16:05:00 -> available
        raw_exact = _make_26_11_latency_fixture(avail_1600_min=16 * 60 + 5.0)
        s_ex, _ = build_target_samples(raw_exact, horizon_minutes=15)
        f_ex = build_base_features(raw_exact, s_ex, delay_minutes=5, available_at_col="available_at_min")
        sub_ex = f_ex[(f_ex["local_date"] == "2026-11-26") & (f_ex["time_slot"] == "16:05")]
        self.assertTrue(sub_ex["ci_lag_1"].notna().all())

        # 1 second after t = 16:05:01 -> unavailable
        raw_after = _make_26_11_latency_fixture(avail_1600_min=16 * 60 + 5.0 + 1 / 60)
        s_af, _ = build_target_samples(raw_after, horizon_minutes=15)
        f_af = build_base_features(raw_after, s_af, delay_minutes=5, available_at_col="available_at_min")
        sub_af = f_af[(f_af["local_date"] == "2026-11-26") & (f_af["time_slot"] == "16:05")]
        self.assertTrue(sub_af["ci_lag_1"].isna().all())


@unittest.skipUnless(
    TRAIN_CSV_PATH is not None,
    "Set HCM_TRAFFIC_TRAIN_CSV to Phase 2A analytical.csv to run real-dataset tests",
)
class TestPhase3B1FitIndependenceAndContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert TRAIN_CSV_PATH is not None
        cls.raw_df = load_analytical_csv(TRAIN_CSV_PATH, verify_phase2a=True)
        cls.samples, _ = build_target_samples(cls.raw_df, horizon_minutes=15)
        cls.feat_5 = build_base_features(cls.raw_df, cls.samples, delay_minutes=5)
        cls.feat_10 = build_base_features(cls.raw_df, cls.samples, delay_minutes=10)
        cls.frames_5 = prepare_fold_frames(cls.raw_df, cls.feat_5, PHASE2B_FOLDS)
        cls.frames_10 = prepare_fold_frames(cls.raw_df, cls.feat_10, PHASE2B_FOLDS)

    def test_late_fit_day_mutation_does_not_affect_early_day_history(self):
        fold1 = PHASE2B_FOLDS[0]
        raw_tr = self.raw_df[self.raw_df["local_date"] <= fold1.train_end].copy()
        tr_m, _ = split_fold_masks(self.feat_5, fold1)
        tr_samples = self.feat_5[tr_m].reset_index(drop=True)

        h_orig = add_causal_history_features(raw_tr, tr_samples)

        raw_tr_mut = raw_tr.copy()
        raw_tr_mut.loc[raw_tr_mut["local_date"] == "2026-11-25", "ci"] = 0.9999
        h_mut = add_causal_history_features(raw_tr_mut, tr_samples)

        early_mask = h_orig["local_date"] < "2026-11-25"
        pd.testing.assert_series_equal(
            h_orig.loc[early_mask, "hist_ci_route_slot_mean"],
            h_mut.loc[early_mask, "hist_ci_route_slot_mean"],
            check_exact=True,
        )

    def test_eval_day_mutation_does_not_affect_fitted_params_or_alpha(self):
        fold1 = PHASE2B_FOLDS[0]
        _, tr1, _ = self.frames_5[0]
        alpha_orig = fit_hybrid_alpha(tr1)
        ridge_orig = build_ridge_pipeline(alpha=10.0)
        ridge_orig.fit(tr1[ALL_FEATURE_COLUMNS], tr1["target_ci"].to_numpy())

        # Corrupt ALL eval days in raw_df
        raw_mut = self.raw_df.copy()
        raw_mut.loc[raw_mut["local_date"] >= fold1.eval_start, "ci"] = 0.01
        raw_mut.loc[raw_mut["local_date"] >= fold1.eval_start, "precipitation_mm"] = 88.8
        s_mut, _ = build_target_samples(raw_mut, horizon_minutes=15)
        f_mut = build_base_features(raw_mut, s_mut, delay_minutes=5)
        frames_mut = prepare_fold_frames(raw_mut, f_mut, (fold1,))
        _, tr1_mut, _ = frames_mut[0]

        alpha_mut = fit_hybrid_alpha(tr1_mut)
        ridge_mut = build_ridge_pipeline(alpha=10.0)
        ridge_mut.fit(tr1_mut[ALL_FEATURE_COLUMNS], tr1_mut["target_ci"].to_numpy())

        self.assertEqual(alpha_orig, alpha_mut)
        np.testing.assert_allclose(
            ridge_orig.named_steps["ridge"].coef_,
            ridge_mut.named_steps["ridge"].coef_,
            atol=1e-12,
        )

    def test_b1_raw_exact_counts_and_deterministic_repeat(self):
        b1_5 = evaluate_single_model_across_folds("B1_raw", "b1_raw", "t_minus_5", self.frames_5)
        b1_10 = evaluate_single_model_across_folds("B1_raw", "b1_raw", "t_minus_10", self.frames_10)
        self.assertEqual(b1_5["summary"]["n"], 3032)
        self.assertEqual(b1_10["summary"]["n"], 2939)

        # Deterministic repeat for HGB (seed=42, early_stopping=False)
        spec = HGB_GRID[0]
        r1 = evaluate_single_model_across_folds(
            "HGB_selected", spec.config_id, "t_minus_5", self.frames_5, spec=spec, seed=SEED
        )
        r2 = evaluate_single_model_across_folds(
            "HGB_selected", spec.config_id, "t_minus_5", self.frames_5, spec=spec, seed=SEED
        )
        self.assertEqual(r1["du_doan_rows"], r2["du_doan_rows"])

    def test_ml_csv_v1_bundle_export_and_self_verification(self):
        chi_so, du_doan, b1_rows, so_sanh = [], [], [], []
        for sc, frames in (("t_minus_5", self.frames_5), ("t_minus_10", self.frames_10)):
            for m, cfg, sp in (
                ("B1_raw", "b1_raw", None),
                ("B1_fallback", "b1_fallback", None),
                ("B2_hist_mean", "b2_hist_mean", None),
                ("B3_hybrid", "b3_hybrid", None),
                ("Ridge_ref", "ridge_ref_a1", RIDGE_GRID[4]),
                ("Ridge_selected", RIDGE_GRID[3].config_id, RIDGE_GRID[3]),
                ("RF_selected", RF_GRID[0].config_id, RF_GRID[0]),
                ("HGB_selected", HGB_GRID[0].config_id, HGB_GRID[0]),
            ):
                res = evaluate_single_model_across_folds(
                    m, cfg, sc, frames, spec=sp, seed=SEED, commit="test_sha"
                )
                chi_so.extend(res["chi_so_rows"])
                so_sanh.extend(res["so_sanh_rows"])
                if m == "B1_raw":
                    b1_rows.extend(res["du_doan_rows"])
                else:
                    du_doan.extend(res["du_doan_rows"])

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            export_phase3b1_bundle(
                out_dir,
                chi_so_rows=chi_so,
                du_doan_rows=du_doan,
                b1_raw_rows=b1_rows,
                so_sanh_rows=so_sanh,
                commit="test_sha",
            )
            check = verify_ml_csv_v1_bundle(out_dir, self.raw_df, tol=1e-12)
            self.assertEqual(check["status"], "OK")
            self.assertEqual(check["chi_so_rows"], 8 * 2 * 4 * 3)
            self.assertEqual(check["du_doan_rows"], 7 * 2 * 3148)
            self.assertLess(check["max_recompute_diff"], 1e-12)

            # Verify standardized is_fallback semantics:
            # Only B1_fallback & B3_hybrid switch to fallback predictor (116 at t-5, 209 at t-10).
            # Ridge_ref, Ridge_selected, RF_selected, HGB_selected, B2_hist_mean have 0 fallbacks.
            fb_counts: dict[tuple[str, str], int] = {}
            for row in du_doan:
                k = (row["mo_hinh"], row["scenario"])
                fb_counts[k] = fb_counts.get(k, 0) + int(row["is_fallback"])
            for m in ("B1_fallback", "B3_hybrid"):
                self.assertEqual(fb_counts[(m, "t_minus_5")], 116)
                self.assertEqual(fb_counts[(m, "t_minus_10")], 209)
            for m in ("B2_hist_mean", "Ridge_ref", "Ridge_selected", "RF_selected", "HGB_selected"):
                self.assertEqual(fb_counts[(m, "t_minus_5")], 0)
                self.assertEqual(fb_counts[(m, "t_minus_10")], 0)


if __name__ == "__main__":
    unittest.main()
