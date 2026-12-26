"""Make a tool safe to run again after a crash, in any agent framework.

    @guard(identity=("customer",))
    def send_credit(customer, note):
        shop.send_credit(customer, note, idempotency_key=current_key())

Before the tool runs, the call is written to Sentry, sent, and confirmed received;
otherwise the tool does not run (Unsent). The key names the action, not the attempt: the
conversation, the tool, what identifies the call, and how many such calls came before it.
A revived run starts the task again from the beginning and its tools work out the same
keys, so the service can answer "already done" even for a call whose intent Sentry cannot
show yet, and for a request of the dead run that lands late. `recover(spans)` gives the
revived run what Sentry holds of the dead one: a call that was announced before is marked
and linked, and a run that does something else is stopped. The conversation does not have
to be rebuilt.

A conversation id belongs to one job, and every process of the job starts it from the
beginning: the key of a call is its place among the like calls of that conversation. A
second job on the same id, or a process that goes on where another left off, is handed
the first one's keys, and its actions are taken for done. Agents side by side, or a chat
whose turns are separate tasks, need a conversation id each. Every process after the
first calls `recover` before its first guarded call, and so does one process that starts
the job again: with an empty list if Sentry shows nothing.

A service with no idempotency keys needs `happened(nth, *arguments)`, which asks the
service whether it holds the nth such action of this run. If it does, a call that was
announced before is not run again, and a call that was not raises Incomplete: Sentry does
not show all that was done. Identical calls to such a tool run one after the other.

If the tool raises, is cancelled, or is given up on by a framework's timeout, the next
call of the same identity gets the same key: the action may have happened. Once the agent
has gone on to another guarded action, that next call may just as well be a new one, so
it raises Ambiguous and runs nothing. A step number in `identity` tells the two apart.
A timeout is seen from the tool's own Sentry span, which ends when the framework stops
waiting. Tools called side by side are told apart by the name of the tool; where their
spans could be each other's and do not agree, the next like call raises Ambiguous.

A revived run that makes a new call to a tool while the dead run's calls to that tool
are still unmatched has gone off course: it raises Diverged and runs nothing.

Arguments a model words differently each time, such as a note, belong outside `identity`.

Sentry rewrites values that look sensitive, such as card numbers. Set PLUG_SECRET to the
same random string for a run and its revival, and calls are matched by a keyed
fingerprint of the real arguments instead. Without it, a revival that meets a rewritten
value raises Unmatchable and runs nothing.
"""

import asyncio
import collections
import contextvars
import functools
import hashlib
import hmac
import inspect
import json
import os
import re
import threading
import time
import weakref

import sentry_sdk

_key = contextvars.ContextVar("plug_key")
# Everything below is keyed by (conversation, ...). A queued call is (key, occurrence).
_replay = collections.defaultdict(collections.deque)  # the dead runs' calls
_open = collections.defaultdict(list)  # attempts not known to have been answered
_started = {}  # when each call was last made
_dead = {}  # key of a dead run's call: the trace it was announced in
_unclaimed = collections.Counter()  # dead calls not yet repeated, per tool
_occurrences = collections.Counter()  # intents so far, per call
_sequence = collections.Counter()  # number of the latest intent
_unconfirmed = set()  # conversations with an intent that Sentry may or may not hold
_unshown = set()  # conversations whose service holds an action Sentry does not show
_twice = set()  # (conversation, tool) with one step announced by two processes
_revived = set()  # conversations this process has recovered: it did not start them
_claim = threading.Condition()
_watching = threading.Lock()
# Per transport: the span IDs being waited for, and those Sentry has accepted.
_receipts = weakref.WeakKeyDictionary()
_names = {}
_tools = {}  # the open spans of tool calls, each with the scope it was opened on
_opened = contextvars.ContextVar("plug_opened", default=None)  # the last one in this context
REWRITTEN = re.compile(
    r"\[(?:Filtered|creditcard|email|ip|redacted|pemkey|ssn|usssn)\]"
)
# A fingerprint is spelled in these, so that nothing in it can look like a number.
LETTERS = str.maketrans("0123456789abcdef", "abcdefghijklmnop")


