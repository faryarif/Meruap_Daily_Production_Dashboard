"""Daily Production & Well Map Dashboard."""
from datetime import datetime
import pandas as pd
import streamlit as st
from access_control import render_app_header, require_access
from charts import apply_dark_layout, make_well_history_multi_fig, make_field_totals_bar, make_injection_trend_fig, make_production_trend_fig, make_status_pie, make_top_wells_bar, make_trend_fig, make_water_cut_trend_fig, make_well_history_fig
from constants import APP_TITLE, DATA_PROD_COLS, LOCATION_HEAD_COLS, PAGE_ICON
from database import read_decline_window, read_all_layer_snapshot, read_daily_trend, read_snapshot, read_locations, read_well_history
from helpers import enrich_with_locations, filter_by_field, field_options, missing_coordinate_aliases
from maps import make_well_map
from metrics import calculate_daily_changes, calculate_kpis
from styles import inject_styles
from historical_uploader import render_wds_uploader
from decline_review import build_review, render_decline_review
from water_cut_alerts import assess_water_cut
from well_standings import render_well_standings


def render_decline_contributors(trend, locations, selected_date, field, options, selection_key):
    """Show the ranked oil-decline chart and return its lowest decline well metadata."""
    import plotly.express as px

    try:
        with st.spinner("Preparing oil decline contributors..."):
            review = build_review(
                read_decline_window(selected_date), trend, locations, selected_date, field
            )
    except Exception as exc:
        st.caption(f"Top 10 oil decline contributors unavailable: {exc}")
        return

    declined = (
        review["wells"].loc[review["wells"]["Change BOPD"] < 0]
        .nsmallest(10, "Change BOPD")
        .sort_values("Change BOPD", ascending=False)
    )
    if declined.empty:
        st.caption("No comparable wells show an oil decline in this review window.")
        return None

    fig = px.bar(
        declined,
        x="Well",
        y="Change BOPD",
        color_discrete_sequence=["#ef4444"],
    )
    fig.update_traces(
        hovertemplate="Well=%{x}<br>Change in average oil=%{y:,.1f} BOPD<extra></extra>"
    )
    apply_dark_layout(fig, 390)
    fig.update_layout(
        xaxis=dict(title=None, categoryorder="array", categoryarray=declined["Well"].tolist()),
        yaxis=dict(title="Change in average oil (BOPD)", tickformat=",.1f", autorange="reversed", rangemode="tozero"),
    )
    event = st.plotly_chart(
        fig,
        use_container_width=True,
        key=f"decline_contributors_selection_{selection_key}",
        on_select="rerun",
        selection_mode="points",
    )
    point_indices = event.selection.point_indices
    if point_indices:
        point_index = point_indices[0]
        if 0 <= point_index < len(declined):
            clicked_well = str(declined.iloc[point_index]["Well"])
            if clicked_well in options:
                st.session_state["well_decline_selected_well"] = clicked_well
                st.session_state["well_decline_selection_key"] = selection_key
    st.caption("Click a bar to use that well in the trend below.")
    return {
        "well": declined.iloc[-1]["Well"],
        "change_bopd": float(declined.iloc[-1]["Change BOPD"]),
        "end": review["end"],
    }


