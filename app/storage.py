"""SQLite 存储：航次核查、班报、核实记录、历史方案。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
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
        # WAL：枚举期间连接不再长期持有读锁，其他航次仍可写入；多 worker 下
        # 写-写仍由 BEGIN IMMEDIATE + busy_timeout 串行化。不改动任何旧记录。
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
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

# 同一航次在本进程内的方案写入串行锁（仅优化，跨进程靠 BEGIN IMMEDIATE）。
_case_plan_locks: dict[int, threading.Lock] = {}
_case_plan_locks_guard = threading.Lock()

# 为 True 时，add_plan 只写入、不提交，把提交时机让给外层 search_save 事务，
# 从而保证“历史方案 + 最近一次搜索结果”在同一个 SQLite 事务里生效。
_search_save_active: ContextVar[bool] = ContextVar("search_save_active", default=False)


def _case_plan_lock(case_id: int) -> threading.Lock:
    with _case_plan_locks_guard:
        lock = _case_plan_locks.get(case_id)
        if lock is None:
            lock = threading.Lock()
            _case_plan_locks[case_id] = lock
        return lock


def _begin_immediate(db: sqlite3.Connection) -> bool:
    """开启（或复用）一个事务，并尽量立即取得 SQLite 写锁。

    返回是否由本次调用新开启事务；若连接上已有未提交事务（Python sqlite3
    隐式开启或外层 search_save 已开启），则直接复用。
    """
    if db.in_transaction:
        return False
    db.execute("BEGIN IMMEDIATE")
    return True


def _normalize_swaps(value: Any) -> list[int] | None:
    try:
        return sorted(int(x) for x in value)
    except (TypeError, ValueError):
        return None


def _swaps_from_stored_json(raw: Any) -> list[int] | None:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list):
        return None
    return _normalize_swaps(value)


def find_plan_by_swaps(case_id: int, swaps: list[int]) -> sqlite3.Row | None:
    """找同一航次下同一组换班的已有方案。

    旧库可能存在同组多条记录 —— 一律沿用 id 最大（最后保存）的一条，
    不改动、不去重旧记录。比较时解析 JSON，兼容旧记录里不同的空格/顺序。
    """
    target = _normalize_swaps(swaps)
    if target is None:
        return None
    db = get_db()

    # 应用自身写入的标准格式，先走精确匹配（保留 ORDER BY id DESC 取最后一条）。
    exact = json.dumps(target)
    row = db.execute(
        "SELECT * FROM plans WHERE case_id = ? AND swaps_json = ? "
        "ORDER BY id DESC LIMIT 1",
        (case_id, exact),
    ).fetchone()
    if row is not None:
        return row

    # 兜底：逐条解析比对，兼容旧库中非标准 JSON 格式（如 "[1,4]" 无空格）。
    rows = db.execute(
        "SELECT * FROM plans WHERE case_id = ? ORDER BY id DESC",
        (case_id,),
    ).fetchall()
    for candidate in rows:
        if _swaps_from_stored_json(candidate["swaps_json"]) == target:
            return candidate
    return None


def _insert_plan_row(db: sqlite3.Connection, case_id: int, result: dict[str, Any]) -> int:
    plan = result["plan"]
    swaps = sorted(plan["swaps"])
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
    return int(cur.lastrowid)


def add_plan(case_id: int, result: dict[str, Any]) -> int:
    """幂等保存方案并返回方案号。

    - 同航次同组换班沿用最后一条已有方案（旧库重复记录也取最大 id）；
    - BEGIN IMMEDIATE + 锁内复查，保证两个并发请求（含 gunicorn 多 worker）
      同时发现新方案时也只插入一条、拿到同一个方案号；
    - 独立调用时自行提交；处于 search_save 事务内时只写入，由外层统一提交。
    """
    plan = result["plan"]
    swaps = sorted(plan["swaps"])
    db = get_db()

    with _case_plan_lock(case_id):
        began = False
        try:
            began = _begin_immediate(db)
            existing = find_plan_by_swaps(case_id, swaps)
            if existing is not None:
                plan_id = int(existing["id"])
            else:
                try:
                    plan_id = _insert_plan_row(db, case_id, result)
                except sqlite3.IntegrityError:
                    # 兜底：极端竞争下若存在唯一约束，复查并沿用已有记录。
                    existing = find_plan_by_swaps(case_id, swaps)
                    if existing is None:
                        raise
                    plan_id = int(existing["id"])

            if began and not _search_save_active.get():
                db.commit()
            return plan_id
        except BaseException:
            if began:
                try:
                    db.rollback()
                except sqlite3.Error:
                    pass
            raise


@contextmanager
def search_save(case_id: int):
    """把“新增/沿用方案 + 更新最近一次搜索”包成一个原子事务。

    枚举在进入上下文之前完成，因此枚举期间不持有任何写锁，其他航次照常保存。
    正常路径下 save_search_state 会提交；若它被替换/未提交，退出时兜底提交；
    任一步骤报错则回滚，本次请求插入的方案不会残留。
    """
    token = _search_save_active.set(True)
    try:
        yield
    except BaseException:
        db = get_db()
        try:
            if db.in_transaction:
                db.rollback()
        except sqlite3.Error:
            pass
        raise
    else:
        db = get_db()
        try:
            if db.in_transaction:
                db.commit()
        except BaseException:
            try:
                db.rollback()
            except sqlite3.Error:
                pass
            raise
    finally:
        _search_save_active.reset(token)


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


def save_search_result(case_id: int, result: dict[str, Any]) -> int | None:
    """搜索成功后的统一落库入口：方案幂等入库，最近搜索状态同事务更新。

    返回方案号；未找到方案时返回 None。网页路由与 JSON API 共用此入口，
    以保证两边行为完全一致。
    """
    with search_save(case_id):
        plan_id = add_plan(case_id, result) if result.get("found") else None
        # 经模块全局名调用，便于测试 / 调用方替换 save_search_state。
        save_search_state(case_id, result, plan_id)
        return plan_id
