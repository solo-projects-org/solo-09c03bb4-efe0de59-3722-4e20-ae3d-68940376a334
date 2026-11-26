"""SQLite 存储：航次核查、班报、核实记录、历史方案。"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flask import Flask, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    initial_stock TEXT NOT NULL,
    final_stock TEXT NOT NULL,
    capacity TEXT NOT NULL,
    fuel_limit TEXT NOT NULL,
    original_filename TEXT,
    last_searched_at TEXT,
    last_found INTEGER,
    last_plan_id INTEGER,
    last_result_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    pos INTEGER NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    time_label TEXT NOT NULL DEFAULT '',
    cur_refuel INTEGER NOT NULL,
    cur_consume INTEGER NOT NULL,
    alt_refuel INTEGER NOT NULL,
    alt_consume INTEGER NOT NULL,
    UNIQUE(case_id, pos)
);

CREATE TABLE IF NOT EXISTS verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    shift_pos INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    verified_at TEXT NOT NULL,
    revoked_at TEXT,
    UNIQUE(case_id, shift_pos)
);

CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    swaps_json TEXT NOT NULL,
    swap_count INTEGER NOT NULL,
    total_consume TEXT NOT NULL,
    conclusion TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_shifts_case ON shifts(case_id, pos);
CREATE INDEX IF NOT EXISTS idx_verifications_case ON verifications(case_id);
CREATE INDEX IF NOT EXISTS idx_plans_case ON plans(case_id, id);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def resolve_db_path(configured: str | None = None) -> str:
    path = configured or os.environ.get("AUDIT_DB")
    if path:
        return path
    # 默认放到项目根的 data/audit.db
    root = Path(__file__).resolve().parent.parent
    data_dir = root / "data"
    data_dir.mkdir(exist_ok=True)
    return str(data_dir / "audit.db")


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        db_path = current_db_path()
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        g.db = conn
    return g.db


def current_db_path() -> str:
    from flask import current_app

    return resolve_db_path(current_app.config.get("AUDIT_DB_PATH"))


def close_db(_exc: BaseException | None = None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(app: Flask | None = None) -> None:
    """可在应用启动时直接调用（不依赖请求上下文）。"""
    if app is not None:
        db_path = resolve_db_path(app.config.get("AUDIT_DB_PATH"))
    else:
        db_path = resolve_db_path()
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)

    with app.app_context():
        init_db(app)


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------


def create_case(
    *,
    name: str,
    initial_stock: str,
    final_stock: str,
    capacity: str,
    fuel_limit: str,
    shifts: list[Any],
    original_filename: str | None = None,
) -> int:
    db = get_db()
    now = utc_now_iso()
    cur = db.execute(
        """
        INSERT INTO cases (name, initial_stock, final_stock, capacity, fuel_limit,
                           original_filename, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (name, initial_stock, final_stock, capacity, fuel_limit, original_filename, now),
    )
    case_id = cur.lastrowid
    for shift in shifts:
        db.execute(
            """
            INSERT INTO shifts (case_id, pos, label, time_label,
                                cur_refuel, cur_consume, alt_refuel, alt_consume)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                shift.pos,
                shift.display_name,
                shift.time_label,
                shift.current.refuel,
                shift.current.consume,
                shift.alternative.refuel,
                shift.alternative.consume,
            ),
        )
    db.commit()
    return case_id


def list_cases() -> list[sqlite3.Row]:
    db = get_db()
    return list(
        db.execute(
            """
            SELECT c.*, (SELECT COUNT(*) FROM shifts s WHERE s.case_id = c.id) AS shift_count,
                   (SELECT COUNT(*) FROM verifications v
                      WHERE v.case_id = c.id AND v.revoked_at IS NULL) AS verified_count
            FROM cases c ORDER BY c.id DESC
            """
        ).fetchall()
    )


def get_case(case_id: int) -> sqlite3.Row | None:
    return get_db().execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()


def delete_case(case_id: int) -> None:
    db = get_db()
    db.execute("DELETE FROM cases WHERE id = ?", (case_id,))
    db.commit()


def list_shifts(case_id: int) -> list[sqlite3.Row]:
    return list(
        get_db()
        .execute("SELECT * FROM shifts WHERE case_id = ? ORDER BY pos", (case_id,))
        .fetchall()
    )


# ---------------------------------------------------------------------------
# Verifications
# ---------------------------------------------------------------------------


def list_verifications(case_id: int, *, active_only: bool = True) -> list[sqlite3.Row]:
    sql = "SELECT * FROM verifications WHERE case_id = ?"
    if active_only:
        sql += " AND revoked_at IS NULL"
    sql += " ORDER BY shift_pos"
    return list(get_db().execute(sql, (case_id,)).fetchall())


def verified_positions(case_id: int) -> set[int]:
    rows = list_verifications(case_id, active_only=True)
    return {int(r["shift_pos"]) for r in rows}


def set_verification(case_id: int, pos: int, verified: bool, note: str = "") -> None:
    db = get_db()
    now = utc_now_iso()
    existing = db.execute(
        "SELECT id FROM verifications WHERE case_id = ? AND shift_pos = ?",
        (case_id, pos),
    ).fetchone()
    if verified:
        if existing is None:
            db.execute(
                """
                INSERT INTO verifications (case_id, shift_pos, note, verified_at, revoked_at)
                VALUES (?, ?, ?, ?, NULL)
                """,
                (case_id, pos, note, now),
            )
        else:
            db.execute(
                """
                UPDATE verifications
                   SET revoked_at = NULL, verified_at = ?, note = ?
                 WHERE case_id = ? AND shift_pos = ?
                """,
                (now, note, case_id, pos),
            )
    else:
        if existing is not None:
            db.execute(
                "UPDATE verifications SET revoked_at = ? WHERE case_id = ? AND shift_pos = ?",
                (now, case_id, pos),
            )
    db.commit()


# ---------------------------------------------------------------------------
# Plans / search state
# ---------------------------------------------------------------------------


def find_plan_by_swaps(case_id: int, swaps: list[int]) -> sqlite3.Row | None:
    swaps_json = json.dumps(sorted(swaps))
    return get_db().execute(
        "SELECT * FROM plans WHERE case_id = ? AND swaps_json = ? ORDER BY id DESC LIMIT 1",
        (case_id, swaps_json),
    ).fetchone()


def add_plan(case_id: int, result: dict[str, Any]) -> int:
    plan = result["plan"]
    swaps = sorted(plan["swaps"])
    existing = find_plan_by_swaps(case_id, swaps)
    if existing is not None:
        return int(existing["id"])

    db = get_db()
    cur = db.execute(
        """
        INSERT INTO plans (case_id, swaps_json, swap_count, total_consume,
                           conclusion, result_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            case_id,
            json.dumps(swaps),
            plan["swap_count"],
            str(plan["total_consume"]),
            plan["conclusion"],
            json.dumps(result, ensure_ascii=False),
            utc_now_iso(),
        ),
    )
    db.commit()
    return int(cur.lastrowid)


def list_plans(case_id: int) -> list[sqlite3.Row]:
    return list(
        get_db()
        .execute("SELECT * FROM plans WHERE case_id = ? ORDER BY id DESC", (case_id,))
        .fetchall()
    )


def save_search_state(case_id: int, result: dict[str, Any], plan_id: int | None) -> None:
    db = get_db()
    db.execute(
        """
        UPDATE cases
           SET last_searched_at = ?, last_found = ?, last_plan_id = ?, last_result_json = ?
         WHERE id = ?
        """,
        (
            utc_now_iso(),
            1 if result.get("found") else 0,
            plan_id,
            json.dumps(result, ensure_ascii=False),
            case_id,
        ),
    )
    db.commit()
