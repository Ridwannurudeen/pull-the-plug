"use strict";

const { lead, correct, kills } = window.REPLAY;
const $ = (id) => document.getElementById(id);
const SHOWN_SPANS = 7;
const PRICE = "lamp price (cents)";
const NAMES = { [PRICE]: "Lamp price", "lamp stock": "Lamps in stock", points: "Customer points", credit: "Customer credit" };

function el(tag, className, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.append(...children);
  return node;
}

const file = (path) => path.split("/").pop();
const code = (text) => el("code", "", text);
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
const dollars = (cents) =>
  (cents / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });
const value = (name, amount) => (name === PRICE ? dollars(amount) : amount.toLocaleString("en-US"));
const wait = (seconds) => `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
const deed = (kind) => (kind === "script" ? "ran" : "logged");
const outcome = (side) => (side.correct ? (side.repeated ? "twice" : "fine") : "bad");
const OUTCOMES = { bad: "wrong database", twice: "something done twice, database still right", fine: "nothing repeated" };

// The first script turns dollars into cents. From then on the shop reads the number as cents.
function changeText(name, from, to, first) {
  if (name !== PRICE) return `${NAMES[name].toLowerCase()}: ${from} to ${to}`;
  return first
    ? `lamp price: ${dollars(from * 100)}, now stored as ${to.toLocaleString("en-US")} cents`
    : `lamp price: ${dollars(from)} to ${dollars(to)}`;
}

function actionRow(action) {
  const what = el("span", "", action.kind === "script" ? "Ran " : "Logged ", code(file(action.path)));
  if (action.again) what.append(el("strong", "", " again"));
  for (const [name, from, to] of action.change) {
    const first = file(action.path) === "prices_to_cents.sql" && !action.again;
    what.append(el("span", "change", changeText(name, from, to, first)));
  }
  return el("li", action.again ? "again" : "", el("time", "", action.clock), what);
}

function actionList(actions) {
  return el("ol", "actions", ...actions.map(actionRow));
}

function more(label, node) {
  return el("details", "", el("summary", "", label), node);
}

function beforeKill(side) {
  if (!side.before.length) return [el("p", "", "Nothing yet. The agent was still reading the plan.")];
  const last = side.before.slice(-2);
  const earlier = side.before.slice(0, -2);
  const nodes = [actionList(last)];
  if (earlier.length) nodes.push(more(`Show the ${plural(earlier.length, "earlier action")}`, actionList(earlier)));
  return nodes;
}

const lost = (side) => side.before.filter((action) => action.trace !== "result");

function traceSummary(side) {
  const missing = lost(side);
  if (!side.before.length) return "The shop had not been touched, so there was nothing to lose.";
  if (!missing.length) return "It held the outcome of every action the shop had received.";
  if (missing[0].trace === "intent") {
    return "It did not hold the outcome of the last action. It did hold the announcement sent just before it.";
  }
  if (!side.spans.length) return "The agent died before anything was sent. The shop had already been changed.";
  const count = missing.length === 1 ? "the last action" : `the last ${missing.length} actions`;
  if (missing[0].trace !== "asked") return `It held no sign of ${count}.`;
  const rest = missing.length > 1 ? ` It held no sign of the ${plural(missing.length - 1, "action")} after that.` : "";
  return `It held the model’s request for ${file(missing[0].path)}, but not whether anything came of it.${rest}`;
}

function spanRow(row, from, length) {
  const bar = el("i");
  bar.style.left = `${((row.start - from) / length) * 100}%`;
  bar.style.width = `${(row.seconds / length) * 100}%`;
  const track = el("span", "track", bar);
  track.setAttribute("aria-hidden", "true");
  const name = el("span", "", code(row.name));
  if (row.note) name.append(el("small", "", row.note));
  const time = row.gone ? "" : row.seconds < 0.01 ? "<0.01 s" : `${row.seconds.toFixed(2)} s`;
  return el("li", row.gone ? `gone${row.announced ? " announced" : ""}` : row.op === "tool_intent" ? "intent" : "", name, track, el("span", "length", time));
}

function spanList(side) {
  const rows = side.spans.map((span) => ({ ...span, note: `${span.path ? `${file(span.path)}, ` : ""}span ${span.id}` }));
  for (const action of lost(side)) {
    rows.push({
      gone: true,
      announced: action.trace === "intent",
      name: `execute_tool ${action.kind === "script" ? "run_script" : "add_changelog"}`,
      note: action.trace === "intent"
        ? `${file(action.path)}: the shop did this, as announced above`
        : `${file(action.path)}: the shop did this, Sentry did not have it`,
      start: action.start ?? 0,
      seconds: 0,
    });
  }
  rows.sort((a, b) => a.start - b.start);
  const list = (part) => {
    const from = part[0].start;
    const length = Math.max(...part.map((r) => r.start + r.seconds)) - from || 1;
    return el("ol", "spans", ...part.map((row) => spanRow(row, from, length * 1.04)));
  };
  if (!rows.length) return [];
  const nodes = [list(rows.slice(-SHOWN_SPANS))];
  const earlier = rows.slice(0, -SHOWN_SPANS);
  if (earlier.length) nodes.push(more(`Show the ${plural(earlier.length, "earlier span")}`, list(earlier)));
  return nodes;
}

function held(side) {
  return [el("p", "", traceSummary(side)), ...spanList(side)];
}

function afterKill(side) {
  const nodes = [];
  const asked = side.asked;
  const again = side.after.filter((action) => action.again);
  const rest = side.after.filter((action) => !action.again);
  if (asked && asked.key) {
    const script = code(file(asked.path));
    nodes.push(
      asked.landed
        ? el("p", "asked-shop", "The replacement asked the shop about announcement ", code(asked.key), " for ", script, ". The shop had already done it, so it was not done again.")
        : el("p", "asked-shop", "The replacement asked the shop about announcement ", code(asked.key), " for ", script, ". The shop had never received it, so it was done now under the same key."),
    );
  }
  const open = again.filter((action) => action.recovery);
  const unseen = again.filter((action) => !action.recovery);
  if (open.length) nodes.push(el("p", "why", "The replacement found a request with no answer in the trace, and ran it."), actionList(open));
  if (unseen.length) nodes.push(el("p", "why", "Nothing in the trace said this had been done, so the model asked for it."), actionList(unseen));
  if (rest.length) {
    const label = again.length || asked?.key ? "Then did" : "Repeated nothing. Did";
    nodes.push(el("p", "", `${label} the ${plural(rest.length, "remaining action")} of the plan, once each.`));
    nodes.push(more("Show them", actionList(rest)));
  } else if (!again.length) {
    nodes.push(el("p", "", "Nothing was left to do."));
  }
  return nodes;
}

function claimed(side) {
  const wrong = side.repeated > 0;
  const verdict = wrong
    ? `Left out: ${side.after.filter((a) => a.again).map((a) => `it ${deed(a.kind)} ${file(a.path)} once too often`).join(", and ")}.`
    : "The shop’s record agrees.";
  return [el("blockquote", "", side.claim), el("p", wrong ? "verdict no" : "verdict", verdict)];
}

function database(side) {
  const body = el("tbody");
  for (const [name, right] of Object.entries(correct)) {
    const off = side.final[name] !== right;
    const cell = el("td", "", value(name, side.final[name]));
    const head = el("th", "", NAMES[name]);
    head.scope = "row";
    body.append(el("tr", off ? "off" : "", head, cell, el("td", "", value(name, right))));
  }
  const heads = ["", "Is", "Should be"].map((text) => {
    const head = el(text ? "th" : "td", "", text);
    if (text) head.scope = "col";
    return head;
  });
  return [el("table", "shop", el("thead", "", el("tr", "", ...heads)), body)];
}

const SIDES = [
  ["plain", "Ordinary tracing"],
  ["intent", "Announcing first"],
];

function question(kill, title, answer, ruled) {
  return SIDES.map(([key, name]) => {
    const text = typeof title === "function" ? title(kill[key]) : title;
    const heading = el("h4", "", el("span", "which", name), text);
    return el("div", ruled ? "cell ruled" : "cell", heading, ...answer(kill[key]));
  });
}

function cut(kill) {
  const row = el("p", "cut");
  row.innerHTML =
    '<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M2 12h4M6 8v8a4 4 0 0 0 4-4 4 4 0 0 0-4-4zM10 10h3M10 14h3M17 8v8M17 12h5"/></svg>';
  row.append(`Plug pulled ${kill.seconds} seconds after launch`);
  return row;
}

function show(index) {
  const kill = kills[index];
  const state = outcome(kill.plain);
  $("marks").querySelectorAll("input")[index].checked = true;
  $("previous").disabled = index === 0;
  $("next").disabled = index === kills.length - 1;
  $("now").textContent =
    `Killed at ${kill.seconds} s. Ordinary tracing: ${OUTCOMES[state]}. ` +
    `Announcing first: ${OUTCOMES[outcome(kill.intent)]}.`;
  $("pair").replaceChildren(
    ...SIDES.map(([key, name]) => el("h3", "version", name, el("span", "", `Run ${kill[key].run}, times in UTC`))),
    ...question(kill, (side) => `The shop’s database had received ${plural(side.actionsAtKill, "action")}`, beforeKill),
    cut(kill),
    ...question(kill, (side) => `Read ${wait(side.readAfter)} later, Sentry held ${plural(side.spans.length, "span")}`, held),
    ...question(kill, "What the replacement did", afterKill, true),
    ...question(kill, "What it reported", claimed, true),
    ...question(kill, "What the shop holds now", database, true),
  );
}

function pick(index) {
  show(index);
  history.replaceState(null, "", `#kill-${kills[index].id}`);
}

