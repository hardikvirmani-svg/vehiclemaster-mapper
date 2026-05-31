"""Core mapping logic shared by the CLI and the Streamlit app.

The tool joins a bank vehicle master with an OEM/marketplace vehicle master on
an arbitrary list of column pairs `[(bank_col, oem_col), ...]`.

For each bank row it tries (in order):
  1. Exact match on the normalized concatenation of all selected columns.
  2. Fuzzy match. The first pair is used as a "bucket" key to narrow OEM
     candidates (exact first, then fuzzy-make-style fallback). The remaining
     columns are concatenated and scored with rapidfuzz.token_set_ratio.

Output is a left join: every bank row is kept, matched OEM columns are
appended (prefixed), plus `match_score` and `match_type` ("exact" | "fuzzy" |
"none").
"""
from __future__ import annotations

from typing import List, Optional, Tuple

import numpy as np
import pandas as pd
from rapidfuzz import fuzz, process

from normalize import normalize

ColumnPair = Tuple[str, str]


def _excel_engine(name: str) -> Optional[str]:
    n = name.lower()
    if n.endswith(".xlsb"):
        return "pyxlsb"
    if n.endswith(".xls"):
        return "xlrd"
    if n.endswith(".xlsx") or n.endswith(".xlsm"):
        return "openpyxl"
    return None


def load_file(path) -> pd.DataFrame:
    """Read CSV or Excel (xlsx/xls/xlsb/xlsm) into a string DataFrame with NaN replaced by ''."""
    p = str(path).lower()
    if p.endswith(".csv"):
        df = pd.read_csv(path, dtype=str)
    else:
        engine = _excel_engine(p)
        df = pd.read_excel(path, dtype=str, engine=engine) if engine else pd.read_excel(path, dtype=str)
    return df.fillna("")


def load_file_from_buffer(uploaded) -> pd.DataFrame:
    """Read an uploaded file-like object (Streamlit UploadedFile)."""
    name = getattr(uploaded, "name", "").lower()
    if name.endswith(".csv"):
        df = pd.read_csv(uploaded, dtype=str)
    else:
        engine = _excel_engine(name)
        df = pd.read_excel(uploaded, dtype=str, engine=engine) if engine else pd.read_excel(uploaded, dtype=str)
    return df.fillna("")


def save_file(df: pd.DataFrame, path) -> None:
    p = str(path).lower()
    if p.endswith(".csv"):
        df.to_csv(path, index=False)
    else:
        df.to_excel(path, index=False)


def suggest_oem_column(bank_col: str, oem_columns) -> str:
    """Return the OEM column whose normalized name is most similar to `bank_col`.

    Used by the UI/CLI to auto-pair columns across the two files.
    """
    oem_columns = list(oem_columns)
    if not oem_columns:
        return ""
    normalized = [normalize(c) for c in oem_columns]
    best = process.extractOne(normalize(bank_col), normalized, scorer=fuzz.token_set_ratio)
    if best:
        return oem_columns[best[2]]
    return oem_columns[0]


