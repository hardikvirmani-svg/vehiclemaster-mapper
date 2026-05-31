"""Streamlit interface for the vehicle master mapping tool.

Run:
    streamlit run app.py
"""
from __future__ import annotations

from io import BytesIO

import pandas as pd
import streamlit as st

from core import (
    STATUS_CONFIDENT,
    STATUS_EXACT,
    STATUS_NO_MATCH,
    STATUS_ORDER,
    STATUS_PROBABLE,
    STATUS_REVIEW,
    add_status_column,
    load_file_from_buffer,
    map_masters,
    summarize_statuses,
    suggest_oem_column,
)
from normalize import find_column


# ---------------------------------------------------------------------------
# Cached loaders & expensive builders
# ---------------------------------------------------------------------------

class _NamedBytesIO(BytesIO):
    """BytesIO with a `.name` attribute so loaders can sniff the extension."""

    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name


@st.cache_data(show_spinner=False)
def _read_uploaded(file_bytes: bytes, name: str) -> pd.DataFrame:
    """Parse a file once per (bytes, name). Avoids re-reading on every interaction."""
    return load_file_from_buffer(_NamedBytesIO(file_bytes, name))


@st.cache_data(show_spinner=False)
def _build_status_excel_bytes(result_csv: bytes, confident: int, probable: int, review: int) -> bytes:
    """Cache the multi-sheet Excel bytes by (result content, band cutoffs)."""
    df = pd.read_csv(BytesIO(result_csv), dtype=str).fillna("")
    df["match_score"] = pd.to_numeric(df["match_score"], errors="coerce").fillna(0).astype(int)
    buf = BytesIO()
    statused = add_status_column(df, confident=confident, probable=probable, review=review)
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        statused.to_excel(writer, sheet_name="Combined Master", index=False)
        for status in STATUS_ORDER:
            sub = statused[statused["match_status"] == status]
            if sub.empty:
                sub = pd.DataFrame(columns=statused.columns)
            sub.to_excel(writer, sheet_name=status, index=False)
    return buf.getvalue()


def _to_csv_bytes(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False).encode("utf-8")


def _safe_index(columns, value) -> int:
    cols = list(columns)
    return cols.index(value) if value in cols else 0


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

st.set_page_config(page_title="Vehicle Master Mapper", layout="wide")
st.title("Vehicle Master Mapping Tool")
st.caption(
    "Map Master 1 to Master 2 on any set of column conditions. "
    "Exact matches are tried first, then fuzzy matching with a configurable score threshold."
)

c_up1, c_up2 = st.columns(2)
with c_up1:
    bank_file = st.file_uploader(
        "Master 1 file", type=["csv", "xlsx", "xls", "xlsb", "xlsm"], key="bank"
    )
with c_up2:
    oem_file = st.file_uploader(
        "Master 2 file", type=["csv", "xlsx", "xls", "xlsb", "xlsm"], key="oem"
    )

if not (bank_file and oem_file):
    st.info("Upload both files to continue.")
    st.stop()

try:
    bank_df = _read_uploaded(bank_file.getvalue(), bank_file.name)
    oem_df = _read_uploaded(oem_file.getvalue(), oem_file.name)
except Exception as exc:
    st.error(f"Failed to read one of the files: {exc}")
    st.stop()

st.success(f"Loaded {len(bank_df)} Master 1 rows and {len(oem_df)} Master 2 rows.")

bank_cols = list(bank_df.columns)
oem_cols = list(oem_df.columns)

st.subheader("Available columns")
col_lh, col_rh = st.columns(2)
with col_lh:
    st.markdown(f"**Master 1** &nbsp; · &nbsp; {len(bank_cols)} columns")
    st.code("\n".join(bank_cols), language="text")
with col_rh:
    st.markdown(f"**Master 2** &nbsp; · &nbsp; {len(oem_cols)} columns")
    st.code("\n".join(oem_cols), language="text")

with st.expander("Preview Master 1", expanded=False):
    st.dataframe(bank_df.head(20))
with st.expander("Preview Master 2", expanded=False):
    st.dataframe(oem_df.head(20))

st.subheader("Mapping conditions")
st.caption(
    "Each condition pairs one Master 1 column with one Master 2 column. **The first condition is the bucket key** "
    "(used to narrow candidates for fuzzy matching — put the highest-cardinality attribute, e.g. make, first)."
)

auto_pair_defaults = []
for kws in (["make"], ["model"], ["variant"]):
    bc = find_column(bank_cols, kws)
    oc = find_column(oem_cols, kws)
    if bc and oc:
        auto_pair_defaults.append((bc, oc))

num_conditions = st.number_input(
    "Number of conditions", min_value=1, max_value=min(len(bank_cols), len(oem_cols), 20),
    value=max(1, len(auto_pair_defaults) or 1), step=1,
)

