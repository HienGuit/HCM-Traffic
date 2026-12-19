"""DS111 Phase 3B.1: Pre-declared grids, expanding CV selection, ML_CSV_v1 & B1_raw export, self-verifier."""

from __future__ import annotations

import csv
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder

from .data import PHASE2B_FOLDS, RollingFold, sha256_file, split_fold_masks
from .features import (
    ALL_FEATURE_COLUMNS,
    CATEGORICAL_FEATURE_COLUMNS,
    NUMERIC_FEATURE_COLUMNS,
    add_causal_history_features,
    assert_no_forbidden_columns,
)
from .models import build_ridge_pipeline, fit_hybrid_alpha

SEED = 42
DATA_VERSION = "20261213_main12_v1_phase2a"
CSV_SCHEMA = "ML_CSV_v1"
EXPECTED_FOLD_COUNTS = {1: 1179, 2: 1175, 3: 794, "all": 3148}

CHI_SO_HEADER = ["mo_hinh", "tap", "scenario", "fold", "chi_so", "gia_tri", "n"]
DU_DOAN_HEADER = [
    "mo_hinh",
    "tap",
    "scenario",
    "fold",
    "segment_direction_id",
    "local_date",
    "time_slot",
    "target_time",
    "y_that",
    "y_du_doan",
    "is_fallback",
]
SO_SANH_HEADER = [
    "mo_hinh",
    "config_id",
    "scenario",
    "fold",
    "N",
    "n",
    "coverage",
    "n_fallback",
    "MAE_train",
    "MAE_oof",
    "gap_MAE",
    "RMSE_train",
    "RMSE_oof",
    "gap_RMSE",
    "MAE_day",
    "seed",
    "commit",
]


@dataclass(frozen=True)
class GridSpec:
    family: str
    config_id: str
    simplicity_rank: int  # smaller = simpler (tie-breaker after MAE_oof, RMSE_oof)
    params: dict[str, Any]


# Pre-declared finite grids (ordered by simplicity_rank ascending)
RIDGE_GRID: tuple[GridSpec, ...] = (
    GridSpec("ridge", "ridge_a300", 1, {"alpha": 300.0}),
    GridSpec("ridge", "ridge_a100", 2, {"alpha": 100.0}),
    GridSpec("ridge", "ridge_a30", 3, {"alpha": 30.0}),
    GridSpec("ridge", "ridge_a10", 4, {"alpha": 10.0}),
    GridSpec("ridge", "ridge_a1", 5, {"alpha": 1.0}),
    GridSpec("ridge", "ridge_a0.1", 6, {"alpha": 0.1}),
)

RF_GRID: tuple[GridSpec, ...] = (
    GridSpec(
        "rf",
        "rf_d6_l15_sqrt",
        1,
        {"n_estimators": 200, "max_depth": 6, "min_samples_leaf": 15, "max_features": "sqrt"},
    ),
    GridSpec(
        "rf",
        "rf_d6_l5_sqrt",
        2,
        {"n_estimators": 200, "max_depth": 6, "min_samples_leaf": 5, "max_features": "sqrt"},
    ),
    GridSpec(
        "rf",
        "rf_d10_l15_sqrt",
        3,
        {"n_estimators": 200, "max_depth": 10, "min_samples_leaf": 15, "max_features": "sqrt"},
    ),
    GridSpec(
        "rf",
        "rf_d10_l5_sqrt",
        4,
        {"n_estimators": 200, "max_depth": 10, "min_samples_leaf": 5, "max_features": "sqrt"},
    ),
    GridSpec(
        "rf",
        "rf_d12_l15_all",
        5,
        {"n_estimators": 200, "max_depth": 12, "min_samples_leaf": 15, "max_features": 1.0},
    ),
    GridSpec(
        "rf",
        "rf_d12_l5_all",
        6,
        {"n_estimators": 200, "max_depth": 12, "min_samples_leaf": 5, "max_features": 1.0},
    ),
)

