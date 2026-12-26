---
title: I killed my AI agent mid-task. Its trace missed one step, and a $28 lamp now costs $2,642.
published: false
tags: devchallenge, sentrychallenge, ai, python
cover_image: https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/cover.png
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

On Monday morning, Milo's $27.90 lamp is on sale for **$2,641.50**.

Overnight, the AI agent updating his shop died halfway. A replacement read what the first had reported to Sentry, finished the job, and wrote: "All 7 plan steps ran once each..."

They hadn't. A step meant to run once, turning dollars into cents, ran twice.

*(Milo is invented. The run, report and price are real, from my test shop.)*

![Sentry's timeline. Five rows of the dead run end with the model asking for run_script. Below them, the replacement runs that script](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-01.png)
*This is the trace, the agent's step-by-step record in Sentry. In the purple row, the dead agent asks to run the price script. Nothing shows it ran. It had. Unaware, the replacement below ran it again.*

![Did the script run before the kill? Sentry's trace can't say: it ends at the request. The shop's record says yes. So the replacement ran it again, and a $27.90 lamp now costs $2,641.50. Killed runs that did an action twice: ordinary tracing 29 of 39, 17 with a wrong database, 12 still right; sending after each tool 6 of 39, 5 wrong; announcing, then acting 0 of 39; plus a key from the job 0 of 40](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/three-seconds.png)
*Top: one real run of my agent. Below: hard kills with a real model and real Sentry; the last row was run a day later, at the same kill times.*

I killed my agent at random moments, without and with a fix:

- **Ordinary tracing:** 29 of 39 killed runs had done something their trace didn't show. All 29 replacements repeated it. 17 left a wrong database. No final report says so.
- **Telling Sentry before each action:** 0 of 39 traces missed one. It cost a median 0.26 s per action. Nothing was done twice: each notice carried an ID, so the shop could refuse repeats.
- **OpenAI Agents SDK, Pydantic AI and LangGraph, with Sentry's integrations:** 49 of 60 killed runs left the same gap. (Scripted replies stood in for the AI.)

Sentry lost nothing it had accepted. The missing steps died with the agent, unsent.

## What I Built

**The agent** runs a release plan of one-off data scripts on a shop's database: read one, run it, write a changelog line. One of its seven steps is a deliberate repeat, so refusing every repeat would be wrong. It runs on DeepSeek V4.1 Flash, an open-weight model, through OpenCode Go, in my own Python loop.

**The crash test** kills it, rebuilds the conversation from what Sentry holds, and lets a new process continue. A tool request with no result in the trace gets run. Then I compare the trace with the shop's own record.

I used 40 random kill times on five versions of the agent: ordinary tracing, sending after each tool, announcing before each action, both together, and a local log file. 196 of those 200 runs were killed before they ended, as were 58 of 60 more with a deploy's stop signal. First runs: 22 December (`results/sweep-1222-165939.json`).

**The shop** is mine too. It records every action, and never carries out the same key twice.

## Demo

[VIDEO LINK]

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

I used `sentry-sdk` 3.1.0, sampled every trace and wrote the spans by hand. In the pictures, `chat` rows are model calls with their tokens and cost, and wrench rows are tool calls.

| Span | What it holds | What I used it for |
|---|---|---|
| `invoke_agent` | The whole run | Spotting a dead run: after a hard kill it never arrives |
| `chat` | Messages, tokens, model | Rebuilding the agent's memory |
| `execute_tool` | Tool, arguments, result | Knowing what was finished |
| `tool_intent` (mine) | Tool and arguments, sent *before* the tool runs | Knowing what was about to be done |

**The job's ID is the conversation ID,** so a new process can find it. **A revival is a new trace in the same conversation,** with a span link back to the dead one.

## What the Traces Showed

### The step ran, but its record died with the agent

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

An announcement doesn't prove the action happened: of 242 announcements, 2 were for actions that never ran. The shop has the same ID to check it by.

### Three agent frameworks have the same gap: 49 of 60

I killed each of the three frameworks at the same random moments, Sentry's integrations untouched, and compared each trace with the shop's record. No replacement ran. Of 60 hard-killed runs, **49 left a short trace**. With a plain stop signal it was 26 of 30. Usually one or two actions were missing, always including the last. Sentry lost nothing it had accepted.

In one killed LangGraph run, trace `3ba77b3d732643139e9c90cd7ee9b6a0`, Sentry holds three actions, the shop five. The last, a price rise, is nowhere in it.

![Sentry's waterfall of a killed LangGraph run: three execute_tool rows. The shop recorded five actions](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-10.png)
*LangGraph with Sentry's own integration, hard kill. Every row Sentry has for this run.*

For 17 of the 58 actions missing after hard kills, Sentry held only the model asking for them.

*(Real Sentry; a scripted model at the real one's pace; kills between 10 and 55 seconds; no stop handler. A network fault spoiled a first, higher round, not counted here.)*

### Trusting those traces: 29 runs repeated a step, 17 broke the data

In my own agent, the runs with a short trace were exactly the runs that repeated an action. With ordinary tracing that was 29 of 39, and 17 ended with a wrong database. None of the 29 final reports mentions a repeat. The team behind ApowerB [saw relaunched agents redo their work](https://dev.to/anis_meziani_52aab42304a8/amnesia-and-deja-vu-how-our-ai-agents-failed-after-every-restart-and-how-we-fixed-it-5c80).

![Every killed run by kill time. Ordinary tracing: 29 of 39 repeated, 17 wrong. Sending after each tool: 6 of 39, 5 wrong. Announcing first, with or without sending after: 0 of 39 each. A local log file: 0 of 40](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/figures/results.png)

The local log file did as well and is simpler, but usually dies with its container.

### The fix: tell Sentry before you act

**First try: report right after each action.** Flushing after every tool call left 6 traces short, not 29. A working tool has no finished span to send.

**Second try: announce each action first.** The agent sends a tiny `tool_intent` span and acts only once Sentry has accepted it. The span's own ID goes to the shop as an idempotency key, by which it knows a repeat. In the killed runs, nothing was done twice.

![The fixed run in Sentry. The dead run now ends with a tool_intent run_script row, ID 9265412cd07913ff](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-04.png)
*The same kill time with the fix. The dead run (trace `a508579b52ac4859923b585a36bdb26f`) ends with the announcement. Its ID is the key in the shop's one record of that script; the `run_script` below only notes the shop's answer.*

**Third try: take the ID from the job, not from the trace.** The second try has a hole. Sentry accepted a span in a quarter of a second, but a replacement could read it only after 95 seconds (medians, 200 runs). Say the dead run's last request is still on its way. The replacement can't see its announcement, so it makes another, with a new ID, and both requests land. My killed runs never hit this; a local test does.

So the key must come from the job: its ID, the tool, the arguments that identify the action, and how many such calls came before. A replacement works out the same key without reading anything, and the shop refuses the late request. The trace is the witness: a replacement that makes a new call to a tool before repeating the announced ones is stopped.

Such keys aren't new; workflow engines [name steps much the same way](https://docs.temporal.io/activity-definition). What I add is the measured reason to keep the announcement in a trace and the key out of it.

For agent frameworks it's a decorator:

```python
from plug.guard import current_key, guard

@guard(identity=("customer",))
def send_credit(customer, note):
    shop.send_credit(customer, note, idempotency_key=current_key())
```

I tried it in the three frameworks, seven runs each, with real Sentry and the real model. All 21 ended with a correct database after one restart, nothing repeated or missing. (I killed 20; one stopped itself when Sentry confirmed nothing.) My agent's new version also survived 40 more real kills the same way. **No request landed late in any of these;** that refusal I've only seen locally, with a simulated shop.

### Speed and cost: the fix adds a median of 0.26 seconds per action

![Sentry's AI agents view: model calls, duration, tokens and cost](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-09.png)
*Sentry's view of 4,558 model calls: 4,544 from the 200 runs, revivals included, and 14 from trial runs just before. 0 errors, 2.80 s average, 4.76 s at the 95th percentile, 7.44 million tokens, $0.172 by Sentry's prices.*

The table's first row is narrower than the picture: only the 1,589 calls Sentry held from before a kill, which `check.py` recounts from the public files. Those cost $0.05 by Sentry's prices, $0.31 by the gateway's.

| | Median | 95th percentile |
|---|---|---|
| One model call | 2.31 s | 4.56 s |
| Tokens, one job (killed and resumed) | 38,072 | 42,147 |
| The fix, per action | 0.26 s | 1.03 s |
| Reviving a run and finishing the job | 3.7 min | 4.6 min |

### Three things to do on Monday

With the fix, Milo's trace ends by naming the one action in doubt. The shop's record settles it: done, once. The lamp costs $27.90.

1. **Handle the stop signal and exit.** One line of Python; the SDK then sends what it holds. Short traces went from 13 of 20 to 5 of 19.
2. **Announce each action.** Start a span with the tool and its arguments, end it, flush, then act. If you can, check that Sentry accepted it.
3. **Take the key from the job itself,** never from the trace: an order number, say. Or use a workflow engine that keeps its state, with a key in every tool. Both did well in scripted tests. My decorator is for when you have neither.

### What this doesn't solve: 0 of 39 is not "never"

- 0 of 39 puts the true rate below 7.4% with 95% confidence, not at zero.
- Without Sentry's receipt within 10 seconds, the action doesn't run. That stopped one of my agent's 120 hard-kill runs with the fix, and one of the 21 framework runs.
- A replacement must first wait for Sentry: up to 3.5 minutes in the 200 runs, and 12 to 18 minutes in three later ones (one had the 11-minute delay).
- Without keys, or a way to ask the service, the trace only tells you where to look.
- When I scripted the mistakes real runs had made, the decorator left no wrong database, but after the worst, a wrong file name, it stopped for a person in up to 13 of 14 kills.
- The decorator can still repeat an action if the shop forgets its keys, if it has none and a request lands late, or if a retry or the replacement makes a different call (by default, rewording counts). It can skip one if two jobs share an ID. The README lists more.
- The 260 runs came before the third try. In their two versions with the fix, in the replay and in the demo above, the key is still the span's ID, so a request that lands late could act twice. The decorator and my agent's new version refuse it in local tests. In the 60 real kills they passed, no request landed late, so that refusal has never run against a real kill.

[Letheia](https://dev.to/aoyamari/my-agent-said-it-sent-nothing-the-mailbox-said-five-524e), another entry, covers pressing Stop: there the trace shows emails the agent denies sending; here it misses actions the agent took. [Dagger restored agents from traces](https://github.com/dagger/dagger/pull/14298) before I did.

## Traces and Screenshots

Four Sentry screens are above: my dead run, a LangGraph one, the fixed run and the model calls. The replacement also opens an issue for the dead run:

![The Sentry issue "Agent run died and was revived; last announced action: run_script", tagged with the conversation and the dead trace](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-07.png)

If nothing replaces it, my worker version leaves a Sentry Crons check-in overdue. Tried once on real Sentry, that raised this issue about three minutes after the check-in opened:

![The Sentry issue "Cron failure: agent-runs": a timeout check-in was detected](https://raw.githubusercontent.com/Ridwannurudeen/pull-the-plug/main/post/shots/shot-08.png)
*One run, with a scripted model. That monitor had never had a successful check-in.*

## Bonus

**Conversations** was the whole experiment: death and second life on one page (the first picture).

**Broken tool calls.** Mine had no error and no span. With announcements, look for an intent with no tool call after it.

**Wasted tokens.** Almost none: a killed and resumed job took a median of 38,072; three runs never killed took 36,080 to 39,088.

**A bug for the Sentry team.** While measuring this, I found that on Windows with Python 3.12 the SDK skipped 39 of 175 periodic sends, so a kill there can lose about 11 seconds of finished spans instead of 5.5. On Linux it skipped none of 107, and the kills in this post ran on Linux. [Filed with a reproduction](https://github.com/getsentry/sentry-python/issues/8629).

When one of your agents dies halfway, how do you find out what it had already done?

*This article was created with the help of AI, and so was the code behind it.*
