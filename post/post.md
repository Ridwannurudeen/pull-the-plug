---
title: I killed my AI agent and revived it from its Sentry trace. One step was missing, and a $28 lamp now costs $2,642.
published: false
tags: devchallenge, sentrychallenge, ai, python
cover_image: https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/cover.png
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

I killed my AI agent nine seconds into a job, then started a replacement that knew only what the first had reported to Sentry. It finished the job and wrote: "All 7 plan steps ran once each..."

They hadn't. One step, turning dollars into cents, had already run before the kill. Its record never reached Sentry, so the replacement ran it again. A lamp that should cost $27.90 is on sale for **$2,641.50**.

On Monday morning a customer writes to the shop's owner, Milo. The lamp she wanted costs more than her rent, so she bought one elsewhere. Milo opens the agent's report. It says every step ran once.

*(Milo, the customer and the lost sale are invented, as an illustration. The run, the report and the price are real, from my test shop. The lamp started at $24.00. Converted to cents twice it became $2,400, and the plan's 10% rise and $1.50 fee made that $2,641.50.)*

![Sentry's timeline. Five rows of the dead run end with the model asking for run_script. Below them, the replacement runs that script](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-01.png)
*This is the trace, the agent's step-by-step record in Sentry. In the purple row, the dead agent asks to run the price script. Nothing shows it ran. It had. Unaware, the replacement below ran it again.*

![Did the script run before the kill? Sentry's trace can't say: it ends at the request. The shop's record says yes. So the replacement ran it again, and a $27.90 lamp now costs $2,641.50. Killed runs that did an action twice: ordinary tracing 29 of 39, 17 with a wrong database, 12 still right; sending after each tool 6 of 39, 5 wrong; announcing, then acting 0 of 39; plus a key from the job 0 of 40](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/three-seconds.png)
*Top: one real run of my agent. Below: hard kills (`kill -9`: the process gets no last word) with a real model and real Sentry; the last row was run a day later, at the same kill times.*

What I measured, on real Sentry:

- **My agent, ordinary tracing:** in 29 of 39 killed runs, the agent had done something its trace doesn't show. All 29 replacements did it again, and 17 left a wrong database.
- **Three agent frameworks with Sentry's own integrations:** 49 of 60 killed runs left the same gap. These were the OpenAI Agents SDK, Pydantic AI and LangGraph. Scripted replies stood in for the model.
- **The fix, one small span (one row of the trace) sent before each action:** 0 of 39 traces missed a step, and nothing was done twice. It cost a median 0.26 s per action.

Sentry lost nothing it had accepted. The missing steps died with the agent, unsent. On the way I also found a bug in Sentry's Python SDK and [filed it with a reproduction](https://github.com/getsentry/sentry-python/issues/8629).

## What I Built

**The agent** runs a release plan of one-off data scripts on a shop's database: read one, run it, write a changelog line. One of its seven steps is a deliberate repeat, so refusing every repeat would be wrong. It runs on DeepSeek V4.1 Flash, an open-weight model, through OpenCode Go, in my own Python loop.

**The crash test** kills it, rebuilds the conversation from what Sentry holds, and lets a new process continue. A tool request with no result in the trace gets run. Then I compare the trace with the shop's own record. If the shop recorded an action the trace doesn't show, I call it a short trace.

I ran 200 jobs: five versions of the agent, each at the same 40 random kill times. 196 were killed; the other four ended first. For another 60 I used a deploy's stop signal, with a hard kill 10 seconds later. That stopped 58.

First runs: 22 December (`results/sweep-1222-165939.json`).

**The shop** is mine too. It records every action. A request can carry an idempotency key, a receipt number the shop accepts once.

## Demo

{% embed https://www.youtube.com/watch?v=lApxKzgprpk %}

*2:55. The real kills are at 0:45 (without the fix) and 0:56 (with it); the first Sentry screen is at 1:18.*

**[Replay the 39 recorded kills in your browser](https://ridwannurudeen.github.io/pull-the-plug/)**, no install or login.

Or pull the plug yourself, in a Python 3.12 virtual environment, with no account (scripted model, local stand-in for Sentry):

```bash
pip install -r requirements.txt
python -m plug.demo --offline
```

Open `http://127.0.0.1:8765`, start a run, and wait for its first action before you pull.

## Code

{% embed https://github.com/Ridwannurudeen/pull-the-plug %}

To check my main numbers, run `python results/evidence-1224/check.py` (260 runs) and `python results/evidence-1224/stock-integrations/check.py` (the 90 framework runs).

## How I Traced My Agent with Sentry

### Five things Sentry taught me

*In the pictures, `chat` rows are model calls with their tokens and cost, and wrench rows are tool calls.*

**1. A span is sent when it ends, in batches about every five seconds.** A tool still running has nothing in Sentry. Neither does one that finished after the last batch left. That is why the first picture has no row for the dead agent's script.

**2. A hard-killed run can't say that it died.** The span for the whole run, `invoke_agent`, never arrives: none of the 39 killed runs with ordinary tracing had one. Of the runs that got a stop signal and handled it, 17 of 19 did.

![Sentry's timeline of the lamp run's conversation: 23 model calls, 2 traces, 0 errors. Five rows, then a coder row with the replacement's calls under it, starting with run_script on prices_to_cents.sql](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/sentry-dead-run.jpg)
*The lamp run's timeline in Sentry. The first five rows are the dead run, with no parent row. The `coder` row is the replacement's `invoke_agent` span, and its calls sit under it, starting with the script that had already run. (Purple here is just the selected row.)*

So something has to notice the silence. My worker version keeps a Sentry Crons check-in open while it works:

![A Sentry issue titled "Cron failure: agent-runs". The reason given is that a timeout check-in was detected](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-08.png)
*A run that was killed and never replaced. Its check-in timed out, and Sentry raised this issue about three minutes after the check-in opened. I tried this once on real Sentry, with a scripted model.*

**3. Accepted is not readable.** Sentry accepted a span in a median 0.26 s. A replacement that started asking for the dead run's spans saw the first ones after a median 95 s (48 to 162 s in the 200 runs, and once 11 minutes in a later one).

**4. The conversation API doesn't return custom span attributes.** At the start I kept the shop's key in one, and six of six revivals gave up. A span's own ID always comes back, so I used that.

![The fixed run in Sentry. The dead run now ends with a tool_intent run_script row, ID 9265412cd07913ff](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-04.png)
*A run with the fix, killed at the same moment as the lamp run. The dead run (trace `a508579b52ac4859923b585a36bdb26f`) ends with my announcement span, `tool_intent`. Its ID, on the right, is the key in the shop's one record of that script. The `run_script` below only notes the shop's answer.*

**5. On Windows, the SDK can skip a send.** With Python 3.12, in a test without a network, it skipped 39 of 175 of those five-second sends. A kill can then lose about 11 seconds of finished spans instead of 5.5. The SDK's timer asks a clock that moves in 15.6 ms steps whether five seconds have passed, and about one time in five the answer is "not yet". On Linux it skipped none of 107, and the kills in this post ran on Linux. The issue I filed has the cause and a small change that brought it to 0 of 107.

### How I set it up

I used `sentry-sdk` 3.1.0, sampled every trace and wrote the spans by hand.

| Span | What it holds | What I used it for |
|---|---|---|
| `invoke_agent` | The whole run | Spotting a dead run: after a hard kill it never arrives |
| `chat` | Messages, tokens, model | Rebuilding the agent's memory |
| `execute_tool` | Tool, arguments, result | Knowing what was finished |
| `tool_intent` (mine) | Tool and arguments, sent *before* the tool runs | Knowing what was about to be done |

In this test Sentry is not only watched. After a kill, the replacement's whole memory is the conversation Sentry returns, and with the fix no action starts until Sentry has accepted the span that announces it. (That is my crash test, not advice to recover agents from traces.)

**The job's ID is the conversation ID,** so a new process can find it. **A revival is a new trace in the same conversation,** with a span link back to the dead one.

## What the Traces Showed

### How it performs: latency, tokens, cost

![Sentry's AI agents view: model calls, duration, tokens and cost](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-09.png)
*Sentry's view of 4,558 model calls: 4,544 from the 200 runs, replacements included, and 14 from trial runs just before. There were no errors. A call took 2.80 s on average and 4.76 s at the 95th percentile. Together they used 7.44 million tokens, which Sentry prices at $0.172. My model gateway's own meter counted about $0.96 for the 200 runs, because its prices are higher.*

The first row below covers only the 1,589 calls Sentry held from before a kill, which `check.py` recounts.

| | Median | 95th percentile |
|---|---|---|
| One model call | 2.31 s | 4.56 s |
| Tokens, one job (killed and resumed) | 38,072 | 42,147 |
| The fix, per action | 0.26 s | 1.03 s |
| Reviving a run and finishing the job | 3.7 min | 4.6 min |

### What went wrong: the step ran, but its record died with the agent

The lamp's script had answered. Its span was waiting in memory when the process died:

![Two runs killed at the same moment. Ordinary tracing: the script's span misses the last batch. With the fix: the announcement reaches Sentry before the script runs](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/timeline.png)
*Top: the lamp run, `stock-1224-094915-9` (dead trace `314a161ed683492e941e4af5c50c491c`). Bottom: `intent-only-1224-094915-9`, the same kill time with the fix.*

That's normal, not a bug. A span is recorded after its step ends, and the Python SDK sends them in batches about every five seconds. That leaves two blind spots: the tool is **still running**, or it **has answered** but the batch hasn't left. Nothing tells you: no span in my agent's 39 dead traces was marked as failed.

### 29 of 39 traces missed a step. Announcing first: 0 of 39

"On record" means Sentry held the action's finished tool span, or a span announcing it.

| After a hard kill | Runs with a short trace | Actions on record |
|---|---|---|
| Ordinary tracing | 29 of 39 | 216 of 248 |
| Sending after each tool | 6 of 39 | 212 of 218 |
| Announcing first | **0 of 39** | **240 of 240** |

Announcing first should win by design; the test was real kills.

An announcement doesn't prove the action happened: of 242 announcements, 2 were for actions that never ran. So the trace names the last *announced* action, and the shop's record, under the same ID, says whether it happened.

### It isn't my agent: Sentry's own integrations, 49 of 60

I killed each of the three frameworks at the same random moments, Sentry's integrations untouched, and compared each trace with the shop's record. No replacement ran. Of 60 hard-killed runs, **49 left a short trace**. With a plain stop signal it was 26 of 30. Usually one or two actions were missing, always including the last. Sentry lost nothing it had accepted.

In one killed LangGraph run, trace `3ba77b3d732643139e9c90cd7ee9b6a0`, Sentry holds three actions, the shop five. The last, a price rise, is nowhere in it.

![Sentry's waterfall of a killed LangGraph run: three execute_tool rows. The shop recorded five actions](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-10.png)
*LangGraph with Sentry's own integration, hard kill. Every row Sentry has for this run.*

*(Real Sentry; a scripted model at the real one's pace; kills between 10 and 55 seconds; no stop handler. A network fault spoiled a first, higher round, not counted here.)*

### What it cost: 29 runs repeated a step, 17 broke the data

In my own agent, the runs with a short trace were exactly the runs that repeated an action. With ordinary tracing that was 29 of 39, and 17 ended with a wrong database. None of the 29 final reports mentions a repeat, so nothing would have warned Milo.

![Every killed run by kill time. Ordinary tracing: 29 of 39 repeated, 17 wrong. Sending after each tool: 6 of 39, 5 wrong. Announcing first, with or without sending after: 0 of 39 each. A local log file: 0 of 40](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/results.png)

The local log file did as well and is simpler, but usually dies with its container.

### How I fixed it: tell Sentry before you act

**First try: report right after each action.** Flushing after every tool call left 6 traces short, not 29. A working tool has no finished span to send.

**Second try: announce each action first.** The agent sends a tiny `tool_intent` span and acts only once Sentry has accepted it. The span's own ID goes to the shop as an idempotency key, by which it knows a repeat. In the killed runs, nothing was done twice. The picture under lesson 4 shows one of them.

**Third try: take the key from the job, not from the trace.** If the dead run's last request is still on its way and its announcement can't be read yet, the replacement sends the same action under a new ID, and it happens twice. So I now build the key from the job's ID, the tool, the arguments that identify the action, and how many such calls came before, much as [workflow engines name their steps](https://docs.temporal.io/activity-definition). A replacement works out the same key without reading anything.

For agent frameworks it's a decorator:

```python
from plug.guard import current_key, guard

@guard(identity=("customer",))
def send_credit(customer, note):
    shop.send_credit(customer, note, idempotency_key=current_key())
```

I tried it in the three frameworks, seven runs each, with real Sentry and the real model. All 21 ended with a correct database after one restart, nothing repeated or missing. (I killed 20; one stopped itself when Sentry confirmed nothing.) My agent's new version also came through 40 more real kills with nothing repeated or lost.

### Three things to do on Monday

With the fix, Milo's trace ends with the last action the agent announced. Whether it happened is for the shop's record to say: done, once. The lamp costs $27.90.

1. **Handle the stop signal and exit.** One line of Python; the SDK then sends what it holds. In my stop-signal runs, short traces went from 13 of 20 to 5 of 19.
2. **Announce each action.** Start a span with the tool and its arguments, end it, flush, then act. If you can, check that Sentry accepted it.
3. **Take the key from the job itself,** never from the trace: an order number, say. Or use a workflow engine that keeps its state, with a key in every tool. In my scripted tests, the plan's own step number as the key left no wrong database. Nor did three frameworks' own recovery with a key in every tool, as long as its state file survived. My decorator is for when you have neither.

### What this doesn't solve: 0 of 39 is not "never"

- 0 of 39 puts the true rate below 7.4% with 95% confidence, not at zero.
- Without Sentry's receipt within 10 seconds, the action doesn't run. That stopped one of my agent's 120 hard-kill runs with the fix, and one of the 21 framework runs.
- A replacement must wait for Sentry. The 95 seconds in lesson 3 is only until the first spans appear. My code then waits until no new span has come for 60 seconds. The whole wait was a median 2.5 minutes and at most 3.5 in the 200 runs, and 12 to 18 minutes in three later ones (from my own logs, not published).
- Without keys, or a way to ask the service, the trace only tells you where to look.
- The decorator can stop and wait for a person, for example when a replacement makes a new call to a tool before repeating the announced ones. I replayed the slips real runs had made, with a scripted model, and no database ended wrong. But when the model named a file that doesn't exist, the decorator stopped in up to 13 of 14 kills.
- The key from the job stops a repeat, but it can't say what the dead run was about to do. That still takes the announcement.
- That key is also the newest part and the least tested. In 60 real kills with it, no request could land late, because the shop there is a local database. Only local tests, with a simulated shop, have shown the late request: the second try does it twice, and the new key refuses it. In the 260 runs, the versions with the fix used the span's ID as the key. The replay and the offline demo still do.
- The decorator has gaps of its own; the README lists each case.

[Dagger restored agents from traces](https://github.com/dagger/dagger/pull/14298) before I did.

## Traces and Screenshots

The Sentry screens above show the dead run (close up and in full), the overdue check-in, the fixed run, the model calls and a LangGraph run. The replacement also opens an issue for the dead run:

![The Sentry issue "Agent run died and was revived; last announced action: run_script", tagged with the conversation and the dead trace](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-07.png)

## Bonus

**Conversations** was the whole experiment: death and second life on one page (the first picture).

**Broken tool calls.** Mine had no error and no span. With announcements, look for an intent with no tool call after it.

**Wasted tokens.** Almost none: a killed and resumed job took a median of 38,072; three runs never killed took 36,080 to 39,088.

When one of your agents dies halfway, how do you find out what it had already done?

*This article was created with the help of AI, and so was the code behind it.*