HGB_GRID: tuple[GridSpec, ...] = (
    GridSpec(
        "hgb",
        "hgb_d3_i100_lr005",
        1,
        {"max_depth": 3, "max_iter": 100, "learning_rate": 0.05, "min_samples_leaf": 20, "l2_regularization": 1.0},
    ),
    GridSpec(
        "hgb",
        "hgb_d3_i200_lr005",
        2,
        {"max_depth": 3, "max_iter": 200, "learning_rate": 0.05, "min_samples_leaf": 20, "l2_regularization": 1.0},
    ),
    GridSpec(
        "hgb",
        "hgb_d3_i100_lr010",
        3,
        {"max_depth": 3, "max_iter": 100, "learning_rate": 0.10, "min_samples_leaf": 20, "l2_regularization": 1.0},
    ),
    GridSpec(
        "hgb",
        "hgb_d5_i100_lr005",
        4,
        {"max_depth": 5, "max_iter": 100, "learning_rate": 0.05, "min_samples_leaf": 20, "l2_regularization": 1.0},
    ),
    GridSpec(
        "hgb",
        "hgb_d5_i200_lr005",
        5,
        {"max_depth": 5, "max_iter": 200, "learning_rate": 0.05, "min_samples_leaf": 20, "l2_regularization": 1.0},
    ),
    GridSpec(
        "hgb",
        "hgb_d5_i100_lr010",
        6,
        {"max_depth": 5, "max_iter": 100, "learning_rate": 0.10, "min_samples_leaf": 20, "l2_regularization": 1.0},
    ),
)

MODEL_DESCRIPTIONS: dict[str, str] = {
    "B1_raw": "Persistence nguyen ban dung CI hop le gan nhat den cutoff, khong du phong (chi co trong chi_so.csv)",
    "B1_fallback": "Persistence co du phong bang trung binh lich su qua khu H khi thieu quan sat trong phien",
    "B2_hist_mean": "Trung binh lich su nhan qua H theo huong, moc dich va loai ngay tu cac ngay truoc trong fold",
    "B3_hybrid": "Baseline chinh: to hop tuyen tinh H + alpha*(P - H) voi alpha in [0,1] fit tren train tung fold",
    "Ridge_ref": "Hoi quy Ridge tham chieu co dinh alpha=1.0",
    "Ridge_selected": "Hoi quy Ridge chon tren t_minus_5 tu luoi 6 muc alpha theo MAE OOF gop",
    "RF_selected": "Random Forest Regressor (seed=42) chon tren t_minus_5 tu luoi 6 cau hinh theo MAE OOF gop",
    "HGB_selected": "HistGradientBoosting Regressor (seed=42, early_stopping=False) chon tren t_minus_5 tu luoi 6 cau hinh theo MAE OOF gop",
}


def build_rf_pipeline(params: dict[str, Any], *, seed: int = SEED) -> Pipeline:
    assert_no_forbidden_columns(ALL_FEATURE_COLUMNS)
    preprocessor = ColumnTransformer(
        transformers=[
            ("num", SimpleImputer(strategy="median"), NUMERIC_FEATURE_COLUMNS),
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
            ("rf", RandomForestRegressor(random_state=seed, n_jobs=-1, **params)),
        ]
    )


def build_hgb_pipeline(params: dict[str, Any], *, seed: int = SEED) -> Pipeline:
    """HGB natively handles NaN in numeric features; OHE categorical strictly inside train fold."""
    assert_no_forbidden_columns(ALL_FEATURE_COLUMNS)
    preprocessor = ColumnTransformer(
        transformers=[
            ("num", "passthrough", NUMERIC_FEATURE_COLUMNS),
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
            (
                "hgb",
                HistGradientBoostingRegressor(
                    early_stopping=False,
                    random_state=seed,
                    **params,
                ),
            ),
        ]
    )


def build_estimator(spec: GridSpec, *, seed: int = SEED) -> Pipeline:
    if spec.family == "ridge":
        return build_ridge_pipeline(alpha=float(spec.params["alpha"]))
    if spec.family == "rf":
        return build_rf_pipeline(spec.params, seed=seed)
    if spec.family == "hgb":
        return build_hgb_pipeline(spec.params, seed=seed)
    raise ValueError(f"Unknown family: {spec.family}")


