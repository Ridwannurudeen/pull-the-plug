"""Draw the post's four figures from the recorded runs: SVG source and PNG at twice the size.

python post/figures/make.py

Needs Playwright with Chromium, and runs/linux-1224/ (git-ignored). Sends nothing anywhere.
"""

import base64
import json
import re
import sqlite3
import sys
import tempfile
from html import escape
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from plug.world import CORRECT, PLAN, SCRIPTS, World

LAMP = "stock-1224-094915-9"
FIXED = "intent-only-1224-094915-9"

INK, SOFT, PAPER, TINT = "#17161c", "#55535f", "#ffffff", "#f1f1f4"
CALL, LABEL, BAD, BAD_TINT = "#c9c8d1", "#ffd21f", "#b80f2e", "#f6d3da"


# --- What was recorded ---


def trials():
    batches = json.loads((ROOT / "results/trials-1224-200.json").read_text())["batches"]
    return [trial for batch in batches for trial in batch["trials"]]


def recorded(run):
    """The run up to its kill, in seconds since its first model call began.

    The machine's clock jumped during the first call of both runs. Sentry's durations do
    not include the jump, so it is measured there and taken out of every later time.
    """
    folder = ROOT / "runs/linux-1224"
    spans = json.loads((folder / f"{run}.read.json").read_text(encoding="utf-8"))
    spans.sort(key=lambda s: s["precise.start_ts"])
    lines = (folder / f"{run}.events").read_text().splitlines()
    events = [json.loads(line) for line in lines]
    revived = next(i for i, e in enumerate(events) if e["point"] == "history")
    events = events[:revived]

    start = spans[0]["precise.start_ts"]
    first_call = spans[0]["span.duration"] / 1000
    jump = events[0]["at"] - start - first_call
    assert spans[0]["span.op"] == "gen_ai.chat" and events[0]["point"] == "chat"

    held = []
    for span in spans:
        begin = span["precise.start_ts"] - start - (jump if held else 0)
        held.append(
            {
                "name": span["span.name"],
                "from": begin,
                "to": begin + span["span.duration"] / 1000,
            }
        )
    trial = next(t for t in trials() if t["run"] == run)
    assert trial["spans_held"] == len(held)
    return {
        "held": held,
        "at": {e["point"]: e["at"] - start - jump for e in events},
        "killed": trial["killed_after"],
    }


def sdk_wait():
    """Seconds between the SDK's periodic sends, shortest and longest, from its source."""
    source = (ROOT / ".deps/sentry_sdk/_span_batcher.py").read_text(encoding="utf-8")
    wait = float(re.search(r"FLUSH_WAIT_TIME = ([\d.]+)", source)[1])
    jitter = re.search(
        r"random\.random\(\) \* self\.FLUSH_WAIT_TIME \* ([\d.]+)", source
    )
    return wait, wait * (1 + float(jitter[1]))


def shop(run):
    path = (ROOT / f"runs/linux-1224/{run}.db").as_uri()
    db = sqlite3.connect(f"{path}?mode=ro", uri=True)
    ran = [
        name
        for (name,) in db.execute(
            "SELECT name FROM effects WHERE kind = 'script' ORDER BY id"
        )
    ]
    price = db.execute("SELECT price FROM products").fetchone()[0]
    db.close()
    return ran, price


