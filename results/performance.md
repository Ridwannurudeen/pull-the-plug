# Performance numbers

Refreshed on 24 December 2026 from the 200-trial rerun, `results/trials-1224-200.json`:
DeepSeek V4.1 Flash through OpenCode Go, real Sentry, sentry-sdk 3.1.0, Python 3.12.3, Linux
under WSL2, eight runs at a time. 200 runs were started and 196 were killed.

Three sources, named in each table:

- **Sentry**: the spans each revival read back through Sentry's API
  (`spans_read_at_revival` in `results/evidence-1224/runs/`). They cover the time before the
  kill, in the four versions that read Sentry (156 runs).
- **Agent**: timings and token counts the agent and the trial script noted themselves.
- **OpenCode**: what the model gateway reports with each reply.

## Latency of one step (Sentry)

| Operation | Spans | Median | 95th percentile |
|---|---|---|---|
| `chat` | 1,589 | 2.31 s | 4.56 s |
| `execute_tool` | 1,531 | 0.81 s | 2.79 s |
| `tool_intent` | 468 | 0.04 ms | 0.13 ms |

The test shop waits 0.5 to 3 s before it answers an action, and reading a file takes almost
no time, so the tool row says nothing about real tools.

## What the fix costs: the send before each action (Agent)

| Version | Sends timed | Median | 95th percentile |
|---|---|---|---|
| `flush` | 876 | 0.20 s | 1.00 s |
| `intent-only` | 582 | 0.26 s | 1.03 s |
| `full` | 1,401 | 0.23 s | 1.05 s |

`flush` does not wait for Sentry's answer. The other two do before each action, and stop the
run after 10 s without one; that happened once, in a `full` run. The `tool_intent` span
itself does not show this time.

At the same 39 kill times, `stock` had done 248 actions and `intent-only` 240.

## Recovery (Agent)

From the start of a revival to the end of the job, killed runs only.

| Version | Revivals | Median | 95th percentile |
|---|---|---|---|
| `stock` | 39 | 224 s | 302 s |
| `flush` | 39 | 228 s | 392 s |
| `intent-only` | 39 | 223 s | 277 s |
| `full` | 39 | 239 s | 289 s |
| `journal` (a local file) | 40 | 59 s | 110 s |

A dead run's spans first became readable a median of 95 s after the revival began asking
(95th percentile 116 s, longest 162 s; 154 revivals, because two runs left no spans). The
revival then waits for 60 s without a new span, which is this project's own rule.

## Tokens per job (Agent)

Both halves of a killed run together. The counts are the model's own, and for all 1,589
calls that can be compared Sentry shows the same number.

| Version | Runs | Median | Of which before the kill |
|---|---|---|---|
| `stock` | 39 | 38,072 | 11,246 |
| `intent-only` | 39 | 37,545 | 10,562 |
| `full` | 39 | 36,782 | 11,559 |
| Never killed, `stock`, `flush` and `intent-only` | 3 | 36,080, 39,027 and 39,088 | |

All 200 runs used 7,521,149 tokens.

## Cost: two sources that disagree

The same 1,589 model calls, 1,892,081 tokens in and 104,291 out:

| Source | Cost | Per million tokens |
|---|---|---|
| Sentry's estimate (`gen_ai.cost.total_tokens`) | $0.048 | $0.024 |
| OpenCode's meter (`opencode.allowance`) | $0.310 | $0.155 |

**They use different prices.** Every one of Sentry's 1,589 estimates equals $0.02 per million
tokens in plus $0.10 out. OpenRouter lists exactly that for one dated build,
`deepseek/deepseek-v4.1-flash-1214`. The price listed for OpenCode Go is $0.15 and $0.60
(models.dev). Both lists were read on 24 December. That Sentry matched the model to that
build is an inference.

**OpenCode's meter** is what a request counts against the subscription's limit. It is not a
bill. It comes out a little below the listed price ($0.346 for these tokens), and it varies
between calls with the same token counts. Cached input would do that, but the replies' cache
counts were not recorded. **For what the runs used up, take this one.**

By OpenCode's meter a killed and resumed job costs a median of $0.0049 (`stock`), and all 200
runs together $0.96. At Sentry's rate the same job is about $0.0009 (calculated, not read
from Sentry).