def prepare_fold_frames(
    raw_df: pd.DataFrame,
    featured_samples: pd.DataFrame,
    folds: tuple[RollingFold, ...] = PHASE2B_FOLDS,
) -> list[tuple[RollingFold, pd.DataFrame, pd.DataFrame]]:
    """Precompute strictly causal (train_df, eval_df) per fold once per scenario."""
    prepared = []
    for fold in folds:
        tr_m, ev_m = split_fold_masks(featured_samples, fold)
        raw_train_fold = raw_df[
            (raw_df["local_date"] >= fold.train_start)
            & (raw_df["local_date"] <= fold.train_end)
        ]
        tr_df = add_causal_history_features(
            raw_train_fold, featured_samples[tr_m].reset_index(drop=True)
        )
        ev_df = add_causal_history_features(
            raw_train_fold, featured_samples[ev_m].reset_index(drop=True)
        )
        assert_no_forbidden_columns(tr_df[ALL_FEATURE_COLUMNS].columns)
        assert_no_forbidden_columns(ev_df[ALL_FEATURE_COLUMNS].columns)
        prepared.append((fold, tr_df, ev_df))
    return prepared


def _calc_metrics(
    y_true: np.ndarray, y_pred: np.ndarray, dates: np.ndarray
) -> tuple[int, float, float, float]:
    valid = ~np.isnan(y_pred) & ~np.isnan(y_true)
    n = int(valid.sum())
    if n == 0:
        return 0, float("nan"), float("nan"), float("nan")
    err = y_pred[valid] - y_true[valid]
    mae = float(np.mean(np.abs(err)))
    rmse = float(np.sqrt(np.mean(err**2)))
    day_maes = [
        float(np.mean(np.abs(err[dates[valid] == d])))
        for d in sorted(set(dates[valid]))
    ]
    mae_day = float(np.mean(day_maes)) if day_maes else float("nan")
    return n, mae, rmse, mae_day


