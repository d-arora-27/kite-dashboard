import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DB_PATH = Path(__file__).parent / "slots_ledger.db"


def get_connection(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: Path = DB_PATH) -> None:
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS slots (
            slot_id TEXT PRIMARY KEY,
            bucket TEXT NOT NULL CHECK(bucket IN ('Small Cap', 'Mid Cap', 'Large Cap')),
            target_annual_pct REAL NOT NULL DEFAULT 25.0,
            stop_loss_pct REAL NOT NULL DEFAULT -10.0,
            status TEXT NOT NULL DEFAULT 'EMPTY' CHECK(status IN ('EMPTY', 'OPEN', 'PARTIAL')),
            notes TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS kite_trades_raw (
            trade_id TEXT PRIMARY KEY,
            order_id TEXT,
            symbol TEXT NOT NULL,
            exchange TEXT DEFAULT 'NSE',
            transaction_type TEXT NOT NULL CHECK(transaction_type IN ('BUY', 'SELL')),
            qty INTEGER NOT NULL,
            avg_price REAL NOT NULL,
            fill_timestamp TEXT NOT NULL,
            processed INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS slot_cycles (
            cycle_id INTEGER PRIMARY KEY AUTOINCREMENT,
            slot_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            entry_date TEXT NOT NULL,
            exit_date TEXT,
            initial_qty INTEGER NOT NULL,
            remaining_qty INTEGER NOT NULL,
            avg_entry_price REAL NOT NULL,
            invested_value REAL NOT NULL,
            realized_pnl REAL NOT NULL DEFAULT 0.0,
            unrealized_pnl REAL NOT NULL DEFAULT 0.0,
            cycle_return_pct REAL NOT NULL DEFAULT 0.0,
            days_held INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL CHECK(status IN ('OPEN', 'PARTIAL', 'CLOSED')),
            FOREIGN KEY (slot_id) REFERENCES slots(slot_id)
        );

        CREATE TABLE IF NOT EXISTS cycle_fills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_id INTEGER NOT NULL,
            trade_id TEXT UNIQUE NOT NULL,
            transaction_type TEXT NOT NULL CHECK(transaction_type IN ('BUY', 'SELL')),
            qty INTEGER NOT NULL,
            price REAL NOT NULL,
            fill_timestamp TEXT NOT NULL,
            FOREIGN KEY (cycle_id) REFERENCES slot_cycles(cycle_id),
            FOREIGN KEY (trade_id) REFERENCES kite_trades_raw(trade_id)
        );

        CREATE TABLE IF NOT EXISTS regime_config (
            regime_name TEXT PRIMARY KEY,
            small_cap_target_slots INTEGER NOT NULL,
            mid_cap_target_slots INTEGER NOT NULL,
            large_cap_target_slots INTEGER NOT NULL,
            small_target_pct REAL NOT NULL,
            mid_target_pct REAL NOT NULL,
            large_target_pct REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )

    # Seed regime configurations idempotently
    regimes = [
        ("Conservative", 4, 10, 16, 22.0, 18.0, 14.0),
        ("Balanced", 8, 12, 10, 28.0, 22.0, 16.0),
        ("Aggressive", 14, 11, 5, 35.0, 25.0, 18.0),
    ]
    cur.executemany(
        """
        INSERT OR IGNORE INTO regime_config (
            regime_name, small_cap_target_slots, mid_cap_target_slots,
            large_cap_target_slots, small_target_pct, mid_target_pct, large_target_pct
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        regimes,
    )

    # Ensure 30 slots exist (S01 - S30)
    existing = cur.execute("SELECT COUNT(*) FROM slots").fetchone()[0]
    if existing == 0:
        slot_rows = []
        for i in range(1, 31):
            sid = f"S{i:02d}"
            if i <= 10:
                bucket, target, sl = "Small Cap", 30.0, -12.0
            elif i <= 20:
                bucket, target, sl = "Mid Cap", 22.0, -10.0
            else:
                bucket, target, sl = "Large Cap", 16.0, -8.0
            slot_rows.append((sid, bucket, target, sl, "EMPTY", ""))
        cur.executemany(
            """
            INSERT INTO slots (slot_id, bucket, target_annual_pct, stop_loss_pct, status, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            slot_rows,
        )

    conn.commit()
    conn.close()


def clear_all_data(db_path: Path = DB_PATH) -> None:
    conn = get_connection(db_path)
    cur = conn.cursor()
    cur.execute("DELETE FROM cycle_fills")
    cur.execute("DELETE FROM slot_cycles")
    cur.execute("DELETE FROM kite_trades_raw")
    cur.execute("UPDATE slots SET status = 'EMPTY'")
    cur.execute("DELETE FROM app_meta WHERE key = 'last_sync'")
    conn.commit()
    conn.close()


def seed_demo_data(db_path: Path = DB_PATH, force: bool = False) -> None:
    """Seeds a realistic 6-month swing-trading portfolio across S01-S30."""
    init_db(db_path)
    conn = get_connection(db_path)
    cur = conn.cursor()

    if not force:
        cycle_count = cur.execute("SELECT COUNT(*) FROM slot_cycles").fetchone()[0]
        if cycle_count > 0:
            conn.close()
            return
    else:
        conn.close()
        clear_all_data(db_path)
        conn = get_connection(db_path)
        cur = conn.cursor()

    today = datetime.now().date()

    def dt(days_ago: int) -> str:
        return (today - timedelta(days=days_ago)).isoformat()

    trade_seq = 1

    def add_trade(symbol, side, qty, price, date_str, processed=1):
        nonlocal trade_seq
        tid = f"DEMO_T{trade_seq:04d}"
        oid = f"DEMO_O{trade_seq:04d}"
        trade_seq += 1
        cur.execute(
            """
            INSERT OR IGNORE INTO kite_trades_raw
            (trade_id, order_id, symbol, exchange, transaction_type, qty, avg_price, fill_timestamp, processed)
            VALUES (?, ?, ?, 'NSE', ?, ?, ?, ?, ?)
            """,
            (tid, oid, symbol, side, qty, price, f"{date_str} 10:15:00", processed),
        )
        return tid

    def add_closed_cycle(slot_id, symbol, entry_days_ago, exit_days_ago, qty, entry_px, return_pct):
        entry_date = dt(entry_days_ago)
        exit_date = dt(exit_days_ago)
        days_held = max(entry_days_ago - exit_days_ago, 1)
        exit_px = round(entry_px * (1 + return_pct / 100.0), 2)
        invested = round(qty * entry_px, 2)
        realized = round((exit_px - entry_px) * qty, 2)
        actual_ret = round((realized / invested) * 100.0, 4)

        cur.execute(
            """
            INSERT INTO slot_cycles
            (slot_id, symbol, entry_date, exit_date, initial_qty, remaining_qty,
             avg_entry_price, invested_value, realized_pnl, unrealized_pnl,
             cycle_return_pct, days_held, status)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, 0.0, ?, ?, 'CLOSED')
            """,
            (slot_id, symbol, entry_date, exit_date, qty, entry_px, invested, realized, actual_ret, days_held),
        )
        cid = cur.lastrowid
        btid = add_trade(symbol, "BUY", qty, entry_px, entry_date)
        stid = add_trade(symbol, "SELL", qty, exit_px, exit_date)
        cur.execute(
            "INSERT INTO cycle_fills (cycle_id, trade_id, transaction_type, qty, price, fill_timestamp) VALUES (?, ?, 'BUY', ?, ?, ?)",
            (cid, btid, qty, entry_px, f"{entry_date} 10:15:00"),
        )
        cur.execute(
            "INSERT INTO cycle_fills (cycle_id, trade_id, transaction_type, qty, price, fill_timestamp) VALUES (?, ?, 'SELL', ?, ?, ?)",
            (cid, stid, qty, exit_px, f"{exit_date} 14:30:00"),
        )

    def add_open_cycle(slot_id, symbol, entry_days_ago, qty, entry_px, cur_px, sold_qty=0):
        entry_date = dt(entry_days_ago)
        rem_qty = qty - sold_qty
        invested = round(qty * entry_px, 2)
        realized = round((cur_px * 1.02 - entry_px) * sold_qty, 2) if sold_qty > 0 else 0.0
        unrealized = round((cur_px - entry_px) * rem_qty, 2)
        ret_pct = round(((realized + unrealized) / invested) * 100.0, 2)
        status = "PARTIAL" if sold_qty > 0 else "OPEN"

        cur.execute(
            """
            INSERT INTO slot_cycles
            (slot_id, symbol, entry_date, exit_date, initial_qty, remaining_qty,
             avg_entry_price, invested_value, realized_pnl, unrealized_pnl,
             cycle_return_pct, days_held, status)
            VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (slot_id, symbol, entry_date, qty, rem_qty, entry_px, invested, realized, unrealized, ret_pct, entry_days_ago, status),
        )
        cid = cur.lastrowid
        btid = add_trade(symbol, "BUY", qty, entry_px, entry_date)
        cur.execute(
            "INSERT INTO cycle_fills (cycle_id, trade_id, transaction_type, qty, price, fill_timestamp) VALUES (?, ?, 'BUY', ?, ?, ?)",
            (cid, btid, qty, entry_px, f"{entry_date} 10:15:00"),
        )
        if sold_qty > 0:
            s_date = dt(max(entry_days_ago // 2, 1))
            s_px = round(cur_px * 1.02, 2)
            stid = add_trade(symbol, "SELL", sold_qty, s_px, s_date)
            cur.execute(
                "INSERT INTO cycle_fills (cycle_id, trade_id, transaction_type, qty, price, fill_timestamp) VALUES (?, ?, 'SELL', ?, ?, ?)",
                (cid, stid, sold_qty, s_px, f"{s_date} 14:10:00"),
            )
        cur.execute("UPDATE slots SET status = ? WHERE slot_id = ?", (status, slot_id))

    # --- EXACT SPEC EXAMPLE FOR S04: +40% / 90d followed by -10% / 45d => Compounded +26.0% ---
    add_closed_cycle("S04", "KPITTECH", 150, 60, 100, 1000.00, 40.0)   # +40.0% / 90d
    add_closed_cycle("S04", "TATACHEM", 55, 10, 100, 1000.00, -10.0)   # -10.0% / 45d

    # --- Small Cap Slots (S01-S10) ---
    add_closed_cycle("S01", "KAYNES", 165, 105, 40, 2500.0, 28.5)
    add_open_cycle("S01", "CDSL", 48, 70, 1450.0, 1680.0)
    add_closed_cycle("S02", "DIXON", 170, 90, 12, 8500.0, 19.2)
    add_open_cycle("S02", "PGEL", 65, 150, 680.0, 742.0, sold_qty=50)
    add_closed_cycle("S03", "NEULANDLAB", 140, 80, 10, 9800.0, -7.5)
    add_open_cycle("S03", "ANANTRAJ", 98, 160, 620.0, 562.0)  # aging + near SL
    add_open_cycle("S05", "NETWEB", 32, 40, 2480.0, 2810.0)
    add_closed_cycle("S06", "KFINTECH", 150, 70, 120, 820.0, 24.0)
    add_open_cycle("S06", "TARIL", 40, 180, 560.0, 605.0)
    add_open_cycle("S07", "MCX", 55, 20, 5100.0, 5880.0, sold_qty=5)
    add_closed_cycle("S08", "ZEN", 120, 40, 60, 1600.0, 15.0)
    add_open_cycle("S08", "GRSE", 25, 65, 1520.0, 1490.0)
    add_open_cycle("S09", "DATAPATTNS", 104, 42, 2380.0, 2510.0)
    # S10 intentionally left EMPTY

    # --- Mid Cap Slots (S11-S20) ---
    add_closed_cycle("S11", "TRENT", 175, 95, 20, 5100.0, 22.0)
    add_open_cycle("S11", "PERSISTENT", 72, 20, 5200.0, 5890.0)
    add_closed_cycle("S12", "COFORGE", 160, 100, 18, 5600.0, 14.5)
    add_open_cycle("S12", "MAXHEALTH", 45, 100, 990.0, 1065.0)
    add_open_cycle("S13", "CUMMINSIND", 60, 30, 3320.0, 3490.0)
    add_closed_cycle("S14", "VOLTAS", 130, 50, 60, 1620.0, -5.8)
    add_open_cycle("S14", "FEDERALBNK", 35, 500, 196.0, 208.0)
    add_open_cycle("S15", "POLYCab", 95, 16, 6350.0, 6120.0)
    add_open_cycle("S16", "OBEROIRLTY", 50, 50, 1940.0, 2110.0)
    add_closed_cycle("S17", "INDIANHOTELS", 145, 65, 160, 620.0, 18.0)
    add_open_cycle("S18", "SUPREMEIND", 22, 22, 4520.0, 4690.0)
    # S17 (after close), S19, S20 left EMPTY

    # --- Large Cap Slots (S21-S30) ---
    add_closed_cycle("S21", "INFY", 170, 90, 60, 1650.0, 12.2)
    add_open_cycle("S21", "TCS", 62, 25, 4020.0, 4185.0)
    add_open_cycle("S22", "HDFCBANK", 88, 60, 1640.0, 1745.0)
    add_open_cycle("S23", "ICICIBANK", 110, 80, 1220.0, 1340.0)
    add_open_cycle("S24", "BHARTIARTL", 75, 65, 1550.0, 1675.0)
    add_closed_cycle("S25", "LT", 150, 75, 28, 3540.0, 8.5)
    add_open_cycle("S25", "SUNPHARMA", 40, 55, 1810.0, 1915.0)
    add_open_cycle("S26", "RELIANCE", 52, 80, 1260.0, 1218.0)
    add_open_cycle("S27", "M&M", 30, 35, 2890.0, 3060.0)
    # S28, S29, S30 left EMPTY

    # Two unprocessed demo BUY trades so the "Assign New Trades to Empty Slots" banner is immediately visible
    add_trade("SUZLON", "BUY", 500, 62.50, dt(0), processed=0)
    add_trade("BHEL", "BUY", 200, 248.00, dt(0), processed=0)

    cur.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('last_sync', ?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S (Demo Seed)"),),
    )
    conn.commit()
    conn.close()
