import hashlib
import os
import secrets
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from datetime import date

import libsql_client
from flask import g, has_request_context

from pricing import (
    DEFAULT_PRICING_SETTINGS,
    DEFAULT_SITE_SETTINGS,
    expand_shift_slots,
)

DEFAULT_DB_PATH = os.environ.get("DATABASE_PATH", "bookings.db")
TURSO_DATABASE_URL = os.environ.get("TURSO_DATABASE_URL", "")
TURSO_AUTH_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "")


class _TursoRow(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


class _TursoCursor:
    def __init__(self, rs):
        cols = list(rs.columns)
        self._rows = [_TursoRow(zip(cols, row)) for row in rs.rows]
        self.lastrowid = rs.last_insert_rowid
        self.rowcount = rs.rows_affected

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class _TursoConn:
    def __init__(self, url: str, token: str):
        https_url = url.replace("libsql://", "https://", 1)
        self._client = libsql_client.create_client_sync(url=https_url, auth_token=token)

    def execute(self, sql: str, params=()):
        rs = self._client.execute(sql, list(params))
        return _TursoCursor(rs)

    def executemany(self, sql: str, seq_of_params):
        for p in seq_of_params:
            self.execute(sql, p)

    def executescript(self, script: str):
        for stmt in script.split(";"):
            s = stmt.strip()
            if s:
                self._client.execute(s)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        try:
            self._client.close()
        except Exception:
            pass


def close_request_db(exc=None):
    conn = g.pop("_turso_conn", None) if has_request_context() else None
    if conn is not None:
        conn.close()


@contextmanager
def get_connection(db_path: str = DEFAULT_DB_PATH):
    if TURSO_DATABASE_URL and TURSO_AUTH_TOKEN:
        if has_request_context():
            conn = getattr(g, "_turso_conn", None)
            if conn is None:
                conn = _TursoConn(TURSO_DATABASE_URL, TURSO_AUTH_TOKEN)
                g._turso_conn = conn
            yield conn
            return

        conn = _TursoConn(TURSO_DATABASE_URL, TURSO_AUTH_TOKEN)
        try:
            yield conn
        finally:
            conn.close()
        return

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_code TEXT NOT NULL UNIQUE,
                customer_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                shift TEXT NOT NULL DEFAULT 'morning',
                custom_start_time TEXT NOT NULL DEFAULT '09:00',
                custom_end_time TEXT NOT NULL DEFAULT '21:00',
                event_type TEXT NOT NULL,
                guests INTEGER NOT NULL CHECK (guests >= 1),
                deposit_amount INTEGER NOT NULL DEFAULT 10,
                receipt_file TEXT,
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                total_price INTEGER NOT NULL CHECK (total_price >= 0),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS booked_dates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER NOT NULL,
                booking_date TEXT NOT NULL,
                shift TEXT NOT NULL DEFAULT 'morning',
                day_price INTEGER NOT NULL,
                UNIQUE(booking_date, shift),
                FOREIGN KEY (booking_id) REFERENCES bookings(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS blocked_dates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                block_date TEXT NOT NULL,
                shift TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT 'صيانة',
                UNIQUE(block_date, shift)
            );

            CREATE TABLE IF NOT EXISTS seasonal_rates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                price INTEGER NOT NULL CHECK (price >= 0)
            );

            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount >= 0),
                expense_date TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS page_visits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                visit_date TEXT NOT NULL,
                visitor_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS gallery_photos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                caption TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS waitlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                desired_date TEXT NOT NULL,
                shift TEXT NOT NULL DEFAULT 'full',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS uploaded_files (
                filename TEXT PRIMARY KEY,
                mime TEXT NOT NULL,
                data_b64 TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_bookings_phone ON bookings(phone);
            CREATE INDEX IF NOT EXISTS idx_bookings_code ON bookings(booking_code);
            CREATE INDEX IF NOT EXISTS idx_booked_dates_date ON booked_dates(booking_date);
            CREATE INDEX IF NOT EXISTS idx_visits_date ON page_visits(visit_date);
            """
        )

        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(bookings)").fetchall()
        }
        if "deposit_amount" not in existing_cols:
            conn.execute("ALTER TABLE bookings ADD COLUMN deposit_amount INTEGER NOT NULL DEFAULT 10")
        if "custom_start_time" not in existing_cols:
            conn.execute("ALTER TABLE bookings ADD COLUMN custom_start_time TEXT NOT NULL DEFAULT '09:00'")
        if "custom_end_time" not in existing_cols:
            conn.execute("ALTER TABLE bookings ADD COLUMN custom_end_time TEXT NOT NULL DEFAULT '21:00'")

        for k, v in {**DEFAULT_PRICING_SETTINGS, **DEFAULT_SITE_SETTINGS}.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (k, str(v)),
            )


def record_visit(ip: str, user_agent: str, db_path: str = DEFAULT_DB_PATH) -> None:
    today_str = date.today().isoformat()
    v_hash = hashlib.sha256(f"{ip}|{user_agent}".encode("utf-8")).hexdigest()[:24]
    with get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO page_visits (visit_date, visitor_hash) VALUES (?, ?)",
            (today_str, v_hash),
        )


def get_visit_stats(db_path: str = DEFAULT_DB_PATH) -> dict:
    today_str = date.today().isoformat()
    with get_connection(db_path) as conn:
        total_views = conn.execute("SELECT COUNT(*) FROM page_visits").fetchone()[0]
        unique_visitors = conn.execute("SELECT COUNT(DISTINCT visitor_hash) FROM page_visits").fetchone()[0]
        today_views = conn.execute("SELECT COUNT(*) FROM page_visits WHERE visit_date = ?", (today_str,)).fetchone()[0]
    return {
        "total_views": total_views,
        "unique_visitors": unique_visitors,
        "today_views": today_views,
    }


def get_all_settings(db_path: str = DEFAULT_DB_PATH) -> tuple[dict, dict]:
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    pricing = dict(DEFAULT_PRICING_SETTINGS)
    site = dict(DEFAULT_SITE_SETTINGS)
    for row in rows:
        k, v = row["key"], row["value"]
        if k in pricing:
            pricing[k] = int(v)
        if k in site:
            site[k] = v
    return site, pricing


def get_pricing_settings(db_path: str = DEFAULT_DB_PATH) -> dict:
    _, pricing = get_all_settings(db_path)
    return pricing


def get_site_settings(db_path: str = DEFAULT_DB_PATH) -> dict:
    site, _ = get_all_settings(db_path)
    return site


def update_settings(new_values: dict, db_path: str = DEFAULT_DB_PATH) -> None:
    allowed = set(DEFAULT_PRICING_SETTINGS) | set(DEFAULT_SITE_SETTINGS)
    with get_connection(db_path) as conn:
        for k, v in new_values.items():
            if k in allowed:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, str(v)),
                )


def list_seasonal_rates(db_path: str = DEFAULT_DB_PATH) -> list[dict]:
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM seasonal_rates ORDER BY start_date").fetchall()
    return [dict(r) for r in rows]


def add_seasonal_rate(name: str, start_date: str, end_date: str, price: int, db_path: str = DEFAULT_DB_PATH) -> None:
    if end_date < start_date:
        raise ValueError("تاريخ النهاية يجب أن يكون بعد تاريخ البداية.")
    with get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO seasonal_rates (name, start_date, end_date, price) VALUES (?, ?, ?, ?)",
            (name.strip()[:60], start_date, end_date, max(0, int(price))),
        )


def delete_seasonal_rate(rate_id: int, db_path: str = DEFAULT_DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM seasonal_rates WHERE id = ?", (rate_id,))


def list_expenses(db_path: str = DEFAULT_DB_PATH) -> list[dict]:
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM expenses ORDER BY expense_date DESC, id DESC").fetchall()
    return [dict(r) for r in rows]


def add_expense(title: str, amount: int, expense_date: str, db_path: str = DEFAULT_DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO expenses (title, amount, expense_date) VALUES (?, ?, ?)",
            (title.strip()[:80], max(0, int(amount)), expense_date),
        )


def delete_expense(expense_id: int, db_path: str = DEFAULT_DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))


def add_gallery_photo(filename: str, caption: str = "", db_path: str = DEFAULT_DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO gallery_photos (filename, caption) VALUES (?, ?)",
            (filename, (caption or "").strip()[:120]),
        )


def list_gallery_photos(db_path: str = DEFAULT_DB_PATH) -> list[dict]:
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM gallery_photos ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def delete_gallery_photo(photo_id: int, db_path: str = DEFAULT_DB_PATH) -> str | None:
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT filename FROM gallery_photos WHERE id = ?", (photo_id,)).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM gallery_photos WHERE id = ?", (photo_id,))
        return row["filename"]


def get_availability_map(db_path: str = DEFAULT_DB_PATH, from_date: date | None = None) -> dict[str, list[str]]:
    occupied: dict[str, set[str]] = defaultdict(set)
    params: tuple = ()
    where_booked = ""
    where_blocked = ""
    if from_date is not None:
        iso = from_date.isoformat()
        where_booked = " WHERE booking_date >= ?"
        where_blocked = " WHERE block_date >= ?"
        params = (iso,)

    with get_connection(db_path) as conn:
        for row in conn.execute(f"SELECT booking_date, shift FROM booked_dates{where_booked}", params).fetchall():
            occupied[row["booking_date"]].add(row["shift"])
        for row in conn.execute(f"SELECT block_date, shift FROM blocked_dates{where_blocked}", params).fetchall():
            occupied[row["block_date"]].add(row["shift"])

    return {d: sorted(shifts) for d, shifts in occupied.items()}


def add_blocked_date(block_date: str, shift: str, reason: str, db_path: str = DEFAULT_DB_PATH) -> None:
    slots = expand_shift_slots(shift)
    with get_connection(db_path) as conn:
        for s in slots:
            existing = conn.execute(
                "SELECT 1 FROM booked_dates WHERE booking_date = ? AND shift = ?",
                (block_date, s),
            ).fetchone()
            if existing:
                raise ValueError(f"التاريخ {block_date} ({s}) محجوز لعميل بالفعل.")
            conn.execute(
                "INSERT OR IGNORE INTO blocked_dates (block_date, shift, reason) VALUES (?, ?, ?)",
                (block_date, s, (reason or "صيانة").strip()[:120]),
            )


def list_blocked_dates(db_path: str = DEFAULT_DB_PATH) -> list[dict]:
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM blocked_dates ORDER BY block_date, shift").fetchall()
    return [dict(r) for r in rows]


def delete_blocked_date(block_id: int, db_path: str = DEFAULT_DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM blocked_dates WHERE id = ?", (block_id,))


def has_pending_booking_for_phone(phone: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    clean = phone.strip().replace(" ", "").replace("-", "")
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM bookings WHERE REPLACE(REPLACE(phone, ' ', ''), '-', '') = ? AND status = 'pending'",
            (clean,),
        ).fetchone()
    return row is not None


def _generate_booking_code() -> str:
    return f"BK-{secrets.token_hex(3).upper()}"


def create_booking(
    customer_name: str,
    phone: str,
    shift: str,
    event_type: str,
    guests: int,
    pricing: dict,
    custom_start_time: str = "09:00",
    custom_end_time: str = "21:00",
    receipt_file: str | None = None,
    notes: str = "",
    db_path: str = DEFAULT_DB_PATH,
) -> dict:
    slots = expand_shift_slots(shift)
    with get_connection(db_path) as conn:
        booking_code = _generate_booking_code()
        while conn.execute("SELECT 1 FROM bookings WHERE booking_code = ?", (booking_code,)).fetchone():
            booking_code = _generate_booking_code()

        conflicts = []
        for day_item in pricing["days_breakdown"]:
            d_iso = day_item["date"]
            for s in slots:
                b_hit = conn.execute(
                    "SELECT 1 FROM booked_dates WHERE booking_date = ? AND shift = ?",
                    (d_iso, s),
                ).fetchone()
                m_hit = conn.execute(
                    "SELECT 1 FROM blocked_dates WHERE block_date = ? AND shift = ?",
                    (d_iso, s),
                ).fetchone()
                if b_hit or m_hit:
                    conflicts.append(d_iso)
                    break

        if conflicts:
            raise ValueError(f"عذراً، التواريخ التالية غير متاحة لهذه الفترة: {', '.join(conflicts)}")

        cursor = conn.execute(
            """
            INSERT INTO bookings (
                booking_code, customer_name, phone, shift, custom_start_time, custom_end_time,
                event_type, guests, deposit_amount, receipt_file, notes, status, total_price
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                booking_code,
                customer_name,
                phone,
                shift,
                custom_start_time,
                custom_end_time,
                event_type,
                guests,
                pricing["deposit_amount"],
                receipt_file,
                notes,
                pricing["total_price"],
            ),
        )
        booking_id = cursor.lastrowid

        for day_item in pricing["days_breakdown"]:
            per_slot_price = day_item["price"] // len(slots)
            for s in slots:
                conn.execute(
                    "INSERT INTO booked_dates (booking_id, booking_date, shift, day_price) VALUES (?, ?, ?, ?)",
                    (booking_id, day_item["date"], s, per_slot_price),
                )

        return {
            "id": booking_id,
            "booking_code": booking_code,
            "customer_name": customer_name,
            "phone": phone,
            "shift": shift,
            "shift_label": pricing["shift_label"],
            "custom_start_time": custom_start_time,
            "custom_end_time": custom_end_time,
            "event_type": event_type,
            "guests": guests,
            "deposit_amount": pricing["deposit_amount"],
            "remaining_amount": pricing["remaining_amount"],
            "receipt_file": receipt_file,
            "notes": notes,
            "status": "pending",
            "total_price": pricing["total_price"],
            "dates": pricing["days_breakdown"],
        }


