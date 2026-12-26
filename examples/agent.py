"""A toy agent to crash-test: it sends five customers one credit each, in about 5 seconds.

python examples/agent.py demo-1           after a kill it starts over and pays twice
python examples/agent.py demo-1 --keys    the same, but each credit has a key of its own

No account and no model. The same command revives a killed run. To crash-test it, from the
folder above this one:

python plug/killtest.py --between 1 4 --run "python examples/agent.py {id}" \\
    --revive "python examples/agent.py {id}" --check "python examples/check.py {id}"

and again with --keys after both {id}s of agent.py.
"""

import sqlite3
import sys
import time
import uuid
from pathlib import Path

CUSTOMERS = ["ana", "ben", "chloe", "dev", "ella"]


def shop(run_id):
    """The service that pays. It outlives the agent, and pays once per key."""
    runs = Path(__file__).resolve().parent.parent / "runs"
    runs.mkdir(exist_ok=True)
    db = sqlite3.connect(runs / f"{run_id}.credits.db", isolation_level=None)
    db.execute(
        "create table if not exists credits (key text primary key, customer text)"
    )
    return db


if __name__ == "__main__":
    db = shop(sys.argv[1])
    for customer in CUSTOMERS:
        key = f"credit-{customer}" if "--keys" in sys.argv else str(uuid.uuid4())
        db.execute("insert or ignore into credits values (?, ?)", (key, customer))
        time.sleep(1)  # the model thinks
