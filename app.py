from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd
import streamlit as st

st.set_page_config(page_title="Zenalyst Mini MIS", page_icon="📊", layout="wide")
st.title("Mini MIS Dashboard")
st.caption("SAP · Tally · Bank reconciliation | Figures are read from the generated output files.")

folder_text = st.sidebar.text_input("Output folder", value=os.getenv("MIS_OUTPUT_DIR", "output"))
folder = Path(folder_text).expanduser()
summary_path = folder / "mis_summary.json"
exceptions_path = folder / "exceptions.csv"
matches_path = folder / "matches.csv"

if not summary_path.exists():
    st.info(f"No MIS output found at `{summary_path}`. Run `./run --input <csv-folder> --output {folder}` first.")
    st.stop()

summary = json.loads(summary_path.read_text(encoding="utf-8"))
months = sorted(summary)
if not months:
    st.warning("The summary contains no months.")
    st.stop()
selected = st.sidebar.selectbox("Reporting month", months, index=len(months) - 1)
values = summary[selected]

st.subheader(f"CFO overview · {selected}")
cols = st.columns(4)
cols[0].metric("Revenue (net)", f"₹{values['revenue']:,.2f}")
cols[1].metric("Expenses (net)", f"₹{values['expenses']:,.2f}")
cols[2].metric("Net cash flow", f"₹{values['net_cash_flow']:,.2f}")
cols[3].metric("Closing bank balance", f"₹{values['closing_bank_balance']:,.2f}")
cols2 = st.columns(3)
cols2[0].metric("Receivables outstanding", f"₹{values['receivables_outstanding']:,.2f}")
cols2[1].metric("Payables outstanding", f"₹{values['payables_outstanding']:,.2f}")
cols2[2].metric("Unreconciled bank lines", f"{values['unreconciled_count']:,}",
                help=f"Amount: ₹{values['unreconciled_amount']:,.2f}")

st.divider()
left, right = st.columns([1.1, 0.9])
with left:
    st.subheader("Monthly trend")
    trend = pd.DataFrame([{"Month": m, **summary[m]} for m in months]).set_index("Month")
    trend = trend[["revenue", "expenses", "net_cash_flow"]]
    st.line_chart(trend)
with right:
    st.subheader("Top 5 vendors")
    vendor_rows = values.get("top_5_vendors", [])
    st.dataframe(pd.DataFrame(vendor_rows, columns=["vendor", "net_amount"]),
                 use_container_width=True, hide_index=True)
    st.caption("Purchase net amount for the selected posting month.")

st.divider()
st.subheader("Exceptions")
if exceptions_path.exists():
    exceptions = pd.read_csv(exceptions_path).fillna("")
    if not exceptions.empty:
        c1, c2 = st.columns(2)
        selected_type = c1.multiselect("Exception type", sorted(exceptions["exception_type"].unique()),
                                       default=sorted(exceptions["exception_type"].unique()))
        selected_source = c2.multiselect("Source", sorted(exceptions["source"].unique()),
                                         default=sorted(exceptions["source"].unique()))
        view = exceptions[exceptions["exception_type"].isin(selected_type) & exceptions["source"].isin(selected_source)]
        st.dataframe(view, use_container_width=True, hide_index=True)
    else:
        st.success("No exceptions in the generated output.")
else:
    st.warning("exceptions.csv is missing from the selected output folder.")

if matches_path.exists():
    with st.expander("Reconciliation links"):
        matches = pd.read_csv(matches_path).fillna("")
        st.caption(f"{len(matches):,} source-to-source links")
        st.dataframe(matches, use_container_width=True, hide_index=True)

st.caption("This dashboard reads the same JSON/CSV files produced by the CLI; it does not recalculate MIS independently.")
