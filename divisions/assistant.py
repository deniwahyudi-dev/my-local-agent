"""Assistant division: local schedule, finance, and to-do tools backed by SQLite."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from mcp.server.fastmcp import FastMCP

from divisions.security import PROJECT_ROOT, audit_logged, make_response

DATA_DIR = PROJECT_ROOT / "data"
DB_FILE: Path = DATA_DIR / "personal.db"

MAX_TEXT_LENGTH = 200
MAX_NOTES_LENGTH = 1000
MAX_FINANCE_ROWS = 15
VALID_TX_TYPES = ("income", "expense")
VALID_PERIODS = ("today", "week", "month")
VALID_PRIORITIES = ("low", "normal", "high")
VALID_TASK_ACTIONS = ("add", "list", "done")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'umum',
    notes TEXT NOT NULL DEFAULT '',
    reminded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_schedules_date ON schedules(date, start_time);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_type TEXT NOT NULL CHECK (tx_type IN ('income', 'expense')),
    amount INTEGER NOT NULL CHECK (amount > 0),
    category TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    date TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transactions_date ON transactions(date);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    done_at TEXT
);
"""


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    """Open personal.db (creating data/ and tables if missing), commit on success, always close."""
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_FILE), timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SCHEMA)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(schedules)").fetchall()}
        if "reminded" not in cols:
            conn.execute("ALTER TABLE schedules ADD COLUMN reminded INTEGER NOT NULL DEFAULT 0")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_error(exc: sqlite3.Error) -> dict[str, Any]:
    return make_response(
        "error",
        {"error": str(exc)},
        "Gagal mengakses database lokal data/personal.db. Pastikan file tidak terkunci proses lain atau coba lagi.",
    )


def _parse_date(value: str) -> str | None:
    """Return normalized YYYY-MM-DD or None when invalid."""
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def _parse_time(value: str) -> str | None:
    """Return normalized HH:MM or None when invalid."""
    try:
        return datetime.strptime((value or "").strip(), "%H:%M").strftime("%H:%M")
    except ValueError:
        return None


def _clean_text(value: str, limit: int) -> str:
    return (value or "").strip()[:limit] if isinstance(value, str) else ""


def _rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


@audit_logged("add_schedule")
def add_schedule(
    title: str,
    date: str,
    start_time: str,
    end_time: str,
    category: str = "umum",
    notes: str = "",
) -> dict[str, Any]:
    """Menambah jadwal (tanggal YYYY-MM-DD, jam HH:MM) dan menolak jika bentrok dengan jadwal lain."""
    clean_title = _clean_text(title, MAX_TEXT_LENGTH)
    if not clean_title:
        return make_response("error", None, "title tidak boleh kosong.")

    norm_date = _parse_date(date)
    if norm_date is None:
        return make_response("error", {"date": date}, "Format tanggal harus YYYY-MM-DD, contoh: 2026-12-31.")

    norm_start = _parse_time(start_time)
    norm_end = _parse_time(end_time)
    if norm_start is None or norm_end is None:
        return make_response(
            "error",
            {"start_time": start_time, "end_time": end_time},
            "Format jam harus HH:MM (24 jam), contoh: 09:30.",
        )
    if norm_end <= norm_start:
        return make_response(
            "error",
            {"start_time": norm_start, "end_time": norm_end},
            "end_time harus lebih besar dari start_time pada hari yang sama.",
        )

    clean_category = _clean_text(category, 50) or "umum"
    clean_notes = _clean_text(notes, MAX_NOTES_LENGTH)

    try:
        with _db() as conn:
            conflicts = conn.execute(
                "SELECT id, title, date, start_time, end_time, category FROM schedules "
                "WHERE date = ? AND start_time < ? AND end_time > ? ORDER BY start_time",
                (norm_date, norm_end, norm_start),
            ).fetchall()
            if conflicts:
                return make_response(
                    "error",
                    {"conflicts": _rows(conflicts)},
                    "Jadwal bentrok dengan jadwal yang sudah ada. Pilih jam lain yang tidak tumpang tindih "
                    "atau lihat get_schedules untuk slot kosong.",
                )
            cur = conn.execute(
                "INSERT INTO schedules (title, date, start_time, end_time, category, notes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (clean_title, norm_date, norm_start, norm_end, clean_category, clean_notes, _now_iso()),
            )
            new_id = cur.lastrowid
    except sqlite3.Error as exc:
        return _db_error(exc)

    return make_response(
        "success",
        {
            "id": new_id,
            "title": clean_title,
            "date": norm_date,
            "start_time": norm_start,
            "end_time": norm_end,
            "category": clean_category,
            "notes": clean_notes,
        },
        "Jadwal berhasil ditambahkan.",
    )


