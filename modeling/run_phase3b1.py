"""CLI entrypoint for DS111 Phase 3B.1: grid selection on t-5, sensitivity on t-10, and ML_CSV_v1 export."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from modeling.src.data import (
    EXPECTED_ANALYTICAL_SHA256,
    PHASE2B_FOLDS,
    build_target_samples,
    load_analytical_csv,
)
from modeling.src.features import build_base_features, count_independent_branches
from modeling.src.phase3b1 import (
    HGB_GRID,
    RF_GRID,
    RIDGE_GRID,
    SEED,
    GridSpec,
    compute_oof_key_hash,
    evaluate_single_model_across_folds,
    export_phase3b1_bundle,
    prepare_fold_frames,
    select_best_in_family,
    verify_ml_csv_v1_bundle,
)


def _git_head_sha() -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return out.strip()
    except Exception:
        return "UNKNOWN"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run DS111 Phase 3B.1 CV selection, sensitivity t-10, and ML_CSV_v1 export."
    )
    parser.add_argument(
        "--data-path",
        type=Path,
        default=Path(os.environ["HCM_TRAFFIC_TRAIN_CSV"])
        if os.environ.get("HCM_TRAFFIC_TRAIN_CSV")
        else None,
        help="Path to Phase 2A analytical.csv (or set HCM_TRAFFIC_TRAIN_CSV)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Output directory OUTSIDE Git for chi_so.csv, du_doan.csv, manifest.json, du_doan_b1_raw.csv, SO_SANH.csv",
    )
    parser.add_argument(
        "--commit",
        type=str,
        default=None,
        help="Commit SHA recorded in manifest.json and SO_SANH.csv (defaults to git rev-parse HEAD)",
    )
    args = parser.parse_args(argv)
    if args.data_path is None:
        parser.error("Provide --data-path or set HCM_TRAFFIC_TRAIN_CSV")

    commit_sha = args.commit or _git_head_sha()
    raw_df = load_analytical_csv(args.data_path, verify_phase2a=True)
    samples, target_counts = build_target_samples(raw_df, horizon_minutes=15)

    print(
        f"[Phase 3B.1] Train verified (SHA-256={EXPECTED_ANALYTICAL_SHA256[:16]}...) | "
        f"targets={target_counts['valid_target_samples']}/{target_counts['candidate_keys']} | commit={commit_sha}"
    )

    feat_t5 = build_base_features(raw_df, samples, delay_minutes=5)
    feat_t10 = build_base_features(raw_df, samples, delay_minutes=10)
    b5 = count_independent_branches(feat_t5)
    b10 = count_independent_branches(feat_t10)
    print(f"[t_minus_5 branches]  exact={b5['exact_lag_1']}, any_P={b5['any_intraday_avail']}, all_3={b5['all_3_exact_lags']}")
    print(f"[t_minus_10 branches] exact={b10['exact_lag_1']}, any_P={b10['any_intraday_avail']}, all_3={b10['all_3_exact_lags']}")

    frames_by_scenario = {
        "t_minus_5": prepare_fold_frames(raw_df, feat_t5, PHASE2B_FOLDS),
        "t_minus_10": prepare_fold_frames(raw_df, feat_t10, PHASE2B_FOLDS),
    }

    # 1. Select best config per ML family on t_minus_5 ONLY
    ridge_best_spec, ridge_t5_res, ridge_grid_log = select_best_in_family(
        "Ridge_selected", RIDGE_GRID, frames_by_scenario["t_minus_5"], seed=SEED, commit=commit_sha
    )
    rf_best_spec, rf_t5_res, rf_grid_log = select_best_in_family(
        "RF_selected", RF_GRID, frames_by_scenario["t_minus_5"], seed=SEED, commit=commit_sha
    )
    hgb_best_spec, hgb_t5_res, hgb_grid_log = select_best_in_family(
        "HGB_selected", HGB_GRID, frames_by_scenario["t_minus_5"], seed=SEED, commit=commit_sha
    )

    print("\n=== GRID SELECTION ON t_minus_5 (unrounded MAE_oof -> RMSE_oof -> simplicity_rank) ===")
    for name, log, best in (
        ("Ridge", ridge_grid_log, ridge_best_spec),
        ("RandomForest", rf_grid_log, rf_best_spec),
        ("HistGradientBoosting", hgb_grid_log, hgb_best_spec),
    ):
        print(f"\n[{name}] Selected: {best.config_id} ({best.params})")
        for row in log:
            mark = " <-- SELECTED" if row["config_id"] == best.config_id else ""
            print(
                f"  rank={row['simplicity_rank']} {row['config_id']:<20} | "
                f"MAE_oof={row['MAE_oof']:.6f} | RMSE_oof={row['RMSE_oof']:.6f} | "
                f"MAE_train={row['MAE_train']:.6f} | gap={row['gap_MAE']:+.6f} | MAE_day={row['MAE_day']:.6f}{mark}"
            )

    # 2. Evaluate all 8 models on both t_minus_5 and t_minus_10 (reusing t_minus_5 selected results)
    ridge_ref_spec = GridSpec("ridge", "ridge_ref_a1", 0, {"alpha": 1.0})
    selected_specs = {
        "Ridge_ref": ridge_ref_spec,
        "Ridge_selected": ridge_best_spec,
        "RF_selected": rf_best_spec,
        "HGB_selected": hgb_best_spec,
    }
    precomputed_t5 = {
        "Ridge_selected": ridge_t5_res,
        "RF_selected": rf_t5_res,
        "HGB_selected": hgb_t5_res,
    }

    model_order = [
        ("B1_raw", "b1_raw", None),
        ("B1_fallback", "b1_fallback", None),
        ("B2_hist_mean", "b2_hist_mean", None),
        ("B3_hybrid", "b3_hybrid", None),
        ("Ridge_ref", ridge_ref_spec.config_id, ridge_ref_spec),
        ("Ridge_selected", ridge_best_spec.config_id, ridge_best_spec),
        ("RF_selected", rf_best_spec.config_id, rf_best_spec),
        ("HGB_selected", hgb_best_spec.config_id, hgb_best_spec),
    ]

    chi_so_rows = []
    du_doan_rows = []
    b1_raw_rows = []
    so_sanh_rows = []

    print("\n=== FINAL POOLED OOF COMPARISON (ALL 8 MODELS x 2 SCENARIOS) ===")
    for scenario in ("t_minus_5", "t_minus_10"):
        print(f"\n--- Scenario: {scenario} ---")
        print(
            f"{'Model':<16} | {'Config':<18} | {'MAE_tr':>8} | {'MAE_oof':>8} | {'gap':>8} | "
            f"{'RMSE_oof':>8} | {'MAE_day':>8} | {'Cov':>6} | {'FB':>4}"
        )
        print("-" * 104)
        for m_code, cfg_id, spec in model_order:
            if scenario == "t_minus_5" and m_code in precomputed_t5:
                res = precomputed_t5[m_code]
            else:
                res = evaluate_single_model_across_folds(
                    mo_hinh=m_code,
                    config_id=cfg_id,
                    scenario=scenario,
                    fold_frames=frames_by_scenario[scenario],
                    spec=spec,
                    seed=SEED,
                    commit=commit_sha,
                )
            chi_so_rows.extend(res["chi_so_rows"])
            so_sanh_rows.extend(res["so_sanh_rows"])
            if m_code == "B1_raw":
                b1_raw_rows.extend(res["du_doan_rows"])
            else:
                du_doan_rows.extend(res["du_doan_rows"])

            s = res["summary"]
            print(
                f"{m_code:<16} | {cfg_id:<18} | {s['MAE_train']:>8.5f} | {s['MAE_oof']:>8.5f} | "
                f"{s['gap_MAE']:>+8.5f} | {s['RMSE_oof']:>8.5f} | {s['MAE_day']:>8.5f} | "
                f"{s['coverage']*100:>5.1f}% | {s['n_fallback']:>4d}"
            )

    # 3. Export bundle + self-verify
    export_info = export_phase3b1_bundle(
        args.output_dir,
        chi_so_rows=chi_so_rows,
        du_doan_rows=du_doan_rows,
        b1_raw_rows=b1_raw_rows,
        so_sanh_rows=so_sanh_rows,
        commit=commit_sha,
    )
    verify_info = verify_ml_csv_v1_bundle(args.output_dir, raw_df, tol=1e-12)
    oof_key_hash_t5 = compute_oof_key_hash(du_doan_rows, "B3_hybrid", "t_minus_5")
    oof_key_hash_t10 = compute_oof_key_hash(du_doan_rows, "B3_hybrid", "t_minus_10")
    assert oof_key_hash_t5 == oof_key_hash_t10

    # Save grid log JSON outside Git alongside outputs for full auditability
    (args.output_dir / "grid_selection_log.json").write_text(
        json.dumps(
            {
                "commit": commit_sha,
                "seed": SEED,
                "oof_key_sha256": oof_key_hash_t5,
                "selected": {
                    "Ridge_selected": {"config_id": ridge_best_spec.config_id, "params": ridge_best_spec.params},
                    "RF_selected": {"config_id": rf_best_spec.config_id, "params": rf_best_spec.params},
                    "HGB_selected": {"config_id": hgb_best_spec.config_id, "params": hgb_best_spec.params},
                },
                "grids": {
                    "ridge": ridge_grid_log,
                    "rf": rf_grid_log,
                    "hgb": hgb_grid_log,
                },
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    print("\n=== EXPORT & SELF-VERIFICATION (ML_CSV_v1) ===")
    print(f"Output dir:         {args.output_dir}")
    print(f"OOF key SHA-256:    {oof_key_hash_t5}")
    print(f"Self-verify:        {verify_info}")
    print(f"chi_so.csv:         {export_info['manifest']['tep']['chi_so.csv']}")
    print(f"du_doan.csv:        {export_info['manifest']['tep']['du_doan.csv']}")
    print(f"manifest.json SHA:  {export_info['manifest_sha256']}")
    print(f"du_doan_b1_raw.csv: rows={export_info['b1_raw_rows']}, sha256={export_info['b1_raw_sha256']}")
    print(f"SO_SANH.csv:        rows={export_info['so_sanh_rows']}, sha256={export_info['so_sanh_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
