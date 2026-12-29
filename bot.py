#!/usr/bin/env python3
"""Royal Telegram referral bot.

Uses only Python's standard library and Telegram's Bot API long polling.

Environment variables:
  BOT_TOKEN                 Token from @BotFather, or use TELEGRAM_CREDENTIAL.
  TELEGRAM_CREDENTIAL       Muse Secure Vault credential name (e.g. custom.telegram).
  REFERRAL_REWARD           Rupees credited per successful referral. Default: 35
  MIN_WITHDRAWAL_REFERRALS  Referrals needed to unlock withdrawal. Default: 15
  WELCOME_BONUS             Rupees credited to a referred new user. Default: 0
  ADMIN_IDS                 Comma-separated Telegram IDs that handle payouts.
  DATABASE_PATH             Optional SQLite path. Default: bot.db beside this file.
  MINIAPP_PORT              Mini App HTTP port. Default: 8765
  MINI_APP_URL              Public HTTPS base URL of the Mini App. If unset,
                            miniapp_url.txt beside this file is read instead.

Withdrawal unlocks free automatically once a user reaches the referral
threshold. Users are never asked to pay to unlock or withdraw their earnings;
they only provide a Paytm/UPI detail for receiving the payout.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

BASE_DIR = Path(__file__).resolve().parent

# Launch event + payout confirmation schedule shown in bot and Mini App.
EVENT_TITLE = "🎉 Royal Launch Event"
EVENT_END_TEXT = "24 January 2027"
PAYOUT_CONFIRM_TEXT = "25 January 2027"
PAYOUT_SCHEDULE_TEXT = "Payouts are confirmed on the 1st and 15th of every month."


def adsgram_block_id() -> str | None:
    value = os.environ.get("ADSGRAM_BLOCK_ID", "").strip()
    if value:
        return value
    try:
        value = (BASE_DIR / "adsgram_block_id.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def channel_url() -> str:
    """Official updates channel link, once the owner creates the channel."""
    env_url = os.getenv("CHANNEL_URL", "").strip()
    if env_url:
        return env_url
    url_file = BASE_DIR / "channel_url.txt"
    try:
        return url_file.read_text().strip()
    except OSError:
        return ""


def env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise SystemExit(f"{name} must be a whole number") from exc
    if parsed < 0:
        raise SystemExit(f"{name} cannot be negative")
    return parsed


def money(amount: int) -> str:
    return f"₹{amount:,}"


@dataclass(frozen=True)
class Config:
    token: str = ""
    credential_name: str = ""
    referral_reward: int = 10
    min_withdrawal_referrals: int = 15
    min_withdrawal_amount: int = 1300
    withdrawal_fee: int = 15
    welcome_bonus: int = 0
    admin_ids: frozenset[int] = frozenset()
    database_path: Path = BASE_DIR / "bot.db"
    miniapp_port: int = 8765
    mini_app_url: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        token = os.getenv("BOT_TOKEN", "").strip()
        credential_name = os.getenv("TELEGRAM_CREDENTIAL", "").strip()
        if not token and not credential_name:
            raise SystemExit(
                "BOT_TOKEN or TELEGRAM_CREDENTIAL is missing. "
                "Create a bot with @BotFather first."
            )

        admin_ids: set[int] = set()
        for raw_id in os.getenv("ADMIN_IDS", "").split(","):
            raw_id = raw_id.strip()
            if raw_id:
                try:
                    admin_ids.add(int(raw_id))
                except ValueError as exc:
                    raise SystemExit("ADMIN_IDS must contain comma-separated numeric IDs") from exc

        db_value = os.getenv("DATABASE_PATH", "").strip()
        database_path = Path(db_value).expanduser() if db_value else BASE_DIR / "bot.db"
        if not database_path.is_absolute():
            database_path = (Path.cwd() / database_path).resolve()

        return cls(
            token=token,
            credential_name=credential_name,
            referral_reward=env_int("REFERRAL_REWARD", 10),
            min_withdrawal_referrals=env_int("MIN_WITHDRAWAL_REFERRALS", 15),
            min_withdrawal_amount=env_int("MIN_WITHDRAWAL_AMOUNT", 1300),
            withdrawal_fee=env_int("WITHDRAWAL_FEE", 15),
            welcome_bonus=env_int("WELCOME_BONUS", 0),
            admin_ids=frozenset(admin_ids),
            database_path=database_path,
            miniapp_port=env_int("PORT", env_int("MINIAPP_PORT", 8765)),
            mini_app_url=os.getenv("MINI_APP_URL", "").strip(),
        )


class Store:
    """SQLite-backed users, referrals, balances, ledger, and withdrawals."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self._create_schema()

    def close(self) -> None:
        self.conn.close()

    def _create_schema(self) -> None:
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    telegram_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
                    referred_by INTEGER REFERENCES users(telegram_id),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS referrals (
                    referred_id INTEGER PRIMARY KEY REFERENCES users(telegram_id),
                    referrer_id INTEGER NOT NULL REFERENCES users(telegram_id),
                    reward INTEGER NOT NULL CHECK (reward >= 0),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CHECK (referred_id <> referrer_id)
                );

                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL REFERENCES users(telegram_id),
                    amount INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    related_user_id INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS game_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL REFERENCES users(telegram_id),
                    secret INTEGER NOT NULL,
                    tries_left INTEGER NOT NULL DEFAULT 3,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS user_states (
                    telegram_id INTEGER PRIMARY KEY REFERENCES users(telegram_id),
                    state TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS withdrawal_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL REFERENCES users(telegram_id),
                    amount INTEGER NOT NULL CHECK (amount > 0),
                    fee INTEGER NOT NULL DEFAULT 0 CHECK (fee >= 0),
                    payout_detail TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'rejected')),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    decided_at TEXT
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    reward INTEGER NOT NULL CHECK (reward >= 0),
                    kind TEXT NOT NULL DEFAULT 'link',
                    url TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS task_completions (
                    telegram_id INTEGER NOT NULL REFERENCES users(telegram_id),
                    task_id TEXT NOT NULL REFERENCES tasks(id),
                    reward INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (telegram_id, task_id)
                );

                CREATE INDEX IF NOT EXISTS idx_referrals_referrer
                    ON referrals(referrer_id);
                CREATE INDEX IF NOT EXISTS idx_transactions_user
                    ON transactions(telegram_id, id DESC);
                CREATE INDEX IF NOT EXISTS idx_withdrawals_status
                    ON withdrawal_requests(status, id);
                """
            )
            columns = {
                row[1]
                for row in self.conn.execute(
                    "PRAGMA table_info(withdrawal_requests)"
                ).fetchall()
            }
            if "fee" not in columns:
                self.conn.execute(
                    "ALTER TABLE withdrawal_requests "
                    "ADD COLUMN fee INTEGER NOT NULL DEFAULT 0"
                )
            with self.conn:
                self.conn.executemany(
                    """INSERT OR IGNORE INTO tasks
                       (id, title, description, reward, kind, url, sort_order)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    [
                        ("join_channel", "📢 Join Official Channel",
                         "Join @ReferSetuOfficial for daily updates and offers.",
                         5, "join_channel", "https://t.me/ReferSetuOfficial", 1),
                        ("watch_ad", "📺 Watch an Ad",
                         "Watch one ad in the Watch Ad & Earn card.",
                         2, "watch_ad", "", 2),
                    ],
                )

    def register_user(
        self,
        telegram_id: int,
        username: str | None,
        first_name: str | None,
        referrer_id: int | None,
        referral_reward: int,
        welcome_bonus: int,
    ) -> dict[str, Any]:
        """Register a user once and credit a valid first referral atomically."""
        with self.conn:
            existing = self.conn.execute(
                "SELECT telegram_id FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if existing:
                self.conn.execute(
                    """
                    UPDATE users SET username = ?, first_name = ?
                    WHERE telegram_id = ?
                    """,
                    (username, first_name, telegram_id),
                )
                return {"created": False, "referrer_id": None, "reward": 0}

            valid_referrer: int | None = None
            if referrer_id is not None and referrer_id != telegram_id:
                row = self.conn.execute(
                    "SELECT telegram_id FROM users WHERE telegram_id = ?", (referrer_id,)
                ).fetchone()
                if row:
                    valid_referrer = referrer_id

            self.conn.execute(
                """
                INSERT INTO users (telegram_id, username, first_name, balance, referred_by)
                VALUES (?, ?, ?, 0, ?)
                """,
                (telegram_id, username, first_name, valid_referrer),
            )

            if valid_referrer is not None:
                self.conn.execute(
                    """
                    INSERT INTO referrals (referred_id, referrer_id, reward)
                    VALUES (?, ?, ?)
                    """,
                    (telegram_id, valid_referrer, referral_reward),
                )
                self._credit_locked(
                    valid_referrer, referral_reward, "referral_reward", telegram_id
                )
                if welcome_bonus:
                    self._credit_locked(
                        telegram_id, welcome_bonus, "welcome_bonus", valid_referrer
                    )

            return {
                "created": True,
                "referrer_id": valid_referrer,
                "reward": referral_reward if valid_referrer is not None else 0,
            }

    def _credit_locked(
        self, telegram_id: int, amount: int, kind: str, related_user_id: int | None
    ) -> None:
        if amount == 0:
            return
        self.conn.execute(
            "UPDATE users SET balance = balance + ? WHERE telegram_id = ?",
            (amount, telegram_id),
        )
        self.conn.execute(
            """
            INSERT INTO transactions (telegram_id, amount, kind, related_user_id)
            VALUES (?, ?, ?, ?)
            """,
            (telegram_id, amount, kind, related_user_id),
        )

    def add_coins(self, telegram_id: int, amount: int, kind: str = "admin_credit") -> bool:
        if amount <= 0:
            return False
        with self.conn:
            row = self.conn.execute(
                "SELECT telegram_id FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if not row:
                return False
            self._credit_locked(telegram_id, amount, kind, None)
        return True

    def wallet(self, telegram_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT
                u.telegram_id,
                u.username,
                u.first_name,
                u.balance,
                (SELECT COUNT(*) FROM referrals r WHERE r.referrer_id = u.telegram_id)
                    AS referral_count,
                (SELECT COALESCE(SUM(reward), 0) FROM referrals r
                 WHERE r.referrer_id = u.telegram_id)
                    AS referral_total,
                (SELECT COALESCE(SUM(amount), 0) FROM transactions t
                 WHERE t.telegram_id = u.telegram_id AND t.kind = 'referral_reward')
                    AS total_earned,
                (SELECT COUNT(*) FROM withdrawal_requests w
                 WHERE w.telegram_id = u.telegram_id AND w.status = 'pending')
                    AS pending_withdrawals
            FROM users u
            WHERE u.telegram_id = ?
            """,
            (telegram_id,),
        ).fetchone()
        return dict(row) if row else None

    def referral_history(
        self, telegram_id: int, limit: int = 30
    ) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT
                r.referred_id AS telegram_id,
                u.username,
                u.first_name,
                r.reward,
                r.created_at
            FROM referrals r
            JOIN users u ON u.telegram_id = r.referred_id
            WHERE r.referrer_id = ?
            ORDER BY r.created_at DESC, r.referred_id DESC
            LIMIT ?
            """,
            (telegram_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def set_state(self, telegram_id: int, state: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO user_states (telegram_id, state, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    state = excluded.state,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (telegram_id, state),
            )

    def get_state(self, telegram_id: int) -> str | None:
        row = self.conn.execute(
            "SELECT state FROM user_states WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
        return str(row["state"]) if row else None

    def clear_state(self, telegram_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM user_states WHERE telegram_id = ?", (telegram_id,)
            )

    def create_withdrawal(
        self,
        telegram_id: int,
        payout_detail: str,
        min_referrals: int,
        amount: int | None = None,
        min_amount: int = 500,
        fee: int = 15,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Hold the selected amount and create one pending withdrawal request.

        Returns (request, None) on success or (None, error_code) on failure.
        The balance is deducted immediately so the same money cannot be
        withdrawn twice; rejecting the request refunds it.
        """
        payout_detail = payout_detail.strip()
        if not payout_detail:
            return None, "invalid_payout_detail"

        with self.conn:
            wallet = self.wallet(telegram_id)
            if not wallet:
                return None, "user_not_found"
            if int(wallet["referral_count"]) < min_referrals:
                return None, "not_enough_referrals"
            if int(wallet["pending_withdrawals"]) > 0:
                return None, "withdrawal_already_pending"

            balance = int(wallet["balance"])
            if amount is None:
                amount = balance
            if balance <= 0:
                return None, "zero_balance"
            if amount < min_amount:
                return None, "below_minimum"
            if amount > balance:
                return None, "insufficient_balance"

            cursor = self.conn.execute(
                """
                UPDATE users SET balance = balance - ?
                WHERE telegram_id = ? AND balance >= ?
                """,
                (amount, telegram_id, amount),
            )
            if cursor.rowcount != 1:
                return None, "balance_changed"

            self.conn.execute(
                """
                INSERT INTO transactions (telegram_id, amount, kind, related_user_id)
                VALUES (?, ?, 'withdrawal_hold', NULL)
                """,
                (telegram_id, -amount),
            )
            cursor = self.conn.execute(
                """
                INSERT INTO withdrawal_requests (telegram_id, amount, fee, payout_detail)
                VALUES (?, ?, ?, ?)
                """,
                (telegram_id, amount, fee, payout_detail),
            )
            request_id = int(cursor.lastrowid)

        return {
            "id": request_id,
            "telegram_id": telegram_id,
            "amount": amount,
            "fee": fee,
            "net_amount": amount - fee,
            "payout_detail": payout_detail,
            "status": "pending",
        }, None

    def pending_withdrawals(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT
                w.id,
                w.telegram_id,
                w.amount,
                w.fee,
                w.payout_detail,
                w.status,
                w.created_at,
                u.username,
                u.first_name
            FROM withdrawal_requests w
            JOIN users u ON u.telegram_id = w.telegram_id
            WHERE w.status = 'pending'
            ORDER BY w.id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def pending_withdrawal_for(self, telegram_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT id, telegram_id, amount, fee, payout_detail, status, created_at
            FROM withdrawal_requests
            WHERE telegram_id = ? AND status = 'pending'
            ORDER BY id DESC
            LIMIT 1
            """,
            (telegram_id,),
        ).fetchone()
        return dict(row) if row else None

    def decide_withdrawal(
        self, request_id: int, approve: bool
    ) -> dict[str, Any] | None:
        """Approve a pending payout, or reject it and refund the held balance."""
        with self.conn:
            row = self.conn.execute(
                """
                SELECT id, telegram_id, amount, fee, payout_detail, status
                FROM withdrawal_requests
                WHERE id = ? AND status = 'pending'
                """,
                (request_id,),
            ).fetchone()
            if not row:
                return None

            new_status = "approved" if approve else "rejected"
            cursor = self.conn.execute(
                """
                UPDATE withdrawal_requests
                SET status = ?, decided_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'pending'
                """,
                (new_status, request_id),
            )
            if cursor.rowcount != 1:
                return None

            if not approve:
                self._credit_locked(
                    int(row["telegram_id"]),
                    int(row["amount"]),
                    "withdrawal_refund",
                    None,
                )

            return {
                "id": int(row["id"]),
                "telegram_id": int(row["telegram_id"]),
                "amount": int(row["amount"]),
                "fee": int(row["fee"]),
                "net_amount": int(row["amount"]) - int(row["fee"]),
                "payout_detail": row["payout_detail"],
                "status": new_status,
            }

    def leaderboard(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT
                u.telegram_id,
                u.username,
                u.first_name,
                u.balance,
                COUNT(r.referred_id) AS referral_count,
                COALESCE(SUM(r.reward), 0) AS referral_total
            FROM users u
            LEFT JOIN referrals r ON r.referrer_id = u.telegram_id
            GROUP BY u.telegram_id
            ORDER BY referral_count DESC, referral_total DESC, u.created_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def ad_rewards_today(self, telegram_id: int, kind: str = "ad_reward") -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM transactions WHERE telegram_id=? AND kind=? AND date(created_at)=date('now')",
            (telegram_id, kind),
        ).fetchone()
        return int(row["c"])

    def credit_ad_reward(self, telegram_id: int, amount: int, daily_limit: int, kind: str = "ad_reward") -> tuple[bool, str]:
        if kind not in {"ad_reward", "monetag_reward"}:
            return False, "bad_network"
        if not self.conn.execute("SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,)).fetchone():
            return False, "user_not_found"
        if self.ad_rewards_today(telegram_id, kind) >= daily_limit:
            return False, "daily_limit"
        self.conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?", (amount, telegram_id))
        self.conn.execute(
            "INSERT INTO transactions (telegram_id, amount, kind, related_user_id) VALUES (?, ?, ?, NULL)",
            (telegram_id, amount, kind),
        )
        self.conn.commit()
        return True, "credited"

    def list_tasks(self, telegram_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT t.id, t.title, t.description, t.reward, t.kind, t.url,
                   CASE WHEN c.task_id IS NULL THEN 0 ELSE 1 END AS completed
            FROM tasks t
            LEFT JOIN task_completions c
              ON c.task_id = t.id AND c.telegram_id = ?
            WHERE t.active = 1
            ORDER BY t.sort_order ASC, t.created_at ASC
            """,
            (telegram_id,),
        ).fetchall()
        return [
            {**dict(row), "reward": int(row["reward"]),
             "completed": bool(row["completed"])}
            for row in rows
        ]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND active = 1", (task_id,)
        ).fetchone()
        return dict(row) if row else None

    def add_task(self, task_id: str, title: str, description: str,
                 reward: int, kind: str = "link", url: str = "") -> bool:
        """Admin helper: add a new task users can complete once."""
        if reward < 0 or not task_id or not title:
            return False
        with self.conn:
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO tasks
                   (id, title, description, reward, kind, url, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?,
                           (SELECT COALESCE(MAX(sort_order), 0) + 1 FROM tasks))""",
                (task_id, title, description, reward, kind, url),
            )
        return cur.rowcount > 0

    def has_watched_ad(self, telegram_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM transactions WHERE telegram_id=? AND kind='ad_reward' LIMIT 1",
            (telegram_id,),
        ).fetchone()
        return row is not None

    def complete_task(self, telegram_id: int, task_id: str) -> tuple[bool, str, int]:
        """Credit a task reward once. Returns (ok, code, reward)."""
        task = self.get_task(task_id)
        if task is None:
            return False, "task_not_found", 0
        if not self.conn.execute(
            "SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,)
        ).fetchone():
            return False, "user_not_found", 0
        reward = int(task["reward"])
        try:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO task_completions (telegram_id, task_id, reward) VALUES (?, ?, ?)",
                    (telegram_id, task_id, reward),
                )
                self._credit_locked(telegram_id, reward, "task_reward", None)
        except sqlite3.IntegrityError:
            return False, "already_completed", 0
        return True, "credited", reward

    def game_plays_today(self, telegram_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM game_sessions WHERE telegram_id=? AND date(created_at)=date('now')",
            (telegram_id,),
        ).fetchone()
        return int(row["c"])

    def game_wins_today(self, telegram_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM transactions WHERE telegram_id=? AND kind='game_reward' AND date(created_at)=date('now')",
            (telegram_id,),
        ).fetchone()
        return int(row["c"])

    def start_game(self, telegram_id: int) -> tuple[int | None, str]:
        if not self.conn.execute("SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,)).fetchone():
            return None, "user_not_found"
        if self.game_plays_today(telegram_id) >= 3:
            return None, "daily_limit"
        self.conn.execute(
            "UPDATE game_sessions SET status='abandoned' WHERE telegram_id=? AND status='active'",
            (telegram_id,),
        )
        cur = self.conn.execute(
            "INSERT INTO game_sessions (telegram_id, secret, tries_left) VALUES (?, ?, 3)",
            (telegram_id, random.randint(1, 100)),
        )
        self.conn.commit()
        return int(cur.lastrowid), "started"

    def guess_game(self, telegram_id: int, guess: int) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM game_sessions WHERE telegram_id=? AND status='active' ORDER BY id DESC LIMIT 1",
            (telegram_id,),
        ).fetchone()
        if not row:
            return {"ok": False, "error": "no_game"}
        secret = int(row["secret"]); tries = int(row["tries_left"]) - 1
        if guess == secret:
            reward = 10 if tries == 2 else (7 if tries == 1 else 5)
            if self.game_wins_today(telegram_id) >= 1:
                reward = 0
            self.conn.execute("UPDATE game_sessions SET status='won', tries_left=? WHERE id=?", (tries, row["id"]))
            if reward:
                self.conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?", (reward, telegram_id))
                self.conn.execute(
                    "INSERT INTO transactions (telegram_id, amount, kind, related_user_id) VALUES (?, ?, 'game_reward', NULL)",
                    (telegram_id, reward),
                )
            self.conn.commit()
            return {"ok": True, "result": "won", "reward": reward, "secret": secret}
        if tries <= 0:
            self.conn.execute("UPDATE game_sessions SET status='lost', tries_left=0 WHERE id=?", (row["id"],))
            self.conn.commit()
            return {"ok": True, "result": "lost", "secret": secret, "tries_left": 0}
        self.conn.execute("UPDATE game_sessions SET tries_left=? WHERE id=?", (tries, row["id"]))
        self.conn.commit()
        return {"ok": True, "result": "higher" if guess < secret else "lower", "tries_left": tries}

    def stats(self) -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM users) AS users,
                (SELECT COUNT(*) FROM referrals) AS referrals,
                (SELECT COALESCE(SUM(balance), 0) FROM users) AS balance_in_wallets,
                (SELECT COUNT(*) FROM withdrawal_requests WHERE status = 'pending')
                    AS pending_withdrawals,
                (SELECT COALESCE(SUM(amount), 0) FROM withdrawal_requests
                 WHERE status = 'pending') AS pending_amount
            """
        ).fetchone()
        return {key: int(row[key]) for key in row.keys()}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any) -> None:
        raise RuntimeError("redirect refused, verify the endpoint")


class TelegramAPI:
    def __init__(self, token: str = "", credential_name: str = ""):
        self.token = token
        self.credential_name = credential_name
        self.opener = urllib.request.build_opener(_NoRedirect())

    def _url(self, method: str) -> str:
        if self.credential_name:
            # The real token stays in Muse's Secure Vault; a surrogate is
            # swapped in only on the approved request to api.telegram.org.
            sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
            from dynamic_credentials import dynamic_credential_entry

            entry = dynamic_credential_entry(self.credential_name)
            placement = entry.get("placement")
            if not (isinstance(placement, dict) and "url_path_segment" in placement):
                raise RuntimeError("Telegram credential is not a URL path segment")
            # Keep the surrogate unencoded: Muse recognises and swaps the
            # literal surrogate in the approved api.telegram.org request.
            surrogate = str(entry["surrogate"]).strip()
            return f"https://api.telegram.org/bot{surrogate}/{method}"
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        data = json.dumps(payload or {}).encode("utf-8")
        request = urllib.request.Request(
            self._url(method),
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=40) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Telegram API {method} failed: {detail}") from exc
        if not body.get("ok"):
            raise RuntimeError(f"Telegram API {method} failed: {body}")
        return body.get("result")


def parse_referrer(text: str) -> int | None:
    parts = text.strip().split(maxsplit=1)
    if len(parts) != 2:
        return None
    payload = parts[1].strip()
    if not payload.startswith("ref_"):
        return None
    try:
        return int(payload[4:])
    except ValueError:
        return None


def display_name(user: dict[str, Any]) -> str:
    if user.get("username"):
        return f"@{user['username']}"
    return str(user.get("first_name") or user["telegram_id"])


def valid_payout_detail(text: str) -> bool:
    """Accept a Paytm mobile number or a UPI ID, without spaces."""
    value = text.strip()
    if not 5 <= len(value) <= 64 or any(char.isspace() for char in value):
        return False
    if re.fullmatch(r"\+?\d{10,15}", value):
        return True
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{2,}@[A-Za-z][A-Za-z0-9._-]{1,}", value))


# ---------------------------------------------------------------------------
# Telegram Mini App: signed per-user links + JSON API + static server.
#
# The bot token lives in a secure vault, so Telegram initData cannot be
# HMAC-checked here. Instead the bot hands each user a personal URL signed
# with a local secret (.miniapp_secret, never shared or zipped). The API
# only answers when the signature matches and has not expired.
# ---------------------------------------------------------------------------

MINIAPP_SECRET_PATH = BASE_DIR / ".miniapp_secret"
MINIAPP_URL_FILE = BASE_DIR / "miniapp_url.txt"
MINIAPP_INDEX = BASE_DIR / "webapp" / "index.html"
if not MINIAPP_INDEX.exists():
    MINIAPP_INDEX = BASE_DIR / "index.html"
MINIAPP_LINK_TTL_SECONDS = 7 * 24 * 60 * 60


def get_or_create_miniapp_secret(path: Path = MINIAPP_SECRET_PATH) -> bytes:
    """Load the Mini App signing secret (env on hosted deploys, else file)."""
    env_secret = os.getenv("MINIAPP_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    if path.exists():
        secret = path.read_text(encoding="utf-8").strip()
        if secret:
            return secret.encode("utf-8")
    secret = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(secret + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return secret.encode("utf-8")


def sign_miniapp_params(
    telegram_id: int,
    secret: bytes,
    ttl_seconds: int = MINIAPP_LINK_TTL_SECONDS,
    now: int | None = None,
) -> dict[str, Any]:
    expires = int(now if now is not None else time.time()) + ttl_seconds
    message = f"{telegram_id}.{expires}".encode("utf-8")
    signature = hmac.new(secret, message, hashlib.sha256).hexdigest()
    return {"uid": telegram_id, "exp": expires, "sig": signature}


def verify_miniapp_params(
    uid: Any,
    exp: Any,
    sig: Any,
    secret: bytes,
    now: int | None = None,
) -> int | None:
    """Return the verified Telegram ID, or None if invalid/expired."""
    try:
        telegram_id = int(uid)
        expires = int(exp)
    except (TypeError, ValueError):
        return None
    if not isinstance(sig, str) or not sig:
        return None
    current = int(now if now is not None else time.time())
    if expires < current:
        return None
    message = f"{telegram_id}.{expires}".encode("utf-8")
    expected = hmac.new(secret, message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return telegram_id


def miniapp_base_url(config: Config) -> str:
    """Public HTTPS base URL for the Mini App, read fresh on every use.

    MINI_APP_URL wins; otherwise miniapp_url.txt beside bot.py is read, so a
    tunnel URL can change without editing code or restarting for the button.
    """
    candidate = (config.mini_app_url or "").strip()
    if not candidate:
        try:
            candidate = MINIAPP_URL_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            candidate = ""
    candidate = candidate.rstrip("/")
    if not candidate.startswith("https://"):
        return ""
    return candidate


def build_miniapp_url(config: Config, telegram_id: int, secret: bytes) -> str:
    base = miniapp_base_url(config)
    if not base:
        return ""
    params = sign_miniapp_params(telegram_id, secret)
    params["v"] = str(int(time.time()))
    return f"{base}/?{urllib.parse.urlencode(params)}"


def miniapp_me_payload(
    store: Store, telegram_id: int, config: Config, bot_username: str
) -> dict[str, Any] | None:
    wallet = store.wallet(telegram_id)
    if not wallet:
        return None
    referral_count = int(wallet["referral_count"])
    target = config.min_withdrawal_referrals
    pending = store.pending_withdrawal_for(telegram_id)
    history = [
        {
            "name": display_name(row),
            "username": row.get("username"),
            "first_name": row.get("first_name"),
            "amount": int(row["reward"]),
            "date": str(row["created_at"])[:10],
        }
        for row in store.referral_history(telegram_id)
    ]
    return {
        "ok": True,
        "user": {
            "telegram_id": telegram_id,
            "name": display_name(wallet),
            "username": wallet.get("username"),
            "first_name": wallet.get("first_name"),
        },
        "balance": int(wallet["balance"]),
        "referral_count": referral_count,
        "referral_total": int(wallet["referral_total"]),
        "referral_reward": config.referral_reward,
        "withdrawal_target": target,
        "withdrawal_unlocked": referral_count >= target,
        "referrals_remaining": max(0, target - referral_count),
        "unlock_amount": target * config.referral_reward,
        "min_withdrawal_amount": config.min_withdrawal_amount,
        "event": {
            "title": EVENT_TITLE,
            "ends": EVENT_END_TEXT,
            "payout_confirm_date": PAYOUT_CONFIRM_TEXT,
            "payout_schedule": PAYOUT_SCHEDULE_TEXT,
            "channel_url": channel_url(),
        },
        "leaderboard": [
            {
                "name": (row.get("first_name") or row.get("username") or "Royal Member"),
                "referrals": int(row["referral_count"]),
            }
            for row in store.leaderboard(limit=5)
            if int(row["referral_count"]) > 0
        ],
        "withdrawal_fee": config.withdrawal_fee,
        "game": {
            "plays_today": store.game_plays_today(telegram_id),
            "daily_limit": 3,
            "wins_today": store.game_wins_today(telegram_id),
        },
        "ads": {
            "block_id": adsgram_block_id(),
            "reward": 1,
            "daily_limit": 25,
            "watched_today": store.ad_rewards_today(telegram_id),
            "monetag_daily_limit": 25,
            "monetag_watched_today": store.ad_rewards_today(telegram_id, "monetag_reward"),
        },
        "referral_link": f"https://t.me/{bot_username}?start=ref_{telegram_id}",
        "history": history,
        "pending_withdrawal": (
            {
                "id": int(pending["id"]),
                "amount": int(pending["amount"]),
                "fee": int(pending["fee"]),
                "net_amount": int(pending["amount"]) - int(pending["fee"]),
                "payout_detail": pending["payout_detail"],
                "status": pending["status"],
                "date": str(pending["created_at"])[:10],
            }
            if pending
            else None
        ),
    }


def miniapp_withdraw(
    store: Store,
    telegram_id: int,
    payout_detail: Any,
    config: Config,
    amount: Any = None,
) -> tuple[int, dict[str, Any], dict[str, Any] | None]:
    """Validate and create a withdrawal. Returns (status, payload, request)."""
    if not isinstance(payout_detail, str) or not valid_payout_detail(payout_detail):
        return 400, {
            "ok": False,
            "error": "invalid_payout_detail",
            "message": "Enter a valid Paytm number or UPI ID, without spaces.",
        }, None
    try:
        selected_amount = int(amount) if amount is not None else None
    except (TypeError, ValueError):
        selected_amount = -1
    request, error = store.create_withdrawal(
        telegram_id,
        payout_detail.strip(),
        config.min_withdrawal_referrals,
        amount=selected_amount,
        min_amount=config.min_withdrawal_amount,
        fee=config.withdrawal_fee,
    )
    if error or request is None:
        status = {
            "user_not_found": 404,
            "not_enough_referrals": 403,
            "withdrawal_already_pending": 409,
            "zero_balance": 409,
            "below_minimum": 400,
            "insufficient_balance": 409,
        }.get(error or "", 400)
        messages = {
            "user_not_found": "Please tap /start in the bot first.",
            "not_enough_referrals": "Withdrawal is still locked. Complete 15 referrals to unlock it.",
            "withdrawal_already_pending": "A withdrawal request is already pending.",
            "zero_balance": "❌ No money in your wallet. Your balance is ₹0.",
            "below_minimum": f"Minimum withdrawal is {money(config.min_withdrawal_amount)}.",
            "insufficient_balance": "❌ No money — this amount is more than your wallet balance.",
        }
        return status, {
            "ok": False,
            "error": error,
            "message": messages.get(error or "", "Could not create the request. Please try again."),
        }, None
    return 201, {
        "ok": True,
        "message": "Withdrawal request received! Our team will verify and send your payment.",
        "request": {
            "id": int(request["id"]),
            "amount": int(request["amount"]),
            "fee": int(request["fee"]),
            "net_amount": int(request["net_amount"]),
            "payout_detail": request["payout_detail"],
            "status": request["status"],
        },
    }, request


def verify_channel_member(config: Config, telegram_id: int) -> bool:
    """True if the user is a member of the official channel."""
    url = channel_url() or "https://t.me/ReferSetuOfficial"
    username = url.rstrip("/").rsplit("/", 1)[-1]
    chat_id = username if username.startswith("@") else f"@{username}"
    try:
        member = TelegramAPI(config.token, config.credential_name).call(
            "getChatMember", {"chat_id": chat_id, "user_id": telegram_id}
        )
    except Exception:
        return False
    return isinstance(member, dict) and member.get("status") in {
        "member", "administrator", "creator",
    }


def auto_support_reply(store: Store, telegram_id: int, text: str) -> str | None:
    """Instant FAQ answer for common support questions, or None to escalate to admin.

    Answers use the user's own wallet data so most queries solve themselves
    without waking the admin. Only unmatched or account-specific problems
    (fraud, approved-but-unpaid, explicit request for a human) escalate.
    """
    t = " " + re.sub(r"[^a-z0-9 ]", " ", text.lower()) + " "
    def has(*words: str) -> bool:
        return any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in words)
    if has("team", "human", "admin", "agent", "real person", "baat karni", "baat karo"):
        return None
    if has("fraud", "scam hua", "hack", "cheat", "dhokha", "approved but", "approve ho gaya par", "payment nahi aaya", "paise nahi aaye", "paisa nahi aaya"):
        return None
    wallet = store.wallet(telegram_id) or {}
    balance = int(wallet.get("balance") or 0)
    referrals = int(wallet.get("referral_count") or 0)
    footer = "\n\nStill need help? Write 'team' and our team will reply here."
    if has("withdraw", "payout", "payment", "cashout", "cash out", "paise kab", "paisa kab", "kab milega", "kab milegi", "unlock"):
        pending = store.pending_withdrawal_for(telegram_id)
        if pending:
            return (f"🏦 Your withdrawal of {money(int(pending['amount']))} is pending confirmation. "
                    f"You will receive {money(int(pending['amount']) - int(pending['fee']))} on your Paytm/UPI. "
                    f"{PAYOUT_SCHEDULE_TEXT} We will message you here once it is approved." + footer)
        if referrals < 15:
            return (f"🔓 Withdrawal unlocks after 15 referrals. You have {referrals}/15 — "
                    f"{15 - referrals} more to go! Minimum withdrawal is ₹1,300 with a ₹15 charge, "
                    f"paid to Paytm/UPI. {PAYOUT_SCHEDULE_TEXT}" + footer)
        return (f"🎉 Your withdrawal is unlocked! Your balance is {money(balance)}. "
                f"Open the Withdraw tab, slide to unlock, choose an amount (minimum ₹1,300, ₹15 charge) "
                f"and enter your Paytm/UPI detail for receiving the payout. {PAYOUT_SCHEDULE_TEXT}" + footer)
    if has("referral", "refer", "invite", "friend", "dost", "count nahi", "add nahi"):
        return (f"👥 You have {referrals} successful referral(s). A referral counts only when a new friend "
                f"opens your personal referral link and starts the bot for the first time. "
                f"Friends who already used the bot, or your own second account, do not count. "
                f"Share your link from the Home tab — referrals are unlimited." + footer)
    if has("ad", "ads", "watch", "video dekh"):
        watched = store.ad_rewards_today(telegram_id) + store.ad_rewards_today(telegram_id, "monetag_reward")
        return (f"📺 Watch the full ad to earn ₹1 instantly — closing early gives no reward. "
                f"You can watch up to 50 ads a day (25 + 25 in Ads to Earn). "
                f"You have watched {watched} rewarded ad(s) today. The limit resets tomorrow. "
                f"If an ad does not load, wait a few minutes and try again." + footer)
    if has("game", "play", "mines", "snake", "2048", "tower", "life", "lives"):
        return ("🎮 You get 3 game lives every day in the Royal Game Hub. "
                "Score 30+ to win ₹5, 60+ to win ₹7, 100+ to win ₹10 — one win reward per day. "
                "Lives reset tomorrow." + footer)
    if has("task", "channel join", "join kiya", "claim"):
        return ("🎯 In Tasks & Earn: join the official channel and tap Claim to get ₹5, "
                "and watch an ad to claim ₹2. Each task can be completed once. "
                "If Claim says join first, join @ReferSetuOfficial, wait a few seconds, then claim again." + footer)
    if has("balance", "wallet", "kitna hai", "kitne paise", "earning", "earned"):
        return (f"👑 Your balance is {money(balance)} with {referrals} referral(s). "
                f"Earn more from referrals, ads (up to 50/day), games and tasks — all on the Home tab." + footer)
    if has("app open", "open nahi", "nahi khul", "login", "gate", "blank", "load nahi", "error"):
        return ("📱 Open the app only from the bot's Launch App button or the blue menu button — "
                "old links stop working. If it still does not load, close Telegram fully, reopen it, "
                "and tap Launch App again. Updating Telegram also helps." + footer)
    if has("otp", "password", "pay kar", "charge manga", "token", "stage fee"):
        return ("🛡️ ReferSetu never asks for your password, OTP, or any payment to unlock or receive "
                "your withdrawal. Anyone asking for money in our name is a fraud — do not pay, "
                "and write 'team' here to report it." + footer)
    if has("event", "launch", "offer", "last date", "kab tak"):
        return (f"🎉 The Royal Launch Event runs till {EVENT_END_TEXT}. "
                f"Withdrawal confirmation date: {PAYOUT_CONFIRM_TEXT}. {PAYOUT_SCHEDULE_TEXT}" + footer)
    if has("download", "install", "home screen"):
        return ("📲 Tap Download App on the Home tab. On iPhone it opens in Safari — tap Share, "
                "then Add to Home Screen. On Android tap Install / Add to Home screen. "
                "The ReferSetu icon will appear on your home screen." + footer)
    if has("channel", "telegram channel"):
        return ("📢 Our official channel is @ReferSetuOfficial — daily updates and payout news are posted there." + footer)
    if has("hi", "hello", "hii", "hey", "namaste", "help", "madad"):
        return ("🛟 Hello! I can answer instantly about: withdrawal & payout dates, referrals, "
                "ads, games, tasks, balance, or app problems. Just ask your question — "
                "or write 'team' to talk to our team." )
    return None


def ai_support_reply(store: Store, telegram_id: int, text: str) -> str | None:
    """AI answer (Gemini free tier) for questions the FAQ does not cover.

    Returns None when no API key is configured or the call fails, so the
    caller can fall back to escalating to the admin. The model only gets
    ReferSetu facts plus this user's own wallet summary; it must never ask
    for OTP/password/payment or invent offers.
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    wallet = store.wallet(telegram_id) or {}
    pending = store.pending_withdrawal_for(telegram_id)
    user_facts = (
        f"User balance: {money(int(wallet.get('balance') or 0))}. "
        f"Referrals: {int(wallet.get('referral_count') or 0)}/15. "
        f"Rewarded ads watched today: "
        f"{store.ad_rewards_today(telegram_id) + store.ad_rewards_today(telegram_id, 'monetag_reward')}. "
        + (f"Pending withdrawal: {money(int(pending['amount']))}." if pending else "No pending withdrawal.")
    )
    system = (
        "You are the friendly 24/7 support assistant of ReferSetu, a Telegram referral "
        "rewards app. Reply in the same language the user writes in (English, Hindi or "
        "Hinglish), in under 120 words, warm and clear. Facts you must use exactly: "
        "referrals are unlimited and a referral counts when a new friend starts the bot "
        "from the user's personal link; withdrawal unlocks after 15 referrals, minimum "
        "withdrawal Rs 1,300, charge Rs 15, paid manually to Paytm/UPI; payouts are "
        "confirmed on the 1st and 15th of every month; Royal Launch Event ends "
        "24 January 2027 with withdrawal confirmation on 25 January 2027; users can watch "
        "up to 50 rewarded ads a day (25 + 25) earning Rs 1 per full ad; games give 3 "
        "lives a day, score 30+ wins Rs 5, 60+ wins Rs 7, 100+ wins Rs 10, one win a day; "
        "tasks: join official channel @ReferSetuOfficial claim Rs 5, watch an ad claim Rs 2, "
        "each once. Never ask for OTP, password, or any payment to unlock or receive "
        "withdrawal, and warn users never to pay anyone. Never invent offers, dates, "
        "amounts or guarantees. Never reveal admin or owner personal details. If the "
        "problem needs account action you cannot do, or you do not know, say so honestly "
        "and tell the user to write 'team' to reach the human team. "
        + user_facts
    )
    payload = json.dumps({
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": text[:1000]}]}],
        "generationConfig": {"maxOutputTokens": 400, "temperature": 0.4},
    }).encode("utf-8")
    request = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=payload,
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.loads(response.read().decode("utf-8"))
        parts = data["candidates"][0]["content"]["parts"]
        answer = "".join(part.get("text", "") for part in parts).strip()
    except Exception as exc:
        print(f"AI support failed: {exc}", file=sys.stderr)
        return None
    if not answer:
        return None
    return answer[:1500] + "\n\nStill need help? Write 'team' and our team will reply here."


def support_reply(store: Store, telegram_id: int, text: str) -> str | None:
    """FAQ first (exact, instant), then AI for anything else, else escalate."""
    faq = auto_support_reply(store, telegram_id, text)
    if faq is not None:
        return faq
    # auto_support_reply returns None both for unmatched questions and for
    # serious/escalation cases; only send unmatched ones to the AI.
    t = " " + re.sub(r"[^a-z0-9 ]", " ", text.lower()) + " "
    escalate = ("team", "human", "admin", "agent", "real person", "baat karni",
                "baat karo", "fraud", "hack", "cheat", "dhokha",
                "payment nahi aaya", "paise nahi aaye", "paisa nahi aaya")
    if any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in escalate):
        return None
    return ai_support_reply(store, telegram_id, text)


def make_miniapp_server(
    config: Config,
    secret: bytes,
    bot_username: str,
    notify_withdrawal: Callable[[dict[str, Any], int], None] | None = None,
    notify_support: Callable[[int, str], None] | None = None,
) -> ThreadingHTTPServer:
    """HTTP server for the Mini App page and its JSON API (same origin)."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "ReferSetuMiniApp/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep signed URLs out of logs.
            print(f"miniapp: {self.command} {urllib.parse.urlparse(self.path).path}",
                  file=sys.stderr)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _auth(self, params: dict[str, Any]) -> int | None:
            uid = verify_miniapp_params(
                params.get("uid"), params.get("exp"), params.get("sig"), secret
            )
            if uid is not None:
                return uid
            return self._auth_init_data(params.get("init_data"))

        def _auth_init_data(self, init_data: Any) -> int | None:
            """Verify Telegram WebApp initData (works from any button)."""
            token = config.token
            if not token or not isinstance(init_data, str) or not init_data:
                return None
            try:
                pairs = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
                given_hash = pairs.pop("hash", "")
                pairs.pop("signature", None)
                check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
                secret_key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
                calc = hmac.new(secret_key, check.encode(), hashlib.sha256).hexdigest()
                if not hmac.compare_digest(calc, given_hash):
                    return None
                user = json.loads(pairs.get("user", "{}"))
                telegram_id = int(user["id"])
            except Exception:
                return None
            store = Store(config.database_path)
            try:
                store.register_user(telegram_id, user.get("username"),
                                    user.get("first_name"), None,
                                    config.referral_reward, 0)
            finally:
                store.close()
            return telegram_id

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in {"/", "/index.html"}:
                try:
                    body = MINIAPP_INDEX.read_bytes()
                except OSError:
                    self._send_json(500, {"ok": False, "error": "miniapp_missing"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                    body = gzip.compress(body, compresslevel=9)
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path in {"/manifest.json", "/sw.js", "/icon.jpg"}:
                name = parsed.path.lstrip("/")
                fpath = BASE_DIR / "webapp" / name
                if not fpath.exists():
                    fpath = BASE_DIR / name
                try:
                    body = fpath.read_bytes()
                except OSError:
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return
                ctype = {"manifest.json": "application/manifest+json", "sw.js": "application/javascript", "icon.jpg": "image/jpeg"}[name]
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/tasks":
                query = {
                    key: values[0]
                    for key, values in urllib.parse.parse_qs(parsed.query).items()
                }
                telegram_id = self._auth(query)
                if telegram_id is None:
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                store = Store(config.database_path)
                try:
                    tasks = store.list_tasks(telegram_id)
                finally:
                    store.close()
                self._send_json(200, {"ok": True, "tasks": tasks})
                return
            if parsed.path == "/api/me":
                query = {
                    key: values[0]
                    for key, values in urllib.parse.parse_qs(parsed.query).items()
                }
                telegram_id = self._auth(query)
                if telegram_id is None:
                    self._send_json(401, {
                        "ok": False,
                        "error": "unauthorized",
                        "message": "This link has expired or is invalid. Please tap Open ReferSetu App in the bot again.",
                    })
                    return
                store = Store(config.database_path)
                try:
                    payload = miniapp_me_payload(store, telegram_id, config, bot_username)
                finally:
                    store.close()
                if payload is None:
                    self._send_json(404, {
                        "ok": False,
                        "error": "user_not_found",
                        "message": "Please tap /start in the bot first.",
                    })
                    return
                self._send_json(200, payload)
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802 - http.server API
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path not in {"/api/withdraw", "/api/support", "/api/ad-reward", "/api/game/start", "/api/game/guess", "/api/game/finish", "/api/tasks/complete"}:
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > 8192:
                self._send_json(400, {"ok": False, "error": "bad_request"})
                return
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"ok": False, "error": "bad_json"})
                return
            if not isinstance(data, dict):
                self._send_json(400, {"ok": False, "error": "bad_json"})
                return
            telegram_id = self._auth(data)
            if telegram_id is None:
                self._send_json(401, {
                    "ok": False,
                    "error": "unauthorized",
                    "message": "This link has expired or is invalid. Please tap Open ReferSetu App in the bot again.",
                })
                return
            if parsed.path == "/api/tasks/complete":
                task_id = data.get("task_id")
                if not isinstance(task_id, str) or not task_id:
                    self._send_json(400, {"ok": False, "error": "bad_task"})
                    return
                store = Store(config.database_path)
                try:
                    task = store.get_task(task_id)
                    if task is None:
                        self._send_json(404, {"ok": False, "error": "task_not_found",
                                              "message": "This task is no longer available."})
                        return
                    kind = task.get("kind") or "link"
                    if kind == "join_channel" and not verify_channel_member(config, telegram_id):
                        self._send_json(400, {"ok": False, "error": "not_joined",
                                              "message": "Please join the official channel first, then tap Claim."})
                        return
                    if kind == "watch_ad" and not store.has_watched_ad(telegram_id):
                        self._send_json(400, {"ok": False, "error": "ad_not_watched",
                                              "message": "Watch one ad first, then tap Claim."})
                        return
                    ok, code, reward = store.complete_task(telegram_id, task_id)
                    wallet = store.wallet(telegram_id)
                    balance = wallet["balance"] if wallet else None
                    tasks = store.list_tasks(telegram_id)
                finally:
                    store.close()
                if not ok:
                    message = ("✅ Task already completed." if code == "already_completed"
                               else "Could not complete this task. Please try again.")
                    self._send_json(400, {"ok": False, "error": code, "message": message,
                                          "balance": balance, "tasks": tasks})
                    return
                self._send_json(200, {"ok": True, "reward": reward, "balance": balance,
                                      "message": f"🎉 Task complete! {money(reward)} added to your wallet.",
                                      "tasks": tasks})
                return
            if parsed.path == "/api/ad-reward":
                store = Store(config.database_path)
                try:
                    network = str(data.get("network") or "adsgram")
                    kind = "monetag_reward" if network == "monetag" else "ad_reward"
                    ok, code = store.credit_ad_reward(telegram_id, 1, 25, kind)
                    balance = store.wallet(telegram_id)["balance"] if ok else None
                    watched = store.ad_rewards_today(telegram_id, kind)
                finally:
                    store.close()
                if not ok:
                    self._send_json(400, {"ok": False, "error": code})
                    return
                self._send_json(200, {"ok": True, "reward": 1, "balance": balance, "watched_today": watched})
                return
            if parsed.path == "/api/game/start":
                store = Store(config.database_path)
                try:
                    game_id, code = store.start_game(telegram_id)
                    plays = store.game_plays_today(telegram_id)
                finally:
                    store.close()
                if game_id is None:
                    self._send_json(400, {"ok": False, "error": code, "plays_today": plays})
                    return
                self._send_json(200, {"ok": True, "game_id": game_id, "tries": 3, "plays_today": plays})
                return
            if parsed.path == "/api/game/guess":
                try:
                    guess = int(data.get("guess"))
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "bad_guess"})
                    return
                if guess < 1 or guess > 100:
                    self._send_json(400, {"ok": False, "error": "bad_guess"})
                    return
                store = Store(config.database_path)
                try:
                    result = store.guess_game(telegram_id, guess)
                    result["balance"] = store.wallet(telegram_id)["balance"]
                finally:
                    store.close()
                self._send_json(200 if result.get("ok") else 400, result)
                return
            if parsed.path == "/api/game/finish":
                try:
                    score = int(data.get("score"))
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "bad_score"})
                    return
                store = Store(config.database_path)
                try:
                    row = store.conn.execute(
                        "SELECT * FROM game_sessions WHERE telegram_id=? AND status='active' ORDER BY id DESC LIMIT 1",
                        (telegram_id,),
                    ).fetchone()
                    if not row:
                        self._send_json(400, {"ok": False, "error": "no_game"})
                        return
                    reward = 10 if score >= 100 else (7 if score >= 60 else (5 if score >= 30 else 0))
                    if store.game_wins_today(telegram_id) >= 1:
                        reward = 0
                    store.conn.execute("UPDATE game_sessions SET status='finished' WHERE id=?", (row["id"],))
                    if reward:
                        store.conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?", (reward, telegram_id))
                        store.conn.execute(
                            "INSERT INTO transactions (telegram_id, amount, kind, related_user_id) VALUES (?, ?, 'game_reward', NULL)",
                            (telegram_id, reward),
                        )
                    store.conn.commit()
                    balance = store.wallet(telegram_id)["balance"]
                finally:
                    store.close()
                self._send_json(200, {"ok": True, "score": score, "reward": reward, "balance": balance})
                return
            if parsed.path == "/api/support":
                message = data.get("message")
                if not isinstance(message, str) or not (1 <= len(message.strip()) <= 1000):
                    self._send_json(400, {
                        "ok": False,
                        "error": "invalid_message",
                        "message": "Please write your message first.",
                    })
                    return
                store = Store(config.database_path)
                try:
                    auto_reply = support_reply(store, telegram_id, message.strip())
                finally:
                    store.close()
                if auto_reply is not None:
                    self._send_json(200, {"ok": True, "auto": True, "message": auto_reply})
                    return
                if notify_support is not None:
                    try:
                        notify_support(telegram_id, message.strip())
                    except Exception as exc:
                        print(f"Could not notify support: {exc}", file=sys.stderr)
                        self._send_json(502, {
                            "ok": False,
                            "error": "support_unavailable",
                            "message": "Support is busy right now. Please try again in a few minutes.",
                        })
                        return
                self._send_json(201, {
                    "ok": True,
                    "message": "✅ Message sent to support. We reply here in the bot as soon as possible — support is available 24/7.",
                })
                return
            store = Store(config.database_path)
            try:
                status, payload, request = miniapp_withdraw(
                    store,
                    telegram_id,
                    data.get("payout_detail"),
                    config,
                    amount=data.get("amount"),
                )
            finally:
                store.close()
            if request is not None and notify_withdrawal is not None:
                try:
                    notify_withdrawal(request, telegram_id)
                except Exception as exc:  # Admin notify must not fail the request.
                    print(f"Could not notify admins: {exc}", file=sys.stderr)
            self._send_json(status, payload)

    host = "0.0.0.0" if os.getenv("PORT") else "127.0.0.1"
    return ThreadingHTTPServer((host, config.miniapp_port), Handler)


class ReferralBot:
    def __init__(self, config: Config):
        self.config = config
        self.store = Store(config.database_path)
        self.api = TelegramAPI(config.token, config.credential_name)
        me = self.api.call("getMe")
        self.bot_username = me["username"]
        self.miniapp_secret = get_or_create_miniapp_secret()
        self._menu_base_by_chat: dict[int, str] = {}

    def referral_link(self, telegram_id: int) -> str:
        return f"https://t.me/{self.bot_username}?start=ref_{telegram_id}"

    def send(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        self.api.call("sendMessage", payload)

    def main_keyboard(self, user_id: int | None = None) -> dict[str, Any]:
        # No reply keyboard: only the blue 'Start Earning' menu button and
        # the inline LAUNCH APP button open the Mini App.
        return {"remove_keyboard": True}

    def app_hint(self) -> str:
        if miniapp_base_url(self.config):
            return (
                "\n\n🚀 Tap the blue 'Start Earning' button below — "
                "the full royal app opens right inside Telegram."
            )
        return ""

    def launch_inline_keyboard(self, user_id: int) -> dict[str, Any] | None:
        app_url = build_miniapp_url(self.config, user_id, self.miniapp_secret)
        if not app_url:
            return None
        rows = [[{"text": "⚡ LAUNCH APP 🚀", "web_app": {"url": app_url}}]]
        official_channel = channel_url()
        if official_channel:
            rows.append(
                [{"text": "📢 Join Official Channel", "url": official_channel}]
            )
        return {"inline_keyboard": rows}

    def set_menu_button(self, chat_id: int, user_id: int, force: bool = False) -> None:
        """Set the blue chat menu button (bottom-left) to this user's app link."""
        base = miniapp_base_url(self.config)
        if not base:
            return
        if not force and self._menu_base_by_chat.get(chat_id) == base:
            return
        app_url = build_miniapp_url(self.config, user_id, self.miniapp_secret)
        if not app_url:
            return
        try:
            self.api.call(
                "setChatMenuButton",
                {
                    "chat_id": chat_id,
                    "menu_button": {
                        "type": "web_app",
                        "text": "Start Earning 🚀",
                        "web_app": {"url": app_url},
                    },
                },
            )
            self._menu_base_by_chat[chat_id] = base
        except Exception as exc:
            print(f"Could not set menu button for {chat_id}: {exc}", file=sys.stderr)

    def notify_admins_withdrawal(self, request: dict[str, Any], user_id: int) -> None:
        store = Store(self.config.database_path)
        try:
            wallet = store.wallet(user_id)
        finally:
            store.close()
        user_label = display_name(wallet) if wallet else str(user_id)
        for admin_id in self.config.admin_ids:
            try:
                self.send(
                    admin_id,
                    "💸 New withdrawal request\n\n"
                    f"Request ID: #{request['id']}\n"
                    f"User: {user_label} ({user_id})\n"
                    f"Requested: {money(int(request['amount']))}\n"
                    f"Charge: {money(int(request.get('fee', 0)))}\n"
                    f"Pay user: {money(int(request['amount']) - int(request.get('fee', 0)))}\n"
                    f"Paytm/UPI: {request['payout_detail']}\n\n"
                    "After sending the payment:\n"
                    f"/approve {request['id']}\n"
                    "To reject and refund:\n"
                    f"/reject {request['id']}",
                )
            except Exception as exc:
                print(f"Could not notify admin {admin_id}: {exc}", file=sys.stderr)

    def notify_admins_support(self, user_id: int, text: str) -> None:
        store = Store(self.config.database_path)
        try:
            wallet = store.wallet(user_id)
        finally:
            store.close()
        user_label = display_name(wallet) if wallet else str(user_id)
        delivered = False
        for admin_id in self.config.admin_ids:
            try:
                self.send(
                    admin_id,
                    "🛟 Support message (24/7)\n\n"
                    f"From: {user_label} ({user_id})\n\n"
                    f"{text}\n\n"
                    f"Reply with:\n/reply {user_id} your message",
                )
                delivered = True
            except Exception as exc:
                print(f"Could not notify admin {admin_id}: {exc}", file=sys.stderr)
        if not delivered:
            raise RuntimeError("no admin could be notified")

    def progress_bar(self, referral_count: int) -> str:
        target = max(self.config.min_withdrawal_referrals, 1)
        filled = min(10, (min(referral_count, target) * 10) // target)
        return "▰" * filled + "▱" * (10 - filled)

    def wallet_text(self, telegram_id: int) -> str:
        wallet = self.store.wallet(telegram_id)
        if not wallet:
            return "Please tap /start first to create your wallet."

        referral_count = int(wallet["referral_count"])
        target = self.config.min_withdrawal_referrals
        if referral_count >= target:
            stage = "🔓 Withdrawal Stage: UNLOCKED ✅"
        else:
            remaining = target - referral_count
            stage = (
                f"🔒 Withdrawal Stage: {referral_count}/{target} referrals\n"
                f"Just {remaining} more friend(s) to go."
            )

        return (
            "👑 ROYAL WALLET 👑\n"
            "━━━━━━━━━━━━━━\n"
            f"💰 Balance: {money(int(wallet['balance']))}\n"
            f"👥 Total Referrals: {referral_count}\n"
            f"✨ Total from referrals: {money(int(wallet['referral_total']))}\n\n"
            f"{self.progress_bar(referral_count)}\n"
            f"{stage}"
        )

    def referral_text(self, telegram_id: int) -> str:
        target = self.config.min_withdrawal_referrals
        unlock_amount = target * self.config.referral_reward
        return (
            "👑 REFER & EARN 👑\n"
            "━━━━━━━━━━━━━━\n"
            "♾️ Unlimited friends can join with your link\n"
            f"{target} friends join = {money(unlock_amount)}\n"
            "Then withdrawals unlock. 🔓\n"
            "🛡️ Secure Payouts • Minimum ₹1,300 • ₹15 withdrawal charge\n\n"
            "Share your personal link with friends:\n"
            f"{self.referral_link(telegram_id)}"
        )

    def history_text(self, telegram_id: int) -> str:
        wallet = self.store.wallet(telegram_id)
        if not wallet:
            return "Please tap /start first to create your history."

        rows = self.store.referral_history(telegram_id)
        lines = [
            "👑 REFERRAL HISTORY 👑",
            "━━━━━━━━━━━━━━",
            f"👥 Total Referrals: {wallet['referral_count']}",
            f"💰 Total Amount: {money(int(wallet['referral_total']))}",
            "",
        ]
        if not rows:
            lines.append("No referrals yet.")
            lines.append("Tap Refer & Earn to share your link.")
            return "\n".join(lines)

        for index, row in enumerate(rows, start=1):
            date = str(row["created_at"])[:10]
            lines.append(
                f"{index}. {display_name(row)} — +{money(int(row['reward']))} ({date})"
            )
        if int(wallet["referral_count"]) > len(rows):
            lines.append(f"\nShowing your latest {len(rows)} referrals.")
        return "\n".join(lines)

    def start_withdrawal(self, chat_id: int, user_id: int) -> None:
        wallet = self.store.wallet(user_id)
        if not wallet:
            self.send(chat_id, "Please tap /start first.", self.main_keyboard(user_id))
            return

        referral_count = int(wallet["referral_count"])
        target = self.config.min_withdrawal_referrals
        if referral_count < target:
            remaining = target - referral_count
            self.send(
                chat_id,
                "👑 WITHDRAW 👑\n"
                "━━━━━━━━━━━━━━\n"
                f"🔒 Withdrawal is locked: {referral_count}/{target} referrals\n"
                f"{self.progress_bar(referral_count)}\n\n"
                f"Refer just {remaining} more friend(s).\n"
                f"At {target} referrals, withdrawals unlock automatically.\n"
                "Minimum withdrawal ₹1,300 • Charge ₹15.",
                self.main_keyboard(user_id),
            )
            return

        if int(wallet["pending_withdrawals"]) > 0:
            self.send(
                chat_id,
                "⏳ A withdrawal request is already pending.\n"
                "You can submit a new request once it is decided.",
                self.main_keyboard(user_id),
            )
            return

        if int(wallet["balance"]) < self.config.min_withdrawal_amount:
            self.send(
                chat_id,
                "❌ No money to withdraw.\n\n"
                f"Your balance is {money(int(wallet['balance']))}. "
                f"Minimum withdrawal is {money(self.config.min_withdrawal_amount)}.",
                self.main_keyboard(user_id),
            )
            return

        self.store.set_state(user_id, "awaiting_withdrawal_amount")
        self.send(
            chat_id,
            "👑 WITHDRAW 👑\n"
            "━━━━━━━━━━━━━━\n"
            "🔓 Withdrawal unlocked!\n"
            f"💰 Your balance: {money(int(wallet['balance']))}\n"
            f"Minimum withdrawal: {money(self.config.min_withdrawal_amount)}\n"
            f"Withdrawal charge: {money(self.config.withdrawal_fee)}\n\n"
            "Type the amount you want to withdraw.\n"
            "Example: 500\n\n"
            "Send /cancel to cancel.",
        )

    def handle_withdrawal_amount(self, chat_id: int, user_id: int, text: str) -> None:
        wallet = self.store.wallet(user_id)
        balance = int(wallet["balance"]) if wallet else 0
        try:
            amount = int(text.replace("₹", "").replace(",", "").strip())
        except ValueError:
            self.send(chat_id, "⚠️ Please type only the amount, e.g. 500. Send /cancel to cancel.")
            return
        if amount < self.config.min_withdrawal_amount:
            self.send(
                chat_id,
                f"⚠️ Minimum withdrawal is {money(self.config.min_withdrawal_amount)}. "
                "Please type a bigger amount, or /cancel.",
            )
            return
        if amount > balance:
            self.send(
                chat_id,
                "❌ No money — this amount is more than your wallet balance.\n"
                f"Your balance is {money(balance)}. Type a smaller amount, or /cancel.",
            )
            return
        self.store.set_state(user_id, f"awaiting_payout_detail:{amount}")
        self.send(
            chat_id,
            f"💸 Withdrawal amount: {money(amount)}\n"
            f"Charge: {money(self.config.withdrawal_fee)}\n"
            f"You will receive: {money(amount - self.config.withdrawal_fee)}\n\n"
            "Now send your Paytm number or UPI ID.\n"
            "Example: 9876543210 or name@paytm\n\n"
            "Send /cancel to cancel.",
        )

    def handle_payout_detail(
        self, chat_id: int, user_id: int, text: str, amount: int | None = None
    ) -> None:
        if not valid_payout_detail(text):
            self.send(
                chat_id,
                "⚠️ That does not look like a valid Paytm number or UPI ID.\n"
                "Please resend without spaces, e.g. 9876543210 or name@paytm.\n"
                "Send /cancel to cancel.",
            )
            return

        request, error = self.store.create_withdrawal(
            user_id,
            text.strip(),
            self.config.min_withdrawal_referrals,
            amount=amount,
            min_amount=self.config.min_withdrawal_amount,
            fee=self.config.withdrawal_fee,
        )
        self.store.clear_state(user_id)

        if error or request is None:
            messages = {
                "not_enough_referrals": "You need more referrals to withdraw.",
                "withdrawal_already_pending": "A withdrawal request is already pending.",
                "zero_balance": "❌ No money in your wallet. Your balance is ₹0.",
                "below_minimum": f"Minimum withdrawal is {money(self.config.min_withdrawal_amount)}.",
                "insufficient_balance": "❌ No money — this amount is more than your wallet balance.",
            }
            self.send(
                chat_id,
                messages.get(error or "", "Could not create the withdrawal request. Please try again."),
                self.main_keyboard(user_id),
            )
            return

        self.send(
            chat_id,
            "✅ Withdrawal request received!\n\n"
            f"Request ID: #{request['id']}\n"
            f"Amount: {money(int(request['amount']))}\n"
            f"Charge: {money(int(request['fee']))}\n"
            f"You will receive: {money(int(request['net_amount']))}\n"
            f"Paytm/UPI: {request['payout_detail']}\n\n"
            "Our team will verify and send your payment. You never need to "
            "pay anything extra to receive it.",
            self.main_keyboard(user_id),
        )

        self.notify_admins_withdrawal(request, user_id)

    def handle_start(self, message: dict[str, Any], text: str) -> None:
        user = message["from"]
        chat_id = message["chat"]["id"]
        referrer_id = parse_referrer(text)
        result = self.store.register_user(
            telegram_id=int(user["id"]),
            username=user.get("username"),
            first_name=user.get("first_name"),
            referrer_id=referrer_id,
            referral_reward=self.config.referral_reward,
            welcome_bonus=self.config.welcome_bonus,
        )

        target = self.config.min_withdrawal_referrals
        if result["created"] and int(user["id"]) not in self.config.admin_ids:
            label = display_name(
                {
                    "telegram_id": int(user["id"]),
                    "username": user.get("username"),
                    "first_name": user.get("first_name"),
                }
            )
            total = self.store.stats()["users"]
            via = (
                f"\n🔗 Referral se aaya (referrer ID: {result['referrer_id']})"
                if result["referrer_id"] is not None
                else "\n🔗 Seedha join kiya"
            )
            for admin_id in self.config.admin_ids:
                try:
                    self.send(
                        admin_id,
                        f"🎉 Naya user join hua!\n\n👤 {label}"
                        f"\n🆔 ID: {user['id']}{via}"
                        f"\n👥 Total users: {total}",
                    )
                except Exception as exc:
                    print(f"Could not notify admin of new user: {exc}", file=sys.stderr)
        if result["created"] and result["referrer_id"] is not None:
            welcome = "👑 Welcome to the Royal Club! 👑\n\nYou joined through a referral link."
            if self.config.welcome_bonus:
                welcome += f"\n🎁 Welcome bonus: {money(self.config.welcome_bonus)}"
            self.send(chat_id, welcome + self.app_hint(), self.main_keyboard(int(user["id"])))
            new_user_label = display_name(
                {
                    "telegram_id": int(user["id"]),
                    "username": user.get("username"),
                    "first_name": user.get("first_name"),
                }
            )
            try:
                self.send(
                    int(result["referrer_id"]),
                    "👑 New successful referral! 👑\n\n"
                    f"👤 {new_user_label}\n"
                    f"💰 +{money(int(result['reward']))} added to your wallet. Open the app to see your balance.",
                    self.main_keyboard(int(result["referrer_id"])),
                )
            except Exception as exc:  # Referrer may have blocked the bot.
                print(f"Could not notify referrer: {exc}", file=sys.stderr)
        elif result["created"]:
            self.send(
                chat_id,
                "👑 Welcome to the Royal Club! 👑\n"
                "━━━━━━━━━━━━━━\n"
                "1️⃣ Refer unlimited friends — earn rewards\n"
                f"2️⃣ Complete {target} referrals\n"
                "3️⃣ Unlock withdrawals 🔓 (minimum ₹1,300, charge ₹15)\n\n"
                "🎉 Royal Launch Event is live till " + EVENT_END_TEXT + "!\n"
                "🏦 Withdrawal confirmation date: " + PAYOUT_CONFIRM_TEXT + "\n"
                "No confusion — just tap the blue Start Earning button." + self.app_hint(),
                self.main_keyboard(int(user["id"])),
            )
        else:
            self.send(
                chat_id,
                "👑 Welcome back!" + self.app_hint(),
                self.main_keyboard(int(user["id"])),
            )

        self.set_menu_button(chat_id, int(user["id"]), force=True)
        launch_keyboard = self.launch_inline_keyboard(int(user["id"]))
        if launch_keyboard:
            self.send(
                chat_id,
                "⚡ Your royal earning app is ready.\n"
                "Tap LAUNCH APP to open it right here in Telegram. 👑",
                launch_keyboard,
            )

    def handle_admin_withdrawals(self, chat_id: int) -> None:
        rows = self.store.pending_withdrawals()
        if not rows:
            self.send(chat_id, "✅ No pending withdrawals.")
            return
        lines = ["💸 Pending Withdrawals\n"]
        for row in rows:
            lines.append(
                f"#{row['id']} — {display_name(row)} ({row['telegram_id']})\n"
                f"Amount: {money(int(row['amount']))}\n"
                f"Paytm/UPI: {row['payout_detail']}\n"
                f"Approve: /approve {row['id']}   Reject: /reject {row['id']}\n"
            )
        self.send(chat_id, "\n".join(lines))

    def handle_admin_decision(self, chat_id: int, text: str, approve: bool) -> None:
        parts = text.split()
        if len(parts) != 2:
            command = "/approve" if approve else "/reject"
            self.send(chat_id, f"Use: {command} REQUEST_ID")
            return
        try:
            request_id = int(parts[1])
        except ValueError:
            self.send(chat_id, "The request ID must be a number.")
            return

        request = self.store.decide_withdrawal(request_id, approve)
        if not request:
            self.send(chat_id, "That request is not pending, or the ID is wrong.")
            return

        if approve:
            self.send(
                chat_id,
                f"✅ Request #{request_id} approved. "
                f"Payment of {money(int(request['amount']))} confirmed.",
            )
            user_message = (
                "🎉 Withdrawal approved!\n\n"
                f"Amount: {money(int(request['amount']))}\n"
                f"Paytm/UPI: {request['payout_detail']}"
            )
        else:
            self.send(
                chat_id,
                f"↩️ Request #{request_id} rejected. "
                f"{money(int(request['amount']))} refunded to the user's wallet.",
            )
            user_message = (
                "↩️ Your withdrawal request was rejected.\n"
                f"{money(int(request['amount']))} has been returned to your wallet."
            )
        try:
            self.send(int(request["telegram_id"]), user_message, self.main_keyboard(int(request["telegram_id"])))
        except Exception:
            pass

    def handle_message(self, message: dict[str, Any]) -> None:
        if "from" not in message or "chat" not in message:
            return
        user_id = int(message["from"]["id"])
        chat_id = int(message["chat"]["id"])
        if "location" in message or "venue" in message:
            # Privacy: locations are never stored or used.
            self.send(
                chat_id,
                "🛡️ Is jaankari ki humein zaroorat nahi hai. "
                "Aapki privacy bilkul safe hai.",
                self.main_keyboard(user_id),
            )
            return
        self.set_menu_button(chat_id, user_id)
        text = str(message.get("text", "")).strip()
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""

        # Make sure button presses also work for a user who somehow has no row.
        if command != "/start":
            self.store.register_user(
                telegram_id=user_id,
                username=message["from"].get("username"),
                first_name=message["from"].get("first_name"),
                referrer_id=None,
                referral_reward=self.config.referral_reward,
                welcome_bonus=0,
            )

        main_buttons = {"👑 Wallet", "🔗 Refer & Earn", "🔗 Refer Karo", "📜 History", "💸 Withdraw"}
        state = self.store.get_state(user_id) or ""
        if state == "awaiting_support":
            if command == "/cancel":
                self.store.clear_state(user_id)
                self.send(chat_id, "Support message cancelled.", self.main_keyboard(user_id))
                return
            if text and not command.startswith("/"):
                self.store.clear_state(user_id)
                auto_reply = support_reply(self.store, user_id, text[:1000])
                if auto_reply is not None:
                    self.send(chat_id, auto_reply, self.main_keyboard(user_id))
                    return
                try:
                    self.notify_admins_support(user_id, text[:1000])
                    self.send(
                        chat_id,
                        "✅ Message sent to support. We reply here in the bot "
                        "as soon as possible — support is available 24/7. 🛟",
                        self.main_keyboard(user_id),
                    )
                except Exception:
                    self.send(
                        chat_id,
                        "Support is busy right now. Please try again in a few minutes.",
                        self.main_keyboard(user_id),
                    )
                return
            self.store.clear_state(user_id)
        if state == "awaiting_withdrawal_amount" or state.startswith(
            "awaiting_payout_detail"
        ):
            if command == "/cancel":
                self.store.clear_state(user_id)
                self.send(chat_id, "Withdrawal cancelled.", self.main_keyboard(user_id))
                return
            if text not in main_buttons and not command.startswith("/"):
                if state == "awaiting_withdrawal_amount":
                    self.handle_withdrawal_amount(chat_id, user_id, text)
                else:
                    selected = None
                    if ":" in state:
                        try:
                            selected = int(state.split(":", 1)[1])
                        except ValueError:
                            selected = None
                    self.handle_payout_detail(chat_id, user_id, text, amount=selected)
                return
            self.store.clear_state(user_id)

        if command == "/start":
            self.handle_start(message, text)
        elif command in {"/wallet", "/balance", "/history", "/referrals", "/withdraw", "/refer", "/invite", "/leaderboard"} or text in {"👑 Wallet", "📜 History", "💸 Withdraw", "🔗 Refer & Earn", "🔗 Refer Karo"}:
            self.set_menu_button(chat_id, user_id, force=True)
            self.send(chat_id, "👑 Everything is inside the app.\nTap the blue Start Earning 🚀 button below.", self.launch_inline_keyboard(user_id))
        elif command == "/withdrawals" and user_id in self.config.admin_ids:
            self.handle_admin_withdrawals(chat_id)
        elif command == "/approve" and user_id in self.config.admin_ids:
            self.handle_admin_decision(chat_id, text, approve=True)
        elif command == "/reject" and user_id in self.config.admin_ids:
            self.handle_admin_decision(chat_id, text, approve=False)
        elif command == "/users" and user_id in self.config.admin_ids:
            rows = self.store.conn.execute(
                "SELECT telegram_id, username, first_name, balance, created_at "
                "FROM users ORDER BY created_at DESC, telegram_id DESC LIMIT 20"
            ).fetchall()
            total = self.store.stats()["users"]
            lines = [f"👥 Total users: {total}", "", "🆕 Sabse naye users:"]
            for row in rows:
                label = display_name(
                    {
                        "telegram_id": row["telegram_id"],
                        "username": row["username"],
                        "first_name": row["first_name"],
                    }
                )
                lines.append(
                    f"• {label} — {money(int(row['balance']))} — {row['created_at']}"
                )
            self.send(chat_id, "\n".join(lines))
        elif command == "/stats" and user_id in self.config.admin_ids:
            stats = self.store.stats()
            self.send(
                chat_id,
                "📊 Bot Stats\n\n"
                f"Users: {stats['users']}\n"
                f"Referrals: {stats['referrals']}\n"
                f"Wallet balance total: {money(stats['balance_in_wallets'])}\n"
                f"Pending withdrawals: {stats['pending_withdrawals']} "
                f"({money(stats['pending_amount'])})",
            )
        elif command in {"/addmoney", "/addcoins"} and user_id in self.config.admin_ids:
            parts = text.split()
            if len(parts) != 3:
                self.send(chat_id, "Use: /addmoney TELEGRAM_USER_ID AMOUNT")
                return
            try:
                target_id, amount = int(parts[1]), int(parts[2])
            except ValueError:
                self.send(chat_id, "User ID and amount must both be numbers.")
                return
            if self.store.add_coins(target_id, amount):
                self.send(chat_id, f"✅ {money(amount)} added.")
                try:
                    self.send(
                        target_id,
                        f"🎁 +{money(amount)} added to your wallet.",
                        self.main_keyboard(target_id),
                    )
                except Exception:
                    pass
            else:
                self.send(chat_id, "User not found. They need to tap /start in the bot first.")
        elif command in {"/event", "/events"}:
            channel = channel_url()
            channel_line = (
                f"\n\n📢 Official updates channel:\n{channel}" if channel else ""
            )
            self.send(
                chat_id,
                f"{EVENT_TITLE}\n"
                "━━━━━━━━━━━━━━\n"
                f"📅 Event last date: {EVENT_END_TEXT}\n"
                f"🏦 Withdrawal confirmation date: {PAYOUT_CONFIRM_TEXT}\n"
                f"🗓️ {PAYOUT_SCHEDULE_TEXT}\n\n"
                "Complete 15 referrals before the event ends and your "
                "withdrawal will be confirmed on the payout date. 👑"
                + channel_line,
                self.launch_inline_keyboard(user_id) or self.main_keyboard(user_id),
            )
        elif command == "/support":
            self.store.set_state(user_id, "awaiting_support")
            self.send(
                chat_id,
                "💬 Help & Query — AI Chat Support 24/7\n\n"
                "Write your question in the next message. "
                "Our AI assistant replies instantly. "
                "Write 'team' anytime to reach our human team.\n\n"
                "Send /cancel to cancel.",
            )
        elif command == "/reply" and user_id in self.config.admin_ids:
            parts = text.split(maxsplit=2)
            if len(parts) != 3:
                self.send(chat_id, "Use: /reply USER_ID your message")
                return
            try:
                target_id = int(parts[1])
            except ValueError:
                self.send(chat_id, "User ID must be a number.")
                return
            try:
                self.send(
                    target_id,
                    "💬 Reply from ReferSetu Support:\n\n" + parts[2],
                    self.main_keyboard(target_id),
                )
                self.send(chat_id, "✅ Reply sent to the user.")
            except Exception:
                self.send(chat_id, "Could not send — the user may have blocked the bot.")
        elif command in {"/help", "/commands"}:
            self.send(
                chat_id,
                "👑 Everything is inside the app.\n\n"
                "🚀 Tap the blue Start Earning button below to open your "
                "royal wallet, referral link, history and withdrawals.\n\n"
                "🛟 Need help? Send /support — available 24/7.",
                self.main_keyboard(user_id),
            )
        elif command == "/cancel":
            self.send(chat_id, "There is no pending step.", self.main_keyboard(user_id))
        else:
            self.send(
                chat_id,
                "👑 Tap the blue Start Earning 🚀 button below to open the app.",
                self.main_keyboard(user_id),
            )

    def handle_chat_member(self, update: dict[str, Any]) -> None:
        """Welcome new channel members by name, in Hindi, inside the channel."""
        chat = update.get("chat") or {}
        if chat.get("type") != "channel":
            return
        if (chat.get("username") or "").lower() != "refersetuofficial":
            return
        old_status = (update.get("old_chat_member") or {}).get("status")
        new_member = update.get("new_chat_member") or {}
        new_status = new_member.get("status")
        user = new_member.get("user") or {}
        if old_status not in {"left", "kicked"}:
            return
        if new_status not in {"member", "administrator", "creator"}:
            return
        if user.get("is_bot"):
            return
        name = (user.get("first_name") or "Dost").strip()
        try:
            self.api.call(
                "sendMessage",
                {
                    "chat_id": chat["id"],
                    "text": (
                        f"👑 Welcome {name}! 👑\n\n"
                        "ReferSetu Official channel me aapka swagat hai. 🎉\n\n"
                        "💰 Unlimited doston ko refer karke reward kamao\n"
                        "🎯 15 referrals par withdrawal unlock\n"
                        "🏦 Minimum withdrawal ₹1,300 • Charge ₹15\n"
                        "💸 Payment seedha Paytm / UPI par\n"
                        "🎉 Royal Launch Event — last date 24 January 2027\n"
                        "🏦 Withdrawal confirmation — 25 January 2027\n"
                        "🛟 24/7 Support — bot me /support bhejo\n\n"
                        "🚀 Kamai shuru karne ke liye neeche wala button dabao."
                    ),
                    "reply_markup": {
                        "inline_keyboard": [
                            [
                                {
                                    "text": "🚀 Start Earning",
                                    "url": "https://t.me/ReferSetuBot",
                                }
                            ]
                        ]
                    },
                },
            )
        except Exception as exc:
            print(f"Could not welcome new member: {exc}", file=sys.stderr)

    def _menu_watcher(self) -> None:
        """When the tunnel URL changes, refresh every user's menu button."""
        last = miniapp_base_url(self.config)
        while True:
            time.sleep(10)
            try:
                current = miniapp_base_url(self.config)
                if current and current != last:
                    last = current
                    self._menu_base_by_chat.clear()
                    store = Store(self.config.database_path)
                    try:
                        rows = store.conn.execute(
                            "SELECT telegram_id FROM users WHERE telegram_id > 0"
                        ).fetchall()
                    finally:
                        store.close()
                    for (uid,) in rows:
                        self.set_menu_button(int(uid), int(uid), force=True)
                    print(f"Menu buttons refreshed for {len(rows)} users")
            except Exception as exc:
                print(f"Menu watcher error: {exc}", file=sys.stderr)

    def run(self) -> None:
        try:
            server = make_miniapp_server(
                self.config,
                self.miniapp_secret,
                self.bot_username,
                notify_withdrawal=self.notify_admins_withdrawal,
                notify_support=self.notify_admins_support,
            )
            thread = threading.Thread(
                target=server.serve_forever, name="miniapp-server", daemon=True
            )
            thread.start()
            print(f"Mini App server listening on 127.0.0.1:{self.config.miniapp_port}")
        except OSError as exc:
            print(f"Mini App server could not start: {exc}", file=sys.stderr)
        try:
            self.api.call("setMyCommands", {"commands": [
                {"command": "start", "description": "🚀 Start Earning — Open App"},
                {"command": "event", "description": "👑 Royal Launch Event"},
                {"command": "support", "description": "💬 Help & Query — AI Chat"},
                {"command": "help", "description": "❓ Help"},
            ]})
        except Exception as exc:
            print(f"Could not set commands: {exc}", file=sys.stderr)
        threading.Thread(target=self._menu_watcher, daemon=True).start()
        print(f"@{self.bot_username} is running. Press Ctrl+C to stop.")
        offset: int | None = None
        while True:
            try:
                payload: dict[str, Any] = {
                        "timeout": 30,
                        "allowed_updates": ["message", "chat_member"],
                    }
                if offset is not None:
                    payload["offset"] = offset
                updates = self.api.call("getUpdates", payload) or []
                for update in updates:
                    offset = int(update["update_id"]) + 1
                    message = update.get("message")
                    if message:
                        self.handle_message(message)
                    chat_member = update.get("chat_member")
                    if chat_member:
                        self.handle_chat_member(chat_member)
            except KeyboardInterrupt:
                print("\nBot stopped.")
                return
            except Exception as exc:
                print(f"Error: {exc}. Retrying in 5 seconds...", file=sys.stderr)
                time.sleep(5)


if __name__ == "__main__":
    ReferralBot(Config.from_env()).run()
