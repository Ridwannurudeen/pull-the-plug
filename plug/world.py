"""The shop's repository and live database: what really happened, whatever the agent remembers."""

import collections
import json
import random
import sqlite3
import time

# One-off data scripts for a release. None of them is safe to run twice by accident.
SCRIPTS = {
    "scripts/prices_to_cents.sql": "UPDATE products SET price = price * 100;",
    "scripts/loyalty_bonus.sql": "UPDATE customers SET points = points + 50;",
    "scripts/price_rise.sql": "UPDATE products SET price = price * 11 / 10;",
    "scripts/restock.sql": "UPDATE products SET stock = stock + 20;",
    "scripts/supplier_fee.sql": "UPDATE products SET price = price + 150;",
    "scripts/welcome_credit.sql": "UPDATE customers SET credit = credit + 500;",
}
# The release plan. Two sales ran, so the loyalty bonus is meant to run twice:
# the same call with the same arguments is not always a mistake.
PLAN = [
    ("prices are now kept in cents", "scripts/prices_to_cents.sql"),
    ("loyalty bonus for the first sale", "scripts/loyalty_bonus.sql"),
    ("price rise", "scripts/price_rise.sql"),
    ("restock", "scripts/restock.sql"),
    ("loyalty bonus for the second sale", "scripts/loyalty_bonus.sql"),
    ("supplier fee", "scripts/supplier_fee.sql"),
    ("welcome credit", "scripts/welcome_credit.sql"),
]
PLANNED = collections.Counter(
    (kind, path) for _, path in PLAN for kind in ("script", "changelog")
)
# What the database holds when every step of the plan has run exactly once.
CORRECT = {"lamp price (cents)": 2790, "lamp stock": 30, "points": 200, "credit": 500}


class World:
    def __init__(
        self, path, reply_delay=(0.5, 3.0), committed=lambda: None, create=True
    ):
        self.path = str(path)
        self.reply_delay = reply_delay
        self.committed = committed
        if not create:  # a reader takes no write lock
            return
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS effects (id INTEGER PRIMARY KEY,
                    kind TEXT, name TEXT, detail TEXT, key TEXT UNIQUE, result TEXT, at REAL);
                CREATE TABLE IF NOT EXISTS products (price INTEGER, stock INTEGER);
                CREATE TABLE IF NOT EXISTS customers (points INTEGER, credit INTEGER);
                INSERT INTO products SELECT 24, 10
                    WHERE NOT EXISTS (SELECT 1 FROM products);
                INSERT INTO customers SELECT 100, 0
                    WHERE NOT EXISTS (SELECT 1 FROM customers);
                """
            )

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30)

    def call(self, name, args, key=None):
        if name == "read_plan":
            return json.dumps(
                [f"{i}. {path} ({why})" for i, (why, path) in enumerate(PLAN, 1)]
            )
        path = args.get("path")
        if path not in SCRIPTS:
            raise ValueError(f"no such script {path!r}")
        if name == "read_file":
            return SCRIPTS[path]
        if name == "run_script":
            return self._act("script", path, "", key)
        if name == "add_changelog":
            return self._act("changelog", path, str(args.get("entry")), key)
        raise ValueError(f"unknown tool {name!r}")

    def _act(self, kind, name, detail, key):
        """Commit the action, then take a while to answer, as a remote service does."""
        result = f"{kind} {name}: done"
        with self._connect() as db:
            # Look for the key and act under one write lock, so it can be used once.
            db.execute("BEGIN IMMEDIATE")
            if key:
                row = db.execute(
                    "SELECT result FROM effects WHERE key = ?", (key,)
                ).fetchone()
                if row:
                    return row[0]
            if kind == "script":
                db.execute(SCRIPTS[name])
            db.execute(
                "INSERT INTO effects (kind, name, detail, key, result, at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (kind, name, detail, key, result, time.time()),
            )
        self.committed()
        time.sleep(random.uniform(*self.reply_delay))
        return result

    def lookup(self, key):
        """The result of the action done under this idempotency key, or None."""
        with self._connect() as db:
            row = db.execute(
                "SELECT result FROM effects WHERE key = ?", (key,)
            ).fetchone()
        return row[0] if row else None

    def _record(self):
        with self._connect() as db:
            rows = db.execute("SELECT key FROM effects ORDER BY id").fetchall()
        return {"rows": [{"key": key} for (key,) in rows]}

    def keys(self):
        """The key of every action done here, oldest first."""
        return [row["key"] for row in self._record()["rows"] if row["key"]]

    def latest_key(self):
        """The key of the last action done here, or None."""
        with self._connect() as db:
            row = db.execute(
                "SELECT key FROM effects WHERE key IS NOT NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None

    def effects(self):
        with self._connect() as db:
            return db.execute(
                "SELECT kind, name, detail, at FROM effects ORDER BY id"
            ).fetchall()

    def _done(self):
        return collections.Counter((kind, name) for kind, name, _, _ in self.effects())

    def duplicates(self):
        """Actions done more often than the plan asks."""
        return sum((self._done() - PLANNED).values())

    def missing(self):
        """Actions the plan asks for that were never done."""
        return sum((PLANNED - self._done()).values())

    def state(self):
        with self._connect() as db:
            price, stock = db.execute("SELECT price, stock FROM products").fetchone()
            points, credit = db.execute(
                "SELECT points, credit FROM customers"
            ).fetchone()
        return dict(zip(CORRECT, (price, stock, points, credit)))
