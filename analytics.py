import sqlite3
from datetime import datetime
from typing import Dict, List, Tuple

import pandas as pd


def xirr(cash_flows: List[Tuple[datetime.date, float]]) -> float:
    """Computes annualized XIRR using Newton-Raphson with safe bounds."""
    if len(cash_flows) < 2:
        return 0.0
    amounts = [cf[1] for cf in cash_flows]
    if not (any(a < 0 for a in amounts) and any(a > 0 for a in amounts)):
        return 0.0

    t0 = min(cf[0] for cf in cash_flows)
    times = [(cf[0] - t0).days / 365.0 for cf in cash_flows]

    def npv(rate: float) -> float:
        return sum(a / ((1.0 + rate) ** t) for a, t in zip(amounts, times))

    def d_npv(rate: float) -> float:
        return sum(-t * a / ((1.0 + rate) ** (t + 1.0)) for a, t in zip(amounts, times))

    rate = 0.15
    for _ in range(100):
        val = npv(rate)
        deriv = d_npv(rate)
        if abs(deriv) < 1e-12:
            break
        new_rate = rate - val / deriv
        if new_rate <= -0.99 or new_rate > 10.0:
            break
        if abs(new_rate - rate) < 1e-6:
            return round(new_rate * 100.0, 2)
        rate = new_rate
    return round(rate * 100.0, 2)


def compute_slot_metrics(conn: sqlite3.Connection, window_days: int = 180) -> pd.DataFrame:
    """Computes per-slot compounded return, simple sum, occupied vs. idle days, and annualized pace."""
    slots_df = pd.read_sql_query("SELECT * FROM slots ORDER BY slot_id", conn)
    cycles_df = pd.read_sql_query("SELECT * FROM slot_cycles ORDER BY entry_date ASC", conn)

    rows = []
    for _, s in slots_df.iterrows():
        sid = s["slot_id"]
        sc = cycles_df[cycles_df["slot_id"] == sid]

        closed = sc[sc["status"] == "CLOSED"]
        active = sc[sc["status"].isin(["OPEN", "PARTIAL"])]

        # Returns for compounding (use closed + live open cycle)
        all_rets = sc["cycle_return_pct"].tolist() if not sc.empty else []
        simple_sum = float(sum(all_rets))
        comp = 1.0
        for r in all_rets:
            comp *= (1.0 + r / 100.0)
        compounded_pct = (comp - 1.0) * 100.0 if all_rets else 0.0

        occupied_days = int(sc["days_held"].sum()) if not sc.empty else 0
        eff_window = max(window_days, occupied_days)
        idle_days = max(eff_window - occupied_days, 0)
        utilization_pct = (occupied_days / eff_window * 100.0) if eff_window > 0 else 0.0

        if occupied_days > 0 and comp > 0:
            annualized_pace = ((comp ** (365.0 / occupied_days)) - 1.0) * 100.0
        else:
            annualized_pace = 0.0

        wins = int((closed["cycle_return_pct"] > 0).sum()) if not closed.empty else 0
        losses = int((closed["cycle_return_pct"] <= 0).sum()) if not closed.empty else 0

        cur_symbol = active["symbol"].iloc[-1] if not active.empty else "—"
        cur_ret = float(active["cycle_return_pct"].iloc[-1]) if not active.empty else (
            float(closed["cycle_return_pct"].iloc[-1]) if not closed.empty else 0.0
        )
        cur_invested = float(active["invested_value"].sum()) if not active.empty else 0.0
        cur_days = int(active["days_held"].iloc[-1]) if not active.empty else 0
        realized_pnl = float(sc["realized_pnl"].sum()) if not sc.empty else 0.0
        unrealized_pnl = float(sc["unrealized_pnl"].sum()) if not sc.empty else 0.0

        rows.append(
            {
                "slot_id": sid,
                "bucket": s["bucket"],
                "status": s["status"],
                "current_symbol": cur_symbol,
                "cycles_total": len(sc),
                "cycles_closed": len(closed),
                "wins": wins,
                "losses": losses,
                "current_return_pct": round(cur_ret, 2),
                "simple_sum_pct": round(simple_sum, 2),
                "compounded_pct": round(compounded_pct, 2),
                "annualized_pace_pct": round(annualized_pace, 2),
                "occupied_days": occupied_days,
                "idle_days": idle_days,
                "utilization_pct": round(utilization_pct, 1),
                "cur_invested": round(cur_invested, 2),
                "cur_days_held": cur_days,
                "realized_pnl": round(realized_pnl, 2),
                "unrealized_pnl": round(unrealized_pnl, 2),
                "target_annual_pct": float(s["target_annual_pct"]),
                "stop_loss_pct": float(s["stop_loss_pct"]),
                "notes": s["notes"],
            }
        )

    return pd.DataFrame(rows)