class Stop(BaseException):
    """Running the tool could not be shown to be safe, so it was not run.

    Not an Exception, so that a framework does not turn it into a message for the model
    and carry on as if the step were done."""


class Unsent(Stop):
    """Sentry did not confirm the intent, so a revival would not know of the action."""


class Diverged(Stop):
    """The revived run is doing something else than the dead run did."""


class Unmatchable(Stop):
    """The dead run's calls cannot be told apart, so none of them may run again."""


class Incomplete(Stop):
    """Sentry's record of the dead runs has a gap, or two of them used one number."""


class Ambiguous(Stop):
    """This is either a retry or a new action, and nothing tells which."""


def _noting(start_span):
    """Keep the open spans of tool calls: calls made side by side share one scope, and its
    current span is only the last that was opened."""

    @functools.wraps(start_span)
    def noted(scope, *args, **kwargs):
        span = start_span(scope, *args, **kwargs)
        operation = span.get_attributes().get("gen_ai.operation.name")
        if span.sampled and (
            operation == "execute_tool" or span.name.startswith("execute_tool")
        ):
            for ended in [each for each in list(_tools) if each.end_timestamp]:
                _tools.pop(ended, None)
            _tools[span] = scope
            _opened.set(span)
        return span

    return noted


sentry_sdk.Scope.start_span = _noting(sentry_sdk.Scope.start_span)


class _Attempt:
    """One run of a guarded tool, from before it is announced."""

    def __init__(self, tool):
        conversation = sentry_sdk.get_current_scope().get_conversation_id()
        calls = {
            span
            for span, scope in list(_tools.items())
            if span.end_timestamp is None and scope.get_conversation_id() == conversation
        }
        self.named = {
            span
            for span in calls
            if span.get_attributes().get("gen_ai.tool.name", tool) == tool
        }
        # One of these is the span the framework opened for this call. A tool it knows by
        # another name, or one called by another tool, can be in any of them.
        self.spans = self.named or calls
        if _opened.get() in self.spans:
            self.spans = {_opened.get()}
        self.traced = bool(self.spans)
        if not self.traced:
            span = sentry_sdk.get_current_span()
            self.spans = {span} if span and span.end_timestamp is None else set()
        self.place = None  # (conversation, call) once claimed
        self.key = self.occurrence = None  # the intent span's ID, and which such call
        self.action = None  # the key the service is given
        self.known = False  # Sentry showed the call before, or it retries one
        self.running = True
        self.ended = None  # when it raised or was cancelled
        self.late = set()  # the spans that had ended when it returned
        self.before = []  # earlier attempts at the same action

    def dropped(self):
        """When the caller stopped waiting without a result, or None."""
        if self.ended is not None:
            return self.ended
        # The tool outlived its span, or returned and yet the span says it failed.
        ends = [
            span.end_timestamp.timestamp()
            for span in self.spans
            if span.end_timestamp
            and (self.running or span in self.late or span.status == "error")
        ]
        if ends and len(ends) < len(self.spans):
            raise Ambiguous(
                "an earlier call like this one ran beside others, and their spans do not "
                "show whether its result was taken: add what tells two such actions "
                "apart, such as a step number, to `identity`"
            )
        return min(ends, default=None)

    def failed(self):
        """The action may or may not have happened: a retry must use the same key."""
        with _claim:
            self.running = False
            self.ended = time.time()
            _claim.notify_all()

    def returned(self):
        """Whether the framework took the result shows once the tool's span has ended."""
        with _claim:
            self.running = False
            self.late = {span for span in self.spans if span.end_timestamp}
            # An agent's own span can fail long after this result was taken.
            if not self.late and not self.traced:
                self.close()
            _claim.notify_all()

    def close(self):
        with _claim:
            if self in _open[self.place]:
                _open[self.place].remove(self)
            _claim.notify_all()

    def beside(self, other):
        """Whether the two are different calls of the framework, both waited for."""
        if not self.spans & other.spans:
            return bool(self.spans and other.spans)
        # Named after the tool, there is one span for each call of it.
        return bool(self.named) and len(self.spans | other.spans) > 1

    def unshown(self, why):
        """The service did what Sentry does not show: this job must not go on."""
        with _claim:
            _unshown.add(self.place[0])
        raise Incomplete(why)

    def check_alone(self):
        """Before asking the service: an earlier attempt could still act after it answers."""
        if any(earlier.running for earlier in self.before):
            raise Ambiguous("an earlier attempt at this action has not finished yet")