def evaluate_single_model_across_folds(
    mo_hinh: str,
    config_id: str,
    scenario: str,
    fold_frames: list[tuple[RollingFold, pd.DataFrame, pd.DataFrame]],
    *,
    spec: GridSpec | None = None,
    seed: int = SEED,
    commit: str = "HEAD",
) -> dict[str, Any]:
    """
    Fit & score one model across all 3 folds, returning:
      - chi_so_rows: list of dicts matching CHI_SO_HEADER
      - du_doan_rows: list of dicts matching DU_DOAN_HEADER (for B1_raw includes empty y_du_doan)
      - so_sanh_rows: list of dicts matching SO_SANH_HEADER
      - summary: pooled MAE_oof, RMSE_oof, MAE_day, coverage, n_fallback, alphas
    """
    chi_so_rows: list[dict[str, Any]] = []
    du_doan_rows: list[dict[str, Any]] = []
    so_sanh_rows: list[dict[str, Any]] = []

    all_y_true: list[np.ndarray] = []
    all_y_pred: list[np.ndarray] = []
    all_dates: list[np.ndarray] = []
    all_fb: list[np.ndarray] = []
    all_tr_true: list[np.ndarray] = []
    all_tr_pred: list[np.ndarray] = []
    alphas: dict[int, float] = {}

    for fold, tr_df, ev_df in fold_frames:
        y_tr = tr_df["target_ci"].to_numpy(dtype=float)
        y_ev = ev_df["target_ci"].to_numpy(dtype=float)
        d_ev = ev_df["local_date"].to_numpy()
        p_tr = tr_df["ci_last_avail"].to_numpy(dtype=float)
        h_tr = tr_df["hist_ci_route_slot_mean"].to_numpy(dtype=float)
        p_ev = ev_df["ci_last_avail"].to_numpy(dtype=float)
        h_ev = ev_df["hist_ci_route_slot_mean"].to_numpy(dtype=float)

        if mo_hinh == "B1_raw":
            pred_tr = p_tr.copy()
            pred_ev = p_ev.copy()
            fb_ev = np.zeros(len(ev_df), dtype=int)
        elif mo_hinh == "B1_fallback":
            pred_tr = np.where(np.isnan(p_tr), h_tr, p_tr)
            pred_ev = np.where(np.isnan(p_ev), h_ev, p_ev)
            fb_ev = np.isnan(p_ev).astype(int)
        elif mo_hinh == "B2_hist_mean":
            pred_tr = h_tr.copy()
            pred_ev = h_ev.copy()
            fb_ev = np.zeros(len(ev_df), dtype=int)
        elif mo_hinh == "B3_hybrid":
            alpha_opt = fit_hybrid_alpha(tr_df)
            alphas[fold.fold_id] = alpha_opt
            pred_tr = np.where(
                np.isnan(p_tr), h_tr, alpha_opt * p_tr + (1.0 - alpha_opt) * h_tr
            )
            pred_ev = np.where(
                np.isnan(p_ev), h_ev, alpha_opt * p_ev + (1.0 - alpha_opt) * h_ev
            )
            fb_ev = np.isnan(p_ev).astype(int)
        else:
            assert spec is not None
            pipe = build_estimator(spec, seed=seed)
            pipe.fit(tr_df[ALL_FEATURE_COLUMNS], y_tr)
            pred_tr = np.clip(pipe.predict(tr_df[ALL_FEATURE_COLUMNS]), 0.0, 1.0)
            pred_ev = np.clip(pipe.predict(ev_df[ALL_FEATURE_COLUMNS]), 0.0, 1.0)
            # ML models predict natively via their own fitted pipeline even when P is missing
            # (no switch to a separate fallback predictor -> is_fallback = 0)
            fb_ev = np.zeros(len(ev_df), dtype=int)

        n_total = len(ev_df)
        n_tr_sc, mae_tr, rmse_tr, _ = _calc_metrics(
            y_tr, pred_tr, tr_df["local_date"].to_numpy()
        )
        n_ev_sc, mae_ev, rmse_ev, mae_day_ev = _calc_metrics(y_ev, pred_ev, d_ev)
        cov_ev = n_ev_sc / n_total if n_total else 0.0
        n_fb_ev = int(fb_ev.sum())

        for metric_name, val in (
            ("MAE", mae_ev),
            ("RMSE", rmse_ev),
            ("coverage", cov_ev),
        ):
            chi_so_rows.append(
                {
                    "mo_hinh": mo_hinh,
                    "tap": "train_oof",
                    "scenario": scenario,
                    "fold": str(fold.fold_id),
                    "chi_so": metric_name,
                    "gia_tri": repr(float(val)),
                    "n": n_ev_sc,
                }
            )

        so_sanh_rows.append(
            {
                "mo_hinh": mo_hinh,
                "config_id": config_id,
                "scenario": scenario,
                "fold": str(fold.fold_id),
                "N": n_total,
                "n": n_ev_sc,
                "coverage": repr(float(cov_ev)),
                "n_fallback": n_fb_ev,
                "MAE_train": repr(float(mae_tr)),
                "MAE_oof": repr(float(mae_ev)),
                "gap_MAE": repr(float(mae_ev - mae_tr)),
                "RMSE_train": repr(float(rmse_tr)),
                "RMSE_oof": repr(float(rmse_ev)),
                "gap_RMSE": repr(float(rmse_ev - rmse_tr)),
                "MAE_day": repr(float(mae_day_ev)),
                "seed": seed,
                "commit": commit,
            }
        )

        # Build prediction rows
        seg_col = ev_df["segment_direction_id"].to_numpy()
        date_col = ev_df["local_date"].to_numpy()
        slot_col = ev_df["time_slot"].to_numpy()
        target_col = ev_df["target_slot"].to_numpy()
        for i in range(n_total):
            yp = pred_ev[i]
            du_doan_rows.append(
                {
                    "mo_hinh": mo_hinh,
                    "tap": "train_oof",
                    "scenario": scenario,
                    "fold": str(fold.fold_id),
                    "segment_direction_id": str(seg_col[i]),
                    "local_date": str(date_col[i]),
                    "time_slot": str(slot_col[i]),
                    "target_time": str(target_col[i]),
                    "y_that": repr(float(y_ev[i])),
                    "y_du_doan": "" if np.isnan(yp) else repr(float(yp)),
                    "is_fallback": int(fb_ev[i]),
                }
            )

        all_y_true.append(y_ev)
        all_y_pred.append(pred_ev)
        all_dates.append(d_ev)
        all_fb.append(fb_ev)
        all_tr_true.append(y_tr)
        all_tr_pred.append(pred_tr)

    # Pooled "all" computed directly on all OOF rows (NEVER averaged across folds)
    yt_all = np.concatenate(all_y_true)
    yp_all = np.concatenate(all_y_pred)
    dt_all = np.concatenate(all_dates)
    fb_all = np.concatenate(all_fb)
    tr_yt_all = np.concatenate(all_tr_true)
    tr_yp_all = np.concatenate(all_tr_pred)

    n_total_all = len(yt_all)
    n_sc_all, mae_all, rmse_all, mae_day_all = _calc_metrics(yt_all, yp_all, dt_all)
    _, mae_tr_all, rmse_tr_all, _ = _calc_metrics(
        tr_yt_all, tr_yp_all, np.arange(len(tr_yt_all))
    )
    cov_all = n_sc_all / n_total_all if n_total_all else 0.0
    n_fb_all = int(fb_all.sum())

    for metric_name, val in (
        ("MAE", mae_all),
        ("RMSE", rmse_all),
        ("coverage", cov_all),
    ):
        chi_so_rows.append(
            {
                "mo_hinh": mo_hinh,
                "tap": "train_oof",
                "scenario": scenario,
                "fold": "all",
                "chi_so": metric_name,
                "gia_tri": repr(float(val)),
                "n": n_sc_all,
            }
        )

    so_sanh_rows.append(
        {
            "mo_hinh": mo_hinh,
            "config_id": config_id,
            "scenario": scenario,
            "fold": "all",
            "N": n_total_all,
            "n": n_sc_all,
            "coverage": repr(float(cov_all)),
            "n_fallback": n_fb_all,
            "MAE_train": repr(float(mae_tr_all)),
            "MAE_oof": repr(float(mae_all)),
            "gap_MAE": repr(float(mae_all - mae_tr_all)),
            "RMSE_train": repr(float(rmse_tr_all)),
            "RMSE_oof": repr(float(rmse_all)),
            "gap_RMSE": repr(float(rmse_all - rmse_tr_all)),
            "MAE_day": repr(float(mae_day_all)),
            "seed": seed,
            "commit": commit,
        }
    )

    return {
        "mo_hinh": mo_hinh,
        "config_id": config_id,
        "scenario": scenario,
        "chi_so_rows": chi_so_rows,
        "du_doan_rows": du_doan_rows,
        "so_sanh_rows": so_sanh_rows,
        "summary": {
            "N": n_total_all,
            "n": n_sc_all,
            "coverage": cov_all,
            "n_fallback": n_fb_all,
            "MAE_train": mae_tr_all,
            "MAE_oof": mae_all,
            "gap_MAE": mae_all - mae_tr_all,
            "RMSE_train": rmse_tr_all,
            "RMSE_oof": rmse_all,
            "gap_RMSE": rmse_all - rmse_tr_all,
            "MAE_day": mae_day_all,
            "alphas": alphas,
        },
    }


