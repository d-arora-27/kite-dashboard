import os
import sqlite3
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import pandas as pd
import yfinance as yf
from dotenv import load_dotenv

load_dotenv()


def get_kite_client():
    """Returns an authenticated read-only KiteConnect instance if credentials exist."""
    api_key = os.getenv("KITE_API_KEY", "").strip()
    access_token = os.getenv("KITE_ACCESS_TOKEN", "").strip()
    if not api_key or not access_token:
        return None
    from kiteconnect import KiteConnect

    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    return kite


def _upsert_raw_trades(conn: sqlite3.Connection, trades: List[dict]) -> int:
    cur = conn.cursor()
    inserted = 0
    for t in trades:
        tid = str(t.get("trade_id", "")).strip()
        if not tid:
            continue
        cur.execute(
            """
            INSERT OR IGNORE INTO kite_trades_raw
            (trade_id, order_id, symbol, exchange, transaction_type, qty, avg_price, fill_timestamp, processed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                tid,
                str(t.get("order_id", "")),
                str(t.get("tradingsymbol") or t.get("symbol", "")).upper().strip(),
                str(t.get("exchange", "NSE")).upper().strip(),
                str(t.get("transaction_type", "")).upper().strip(),
                int(float(t.get("quantity") or t.get("qty", 0))),
                float(t.get("average_price") or t.get("avg_price") or t.get("price", 0.0)),
                str(t.get("fill_timestamp") or t.get("trade_date") or datetime.now().isoformat()),
            ),
        )
        inserted += cur.rowcount
    conn.commit()
    return inserted


def reconcile_trades(conn: sqlite3.Connection) -> Dict[str, int]:
    """Auto-matches unprocessed SELLs/partial trims and add-on BUYs into open slot_cycles."""
    cur = conn.cursor()
    unprocessed = cur.execute(
        "SELECT * FROM kite_trades_raw WHERE processed = 0 ORDER BY fill_timestamp ASC"
    ).fetchall()

    stats = {"sells_matched": 0, "addons_matched": 0, "unassigned_buys": 0}

    for tr in unprocessed:
        sym = tr["symbol"].upper()
        side = tr["transaction_type"].upper()
        qty = int(tr["qty"])
        price = float(tr["avg_price"])
        ts = tr["fill_timestamp"]
        trade_id = tr["trade_id"]
        trade_date = ts[:10]

        open_cycle = cur.execute(
            """
            SELECT * FROM slot_cycles
            WHERE UPPER(symbol) = ? AND status IN ('OPEN', 'PARTIAL')
            ORDER BY entry_date ASC LIMIT 1
            """,
            (sym,),
        ).fetchone()

        if side == "SELL" and open_cycle:
            cid = open_cycle["cycle_id"]
            slot_id = open_cycle["slot_id"]
            rem_qty = int(open_cycle["remaining_qty"])
            avg_entry = float(open_cycle["avg_entry_price"])
            invested = float(open_cycle["invested_value"])
            realized = float(open_cycle["realized_pnl"])

            sold_qty = min(qty, rem_qty)
            new_rem = rem_qty - sold_qty
            new_realized = round(realized + (price - avg_entry) * sold_qty, 2)

            cur.execute(
                "INSERT OR IGNORE INTO cycle_fills (cycle_id, trade_id, transaction_type, qty, price, fill_timestamp) VALUES (?, ?, 'SELL', ?, ?, ?)",
                (cid, trade_id, sold_qty, price, ts),
            )

            if new_rem == 0:
                ret_pct = round((new_realized / invested) * 100.0, 2) if invested > 0 else 0.0
                entry_dt = datetime.fromisoformat(open_cycle["entry_date"][:10])
                exit_dt = datetime.fromisoformat(trade_date)
                days = max((exit_dt - entry_dt).days, 1)
                cur.execute(
                    """
                    UPDATE slot_cycles
                    SET remaining_qty = 0, exit_date = ?, realized_pnl = ?,
                        unrealized_pnl = 0.0, cycle_return_pct = ?, days_held = ?, status = 'CLOSED'
                    WHERE cycle_id = ?
                    """,
                    (trade_date, new_realized, ret_pct, days, cid),
                )
                cur.execute("UPDATE slots SET status = 'EMPTY' WHERE slot_id = ?", (slot_id,))
            else:
                cur.execute(
                    "UPDATE slot_cycles SET remaining_qty = ?, realized_pnl = ?, status = 'PARTIAL' WHERE cycle_id = ?",
                    (new_rem, new_realized, cid),
                )
                cur.execute("UPDATE slots SET status = 'PARTIAL' WHERE slot_id = ?", (slot_id,))

            cur.execute("UPDATE kite_trades_raw SET processed = 1 WHERE trade_id = ?", (trade_id,))
            stats["sells_matched"] += 1

        elif side == "BUY" and open_cycle:
            cid = open_cycle["cycle_id"]
            old_init = int(open_cycle["initial_qty"])
            old_rem = int(open_cycle["remaining_qty"])
            old_avg = float(open_cycle["avg_entry_price"])
            old_inv = float(open_cycle["invested_value"])

            new_init = old_init + qty
            new_rem = old_rem + qty
            new_inv = round(old_inv + qty * price, 2)
            new_avg = round((old_avg * old_rem + price * qty) / new_rem, 2) if new_rem > 0 else price

            cur.execute(
                "INSERT OR IGNORE INTO cycle_fills (cycle_id, trade_id, transaction_type, qty, price, fill_timestamp) VALUES (?, ?, 'BUY', ?, ?, ?)",
                (cid, trade_id, qty, price, ts),
            )
            cur.execute(
                """
                UPDATE slot_cycles
                SET initial_qty = ?, remaining_qty = ?, avg_entry_price = ?, invested_value = ?
                WHERE cycle_id = ?
                """,
                (new_init, new_rem, new_avg, new_inv, cid),
            )
            cur.execute("UPDATE kite_trades_raw SET processed = 1 WHERE trade_id = ?", (trade_id,))
            stats["addons_matched"] += 1

        elif side == "BUY" and not open_cycle:
            stats["unassigned_buys"] += 1

    conn.commit()
    return stats


def assign_trade_to_slot(conn: sqlite3.Connection, trade_id: str, slot_id: str) -> Tuple[bool, str]:
    """1-click assignment of an unprocessed BUY trade into an EMPTY slot."""
    cur = conn.cursor()
    tr = cur.execute("SELECT * FROM kite_trades_raw WHERE trade_id = ? AND processed = 0", (trade_id,)).fetchone()
    if not tr:
        return False, "Trade not found or already processed."
    slot = cur.execute("SELECT * FROM slots WHERE slot_id = ?", (slot_id,)).fetchone()
    if not slot or slot["status"] != "EMPTY":
        return False, f"Slot {slot_id} is not EMPTY."

    qty = int(tr["qty"])
    price = float(tr["avg_price"])
    invested = round(qty * price, 2)
    entry_date = tr["fill_timestamp"][:10]
    days_held = max((datetime.now().date() - datetime.fromisoformat(entry_date).date()).days, 0)

    cur.execute(
        """
        INSERT INTO slot_cycles
        (slot_id, symbol, entry_date, exit_date, initial_qty, remaining_qty,
         avg_entry_price, invested_value, realized_pnl, unrealized_pnl,
         cycle_return_pct, days_held, status)
        VALUES (?, ?, ?, NULL, ?, ?, ?, ?, 0.0, 0.0, 0.0, ?, 'OPEN')
        """,
        (slot_id, tr["symbol"].upper(), entry_date, qty, qty, price, invested, days_held),
    )
    cid = cur.lastrowid
    cur.execute(
        "INSERT OR IGNORE INTO cycle_fills (cycle_id, trade_id, transaction_type, qty, price, fill_timestamp) VALUES (?, ?, 'BUY', ?, ?, ?)",
        (cid, trade_id, qty, price, tr["fill_timestamp"]),
    )
    cur.execute("UPDATE slots SET status = 'OPEN' WHERE slot_id = ?", (slot_id,))
    cur.execute("UPDATE kite_trades_raw SET processed = 1 WHERE trade_id = ?", (trade_id,))
    conn.commit()
    return True, f"Assigned {tr['symbol']} ({qty} @ ₹{price:.2f}) to {slot_id}."


def _fetch_yf_ltp(symbol: str) -> Optional[float]:
    try:
        ticker = yf.Ticker(f"{symbol.upper()}.NS")
        hist = ticker.history(period="5d")
        if not hist.empty:
            return float(hist["Close"].iloc[-1])
    except Exception:
        return None
    return None


def update_live_valuations(conn: sqlite3.Connection, ltp_map: Optional[Dict[str, float]] = None) -> int:
    """Updates unrealized_pnl, days_held, and live cycle_return_pct for OPEN/PARTIAL cycles."""
    cur = conn.cursor()
    open_cycles = cur.execute("SELECT * FROM slot_cycles WHERE status IN ('OPEN', 'PARTIAL')").fetchall()
    updated = 0
    today = datetime.now().date()
    ltp_map = ltp_map or {}

    for c in open_cycles:
        sym = c["symbol"].upper()
        ltp = ltp_map.get(sym)
        if ltp is None:
            ltp = _fetch_yf_ltp(sym)

        entry_dt = datetime.fromisoformat(c["entry_date"][:10]).date()
        days_held = max((today - entry_dt).days, 0)

        if ltp is not None:
            rem_qty = int(c["remaining_qty"])
            avg_entry = float(c["avg_entry_price"])
            invested = float(c["invested_value"])
            realized = float(c["realized_pnl"])
            unrealized = round((ltp - avg_entry) * rem_qty, 2)
            ret_pct = round(((realized + unrealized) / invested) * 100.0, 2) if invested > 0 else 0.0
            cur.execute(
                "UPDATE slot_cycles SET unrealized_pnl = ?, cycle_return_pct = ?, days_held = ? WHERE cycle_id = ?",
                (unrealized, ret_pct, days_held, c["cycle_id"]),
            )
            updated += 1
        else:
            cur.execute("UPDATE slot_cycles SET days_held = ? WHERE cycle_id = ?", (days_held, c["cycle_id"]))

    conn.commit()
    return updated


def sync_from_kite(conn: sqlite3.Connection) -> Dict[str, object]:
    """Pulls read-only trades and holdings LTP from Kite Connect and reconciles into SQLite."""
    kite = get_kite_client()
    if kite is None:
        return {"ok": False, "message": "KITE_API_KEY / KITE_ACCESS_TOKEN not configured in environment."}

    try:
        trades = kite.trades() or []
        holdings = kite.holdings() or []
        ltp_map = {
            str(h.get("tradingsymbol", "")).upper(): float(h.get("last_price", 0.0))
            for h in holdings
            if h.get("tradingsymbol")
        }
        inserted = _upsert_raw_trades(conn, trades)
        rec = reconcile_trades(conn)
        valued = update_live_valuations(conn, ltp_map=ltp_map)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S (Live Kite)")
        conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('last_sync', ?)", (ts,))
        conn.commit()
        return {
            "ok": True,
            "message": f"Synced {inserted} new trade(s), updated {valued} open valuation(s).",
            "stats": rec,
            "timestamp": ts,
        }
    except Exception as exc:
        return {"ok": False, "message": f"Kite sync error: {exc}"}


def import_tradebook_csv(conn: sqlite3.Connection, df: pd.DataFrame) -> Dict[str, object]:
    """Imports Zerodha Console tradebook CSV into kite_trades_raw and runs reconciliation."""
    df = df.copy()
    df.columns = [c.strip().lower() for c in df.columns]
    required = {"symbol", "trade_type", "quantity", "price", "trade_date", "trade_id"}
    missing = required - set(df.columns)
    if missing:
        return {"ok": False, "message": f"Missing required CSV columns: {', '.join(sorted(missing))}"}

    records = []
    for _, row in df.iterrows():
        records.append(
            {
                "trade_id": str(row["trade_id"]).strip(),
                "order_id": str(row.get("order_id", "")),
                "symbol": str(row["symbol"]).upper().strip(),
                "exchange": str(row.get("exchange", "NSE")).upper().strip(),
                "transaction_type": str(row["trade_type"]).upper().strip(),
                "qty": int(float(row["quantity"])),
                "avg_price": float(row["price"]),
                "fill_timestamp": str(row["trade_date"]).strip(),
            }
        )
    inserted = _upsert_raw_trades(conn, records)
    rec = reconcile_trades(conn)
    return {
        "ok": True,
        "message": f"Imported {inserted} new row(s) from CSV. Auto-matched {rec['sells_matched']} SELL(s), {rec['addons_matched']} add-on BUY(s).",
        "stats": rec,
    }
