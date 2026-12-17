"""Data loading, Phase 2A integrity checks, exact-timestamp sample builder, and 3 expanding folds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
from pathlib import Path

import numpy as np
import pandas as pd

EXPECTED_ANALYTICAL_SHA256 = (
    "8359155b18f5d60d1171241a3fb851dda72c4236237aa83ea517e166c51e39bd"
)

EXPECTED_MASK_COUNTS = {
    "valid_speed": 5840,
    "valid_ci": 5948,
    "valid_weather": 6164,
    "valid_all_metrics": 5791,
    "is_missed_slot": 12,
    "is_partial_slot": 48,
    "is_domain_violation": 0,
}

HORIZON_MINUTES = 15
SLOT_STEP_MINUTES = 5
SESSION_START_MINUTES = 16 * 60
SESSION_END_MINUTES = 19 * 60


@dataclass(frozen=True)
class RollingFold:
    fold_id: int
    train_start: str
    train_end: str
    eval_start: str
    eval_end: str


PHASE2B_FOLDS: tuple[RollingFold, ...] = (
    RollingFold(1, "2026-11-19", "2026-11-25", "2026-11-26", "2026-11-28"),
    RollingFold(2, "2026-11-19", "2026-11-28", "2026-11-29", "2026-12-01"),
    RollingFold(3, "2026-11-19", "2026-12-01", "2026-12-02", "2026-12-03"),
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def slot_to_minutes(slot: str) -> int:
    hh, mm = slot.split(":")
    return int(hh) * 60 + int(mm)


def minutes_to_slot(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def shift_slot(slot: str, delta_minutes: int) -> str | None:
    """Shift HH:MM strictly within the same afternoon session [16:00, 19:00]."""
    target = slot_to_minutes(slot) + delta_minutes
    if target < SESSION_START_MINUTES or target > SESSION_END_MINUTES:
        return None
    return minutes_to_slot(target)


def parse_strict_bool(series: pd.Series) -> pd.Series:
    mapped = series.map({"true": True, "false": False, True: True, False: False})
    if mapped.isna().any():
        bad = series[mapped.isna()].unique().tolist()[:5]
        raise ValueError(f"Non-boolean values encountered in {series.name}: {bad}")
    return mapped.astype(bool)


def load_analytical_csv(path: Path | str, *, verify_phase2a: bool = True) -> pd.DataFrame:
    """Load analytical.csv with UTF-8 BOM, preserving IDs as strings and explicit boolean masks."""
    csv_path = Path(path)
    if verify_phase2a:
        actual_hash = sha256_file(csv_path)
        if actual_hash != EXPECTED_ANALYTICAL_SHA256:
            raise ValueError(
                f"analytical.csv SHA-256 mismatch: {actual_hash} != {EXPECTED_ANALYTICAL_SHA256}"
            )

    df = pd.read_csv(
        csv_path,
        encoding="utf-8-sig",
        dtype=str,
        keep_default_na=False,
    )

    if verify_phase2a:
        if df.shape != (6216, 90):
            raise ValueError(f"Expected shape (6216, 90), got {df.shape}")
        if df["observation_id"].nunique() != 6216:
            raise ValueError("Duplicate observation_id detected")
        if (
            df[["local_date", "time_slot", "segment_direction_id"]]
            .drop_duplicates()
            .shape[0]
            != 6216
        ):
            raise ValueError("Duplicate natural key (local_date, time_slot, segment_direction_id)")
        if df["segment_direction_id"].nunique() != 12:
            raise ValueError("Expected 12 unique segment_direction_id routes")
        days = set(df["local_date"].unique())
        if len(days) != 14 or min(days) != "2026-11-19" or max(days) != "2026-12-03":
            raise ValueError(f"Unexpected train date range: {sorted(days)}")
        if "2026-11-23" in days:
            raise ValueError("Missing day 2026-11-23 should not appear in analytical.csv")

    for col in EXPECTED_MASK_COUNTS:
        if col in df.columns:
            df[col] = parse_strict_bool(df[col])
            if verify_phase2a and int(df[col].sum()) != EXPECTED_MASK_COUNTS[col]:
                raise ValueError(
                    f"Mask count mismatch for {col}: {int(df[col].sum())} != {EXPECTED_MASK_COUNTS[col]}"
                )

    numeric_cols = [
        "ci",
        "current_speed_kmh",
        "precipitation_mm",
        "segment_length_m",
        "lanes_mean",
        "junction_count",
        "signal_count",
        "day_of_week",
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col].replace("", np.nan), errors="raise")

    # Parse weather_code as nullable float/int while keeping missing distinct from 0
    if "weather_code" in df.columns:
        df["weather_code"] = pd.to_numeric(df["weather_code"].replace("", np.nan), errors="raise")

    df["slot_minutes"] = df["time_slot"].map(slot_to_minutes)
    df = df.sort_values(["local_date", "segment_direction_id", "slot_minutes"]).reset_index(
        drop=True
    )
    return df


def build_target_samples(
    df: pd.DataFrame,
    *,
    horizon_minutes: int = HORIZON_MINUTES,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """
    Build exact-timestamp target pairs (local_date, segment_direction_id, t -> t + horizon).

    Rules (B-2B-02):
    - Origin t in [16:00, 18:45] (for horizon=15m) so target t + h <= 19:00 same day.
    - Exact key merge on (local_date, segment_direction_id, target_slot); never row-shift.
    - Keep ONLY samples whose target row has valid_ci == True; never impute target.
    - Never bridge across nights or missing day 2026-11-23.
    """
    initial_keys = len(df)
    candidates = df.copy()
    candidates["target_slot"] = candidates["time_slot"].map(
        lambda s: shift_slot(s, horizon_minutes)
    )
    candidates = candidates[candidates["target_slot"].notna()].copy()
    candidate_keys = len(candidates)

    target_lookup = df[
        ["local_date", "segment_direction_id", "time_slot", "ci", "valid_ci", "observation_id"]
    ].rename(
        columns={
            "time_slot": "target_slot",
            "ci": "target_ci",
            "valid_ci": "target_valid_ci",
            "observation_id": "target_observation_id",
        }
    )

    merged = candidates.merge(
        target_lookup,
        on=["local_date", "segment_direction_id", "target_slot"],
        how="left",
        validate="one_to_one",
    )

    merged["target_valid_ci"] = merged["target_valid_ci"].eq(True)
    valid_samples = merged[merged["target_valid_ci"] & merged["target_ci"].notna()].copy()

    # Safety assertions: unique keys & strictly same local_date
    key_cols = ["local_date", "time_slot", "segment_direction_id"]
    assert valid_samples[key_cols].drop_duplicates().shape[0] == len(valid_samples), (
        "Duplicate sample keys found!"
    )

    counts = {
        "initial_keys": initial_keys,
        "candidate_keys": candidate_keys,
        "dropped_out_of_session": initial_keys - candidate_keys,
        "valid_target_samples": len(valid_samples),
        "dropped_invalid_target": candidate_keys - len(valid_samples),
    }
    return valid_samples.reset_index(drop=True), counts


def split_fold_masks(
    samples: pd.DataFrame, fold: RollingFold
) -> tuple[pd.Series, pd.Series]:
    """Return boolean (train_mask, eval_mask) keeping full local_date blocks strictly disjoint."""
    dates = samples["local_date"]
    train_mask = (dates >= fold.train_start) & (dates <= fold.train_end)
    eval_mask = (dates >= fold.eval_start) & (dates <= fold.eval_end)

    train_days = set(dates[train_mask].unique())
    eval_days = set(dates[eval_mask].unique())
    assert train_days.isdisjoint(eval_days), f"Fold {fold.fold_id} leaks overlapping days!"
    if train_days and eval_days:
        assert max(train_days) < min(eval_days), (
            f"Fold {fold.fold_id} violates chronological order: {max(train_days)} >= {min(eval_days)}"
        )
    assert "2026-11-23" not in train_days and "2026-11-23" not in eval_days
    return train_mask, eval_mask
