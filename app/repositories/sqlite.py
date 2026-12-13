import asyncio
import sqlite3
import time
import uuid
from pathlib import Path

from app.config import settings


def db_conn(db_path: Path | None = None) -> sqlite3.Connection:
    target = db_path or settings.db_file
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path | None = None) -> None:
    with db_conn(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                credits INTEGER NOT NULL DEFAULT 0 CHECK (credits >= 0),
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_packs (
                user_id INTEGER NOT NULL,
                short_name TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                pack_type TEXT NOT NULL DEFAULT 'emoji',
                created_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, short_name)
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_user_packs_lower_name
            ON user_packs (user_id, lower(short_name))
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS invoices (
                payload TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                status TEXT NOT NULL DEFAULT 'pending',
                charge_id TEXT UNIQUE,
                created_at INTEGER NOT NULL,
                paid_at INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pack_reservations (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                short_name TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                pack_type TEXT NOT NULL DEFAULT 'emoji',
                status TEXT NOT NULL DEFAULT 'reserved',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_pack_res_active
            ON pack_reservations (user_id, lower(short_name))
            WHERE status = 'reserved'
            """
        )


class SqliteBillingRepo:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path
        self._lock = asyncio.Lock()

    def _conn(self) -> sqlite3.Connection:
        return db_conn(self.db_path)

    async def _run(self, fn):
        async with self._lock:
            return await asyncio.to_thread(fn)

    async def get_user_state(self, user_id: int) -> tuple[int, list[dict]]:
        def _op():
            with self._conn() as conn:
                row = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
                credits = int(row["credits"]) if row else 0
                rows = conn.execute(
                    "SELECT short_name, title, pack_type FROM user_packs WHERE user_id = ? ORDER BY created_at DESC",
                    (user_id,),
                ).fetchall()
                packs = [
                    {"shortName": r["short_name"], "title": r["title"], "packType": r["pack_type"]}
                    for r in rows
                ]
                return credits, packs

        return await self._run(_op)

    async def has_pack(self, user_id: int, short_name_lower: str) -> bool:
        def _op():
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT 1 FROM user_packs WHERE user_id = ? AND lower(short_name) = ?",
                    (user_id, short_name_lower),
                ).fetchone()
                return row is not None

        return await self._run(_op)

    async def create_invoice(self, payload: str, user_id: int, amount: int) -> None:
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute(
                    "INSERT INTO invoices (payload, user_id, amount, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
                    (payload, user_id, amount, now),
                )

        await self._run(_op)

    async def check_pre_checkout(self, payload: str, user_id: int, currency: str, total_amount: int) -> bool:
        if currency != "XTR":
            return False

        def _op():
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT user_id, amount, status FROM invoices WHERE payload = ?",
                    (payload,),
                ).fetchone()
                if not row:
                    return False
                return int(row["user_id"]) == user_id and int(row["amount"]) == total_amount and row["status"] == "pending"

        return await self._run(_op)

    async def mark_invoice_paid(self, payload: str, user_id: int, currency: str, total_amount: int, charge_id: str) -> bool:
        if currency != "XTR" or not charge_id:
            return False
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                dup = conn.execute("SELECT 1 FROM invoices WHERE charge_id = ?", (charge_id,)).fetchone()
                if dup:
                    conn.rollback()
                    return False
                cur = conn.execute(
                    """
                    UPDATE invoices
                    SET status = 'paid', charge_id = ?, paid_at = ?
                    WHERE payload = ? AND user_id = ? AND amount = ? AND status = 'pending'
                    """,
                    (charge_id, now, payload, user_id, total_amount),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return False
                conn.execute(
                    """
                    INSERT INTO users (user_id, credits, updated_at) VALUES (?, 1, ?)
                    ON CONFLICT(user_id) DO UPDATE SET credits = credits + 1, updated_at = excluded.updated_at
                    """,
                    (user_id, now),
                )
                conn.commit()
                return True

        return await self._run(_op)

    async def grant_credits(self, user_id: int, count: int) -> int:
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT INTO users (user_id, credits, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET credits = MAX(0, credits + ?), updated_at = excluded.updated_at
                    """,
                    (user_id, max(0, count), now, count),
                )
                row = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
                conn.commit()
                return int(row["credits"]) if row else 0

        return await self._run(_op)

    async def reserve_pack_credit(
        self, user_id: int, short_name: str, title: str, pack_type: str, *, now: int | None = None
    ) -> dict:
        ts = int(time.time()) if now is None else now

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                urow = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
                cur_credits = int(urow["credits"]) if urow else 0
                prow = conn.execute(
                    "SELECT 1 FROM user_packs WHERE user_id = ? AND lower(short_name) = ?",
                    (user_id, short_name.lower()),
                ).fetchone()
                if prow:
                    conn.commit()
                    return {"ok": True, "is_paid": True, "reservation_id": None, "credits": cur_credits, "conflict": False}

                cur = conn.execute(
                    "UPDATE users SET credits = credits - 1, updated_at = ? WHERE user_id = ? AND credits > 0",
                    (ts, user_id),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "is_paid": False, "reservation_id": None, "credits": 0, "conflict": False}

                res_id = str(uuid.uuid4())
                try:
                    conn.execute(
                        """
                        INSERT INTO pack_reservations (id, user_id, short_name, title, pack_type, status, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, 'reserved', ?, ?)
                        """,
                        (res_id, user_id, short_name, title[:64], pack_type, ts, ts),
                    )
                except sqlite3.IntegrityError:
                    conn.rollback()
                    return {"ok": False, "is_paid": False, "reservation_id": None, "credits": cur_credits, "conflict": True}

                conn.commit()
                return {"ok": True, "is_paid": False, "reservation_id": res_id, "credits": cur_credits - 1, "conflict": False}

        return await self._run(_op)

    async def commit_pack_reservation(
        self, reservation_id: str, user_id: int, short_name: str, title: str, pack_type: str
    ) -> int:
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE pack_reservations
                    SET status = 'committed', updated_at = ?
                    WHERE id = ? AND user_id = ? AND status IN ('reserved', 'committed')
                    """,
                    (now, reservation_id, user_id),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO user_packs (user_id, short_name, title, pack_type, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (user_id, short_name, title[:64], pack_type, now),
                )
                row = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
                conn.commit()
                return int(row["credits"]) if row else 0

        return await self._run(_op)

    async def refund_pack_reservation(self, reservation_id: str, user_id: int) -> bool:
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE pack_reservations
                    SET status = 'refunded', updated_at = ?
                    WHERE id = ? AND user_id = ? AND status = 'reserved'
                    """,
                    (now, reservation_id, user_id),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return False
                conn.execute(
                    """
                    INSERT INTO users (user_id, credits, updated_at) VALUES (?, 1, ?)
                    ON CONFLICT(user_id) DO UPDATE SET credits = credits + 1, updated_at = excluded.updated_at
                    """,
                    (user_id, now),
                )
                conn.commit()
                return True

        return await self._run(_op)

    async def list_stale_reservations(self, cutoff_ts: int, limit: int = 50) -> list[dict]:
        def _op():
            with self._conn() as conn:
                rows = conn.execute(
                    """
                    SELECT id, user_id, short_name, title, pack_type, created_at
                    FROM pack_reservations
                    WHERE status = 'reserved' AND created_at <= ?
                    ORDER BY created_at ASC
                    LIMIT ?
                    """,
                    (cutoff_ts, limit),
                ).fetchall()
                return [dict(r) for r in rows]

        return await self._run(_op)