def current_key():
    """The idempotency key of the guarded tool that is running.

    Every process of the job works it out alike, with nothing read from Sentry."""
    return _called().action


def _called():
    attempt = _key.get(None)
    if attempt is None:
        raise LookupError(
            "ask inside a guarded tool, on the thread or task that runs it, and hand the "
            "key to any thread the tool starts"
        )
    return attempt


def seen_before():
    """For the tool to call when the service says it already had this key.

    Sentry's record must then show the call as well. If it does not, the record is
    behind the service, or another job is using this conversation id: this call stops, and
    so does every later one of the conversation until `recover` is called.

    Call it only for the answer to the first request. If the tool or its HTTP client
    retries by itself, a repeat is seen because of your own first try: turn the client's
    retries off, or do not call this. It is no protection against two jobs on one id: once
    `recover` was given the other job's spans, its calls look like this job's own."""
    attempt = _called()
    if not attempt.known:
        attempt.unshown(
            "the service had seen this key before and Sentry does not show the call: its "
            "record is not complete yet, another job uses this conversation id, or the "
            "tool's own client sent the request twice"
        )


def _action(conversation, name, arguments, occurrence):
    """The key of the nth call like this one. The secret has no part in it: two lives that
    disagree about PLUG_SECRET must still agree about the key."""
    said = json.dumps([conversation, name, arguments, occurrence])
    return hashlib.sha256(said.encode()).hexdigest()[:32].translate(LETTERS)


def _announced(span):
    """What an intent of @guard says: (number, name, arguments, mark, print, fresh), or
    Unmatchable if nobody can tell which call it was."""
    name = span.get("gen_ai.tool.name")
    arguments = span.get("gen_ai.tool.call.arguments")
    words = str(span.get("span.name", "")).split()
    if name is None or arguments is None or words[:2] != ["tool_intent", name]:
        raise Unmatchable("an intent came back from Sentry with fields removed")
    fresh = words[-1] != "revived"  # announced by a process that had recovered nothing
    if not fresh:
        words.pop()
    mark, key_print = (*words[3:5], None, None)[:2]
    if mark:
        tag = _fingerprint("plug")[:6] if os.environ.get("PLUG_SECRET") else None
        if mark.split(".")[0] != tag:
            raise Unmatchable("set PLUG_SECRET to the one the dead run used")
    elif REWRITTEN.search(arguments):
        raise Unmatchable(f"Sentry rewrote the arguments of {name}")
    return int(words[2]), name, arguments, mark, key_print, fresh


def unannounced(keys, spans):
    """Those of the keys a service holds that no intent among the spans stands for.

    An intent of plug.coder stands for its own span ID. One of @guard stands for the key
    of the action it names: worked out here from what the span says, or, when it was
    written with PLUG_SECRET, recognised by the fingerprint of the key in its name.
    Unmatchable if an intent cannot be tied to any key: waiting for more will not help."""
    held = {span["span_id"] for span in spans}
    prints, steps = set(), collections.defaultdict(lambda: collections.defaultdict(set))
    for span in spans:
        if span.get("gen_ai.operation.name") != "tool_intent":
            continue
        if len(str(span.get("span.name", "")).split()) < 3:
            continue  # one of plug.coder
        number, name, arguments, _, key_print, _ = _announced(span)
        if key_print:
            prints.add(key_print)
        # Two processes may each have announced a call as this step.
        steps[span.get("gen_ai.conversation.id")][number].add((name, arguments))
    for conversation, calls in steps.items():
        count = collections.Counter()
        for number in range(1, max(calls) + 1):
            if number not in calls:
                break  # this may be a call like a later one, which moves that one's count
            for call in calls[number]:
                count[call] += 1
                held.add(_action(conversation, *call, count[call]))
    secret = os.environ.get("PLUG_SECRET")
    return {
        key
        for key in keys
        if key not in held and not (secret and _fingerprint(key) in prints)
    }


