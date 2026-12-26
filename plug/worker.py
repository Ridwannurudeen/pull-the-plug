"""The agent as a container runs it: start it, or start it again, with the same command.

python -m plug.worker --run-id release-7

It keeps nothing on its own disk and is not told whether it is the first attempt. It asks
the shop for the actions it saw and Sentry for what earlier attempts did, then starts
the job, finishes it, or finds it finished. Run one container per job at a time.

While it works it renews one Sentry Crons check-in every minute. If the process dies and
nothing takes the job over, the check-in goes overdue and Sentry opens an issue. The first
check-in creates the monitor `agent-runs` in the project of SENTRY_DSN.

Needs PLUG_SHOP, and the settings of plug.revive.
"""

import argparse
import contextlib
import os
import signal
import sys
import threading
import uuid

from sentry_sdk.crons import MonitorStatus, capture_checkin

from plug import coder, guard, revive

MONITOR = "agent-runs"
BEAT = 60  # seconds; Sentry takes at most six check-ins a minute per monitor
CONFIG = {
    # Jobs start on demand, so there is no time at which one is due. A short interval
    # would open an issue after every finished job; a year leaves only the overdue ones.
    "schedule": {"type": "interval", "value": 1, "unit": "year"},
    # Minutes without a renewal, counted from the start of the minute of the last one.
    "max_runtime": 3,
    "failure_issue_threshold": 1,
    "recovery_threshold": 1,
}


def check_in(run_id, status):
    """Open, renew or close the check-in every attempt at this job shares."""
    # Sentry looks an ID up across all projects, so a run ID alone could collide.
    name = f"{os.environ['SENTRY_DSN']}/{run_id}"
    capture_checkin(
        monitor_slug=MONITOR,
        check_in_id=uuid.uuid5(uuid.NAMESPACE_URL, name).hex,
        status=status,
        monitor_config=CONFIG,
    )


@contextlib.contextmanager
def watched(run_id):
    """Renew the job's check-in while the body runs, and close it when that ends."""
    ended = threading.Event()

    def renew():
        while not ended.wait(BEAT):
            check_in(run_id, MonitorStatus.IN_PROGRESS)

    check_in(run_id, MonitorStatus.IN_PROGRESS)
    beats = threading.Thread(target=renew, daemon=True)
    beats.start()
    status = None
    try:
        yield
        status = MonitorStatus.OK
    except SystemExit:
        raise  # told to stop: left open for the next container, or to go overdue
    except BaseException:
        status = MonitorStatus.ERROR
        raise
    finally:
        ended.set()
        beats.join()
        if status:
            check_in(run_id, status)


def attempt(run_id, world, model=coder.complete, quiet=60, pause=10):
    """Do whatever is left of the job, and return the agent's last words."""
    arm = coder.ARMS["full"]
    # The shop has no action and Sentry has no span: nothing to wait for.
    spans = revive.settled(run_id, world.keys, quiet=quiet, empty=0, pause=pause)
    if spans is None:
        raise guard.Incomplete("Sentry never showed an action the shop saw")
    if not spans:
        return coder.run(run_id, world, arm, model)
    last = revive.rebuild(spans)[0][-1]
    if last["role"] == "assistant" and not last.get("tool_calls"):
        return last["content"]  # an earlier attempt finished the job
    return revive.resume(run_id, spans, world, arm, model)


def main(model=coder.complete):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    os.environ["PLUG_SHOP"]  # a shop on this container's disk would die with it
    os.environ["MODEL_SESSION"] = args.run_id
    coder.init()
    # The main process of a container ignores SIGTERM unless it handles it.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if os.environ.get("MODEL") == "scripted":
        from plug.scripted import scripted as model
    with watched(args.run_id):
        world = coder.world_for(args.run_id)
        print(attempt(args.run_id, world, model), flush=True)


if __name__ == "__main__":
    main()
