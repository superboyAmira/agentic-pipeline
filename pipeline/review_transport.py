"""Pure parent adapter and whole-thread evidence for packet transport."""
import hashlib
import json
import re

from . import receipts, t3, usage
from .privacy import REDACTED, redact
from .settings import layers_digest

METHODS = ("direct", "ready")
PAGE_SIZE = 20000
MAX_ITEMS = 32
_REVIEW_PREFIX = "Act as the review sub-agent for this task.\n\n"
_PREAMBLE_BYTES = 2048
_COUNTERS = ("inputTokens", "outputTokens", "cachedInputTokens")
_META = ("threadId", "parentThreadId", "latestRunId", "status", "pendingRequestCount",
         "itemCount", "runCount", "settled", "relationshipToParent", "readOnly")
_ITEM = ("position", "itemId", "runId", "type")
_ORIGIN = ("messageId", "createdBy", "creationSource", "senderThreadId")
_SETUP_HOST = {*receipts.COLUMNS, *t3.RUN_IDS, *t3.SETTLEMENT_FIELDS, *t3.TIMING_FIELDS,
               "status", "clientRequestId", "changedFiles"}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def exact(actual, expected):
    # A native boolean or floating-point number is never a valid integer field.
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def opaque(value):
    return (isinstance(value, str) and 0 < len(value) <= 1024 and value.isprintable()
            and value.strip() == value and REDACTED not in value and redact(value) == value)


