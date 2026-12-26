---
title: I killed my AI agent and revived it from its Sentry trace. One step was missing, and a $24 lamp now costs $2,642.
published: false
tags: devchallenge, sentrychallenge, ai, python
cover_image: https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/cover.png
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

I killed my AI agent nine seconds into a job. Then I started a replacement that knew only what the first had reported to Sentry. It finished the job and wrote: "All 7 plan steps ran once each..."

That was wrong. One step, turning dollars into cents, had already run before the kill. Its record never reached Sentry, so the replacement ran it again. A lamp that should cost $27.90 is on sale for **$2,641.50**.

On Monday morning a customer writes to Milo, who owns the shop. The lamp she wanted costs more than her rent, so she bought one elsewhere. Milo opens the agent's report. It says every step ran once.

*(I made up Milo, the customer and the lost sale, as an illustration. The run, the report and the price are real, from my test shop. The lamp started at $24.00. Converting it to cents twice made it $2,400. Then the plan's 10% rise and $1.50 fee made it $2,641.50.)*

> **In short** (measured on real Sentry)
>
> - **The problem:** after a hard kill (`kill -9`: the process gets no last word), 29 of 39 traces from my agent's ordinary tracing were missing an action it had done. All 29 replacements did it again. 17 left a wrong database.
> - **Not only my agent:** with Sentry's own integrations for the OpenAI Agents SDK, Pydantic AI and LangGraph, 49 of 60 killed runs had the same gap (scripted replies in place of the model).
> - **The fix:** before each action, send Sentry one small span (one row of the trace) that announces it. The shop gets that span's ID and refuses a repeat. 0 of 39 traces missed a step, and nothing was done twice. It cost a median 0.26 s per action.
> - **The simple option:** a local log file did as well on one machine, but it usually dies with its container.
> - **One picture:** the first one below. The dead run ends at a request for `run_script`, here the dollars-to-cents step. The replacement runs it again.

![Sentry's timeline. Five rows of the dead run end with the model asking for run_script. Below them, the replacement runs that script](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-01.png)
*This is the trace, the agent's step-by-step record in Sentry. The purple row is the dead agent's request. Nothing shows the script ran, but it did.*

![Did the script run before the kill? Sentry's trace can't say: it ends at the request. The shop's record says yes. So the replacement ran it again, and a $27.90 lamp now costs $2,641.50. Killed runs that did an action twice: ordinary tracing 29 of 39, 17 with a wrong database, 12 still right; sending after each tool 6 of 39, 5 wrong; announcing, then acting 0 of 39; plus a key from the job 0 of 40](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/three-seconds.png)
*Top: one real run of my agent. Below: hard kills with a real model and real Sentry. The last row ran a day later, same kill times.*

Sentry lost nothing it had accepted. The missing steps died with the agent, unsent. I also found a bug in Sentry's Python SDK and [filed it with a reproduction](https://github.com/getsentry/sentry-python/issues/8629).

## What I Built

**The agent** works through a release plan of one-off data scripts on a shop's database. It reads one, runs it and writes a changelog line. One of its seven steps is a repeat on purpose, so blocking every repeat would be wrong. It runs on DeepSeek V4.1 Flash, an open-weight model, through OpenCode Go, in my own Python loop.

**The crash test** kills it, rebuilds the conversation from what Sentry has, and lets a new process continue. A tool request with no result in the trace gets run. Then I compare the trace with the shop's own record. If the shop recorded an action the trace doesn't show, I call it a short trace.

I ran 200 jobs: five versions of the agent (`stock`, `flush`, `intent-only`, `full` and `journal`, explained in a table below), each at the same 40 random kill times. 196 were killed and four ended first. For another 60 I used a deploy's stop signal, with a hard kill 10 seconds later. That stopped 58.

First runs: 22 December (`results/sweep-1222-165939.json`).

**The shop** is mine too. It records every action. A request can carry an idempotency key, a receipt number the shop accepts once.

## Demo

{% embed https://www.youtube.com/watch?v=lApxKzgprpk %}

*2:55. The real kills are at 0:45 (without the fix) and 0:56 (with it). The first Sentry screen is at 1:18.*

**[Replay the 39 recorded kills in your browser](https://ridwannurudeen.github.io/pull-the-plug/)**, no install or login.

Or pull the plug yourself in a Python 3.12 virtual environment, no account needed (scripted model, local stand-in for Sentry):

```bash
pip install -r requirements.txt
python -m plug.demo --offline
```

Open `http://127.0.0.1:8765`, start a run, and wait for its first action before you pull.

## Code

{% embed https://github.com/Ridwannurudeen/pull-the-plug %}

To check my main numbers, run `python results/evidence-1224/check.py` (260 runs) and `python results/evidence-1224/stock-integrations/check.py` (the 90 framework runs).

## How I Traced My Agent with Sentry

### How I set it up

I used `sentry-sdk` 3.1.0, sampled every trace and wrote the spans by hand.

| Span | What it holds | What I used it for |
|---|---|---|
| `invoke_agent` | The whole run | Seeing whether a run ended |
| `chat` | Messages, tokens, model | Rebuilding the agent's memory |
| `execute_tool` | Tool, arguments, result | Knowing what was finished |
| `tool_intent` (mine) | Tool and arguments, sent *before* the tool runs | Knowing what was about to be done |

After a kill, the replacement remembers only the conversation Sentry returns. (That is my crash test, not advice to recover agents from traces.)

Sentry groups traces that carry the same **conversation ID**. I use the job's ID, so a new process can find the dead run. A revival is a new trace in the same conversation, with a span link back to the dead one.

The versions I compare ("key" is the idempotency key sent to the shop):

| Version | In the repo | What it does |
|---|---|---|
| Ordinary tracing | `stock` | Leaves sending to the SDK |
| Stop handler | `stop-handler` | The same, but exits on a stop signal so the SDK can send |
| Sending after each tool | `flush` | Sends spans as soon as a tool returns |
| Announcing first | `intent-only` | Sends `tool_intent`, waits until Sentry accepts it, then acts. Its span ID is the key |
| Announcing, and sending after | `full` | Both: announces first, and sends after |
| Job key | `named` | Like `full`, but the key comes from the job |
| No key | `detect` | Like `full` without a key. Stops for a person if it can't tell |
| Key from arguments | `request-key` | Ordinary tracing, with a key made from the call's arguments |
| Local log file | `journal` | Writes to disk before acting, and recovers from that file, not the trace. The key is the tool call's ID |

### Five things Sentry taught me

**1. A span is sent when it ends, in batches about every five seconds.** So two kinds of step are missing after a kill: a tool **still running**, and one that **has answered** but whose batch hasn't left.

**2. A hard-killed run can't say that it died.** None of the 39 killed runs with ordinary tracing had an `invoke_agent` span. Of the runs that handled a stop signal, 17 of 19 did.

![Sentry's timeline of the lamp run's conversation: 23 model calls, 2 traces, 0 errors. Five rows, then a coder row with the replacement's calls under it, starting with run_script on prices_to_cents.sql](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/sentry-dead-run.jpg)
*The lamp run in full. The first five rows are the dead run (wrenches are tool calls). The `coder` row is the replacement's `invoke_agent` span. (Purple is just the selected row.)*

So something has to notice the silence. The container version of my agent keeps a Sentry Crons check-in open while it works:

![A Sentry issue titled "Cron failure: agent-runs". The reason given is that a timeout check-in was detected](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-08.png)
*This run was killed and never replaced. Sentry raised this issue about three minutes after the check-in opened. I tried it once on real Sentry, with a scripted model.*

**3. Accepted is not readable.** Sentry accepted a span in a median 0.26 s. A replacement that started asking for the dead run's spans saw the first ones after a median 95 s (48 to 162 s in the 200 runs, and once 11 minutes in a later one).

**4. The conversation API doesn't return custom span attributes.** At the start I kept the shop's key in one, and six of six revivals gave up. A span's own ID always comes back, so I used that.

![The fixed run in Sentry. The dead run now ends with a tool_intent run_script row, ID 9265412cd07913ff](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-04.png)
*A run with the fix, killed at the same moment as the lamp run. The dead run (trace `a508579b52ac4859923b585a36bdb26f`) ends with `tool_intent`. Its ID, on the right, is the key in the shop's one record of that script. The replacement's `run_script` below only notes the shop's answer.*

**5. On Windows, the SDK can skip a send.** With Python 3.12, in a test without a network, it skipped 39 of 175 of those five-second sends, because its clock moves in 15.6 ms steps. A kill can then lose about 11 seconds of finished spans instead of 5.5. On Linux, where I ran all the random kills, it skipped none of 107. The issue I filed has a small change that brought Windows to 0 of 107.

## What the Traces Showed

### How it performs: latency, tokens, cost

![Sentry's AI agents view: model calls, duration, tokens and cost](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-09.png)
*Sentry's view of 4,558 model calls: 4,544 from the 200 runs, replacements included, and 14 from trial runs just before. No errors. A call took 2.80 s on average and 4.76 s at the 95th percentile. Sentry prices the 7.44 million tokens at $0.172. My model gateway's meter, with higher prices, counted about $0.96 for the 200 runs.*

The first row below covers only calls made before a kill: the 1,589 that Sentry had. `check.py` recounts them.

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

This is lesson 1, not a bug. Nothing warns you: no span in my agent's 39 dead traces was marked as failed.

### 29 of 39 traces missed a step. Announcing first: 0 of 39

"On record" means Sentry had the action's finished tool span, or a span announcing it. So 0 of 39 doesn't mean complete traces: 24 of them still lacked the finished tool span of the last action.

| After a hard kill | Runs with a short trace | Actions on record |
|---|---|---|
| Ordinary tracing | 29 of 39 | 216 of 248 |
| Sending after each tool | 6 of 39 | 212 of 218 |
| Announcing first | **0 of 39** | **240 of 240** |

Announcing first should win by design. The test was real kills.

**Which code and key:** the 200 jobs and the 60 with a stop signal used earlier code. The recovery and the shop have changed since, and I did not repeat those runs. Of my agent's real kills, only the later 40 with the job key ran on the published code. The fixed runs in the 260, the demo and the replay use the announcement's span ID as the key, not the job key.

An announcement doesn't prove the action happened. Of 242 announcements, 2 were for actions that never ran. The shop's record, under the same ID, says if it happened.

### It isn't my agent: Sentry's own integrations, 49 of 60

I killed all three frameworks, Sentry's integrations untouched, at the same random moments and compared each trace with the shop's record. No replacement ran. Of 60 hard-killed runs, **49 left a short trace**. With a plain stop signal it was 26 of 30. Usually one or two actions were missing, always including the last.

![Sentry's waterfall of a killed LangGraph run: three execute_tool rows. The shop recorded five actions](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-10.png)
*LangGraph with Sentry's own integration, hard kill, trace `3ba77b3d732643139e9c90cd7ee9b6a0`: every row Sentry has. It shows three actions, the shop has five. The last, a price rise, is nowhere in it.*

*(Real Sentry, a scripted model at the real one's pace, kills between 10 and 55 seconds, no stop handler. A network fault spoiled a first round. It came out higher and isn't counted here.)*

### What it cost: 29 runs repeated a step, 17 broke the data

In my agent, every run with a short trace repeated an action, and no other run did. Of the 29 with ordinary tracing, my recovery code started 17 of the repeats, by running a request left unanswered in the trace. In the other 12 even the request was missing, and the model asked for the action again. None of the 29 final reports mentions a repeat.

![Every killed run by kill time. Ordinary tracing: 29 of 39 repeated, 17 wrong. Sending after each tool: 6 of 39, 5 wrong. Announcing first, with or without sending after: 0 of 39 each. A local log file: 0 of 40](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/results.png)

**What does Sentry add over a local log?** The log is simpler, and it holds the conversation too, but on the machine that died. In Sentry, the announced action can be read from another machine or a new container, next to the whole conversation needed to rebuild the agent. (On real Sentry, my replacements were new processes on the same machine. I tried a second container only with a local stand-in.)

### How I fixed it: tell Sentry before you act

**First try: report right after each action.** That left 6 traces short, down from 29. A working tool has no finished span to send.

**Second try: announce each action first.** The agent acts only once Sentry has accepted its `tool_intent` span, and the span's ID lets the shop refuse a repeat. In the killed runs, nothing was done twice.

**Third try: take the key from the job, not from the trace.** What if the dead run's last request is still on its way and its announcement can't be read yet? Then the replacement sends the same action under a new ID, and it happens twice. So now I build the key from the job's ID, the tool, the arguments that identify the action, and how many such calls came before. [Workflow engines name their steps](https://docs.temporal.io/activity-definition) in much the same way. A replacement works out the same key without reading anything.

For agent frameworks it's a decorator:

```python
from plug.guard import current_key, guard

@guard(identity=("customer",))
def send_credit(customer, note):
    shop.send_credit(customer, note, idempotency_key=current_key())
```

I tried it in the three frameworks, seven runs each, with real Sentry and the real model. All 21 ended with a correct database after one restart, nothing repeated or missing. (I killed 20. One stopped itself when Sentry confirmed nothing.) My agent's new version went through 40 more real kills with nothing repeated or lost.

With a scripted model and a local stand-in for Sentry, I also killed each framework right after each of its 14 actions and started the task again from the beginning. Without the decorator, all 14 databases were wrong in each of the three. With it, none were. (This is without the frameworks' own crash recovery. See Monday's third point.)

I also stopped all nine versions of my agent at every marked point of the job, with the same stand-in and a scripted model so fast that the five-second send never runs (the worst case for ordinary tracing). Versions that announce have more such points. In both tests the process ends itself with no last send, as in a hard kill:

| Version | Kills | Wrong databases |
|---|---|---|
| Ordinary tracing | 51 | 48 |
| Stop handler | 51 | 48 (a hard kill sends no signal to handle) |
| Sending after each tool | 51 | 14 |
| No key | 79 | 0 of the 37 that finished (42 stopped for a person) |
| Announcing first; and sending after; job key | 79 each | 0 |
| Key from arguments | 49 | 49 (it skips the repeat that is there on purpose) |
| Local log file | 51 | 0 |

### Three things to do on Monday

With the fix, Milo's trace ends with the last announced action. The shop's record says it was done, once. The lamp costs $27.90.

1. **Handle the stop signal and exit.** One line of Python, then the SDK sends what it holds. In my stop-signal runs, short traces went from 13 of 20 to 5 of 19.
2. **Announce each action.** Start a span with the tool and its arguments, end it, flush, then act. If you can, check that Sentry accepted it.
3. **Take the key from the job itself,** never from the trace. An order number, say. Or use a workflow engine that keeps its state, with a key in every tool. In my scripted tests, using the plan's own step number as the key left no wrong database. Three frameworks' own recovery, with a key in every tool, left none either, as long as its state file survived. My decorator is for when you have neither.

### What this doesn't solve: 0 of 39 is not "never"

- 0 of 39 puts the true rate below 7.4% with 95% confidence, not at zero.
- No receipt from Sentry within 10 seconds, no action. That stopped one of my agent's 120 hard-kill runs with the fix, and one of the 21 framework runs.
- To check that Sentry accepted a span, my code wraps two private methods of the Python SDK's transport, so an SDK update could break it. If those methods are missing, it runs no tool.
- A replacement must wait for Sentry. After the first spans appear (lesson 3), my code waits until no new one has come for 60 seconds. The whole wait was a median 2.5 minutes and at most 3.5 in the 200 runs, and 12 to 18 minutes in three later ones (from my own logs, not published).
- Without keys, or a way to ask the service, the trace only tells you where to look.
- The decorator can stop and wait for a person, for example when a replacement makes a new call to a tool before repeating the announced ones. I replayed the mistakes real runs had made, with a scripted model, and no database ended wrong. But when the model named a file that doesn't exist, the decorator stopped in up to 13 of 14 kills.
- The job key can't say what the dead run was about to do. For that you need the announcement. The key is also the newest part and the least tested. In 60 real kills with it, no request could land late, because the shop there is a local database. Only local tests, with a simulated shop, have shown the late request: the second try does it twice, and the new key refuses it.
- The README lists the decorator's other gaps.

[Dagger restored agents from traces](https://github.com/dagger/dagger/pull/14298) before I did. Another entry, [My Agent Refunded a Customer, Then Got Killed](https://dev.to/edycutjong/my-agent-refunded-a-customer-then-got-killed-the-trace-shows-no-refund-and-no-error-dei), published on 25 December, runs a similar kill test. My first runs were on 22 December, and here the replacement rebuilds the dead agent's memory from Sentry, with three frameworks tested too.

## Traces and Screenshots

The other screens are above. The replacement also opens an issue for the dead run:

![The Sentry issue "Agent run died and was revived; last announced action: run_script", tagged with the conversation and the dead trace](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-07.png)

## Bonus

**Conversations** was the whole experiment. My code rebuilds the messages and any unanswered tool call from what Sentry's conversation API returns. Both runs are then on one page (the first picture).

**Broken tool calls.** Mine had no error and no span. With announcements, look for a `tool_intent` with no `execute_tool` after it in the same trace, like the dead run in the picture under lesson 4. That tells you where to look, not whether the action ran. A tool that is still running looks the same.

**Wasted tokens.** Almost none. A killed and resumed job took a median of 38,072. Three runs I never killed took 36,080 to 39,088.

When one of your agents dies halfway, how do you know what it already did?

*This article was created with the help of AI, and so was the code behind it.*
