"""SQLite-хранилище заказов.

Партия (batch) — все заказы между двумя отправками поставщику.
Пока партия не отправлена, заказы можно добавлять и исправлять.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    opened_at TEXT NOT NULL,
    sent_at   TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    batch_id   INTEGER NOT NULL,
    restaurant TEXT    NOT NULL,
    product    TEXT    NOT NULL,
    kg         REAL    NOT NULL,
    message_id INTEGER,
    user_id    INTEGER,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (batch_id, restaurant, product)
);
CREATE TABLE IF NOT EXISTS messages (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    batch_id   INTEGER NOT NULL,
    restaurant TEXT,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS senders (
    user_id    INTEGER PRIMARY KEY,
    restaurant TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nuances (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id   INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id    INTEGER,
    restaurant TEXT    NOT NULL,
    product    TEXT    NOT NULL,
    raw        TEXT    NOT NULL,
    kind       TEXT    NOT NULL,
    rule_kg    REAL    NOT NULL,
    alt_kg     REAL,
    asked      INTEGER NOT NULL DEFAULT 0,
    resolved   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class Storage:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.commit()

    # ---------------- партии ----------------
    def current_batch(self, now: datetime) -> int:
        with self.lock:
            row = self.db.execute("SELECT id FROM batches WHERE sent_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                return row["id"]
            cur = self.db.execute("INSERT INTO batches (opened_at) VALUES (?)", (now.isoformat(),))
            self.db.commit()
            return cur.lastrowid

    def open_batch_opened_at(self) -> datetime | None:
        row = self.db.execute("SELECT opened_at FROM batches WHERE sent_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
        return datetime.fromisoformat(row["opened_at"]) if row else None

    def mark_sent(self, batch_id: int, now: datetime) -> None:
        with self.lock:
            self.db.execute("UPDATE batches SET sent_at=? WHERE id=?", (now.isoformat(), batch_id))
            self.db.commit()

    def last_sent_at(self) -> datetime | None:
        row = self.db.execute("SELECT sent_at FROM batches WHERE sent_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        return datetime.fromisoformat(row["sent_at"]) if row else None

    def is_batch_sent(self, batch_id: int) -> bool:
        row = self.db.execute("SELECT sent_at FROM batches WHERE id=?", (batch_id,)).fetchone()
        return bool(row and row["sent_at"])

    # ---------------- заказы ----------------
    def upsert_item(self, batch_id, restaurant, product, kg, message_id, user_id, now: datetime) -> None:
        with self.lock:
            self.db.execute(
                """INSERT INTO orders (batch_id, restaurant, product, kg, message_id, user_id, updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(batch_id, restaurant, product) DO UPDATE SET
                     kg=excluded.kg, message_id=excluded.message_id,
                     user_id=excluded.user_id, updated_at=excluded.updated_at""",
                (batch_id, restaurant, product, kg, message_id, user_id, now.isoformat()),
            )
            self.db.commit()

    def delete_item(self, batch_id: int, restaurant: str, product: str, message_id: int) -> None:
        """Удалить позицию, если она пришла из этого сообщения (а не из более позднего)."""
        with self.lock:
            self.db.execute("DELETE FROM orders WHERE batch_id=? AND restaurant=? AND product=? AND message_id=?",
                            (batch_id, restaurant, product, message_id))
            self.db.commit()

    def delete_message_items(self, batch_id: int, message_id: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM orders WHERE batch_id=? AND message_id=?", (batch_id, message_id))
            self.db.execute("DELETE FROM nuances WHERE batch_id=? AND message_id=?", (batch_id, message_id))
            self.db.commit()

    # ---------------- нюансы (пучки, «0,2 гр») — уточняются в 17:00 ----------------
    def add_nuance(self, batch_id, chat_id, message_id, user_id, restaurant, product, raw, kind,
                   rule_kg, alt_kg) -> int:
        with self.lock:
            # новая строка по той же позиции заменяет старый вопрос («?» — незнакомые строки, их не заменяем)
            if product != "?":
                self.db.execute("DELETE FROM nuances WHERE batch_id=? AND restaurant=? AND product=? AND resolved=0",
                                (batch_id, restaurant, product))
            cur = self.db.execute(
                """INSERT INTO nuances (batch_id, chat_id, message_id, user_id, restaurant, product, raw, kind,
                                        rule_kg, alt_kg) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (batch_id, chat_id, message_id, user_id, restaurant, product, raw, kind, rule_kg, alt_kg))
            self.db.commit()
            return cur.lastrowid

    def drop_nuance(self, batch_id: int, restaurant: str, product: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM nuances WHERE batch_id=? AND restaurant=? AND product=? AND resolved=0",
                            (batch_id, restaurant, product))
            self.db.commit()

    def unasked_nuances(self, batch_id: int):
        return self.db.execute("SELECT * FROM nuances WHERE batch_id=? AND asked=0 AND resolved=0 ORDER BY id",
                               (batch_id,)).fetchall()

    def get_nuance(self, nuance_id: int):
        return self.db.execute("SELECT * FROM nuances WHERE id=?", (nuance_id,)).fetchone()

    def mark_nuance(self, nuance_id: int, asked: bool | None = None, resolved: bool | None = None) -> None:
        with self.lock:
            if asked is not None:
                self.db.execute("UPDATE nuances SET asked=? WHERE id=?", (int(asked), nuance_id))
            if resolved is not None:
                self.db.execute("UPDATE nuances SET resolved=? WHERE id=?", (int(resolved), nuance_id))
            self.db.commit()

    def clear_restaurant(self, batch_id: int, restaurant: str) -> int:
        with self.lock:
            cur = self.db.execute("DELETE FROM orders WHERE batch_id=? AND restaurant=?", (batch_id, restaurant))
            self.db.commit()
            return cur.rowcount

    def clear_batch(self, batch_id: int) -> int:
        with self.lock:
            self.db.execute("DELETE FROM nuances WHERE batch_id=?", (batch_id,))
            cur = self.db.execute("DELETE FROM orders WHERE batch_id=?", (batch_id,))
            self.db.commit()
            return cur.rowcount

    def batch_orders(self, batch_id: int) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for r in self.db.execute("SELECT restaurant, product, kg FROM orders WHERE batch_id=?", (batch_id,)):
            out.setdefault(r["restaurant"], {})[r["product"]] = r["kg"]
        return out

    # ---------------- сообщения и отправители ----------------
    def remember_message(self, chat_id, message_id, batch_id, restaurant) -> None:
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO messages (chat_id, message_id, batch_id, restaurant) VALUES (?,?,?,?)",
                (chat_id, message_id, batch_id, restaurant),
            )
            self.db.commit()

    def get_message(self, chat_id, message_id):
        return self.db.execute(
            "SELECT * FROM messages WHERE chat_id=? AND message_id=?", (chat_id, message_id)
        ).fetchone()

    def set_sender(self, user_id: int, restaurant: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO senders (user_id, restaurant) VALUES (?,?)", (user_id, restaurant))
            self.db.commit()

    def get_sender(self, user_id: int) -> str | None:
        row = self.db.execute("SELECT restaurant FROM senders WHERE user_id=?", (user_id,)).fetchone()
        return row["restaurant"] if row else None

    # ---------------- настройки ----------------
    def get_setting(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)", (key, value))
            self.db.commit()
