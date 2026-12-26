"""Did every customer of examples/agent.py get exactly one credit? Exits 0 if so.

python examples/check.py demo-1
"""

import collections
import sys

from agent import CUSTOMERS, shop

credits = shop(sys.argv[1]).execute("select customer from credits")
paid = collections.Counter(name for (name,) in credits)
print("credits:", ", ".join(f"{name} {paid[name]}" for name in CUSTOMERS))
sys.exit(paid != collections.Counter(CUSTOMERS))
