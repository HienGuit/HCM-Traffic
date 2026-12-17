"""CLI entrypoint to run DS111 Phase 2B verification, sample counts, and baseline/Ridge experiments."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

# Allow direct invocation via `python modeling/run_phase2b.py`
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from modeling.src.data import (
    EXPECTED_ANALYTICAL_SHA256,
    PHASE2B_FOLDS,
    build_target_samples,
    load_analytical_csv,
    split_fold_masks,
)
from modeling.src.features import (
    build_base_features,
    count_independent_branches,
)
from modeling.src.models import evaluate_models_rolling_cv


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run DS111 Phase 2B experiments (B1, B2, B3, Ridge) on analytical.csv"
    )
    parser.add_argument(
        "--data-path",
        type=Path,
        required=True,
        help="Path to Phase 2A analytical.csv (outside Git)",
    )
    parser.add_argument(
        "--ridge-alpha",
        type=float,
        default=1.0,
        help="L2 regularization strength for Ridge Regression (default: 1.0)",
    )
    args = parser.parse_args(argv)

    raw_df = load_analytical_csv(args.data_path, verify_phase2a=True)
    print(f"[B-2B-01] analytical.csv verified OK (SHA-256={EXPECTED_ANALYTICAL_SHA256[:16]}..., source_shape=(6216, 90))")

    samples, target_counts = build_target_samples(raw_df, horizon_minutes=15)
    print(
        f"[B-2B-02] Target ci(t+15m): initial={target_counts['initial_keys']} -> "
        f"candidates={target_counts['candidate_keys']} (dropped_session={target_counts['dropped_out_of_session']}) -> "
        f"valid_targets={target_counts['valid_target_samples']} (dropped_invalid_target={target_counts['dropped_invalid_target']})"
    )

    print("\n[B-2B-04] Expanding Rolling-Origin Folds:")
    total_eval = 0
    for fold in PHASE2B_FOLDS:
        tr_m, ev_m = split_fold_masks(samples, fold)
        n_tr, n_ev = int(tr_m.sum()), int(ev_m.sum())
        total_eval += n_ev
        print(
            f"  Fold {fold.fold_id}: train {fold.train_start}..{fold.train_end} (N={n_tr}) | "
            f"eval {fold.eval_start}..{fold.eval_end} (N={n_ev})"
        )
    print(f"  Total internal eval keys across 3 folds = {total_eval}")

    for delay in (5, 10):
        print(f"\n==================== SCENARIO: CUTOFF <= t-{delay}m ====================")
        featured = build_base_features(raw_df, samples, delay_minutes=delay)
        branches = count_independent_branches(featured)
        print(
            f"[Branches on {branches['valid_targets']} valid targets] "
            f"exact_t-{delay}m={branches['exact_lag_1']} ({branches['exact_lag_1']/branches['valid_targets']*100:.2f}%) | "
            f"any_intraday={branches['any_intraday_avail']} ({branches['any_intraday_avail']/branches['valid_targets']*100:.2f}%) | "
            f"all_3_lags={branches['all_3_exact_lags']} ({branches['all_3_exact_lags']/branches['valid_targets']*100:.2f}%)"
        )
        print(
            f"[4-State Regimes] session_start={branches['session_start_no_history']}, "
            f"missing_early={branches['missing_early_session']}, "
            f"missing_exact_has_older={branches['missing_exact_has_older']}, "
            f"has_exact={branches['exact_lag_1']} | weather_avail={branches['weather_avail']}"
        )

        summary = evaluate_models_rolling_cv(
            raw_df, featured, folds=PHASE2B_FOLDS, ridge_alpha=args.ridge_alpha
        )
        header = (
            f"{'Model':<24} | {'F1 MAE (N/cov)':<18} | {'F2 MAE (N/cov)':<18} | "
            f"{'F3 MAE (N/cov)':<18} | {'MAE_pool':>8} | {'RMSE_pool':>9} | {'MAE_day':>8} | {'Cov':>6}"
        )
        print("\n" + header)
        print("-" * len(header))
        for model_name, info in summary.items():
            f_strs = []
            for fr in info["folds"]:
                f_strs.append(f"{fr.mae:.4f} ({fr.n_scored}/{fr.coverage*100:.0f}%)")
            print(
                f"{model_name:<24} | {f_strs[0]:<18} | {f_strs[1]:<18} | "
                f"{f_strs[2]:<18} | {info['mae_pooled']:>8.4f} | {info['rmse_pooled']:>9.4f} | "
                f"{info['mae_day_balanced']:>8.4f} | {info['coverage']*100:>5.1f}%"
            )
        # Print RMSE per fold & B3 alpha / Ridge clip diagnostics
        print("\nPer-fold RMSE & diagnostics:")
        for model_name, info in summary.items():
            details = []
            for fr in info["folds"]:
                ex = f" {fr.extra}" if fr.extra else ""
                details.append(f"F{fr.fold_id}: RMSE={fr.rmse:.4f}{ex}")
            print(f"  {model_name:<24} -> " + " | ".join(details))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
