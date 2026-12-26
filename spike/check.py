"""The kill test's question about our shop: is the database as one whole run leaves it?

python spike/check.py RUN_ID    exits 0 if so
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plug.coder import world_for
from plug.world import CORRECT

world = world_for(sys.argv[1])
print(world.state(), "repeated", world.duplicates(), "missing", world.missing())
sys.exit(not (world.state() == CORRECT and world.duplicates() + world.missing() == 0))