def select_best_in_family(
    mo_hinh: str,
    grid: tuple[GridSpec, ...],
    fold_frames_t5: list[tuple[RollingFold, pd.DataFrame, pd.DataFrame]],
    *,
    seed: int = SEED,
    commit: str = "HEAD",
) -> tuple[GridSpec, dict[str, Any], list[dict[str, Any]]]:
    """
    Select best config on t_minus_5 ONLY by unrounded:
      1) lowest pooled MAE_oof
      2) lowest pooled RMSE_oof
      3) lowest simplicity_rank (pre-declared)
    """
    grid_log: list[dict[str, Any]] = []
    best_key: tuple[float, float, int] | None = None
    best_spec: GridSpec | None = None
    best_result: dict[str, Any] | None = None

    for spec in grid:
        res = evaluate_single_model_across_folds(
            mo_hinh=mo_hinh,
            config_id=spec.config_id,
            scenario="t_minus_5",
            fold_frames=fold_frames_t5,
            spec=spec,
            seed=seed,
            commit=commit,
        )
        s = res["summary"]
        grid_log.append(
            {
                "family": spec.family,
                "config_id": spec.config_id,
                "simplicity_rank": spec.simplicity_rank,
                "params": spec.params,
                "MAE_oof": s["MAE_oof"],
                "RMSE_oof": s["RMSE_oof"],
                "MAE_train": s["MAE_train"],
                "gap_MAE": s["gap_MAE"],
                "MAE_day": s["MAE_day"],
            }
        )
        rank_key = (s["MAE_oof"], s["RMSE_oof"], spec.simplicity_rank)
        if best_key is None or rank_key < best_key:
            best_key = rank_key
            best_spec = spec
            best_result = res

    assert best_spec is not None and best_result is not None
    return best_spec, best_result, grid_log