def compute_portfolio_kpis(conn: sqlite3.Connection, slot_df: pd.DataFrame, regime_name: str) -> Dict[str, object]:
    cycles_df = pd.read_sql_query("SELECT * FROM slot_cycles", conn)
    regime = conn.execute("SELECT * FROM regime_config WHERE regime_name = ?", (regime_name,)).fetchone()

    total_invested = float(cycles_df["invested_value"].sum()) if not cycles_df.empty else 0.0
    active_invested = float(slot_df["cur_invested"].sum())
    realized_pnl = float(cycles_df["realized_pnl"].sum()) if not cycles_df.empty else 0.0
    unrealized_pnl = float(cycles_df["unrealized_pnl"].sum()) if not cycles_df.empty else 0.0
    net_pnl = realized_pnl + unrealized_pnl
    net_value = active_invested + unrealized_pnl

    closed = cycles_df[cycles_df["status"] == "CLOSED"]
    win_rate = (float((closed["cycle_return_pct"] > 0).sum()) / len(closed) * 100.0) if not closed.empty else 0.0

    # Build XIRR cash flows across all cycles
    today = datetime.now().date()
    cfs: List[Tuple[datetime.date, float]] = []
    for _, c in cycles_df.iterrows():
        entry_dt = datetime.fromisoformat(str(c["entry_date"])[:10]).date()
        inv = float(c["invested_value"])
        cfs.append((entry_dt, -inv))
        if c["status"] == "CLOSED" and c["exit_date"]:
            exit_dt = datetime.fromisoformat(str(c["exit_date"])[:10]).date()
            cfs.append((exit_dt, inv + float(c["realized_pnl"])))
        else:
            cfs.append((today, inv + float(c["realized_pnl"]) + float(c["unrealized_pnl"])))

    portfolio_xirr = xirr(cfs)
    active_slots = int(slot_df["status"].isin(["OPEN", "PARTIAL"]).sum())
    avg_util = float(slot_df["utilization_pct"].mean()) if not slot_df.empty else 0.0

    # Regime drift alerts
    alerts = []
    if regime:
        total_slots = len(slot_df) or 30
        targets = {
            "Small Cap": (regime["small_cap_target_slots"], regime["small_target_pct"]),
            "Mid Cap": (regime["mid_cap_target_slots"], regime["mid_target_pct"]),
            "Large Cap": (regime["large_cap_target_slots"], regime["large_target_pct"]),
        }
        for bucket, (t_slots, _) in targets.items():
            actual_active = int(((slot_df["bucket"] == bucket) & (slot_df["status"].isin(["OPEN", "PARTIAL"]))).sum())
            actual_pct = (actual_active / active_slots * 100.0) if active_slots > 0 else 0.0
            target_pct = (t_slots / total_slots * 100.0)
            if abs(actual_pct - target_pct) >= 8.0:
                alerts.append(f"{bucket} active weight at {actual_pct:.0f}% vs. {target_pct:.0f}% {regime_name} target")

    return {
        "total_invested": round(total_invested, 2),
        "active_invested": round(active_invested, 2),
        "net_value": round(net_value, 2),
        "realized_pnl": round(realized_pnl, 2),
        "unrealized_pnl": round(unrealized_pnl, 2),
        "net_pnl": round(net_pnl, 2),
        "xirr_pct": portfolio_xirr,
        "win_rate_pct": round(win_rate, 1),
        "active_slots": active_slots,
        "total_slots": len(slot_df),
        "avg_utilization_pct": round(avg_util, 1),
        "drift_alerts": alerts,
    }


def compute_bucket_summary(conn: sqlite3.Connection, slot_df: pd.DataFrame, regime_name: str) -> pd.DataFrame:
    regime = conn.execute("SELECT * FROM regime_config WHERE regime_name = ?", (regime_name,)).fetchone()
    target_map = {
        "Small Cap": (regime["small_cap_target_slots"], regime["small_target_pct"]),
        "Mid Cap": (regime["mid_cap_target_slots"], regime["mid_target_pct"]),
        "Large Cap": (regime["large_cap_target_slots"], regime["large_target_pct"]),
    }
    rows = []
    for bucket in ["Small Cap", "Mid Cap", "Large Cap"]:
        bdf = slot_df[slot_df["bucket"] == bucket]
        t_slots, t_ret = target_map[bucket]
        rows.append(
            {
                "Bucket": bucket,
                "Actual Active Slots": int(bdf["status"].isin(["OPEN", "PARTIAL"]).sum()),
                "Total Slots": len(bdf),
                "Regime Target Slots": int(t_slots),
                "Avg Compounded Return %": round(float(bdf["compounded_pct"].mean()), 2) if not bdf.empty else 0.0,
                "Target Return %": float(t_ret),
                "Realized + Unrealized P&L": round(float(bdf["realized_pnl"].sum() + bdf["unrealized_pnl"].sum()), 2),
            }
        )
    return pd.DataFrame(rows)