column_pairs = []
for i in range(int(num_conditions)):
    row_cols = st.columns([1, 5, 5])
    with row_cols[0]:
        st.markdown(f"**#{i+1}**" + ("  \n*(bucket)*" if i == 0 else ""))

    default_bank = auto_pair_defaults[i][0] if i < len(auto_pair_defaults) else bank_cols[0]
    with row_cols[1]:
        bc = st.selectbox(
            "Master 1 column", bank_cols,
            index=_safe_index(bank_cols, default_bank), key=f"bank_col_{i}",
        )

    if i < len(auto_pair_defaults):
        default_oem = auto_pair_defaults[i][1]
    else:
        default_oem = suggest_oem_column(bc, oem_cols)
    with row_cols[2]:
        oc = st.selectbox(
            "Master 2 column", oem_cols,
            index=_safe_index(oem_cols, default_oem), key=f"oem_col_{i}",
        )

    column_pairs.append((bc, oc))

dup_bank = len({bc for bc, _ in column_pairs}) != len(column_pairs)
dup_oem = len({oc for _, oc in column_pairs}) != len(column_pairs)
if dup_bank or dup_oem:
    st.warning("Some columns are repeated across conditions. That's allowed but usually a mistake.")

st.subheader("Matching options")
opt1, opt2, opt3 = st.columns(3)
with opt1:
    threshold = st.slider(
        "Accept threshold", 50, 100, 70,
        help="Below this fuzzy score, a row's match_type is 'none' (still recorded with best score for review).",
    )
with opt2:
    bucket_threshold = st.slider(
        "Bucket threshold", 50, 100, 70,
        help="Min fuzzy score on the bucket (first) column when the Master 1 value isn't found exactly in Master 2.",
    )
with opt3:
    oem_prefix = st.text_input("Master 2 column prefix", value="master2_")

st.markdown("**Band cutoffs** — split rows across worksheets in the output Excel. Sliding these does NOT re-run matching.")
b1, b2, b3 = st.columns(3)
with b1:
    confident_cut = st.slider("Confident ≥", 80, 100, 95)
with b2:
    probable_cut = st.slider("Probable ≥", 70, 99, 85)
with b3:
    review_cut = st.slider("Needs review ≥", 50, 95, 70)

if not (review_cut <= probable_cut <= confident_cut):
    st.error("Band cutoffs must satisfy: Needs review ≤ Probable ≤ Confident.")
    st.stop()

# A signature for the inputs that *require* re-running map_masters. Band
# cutoffs and filters intentionally do NOT contribute, so changing them is free.
mapping_signature = (
    bank_file.name, oem_file.name,
    len(bank_df), len(oem_df),
    tuple(column_pairs),
    int(threshold), int(bucket_threshold), oem_prefix,
)

run_clicked = st.button("Run mapping", type="primary")
if run_clicked:
    with st.spinner("Matching rows..."):
        try:
            st.session_state["result"] = map_masters(
                bank_df, oem_df,
                column_pairs=column_pairs,
                threshold=threshold,
                bucket_threshold=bucket_threshold,
                oem_prefix=oem_prefix,
            )
            st.session_state["mapping_signature"] = mapping_signature
        except Exception as exc:
            st.error(f"Mapping failed: {exc}")
            st.stop()

# If nothing's been run yet, or settings that affect matching changed since the last run, prompt
if "result" not in st.session_state:
    st.info("Click **Run mapping** to start.")
    st.stop()

if st.session_state.get("mapping_signature") != mapping_signature:
    st.warning("Mapping inputs changed since the last run. Click **Run mapping** to refresh results.")

result: pd.DataFrame = st.session_state["result"]

# Band assignment is cheap (vectorized) and reactive to the cutoff sliders.
stats = summarize_statuses(result, confident=confident_cut, probable=probable_cut, review=review_cut)
m_total, m_exact, m_conf, m_prob, m_review, m_no = st.columns(6)
m_total.metric("Total", stats["total"])
m_exact.metric(STATUS_EXACT, stats[STATUS_EXACT])
m_conf.metric(STATUS_CONFIDENT, stats[STATUS_CONFIDENT])
m_prob.metric(STATUS_PROBABLE, stats[STATUS_PROBABLE])
m_review.metric(STATUS_REVIEW, stats[STATUS_REVIEW])
m_no.metric(STATUS_NO_MATCH, stats[STATUS_NO_MATCH])

result_statused = add_status_column(result, confident=confident_cut, probable=probable_cut, review=review_cut)

st.subheader("Filter results")
status_filter = st.multiselect(
    "Show match status",
    STATUS_ORDER,
    default=STATUS_ORDER,
)
filtered = result_statused[result_statused["match_status"].isin(status_filter)] if status_filter else result_statused
st.dataframe(filtered.head(500), use_container_width=True)
st.caption(f"Showing first 500 of {len(filtered)} filtered rows.")

st.subheader("Download combined file")
st.caption(
    "Excel output is a multi-sheet workbook: 'Combined Master' plus one sheet per match status "
    f"({', '.join(STATUS_ORDER)})."
)

# Cache the Excel/CSV bytes against the current result + cutoffs so download
# buttons don't regenerate on every rerun.
result_csv_for_cache = _to_csv_bytes(result)
excel_bytes = _build_status_excel_bytes(result_csv_for_cache, confident_cut, probable_cut, review_cut)
csv_bytes = _to_csv_bytes(result_statused)

d1, d2 = st.columns(2)
with d1:
    st.download_button(
        "Download Excel (.xlsx) — multi-sheet",
        excel_bytes,
        "combined_master.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
with d2:
    st.download_button(
        "Download CSV (single file with 'match_status' column)",
        csv_bytes,
        "combined_master.csv",
        "text/csv",
    )
