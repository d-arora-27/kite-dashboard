import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

import analytics
import db
import sync

st.set_page_config(
    page_title="Swing Slot Attribution Dashboard",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Dark-mode financial terminal styling
st.markdown(
    """
    <style>
    .stApp { background-color: #0e1117; color: #e6edf3; }
    [data-testid="stMetricValue"] { font-size: 1.5rem; font-weight: 700; }
    .alert-banner {
        background: rgba(255, 166, 0, 0.12);
        border: 1px solid #f59e0b;
        border-radius: 8px;
        padding: 12px 16px;
        margin-bottom: 14px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# Initialize DB & seed demo data on first run
db.init_db()
conn = db.get_connection()

# --- Sidebar ---
with st.sidebar:
    st.title("⚙️ Terminal Controls")
    data_mode = st.radio("Data Source", ["Demo Data", "Live Kite API"], index=0)

    if data_mode == "Demo Data":
        db.seed_demo_data()
        if st.button("🔄 Reset Demo Dataset"):
            db.seed_demo_data(force=True)
            st.success("Demo dataset reset.")
            st.rerun()
    else:
        if st.button("🔄 Sync from Kite", type="primary"):
            res = sync.sync_from_kite(conn)
            if res["ok"]:
                st.success(res["message"])
            else:
                st.error(res["message"])

    last_sync_row = conn.execute("SELECT value FROM app_meta WHERE key = 'last_sync'").fetchone()
    st.caption(f"Last Sync: {last_sync_row['value'] if last_sync_row else 'Never'}")

    with st.expander("🔑 Kite Connect Auth Helper"):
        kite = sync.get_kite_client()
        if kite:
            st.success("Kite credentials loaded from environment.")
        else:
            st.info("Add `KITE_API_KEY`, `KITE_API_SECRET`, and `KITE_ACCESS_TOKEN` to `.env` for live read-only sync.")
        st.markdown(
            "1. Generate daily `request_token` via Kite login URL.\n"
            "2. Exchange it for `access_token` using `kite.generate_session()`.\n"
            "3. Update `KITE_ACCESS_TOKEN` in `.env` and switch to **Live Kite API**."
        )

    st.divider()
    regime = st.selectbox("Macro Regime Dial", ["Conservative", "Balanced", "Aggressive"], index=1)
    bucket_filter = st.selectbox("Bucket Filter", ["All", "Small Cap", "Mid Cap", "Large Cap"])
    status_filter = st.selectbox("Slot Status Filter", ["All", "OPEN", "PARTIAL", "EMPTY"])

# --- Core Data ---
slot_df = analytics.compute_slot_metrics(conn)
kpis = analytics.compute_portfolio_kpis(conn, slot_df, regime)
bucket_df = analytics.compute_bucket_summary(conn, slot_df, regime)

# Header
st.title("📊 Swing Trading Slot Attribution Terminal")
st.caption(f"Read-only portfolio & slot-level compounding ledger · Regime: **{regime}** · Mode: **{data_mode}**")

# Drift alerts
if kpis["drift_alerts"]:
    st.markdown(
        f"<div class='alert-banner'>⚠️ <b>Regime Drift Alert:</b> {' | '.join(kpis['drift_alerts'])}</div>",
        unsafe_allow_html=True,
    )

# Top KPI Row
c1, c2, c3, c4, c5, c6 = st.columns(6)
c1.metric("Active Portfolio Value", f"₹{kpis['net_value']:,.0f}")
c2.metric("Realized + Unrealized P&L", f"₹{kpis['net_pnl']:,.0f}", f"Realized ₹{kpis['realized_pnl']:,.0f}")
c3.metric("Portfolio XIRR", f"{kpis['xirr_pct']:+.2f}%")
c4.metric("Active Slots", f"{kpis['active_slots']} / {kpis['total_slots']}")
c5.metric("Avg Slot Utilization", f"{kpis['avg_utilization_pct']:.1f}%")
c6.metric("Closed Win Rate", f"{kpis['win_rate_pct']:.1f}%")

# Action Required Banner (Unassigned BUYs)
unassigned = pd.read_sql_query(
    "SELECT * FROM kite_trades_raw WHERE transaction_type = 'BUY' AND processed = 0 ORDER BY fill_timestamp DESC",
    conn,
)
empty_slots = slot_df[slot_df["status"] == "EMPTY"]["slot_id"].tolist()

if not unassigned.empty:
    with st.container(border=True):
        st.subheader("🚨 Action Required: Assign New Trades to Empty Slots")
        for _, tr in unassigned.iterrows():
            col_info, col_sel, col_btn = st.columns([4, 2, 1])
            col_info.markdown(
                f"**{tr['symbol']}** · {int(tr['qty'])} qty @ ₹{tr['avg_price']:.2f} · `{tr['fill_timestamp'][:10]}`"
            )
            chosen_slot = col_sel.selectbox(
                "Target Slot",
                options=empty_slots if empty_slots else ["No EMPTY slots"],
                key=f"sel_{tr['trade_id']}",
                label_visibility="collapsed",
            )
            if col_btn.button("Assign", key=f"btn_{tr['trade_id']}", disabled=not empty_slots):
                ok, msg = sync.assign_trade_to_slot(conn, tr["trade_id"], chosen_slot)
                if ok:
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)

# Apply filters for views
filtered = slot_df.copy()
if bucket_filter != "All":
    filtered = filtered[filtered["bucket"] == bucket_filter]
if status_filter != "All":
    filtered = filtered[filtered["status"] == status_filter]

# Tabs
tab1, tab2, tab3, tab4 = st.tabs([
    "🏆 Slot Leaderboard",
    "📈 Regime & Bucket Analytics",
    "🛡️ Open Positions & Risk",
    "📥 Tradebook / CSV Backfill",
])

# --- TAB 1: Slot Leaderboard ---
with tab1:
    display_cols = [
        "slot_id", "bucket", "status", "current_symbol", "cycles_total",
        "current_return_pct", "simple_sum_pct", "compounded_pct",
        "annualized_pace_pct", "occupied_days", "idle_days", "utilization_pct",
    ]
    st.dataframe(
        filtered[display_cols].rename(
            columns={
                "slot_id": "Slot",
                "bucket": "Bucket",
                "status": "Status",
                "current_symbol": "Ticker",
                "cycles_total": "Cycles",
                "current_return_pct": "Cur Ret %",
                "simple_sum_pct": "Simple Sum %",
                "compounded_pct": "Compounded %",
                "annualized_pace_pct": "Ann. Pace %",
                "occupied_days": "Occupied d",
                "idle_days": "Idle d",
                "utilization_pct": "Util %",
            }
        ),
        use_container_width=True,
        hide_index=True,
        column_config={
            "Cur Ret %": st.column_config.NumberColumn(format="%+.2f%%"),
            "Simple Sum %": st.column_config.NumberColumn(format="%+.2f%%"),
            "Compounded %": st.column_config.NumberColumn(format="%+.2f%%"),
            "Ann. Pace %": st.column_config.NumberColumn(format="%+.2f%%"),
            "Util %": st.column_config.ProgressColumn(min_value=0, max_value=100, format="%.1f%%"),
        },
    )

    st.divider()
    sel_slot = st.selectbox("Inspect Full Cycle History for Slot:", slot_df["slot_id"].tolist(), index=3)
    s_meta = slot_df[slot_df["slot_id"] == sel_slot].iloc[0]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric(f"{sel_slot} Simple Sum", f"{s_meta['simple_sum_pct']:+.2f}%")
    m2.metric(f"{sel_slot} Compounded", f"{s_meta['compounded_pct']:+.2f}%")
    m3.metric(f"{sel_slot} Occupied / Idle", f"{int(s_meta['occupied_days'])}d / {int(s_meta['idle_days'])}d")
    m4.metric(f"{sel_slot} Annualized Pace", f"{s_meta['annualized_pace_pct']:+.2f}%")

    hist_df = pd.read_sql_query(
        "SELECT symbol, entry_date, exit_date, initial_qty, remaining_qty, avg_entry_price, realized_pnl, unrealized_pnl, cycle_return_pct, days_held, status FROM slot_cycles WHERE slot_id = ? ORDER BY entry_date ASC",
        conn,
        params=(sel_slot,),
    )
    st.dataframe(hist_df, use_container_width=True, hide_index=True)

# --- TAB 2: Regime & Bucket Analytics ---
with tab2:
    col_l, col_r = st.columns(2)
    with col_l:
        fig_slots = go.Figure(
            data=[
                go.Bar(name="Actual Active Slots", x=bucket_df["Bucket"], y=bucket_df["Actual Active Slots"], marker_color="#3b82f6"),
                go.Bar(name=f"{regime} Target Slots", x=bucket_df["Bucket"], y=bucket_df["Regime Target Slots"], marker_color="#f59e0b"),
            ]
        )
        fig_slots.update_layout(title="Active Slots vs. Regime Target", barmode="group", template="plotly_dark", height=380)
        st.plotly_chart(fig_slots, use_container_width=True)

    with col_r:
        fig_ret = go.Figure(
            data=[
                go.Bar(name="Avg Compounded Return %", x=bucket_df["Bucket"], y=bucket_df["Avg Compounded Return %"], marker_color="#10b981"),
                go.Bar(name="Target Return %", x=bucket_df["Bucket"], y=bucket_df["Target Return %"], marker_color="#6366f1"),
            ]
        )
        fig_ret.update_layout(title="Bucket Return vs. Target Benchmark", barmode="group", template="plotly_dark", height=380)
        st.plotly_chart(fig_ret, use_container_width=True)

    st.dataframe(bucket_df, use_container_width=True, hide_index=True)

# --- TAB 3: Open Positions & Risk View ---
with tab3:
    open_df = pd.read_sql_query(
        """
        SELECT c.slot_id, s.bucket, c.symbol, c.entry_date, c.days_held,
               c.remaining_qty, c.avg_entry_price, c.invested_value,
               c.realized_pnl, c.unrealized_pnl, c.cycle_return_pct,
               s.target_annual_pct, s.stop_loss_pct, c.status
        FROM slot_cycles c
        JOIN slots s ON c.slot_id = s.slot_id
        WHERE c.status IN ('OPEN', 'PARTIAL')
        ORDER BY c.days_held DESC
        """,
        conn,
    )
    if open_df.empty:
        st.info("No open positions.")
    else:
        open_df["aging_alert"] = open_df["days_held"].apply(lambda d: "⚠️ >90d" if d > 90 else "OK")
        open_df["dist_to_target"] = (open_df["target_annual_pct"] - open_df["cycle_return_pct"]).round(2)
        open_df["dist_to_sl"] = (open_df["cycle_return_pct"] - open_df["stop_loss_pct"]).round(2)
        st.dataframe(open_df, use_container_width=True, hide_index=True)

        fig_pnl = px.bar(
            open_df,
            x="symbol",
            y=["realized_pnl", "unrealized_pnl"],
            title="Realized vs. Unrealized P&L (Open & Partial Slots)",
            template="plotly_dark",
            barmode="stack",
        )
        st.plotly_chart(fig_pnl, use_container_width=True)

# --- TAB 4: Tradebook / CSV Backfill ---
with tab4:
    st.subheader("Upload Zerodha Console Tradebook CSV")
    uploaded = st.file_uploader("Required columns: symbol, trade_type, quantity, price, trade_date, trade_id", type=["csv"])
    if uploaded is not None:
        df_csv = pd.read_csv(uploaded)
        if st.button("Import & Reconcile CSV"):
            res = sync.import_tradebook_csv(conn, df_csv)
            if res["ok"]:
                st.success(res["message"])
                st.rerun()
            else:
                st.error(res["message"])

    st.subheader("Raw Trade Sync Log (`kite_trades_raw`)")
    raw_df = pd.read_sql_query("SELECT * FROM kite_trades_raw ORDER BY fill_timestamp DESC LIMIT 200", conn)
    st.dataframe(raw_df, use_container_width=True, hide_index=True)