def map_masters(
    bank_df: pd.DataFrame,
    oem_df: pd.DataFrame,
    column_pairs: List[ColumnPair],
    threshold: int = 80,
    bucket_threshold: int = 70,
    oem_prefix: str = "oem_",
) -> pd.DataFrame:
    """Left-join bank rows to the best matching OEM row using `column_pairs`.

    column_pairs: ordered list of (bank_col, oem_col) tuples. The FIRST pair is
        used as the bucket key for fuzzy matching (so put your highest-cardinality
        primary attribute — e.g. make — first).
    threshold: minimum rapidfuzz score (0-100) to accept a fuzzy match.
    bucket_threshold: minimum score to accept a fuzzy *bucket* match when no
        exact bucket value exists in OEM (only used when there are 2+ pairs).
    """
    if not column_pairs:
        raise ValueError("column_pairs must contain at least one (bank_col, oem_col) pair.")

    for bc, oc in column_pairs:
        if bc not in bank_df.columns:
            raise KeyError(f"Bank file missing column: {bc!r}")
        if oc not in oem_df.columns:
            raise KeyError(f"OEM file missing column: {oc!r}")

    n_pairs = len(column_pairs)
    oem_reset = oem_df.reset_index(drop=True)
    bank_reset = bank_df.reset_index(drop=True)
    n_oem = len(oem_reset)
    n_bank = len(bank_reset)

    # Normalize every selected column once, store as plain Python lists
    # (avoids pandas per-cell access in the hot loop).
    oem_norm: List[List[str]] = []
    bank_norm: List[List[str]] = []
    for bc, oc in column_pairs:
        oem_norm.append([normalize(v) for v in oem_reset[oc].tolist()])
        bank_norm.append([normalize(v) for v in bank_reset[bc].tolist()])

    # Exact-match key: every selected column joined with '|'
    oem_keys = ["|".join(oem_norm[c][r] for c in range(n_pairs)) for r in range(n_oem)]
    bank_keys = ["|".join(bank_norm[c][r] for c in range(n_pairs)) for r in range(n_bank)]

    # Fuzzy comparison string: all non-bucket columns joined with space
    # (or the lone column when there's only one pair).
    if n_pairs > 1:
        oem_fuzzy = [" ".join(oem_norm[c][r] for c in range(1, n_pairs)).strip()
                     for r in range(n_oem)]
        bank_fuzzy = [" ".join(bank_norm[c][r] for c in range(1, n_pairs)).strip()
                      for r in range(n_bank)]
    else:
        oem_fuzzy = list(oem_norm[0])
        bank_fuzzy = list(bank_norm[0])

    oem_buckets = oem_norm[0]
    bank_buckets = bank_norm[0]

    exact_lookup: dict[str, int] = {}
    for pos, key in enumerate(oem_keys):
        if key.replace("|", "").strip() and key not in exact_lookup:
            exact_lookup[key] = pos

    bucket_to_positions: dict[str, List[int]] = {}
    for pos, b in enumerate(oem_buckets):
        if b:
            bucket_to_positions.setdefault(b, []).append(pos)
    unique_buckets = list(bucket_to_positions.keys())

    matched_positions: List[Optional[int]] = [None] * n_bank
    scores: List[int] = [0] * n_bank
    types: List[str] = ["none"] * n_bank

    # Pass 1: exact matches and empty-row short-circuit. Collect what's left
    # for batched fuzzy comparison.
    pending: List[Tuple[int, str, str]] = []  # (bank_pos, bank_bucket, fuzzy_query)
    for i in range(n_bank):
        key = bank_keys[i]
        if key in exact_lookup:
            matched_positions[i] = exact_lookup[key]
            scores[i] = 100
            types[i] = "exact"
        elif key.replace("|", "").strip():
            pending.append((i, bank_buckets[i], bank_fuzzy[i]))
        # else: empty key, leave as 'none'

    # Pass 2: resolve each pending row to a candidate OEM-position set.
    # Cache bucket fuzzy-fallback so identical missing buckets only resolve once.
    bucket_resolution: dict[str, Tuple[int, ...]] = {}
    groups: dict[Tuple[int, ...], List[Tuple[int, str]]] = {}

    for bank_pos, bank_bucket, fq in pending:
        if bank_bucket in bucket_to_positions:
            candidates: Tuple[int, ...] = tuple(bucket_to_positions[bank_bucket])
        elif n_pairs > 1:
            cached = bucket_resolution.get(bank_bucket)
            if cached is None:
                fuzzy_buckets = process.extract(
                    bank_bucket, unique_buckets, scorer=fuzz.ratio,
                    limit=3, score_cutoff=bucket_threshold,
                )
                merged: List[int] = []
                for m in fuzzy_buckets:
                    merged.extend(bucket_to_positions[m[0]])
                cached = tuple(merged)
                bucket_resolution[bank_bucket] = cached
            candidates = cached
        else:
            candidates = tuple(range(n_oem))

        if candidates:
            groups.setdefault(candidates, []).append((bank_pos, fq))

    # Pass 3: batched fuzzy scoring per candidate set with rapidfuzz.cdist
    # (multi-threaded C). All bank rows hitting the same candidate set get
    # scored in one call.
    for candidates_tuple, items in groups.items():
        candidate_strs = [oem_fuzzy[p] for p in candidates_tuple]
        bank_queries = [fq for _, fq in items]

        score_matrix = process.cdist(
            bank_queries, candidate_strs,
            scorer=fuzz.token_set_ratio,
            workers=-1, dtype=np.uint8,
        )

        best_cols = score_matrix.argmax(axis=1)
        best_scores = score_matrix.max(axis=1)

        for (bank_pos, _), col, sc in zip(items, best_cols, best_scores):
            sc_int = int(sc)
            scores[bank_pos] = sc_int
            if sc_int >= threshold:
                matched_positions[bank_pos] = int(candidates_tuple[int(col)])
                types[bank_pos] = "fuzzy"

    # Build output: pull matched OEM rows in one batched iloc call, then blank
    # out unmatched rows in a single vectorized assignment.
    safe_positions = [p if p is not None else 0 for p in matched_positions]
    oem_export = oem_reset.iloc[safe_positions].reset_index(drop=True).copy()
    matched_mask = np.fromiter((p is not None for p in matched_positions),
                               dtype=bool, count=n_bank)
    if not matched_mask.all():
        oem_export.iloc[~matched_mask] = ""
    oem_export.columns = [f"{oem_prefix}{c}" for c in oem_export.columns]
    oem_export["match_score"] = scores
    oem_export["match_type"] = types

    return pd.concat([bank_reset.reset_index(drop=True), oem_export], axis=1)