def pages(task, thread, run, item):
    # Native text offsets count UTF-16 code units. Hash the exact slices even
    # when a page boundary splits a surrogate pair.
    data = task.encode("utf-16-le")
    for offset in range(0, len(data) // 2, PAGE_SIZE):
        end = offset + PAGE_SIZE
        request = dict(threadId=thread, itemId=item["itemId"], maxCharsPerItem=PAGE_SIZE)
        if offset:
            request["textOffset"] = offset
        page = dict(threadId=thread, runId=run, type="user_message", **item,
                    sha256le=hashlib.sha256(data[2*offset:2*end]).hexdigest(),
                    nextTextOffset=end if 2*end < len(data) else None)
        yield dict(toolName="t3-code.t3_thread_read", input=request, page=page)


def setup_request(launch, role, lens=None):
    assignment = role + (f" ({lens})" if lens else "")
    prompt = (f"You are the assigned {assignment} reviewer. The next message will be the exact "
              "packet. Follow its delivery instructions and review only the assigned scope. "
              "For this setup turn, use no tools, make no edits, and reply exactly READY.")
    return dict(launch, clientRequestId=launch["clientRequestId"] + ".setup", mode="wait", task=prompt)


def send_request(launch, thread_id):
    """One send to the verified idle child. The clean role instruction stays in context."""
    return dict(threadId=thread_id, clientRequestId=launch["clientRequestId"],
                mode="auto", message=launch["task"])


def submission(arguments):
    """Hash the actual tool arguments, including the original packet and exact flags."""
    return layers_digest(arguments)


def _check_thread(thread, target, observed):
    """Check optional native facts before projecting away thread metadata."""
    if thread.get("runtimeMode", "auto") != "auto" or thread.get("interactionMode", "plan") != "plan":
        raise ValueError("T3 review thread access mismatch")
    route = {k: thread[k] for k in receipts._ROUTE if k in thread}
    if not route:
        return
    executed = t3.validate_observed(target, observed)
    # The thread can name either the requested model or its confirmed native execution ID.
    if (route.pop("model", target["model"]) not in (target["model"], executed)
            or route.get("executedModel", executed) != executed):
        raise ValueError("T3 review thread model mismatch")
    t3.validate_observed(target, {**target, **route})


def _project_page(text, target, observed):
    if not isinstance(text, str):
        raise ValueError("missing review tool event")
    tool = receipts.parse(text)
    if not isinstance(tool, dict) or set(tool) != {"toolName", "input", "output"}:
        raise ValueError("invalid review tool event")
    out = tool["output"]
    if (not isinstance(out, dict) or out.get("hasMore") is not False
            or not isinstance(out.get("thread"), dict) or not isinstance(out.get("items"), list)
            or len(out["items"]) != 1 or not isinstance(out["items"][0], dict)):
        raise ValueError("invalid review page")
    _check_thread(out["thread"], target, observed)
    page = out["items"][0]
    offset, text = page.get("nextTextOffset"), page.get("text")
    truncated = page.get("textTruncated")
    if (not isinstance(text, str) or truncated is not None and type(truncated) is not bool
            or (offset is not None) != (truncated is True)):
        raise ValueError("invalid review page text")
    return dict(toolName=tool["toolName"], input=tool["input"],
                page={**{k: page.get(k) for k in (*_ITEM, "messageId")},
                      "threadId": out["thread"].get("threadId"), "nextTextOffset": offset,
                      "sha256le": hashlib.sha256(text.encode("utf-16-le", "surrogatepass")).hexdigest()})


def activity(thread, items, *, truncated, target=None, observed=None):
    """Project independently read native activity, with full item text reassembled in memory.

    The adapter obtains the truncation flag from the reviewer's actual delivery preview.
    The parent's own thread-read pagination is a separate operation.
    """
    if (not isinstance(thread, dict) or type(truncated) is not bool or not isinstance(items, list)
            or len(items) > MAX_ITEMS or thread.get("activeRunId") is not None
            or any(thread.get(k) not in (None, []) for k in ("pendingBackgroundTasks", "pendingQuestionRequestIds"))):
        raise ValueError("invalid review activity")
    _check_thread(thread, target, observed)
    proof = {k: thread.get(k) for k in _META}
    proof["truncated"] = truncated
    result = []
    for raw in items:
        if (not isinstance(raw, dict) or raw.get("visibility") not in (None, "local")
                or raw.get("sourceThreadId") not in (None, thread.get("parentThreadId"))
                or raw.get("nextTextOffset") is not None or raw.get("textTruncated", False) is not False
                or any(raw.get(k) is not None for k in ("subagentId", "fileOperation", "commandDescription",
                                                        "commandInput", "commandOutput", "toolName", "input",
                                                        "output"))):
            raise ValueError("incomplete or unexpected review activity")
        kind = raw.get("type")
        entry = {k: raw.get(k) for k in _ITEM}
        if kind == "dynamic_tool":
            if raw.get("status") not in (None, "completed"):
                raise ValueError("unsettled review tool event")
            entry.update(_project_page(raw.get("text"), target, observed))
        elif kind != "reasoning":
            if not isinstance(raw.get("text"), str):
                raise ValueError("missing review item text")
            entry["sha256"] = sha(raw["text"])
            if kind == "user_message":
                entry.update({k: raw.get(k) for k in _ORIGIN})
            elif kind == "assistant_message":
                entry["size"] = len(raw["text"].encode())
        result.append(entry)
    proof["items"] = result
    return proof


def _thread(proof, ids, parent, runs):
    items = proof.get("items") if isinstance(proof, dict) else None
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        return None
    expected = dict(threadId=ids["thread_id"], parentThreadId=parent, latestRunId=ids["t3_run_id"],
                    status="completed", pendingRequestCount=0, itemCount=len(items), runCount=runs,
                    settled=True, relationshipToParent="subagent", readOnly=None,
                    items=items, truncated=proof.get("truncated"))
    if type(expected["truncated"]) is not bool or not exact(proof, expected):
        return None
    seen = set()
    for pos, item in enumerate(items):
        if (not isinstance(item, dict) or not opaque(item.get("itemId"))
                or type(item.get("position")) is not int or item["position"] != pos
                or item["itemId"] in seen):
            return None
        seen.add(item["itemId"])
    return items


def _turn(items, run, parent, task, summary, *, incoming=None, ready=False, codex=False, page_thread=None):
    """Check a closed activity grammar: one prompt, reads/markers, one answer, checkpoint."""
    if not isinstance(summary, str) or not items:
        return None
    # Only the initial delegation can be wrapped. Page the exact native text.
    first = items[0]
    wrapped = codex and incoming is None and first.get("sha256") == sha(_REVIEW_PREFIX + task)
    if wrapped:
        task = _REVIEW_PREFIX + task
    expected_pages = ()
    if page_thread is not None:
        if not codex or not opaque(first.get("messageId")):
            return None
        expected_pages = tuple(pages(task, page_thread, run,
                                     {k: first[k] for k in ("position", "itemId", "messageId")}))
    # A settled empty turn can prove receipt of the prompt, never a verdict.
    empty = not summary.strip()
    try:
        answer = dict(sha256=sha(summary), size=len(summary.encode()))
    except UnicodeError:
        return None
    calls = 0
    answered = False
    preamble = False
    for index, entry in enumerate(items):
        kind = entry.get("type")
        fields = dict(itemId=entry["itemId"], position=entry["position"], type=kind, runId=run)
        if index == 0:
            fields.update(type="user_message", sha256=sha(task))
            if incoming is not None:
                fields.update(itemId=incoming["itemId"], position=incoming["position"],
                              messageId=incoming["messageId"], createdBy="agent",
                              creationSource="mcp", senderThreadId=parent)
            else:
                message, author, source, sender = (entry.get(k) for k in _ORIGIN)
                if (ready or wrapped) and (message is None or (author, source, sender) != ("agent", "mcp", parent)):
                    return None
                if (message is not None and not opaque(message) or author not in (None, "agent")
                        or source not in (None, "mcp", "server") or sender not in (None, parent)):
                    return None
                fields.update({k: entry.get(k) for k in _ORIGIN})
        elif kind == "checkpoint" and (answered or empty) and index == len(items) - 1:
            fields["sha256"] = sha("[]")
        elif answered:
            return None
        elif kind == "assistant_message":
            digest, size = entry.get("sha256"), entry.get("size")
            if digest == answer["sha256"]:
                fields.update(answer)
                answered = True
            elif (calls < len(expected_pages) and not preamble and isinstance(digest, str)
                  and re.fullmatch("[0-9a-f]{64}", digest) and type(size) is int and 0 < size <= _PREAMBLE_BYTES):
                fields.update(sha256=digest, size=size)
                preamble = True
            else:
                return None
        elif kind == "dynamic_tool" and calls < len(expected_pages):
            fields.update(expected_pages[calls])
            calls += 1
            preamble = False
        elif kind != "reasoning" or not codex:
            return None
        if not exact(entry, fields):
            return None
    return calls if (answered or empty) and calls == len(expected_pages) else None


def _tool_counts(metrics, calls):
    return (all(type(metrics.get(k)) is int and metrics[k] == calls for k in ("tools", "toolsWithoutEdits"))
            and type(metrics.get("repeats", 0)) is int and metrics.get("repeats", 0) == 0)


def setup_settlement(raw, launch, role, lens, parent):
    """Correlate a settled setup independently of its reply or permission to send."""
    request = setup_request(launch, role, lens)
    host = raw["host"]
    if (raw["submission"] != submission(request) or not isinstance(host, dict)
            or host.keys() - _SETUP_HOST):
        raise ValueError("invalid T3 READY submission")
    fake = dict.fromkeys(receipts.COLUMNS.values())
    fake["request_id"] = request["clientRequestId"]
    setup_ids = receipts.identities(fake, host)
    t3.terminal_result(host)
    if (not receipts.complete(fake, host, setup_ids) or not all(opaque(v) for v in setup_ids.values())
            or not opaque(parent) or setup_ids["thread_id"] == parent):
        raise ValueError("invalid T3 READY settlement")
    _, reported = usage.receipt({}, raw["metrics"], [], settle=True)
    return dict(identities=setup_ids, settlement=usage.settlement(host, setup_ids, reported))


def verify_setup(raw, launch, role, lens, parent):
    """Validate the exact clean READY turn before sending anything else to its child."""
    if not isinstance(raw, dict) or set(raw) != {"host", "observed", "metrics", "activity", "submission"}:
        raise ValueError("invalid T3 READY setup")
    setup = setup_settlement(raw, launch, role, lens, parent)
    request = setup_request(launch, role, lens)
    host, metrics, proof = raw["host"], raw["metrics"], raw["activity"]
    setup_ids = setup["identities"]
    usage.validate(metrics)
    executed = t3.validate_observed(launch["target"], raw["observed"])
    if not t3.clean_review(host, setup_ids["t3_run_id"]) or not executed or not _tool_counts(metrics, 0):
        raise ValueError("invalid T3 READY settlement")
    items = _thread(proof, setup_ids, parent, 1)
    if (items is None or proof["truncated"] or _turn(items, setup_ids["t3_run_id"], parent, request["task"],
                                                    "READY", ready=True, codex=can_page(launch)) != 0):
        raise ValueError("unexpected T3 READY activity")
    return dict(setup, activity=layers_digest(items), count=len(items), executed=executed)


def can_page(launch):
    return launch["target"]["providerInstanceId"] == "codex"


def parent_thread(db, row):
    parents = db.execute("""SELECT thread_id FROM sessions WHERE task_id=? AND run_id=? AND generation=?""",
                         (row["task_id"], row["run_id"], row["generation"])).fetchall()
    if len(parents) != 1 or not opaque(parents[0][0]):
        raise ValueError("review transport requires a bound parent thread")
    return parents[0][0]


def bind(db, job, details, ids, raw):
    """Validate the transmitted request and pin the declared transport before settlement."""
    parent = parent_thread(db, job)
    launch = details["launch"]
    method = details["review_packet_v1"]["transport_v2"]
    ready = method == "ready"
    expected = {"submission", "started"} if ready else {"submission"}
    args = send_request(launch, ids["thread_id"]) if ready else launch
    if (not opaque(parent) or not all(opaque(v) for v in ids.values()) or parent == ids["thread_id"]
            or not isinstance(raw, dict) or raw.keys() != expected
            or raw["submission"] != submission(args)):
        raise ValueError("invalid T3 review submission")
    binding = dict(agent=job["id"], parent=parent, identities=ids, submission=raw["submission"])
    if ready:
        setup = receipts.saved_setup(db, job, details)
        if not setup or setup.get("blocked"):
            raise ValueError("missing authorized READY setup")
        setup_ids = setup["identities"]
        if (setup_ids["thread_id"] != ids["thread_id"]
                or setup_ids.get("environment_id") != ids.get("environment_id")
                or any(setup_ids[k] == ids[k] for k in ("t3_task_id", "t3_run_id"))):
            raise ValueError("invalid T3 READY and review identities")
        started = raw["started"]
        if (not isinstance(started, dict)
                or started.keys() != {"delivery", "messageId", "itemId", "position", "taskId", "threadId", "runId"}
                or started["delivery"] != "started" or started["taskId"] != ids["t3_task_id"]
                or started["threadId"] != ids["thread_id"] or started["runId"] != ids["t3_run_id"]
                or not opaque(started["messageId"])
                or not opaque(started["itemId"]) or not exact(started["position"], setup["count"])):
            raise ValueError("invalid T3 review send")
        binding.update(setup=setup, incoming={k: started[k] for k in ("itemId", "messageId", "position")})
    return binding


def settle(db, job, details, host, reported, *, native):
    """Return the proven read count and digest, or insufficient transport evidence."""
    previous = details.get("receipt_v1", {})
    binding = previous.get("event", {}).get("review_delivery_v2")
    if not native or not binding or job["status"] != "running" or previous.get("structured") is not True:
        return None
    rows = db.execute("""SELECT json_extract(details,'$.review_delivery_v2') FROM events
        WHERE task_id=? AND run_id=? AND generation=? AND kind='agent_result'
        AND json_extract(details,'$.request_id')=? AND json_extract(details,'$.status')='running'""",
        (job["task_id"], job["run_id"], job["generation"], job["request_id"])).fetchall()
    ids = binding["identities"]
    if (len(rows) != 1 or not rows[0][0] or not exact(json.loads(rows[0][0]), binding)
            or previous.get("generation") != job["generation"] or previous.get("stored_status") != "running"
            or binding["agent"] != job["id"] or any(job[k] != v for k, v in ids.items())
            or not t3.clean_review(host, ids["t3_run_id"])):
        return None
    launch, setup = details["launch"], binding.get("setup")
    parent, run = binding["parent"], ids["t3_run_id"]
    proof = host.get("reviewActivityV2")
    items = _thread(proof, ids, parent, 2 if setup else 1)
    if items is None or binding["submission"] != submission(send_request(launch, ids["thread_id"]) if setup else launch):
        return None
    if setup:
        start = usage._instant(host.get("startedAt"))
        end = setup["settlement"]["ended"]
        if (layers_digest(items[:setup["count"]]) != setup["activity"]
                or start is not None and end is not None and start < end
                or (details.get("observed") or {}).get("executedModel") != setup["executed"]):
            return None
        items = items[setup["count"]:]
    calls = _turn(items, run, parent, launch["task"], details["summary"], incoming=binding.get("incoming"),
                  codex=can_page(launch), page_thread=ids["thread_id"] if proof["truncated"] else None)
    if calls is None or not _tool_counts(reported, calls):
        return None
    return dict(reads=calls, activity=layers_digest(proof), submission=binding["submission"])


def measurements(binding, metrics, reported):
    """Conserve combined child spend without adding a second usage row."""
    setup = binding.get("setup")
    if not setup:
        return metrics
    init = setup["settlement"]["reported"]
    combined = {k: init[k] + reported[k] for k in _COUNTERS
                if type(init.get(k)) is int and type(reported.get(k)) is int
                and init[k] + reported[k] < 2**63}
    return {**{k: v for k, v in metrics.items() if k not in _COUNTERS}, **combined}