def get_booking_by_code(booking_code: str, db_path: str = DEFAULT_DB_PATH) -> dict | None:
    code = (booking_code or "").strip().upper()
    if not code:
        return None
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM bookings WHERE UPPER(booking_code) = ?", (code,)).fetchone()
        if not row:
            return None
        dates_rows = conn.execute(
            "SELECT DISTINCT booking_date FROM booked_dates WHERE booking_id = ? ORDER BY booking_date",
            (row["id"],),
        ).fetchall()
    item = dict(row)
    item["dates"] = [{"booking_date": d["booking_date"], "date": d["booking_date"]} for d in dates_rows]
    item["remaining_amount"] = max(0, item["total_price"] - item.get("deposit_amount", 10))
    return item


def attach_booking_receipt(booking_code: str, receipt_filename: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    code = (booking_code or "").strip().upper()
    with get_connection(db_path) as conn:
        cur = conn.execute(
            "UPDATE bookings SET receipt_file = ? WHERE UPPER(booking_code) = ?",
            (receipt_filename, code),
        )
        return cur.rowcount > 0


def find_bookings(query: str, db_path: str = DEFAULT_DB_PATH) -> list[dict]:
    q = (query or "").strip()
    if not q:
        return []
    q_upper = q.upper()
    q_phone = q.replace(" ", "").replace("-", "")

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM bookings
            WHERE UPPER(booking_code) = ? OR REPLACE(REPLACE(phone, ' ', ''), '-', '') = ?
            ORDER BY created_at DESC
            """,
            (q_upper, q_phone),
        ).fetchall()
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        d_rows = conn.execute(
            f"SELECT DISTINCT booking_id, booking_date FROM booked_dates WHERE booking_id IN ({placeholders}) ORDER BY booking_date",
            ids,
        ).fetchall()

    dates_map: dict[int, list[dict]] = defaultdict(list)
    for d in d_rows:
        dates_map[d["booking_id"]].append({"booking_date": d["booking_date"]})

    results = []
    for row in rows:
        item = dict(row)
        item["dates"] = dates_map[row["id"]]
        results.append(item)
    return results


def get_all_bookings_with_stats(db_path: str = DEFAULT_DB_PATH) -> tuple[list[dict], dict]:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM bookings ORDER BY created_at DESC, id DESC"
        ).fetchall()
        d_rows = conn.execute(
            "SELECT DISTINCT booking_id, booking_date FROM booked_dates ORDER BY booking_date"
        ).fetchall()
        total_expenses = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM expenses").fetchone()[0]

    dates_map: dict[int, list[dict]] = defaultdict(list)
    for d in d_rows:
        dates_map[d["booking_id"]].append({"booking_date": d["booking_date"]})

    bookings = []
    for row in rows:
        item = dict(row)
        item["dates"] = dates_map[row["id"]]
        bookings.append(item)

    active_bookings = [b for b in bookings if b["status"] != "cancelled"]
    total_revenue = sum(b["total_price"] for b in active_bookings)
    monthly_map: dict[str, int] = defaultdict(int)
    for b in active_bookings:
        ym = b["dates"][0]["booking_date"][:7] if b["dates"] else (b.get("created_at") or "")[:7]
        if ym:
            monthly_map[ym] += b["total_price"]

    monthly_chart = [{"month": k, "revenue": v} for k, v in sorted(monthly_map.items())[-6:]]
    visits = get_visit_stats(db_path)

    stats = {
        "total_bookings": len(bookings),
        "pending_bookings": sum(1 for b in bookings if b["status"] == "pending"),
        "total_revenue": total_revenue,
        "total_expenses": total_expenses,
        "net_profit": total_revenue - total_expenses,
        "total_guests": sum(b["guests"] for b in active_bookings),
        "monthly_chart": monthly_chart,
        "visits": visits,
    }
    return bookings, stats


def update_booking_status(booking_id: int, status: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    if status not in ("pending", "confirmed", "cancelled"):
        raise ValueError("حالة غير صالحة.")
    with get_connection(db_path) as conn:
        cur = conn.execute("UPDATE bookings SET status = ? WHERE id = ?", (status, booking_id))
        if cur.rowcount == 0:
            return False
        if status == "cancelled":
            conn.execute("DELETE FROM booked_dates WHERE booking_id = ?", (booking_id,))
        return True


def delete_booking(booking_id: int, db_path: str = DEFAULT_DB_PATH) -> bool:
    with get_connection(db_path) as conn:
        cur = conn.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
        return cur.rowcount > 0


def add_waitlist_entry(
    customer_name: str,
    phone: str,
    desired_date: str,
    shift: str = "full",
    notes: str = "",
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    with get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO waitlist (customer_name, phone, desired_date, shift, notes) VALUES (?, ?, ?, ?, ?)",
            (customer_name.strip()[:80], phone.strip()[:20], desired_date, shift, (notes or "").strip()[:200]),
        )


def list_waitlist_entries(db_path: str = DEFAULT_DB_PATH) -> list[dict]:
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM waitlist ORDER BY desired_date ASC, id DESC").fetchall()
    return [dict(r) for r in rows]


def delete_waitlist_entry(entry_id: int, db_path: str = DEFAULT_DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM waitlist WHERE id = ?", (entry_id,))


def save_uploaded_blob(filename: str, data_b64: str, mime: str, db_path: str = DEFAULT_DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO uploaded_files (filename, mime, data_b64) VALUES (?, ?, ?)",
            (filename, mime, data_b64),
        )


def get_uploaded_blob(filename: str, db_path: str = DEFAULT_DB_PATH):
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT mime, data_b64 FROM uploaded_files WHERE filename = ?",
            (filename,),
        ).fetchone()
        return (row["mime"], row["data_b64"]) if row else None