@audit_logged("get_schedules")
def get_schedules(date: str = "", upcoming_days: int = 7) -> dict[str, Any]:
    """Menampilkan jadwal pada tanggal tertentu, atau dari hari ini hingga upcoming_days ke depan."""
    try:
        with _db() as conn:
            if (date or "").strip():
                norm_date = _parse_date(date)
                if norm_date is None:
                    return make_response("error", {"date": date}, "Format tanggal harus YYYY-MM-DD.")
                rows = conn.execute(
                    "SELECT id, title, date, start_time, end_time, category, notes FROM schedules "
                    "WHERE date = ? ORDER BY start_time, id",
                    (norm_date,),
                ).fetchall()
                scope = {"date": norm_date}
            else:
                try:
                    days = max(0, min(int(upcoming_days), 365))
                except (TypeError, ValueError):
                    return make_response("error", {"upcoming_days": upcoming_days}, "upcoming_days harus bilangan bulat.")
                start = date_cls_today()
                end = start + timedelta(days=days)
                rows = conn.execute(
                    "SELECT id, title, date, start_time, end_time, category, notes FROM schedules "
                    "WHERE date BETWEEN ? AND ? ORDER BY date, start_time, id",
                    (start.isoformat(), end.isoformat()),
                ).fetchall()
                scope = {"from": start.isoformat(), "to": end.isoformat()}
    except sqlite3.Error as exc:
        return _db_error(exc)

    items = _rows(rows)
    return make_response(
        "success",
        {"scope": scope, "count": len(items), "schedules": items},
        "Jadwal berhasil diambil." if items else "Tidak ada jadwal pada rentang tersebut.",
    )


def date_cls_today() -> date:
    """Today's local date (separate function for testability)."""
    return datetime.now().date()


@audit_logged("record_transaction")
def record_transaction(
    tx_type: str,
    amount: int,
    category: str,
    description: str,
    date: str = "",
) -> dict[str, Any]:
    """Mencatat pemasukan (income) atau pengeluaran (expense) dengan nominal bilangan bulat positif."""
    clean_type = (tx_type or "").strip().lower()
    if clean_type not in VALID_TX_TYPES:
        return make_response("error", {"tx_type": tx_type}, "tx_type hanya boleh 'income' atau 'expense'.")

    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return make_response("error", {"amount": amount}, "amount harus bilangan bulat positif (tanpa desimal), contoh: 25000.")

    clean_category = _clean_text(category, 50)
    if not clean_category:
        return make_response("error", None, "category tidak boleh kosong.")
    clean_desc = _clean_text(description, MAX_TEXT_LENGTH)

    if (date or "").strip():
        norm_date = _parse_date(date)
        if norm_date is None:
            return make_response("error", {"date": date}, "Format tanggal harus YYYY-MM-DD.")
    else:
        norm_date = date_cls_today().isoformat()

    try:
        with _db() as conn:
            cur = conn.execute(
                "INSERT INTO transactions (tx_type, amount, category, description, date, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (clean_type, amount, clean_category, clean_desc, norm_date, _now_iso()),
            )
            new_id = cur.lastrowid
    except sqlite3.Error as exc:
        return _db_error(exc)

    return make_response(
        "success",
        {
            "id": new_id,
            "tx_type": clean_type,
            "amount": amount,
            "category": clean_category,
            "description": clean_desc,
            "date": norm_date,
        },
        "Transaksi berhasil dicatat. Gunakan get_finance_summary untuk melihat ringkasan.",
    )


@audit_logged("get_finance_summary")
def get_finance_summary(period: str = "month") -> dict[str, Any]:
    """Ringkasan keuangan (today/week/month): total pemasukan, pengeluaran, saldo bersih, 15 transaksi terakhir."""
    clean_period = (period or "").strip().lower()
    if clean_period not in VALID_PERIODS:
        return make_response("error", {"period": period}, "period hanya boleh 'today', 'week', atau 'month'.")

    today = date_cls_today()
    if clean_period == "today":
        start = today
    elif clean_period == "week":
        start = today - timedelta(days=6)
    else:
        start = today.replace(day=1)

    try:
        with _db() as conn:
            totals = conn.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN tx_type = 'income' THEN amount END), 0) AS income, "
                "COALESCE(SUM(CASE WHEN tx_type = 'expense' THEN amount END), 0) AS expense, "
                "COUNT(*) AS tx_count "
                "FROM transactions WHERE date BETWEEN ? AND ?",
                (start.isoformat(), today.isoformat()),
            ).fetchone()
            recent = conn.execute(
                "SELECT id, tx_type, amount, category, description, date FROM transactions "
                "WHERE date BETWEEN ? AND ? ORDER BY date DESC, id DESC LIMIT ?",
                (start.isoformat(), today.isoformat(), MAX_FINANCE_ROWS),
            ).fetchall()
    except sqlite3.Error as exc:
        return _db_error(exc)

    income = int(totals["income"])
    expense = int(totals["expense"])
    return make_response(
        "success",
        {
            "period": clean_period,
            "from": start.isoformat(),
            "to": today.isoformat(),
            "total_income": income,
            "total_expense": expense,
            "net_balance": income - expense,
            "transaction_count": int(totals["tx_count"]),
            "recent_transactions": _rows(recent),
        },
        "Periode 'week' = 7 hari terakhir termasuk hari ini; 'month' = sejak tanggal 1 bulan ini.",
    )


