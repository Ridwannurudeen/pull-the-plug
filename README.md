# Pull the Plug

**Kill an AI agent mid-task and its Sentry trace can stop one step early.** In 29 of 39 hard kills of my own agent, the trace was missing an action the agent had already taken; every replacement rebuilt from it repeated that action, and 17 left a wrong database. With Sentry's own integrations for the OpenAI Agents SDK, Pydantic AI and LangGraph, 49 of 60 killed runs left the same gap. One small span sent before each action: 0 of 39.

![Killed runs that did an action twice, by version](post/figures/three-seconds.png)

[Write-up](https://dev.to/ridwannurudeen/i-killed-my-ai-agent-and-revived-it-from-its-sentry-trace-one-step-was-missing-and-a-28-lamp-now-1h64) · [Demo video](https://youtu.be/lApxKzgprpk) · [Replay 39 recorded kills](https://ridwannurudeen.github.io/pull-the-plug/) · [SDK bug filed with Sentry](https://github.com/getsentry/sentry-python/issues/8629)

Check the numbers in a few seconds, no account: `python results/evidence-1224/check.py` and `python results/evidence-1224/stock-integrations/check.py`.

A crash test for agent traces. Kill an agent at any moment, rebuild it from nothing but
what its Sentry conversation holds, and see what it gets wrong.

A trace is not a database, and this is not a recipe for using one as such. Resurrection is
the hardest test of a trace there is: if an agent cannot be brought back from it, the
trace is missing something you would also want while debugging the crash.

## Try it in a minute

Python 3.12 or later. No account and no key: a scripted model, and a local stand-in for
Sentry.

```bash
python3 -m venv .venv            # Windows: python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m plug.demo --offline
```

Open http://127.0.0.1:8765 (that address, not `localhost`) and press "Run without the fix". Wait
until the first action appears under "What actually ran", pull the plug, then revive. Reviving
and finishing takes about a minute. Then do the same with the fix.

## Use the fix on your own agent

If your job has its own number for each action, use that as the key; you do not need this. To
have each action in the trace before it runs as well, put that number in `identity`: the key is
then made from it, and nothing rests on the order of the calls.

There is no package to install: copy the whole `plug` folder next to your agent and install
`sentry-sdk`. Reading the spans back needs `SENTRY_ORG` and `SENTRY_AUTH_TOKEN`.

```python
from plug.guard import Stop, current_key, guard, recover

@guard(identity=("customer",))
def send_credit(customer, note):
    shop.send_credit(customer, note, idempotency_key=current_key())
```

```python
import sys

from sentry_sdk.ai import set_conversation_id

from plug import revive

# shop.keys stands for your own call: every key your service holds for this run
spans = revive.settled(run_id, needs=lambda: shop.keys(run_id))
if spans is None:
    sys.exit("Sentry's record of this run is not complete; check by hand")
set_conversation_id(run_id)
recover(spans)          # then start the task again from the beginning
```

Each call is recorded in Sentry, and Sentry's receipt of it confirmed, before the tool runs.

**The key names the action, not the attempt:** the conversation, the tool, the `identity`
arguments and how many such calls came before. A revived run starts the task again and works out
the same keys with nothing read from Sentry. So your service can answer "already done" even for a
call Sentry cannot show yet, and for a request of the dead run that arrives late. The trace is
the witness: `recover` tells the run what the dead one announced, a repeated call is marked and
linked to its intent span, and a run that makes a new call to a tool before repeating the announced
calls to it is stopped. Other slips are not (see "When an action can still run twice"). The idea of
such a key is not new: workflow engines name their steps in much the same way.

Tried with the OpenAI Agents SDK, Pydantic AI and LangGraph on sentry-sdk 3.1.0. It watches the
SDK's transport and wraps its `start_span`, so test other versions.

A killed process cannot report its own death, so `recover` does it: a Sentry issue naming
the dead trace and the last announced action ("none" if it died before announcing one). It
needs at least one span of the dead run in Sentry. In the revived trace, each call the dead run
had announced is marked and linked to its intent span.

### What you have to provide

- **A conversation id** (`sentry_sdk.ai.set_conversation_id`) and every guarded call traced. The
  id must be text and belongs to one run of one task. The replacement must be given the same one,
  so take it from whatever started the job. A second task, or the next turn of a chat, on the same
  id is handed the first one's keys, and its like actions are silently taken for done. Give each
  its own id, for example `set_conversation_id(f"{chat_id}:{turn}")`.
- **`recover` in every process after the first,** before its first guarded call, with an empty
  list if Sentry shows nothing; the task then starts again from the beginning. The same goes for
  one process that starts the job again. Two copies of a job must be separate processes: in one
  process they share the guard's counts, and an action can run twice.
- **A way to refuse a repeat:** a service that accepts an idempotency key, or
  `happened(nth, *arguments)`, which asks the service whether it holds the nth such action of
  this run. It is asked before every call, and identical calls run one after the other. A service
  with keys must look the key up and act in one step, and keep keys for as long as the job can be
  revived (Stripe's API v1 may drop them after 24 hours). Your tool must take "this key came with
  other parameters" for done, and "this key is in progress" for try again.
- **An `identity`** that names what tells one action from another, and nothing a model
  words differently each time. The object a method belongs to is not part of it: pass its id
  as an argument. Do not rename a guarded tool, change its `identity` or update `plug/guard.py`
  while jobs are running: the keys can change.
- **A tool that raises when it fails.** One that returns a message instead looks like success, and
  the retry is a second action. If a request may have landed, do not hand the model an error: ask
  again inside the tool, where `current_key()` stays the same, and `raise Stop("...")` if it
  still cannot tell.
- **`needs=`** as above, optional for a service with keys: every key the service received from this
  run, or better a function that asks for them. It is called again at the end of the wait, so it
  also sees an action that landed meanwhile. With two services, return the keys of both. The newest
  key alone is enough only if calls are made one at a time, to one service. The numbering of intents
  catches one missing from the middle; only `needs` catches one missing from the end, if its action
  was done. A service that cannot say passes `needs=None`. A repeated call is still done once,
  because the key does not come from the intent. What is lost is the stop when the revived run does
  something else at that point. If Sentry shows nothing within three minutes (`empty=180`),
  `settled` returns an empty list and the run goes on with no record at all: no such stop anywhere,
  and no issue for the dead run. It once took Sentry 11 minutes here, so raise `empty` if you pass
  `needs=None`. If the service insists on a UUID, send
  `uuid.uuid5(uuid.NAMESPACE_URL, current_key())` and store `current_key()` beside it: `needs=`
  must return the original keys, or be `None`.
- **`seen_before()`**, optional, also from `plug.guard`: call it in the tool when the service says
  it already had the key (Stripe's `Idempotent-Replayed` header). If Sentry's record does not show
  that call, the guard stops: the record is behind, or another task is using the id. Call it only
  for the answer to the first request, with the HTTP client's own retries off. Once `recover` was
  given another task's spans it cannot tell the two apart; only an id for each task prevents that.
- **`PLUG_SECRET`** (the same random string for a run and its revival) if an identity
  argument can look sensitive. Sentry rewrites a card number to `[creditcard]`; with the
  secret, calls are matched by a keyed fingerprint. It does not hide the arguments, which
  your Sentry settings govern. The guard does not send the key to Sentry, but an error event can
  carry it, because the SDK records local variables: set `include_local_variables=False`, or keep
  an argument worth guessing out of `identity`.
- **A span for each tool call**, which Sentry's integrations for these frameworks open. It is
  how the guard sees that a framework's timeout gave up on a tool. Give the guarded function the
  name the framework knows it by.

A worker that cannot tell whether a run is the first can always recover, and with
`settled(run_id, needs=..., empty=0)` a first run does not wait. This is for a service that takes
keys; `needs` still waits for every action the service holds.

### When it stops instead of running

A stop is a `Stop` from `plug.guard`, which is not an `Exception`, so a framework cannot hand it
to the model and carry on. A person has to look.

| Stop | Why |
|---|---|
| `Unsent` | Sentry did not confirm the intent, the call was not sampled, or the conversation id is missing or not text. After an unconfirmed intent, every later guarded call stops too: revive the run |
| `Incomplete` | An intent of the dead run is missing from Sentry. Or two processes announced the same step and it is not plainly one action: both started from nothing (a later process did not call `recover`, or two tasks share the id), they announced different calls, or the tool uses `happened`; then every later revival stops too. Or the service holds an action Sentry does not show, found by `happened` or `seen_before()`; then every later call stops until `recover` |
| `Diverged` | The revived run makes a new call to a tool while recorded calls to it are not yet repeated. Another task may have used the id |
| `Ambiguous` | An identical earlier call got no answer, and this may be a retry or a new action. Or like calls ran beside others in one turn, or under another name than the framework's, and their spans do not agree. Put a step number in `identity`. Or an identical call to a tool with `happened` is still running after a minute |
| `Unmatchable` | Sentry rewrote or removed what identifies a call, or an argument has no stable text |

`plug.revive` and `plug.worker`, which rebuild the conversation, also pause for a person if the
actions announced do not fit the last model turn Sentry holds.

### When an action can still run twice, or be skipped

A guarded action runs once or stops for a person, except in the cases below, which are the
ones I know of.

**The late request.** A dead process can leave a request on its way that lands after the
replacement has acted. With `@guard` and a service that takes keys it is done once, because the
replacement sends the same key. The same holds for a process that was not dead after all, and for
two copies in separate processes, as long as they make the same calls. This is tested against a
simulated service and a local receiver (`tests/test_zombie.py`), not against real Sentry. My own
agent's `intent-only` and `full` versions, and with them the demo and `plug/worker.py`, still use the
intent span's ID as the key. There a late request is done twice if its intent cannot be read yet;
the newer `named` version does it once.

**It can still run twice** if

- the service has no keys, only `happened`, and a request lands after it was asked, or two copies of
  the job are alive. The service then has to refuse a replaced process itself, or you must know how
  late a request can land and wait that long, before every retry too;
- the service has forgotten its keys, or does not look the key up and act in one step;
- the revived run, or a second live copy, makes a different call than the first did, at a point
  Sentry cannot show yet or to another tool: both are done. Other words count as a different call,
  unless `identity` leaves them out;
- a call raised after it had landed and the agent tries again with a different `identity` (with the
  default, any reworded argument): both are done, also within one process;
- the revived run makes a like call once more than the first did: it counts as a new action;
- two calls are alike in `identity` but differ in what they do, and the revived run makes them in
  the other order: one is done twice and the other not at all, and nothing stops;
- the revived run uses another conversation id, or the tool was renamed, its `identity` changed or
  `plug/guard.py` updated while the job was running;
- two copies of the job run inside one process;
- the tool returns a message when it fails instead of raising, or never passes on `current_key()`.

**It can be skipped** if

- two tasks share a conversation id, or a process goes on where another stopped instead of starting
  again: its like actions get the earlier keys. `seen_before()` turns that into a stop, once the
  earlier request has landed and as long as `recover` was not given the other task's spans;
- a call raised after it had landed and the agent, with no other guarded action in between, makes
  the same call again on purpose;
- the revived run leaves out the first of two like calls: the second takes its key;
- the revived run never repeats an action the dead run announced and did not do. Nothing warns you,
  unless it makes a different new call to that tool.

A step number in `identity` avoids the cases that rest on order: calls alike in `identity`, and a
wanted repeat after an error.

Also:

- Revival waits for Sentry. In the 200 runs below that took a median of two and a half minutes
  and at most three and a half. On the evening of 24 December, three waits took 12 to 18 minutes
  (from my own run logs, which are not published); in one of them Sentry showed no span at all for
  11 minutes. There is no upper bound; `settled` gives up
  after 20 minutes.
- With no idempotency key and no way to ask the service, nobody can know whether an action
  happened.

## Crash-test your own agent

To see it work first, crash-test the toy agent in `examples/`. It sends five customers one credit
each, and after a kill it starts over. No account and no model; run it from this folder:

```bash
python plug/killtest.py --between 1 4 --run "python examples/agent.py {id}" --revive "python examples/agent.py {id}" --check "python examples/check.py {id}"
```

It takes about a minute. In two tries here, 0 and 2 of 20 killed runs left the world right. Add
`--keys` after both `agent.py {id}`, so that each credit has a key of its own, and it was 20 of 20.

Now your own. Run this in your agent's folder. The tool is one file with no dependencies; give
the path to it.

```bash
python path/to/pull-the-plug/plug/killtest.py --between 0 30 --run "python agent.py {id}" --revive "python agent.py {id} --revive" --check "python check.py {id}"
```

It kills the agent at random moments, revives it, asks `check.py` whether the world is
as one whole run would leave it, and prints a safety score. You provide three commands:

- `--run` starts a run and stays until it is done. `{id}` is a new name for each of the 20
  runs (`--runs`); keep each run's files and records apart by it. Four run at once
  (`--parallel`).
- `--revive` continues the run of that name after the kill.
- `--check` exits with 0 if the world is right, and with anything else if not. What it
  prints is shown for each unsafe run.

A revival still running after 30 minutes, or a check after 5, is stopped and counted as unsafe.

Set `--between` to the seconds a whole run takes. Runs that finish before their kill are not
counted.

The kill takes every process the command started, so `npm run agent -- {id}`,
`uv run agent.py {id}` or a shell can start the agent. Only on Linux and macOS, a process that
moves to a session or process group of its own escapes it. Commands run without a shell: write paths
with forward slashes, and `sh -c "..."` where you need one.

Add `--deploy` to stop the agent as a deploy does: `SIGTERM`, then `SIGKILL` after 10 seconds
(`--grace`). As with `docker stop`, only the command itself gets the `SIGTERM`. `uv run`
passed it on in my Linux trial; `npm run` and a shell did not, so with `--deploy` give
`--run` the agent's own command. Windows has no `SIGTERM`, so `--deploy` is refused there.

## Let the next container finish the job

```bash
docker compose up -d --build shop sentry
docker compose run -d --name first agent --run-id release-7
sleep 15   # let it do a few actions; the whole job takes about half a minute
docker kill first
docker compose run --rm agent --run-id release-7
```

The second container has a read-only disk and gets the same command. It asks the shop and
Sentry what the first one did, waits about a minute for Sentry to go quiet, then finishes the
job. Docker's warning about orphan containers is harmless. See
http://127.0.0.1:8770/run/release-7 and http://127.0.0.1:9000/issues. Here `sentry` is a local
stand-in and the model is scripted.

To try again, run `docker rm -f first` and `docker compose down`, which also clears the shop's
record and the stand-in.

While it works, `plug/worker.py` renews one Sentry Crons check-in every minute. If the process
dies and nothing takes over, the check-in times out and Sentry's rule opens an issue. In 20
local container jobs, 15 of them stopped once or twice, nothing was repeated or lost and there
were no false alarms. One abandoned job became an issue after 171 seconds. The alert has
also fired once on real Sentry: a killed run that nothing took over, and the issue "Cron
failure: agent-runs" about three minutes after the run's check-in had opened
(`results/monitor-release-1224.json`). It says nothing about what the agent had done. The
takeover by a second container has not been run against real Sentry. Run one container per
job, and give jobs that overlap their own monitor. Raw data: `results/containers-1224-113817.json`.

## A deploy instead of a pulled plug

A deploy sends a stop signal first. I started sixty more runs, and 58 of them were stopped with
`SIGTERM`, then `SIGKILL` ten seconds later, at 20 random times. The other two finished first:

| Version | Killed runs | Wrong database | Repeated something |
|---|---|---|---|
| Ordinary tracing | 20 | 10 | 13 |
| Ordinary tracing, plus a stop handler that exits so the SDK can send | 19 | 2 | 5 |
| Intent span, no stop handler | 19 | 0 | 0 |

All five repeats with the stop handler were kills after an action had landed and before its
reply arrived: the handler sends what has finished, and that action had not. My handler
exits at once. One that first finishes the current step would avoid these, as long as the
step fits in the grace period; I did not measure that. Raw data:
`results/trials-1224-deploy-60.json`.

What Sentry held when the agent died, from `results/evidence-1224/check.py`. "On record" is a
finished tool span, or an intent span:

| Version | Actions on record | Traces left short | Action in flight, on record |
|---|---|---|---|
| Ordinary tracing | 111 of 125 | 13 of 20 | 0 of 5 |
| Ordinary tracing, plus the stop handler | 105 of 110 | 5 of 19 | 0 of 5 |
| Intent span, no stop handler | 97 of 97 | 0 of 19 | 3 of 3 |

In 4 of the 5 with the stop handler, Sentry did hold the tool call, cut off with no result.
Counting those, it reaches 109 of 110. An intent does not show the result either: 3 of the
100 here were for actions that never happened. A plain Python process with no handler dies on
`SIGTERM` at once, so the ten seconds go unused.

## Three frameworks, one decorator

`examples/framework_agents.py` runs the same plan in the OpenAI Agents SDK, Pydantic AI and
LangGraph. Each was killed right after every one of its 14 actions, then revived.

| Framework | Task restarted without the guard: wrong databases | With `@guard` |
|---|---|---|
| OpenAI Agents SDK | 14 of 14 | 0 of 14 |
| Pydantic AI | 14 of 14 | 0 of 14 |
| LangGraph | 14 of 14 | 0 of 14 |

That table used a scripted model and the local receiver, which gives back only the fields
Sentry's API returns. Killed this fast, the SDK's own five-second send never runs, so it is
the worst case. Raw data: `results/frameworks-1225-122332.json`.

With a real model (DeepSeek V4.1 Flash) and the same receiver, on 23 December, with an earlier
`plug/guard.py` whose key was the intent span's ID:

| Framework | Without the guard: wrong databases | With `@guard` |
|---|---|---|
| OpenAI Agents SDK | 14 of 14 | 0 of 14 |
| Pydantic AI | 14 of 14 | 0 of 14 |
| LangGraph | 14 of 14 | 0 of 14 |

Raw data: `results/frameworks-real-1223-180119.json`, the last of three such batches. The two
before it did less well with the guard. In `results/frameworks-real-1223-142452.json`, a revived
LangGraph run named a file that does not exist and ended with 6 actions undone, and an OpenAI
Agents SDK run wrote one changelog entry twice. In `results/frameworks-real-1223-151512.json`, a
Pydantic AI run named a wrong file before its kill and was not scored.

Against real Sentry, with the real model, I planned seven kills in each framework (after actions
2, 4, 6, 8, 10, 12 and 13), on 25 December, with the guard published here (sha256
`ffefe3fa73df33e2...`). All 21 runs finished with a correct database after one revival,
nothing repeated and nothing missing. 20 were killed where planned. In the other, Sentry did not
confirm an intent, so the guard did not run the tool and the agent stopped itself. Log:
`results/guard-real-1225-134502.txt`. The shop is a local database, so no request can land late
in these runs. The same batch on 24 December, before the key was changed, ended the same way
(`results/guard-real-1224-220518.txt`).

Two batches earlier on 24 December, on an earlier `plug/guard.py`, repeated nothing either, but
stopped more often. In one, 20 of 21 finished after one revival and the last needed a second
(`results/guard-real-1224-150128.txt`). In the other, this machine's network was failing: 7 runs
stopped before their kill, and 5 revivals did not finish the job
(`results/guard-real-1224-135611.txt`).

The scripted tables in this section were made again on 25 December with the `plug/guard.py`
published here, and every count came out as before.

"Without the guard" above means starting the task again from nothing, which is not what
these frameworks recommend. Each has its own crash recovery (a LangGraph SQLite
checkpointer; DBOS with SQLite for the other two). Set up that way, and with a key in every
tool, it does as well as the guard while its state file survives:

| Recovery (same 14 kill points, scripted model; all three frameworks alike) | State file kept: wrong databases | State file lost: wrong databases |
|---|---|---|
| The framework's own, no idempotency key | 7 of 14 | 14 of 14 |
| With the tool call id as the key | 0 of 14 | 14 of 14 |
| With a key made from the step's position | 0 of 14 | 0 of 14 |
| `@guard`, no workflow engine or state file | 0 of 14 | 0 of 14 |

So if you run a workflow engine with a database that outlives the machine, and give your
tools keys, you do not need this. The step-position key ties the guard here only because
the scripted model repeats its calls exactly. Raw data: `results/recovery-1225-125306.json`.

### When the revived model does not repeat itself

Real models nearly do. In 126 restarts without the guard (DeepSeek V4.1 Flash; temperature 0
in LangGraph, the server's default in the other two) both runs took the same actions in the same
order, though 344 of 441 changelog entries came back in other words. In my other runs, one call
was different now and then. The table plays each such slip, and four I made up, with a scripted
model and the state file lost. It counts wrong databases out of 14 kills, by what the tools use
as the key. In brackets: the dead run made the slip, not the revived one.

| Slip | In real runs | The plan's step number | A count the tool keeps | The step's position | `@guard` |
|---|---|---|---|---|---|
| Words its entries differently | 344 of 441 entries | 0 | 0 | 0 | 0 |
| Skips rereading a file | 4 of 186 revived runs, 0 of 71 first runs | 0 (0) | 0 (0) | 6 (3) | 0 (0) |
| Names a file that does not exist, then the right one | 2 of the 371 runs where it would show | 0 (0) | 0 (0) | 6 (12) | 0 (0), stopped 13 (12) |
| Writes an entry twice | 1 of 557 runs | 0 (0) | 0 (0) | 1 (1) | 0 (0), stopped 1 (2) |
| Takes two steps in the other order | never | 0 | 0 | 2 | 0, stopped 3 |
| Leaves an entry out | never | 0 | 0 | 6 | 0, stopped 6 |
| Runs a script twice | never | 0 | 14 | 10 | 8, stopped 6 |
| Calls a script by another name | never | 0 | 8 | 0 | 0, stopped 8 |

The first four rows came out the same in all three frameworks; the rest ran in LangGraph. The 557
are the framework runs of 23 December with the real model, the killed run and its revival counted
apart. Six runs whose revival gave up waiting for Sentry are not in it, nor are the 63 runs of 24
December and the 21 of 25 December. 371 of the 557 are LangGraph or Pydantic AI, where a wrong file
name stops the run; the OpenAI Agents SDK just tells the model, which leaves no mark.
`python spike/real_drift.py` prints both counts and rewrites `results/drift-real-runs.json`.

- **Use a key from the job itself if there is one.** Here the model passes the plan's step
  number to each tool. It needs no trace, was never wrong and never stopped. My scripted
  model always passes the right number; I did not test a real one on this.
- **Do not use the step's position.** One call more or less moves every later step. Scripts
  run again, and entries nobody wrote count as "already done".
- **A count the tool keeps** (run, tool, file, how many times so far) needs no trace either.
  It takes a second try after a lost reply for a second action. `@guard`'s key is this count, with
  such a second try kept at its count. What its column shows beyond the count's is what the trace
  adds.
- **`@guard` turns a slip into a stop.** Only a script run twice by choice got past it. If the
  revived run slipped, one more revival without the slip finished every stopped run. If the
  dead run did, reviving again stops again, and a person has to look. Check arguments before
  `@guard`, not inside it: then a wrong file name is never recorded, and those 25 stops are
  gone.
- **Give `@guard` an `identity`.** Without one it compares the wording too, and would have
  stopped 113 of those 126 restarts. With `identity=("path",)` all 126 finish.

With its state file kept, a framework does not ask the model about the past again, so a slip
there does no harm (0 of 14, tried with the skipped read). The two real runs that named a
wrong file ended there; here the model is told and tries again. Raw data:
`results/drift-1225-122516.json` and `results/drift-real-runs.json`.

```bash
pip install -r requirements-frameworks.txt
python spike/frameworks.py          # add --real, with MODEL_API_KEY, for a real model
python spike/recovery.py            # the frameworks' own recovery; about 14 minutes
python spike/drift.py               # the same with a model that slips; about half an hour
python spike/real_drift.py          # how often the real runs slipped
```

## What is here

| Path | What it is |
|---|---|
| `plug/coder.py` | A small coding agent (DeepSeek V4.1 Flash, four tools) traced by hand with the Sentry SDK |
| `plug/world.py` | The shop's database, and the release plan the agent carries out |
| `plug/revive.py` | Brings a dead run back and continues it in a new, linked trace of the same conversation |
| `plug/guard.py` | The drop-in fix: one decorator |
| `plug/killtest.py` | The crash test, for any agent |
| `plug/shop.py` | The shop as its own service, with a read-only record of each run |
| `plug/demo.py` | A local page with a kill button |
| `examples/agent.py`, `examples/check.py` | A toy agent and its check, for trying the crash test |
| `examples/framework_agents.py` | The plan as an agent in three frameworks |
| `spike/sweep.py` | Kills every version at every step. No model, no Sentry account |
| `spike/trials.py` | Random kills with the real model against real Sentry |
| `results/` | Raw results of the runs |

The release plan has seven steps and one of them is there on purpose: the loyalty bonus
runs twice, once per sale. Refusing every repeated call gets the database wrong.

## The versions

| `--arm` | What it does before and after a side effect |
|---|---|
| `stock` | Ordinary tracing |
| `stop-handler` | Ordinary tracing, and exits cleanly on SIGTERM so the SDK can send |
| `flush` | Sends spans as soon as a tool returns |
| `detect` | Also sends a `tool_intent` span first; on revival, stops and asks if it cannot tell |
| `intent-only` | One send per side effect: the intent span, whose id is the idempotency key |
| `full` | The intent span and key, plus the send after the tool |
| `named` | The intent span as in `full`. The key names the action: the run, the tool, the file and how many such calls are done |
| `request-key` | Ordinary tracing, key made from the call's arguments |
| `journal` | A local file, written to disk before acting. The usual alternative to a trace |

## Run it

```bash
python -m unittest discover tests      # no accounts needed; two "expected failures" are normal
python spike/sweep.py                  # about 6 to 8 minutes
```

There are 170 tests. They take 8 to 10 minutes with `requirements-frameworks.txt` installed.
Without it those for the frameworks are skipped, and the rest took a little over 2 minutes on Linux.

To run against Sentry and a model, set:

| Setting | Meaning |
|---|---|
| `SENTRY_DSN` | Where spans are sent |
| `SENTRY_ORG`, `SENTRY_AUTH_TOKEN` | Used to read the conversation back |
| `MODEL_API_KEY` | Key for the model server |
| `PLUG_SHOP` | Optional: the address of `python -m plug.shop`, so the shop outlives the agent's machine |
| `MODEL_URL`, `MODEL` | Any OpenAI-compatible server; defaults to OpenCode Go and `deepseek-v4.1-flash` |

```bash
python -m plug.coder --run-id demo-1 --arm full     # kill it whenever you like
python -m plug.revive --run-id demo-1 --arm full
```

Tracing must be at 100% with message content captured, or there is nothing to rebuild from.

## Kill-point sweep

Every version killed at every named point, with a scripted model that answers at once.
That is the worst case for tracing: the SDK's own five-second send never gets to run.

| Version | Kills | Wrong databases |
|---|---|---|
| `stock` | 51 | 48 |
| `stop-handler` | 51 | 48: a hard kill sends no signal to handle |
| `flush` | 51 | 14 |
| `detect` | 79 | 0 of the 37 that finished; 42 paused for a person, 40 of them with work still to do |
| `intent-only` | 79 | 0 |
| `full` | 79 | 0 |
| `named` | 79 | 0 |
| `request-key` | 49 | 49, all from the step meant to run twice being skipped |
| `journal` | 51 | 0 |

Raw data: `results/sweep-1225-121611.json`, made with the code published here.

## Random kills with the real model

DeepSeek V4.1 Flash against real Sentry on Linux, hard process kills at a random moment
between 5 and 90 seconds, the same kill times for every version. Runs that finished
before their kill time are not counted.

| Version | Killed runs | Wrong databases | Runs that repeated something |
|---|---|---|---|
| `stock` | 39 | 17 | 29 |
| `flush` | 39 | 5 | 6 |
| `intent-only` | 39 | 0 | 0 |
| `full` | 39 | 0 | 0 |
| `journal` | 40 | 0 | 0 |
| `named`, run later | 40 | 0 | 0 |

`named` was run on 25 December, on the same 40 kill times, on the code published here
(`results/trials-1225-134513.json`, source hash `f34094a8...`). All 40 were killed and revived, and
none stopped for a person. The shop here is a local database the agent writes itself, so no request
can land late: these runs show that the new key breaks nothing, not that it closes the late-request
hole. The counts and notes below are about the 200 runs of 24 December.

What Sentry held when the agent died, for the versions whose record is the trace, from
`results/evidence-1224/check.py`. "On record" is a finished tool span, or an intent span. "In
flight" is an action that had landed when the tool had not answered yet; with so few, 8 of 8 is
not a rate:

| Version | Actions on record | Traces left short | Action in flight, on record |
|---|---|---|---|
| `stock` | 216 of 248 | 29 of 39 | 0 of 14 |
| `flush` | 212 of 218 | 6 of 39 | 0 of 5 |
| `intent-only` | 240 of 240 | 0 of 39 | 8 of 8 |
| `full` | 222 of 222 | 0 of 39 | 8 of 8 |

- 200 runs were started and 196 reached their kill time. One of the four that did not is a
  `full` run that stopped itself: Sentry had not confirmed its first intent after 10
  seconds, so no action was taken. That is the price of checking.
- No killed run lost a step, and no revival failed or stopped to ask a person. Being able to stop
  and ask is newer than these runs.
- 0 of 39 puts the true rate of repeats below 7.4% with 95% confidence, not at zero.
- A confirmed send cost 0.23 to 0.26 s (median) and about 1 s at the 95th percentile. At
  the kill, those versions had done 5.7 to 6.2 actions per run against 6.4 for `stock`.
- Revival took a median of 3.7 to 4 minutes, about two thirds of it waiting for Sentry. The
  local journal took about 1 minute.
- The kill times were written to a file before any run started.
- These runs, and the 60 with a stop signal, used earlier versions of `plug/`: source hash
  `fccec0cc...` for the 200 and `ccae40bb...` for the 60, as recorded in the result files. Since
  the 200, the agent (`coder.py`) has only gained the stop-handler version and the `named` version,
  and the function that sends the intent and waits for Sentry is unchanged, though `plug/guard.py`
  now also wraps the SDK's `start_span`. How a run is revived (`revive.py`), the shop
  and `@guard` have changed, and I did not repeat those 260 runs on the published code. Only the 40
  `named` runs above were made on it.
- An earlier batch of 200, from 22 December, is in `results/trials-full-200.json` and is not used
  here. It agrees on the main result: ordinary tracing repeated something in 24 of 36 killed runs,
  the two versions with an intent span in 0 of 79. Its totals differ elsewhere: `stock` left 17
  wrong databases of 36, `flush` 2 of 37 with 7 repeating, and `journal` 1 of 36, a run whose
  revival failed and left four actions undone.

Raw data: `results/trials-1224-200.json`.

## Sentry's own integrations, unmodified

The OpenAI Agents SDK, Pydantic AI and LangGraph with Sentry's stock integrations: no guard, no
flush, no revival. Each run was stopped at a random moment, and the shop's record was compared
with the tool spans real Sentry held.

| Stopped with | Runs | Trace missed at least one action | Actions missed |
|---|---|---|---|
| `SIGKILL` | 60 | 49 | 58 of 440 |
| `SIGTERM`, no handler | 30 | 26 | 34 of 190 |
| Not stopped | 3 | 0 | 0 of 42 |

A short trace missed one or two actions, in one run three, and the last action was always among
them. Every tool span that Sentry accepted could be read back: the missing ones were never sent.

One to look at: `stock-1224-144449-langgraph-sigkill-11`, trace
`3ba77b3d732643139e9c90cd7ee9b6a0`. Sentry holds three actions, the shop five. The last one, a
price rise, is nowhere in the trace.

- "Missed" means no finished tool span. For 17 of the 58, and 13 of the 34, Sentry did hold the
  model asking for the action, which says what the agent was about to do, not that it did it.
- Linux, plain Python processes, sentry-sdk 3.1.0. The model is scripted, paced to the real
  model's measured latency (median 2.31 s). Kill times were drawn between 10 and 55 seconds and
  written down first. The three frameworks share them, so the runs are not independent.
- This is the second round. A network fault on my machine spoiled the first, which came out
  higher (55 of 60 and 28 of 30) and is not used: `results/stock-integrations-1224-135935.json`.
- In the second round one network probe was slow. Without the 9 `SIGTERM` runs it overlapped,
  the count is 20 of 21.
- The agents, tools and shop are mine. The test script wraps the SDK's transport to note what was
  sent; it does not change it.
- It is not a comparison of the frameworks.

```bash
python spike/stock_integrations.py trials    # Linux, with the Sentry settings above
```

Raw data: `results/stock-integrations-1224-144449.json` and
`results/stock-integrations-controls-1224-135500.json`.
To recount from the spans Sentry held and the shop's records, with plain Python:
`python results/evidence-1224/stock-integrations/check.py`.

## What I got wrong on the way

- **The key was in a custom span attribute.** Sentry's conversation API does not return those,
  and six of six revivals gave up. The span's own ID always comes back.
- **The key was made from the call's arguments.** Then the script meant to run twice ran once.
- **Every span was taken to be finished.** A clean stop also sends the call it cut off, with no
  output, and revival crashed on it.
- **`@guard` gave a retry a new key** when a framework had given up on a slow tool, and a call
  cancelled while it was being announced left a false record. Both are fixed.
- **`@guard` took a new action for a retry** after a lost reply, and skipped it. If the agent has
  done another guarded action in between, it now stops with `Ambiguous`. If it has not, the old
  key is still reused; a step number in `identity` avoids that.
- **Revival waited only for the newest key.** With calls side by side, an earlier one can land
  last, and it was repeated in a local test. It now waits for every key the service holds.
- **An intent that turned up late went unnoticed** when a revival had already gone on without it.
  Two intents with one number then stopped with `Incomplete`. Now that the key names the action, a
  step announced again by a revival is one action, and other pairs still stop. Reading the code had
  not shown me all such gaps; random kills on a simulated Sentry, not the real one, helped to find
  them. The tests are in `tests/test_guard_gaps.py`.
- **`@guard`'s key was the intent span's ID.** Sentry accepts a span before it can be read back: in
  the 200 runs above, the dead run's spans showed up 48 to 162 seconds after the revival
  began to ask (median 95). A replacement that could not read the last intent made a new key, and
  a request of the dead run still on its way would have landed under the old one. The key now names
  the action, so both carry the same one. Sentry is asked what was announced, not which key to use.
- **`@guard` could read the wrong tool's span** when a framework called tools side by side in one
  turn. An action could be skipped or done twice. It now tracks the open tool spans, and stops with
  `Ambiguous` if they disagree. The tests are in `tests/test_side_by_side.py`.

The 21 runs of the evening of 24 December against real Sentry were made before the last two fixes.

## What this does not claim

- Sentry is not a durable store. The arms that announce first, and `plug/guard.py`, wait for
  Sentry to accept the span and stop if it does not. The other arms of `plug/coder.py` act
  without any confirmation from Sentry: `flush` calls `flush()` after a tool, which confirms
  nothing, and the rest leave sending to the SDK.
- A span can show up in Sentry many minutes late. With `intent-only` and `full`, revival
  waits for the record of every action the shop saw, and stops for a person if one never
  comes. The other arms can only wait for quiet, which is a guess.
- A local journal or a workflow engine is the right tool for recovery when you have one.
  The journal does as well here; it is lost with the disk.
- The idempotency key is what makes a repeat harmless. With `@guard` and `named` it is worked out
  from the job, and the trace records what was announced.
- `intent-only` and `full` still take the key from the trace. If the dead run's request were still
  on its way when the replacement acted, and its intent not yet readable, the action would be done
  twice. It did not happen in the 97 killed runs of those two versions (78 hard kills, 19 stop
  signals), but a local test produces it: one of the suite's two expected failures.
- Sentry's data scrubbing can rewrite stored content: a run of digits that looks like a card
  number comes back as `[creditcard]`, and a revived agent would not know.

## Third-party parts

The code here is under the MIT licence in `LICENSE`. The two fonts in `site/fonts`, Bricolage
Grotesque and IBM Plex Mono, are under the SIL Open Font License, in the files beside them. The
demo video was made with Remotion, which has a licence of its own, and its narration with the
Kokoro voice model. Neither is part of this repository.
