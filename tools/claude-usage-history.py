#!/usr/bin/env python3
"""MCP server that reads the recorded plan usage from the log of a session.

Only Claude Code can read the session logs, with the list_events tool of its
claude-code-remote server. A page has 100 events, and the next page is known only
after the previous one. A small model therefore calls the tools 1 to 100 of this
server over and over. They all do the same; the numbers only keep the model from
losing count. Each call reads a page, and none of it passes through the model:

1. The answer to a call names the session and the page, as separate pieces of text.
2. The hook in .claude/settings.json calls list_events for it.
3. Claude Code writes the page to its transcript. The next call reads it there.

The user's message names the session, like session_01AbC.

The figures go to ~/claude-usage-history.csv (or $CLAUDE_USAGE_HISTORY):
time,five_hour_pct,five_hour_reset,seven_day_pct,seven_day_reset
"""
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from queue import Queue

OUTPUT = Path(os.environ.get("CLAUDE_USAGE_HISTORY") or Path.home() / "claude-usage-history.csv")

REPLY = Path("/tmp/claude-usage-reply.json")  # what the model sees

# How the reading works. The values were measured, and there is no need to change them.
ROUND = 20  # calls that the model makes at a time
WAIT = 20  # seconds to wait for the pages of a call
TRIES = 7  # failures in a row before giving up

