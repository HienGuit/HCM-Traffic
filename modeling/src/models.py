"""Baselines (B1, B2, B3), Ridge Regression, and Phase 2B rolling-origin evaluation (B-2B-05)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from .data import PHASE2B_FOLDS, RollingFold, split_fold_masks
from .features import (
    ALL_FEATURE_COLUMNS,
    CATEGORICAL_FEATURE_COLUMNS,
    NUMERIC_FEATURE_COLUMNS,
    add_causal_history_features,
    assert_no_forbidden_columns,
)


@dataclass
class FoldResult:
    fold_id: int
    n_total: int
    n_scored: int
    coverage: float
    mae: float
    rmse: float
    extra: dict[str, Any]


def fit_hybrid_alpha(train_df: pd.DataFrame) -> float:
    """
    Fit alpha in [0, 1] for y_hat = alpha * p + (1 - alpha) * h by closed-form OLS
    using ONLY train_df rows where both p=ci_last_avail and h=hist_ci_route_slot_mean exist.
    """
    mask = (
        train_df["ci_last_avail"].notna()
        & train_df["hist_ci_route_slot_mean"].notna()
        & train_df["target_ci"].notna()
    )
    sub = train_df[mask]
    if sub.empty:
        return 0.5
    y = sub["target_ci"].to_numpy(dtype=float)
    p = sub["ci_last_avail"].to_numpy(dtype=float)
    h = sub["hist_ci_route_slot_mean"].to_numpy(dtype=float)
    diff = p - h
    denom = float(np.dot(diff, diff))
    if denom <= 1e-12:
        return 0.5
    alpha = float(np.dot(y - h, diff) / denom)
    return float(np.clip(alpha, 0.0, 1.0))


def build_ridge_pipeline(*, alpha: float = 1.0) -> Pipeline:
    """Leakage-safe sklearn Pipeline: all transformers fit strictly inside each train fold."""
    assert_no_forbidden_columns(ALL_FEATURE_COLUMNS)
    preprocessor = ColumnTransformer(
        transformers=[
            (
                "num",
                Pipeline(
                    steps=[
                        ("imputer", SimpleImputer(strategy="median")),
                        ("scaler", StandardScaler()),
                    ]
                ),
                NUMERIC_FEATURE_COLUMNS,
            ),
            (
                "cat",
                Pipeline(
                    steps=[
                        ("imputer", SimpleImputer(strategy="most_frequent")),
                        ("ohe", OneHotEncoder(handle_unknown="ignore", sparse_output=False)),
                    ]
                ),
                CATEGORICAL_FEATURE_COLUMNS,
            ),
        ],
        remainder="drop",
    )
    return Pipeline(
        steps=[
            ("prep", preprocessor),
            ("ridge", Ridge(alpha=alpha)),
        ]
    )


def _score_predictions(
    y_true: np.ndarray, y_pred: np.ndarray, dates: np.ndarray
) -> tuple[int, float, float, dict[str, float]]:
    valid = ~np.isnan(y_pred) & ~np.isnan(y_true)
    n_scored = int(valid.sum())
    if n_scored == 0:
        return 0, float("nan"), float("nan"), {}
    err = y_true[valid] - y_pred[valid]
    mae = float(np.mean(np.abs(err)))
    rmse = float(np.sqrt(np.mean(err**2)))
    day_maes: dict[str, float] = {}
    for d in sorted(set(dates[valid])):
        dm = valid & (dates == d)
        day_maes[str(d)] = float(np.mean(np.abs(y_true[dm] - y_pred[dm])))
    return n_scored, mae, rmse, day_maes


def evaluate_models_rolling_cv(
    raw_df: pd.DataFrame,
    featured_samples: pd.DataFrame,
    *,
    folds: tuple[RollingFold, ...] = PHASE2B_FOLDS,
    ridge_alpha: float = 1.0,
) -> dict[str, dict[str, Any]]:
    """
    Evaluate B1_Persistence_Raw, B1_Persistence_Fallback, B2_Historical_Mean,
    B3_Hybrid, and Ridge across expanding rolling-origin folds.
    """
    model_names = [
        "B1_Persistence_Raw",
        "B1_Persistence_Fallback",
        "B2_Historical_Mean",
        "B3_Hybrid",
        "Ridge",
    ]
    results: dict[str, dict[str, Any]] = {
        m: {
            "folds": [],
            "all_true": [],
            "all_pred": [],
            "all_dates": [],
            "total_eval": 0,
        }
        for m in model_names
    }

    for fold in folds:
        train_mask, eval_mask = split_fold_masks(featured_samples, fold)
        raw_train_fold = raw_df[
            (raw_df["local_date"] >= fold.train_start)
            & (raw_df["local_date"] <= fold.train_end)
        ]

        train_df = add_causal_history_features(
            raw_train_fold, featured_samples[train_mask].reset_index(drop=True)
        )
        eval_df = add_causal_history_features(
            raw_train_fold, featured_samples[eval_mask].reset_index(drop=True)
        )

        # Verify zero forbidden columns in X
        X_train = train_df[ALL_FEATURE_COLUMNS]
        y_train = train_df["target_ci"].to_numpy(dtype=float)
        X_eval = eval_df[ALL_FEATURE_COLUMNS]
        y_eval = eval_df["target_ci"].to_numpy(dtype=float)
        eval_dates = eval_df["local_date"].to_numpy()
        assert_no_forbidden_columns(X_train.columns)
        assert_no_forbidden_columns(X_eval.columns)

        p_eval = eval_df["ci_last_avail"].to_numpy(dtype=float)
        h_eval = eval_df["hist_ci_route_slot_mean"].to_numpy(dtype=float)

        # B1 Raw (no fallback)
        pred_b1_raw = p_eval.copy()

        # B1 Fallback (persistence + causal historical mean when cold-start)
        pred_b1_fb = np.where(np.isnan(p_eval), h_eval, p_eval)

        # B2 Historical Mean
        pred_b2 = h_eval.copy()

        # B3 Hybrid (alpha fit strictly on train_df with causal past-only history)
        alpha_opt = fit_hybrid_alpha(train_df)
        pred_b3 = np.where(
            np.isnan(p_eval),
            h_eval,
            alpha_opt * p_eval + (1.0 - alpha_opt) * h_eval,
        )

        # Ridge Regression (fit strictly inside train_df)
        ridge_pipe = build_ridge_pipeline(alpha=ridge_alpha)
        ridge_pipe.fit(X_train, y_train)
        raw_ridge_pred = ridge_pipe.predict(X_eval)
        clipped_count = int(np.sum((raw_ridge_pred < 0.0) | (raw_ridge_pred > 1.0)))
        pred_ridge = np.clip(raw_ridge_pred, 0.0, 1.0)

        preds_map = {
            "B1_Persistence_Raw": (pred_b1_raw, {}),
            "B1_Persistence_Fallback": (pred_b1_fb, {}),
            "B2_Historical_Mean": (pred_b2, {}),
            "B3_Hybrid": (pred_b3, {"alpha": round(alpha_opt, 4)}),
            "Ridge": (pred_ridge, {"clipped": clipped_count}),
        }

        n_total = len(eval_df)
        for m, (y_hat, extra) in preds_map.items():
            n_scored, mae, rmse, _ = _score_predictions(y_eval, y_hat, eval_dates)
            results[m]["folds"].append(
                FoldResult(
                    fold_id=fold.fold_id,
                    n_total=n_total,
                    n_scored=n_scored,
                    coverage=n_scored / n_total if n_total else 0.0,
                    mae=mae,
                    rmse=rmse,
                    extra=extra,
                )
            )
            results[m]["all_true"].append(y_eval)
            results[m]["all_pred"].append(y_hat)
            results[m]["all_dates"].append(eval_dates)
            results[m]["total_eval"] += n_total

    summary: dict[str, dict[str, Any]] = {}
    for m in model_names:
        y_true_all = np.concatenate(results[m]["all_true"])
        y_pred_all = np.concatenate(results[m]["all_pred"])
        dates_all = np.concatenate(results[m]["all_dates"])
        n_scored, pooled_mae, pooled_rmse, day_maes = _score_predictions(
            y_true_all, y_pred_all, dates_all
        )
        day_balanced_mae = (
            float(np.mean(list(day_maes.values()))) if day_maes else float("nan")
        )
        total_eval = results[m]["total_eval"]
        summary[m] = {
            "folds": results[m]["folds"],
            "n_total": total_eval,
            "n_scored": n_scored,
            "coverage": n_scored / total_eval if total_eval else 0.0,
            "mae_pooled": pooled_mae,
            "rmse_pooled": pooled_rmse,
            "mae_day_balanced": day_balanced_mae,
            "n_eval_days": len(day_maes),
        }
    return summary