def calculate_well_alerts(current_df, previous_df, water_cut_assessments):
    """Return actionable per-well alerts for the selected snapshot."""
    columns = ["Severity", "Alert", "Well", "Field", "Oil", "Gas", "Water", "Oil Change", "Water Change", "Water Cut %", "WC Mean %", "WC Std Dev (pp)", "WC Effective Sigma (pp)", "WC Score", "Baseline Days", "WC Watch Limit %", "WC Warning Limit %"]
    current = current_df.copy() if current_df is not None else pd.DataFrame()
    previous = previous_df.copy() if previous_df is not None else pd.DataFrame()

    for df in (current, previous):
        for column in ["ALIAS", "field", "OIL", "GAS", "WATER", "water_cut_pct"]:
            if column not in df.columns:
                df[column] = 0 if column not in ["ALIAS", "field"] else ""

    current = current.drop_duplicates(subset=["ALIAS"]).set_index("ALIAS", drop=False)
    previous = previous.drop_duplicates(subset=["ALIAS"]).set_index("ALIAS", drop=False)
    alerts = []

    for alias, row in current.iterrows():
        oil = float(row["OIL"] or 0)
        gas = float(row["GAS"] or 0)
        water = float(row["WATER"] or 0)
        water_cut = float(row["water_cut_pct"] or 0)
        prior_oil = float(previous.at[alias, "OIL"] or 0) if alias in previous.index else None
        prior_water_cut = float(previous.at[alias, "water_cut_pct"] or 0) if alias in previous.index else None
        oil_change = oil - prior_oil if prior_oil is not None else None
        base = {
            "Well": alias,
            "Field": row["field"],
            "Oil": round(oil, 1),
            "Gas": round(gas, 1),
            "Water": round(water, 1),
            "Oil Change": round(oil_change, 1) if oil_change is not None else None,
        }

        if prior_oil is not None and prior_oil > 0 and oil == 0:
            alerts.append({"Severity": "Warning", "Alert": "Zero oil production", **base})
        elif prior_oil is not None and prior_oil > 0 and (oil_change / prior_oil) <= -0.30:
            alerts.append({"Severity": "Critical", "Alert": "Oil dropped 30% or more", **base})

        assessment = water_cut_assessments.get(alias, {})
        if assessment.get("severity"):
            threshold = "3" if assessment["severity"] == "Warning" else "2"
            details = {key: value for key, value in assessment.items() if key in columns}
            alerts.append({
                "Severity": assessment["severity"],
                "Alert": f"Water cut above 30-day baseline +{threshold} sigma",
                **base, **details,
            })

    for alias, row in previous.loc[~previous.index.isin(current.index)].iterrows():
        if float(row["OIL"] or 0) > 0:
            alerts.append({
                "Severity": "Watch",
                "Alert": "Missing from selected upload",
                "Well": alias,
                "Field": row["field"],
                "Oil": None,
                "Gas": None,
                "Water": None,
                "Oil Change": None,
            })

    if not alerts:
        return pd.DataFrame(columns=columns)
    severity_order = {"Critical": 0, "Warning": 1, "Watch": 2}
    return (
        pd.DataFrame(alerts).reindex(columns=columns)
        .assign(_order=lambda df: df["Severity"].map(severity_order))
        .sort_values(["_order", "Well", "Alert"])
        .drop(columns="_order")
        .reset_index(drop=True)
    )

st.set_page_config(page_title=APP_TITLE, page_icon=PAGE_ICON, layout="wide", initial_sidebar_state="collapsed")
require_access()
inject_styles(st)
render_app_header("daily")




try:
    locations_df = read_locations()
    trend_df = read_daily_trend()
    dates = sorted(trend_df["date"].dropna().unique(), reverse=True) if not trend_df.empty else []
    wells_df = enrich_with_locations(read_snapshot(dates[0]).drop(columns=["status", "field", "latitude", "longitude"], errors="ignore"), locations_df) if dates else pd.DataFrame(columns=DATA_PROD_COLS + ["status", "field", "latitude", "longitude"])
except Exception as exc:
    st.error(f"Couldn't load dashboard data. Check your Supabase connection/query configuration. Details: {exc}")
    wells_df = pd.DataFrame(columns=DATA_PROD_COLS)
    trend_df = pd.DataFrame()
    locations_df = pd.DataFrame(columns=LOCATION_HEAD_COLS)

if wells_df.empty:
    st.warning("No data yet in Supabase - add rows to the 'ProdWellBasiss' table to see the dashboard.")
    st.stop()

col_title, col_controls = st.columns([3, 2], vertical_alignment="center")
with col_title:
    st.title("Daily Production Dashboard")
