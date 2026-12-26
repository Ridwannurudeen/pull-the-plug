---
title: I killed my AI agent mid-task. Its trace missed one step, and a $28 lamp now costs $2,642.
published: false
tags: devchallenge, sentrychallenge, ai, python
cover_image: figures/cover.png
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

Picture Milo, a shop owner, on a Monday morning. His $27.90 lamp is priced at **$2,641.50**. Overnight, the AI agent updating his prices died mid-task. A replacement finished the job and reported: "All 7 plan steps ran once each..."

*(Milo is invented. The run, report and price are real, from my test shop.)*

**What had the agent already done when it died?** I had killed it about nine seconds in, and this is its trace:

![Sentry's timeline. Five rows of the dead run end with the model asking for run_script. Below them, the replacement runs that script](shots/shot-01.png)
*One conversation, two traces. The dead run stops at the purple row, where the model asks to run a script. The `run_script` below it is the replacement's.*

Nothing there shows the script ran. The shop's record shows it had, turning dollars into cents. The replacement multiplied every price by another hundred. ($1.50 of the $27.90 is a flat fee added later, so only $26.40 grew.)

That replacement is my test, not a recovery method: I gave it only what Sentry held. However you recover, the trace has this gap.

**The short version**

- **OpenAI Agents SDK, Pydantic AI and LangGraph, with Sentry's own integrations (scripted model):** 49 of 60 killed runs did something their trace didn't show. Sentry lost nothing it had accepted: those spans never left the dying process.
- **My own agent, traced by hand:** 29 of 39. Restarted from that trace alone, all 29 repeated an action, 17 ended with a wrong database, and no final report says so.
- **My agent, sending one span before each action:** 0 of 39.
- **The catch:** a replacement could read a dead run's spans only after 48 to 162 seconds in my 200 runs, 11 minutes in a later one. So let the trace name the action in doubt, and take the ID that stops a repeat from the job. (That has passed 60 more real kills; a dead run's request landing late I've only tested locally.)

## What I Built

**The agent** runs a release plan of one-off data scripts on a shop's database: read one, run it, write a changelog line. One of its seven steps is a deliberate repeat, so refusing every repeat would be wrong. It runs on DeepSeek V4.1 Flash, an open-weight model, through OpenCode Go, in my own Python loop.

**The crash test** kills it, rebuilds the conversation from what Sentry holds, and lets a new process continue. A tool request with no result in the trace gets run. Then I compare the trace with the shop's own record.

I used 40 random kill times on five versions of the agent: ordinary tracing, sending after each tool, announcing before each action, both together, and a local log file. 196 of those 200 runs were killed before they ended, as were 58 of 60 more with a deploy's stop signal. First runs: 22 December (`results/sweep-1222-165939.json`).

**The shop** is mine too. It records every action, and never carries out the same key twice.

## Demo

[VIDEO LINK]

Or pull the plug yourself, in a Python 3.12 virtual environment, with no account (scripted model, local stand-in for Sentry):

```bash
pip install -r requirements.txt
python -m plug.demo --offline
```

Open `http://127.0.0.1:8765`, start a run, and wait for its first action before you pull.

## Code

[REPOSITORY LINK]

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

### What went wrong

The lamp's script had answered. Its span was waiting in memory when the process died:

![Two runs killed at the same moment. Ordinary tracing: the script's span misses the last batch. With the fix: the announcement reaches Sentry before the script runs](figures/timeline.png)
*Top: the lamp run, `stock-1224-094915-9` (dead trace `314a161ed683492e941e4af5c50c491c`). Bottom: `intent-only-1224-094915-9`, the same kill time with the fix.*

That's normal, not a bug. A span is recorded after its step ends, and the Python SDK sends them in batches about every five seconds. That leaves two blind spots: the tool is **still running**, or it **has answered** but the batch hasn't left. Nothing tells you: no span in my agent's 39 dead traces was marked as failed.

### What Sentry held when the agent died

"On record" means Sentry held the action's finished tool span, or a span announcing it.

| After a hard kill | Runs with a short trace | Actions on record |
|---|---|---|
| Ordinary tracing | 29 of 39 | 216 of 248 |
| Sending after each tool | 6 of 39 | 212 of 218 |
| Announcing first | **0 of 39** | **240 of 240** |

Announcing first should win by design; the test was real kills.

An announcement doesn't prove the action happened: of 242 announcements, 2 were for actions that never ran. The shop has the same ID to check it by.

### It isn't just my agent

I killed each of the three frameworks at the same random moments, Sentry's integrations untouched, and compared each trace with the shop's record. No replacement ran. Of 60 hard-killed runs, **49 left a short trace**. With a plain stop signal it was 26 of 30. Usually one or two actions were missing, always including the last. Sentry lost nothing it had accepted.

In one killed LangGraph run, trace `3ba77b3d732643139e9c90cd7ee9b6a0`, Sentry holds three actions, the shop five. The last, a price rise, is nowhere in it.

![Sentry's waterfall of a killed LangGraph run: three execute_tool rows. The shop recorded five actions](shots/shot-10.png)
*LangGraph with Sentry's own integration, hard kill. Every row Sentry has for this run.*

For 17 of the 58 actions missing after hard kills, Sentry held only the model asking for them.

*(Real Sentry; a scripted model at the real one's pace; kills between 10 and 55 seconds; no stop handler. A network fault spoiled a first, higher round, not counted here.)*

### What it costs to believe the trace

In my own agent, the runs with a short trace were exactly the runs that repeated an action. With ordinary tracing that was 29 of 39, and 17 ended with a wrong database. None of the 29 final reports mentions a repeat. The team behind ApowerB [saw relaunched agents redo their work](https://dev.to/anis_meziani_52aab42304a8/amnesia-and-deja-vu-how-our-ai-agents-failed-after-every-restart-and-how-we-fixed-it-5c80).

![Every killed run by kill time. Ordinary tracing: 29 of 39 repeated, 17 wrong. Sending after each tool: 6 of 39, 5 wrong. Announcing first, with or without sending after: 0 of 39 each. A local log file: 0 of 40](figures/results.png)

The local log file did as well and is simpler, but usually dies with its container.

### How I fixed it

**First try: send faster.** Flushing after every tool call left 6 traces short, not 29. A working tool has no finished span to send.

**Second try: say it before doing it.** The agent sends a tiny `tool_intent` span and acts only once Sentry has accepted it. The span's own ID goes to the shop as an idempotency key, by which it knows a repeat. In the killed runs, nothing was done twice.

![The fixed run in Sentry. The dead run now ends with a tool_intent run_script row, ID 9265412cd07913ff](shots/shot-04.png)
*The same kill time with the fix. The dead run (trace `a508579b52ac4859923b585a36bdb26f`) ends with the announcement. Its ID is the key in the shop's one record of that script; the `run_script` below only notes the shop's answer.*

**Third try: name the action, not the attempt.** The second try has a hole. Sentry accepted a span in a quarter of a second, but a replacement could read it only after 95 seconds (medians, 200 runs). Say the dead run's last request is still on its way. The replacement can't see its announcement, so it makes another, with a new ID, and both requests land. My killed runs never hit this; a local test does.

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

### How the agent performs

![Sentry's AI agents view: model calls, duration, tokens and cost](shots/shot-09.png)
*All 4,558 model calls Sentry holds from the 200 runs, revivals included.*

| | Median | 95th percentile |
|---|---|---|
| One model call | 2.31 s | 4.56 s |
| Tokens, one job (killed and resumed) | 38,072 | 42,147 |
| The fix, per action | 0.26 s | 1.03 s |
| Reviving a run and finishing the job | 3.7 min | 4.6 min |

The table's first row covers only the 1,589 calls Sentry held from before a kill. Those cost $0.05 by Sentry's prices, $0.31 by the gateway's.

### What to do on Monday

With the fix, Milo's trace ends by naming the one action in doubt. The shop's record settles it: done, once. The lamp costs $27.90.

1. **Handle the stop signal and exit.** One line of Python; the SDK then sends what it holds. Short traces went from 13 of 20 to 5 of 19.
2. **Announce each action.** Start a span with the tool and its arguments, end it, flush, then act. If you can, check that Sentry accepted it.
3. **Take the key from the job itself,** never from the trace: an order number, say. Or use a workflow engine that keeps its state, with a key in every tool. Both did well in scripted tests. My decorator is for when you have neither.

### What this doesn't solve

- 0 of 39 puts the true rate below 7.4% with 95% confidence, not at zero.
- Without Sentry's receipt within 10 seconds, the action doesn't run. That stopped one of my agent's 120 hard-kill runs with the fix, and one of the 21 framework runs.
- A replacement must first wait for Sentry: up to 3.5 minutes in the 200 runs, and 12 to 18 minutes in three later ones (one had the 11-minute delay).
- Without keys, or a way to ask the service, the trace only tells you where to look.
- When I scripted the mistakes real runs had made, the decorator left no wrong database, but after the worst, a wrong file name, it stopped for a person in up to 13 of 14 kills.
- The decorator can still repeat an action if the shop forgets its keys, if it has none and a request lands late, or if a retry or the replacement makes a different call (by default, rewording counts). It can skip one if two jobs share an ID. The README lists more.
- My 260 runs used earlier code. In their two versions with the fix, and in the demo above, the key is the span's ID, so a late request can act twice. The decorator and my agent's new version close that hole in local tests; no real kill has tried it.

[Letheia](https://dev.to/aoyamari/my-agent-said-it-sent-nothing-the-mailbox-said-five-524e), another entry, covers pressing Stop: there the trace shows emails the agent denies sending; here it misses actions the agent took. [Dagger restored agents from traces](https://github.com/dagger/dagger/pull/14298) before I did.

## Traces and Screenshots

Four Sentry screens are above: my dead run, a LangGraph one, the fixed run and the model calls. The replacement also opens an issue for the dead run:

![The Sentry issue "Agent run died and was revived; last announced action: run_script", tagged with the conversation and the dead trace](shots/shot-07.png)

If nothing replaces it, my worker version leaves a Sentry Crons check-in overdue. Tried once on real Sentry, that raised this issue about three minutes after the check-in opened:

![The Sentry issue "Cron failure: agent-runs": a timeout check-in was detected](shots/shot-08.png)
*One run, with a scripted model. That monitor had never had a successful check-in.*

## Bonus

**Conversations** was the whole experiment: death and second life on one page (the first picture).

**Broken tool calls.** Mine had no error and no span. With announcements, look for an intent with no tool call after it.

**Wasted tokens.** Almost none: a killed and resumed job took a median of 38,072; three runs never killed took 36,080 to 39,088.

When one of your agents dies halfway, how do you find out what it had already done?