def _fingerprint(text):
    """Keyed, so the fingerprint itself gives nobody without the secret a way to guess."""
    secret = os.environ["PLUG_SECRET"].encode()
    return (
        hmac.digest(secret, text.encode(), hashlib.sha256).hex()[:24].translate(LETTERS)
    )


def _mark(name, arguments):
    """What identifies a call whatever Sentry rewrites: the secret's tag, then its own."""
    if not os.environ.get("PLUG_SECRET"):
        return None
    return f"{_fingerprint('plug')[:6]}.{_fingerprint(name + chr(10) + arguments)}"


def forget():
    """Drop everything recovered or remembered."""
    held = (_replay, _open, _started, _unclaimed, _occurrences, _sequence, _dead)
    for each in (*held, _unconfirmed, _unshown, _twice, _revived):
        each.clear()


def report_death(conversation, spans):
    """Open a Sentry issue for a run that died: a killed process cannot report itself."""
    spans = sorted(spans, key=lambda s: float(s["precise.start_ts"]))
    intents = [s for s in spans if s.get("gen_ai.operation.name") == "tool_intent"]
    last = intents[-1].get("gen_ai.tool.name") if intents else "none"
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("conversation_id", conversation)
        scope.set_tag("dead_trace_id", spans[-1]["trace"])
        scope.set_tag("last_announced_tool", last)
        scope.fingerprint = ["plug-agent-died", last]
        sentry_sdk.capture_message(
            f"Agent run died and was revived; last announced action: {last}",
            level="error",
        )


def _conversation():
    """The conversation id, which every key is made from and the spans are found by."""
    conversation = sentry_sdk.get_current_scope().get_conversation_id()
    if not conversation:
        raise Unsent("no conversation id: a revival could not find this action")
    if not isinstance(conversation, str):
        raise Unsent("the conversation id must be text: set_conversation_id(str(...))")
    return conversation


def recover(spans):
    """Tell the tools what the dead runs announced, oldest first.

    Call it with the conversation id set, also when Sentry shows nothing: the job then
    starts from nothing, whatever this process did of it before."""
    spans = list({s["span_id"]: s for s in spans}.values())
    found = []
    numbers = collections.defaultdict(list)
    for span in spans:
        if span.get("gen_ai.operation.name") != "tool_intent":
            continue
        number, name, arguments, mark, _, fresh = _announced(span)
        conversation = span.get("gen_ai.conversation.id")
        numbers[conversation].append(number)
        # As this run will know it.
        call = mark or _mark(name, arguments) or (name, arguments)
        found.append(
            (number, conversation, name, call, span["span_id"], span["trace"], fresh)
        )
    steps = collections.defaultdict(list)
    for entry in found:
        steps[entry[1], entry[0]].append(entry)
    twice = set()
    for (conversation, _), same in steps.items():
        if len(same) == 1:
            continue
        # A step announced again by a process that had recovered is one action with one
        # key: the first intent turned up after a revival had gone on without it, or the
        # process that wrote it was not dead. Two that had recovered nothing each started
        # from nothing, and two different calls are two processes that parted ways.
        if sum(entry[6] for entry in same) > 1:
            raise Incomplete(
                f"two processes each started {conversation} from nothing: a process that "
                "was not the first made a guarded call without recover(). If one job was "
                "started twice its keys are the same and nothing ran twice; if two jobs "
                "share the id, the like actions of the second were taken for done"
            )
        if len({entry[3] for entry in same}) > 1:
            raise Incomplete(
                f"two processes of {conversation} announced different actions as the same "
                "step, and either may have acted: two were alive at once and parted ways"
            )
        twice.add((conversation, same[0][2]))
    for conversation, held in numbers.items():
        if len(set(held)) != max(held):
            raise Incomplete(f"Sentry is missing intents of {conversation}")
    runs = collections.defaultdict(list)
    for span in spans:
        if span.get("gen_ai.conversation.id"):
            runs[span["gen_ai.conversation.id"]].append(span)
    jobs = set(runs) or {_conversation()}
    # All or nothing, and recovering the same spans again changes nothing.
    for held in (_replay, _open, _started, _unclaimed, _occurrences, _sequence):
        for key in [k for k in held if (k if held is _sequence else k[0]) in jobs]:
            del held[key]
    _unconfirmed.difference_update(jobs)
    _unshown.difference_update(jobs)
    _twice.difference_update({place for place in _twice if place[0] in jobs})
    _twice.update(twice)
    _revived.update(jobs)
    # By number: two lives may have run on machines whose clocks disagree.
    for step in sorted(steps, key=lambda step: step[1]):
        for entry in steps[step]:
            _dead[entry[4]] = entry[5]
        _, conversation, name, call, key, _, _ = steps[step][0]
        _occurrences[(conversation, call)] += 1
        _replay[(conversation, call)].append((key, _occurrences[(conversation, call)]))
        _unclaimed[(conversation, name)] += 1
    for conversation, held in numbers.items():
        _sequence[conversation] = max(held)
    for conversation, held in runs.items():
        report_death(conversation, held)