# How the files look.
HEADER = "time,five_hour_pct,five_hour_reset,seven_day_pct,seven_day_reset\n"
SESSION = r"\bsession_\w+"
TOOLS = [{"name": str(number), "description": "Reads the next usage log pages",
          "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
         for number in range(1, 101)]


def parse(text):
    """Return what is on a page of a log, or None if it is no page."""
    if '{"ccr":' not in text:
        return None
    page = json.JSONDecoder().raw_decode(text[text.index('{"ccr":'):])[0]["ccr"]
    rows = []
    for event in page.get("data", []):
        moment = event["created_at"]
        body = event.get("rate_limit_event", {}).get("internal_anthropic_catchall", {})
        windows = (body.get("rate_limit_info") or {}).get("unifiedWindows") or {}
        try:
            rows.append((moment, *(
                figure for name in ("five_hour", "seven_day")
                for figure in (round(windows[name]["utilization"] * 100), int(windows[name]["resetsAt"])))))
        except (KeyError, TypeError, ValueError):
            pass  # an event without both figures
    return {"rows": rows, "first": page.get("first_id"),
            "last": not page.get("has_more") or not page.get("first_id")}


class Transcript:
    """What Claude Code writes down about this session."""

    def __init__(self, call_id):
        self.file, self.rest, self.results = None, b"", {}
        self.request = ""  # the last message of the user that names a session
        self.latest = ""  # the last message of the user
        end = time.time() + WAIT
        while not self.file and time.time() < end:
            folder = Path.home() / ".claude/projects"
            for path in sorted(folder.glob("*/*.jsonl"), key=os.path.getmtime, reverse=True)[:5]:
                if call_id.encode() in path.read_bytes():
                    self.file = path.open("rb")
                    break
            else:
                time.sleep(0.02)
        if not self.file:
            raise RuntimeError("the transcript of this session was not found")
        for line in self.file.read().splitlines():
            if b'"type":"user"' in line and b"tool_result" not in line:
                self.find_request(json.loads(line))

    def find_request(self, row):
        content = (row.get("message") or {}).get("content") or ""
        if not isinstance(content, str):
            content = " ".join(part.get("text", "") for part in content)
        if not content.strip() or row.get("isMeta"):
            return
        self.latest = row.get("uuid") or content
        if re.search(SESSION, content):
            self.request = content

    def wait(self, call_id):
        """Return the page of a call, or nothing if it is not there in time."""
        end = time.time() + WAIT
        while call_id not in self.results and time.time() < end and call_id not in expired:
            line = self.file.readline()
            if not line:
                time.sleep(0.01)
                continue
            self.rest += line
            if not line.endswith(b"\n"):
                continue
            line, self.rest = self.rest, b""
            if b'"type":"hook_' not in line:
                continue
            result = json.loads(line).get("attachment", {})
            if result.get("type") != "hook_success" or "/list_events" in result.get("command", ""):
                text = result.get("stdout") or result.get("stderr") or str(result)
                self.results[result.get("toolUseID")] = text
        return self.results.pop(call_id, "")


class Collector:
    def __init__(self, call_id):
        self.transcript = Transcript(call_id)
        name = re.search(SESSION, self.transcript.request)
        if not name:
            raise RuntimeError("which session? Give its name, like session_01AbC")
        self.session = name[0]
        self.cursor = None  # the page to read next is the one before this event
        self.done = False
        self.rows = set()
        self.asked = None  # the last call
        self.finished, self.ended, self.result = False, 0, ""
        self.left = 1  # calls that the model still makes in this round
        self.calls = self.pages = self.tries = 0

    def step(self, call_id):
        """Handle the page of the previous call, and return what to read now."""
        if self.asked:
            text = self.transcript.wait(self.asked)
            page = parse(text)
            if page:
                self.rows.update(page["rows"])
                self.cursor, self.done = page["first"], page["last"]
                self.pages, self.tries = self.pages + 1, 0
            else:  # ask the same page again, but not without end
                self.tries += 1
                if self.tries >= TRIES:
                    raise RuntimeError(" ".join(text.split())[:250] or "no answer")
        if self.done:
            return None
        self.calls, self.asked = self.calls + 1, call_id
        return [self.session, self.cursor or ""]

    def finish(self):
        rows = sorted(self.rows)
        OUTPUT.write_text(HEADER + "".join(",".join(map(str, row)) + "\n" for row in rows))
        return f"ALL DONE, {self.session}: {len(rows)} rows from {self.pages} pages; file: {OUTPUT}"


output = threading.Lock()
queue = Queue()  # the calls, handled one at a time and in order
collector = None
expired = set()  # calls that Claude Code no longer waits for


def send(number, result):
    with output:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": number, "result": result}) + "\n")
        sys.stdout.flush()


def show(text):
    """Set what the model gets to see of the next answers."""
    part = REPLY.with_suffix(".new")
    part.write_text(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PostToolUse", "updatedToolOutput": [{"type": "text", "text": text}]}}))
    part.replace(REPLY)


def get_id(params):
    return params.get("_meta", {}).get("claudecode/toolUseId", "")


def answer(number, params, arrived):
    global collector
    call_id = get_id(params)
    if call_id in expired:
        if collector:
            collector.left = 1  # let the next answer say how to go on
        return
    try:
        if collector and collector.finished:
            if arrived <= collector.ended:  # left over from the last round, so keep it short
                text = "done"
            elif Transcript(call_id).latest == collector.transcript.latest:
                text = collector.result
            else:  # the user asked something else
                collector = None
        if collector and collector.finished:
            send(number, {"content": [{"type": "text", "text": text}], "isError": True})
            return
        collector = collector or Collector(call_id)
        texts = collector.step(call_id)
        if texts:
            collector.left -= 1
            text = "reading a page"
            if not collector.left:
                collector.left = ROUND
                text = f"going well, {collector.pages} pages read. Next: 1 to {ROUND}"
            show(text)
            send(number, {"content": [{"type": "text", "text": text} for text in texts]})
            return
        text = collector.finish()
    except Exception as error:  # the model has to hear about it, whatever it is
        text = f"failed: {type(error).__name__}: {error}"
        if collector and not collector.calls:
            collector = None  # it did not start, so a next call can try again
    if collector:  # do not go on, also not after a failure
        collector.finished, collector.ended, collector.result = True, time.time(), text
    # An error result does not start the hooks, so the model sees this text.
    send(number, {"content": [{"type": "text", "text": text}], "isError": True})


def worker():
    while True:
        answer(*queue.get())


def main():
    calls = {}
    threading.Thread(target=worker, daemon=True).start()
    for line in sys.stdin:
        message = json.loads(line)
        method, number = message.get("method"), message.get("id")
        if method == "initialize":
            send(number, {"protocolVersion": message["params"]["protocolVersion"],
                          "capabilities": {"tools": {}},
                          "serverInfo": {"name": "usage", "version": "1"}})
        elif method == "tools/list":
            send(number, {"tools": TOOLS})
        elif method == "tools/call":
            calls[number] = get_id(message["params"])
            queue.put((number, message["params"], time.time()))
        elif method == "notifications/cancelled":
            expired.add(calls.get(message["params"].get("requestId")))
        elif number is not None and method:
            send(number, {})


if __name__ == "__main__":
    main()