@audit_logged("manage_task")
def manage_task(
    action: str,
    title: str = "",
    task_id: int = 0,
    priority: str = "normal",
) -> dict[str, Any]:
    """Kelola to-do: 'add' (tambah), 'list' (belum selesai), 'done' (tandai selesai via task_id)."""
    clean_action = (action or "").strip().lower()
    if clean_action not in VALID_TASK_ACTIONS:
        return make_response("error", {"action": action}, "action hanya boleh 'add', 'list', atau 'done'.")

    try:
        with _db() as conn:
            if clean_action == "add":
                clean_title = _clean_text(title, MAX_TEXT_LENGTH)
                if not clean_title:
                    return make_response("error", None, "title wajib diisi untuk action 'add'.")
                clean_priority = (priority or "normal").strip().lower()
                if clean_priority not in VALID_PRIORITIES:
                    return make_response("error", {"priority": priority}, "priority hanya boleh 'low', 'normal', atau 'high'.")
                cur = conn.execute(
                    "INSERT INTO tasks (title, priority, done, created_at) VALUES (?, ?, 0, ?)",
                    (clean_title, clean_priority, _now_iso()),
                )
                return make_response(
                    "success",
                    {"id": cur.lastrowid, "title": clean_title, "priority": clean_priority},
                    "Tugas ditambahkan. Tandai selesai dengan action 'done' dan task_id ini.",
                )

            if clean_action == "list":
                rows = conn.execute(
                    "SELECT id, title, priority, created_at FROM tasks WHERE done = 0 "
                    "ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, id"
                ).fetchall()
                items = _rows(rows)
                return make_response(
                    "success",
                    {"count": len(items), "tasks": items},
                    "Daftar tugas yang belum selesai." if items else "Tidak ada tugas yang belum selesai.",
                )

            # done
            if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
                return make_response("error", {"task_id": task_id}, "task_id wajib bilangan bulat positif untuk action 'done'. Gunakan action 'list' untuk melihat ID.")
            row = conn.execute("SELECT id, title, done FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return make_response("error", {"task_id": task_id}, "Tugas dengan ID tersebut tidak ditemukan. Gunakan action 'list'.")
            if row["done"]:
                return make_response("success", {"id": task_id, "title": row["title"], "already_done": True}, "Tugas ini sudah ditandai selesai sebelumnya.")
            conn.execute("UPDATE tasks SET done = 1, done_at = ? WHERE id = ?", (_now_iso(), task_id))
            return make_response("success", {"id": task_id, "title": row["title"]}, "Tugas ditandai selesai.")
    except sqlite3.Error as exc:
        return _db_error(exc)


@audit_logged("delete_schedule")
def delete_schedule(schedule_id: int) -> dict[str, Any]:
    """Menghapus jadwal berdasarkan schedule_id dari data/personal.db."""
    if isinstance(schedule_id, bool) or not isinstance(schedule_id, int) or schedule_id <= 0:
        return make_response(
            "error",
            {"schedule_id": schedule_id},
            "schedule_id wajib bilangan bulat positif. Gunakan get_schedules untuk melihat ID jadwal.",
        )

    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT id, title, date, start_time, end_time, category, notes FROM schedules WHERE id = ?",
                (schedule_id,),
            ).fetchone()
            if row is None:
                return make_response(
                    "error",
                    {"schedule_id": schedule_id},
                    f"Jadwal dengan ID {schedule_id} tidak ditemukan. Gunakan get_schedules untuk melihat daftar jadwal.",
                )
            deleted = dict(row)
            conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
    except sqlite3.Error as exc:
        return _db_error(exc)

    return make_response("success", {"deleted": deleted}, f"Jadwal ID {schedule_id} berhasil dihapus.")