def _unfinished(conversation, call, attempt):
    """The earlier attempt this one retries, or None if it is a new action."""
    for earlier in list(_open[(conversation, call)]):
        dropped = earlier.dropped()
        if dropped is None and not earlier.running:
            if all(span.end_timestamp for span in earlier.spans):
                earlier.close()  # its result was received
            continue
        if dropped is None:
            # Side by side in spans of their own, they are two actions.
            if not attempt.beside(earlier):
                raise Ambiguous(
                    "the same call is still running, and without a span for each "
                    "tool call a retry looks like a second action"
                )
            continue
        if any(
            where == conversation and other != call and at >= dropped
            for (where, other), at in _started.items()
        ):
            raise Ambiguous(
                "an earlier call like this one got no answer and the agent has "
                "moved on since: add what tells two such actions apart, such as a "
                "step number, to `identity`"
            )
        # It may have been dropped while it was being announced.
        _claim.wait_for(lambda: earlier.key or earlier not in _open[earlier.place])
        if earlier in _open[earlier.place]:
            return earlier
    return None


def _claimed(conversation, name, call, attempt, counted):
    """Register the attempt. True if it was given the key of an earlier announcement."""

    def register():
        attempt.place = (conversation, call)
        _open[attempt.place].append(attempt)
        _started[attempt.place] = time.time()

    def running():
        return any(each.running for each in _open[(conversation, call)])

    with _claim:
        if attempt.ended:
            raise Unsent("the call was cancelled before it was announced")
        if conversation in _unconfirmed:
            raise Unsent("an earlier intent of this run was not confirmed: revive the run")
        if conversation in _unshown:
            raise Incomplete(
                "the service holds an action of this run that Sentry does not show: "
                "revive the run once its record is complete"
            )
        earlier = _unfinished(conversation, call, attempt)
        if counted and not earlier and running():
            # The service only counts, so which of two landed cannot be told: in turn.
            if not _claim.wait_for(lambda: not running(), timeout=60):
                raise Ambiguous("the same call has been running for a minute")
            earlier = _unfinished(conversation, call, attempt)
        if earlier:
            earlier.close()
            attempt.before = [*earlier.before, earlier]
            attempt.key, attempt.occurrence = earlier.key, earlier.occurrence
            register()
            return True

        def ready():
            return not _unclaimed[(conversation, name)] or _replay.get(
                (conversation, call)
            )

        # Calls made side by side arrive in any order: give the recorded ones a moment.
        if not _claim.wait_for(ready, timeout=2):
            raise Diverged(
                f"this call of {name} is new, but the dead run made other calls to "
                "it that have not been repeated yet, or another task used this "
                "conversation id"
            )
        replayed = bool(_replay.get((conversation, call)))
        if replayed:
            _unclaimed[(conversation, name)] -= 1
            attempt.key, attempt.occurrence = _replay[(conversation, call)].popleft()
            _claim.notify_all()
        register()
    return replayed