const current = () => [...$("marks").querySelectorAll("input")].findIndex((input) => input.checked);

$("marks").append(
  ...kills.map((kill, index) => {
    const input = el("input");
    input.type = "radio";
    input.name = "kill";
    const state = outcome(kill.plain);
    input.setAttribute("aria-label", `${kill.seconds} seconds, ${OUTCOMES[state]}`);
    input.addEventListener("change", () => pick(index));
    const label = el("label", "", input, el("i", `mark ${state}`));
    label.title = `${kill.seconds} s: ${OUTCOMES[state]}`;
    return label;
  }),
);
$("earliest").textContent = `${kills[0].seconds} s`;
$("latest").textContent = `${kills.at(-1).seconds} s`;
$("previous").addEventListener("click", () => pick(current() - 1));
$("next").addEventListener("click", () => pick(current() + 1));
$("next-bad").addEventListener("click", () => {
  const order = kills.map((_, step) => (current() + 1 + step) % kills.length);
  pick(order.find((index) => !kills[index].plain.correct));
});
$("picker").hidden = false;

const fromLink = () => kills.findIndex((kill) => location.hash === `#kill-${kill.id}`);
const linked = fromLink();
show(linked >= 0 ? linked : kills.findIndex((kill) => kill.id === lead));
if (linked >= 0) $("replay").scrollIntoView();
window.addEventListener("hashchange", () => {
  if (fromLink() >= 0) show(fromLink());
});