@audit_logged("update_schedule")
def update_schedule(
    schedule_id: int,
    date: str | None = None,
    start_time: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Memperbarui tanggal, jam mulai, dan/atau judul jadwal berdasarkan schedule_id (dengan cek bentrok)."""
    if isinstance(schedule_id, bool) or not isinstance(schedule_id, int) or schedule_id <= 0:
        return make_response(
            "error",
            {"schedule_id": schedule_id},
            "schedule_id wajib bilangan bulat positif. Gunakan get_schedules untuk melihat ID jadwal.",
        )

    if date is None and start_time is None and title is None:
        return make_response(
            "error",
            {"schedule_id": schedule_id},
            "Minimal satu field (date, start_time, atau title) harus diisi untuk diperbarui.",
        )

    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT id, title, date, start_time, end_time, category, notes, reminded FROM schedules WHERE id = ?",
                (schedule_id,),
            ).fetchone()
            if row is None:
                return make_response(
                    "error",
                    {"schedule_id": schedule_id},
                    f"Jadwal dengan ID {schedule_id} tidak ditemukan. Gunakan get_schedules untuk melihat daftar jadwal.",
                )

            new_title = row["title"]
            if title is not None:
                cleaned = _clean_text(title, MAX_TEXT_LENGTH)
                if not cleaned:
                    return make_response("error", {"title": title}, "title tidak boleh kosong.")
                new_title = cleaned

            new_date = row["date"]
            if date is not None:
                norm_date = _parse_date(date)
                if norm_date is None:
                    return make_response("error", {"date": date}, "Format tanggal harus YYYY-MM-DD.")
                new_date = norm_date

            new_start = row["start_time"]
            new_end = row["end_time"]
            if start_time is not None:
                norm_start = _parse_time(start_time)
                if norm_start is None:
                    return make_response("error", {"start_time": start_time}, "Format jam harus HH:MM (24 jam).")
                old_start_dt = datetime.strptime(f"{row['date']} {row['start_time']}", "%Y-%m-%d %H:%M")
                old_end_dt = datetime.strptime(f"{row['date']} {row['end_time']}", "%Y-%m-%d %H:%M")
                duration = old_end_dt - old_start_dt
                if duration <= timedelta(0):
                    duration = timedelta(hours=1)
                new_start_dt = datetime.strptime(f"{new_date} {norm_start}", "%Y-%m-%d %H:%M")
                new_end_dt = new_start_dt + duration
                new_start = norm_start
                new_end = "23:59" if new_end_dt.date() != new_start_dt.date() else new_end_dt.strftime("%H:%M")
                if new_end <= new_start:
                    new_end = "23:59"

            conflicts = conn.execute(
                "SELECT id, title, date, start_time, end_time, category FROM schedules "
                "WHERE date = ? AND id != ? AND start_time < ? AND end_time > ? ORDER BY start_time",
                (new_date, schedule_id, new_end, new_start),
            ).fetchall()
            if conflicts:
                return make_response(
                    "error",
                    {"conflicts": _rows(conflicts)},
                    "Jadwal baru bentrok dengan jadwal lain. Pilih jam yang tidak tumpang tindih.",
                )

            reset_reminded = 0 if (date is not None or start_time is not None) else int(row["reminded"])
            conn.execute(
                "UPDATE schedules SET title = ?, date = ?, start_time = ?, end_time = ?, reminded = ? WHERE id = ?",
                (new_title, new_date, new_start, new_end, reset_reminded, schedule_id),
            )
    except sqlite3.Error as exc:
        return _db_error(exc)

    return make_response(
        "success",
        {
            "id": schedule_id,
            "title": new_title,
            "date": new_date,
            "start_time": new_start,
            "end_time": new_end,
            "category": row["category"],
            "notes": row["notes"],
        },
        f"Jadwal ID {schedule_id} berhasil diperbarui.",
    )


def get_due_unreminded_schedules(
    date_str: str,
    now_hhmm: str,
    lead_minutes: int = 5,
) -> list[dict[str, Any]]:
    """Return today's unreminded schedules whose start_time is within lead_minutes or already due."""
    now_dt = datetime.strptime(f"{date_str} {now_hhmm}", "%Y-%m-%d %H:%M")
    cutoff_dt = now_dt + timedelta(minutes=max(0, lead_minutes))
    cutoff_hhmm = "23:59" if cutoff_dt.date() != now_dt.date() else cutoff_dt.strftime("%H:%M")
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, title, date, start_time, end_time, category, notes FROM schedules "
            "WHERE date = ? AND reminded = 0 AND start_time <= ? ORDER BY start_time, id",
            (date_str, cutoff_hhmm),
        ).fetchall()
    return _rows(rows)


def mark_schedule_reminded(schedule_id: int) -> None:
    """Mark a schedule as reminded (reminded = 1)."""
    with _db() as conn:
        conn.execute("UPDATE schedules SET reminded = 1 WHERE id = ?", (schedule_id,))


def register_assistant_tools(mcp: FastMCP) -> None:
    """Register assistant division tools onto the FastMCP server instance."""
    mcp.tool()(add_schedule)
    mcp.tool()(get_schedules)
    mcp.tool()(delete_schedule)
    mcp.tool()(update_schedule)
    mcp.tool()(record_transaction)
    mcp.tool()(get_finance_summary)
    mcp.tool()(manage_task)