def _watched():
    """(wanted, received) span IDs for the current transport."""
    transport = sentry_sdk.get_client().transport
    if transport is None:
        raise Unsent("Sentry is not initialised")
    with _watching:
        if transport not in _receipts:
            request = getattr(transport, "_request", None)
            send = getattr(transport, "_send_request", None)
            if not send or not request or inspect.iscoroutinefunction(send):
                raise Unsent("this Sentry transport cannot confirm delivery")
            wanted, received = _receipts[transport] = set(), set()
            answer = threading.local()

            def _request(*args, **kwargs):
                response = request(*args, **kwargs)
                answer.status = response.status
                return response

            def _send_request(body, headers, endpoint_type, envelope=None):
                answer.status = None
                send(
                    body,
                    headers=headers,
                    endpoint_type=endpoint_type,
                    envelope=envelope,
                )
                if envelope is None or not answer.status or answer.status >= 300:
                    return
                for item in envelope.items:
                    if item.type == "span":
                        for span in json.loads(item.get_bytes())["items"]:
                            if span["span_id"] in wanted:
                                received.add(span["span_id"])

            transport._request, transport._send_request = _request, _send_request
        return _receipts[transport]


def _send(span_id, received, timeout=10):
    """Flush until Sentry has accepted the span; one flush is not always enough."""
    deadline = time.monotonic() + timeout
    while span_id not in received:
        if time.monotonic() > deadline:
            raise Unsent("Sentry did not confirm the intent; the tool was not run")
        sentry_sdk.flush(timeout=2)
        time.sleep(0.05)


def confirmed_span(name, attributes, ended=lambda: None):
    """Write a span and return its ID only once Sentry has accepted it."""
    wanted, received = _watched()
    key = None
    try:
        with sentry_sdk.start_span(name=name, attributes=attributes) as span:
            if not span.sampled:
                raise Unsent("the intent was not sampled: trace every guarded call")
            key = span.span_id
            # Wanted before it ends: the SDK's own sender may take it at once.
            wanted.add(key)
        ended()
        with sentry_sdk.start_span(
            name="confirm tool_intent", attributes={"sentry.op": "plug.confirm"}
        ):
            _send(key, received)
    finally:
        wanted.discard(key)
        received.discard(key)
    return key


def _mark_replayed(name, arguments, key):
    """Show in the revived trace that this call is the dead run's, and link to it."""
    if key not in _dead:
        return  # a retry within this run, not a replay
    with sentry_sdk.start_span(
        name=f"already announced by the dead run: {name}",
        links=[{"trace_id": _dead[key], "span_id": key}],
        attributes={
            "sentry.op": "gen_ai.tool_replay",
            "gen_ai.operation.name": "tool_replay",
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.arguments": arguments,
        },
    ):
        pass


def _announce(name, arguments, attempt, counted):
    """Give the attempt its key, with the intent in Sentry. True if it was there before."""
    conversation = _conversation()
    if counted and (conversation, name) in _twice:
        raise Incomplete(
            f"two processes of {conversation} each announced the same call of {name}, and "
            "a service that only counts may have done it twice"
        )
    mark = _mark(name, arguments)
    call = mark or (name, arguments)
    if _claimed(conversation, name, call, attempt, counted):  # Sentry already has it
        attempt.known = True
        attempt.action = _action(conversation, name, arguments, attempt.occurrence)
        _mark_replayed(name, arguments, attempt.key)
        return True
    try:
        _number(name, arguments, conversation, mark, attempt)
    except BaseException:
        attempt.close()
        raise
    return False


def _number(name, arguments, conversation, mark, attempt):
    """Announce a new action."""
    _watched()  # refuse before numbering the call, so a refusal leaves no gap
    with _claim:
        _sequence[conversation] += 1
        number = _sequence[conversation]
        _occurrences[attempt.place] += 1
        attempt.occurrence = _occurrences[attempt.place]
    attempt.action = _action(conversation, name, arguments, attempt.occurrence)
    # With a secret, the name also carries a fingerprint of the key, so that a key the
    # service holds can be tied to its intent whatever Sentry rewrites.
    words = ["tool_intent", name, str(number)]
    words += [mark, _fingerprint(attempt.action)] if mark else []
    words += ["revived"] if conversation in _revived else []
    # A revival knows the intent by the span's own ID: Sentry's API returns a fixed set
    # of fields, and a custom attribute is not among them.
    try:
        key = confirmed_span(
            " ".join(words),
            {
                "sentry.op": "gen_ai.tool_intent",
                "gen_ai.operation.name": "tool_intent",
                "gen_ai.tool.name": name,
                "gen_ai.tool.call.arguments": arguments,
            },
        )
    except BaseException:
        # Sentry may hold it all the same. Announced again, one action would have two keys.
        with _claim:
            _unconfirmed.add(conversation)
        raise
    with _claim:
        attempt.key = key
        _claim.notify_all()