def _write_csv(path: Path, header: list[str], rows: list[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=header, extrasaction="raise")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def compute_oof_key_hash(du_doan_rows: list[dict[str, Any]], model_code: str, scenario: str) -> str:
    keys = sorted(
        (
            r["fold"],
            r["segment_direction_id"],
            r["local_date"],
            r["time_slot"],
            r["target_time"],
        )
        for r in du_doan_rows
        if r["mo_hinh"] == model_code and r["scenario"] == scenario
    )
    payload = json.dumps(keys, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def verify_ml_csv_v1_bundle(
    output_dir: Path,
    raw_df: pd.DataFrame,
    *,
    tol: float = 1e-12,
) -> dict[str, Any]:
    """Strict self-verification matching ML_CSV_v1.md and Loc's dashboard ingest rules (1e-6)."""
    manifest_path = output_dir / "manifest.json"
    chi_so_path = output_dir / "chi_so.csv"
    du_doan_path = output_dir / "du_doan.csv"

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == CSV_SCHEMA
    assert manifest["nguon"] == "train_oof"
    assert manifest["data_version"] == DATA_VERSION

    # Verify SHA-256 and row counts
    for fname in ("chi_so.csv", "du_doan.csv"):
        fpath = output_dir / fname
        actual_sha = sha256_file(fpath)
        assert actual_sha == manifest["tep"][fname]["sha256"], f"SHA mismatch for {fname}"
        with fpath.open("r", encoding="utf-8", newline="") as f:
            n_data_rows = sum(1 for _ in f) - 1
        assert n_data_rows == manifest["tep"][fname]["so_dong"], f"Row count mismatch for {fname}"

    # Verify headers & uniqueness
    with chi_so_path.open("r", encoding="utf-8", newline="") as f:
        r_cs = csv.DictReader(f)
        assert r_cs.fieldnames == CHI_SO_HEADER, f"Bad chi_so header: {r_cs.fieldnames}"
        chi_so_rows = list(r_cs)

    with du_doan_path.open("r", encoding="utf-8", newline="") as f:
        r_dd = csv.DictReader(f)
        assert r_dd.fieldnames == DU_DOAN_HEADER, f"Bad du_doan header: {r_dd.fieldnames}"
        du_doan_rows = list(r_dd)

    cs_keys = set()
    cs_map: dict[tuple[str, str, str, str], tuple[float, int]] = {}
    for row in chi_so_rows:
        assert row["tap"] == "train_oof"
        assert row["scenario"] in ("t_minus_5", "t_minus_10")
        assert row["fold"] in ("1", "2", "3", "all")
        assert row["chi_so"] in ("MAE", "RMSE", "coverage")
        assert row["mo_hinh"] in manifest["mo_hinh"]
        k = (row["mo_hinh"], row["tap"], row["scenario"], row["fold"], row["chi_so"])
        assert k not in cs_keys, f"Duplicate chi_so key: {k}"
        cs_keys.add(k)
        cs_map[(row["mo_hinh"], row["scenario"], row["fold"], row["chi_so"])] = (
            float(row["gia_tri"]),
            int(row["n"]),
        )

    # Build ground-truth lookup from analytical.csv
    gt_map: dict[tuple[str, str, str], float] = {}
    for row in raw_df.itertuples(index=False):
        if bool(row.valid_ci) and pd.notna(row.ci):
            gt_map[(row.local_date, row.segment_direction_id, row.time_slot)] = float(row.ci)

    dd_keys = set()
    grouped: dict[tuple[str, str, str], list[tuple[float, float]]] = {}
    model_scenario_keys: dict[tuple[str, str], set[tuple[str, str, str, str]]] = {}

    for row in du_doan_rows:
        assert row["tap"] == "train_oof"
        assert row["scenario"] in ("t_minus_5", "t_minus_10")
        assert row["fold"] in ("1", "2", "3")
        assert row["mo_hinh"] in manifest["mo_hinh"]
        assert row["mo_hinh"] != "B1_raw", "B1_raw must NOT appear in du_doan.csv"
        assert row["is_fallback"] in ("0", "1")
        yt = float(row["y_that"])
        yp = float(row["y_du_doan"])
        assert np.isfinite(yt) and np.isfinite(yp)
        # Verify y_that against analytical.csv target_time
        expected_yt = gt_map[(row["local_date"], row["segment_direction_id"], row["target_time"])]
        assert abs(yt - expected_yt) <= 1e-12, f"y_that mismatch for {row}"

        k = (
            row["mo_hinh"],
            row["tap"],
            row["scenario"],
            row["fold"],
            row["segment_direction_id"],
            row["local_date"],
            row["time_slot"],
        )
        assert k not in dd_keys, f"Duplicate du_doan key: {k}"
        dd_keys.add(k)

        grouped.setdefault((row["mo_hinh"], row["scenario"], row["fold"]), []).append((yt, yp))
        grouped.setdefault((row["mo_hinh"], row["scenario"], "all"), []).append((yt, yp))
        model_scenario_keys.setdefault((row["mo_hinh"], row["scenario"]), set()).add(
            (row["fold"], row["segment_direction_id"], row["local_date"], row["time_slot"])
        )

    # Every model in du_doan must share the exact same 3148 keys per scenario
    ref_keys = None
    for (m, sc), kset in model_scenario_keys.items():
        assert len(kset) == 3148, f"Expected 3148 keys for {(m, sc)}, got {len(kset)}"
        if ref_keys is None:
            ref_keys = kset
        else:
            assert kset == ref_keys, f"OOF key set mismatch for {(m, sc)}"

    # Recompute MAE, RMSE, coverage and compare to chi_so.csv within tol (<< 1e-6)
    max_diff = 0.0
    for (m, sc, fl), pairs in grouped.items():
        yt = np.array([p[0] for p in pairs], dtype=float)
        yp = np.array([p[1] for p in pairs], dtype=float)
        err = yp - yt
        mae = float(np.mean(np.abs(err)))
        rmse = float(np.sqrt(np.mean(err**2)))
        exp_n = EXPECTED_FOLD_COUNTS[int(fl)] if fl != "all" else EXPECTED_FOLD_COUNTS["all"]
        cov = len(pairs) / exp_n
        for cname, cval in (("MAE", mae), ("RMSE", rmse), ("coverage", cov)):
            ref_val, ref_n = cs_map[(m, sc, fl, cname)]
            assert ref_n == len(pairs), f"n mismatch for {(m, sc, fl, cname)}"
            diff = abs(cval - ref_val)
            max_diff = max(max_diff, diff)
            assert diff <= tol, f"Metric mismatch for {(m, sc, fl, cname)}: {cval} vs {ref_val}"

    return {
        "status": "OK",
        "chi_so_rows": len(chi_so_rows),
        "du_doan_rows": len(du_doan_rows),
        "models_in_manifest": len(manifest["mo_hinh"]),
        "max_recompute_diff": max_diff,
    }


def export_phase3b1_bundle(
    output_dir: Path,
    *,
    chi_so_rows: list[dict[str, Any]],
    du_doan_rows: list[dict[str, Any]],
    b1_raw_rows: list[dict[str, Any]],
    so_sanh_rows: list[dict[str, Any]],
    commit: str,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    chi_so_path = output_dir / "chi_so.csv"
    du_doan_path = output_dir / "du_doan.csv"
    b1_raw_path = output_dir / "du_doan_b1_raw.csv"
    so_sanh_path = output_dir / "SO_SANH.csv"
    manifest_path = output_dir / "manifest.json"

    n_cs = _write_csv(chi_so_path, CHI_SO_HEADER, chi_so_rows)
    n_dd = _write_csv(du_doan_path, DU_DOAN_HEADER, du_doan_rows)
    n_b1 = _write_csv(b1_raw_path, DU_DOAN_HEADER, b1_raw_rows)
    n_ss = _write_csv(so_sanh_path, SO_SANH_HEADER, so_sanh_rows)

    manifest = {
        "schema": CSV_SCHEMA,
        "nguon": "train_oof",
        "data_version": DATA_VERSION,
        "commit": commit,
        "mo_hinh": MODEL_DESCRIPTIONS,
        "tep": {
            "chi_so.csv": {
                "so_dong": n_cs,
                "sha256": sha256_file(chi_so_path),
            },
            "du_doan.csv": {
                "so_dong": n_dd,
                "sha256": sha256_file(du_doan_path),
            },
        },
    }
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return {
        "manifest": manifest,
        "manifest_sha256": sha256_file(manifest_path),
        "b1_raw_rows": n_b1,
        "b1_raw_sha256": sha256_file(b1_raw_path),
        "so_sanh_rows": n_ss,
        "so_sanh_sha256": sha256_file(so_sanh_path),
    }
