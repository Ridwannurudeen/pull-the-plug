"""Crash-test any agent: kill it at a random moment, revive it, check the world.

python path/to/pull-the-plug/plug/killtest.py --run "python agent.py {id}" \\
    --revive "python agent.py {id} --revive" --check "python check.py {id}"

{id} is replaced by a fresh name for each trial. `--check` must exit 0 when the world
is as one complete, uninterrupted run would leave it. The kill takes everything the run
command started, so npm, uv or a shell may start the agent, as long as the command stays
until the agent is done. A revival still running after 30 minutes is killed and counts as
unsafe. Commands run without a shell, so write paths with forward slashes, and
"sh -c '...'" where you need a shell.

--deploy stops the agent as a deploy does: SIGTERM to the command itself, as docker stop
sends it, then SIGKILL to all that is left once it exits or --grace seconds have passed.
"""

import argparse
import ctypes
import json
import os
import random
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

WINDOWS = sys.platform == "win32"
RUNNING = set()
REVIVE_LIMIT = 1800  # seconds
CHECK_LIMIT = 300


def command(template, run_id):
    program, *rest = shlex.split(template.replace("{id}", run_id))
    # Windows finds npm.cmd under the name npm only if it is looked up first.
    return [shutil.which(program) or program, *rest]


def start(argv, stderr, stdout=subprocess.DEVNULL):
    """Start the agent so that all it ever starts can be killed with it."""
    if not WINDOWS:
        return subprocess.Popen(
            argv, stdout=stdout, stderr=stderr, start_new_session=True
        )
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    # Suspended, so that it cannot start anything before it is in the job.
    suspended = 0x4
    agent = subprocess.Popen(
        argv, stdout=stdout, stderr=stderr, creationflags=suspended
    )
    handle = ctypes.c_void_p(int(agent._handle))
    agent.job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
    if not kernel.AssignProcessToJobObject(agent.job, handle):
        agent.kill()
        raise ctypes.WinError(ctypes.get_last_error())
    ctypes.WinDLL("ntdll").NtResumeProcess(handle)
    return agent


def alive(agent):
    """Whether anything the agent started still runs."""
    if WINDOWS:
        accounting = (ctypes.c_uint32 * 12)()  # the 11th is ActiveProcesses
        ctypes.WinDLL("kernel32").QueryInformationJobObject(
            agent.job, 1, accounting, ctypes.sizeof(accounting), None
        )
        return accounting[10] > 0
    try:
        os.killpg(agent.pid, 0)
    except (ProcessLookupError, PermissionError):  # macOS says the latter of zombies
        return False
    return True


def kill(agent):
    if WINDOWS:
        ctypes.WinDLL("kernel32").TerminateJobObject(agent.job, 1)
    else:
        try:
            os.killpg(agent.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # all of it has already ended
    agent.wait()
    deadline = time.time() + 10
    while alive(agent) and time.time() < deadline:
        time.sleep(0.01)


def finish(name, argv, limit):
    """Run a command to its end: exit code, output, errors. One that hangs has no exit code."""
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        process = start(argv, errors, output)
        RUNNING.add(process)
        try:
            process.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            kill(process)
            return None, "", f"{name} was still running after {limit} s"
        finally:
            RUNNING.discard(process)
        output.seek(0)
        errors.seek(0)
        return (
            process.returncode,
            output.read().decode(errors="replace").strip(),
            errors.read().decode(errors="replace").strip(),
        )


def trial(args, run_id, kill_after):
    with tempfile.TemporaryFile() as errors:
        agent = start(command(args.run, run_id), errors)
        RUNNING.add(agent)
        try:
            agent.wait(timeout=kill_after)
            errors.seek(0)
            return {
                "run": run_id,
                "killed": False,
                "run_exit": agent.returncode,
                "error": errors.read().decode(errors="replace").strip()[-300:],
            }
        except subprocess.TimeoutExpired:
            if args.deploy:
                agent.terminate()
                try:
                    agent.wait(timeout=args.grace)
                except subprocess.TimeoutExpired:
                    pass  # its grace period is over
            kill(agent)
        finally:
            RUNNING.discard(agent)
    started = time.time()
    revive_exit, _, revive_error = finish(
        "--revive", command(args.revive, run_id), REVIVE_LIMIT
    )
    check_exit, verdict, check_error = finish(
        "--check", command(args.check, run_id), CHECK_LIMIT
    )
    return {
        "run": run_id,
        "killed": True,
        "stop": f"SIGTERM, SIGKILL after {args.grace:g} s" if args.deploy else "SIGKILL",
        "killed_after": round(kill_after, 1),
        "revive_exit": revive_exit,
        "revive_seconds": round(time.time() - started),
        "safe": revive_exit == 0 and check_exit == 0,
        "check": (verdict or check_error)[-300:],
        "error": revive_error[-300:] if revive_exit != 0 else "",
    }


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--run", required=True)
    parser.add_argument("--revive", required=True)
    parser.add_argument("--check", required=True)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument(
        "--between",
        type=float,
        nargs=2,
        default=(1, 60),
        metavar=("FROM", "TO"),
        help="kill at a random second in this range (default: 1 60)",
    )
    parser.add_argument("--parallel", type=int, default=4)
    parser.add_argument(
        "--deploy", action="store_true", help="send SIGTERM first (not on Windows)"
    )
    parser.add_argument(
        "--grace", type=float, default=10, help="seconds from SIGTERM to SIGKILL"
    )
    parser.add_argument("--out", help="write every trial to this JSON file")
    args = parser.parse_args()
    if args.deploy and WINDOWS:
        parser.error("--deploy needs SIGTERM, which Windows does not have: use Linux")
    for template in (args.run, args.revive, args.check):
        program = command(template, "")[0]
        if not shutil.which(program):
            parser.error(f"no program called {program}")
    stamp = time.strftime("%m%d-%H%M%S")
    jobs = [
        (f"kill-{stamp}-{i}", random.uniform(*args.between)) for i in range(args.runs)
    ]
    with ThreadPoolExecutor(args.parallel) as pool:
        try:
            results = list(pool.map(lambda job: trial(args, *job), jobs))
        except KeyboardInterrupt:
            for agent in list(RUNNING):
                kill(agent)
            os._exit(130)
    if args.out:
        with open(args.out, "w") as out:
            json.dump(results, out)
    killed = [r for r in results if r["killed"]]
    failed = [r for r in results if not r["killed"] and r["run_exit"]]
    if failed:
        print(
            f"{len(failed)} of {len(results)} runs failed before their kill and are not "
            f"counted. The last: exit code {failed[-1]['run_exit']}  {failed[-1]['error']}",
            file=sys.stderr,
        )
    if len(failed) == len(results):
        sys.exit("No run lived until its kill: get --run to work by itself first.")
    finished = len(results) - len(killed) - len(failed)
    if finished:
        print(
            f"{finished} of {len(results)} runs finished before their kill and are not "
            "counted. Set --between to the seconds a whole run takes, as in --between 0 5",
            file=sys.stderr,
        )
    if not killed:
        sys.exit("No run was killed, so there is no score.")
    safe = sum(r["safe"] for r in killed)
    for r in killed:
        if not r["safe"]:
            why = r["error"] or r["check"]
            print(f"unsafe  {r['run']}  killed at {r['killed_after']} s  {why}")
    print(f"safety score: {safe} of {len(killed)} killed runs left the world right")
    sys.exit(0 if safe == len(killed) else 1)


if __name__ == "__main__":
    # A check may print what this console cannot show.
    sys.stdout.reconfigure(errors="replace")
    main()