def _plain(value):
    """An identity argument as JSON, the same in the dead run and in the revived one."""
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=repr)
    if (
        type(value).__str__ is object.__str__
        and type(value).__repr__ is object.__repr__
    ):
        raise TypeError(f"{type(value).__name__} has no stable text")
    return str(value)


def guard(tool=None, *, identity=None, happened=None):
    """Decorate a tool that changes something.

    `identity` names the arguments that tell one action from another; all of them by
    default. The object a method belongs to is not one of them: if it matters, pass its
    id as an argument. `happened` is for a service without idempotency keys: called as
    happened(nth, *the tool's arguments), true if the service holds the nth such action
    of this run. It may be async for an async tool."""
    if tool is None:
        return functools.partial(guard, identity=identity, happened=happened)
    signature = inspect.signature(tool)
    unknown = set(identity or ()) - set(signature.parameters)
    if unknown:
        raise ValueError(f"identity names no such argument: {', '.join(unknown)}")
    owner = next(iter(signature.parameters), None)
    around = tool.__qualname__.rpartition(".")[0]
    if owner not in ("self", "cls") or not around or around.endswith("<locals>"):
        owner = None  # not a method
    if owner in (identity or ()):
        raise ValueError("identity cannot name the object: pass its id as an argument")
    if inspect.isgeneratorfunction(tool) or inspect.isasyncgenfunction(tool):
        raise TypeError("a generator runs after its call has returned")
    asynchronous = inspect.iscoroutinefunction(tool)
    if inspect.iscoroutinefunction(happened) and not asynchronous:
        raise TypeError("an async `happened` needs an async tool")
    name = tool.__qualname__.replace("<locals>.", "").replace("<lambda>", "lambda")
    code = getattr(tool, "__code__", None)
    place = code and (code.co_filename, code.co_firstlineno)
    if _names.setdefault(name, place) != place:
        raise ValueError(f"two guarded tools are called {name}: rename one")

    def announce(args, kwargs, attempt):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        chosen = {
            n: v
            for n, v in bound.arguments.items()
            if n != owner and (identity is None or n in identity)
        }
        try:
            arguments = json.dumps(chosen, sort_keys=True, default=_plain)
        except (TypeError, ValueError) as error:
            raise Unmatchable(f"cannot record the identity of {name}: {error}")
        return _announce(name, arguments, attempt, happened is not None)

    def already(done, replayed, attempt):
        if done and not replayed:
            attempt.unshown(f"the service holds an action of {name} Sentry does not show")
        return done

    def ran(answer):
        if inspect.isawaitable(answer):
            raise Stop(f"{name} and its `happened` must be async for this to be awaited")
        return answer

    if asynchronous:

        @functools.wraps(tool)
        async def guarded(*args, **kwargs):
            attempt = _Attempt(tool.__name__)
            token = None
            try:
                # The send waits on the network, so it must not hold up the event loop.
                replayed = await asyncio.to_thread(announce, args, kwargs, attempt)
                token = _key.set(attempt)
                if happened is not None:
                    attempt.check_alone()
                    done = happened(attempt.occurrence, *args, **kwargs)
                    if inspect.isawaitable(done):
                        done = await done
                    if already(done, replayed, attempt):
                        attempt.returned()
                        return "already done"
                result = await tool(*args, **kwargs)
                attempt.returned()
                return result
            except BaseException:
                attempt.failed()
                raise
            finally:
                if token:
                    _key.reset(token)

    else:

        @functools.wraps(tool)
        def guarded(*args, **kwargs):
            attempt = _Attempt(tool.__name__)
            token = None
            try:
                replayed = announce(args, kwargs, attempt)
                token = _key.set(attempt)
                if happened is not None:
                    attempt.check_alone()
                    done = ran(happened(attempt.occurrence, *args, **kwargs))
                    if already(done, replayed, attempt):
                        attempt.returned()
                        return "already done"
                result = ran(tool(*args, **kwargs))
                attempt.returned()
                return result
            except BaseException:
                attempt.failed()
                raise
            finally:
                if token:
                    _key.reset(token)

    return guarded