with col_controls:
    date_values = [datetime.strptime(d, "%Y-%m-%d").date() for d in dates]
    date_col, field_col = st.columns(2)
    with date_col:
        selected_date = st.date_input("Report Date", value=date_values[0], min_value=date_values[-1], max_value=date_values[0], format="DD/MM/YYYY")
    with field_col:
        field_filter = st.selectbox("Field", field_options(wells_df))
    selected_date_str = selected_date.strftime("%Y-%m-%d")

render_wds_uploader()

display_wells = wells_df if selected_date_str == dates[0] else enrich_with_locations(read_snapshot(selected_date_str).drop(columns=["status", "field", "latitude", "longitude"], errors="ignore"), locations_df)
filtered = filter_by_field(display_wells, field_filter)
reported_totals = pd.to_numeric(display_wells.get("reported_total"), errors="coerce").dropna()
reported_total = float(reported_totals.iloc[0]) if not reported_totals.empty else None
all_layer_wells = filter_by_field(enrich_with_locations(read_all_layer_snapshot(selected_date_str).drop(columns=["status", "field", "latitude", "longitude"], errors="ignore"), locations_df), field_filter)
previous_date_str = (pd.Timestamp(selected_date) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
previous_all_layer_wells = filter_by_field(enrich_with_locations(read_all_layer_snapshot(previous_date_str).drop(columns=["status", "field", "latitude", "longitude"], errors="ignore"), locations_df), field_filter)
water_cut_assessments = {}
water_cut_load_failed = False

kpis = calculate_kpis(filtered)
changes = calculate_daily_changes(trend_df, selected_date)
missing_aliases = missing_coordinate_aliases(display_wells)
if missing_aliases:
    st.warning("These wells have no saved coordinates: " + ", ".join(missing_aliases) + ". Add them to the 'HeaderID' table in Supabase.")

c1, c2, c3, c4, c5, c6 = st.columns(6)
reported_total_delta = (
    f"{changes['reported_total_change']:+,.0f} BOPD vs yesterday"
    if changes["reported_total_change"] is not None
    else None
)
c1.metric(
    "Actual Production",
    f"{reported_total:,.0f} BOPD" if reported_total is not None else "Not uploaded",
    reported_total_delta,
)
c2.metric("Total Oil Production", f"{kpis['total_bopd']:,} BOPD", f"{changes['bopd_change']:+,} BOPD vs yesterday" if changes["bopd_change"] is not None else None)
gas_delta = f"{changes['gas_change']:+,.1f} MCF vs yesterday" if changes["gas_change"] is not None else None
c3.metric("Total Gas Production", f"{kpis['total_gas']:,.1f} MCF", gas_delta)
c4.metric("Total Water Production", f"{kpis['total_water_production']:,} BWPD", f"{changes['water_prod_change']:+,} BWPD vs yesterday" if changes["water_prod_change"] is not None else None)
c5.metric("Total Water Injection", f"{kpis['total_injection']:,} BWPD", f"{changes['injection_change']:+,} BWPD vs yesterday" if changes["injection_change"] is not None else None)
c6.metric("Total Water Source", f"{kpis['total_water_source']:,} BWPD", f"{changes['water_source_change']:+,} BWPD vs yesterday" if changes["water_source_change"] is not None else None)


pie_col, map_col = st.columns([1, 1.3])
with pie_col:
    st.subheader("Status & Field Totals")
    st.plotly_chart(make_status_pie(all_layer_wells), use_container_width=True)
    st.plotly_chart(make_field_totals_bar(all_layer_wells), use_container_width=True)
with map_col:
    st.subheader("Well Map")
    st.plotly_chart(make_well_map(all_layer_wells), use_container_width=True)

st.subheader("Total Production Trend")
if trend_df.empty:
    st.caption("No history yet - upload data to see the trend.")
else:
    trend_agg = trend_df.copy()
    trend_agg["date"] = pd.to_datetime(trend_agg["date"])
    period = st.selectbox(
        "View period",
        ["Year to Date", "1 Year", "3 Years", "5 Years", "10 Years", "All Time"],
        key="total_production_trend_period",
    )
    latest_date = trend_agg["date"].max()
    if period == "Year to Date":
        start_date = latest_date.replace(month=1, day=1)
    elif period == "All Time":
        start_date = trend_agg["date"].min()
    else:
        start_date = latest_date - pd.DateOffset(years=int(period.split()[0]))
    trend_view = trend_agg[trend_agg["date"] >= start_date].copy()

    trend_view["bfpd"] = trend_view["OIL"] + trend_view["WATER"]
    denominator = trend_view["bfpd"].where(trend_view["bfpd"].ne(0))
    trend_view["water_cut_pct"] = (trend_view["WATER"] / denominator * 100).round(1).fillna(0.0)
    oil_tab, liquid_tab, water_cut_tab, gas_tab = st.tabs([
        "BOPD",
        "BFPD / BWPD",
        "Water Cut %",
        "Gas (MCF)",
    ])
    with oil_tab:
        st.plotly_chart(
            make_trend_fig(
                trend_view,
                "OIL",
                "#22c55e",
                "rgba(34,197,94,0.2)",
                "BOPD",
            ),
            use_container_width=True,
        )
    with liquid_tab:
        st.plotly_chart(
            make_production_trend_fig(trend_view, include_oil=False),
            use_container_width=True,
        )
    with water_cut_tab:
        st.plotly_chart(make_water_cut_trend_fig(trend_view), use_container_width=True)
    with gas_tab:
        st.plotly_chart(
            make_trend_fig(
                trend_view,
                "GAS",
                "#f97316",
                "rgba(249,115,22,0.2)",
                "MCF",
            ),
            use_container_width=True,
        )

st.subheader("Injection Rate Trend")
if not trend_df.empty:
    injection_period = st.selectbox(
        "View period",
        ["Year to Date", "1 Year", "3 Years", "5 Years", "10 Years", "All Time"],
        key="injection_rate_trend_period",
    )
    inj_by_date = pd.concat([
        trend_df[["date", "injection_rate"]].assign(status="Injector"),
        trend_df[["date", "water_source_rate"]].assign(status="Water Source").rename(columns={"water_source_rate": "injection_rate"})
    ], ignore_index=True)
    inj_by_date["date"] = pd.to_datetime(inj_by_date["date"])
    latest_injection_date = inj_by_date["date"].max()
    if injection_period == "Year to Date":
        injection_start_date = latest_injection_date.replace(month=1, day=1)
    elif injection_period == "All Time":
        injection_start_date = inj_by_date["date"].min()
    else:
        injection_start_date = latest_injection_date - pd.DateOffset(
            years=int(injection_period.split()[0])
        )
    inj_by_date = inj_by_date[
        (inj_by_date["date"] >= injection_start_date)
        & (inj_by_date["injection_rate"] > 0)
    ].copy()
    if inj_by_date.empty: st.caption("No Injector or Water Source wells found for the selected period.")
    else: st.plotly_chart(make_injection_trend_fig(inj_by_date), use_container_width=True)
else:
    st.caption("No history yet - upload data to see the trend.")

options = filtered["ALIAS"].tolist()
selection_key = f"{selected_date_str}|{field_filter}"
top_col, contributor_col = st.columns(2)
with top_col:
    st.subheader("Top 10 Producing Wells")
    st.plotly_chart(make_top_wells_bar(filtered), use_container_width=True)
with contributor_col:
    st.subheader("Top 10 Oil Decline Contributors")
    decline_info = render_decline_contributors(
        trend_df, locations_df, selected_date_str, field_filter, options, selection_key
    )

st.subheader("Well Decline Trend")
metric_options = {
    "BFPD": ("bfpd", "#eab308", "rgba(234,179,9,0.2)", "BFPD"),
    "BWPD": ("WATER", "#38bdf8", "rgba(56,189,248,0.2)", "BWPD"),
    "BOPD": ("OIL", "#22c55e", "rgba(34,197,94,0.2)", "BOPD"),
    "Water Cut %": ("water_cut_pct", "#38bdf8", "rgba(56,189,248,0.15)", "Water Cut (%)"),
    "Gas (MCF)": ("GAS", "#f97316", "rgba(249,115,22,0.2)", "MCF"),
}

if not options:
    st.caption("No wells to display for this filter.")
else:
    # The contributor chart already computed the review; use its lowest decline well as default.
    if decline_info and decline_info["well"] in options:
        default_well = decline_info["well"]
    else:
        default_well = filtered.sort_values("OIL", ascending=False).iloc[0]["ALIAS"]

    if decline_info and default_well == decline_info["well"]:
        st.caption(
            f"Default well: {default_well} · "
            f"{decline_info['change_bopd']:,.1f} BOPD change · "
            f"review through {decline_info['end']:%d %b %Y}"
        )
    else:
        st.caption(f"Default well: {default_well} · highest oil producer for this filter.")

    if st.session_state.get("well_decline_selection_key") != selection_key:
        st.session_state["well_decline_selection_key"] = selection_key
        st.session_state["well_decline_selected_well"] = default_well

    well_control, period_control, reset_control = st.columns([2, 1, 1])
    with well_control:
        selected_well = st.selectbox(
            "Select a well", options, key="well_decline_selected_well"
        )
    with period_control:
        history_period = st.selectbox(
            "Well history period",
            ["90 Days", "1 Year", "3 Years", "5 Years", "10 Years"],
            index=0,
            key="well_decline_history_period",
        )
    with reset_control:
        def reset_well_decline():
            st.session_state["well_decline_selected_well"] = default_well
            st.session_state["well_decline_selection_key"] = selection_key

        st.button(
            "Reset to auto",
            key="well_decline_reset",
            help="Return to the default decline well for the current report date and field.",
            on_click=reset_well_decline,
        )
    history_end = pd.Timestamp(selected_date).normalize()
    if history_period.endswith("Days"):
        history_start = history_end - pd.Timedelta(
            days=int(history_period.split()[0]) - 1
        )
    else:
        history_start = history_end - pd.DateOffset(
            years=int(history_period.split()[0])
        )

    history_view = None
    try:
        with st.spinner(f"Loading {history_period.lower()} of history for {selected_well}..."):
            well_history = read_well_history(
                selected_well,
                history_start.strftime("%Y-%m-%d"),
                history_end.strftime("%Y-%m-%d"),
            )

        if well_history.empty:
            st.caption(f"No history found for {selected_well} in the selected period.")
        else:
            history_view = well_history.copy()
            history_view["date"] = pd.to_datetime(history_view["date"], errors="coerce")
            history_view = (
                history_view.dropna(subset=["date"])
                .sort_values("date")
                .drop_duplicates("date", keep="last")
                .reset_index(drop=True)
            )

            if history_view.empty:
                st.caption(f"No valid dated history found for {selected_well}.")
            else:
                latest = history_view.iloc[-1]
                prior = history_view.iloc[-2] if len(history_view) > 1 else None
                oil_values = pd.to_numeric(history_view["OIL"], errors="coerce").dropna()
                latest_oil = float(latest.get("OIL", 0) or 0)
                latest_wc = float(latest.get("water_cut_pct", 0) or 0)
                latest_gas = float(latest.get("GAS", 0) or 0)
                latest_oil_delta = (
                    f"{latest_oil - float(prior.get('OIL', 0) or 0):+,.1f} BOPD vs prior record"
                    if prior is not None else None
                )
                wc_delta = (
                    f"{latest_wc - float(prior.get('water_cut_pct', 0) or 0):+,.1f} pp vs prior record"
                    if prior is not None else None
                )
                recent_oil = oil_values.tail(7)
                prior_oil_values = oil_values.iloc[max(0, len(oil_values) - 14):max(0, len(oil_values) - 7)]
                avg_delta = (
                    f"{recent_oil.mean() - prior_oil_values.mean():+,.1f} BOPD vs prior 7 records"
                    if not recent_oil.empty and not prior_oil_values.empty else None
                )

                st.markdown(f"#### {selected_well} · Well performance")
                st.caption(
                    f"Report date: {latest['date']:%d %b %Y} · "
                    f"History range: {history_view['date'].iloc[0]:%d %b %Y} – {latest['date']:%d %b %Y}"
                )
                card1, card2, card3, card4 = st.columns(4)
                card1.metric("Latest Oil Rate", f"{latest_oil:,.1f} BOPD", latest_oil_delta)
                card2.metric(
                    "7-record Avg Oil",
                    f"{recent_oil.mean():,.1f} BOPD" if not recent_oil.empty else "—",
                    avg_delta,
                )
                card3.metric("Latest Water Cut", f"{latest_wc:,.1f}%", wc_delta)
                card4.metric("Latest Gas", f"{latest_gas:,.1f} MCF")

    except Exception as exc:
        st.warning(f"Well history unavailable: {exc}")

# Keep metric selection above the graph; well and period controls remain below it.
default_metrics = {"BFPD", "BOPD", "Water Cut %"}
enabled_metrics = st.segmented_control(
    "Metrics",
    options=list(metric_options),
    selection_mode="multi",
    default=[label for label in metric_options if label in default_metrics],
    wrap=True,
    key="well_decline_metrics",
)
if enabled_metrics is None:
    enabled_metrics = []

if history_view is not None and not history_view.empty:
    st.plotly_chart(
        make_well_history_multi_fig(history_view, enabled_metrics),
        use_container_width=True,
    )
    st.caption(
        "Changes compare available records in this selected period; "
        "they show timing and size, not operational cause."
    )

if history_view is not None and not history_view.empty:
    with st.expander("Daily well history table"):
        table = history_view[
            [column for column in ["date", "bfpd", "WATER", "OIL", "water_cut_pct", "GAS"] if column in history_view.columns]
        ].rename(columns={
            "date": "Date",
            "OIL": "Oil (BOPD)",
            "bfpd": "Liquid (BFPD)",
            "WATER": "Water (BWPD)",
            "water_cut_pct": "Water Cut (%)",
            "GAS": "Gas (MCF)",
        })
        table["Date"] = table["Date"].dt.strftime("%d/%m/%Y")
        st.dataframe(table, hide_index=True, use_container_width=True)

render_decline_review(trend_df, locations_df, selected_date_str, field_filter)

st.subheader("Well Alerts")
st.caption(
    "Water cut: previous 30 calendar days, minimum 20 valid days. "
    "Watch > mean +2 sigma; Warning > mean +3 sigma. "
    "Effective sigma has a 0.1 percentage-point floor. "
    "Zero-liquid, invalid and duplicate well/day records are excluded."
)
load_water_cut_review = st.checkbox(
    "Load water-cut review",
    value=False,
    key="show_water_cut_review",
)
if load_water_cut_review:
    try:
        with st.spinner("Loading water-cut history..."):
            alert_history = read_decline_window(
                selected_date_str,
                tuple(sorted(all_layer_wells["ALIAS"].dropna().astype(str).unique())),
            )
        water_cut_assessments = assess_water_cut(
            alert_history.to_dict("records"),
            selected_date_str,
            all_layer_wells["ALIAS"].dropna().unique(),
        )
    except Exception:
        water_cut_load_failed = True

well_alerts = calculate_well_alerts(
    all_layer_wells, previous_all_layer_wells, water_cut_assessments
)

# Floating AI assistant: uses only data already loaded on this page.
st.markdown(
    """
    <style>
    div.st-key-dashboard_ai_popup { position: fixed; left: 50%; bottom: 1.1rem; transform: translateX(-50%); z-index: 10000; width: auto; }
    div.st-key-dashboard_ai_popup > div[data-testid="stPopover"] > button { border-radius: 999px; min-height: 3rem; box-shadow: 0 4px 16px rgba(0,0,0,.25); }
    </style>
    """,
    unsafe_allow_html=True,
)
with st.popover(
    "Tanya AI",
    icon=":material/smart_toy:",
    type="primary",
    key="dashboard_ai_popup",
):
    from dashboard_assistant import (
        answer_dashboard_question,
        build_dashboard_context,
        is_assistant_configured,
    )

    assistant_messages = st.session_state.setdefault("dashboard_ai_messages", [])
    if not is_assistant_configured():
        st.caption("OpenRouter belum dikonfigurasi. Tambahkan API key di Streamlit Secrets untuk mulai bertanya.")
    else:
        st.caption("Jawaban menggunakan konteks dashboard yang sedang tampil. Data dikirim ke OpenRouter untuk diproses.")

    for chat_message in assistant_messages[-12:]:
        with st.chat_message(chat_message["role"]):
            st.markdown(chat_message["content"])

    with st.form("dashboard_ai_chat_form", clear_on_submit=True):
        user_question = st.text_input(
            "Tulis pertanyaan",
            placeholder="Contoh: sumur mana yang paling banyak turun?",
            label_visibility="collapsed",
        )
        submitted = st.form_submit_button("Kirim", type="primary", use_container_width=True)

    if submitted and user_question.strip():
        question = user_question.strip()
        assistant_messages.append({"role": "user", "content": question})
        context = build_dashboard_context(
            selected_date_str,
            field_filter,
            reported_total,
            kpis,
            changes,
            trend_df,
            filtered,
            well_alerts,
        )
        try:
            with st.spinner("Menyiapkan jawaban..."):
                reply = answer_dashboard_question(question, assistant_messages[:-1], context)
        except Exception:
            reply = "Saya belum bisa menghubungi OpenRouter. Periksa konfigurasi API key, model, dan koneksi aplikasi."
        assistant_messages.append({"role": "assistant", "content": reply})
        del assistant_messages[:-20]
        st.rerun()

if load_water_cut_review and water_cut_load_failed:
    st.warning("Water-cut assessment unavailable: history could not be loaded. Oil alerts remain available.")
elif load_water_cut_review and water_cut_assessments:
    assessed = sum(item["WC Status"] == "Assessed" for item in water_cut_assessments.values())
    st.caption(f"Water-cut coverage: {assessed}/{len(water_cut_assessments)} wells assessed.")
    excluded = [
        {"Well": alias, "Reason": item["WC Status"], "Valid baseline days": item["Baseline Days"]}
        for alias, item in water_cut_assessments.items()
        if item["WC Status"] not in {"Assessed", "Current data valid"}
    ]
    if excluded:
        with st.expander("Water-cut data status and exclusions"):
            st.dataframe(pd.DataFrame(excluded), hide_index=True, use_container_width=True)
if not well_alerts.empty:
    st.dataframe(
        well_alerts,
        use_container_width=True,
        hide_index=True,
        column_config={
            "Oil": st.column_config.NumberColumn("Oil (BOPD)", format="%.1f"),
            "Gas": st.column_config.NumberColumn("Gas (MCF)", format="%.1f"),
            "Water": st.column_config.NumberColumn("Water (BWPD)", format="%.1f"),
            "Oil Change": st.column_config.NumberColumn("Oil Change vs Yesterday", format="%+.1f"),
            "Water Change": st.column_config.NumberColumn("Water Change vs Yesterday (BWPD)", format="%+.1f"),
            **{name: st.column_config.NumberColumn(name, format="%.1f") for name in [
                "Water Cut %", "WC Mean %", "WC Std Dev (pp)", "WC Effective Sigma (pp)",
                "WC Score", "WC Watch Limit %", "WC Warning Limit %"
            ]},
        },
    )

render_well_standings(filtered, selected_date_str, field_filter)