def summarize(result: pd.DataFrame) -> dict:
    total = len(result)
    exact = int((result["match_type"] == "exact").sum())
    fuzzy = int((result["match_type"] == "fuzzy").sum())
    return {
        "total": total,
        "exact": exact,
        "fuzzy": fuzzy,
        "unmatched": total - exact - fuzzy,
    }


# ---------------------------------------------------------------------------
# Match status: classify rows into quality tiers for review
# ---------------------------------------------------------------------------

STATUS_EXACT = "Exact match"
STATUS_CONFIDENT = "Confident matches"
STATUS_PROBABLE = "Probable matches"
STATUS_REVIEW = "Needs review"
STATUS_NO_MATCH = "No match"

STATUS_ORDER = [STATUS_EXACT, STATUS_CONFIDENT, STATUS_PROBABLE, STATUS_REVIEW, STATUS_NO_MATCH]


def assign_status(score: int, match_type: str,
                  confident: int = 95, probable: int = 85, review: int = 70) -> str:
    """Classify a matched row into one of the friendly status labels.

    Exact matches always get STATUS_EXACT. For everything else (including
    type="none" rows that have a best-effort score recorded) the status is
    assigned purely by score, so borderline cases that didn't meet the accept
    threshold still surface for review.
    """
    if match_type == "exact":
        return STATUS_EXACT
    s = int(score) if score is not None else 0
    if s >= confident:
        return STATUS_CONFIDENT
    if s >= probable:
        return STATUS_PROBABLE
    if s >= review:
        return STATUS_REVIEW
    return STATUS_NO_MATCH


def add_status_column(df: pd.DataFrame,
                      confident: int = 95, probable: int = 85, review: int = 70) -> pd.DataFrame:
    df = df.copy()
    s = pd.to_numeric(df["match_score"], errors="coerce").fillna(0).astype(int)
    t = df["match_type"]
    status = pd.Series([STATUS_NO_MATCH] * len(df), index=df.index)
    status[s >= review] = STATUS_REVIEW
    status[s >= probable] = STATUS_PROBABLE
    status[s >= confident] = STATUS_CONFIDENT
    status[t == "exact"] = STATUS_EXACT
    df["match_status"] = status.values
    return df


def summarize_statuses(df: pd.DataFrame,
                       confident: int = 95, probable: int = 85, review: int = 70) -> dict:
    statused = add_status_column(df, confident=confident, probable=probable, review=review)
    counts = {s: int((statused["match_status"] == s).sum()) for s in STATUS_ORDER}
    counts["total"] = len(statused)
    return counts


def write_status_excel(df: pd.DataFrame, path,
                       confident: int = 95, probable: int = 85, review: int = 70) -> None:
    """Write a multi-sheet xlsx: 'Combined Master' + one sheet per match status."""
    statused = add_status_column(df, confident=confident, probable=probable, review=review)
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        statused.to_excel(writer, sheet_name="Combined Master", index=False)
        for status in STATUS_ORDER:
            sub = statused[statused["match_status"] == status]
            if sub.empty:
                sub = pd.DataFrame(columns=statused.columns)
            sub.to_excel(writer, sheet_name=status, index=False)