def prices(ran):
    """The lamp's price before and after each script that changes prices."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        source = sqlite3.connect(World(Path(folder) / "shop.db").path)
        db = sqlite3.connect(":memory:")
        source.backup(db)
        source.close()
    read = lambda: db.execute("SELECT price FROM products").fetchone()[0]
    steps = [(None, read())]
    for name in ran:
        db.execute(SCRIPTS[name])
        if "products SET price" in SCRIPTS[name]:
            steps.append((name, read()))
    return steps


def dollars(cents):
    return f"${cents / 100:,.2f}"


# --- Drawing ---


def text(
    x, y, words, size=26, weight=400, fill=INK, anchor="start", mono=False, spacing=0
):
    family = "Plex" if mono else "Bricolage"
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-family="{family}" font-size="{size}" '
        f'font-weight="{weight}" fill="{fill}" text-anchor="{anchor}" '
        f'letter-spacing="{spacing}em">{escape(words)}</text>'
    )


def box(x, y, w, h, fill="none", stroke=None, dash=None, radius=4, width=3):
    line = f' stroke="{stroke}" stroke-width="{width}"' if stroke else ""
    line += f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" '
        f'rx="{radius}" fill="{fill}"{line}/>'
    )


def line(x1, y1, x2, y2, stroke=INK, width=2, dash=None):
    dashed = f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
        f'stroke="{stroke}" stroke-width="{width}"{dashed}/>'
    )


def svg(width, height, title, background, parts):
    def font(name):
        return base64.b64encode((ROOT / "site/fonts" / name).read_bytes()).decode()

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img"><title>{escape(title)}</title><style>'
        f"@font-face{{font-family:Bricolage;font-weight:200 800;"
        f"src:url(data:font/woff2;base64,{font('bricolage-grotesque.woff2')})}}"
        f"@font-face{{font-family:Plex;"
        f"src:url(data:font/woff2;base64,{font('ibm-plex-mono-400.woff2')})}}"
        f"</style>"
        + box(0, 0, width, height, background, radius=0)
        + "".join(parts)
        + "</svg>"
    )


def cover():
    run = recorded(LAMP)
    _, price = shop(LAMP)
    out = [box(36, 36, 560, 348, PAPER)]
    should = dollars(CORRECT["lamp price (cents)"])
    out.append(text(72, 118, f"Lamp should cost {should}", 42, 650))
    out.append(text(72, 206, "It costs", 42, 650))
    out.append(text(66, 334, dollars(price), 118, 800, BAD))

    # The dead run's trace, to scale, and the script it does not show.
    left, right, top = 640, 964, 44
    done = run["at"]["result"]
    scale = (right - left) / done
    out.insert(0, box(616, 0, 384, 420, INK, radius=0))
    for i, span in enumerate(run["held"]):
        w = max(5, (span["to"] - span["from"]) * scale)
        out.append(box(left + span["from"] * scale, top + i * 32, w, 22, LABEL, radius=3))
    begin = run["held"][-1]["to"]
    x, y = left + begin * scale, top + len(run["held"]) * 32 + 4
    out.append(box(x, y, right - x, 56, "none", PAPER, "8 5", 0, 5))
    out.append(text(x - 18, y + 42, "run_script", 42, 400, PAPER, "end", mono=True))
    out.append(text(right, 322, "ran, but is not", 45, 700, PAPER, "end"))
    out.append(text(right, 372, "in the trace", 45, 700, PAPER, "end"))
    title = f"Lamp should cost {should}. It costs {dollars(price)}. Beside it, a trace with its last step missing"
    return svg(1000, 420, title, LABEL, out)


def timeline():
    lamp, fixed = recorded(LAMP), recorded(FIXED)
    shortest, longest = sdk_wait()

    # The SDK's sender starts waiting when the first span ends. What Sentry holds agrees:
    # the last call ended before this send, and the script's span after it.
    first_end = lamp["held"][0]["to"]
    sent = first_end + shortest, first_end + longest
    assert lamp["held"][-1]["to"] < sent[0] and sent[1] < lamp["at"]["result"]
    following = sent[0] + shortest, sent[1] + longest
    assert lamp["killed"] == fixed["killed"] and lamp["at"]["result"] < lamp["killed"]
    assert not any("run_script" in s["name"] for s in lamp["held"])
    assert fixed["held"][-1]["name"] == "tool_intent run_script"

    left, right, begin, end = 30, 770, 5.0, 14.4
    at = lambda seconds: left + (seconds - begin) * (right - left) / (end - begin)
    kill = at(lamp["killed"])
    out = []

    def bar(start, stop, y, fill, words=None, ink=INK, **style):
        start = max(start, begin)
        x, w = at(start) + 1, at(stop) - at(start) - 2
        out.append(box(x, y, w, 52, fill, **style))
        if words:
            out.append(text(x + w / 2, y + 37, words, 32, 600, ink, "middle"))

    def panel(top, name, run):
        out.append(text(left, top, name, 37, 720))
        rows = top + 74, top + 190, top + 306
        for y, label in zip(rows, ("Agent", "Sent to Sentry", "What Sentry has")):
            out.append(text(left, y - 12, label, 32, 400, SOFT))
        for y in (rows[0], rows[2]):
            for span in run["held"]:
                if "chat" in span["name"] and span["to"] > begin:
                    whole = span["from"] >= begin
                    bar(
                        span["from"],
                        span["to"],
                        y,
                        CALL,
                        "model call" if whole else None,
                    )
        return rows

    out.append(
        text(
            left,
            58,
            "The script finished just after the last send",
            38,
            750,
            spacing=-0.02,
        )
    )

    # Ordinary tracing
    agent, sends, sentry = panel(122, "Ordinary tracing", lamp)
    ran = lamp["at"]["chat"], lamp["at"]["result"]
    out.append(
        box(
            at(sent[1]),
            agent,
            kill - at(sent[1]),
            sentry + 52 - agent,
            BAD_TINT,
            radius=0,
        )
    )
    bar(*ran, agent, INK)
    out.append(text(kill + 18, agent + 37, "The script ran: × 100", 32, 600))
    bar(*sent, sends, SOFT)
    out.append(text(at(sent[0]) - 12, sends + 37, "SDK batch", 32, 600, anchor="end"))
    bar(*following, sends, "none", stroke=SOFT, dash="7 6")
    out.append(
        text(
            at(following[0]) - 14,
            sends + 37,
            "next batch, 5 s later",
            32,
            400,
            anchor="end",
        )
    )
    bar(*ran, sentry, PAPER, stroke=BAD, dash="7 6")
    out.append(text(kill + 18, sentry + 17, "Its span is lost: it was", 32, 650, BAD))
    out.append(text(kill + 18, sentry + 55, "waiting for that batch", 32, 650, BAD))
    out.append(line(kill, agent - 40, kill, sentry + 62, INK, 5))
    out.append(text(kill + 18, agent - 18, "Killed", 34, 750))
    out.append(text(kill - 10, agent - 12, "lost window", 32, 650, BAD, "end"))

    # The intent span first
    agent, sends, sentry = panel(560, "Announced first, with an intent span", fixed)
    announced = fixed["at"]["intent"], fixed["at"]["intent_sent"]
    ran = fixed["at"]["intent_sent"], fixed["at"]["result"]
    bar(*announced, agent, LABEL, stroke=INK, width=2)
    bar(*ran, agent, INK, "script", PAPER)
    out.append(text(kill + 18, agent + 37, "Same script and kill time", 32, 600))
    bar(*announced, sends, LABEL, stroke=INK, width=2)
    took = announced[1] - announced[0]
    out.append(text(at(announced[1]) + 12, sends + 37, "accepted", 32, 600))
    out.append(
        text(kill + 18, sends + 37, f"in {took:.1f} s, then the script", 32)
    )
    bar(*announced, sentry, LABEL, stroke=INK, width=2)
    bar(*ran, sentry, "none", "not sent", SOFT, stroke=SOFT, dash="7 6")
    out.append(text(kill + 18, sentry + 17, "“About to run the script”", 32, 650))
    out.append(text(kill + 18, sentry + 55, "is there to be found", 32, 650))
    out.append(line(kill, agent - 40, kill, sentry + 62, INK, 5))
    out.append(text(kill + 18, agent - 18, "Killed", 34, 750))

    axis = sentry + 84
    out.append(line(left, axis, right, axis, SOFT, 2))
    for second in range(6, 15, 2):
        out.append(line(at(second), axis, at(second), axis + 9, SOFT, 2))
        out.append(text(at(second), axis + 44, f"{second} s", 32, 400, SOFT, "middle"))
    notes = (
        "Two recorded runs, from second 5 on. Batch",
        "times come from the SDK’s 5 to 5.5 s wait;",
        "the kill is placed to within half a second.",
    )
    for i, note in enumerate(notes):
        out.append(text(left, axis + 100 + i * 42, note, 32, 400, SOFT))
    return svg(
        800,
        axis + 214,
        "When spans leave the process, and what a kill loses",
        TINT,
        out,
    )


ARMS = {
    "stock": "Ordinary tracing",
    "flush": "Sending after each tool",
    "intent-only": "Announcing before each action",
    "full": "Announcing, and sending after",
    "journal": "A local log file, no trace",
}
STATES = {
    "wrong": ("wrong database", 54, BAD),
    "twice": ("repeated, still right", 34, INK),
    "clean": ("no repeat", 12, "#85838f"),
}


def results():
    runs = trials()
    assert {t["arm"] for t in runs} == set(ARMS)
    left, right = 30, 770
    step = (right - left) / 40

    def mark(x, base, state):
        _, h, fill = STATES[state]
        return box(x, base - h, step - 6, h, fill, radius=2)

    out = [
        text(left, 58, "Same kill times, five ways to keep track", 40, 750, spacing=-0.02)
    ]
    out.append(
        text(
            left,
            98,
            "Each mark is one killed run, brought back and finished.",
            26,
            400,
            SOFT,
        )
    )
    x = left
    for state, advance in zip(STATES, (245, 300, 0)):
        out.append(mark(x, 180, state))
        out.append(text(x + 22, 180, STATES[state][0], 26))
        x += advance

    # Every version got the same kill times, so a column is one moment.
    order = sorted(
        (kill, number, i)
        for number, batch in enumerate(
            json.loads((ROOT / "results/trials-1224-200.json").read_text())["batches"]
        )
        for i, kill in enumerate(batch["kill_after_seconds"])
    )
    batches = []
    for trial in runs:
        stamp = trial["run"].rsplit("-", 1)[0].removeprefix(trial["arm"] + "-")
        if stamp not in batches:
            batches.append(stamp)
    by_run = {t["run"]: t for t in runs}

    base = 258
    for arm, name in ARMS.items():
        killed = repeated = wrong = 0
        marks = []
        for column, (_, number, i) in enumerate(order):
            trial = by_run[f"{arm}-{batches[number]}-{i}"]
            if trial["killed_after"] is None:
                continue  # it ended before its kill time
            assert trial["database_correct"] or trial["repeated"]
            state = (
                "wrong"
                if not trial["database_correct"]
                else "twice"
                if trial["repeated"]
                else "clean"
            )
            killed += 1
            repeated += trial["repeated"] > 0
            wrong += state == "wrong"
            marks.append((left + column * step + 3, state))
        tallest = max(STATES[state][1] for _, state in marks)
        base += tallest
        out.extend(mark(x, base, state) for x, state in marks)
        out.append(line(left, base + 2, right, base + 2, INK, 2))
        out.append(text(left, base - tallest - 18, name, 29, 700))
        tally = f"{repeated} of {killed} repeated"
        tally += f", {wrong} wrong" if repeated else ""
        out.append(
            text(right, base - tallest - 18, tally, 29, 700 if repeated else 400, anchor="end")
        )
        base += 84
    base -= 84
    out.append(
        text(left, base + 38, f"killed after {order[0][0]:.0f} s", 26, 400, SOFT)
    )
    out.append(
        text(right, base + 38, f"after {order[-1][0]:.0f} s", 26, 400, SOFT, "end")
    )
    unkilled = sum(t["killed_after"] is None for t in runs)
    out.append(
        text(
            left,
            base + 88,
            f"{len(runs)} runs, real model, real Sentry. The {unkilled} gaps ended before their",
            25,
            400,
            SOFT,
        )
    )
    out.append(
        text(
            left,
            base + 122,
            "kill time; one of them stopped itself, with nothing done.",
            25,
            400,
            SOFT,
        )
    )
    return svg(800, base + 154, "Runs that repeated an action, by version", TINT, out)


def price():
    ran, final = shop(LAMP)
    planned = prices([path for _, path in PLAN])
    actual = prices(ran)
    assert planned[-1][1] == CORRECT["lamp price (cents)"] and actual[-1][1] == final
    assert (
        len(actual) == len(planned) + 1
        and actual[1][0] == actual[2][0] == planned[1][0]
    )

    out = [box(0, 0, 800, 266, LABEL, radius=0)]
    out.append(box(30, 30, 290, 206, PAPER))
    out.append(text(54, 78, "Lamp should cost", 28, 650))
    out.append(text(52, 192, dollars(planned[-1][1]), 70, 800))
    out.append(box(336, 30, 434, 206, PAPER))
    out.append(text(360, 78, "Lamp costs", 28, 650))
    out.append(text(357, 192, dollars(final), 89, 800, BAD))

    effects = {
        "price * 100": "dollars to cents",
        "price * 11 / 10": "10% price rise",
        "price + 150": "$1.50 supplier fee",
    }

    def effect(name):
        return effects[SCRIPTS[name].split("price = ")[1].rstrip(";")]

    first, second = 540, 770
    y = 322
    out.append(text(30, y, "After each script", 26, 400, SOFT))
    out.append(text(first, y, "as planned", 26, 400, SOFT, "end"))
    out.append(text(second, y, "what ran", 26, 400, SOFT, "end"))

    # Before the first script the price is a number of dollars; after it, of cents.
    start = f"${planned[0][1]}.00"
    rows = [("price at the start", start, start, False)]
    rows.append(
        (effect(planned[1][0]), dollars(planned[1][1]), dollars(actual[1][1]), False)
    )
    rows.append((effect(actual[2][0]) + ", again", "", dollars(actual[2][1]), True))
    for (name, right_price), (same, wrong_price) in zip(planned[2:], actual[3:]):
        assert name == same
        rows.append((effect(name), dollars(right_price), dollars(wrong_price), False))
    for label, right_price, wrong_price, again in rows:
        y += 60
        if again:
            out.append(box(0, y - 41, 800, 60, BAD_TINT, radius=0))
        else:
            out.append(line(30, y - 41, 770, y - 41, "#cfced6", 1.5))
        out.append(text(30, y, label, 29, 750 if again else 500))
        if right_price:
            out.append(text(first, y, right_price, 29, 500, anchor="end"))
        out.append(
            text(second, y, wrong_price, 29, 750 if again else 500, anchor="end")
        )
    return svg(
        800,
        y + 46,
        "How one repeated script took a lamp from $27.90 to $2,641.50",
        TINT,
        out,
    )


# --- Files ---

# Text that leaves the picture or touches other text.
CLASHES = """() => {
  const root = document.querySelector('svg').getBoundingClientRect();
  const all = [...document.querySelectorAll('text')].map(t => [t.textContent, t.getBoundingClientRect()]);
  const found = all.filter(([, r]) => r.left < root.left + 8 || r.right > root.right - 8 || r.bottom > root.bottom)
    .map(([t]) => 'outside: ' + t);
  all.forEach(([a, r], i) => all.slice(i + 1).forEach(([b, s]) => {
    const down = Math.min(r.bottom, s.bottom) - Math.max(r.top, s.top);
    if (r.left < s.right && s.left < r.right && down > 0.3 * Math.min(r.height, s.height)) found.push(a + ' / ' + b);
  }));
  return found;
}"""


def main():
    figures = {
        "cover": cover(),
        "timeline": timeline(),
        "results": results(),
        "lamp-price": price(),
    }
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(device_scale_factor=2)
        for name, source in figures.items():
            (HERE / f"{name}.svg").write_text(source, encoding="utf-8", newline="\n")
            page.set_content(f"<body style='margin:0'>{source}")
            page.evaluate("document.fonts.ready")
            page.locator("svg").screenshot(path=HERE / f"{name}.png")
            print(name, page.evaluate(CLASHES) or "no text clashes")
        browser.close()


if __name__ == "__main__":
    main()
