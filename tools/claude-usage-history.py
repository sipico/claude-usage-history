#!/usr/bin/env python3
"""MCP server that collects recorded plan usage for as few tokens as possible.

Only Claude Code can read the session logs, with the list_events tool of its
claude-code-remote server. A page has 100 events, and the next page is known only
after the previous one. A small model therefore calls the tools 1 to 100 of this
server over and over. They all do the same; the numbers only keep the model from
losing count. Each call reads SLOTS pages, and none of it passes through the model:

1. The answer to a call lists sessions and pages, as separate pieces of text.
2. The hooks in .claude/settings.json call list_events for each of them. Only tools 1
   to 5 also list the sessions, because an account can do that 1000 times an hour. To
   save tokens the model does not see the list of pages, only how many are being read.
3. Claude Code writes the pages to its transcript. The next call reads them there.

The pages of one log are read one after another, but those of many sessions at the
same time.

A page does not say which hook it came from. What is on it carries an internal
session number, but a page can be empty, and the number of a session is not known
before its first page. So each call has unclear pages of at most one session.

The week comes from the user's message: "this week", "last week", "2 weeks ago" or
a date in it. Its start and end come from the reset time in the figures themselves.

The figures go to ~/claude-usage-history.csv (or $CLAUDE_USAGE_HISTORY):
time,five_hour_pct,five_hour_reset,seven_day_pct,seven_day_reset
"""
import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Queue

OUTPUT = Path(os.environ.get("CLAUDE_USAGE_HISTORY") or Path.home() / "claude-usage-history.csv")

# How Claude's limits work.
WEEK, WINDOW = timedelta(days=7), timedelta(hours=5)

# These belong to .claude/settings.json: change them only together.
SLOTS = 16  # the number of list_events hooks: pages that are read at the same time
LISTERS = 5  # the first tools also list the sessions, see the second matcher
REPLY = Path("/tmp/claude-usage-reply.json")  # what the model sees

# How the reading works. The values were measured, and there is no need to change them.
ROUND = 300  # seconds that a round of calls can take, at most half the timeout in .mcp.json
WAIT = 20  # seconds to wait for the pages of a call
TRIES = 7  # calls in a row with a failure before giving up

# How the files look.
HEADER = "time,five_hour_pct,five_hour_reset,seven_day_pct,seven_day_reset\n"
TOOLS = [{"name": str(number), "description": "Reads the next usage log pages",
          "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
         for number in range(1, 101)]


class Session:
    def __init__(self, row):
        self.name, self.created = row["id"], row["created_at"]
        running = row["session_status"] == "SESSION_STATUS_RUNNING"
        self.updated = "9" if running else row["updated_at"]
        self.lasted = (datetime.fromisoformat(row["updated_at"][:19])
                       - datetime.fromisoformat(self.created[:19]))
        self.numbers = set()  # the internal numbers in its pages: it gets a new one now and then
        self.cursor = None  # the page to read next is the one before this event
        self.done = False
        self.at = "9"  # how far back it was read
        self.unclear = False  # its page could not be told from another one
        self.asked = 0  # the last call that it was in

    def take(self, page, start):
        self.numbers.update(page["numbers"])
        self.cursor, self.unclear = page["first"], False
        self.at = min(self.at, page["from"])
        self.done = page["last"] or self.at < start


def parse(text):
    """Return what is on a page of a log, or None if it is no page."""
    if '{"ccr":' not in text:
        return None
    page = json.JSONDecoder().raw_decode(text[text.index('{"ccr":'):])[0]["ccr"]
    rows, moments, numbers = [], ["9"], set()
    for event in page.get("data", []):
        moment = event["created_at"]
        kind = next((event[kind] for kind in ("rate_limit_event", "system", "result") if kind in event), {})
        body = kind.get("internal_anthropic_catchall", {})
        numbers.update([body["session_id"]] if body.get("session_id") else [])
        moments.append(moment)
        windows = (body.get("rate_limit_info") or {}).get("unifiedWindows") or {}
        try:
            rows.append((moment, *(
                figure for name in ("five_hour", "seven_day")
                for figure in (round(windows[name]["utilization"] * 100), int(windows[name]["resetsAt"])))))
        except (KeyError, TypeError, ValueError):
            pass  # an event without both figures
    return {"rows": rows, "from": min(moments), "numbers": numbers, "first": page.get("first_id"),
            "last": not page.get("has_more") or not page.get("first_id")}


class Transcript:
    """What Claude Code writes down about this session."""

    def __init__(self, call_id):
        self.file, self.rest, self.results = None, b"", {}
        self.request = ""  # the user's message about a week, or else the last one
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
        about = r"week|days|month|\d{4}-\d\d-\d\d"
        if re.search(about, content, re.I) or not re.search(about, self.request, re.I):
            self.request = content

    def wait(self, call_id, number):
        """Return the pages and session lists of a call, or what is there in time."""
        end = time.time() + WAIT
        while (len(self.results.get(call_id, [])) < number and time.time() < end
               and call_id not in expired):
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
            command = result.get("command", "")
            # A failed request is written down without its command, but its text names it.
            if result.get("type") != "hook_success" or "/list_" in command:
                text = result.get("stdout") or result.get("stderr") or str(result)
                is_list = "/list_sessions" in command or (
                    not command and re.search("list.sessions", text[:200]) is not None)
                self.results.setdefault(result.get("toolUseID"), []).append((is_list, text))
        results = self.results.pop(call_id, [])
        return ([text for is_list, text in results if not is_list],
                [text for is_list, text in results if is_list])


NUMBERS = "zero one two three four five six seven eight nine ten eleven twelve".split()


def asked_week(request):
    """Return the week that the user asked for: a date in it, or how many weeks ago."""
    date = re.search(r"\d{4}-\d\d-\d\d", request)
    if date:
        return datetime.fromisoformat(date[0])
    ago = re.search(rf"\b(\d+|an?|{'|'.join(NUMBERS)}) weeks? ago", request, re.I)
    if ago:
        number = ago[1].lower()
        return int(number) if number.isdigit() else NUMBERS.index(number) if number in NUMBERS else 1
    if re.search(r"\bweek before last\b", request, re.I):
        return 2
    if re.search(r"\b(last|previous|past) week\b", request, re.I):
        return 1
    if (re.search(r"\b(this|current|running) week\b", request, re.I)
            or not re.search(r"week|days|month|\bago\b|yesterday", request, re.I)):
        return 0
    raise RuntimeError('which week? Say "this week", "last week", "3 weeks ago" or a date in it, like 2026-01-31')


def find_week(request, reset):
    """Return the start and end of the week that the user asked for."""
    reset = datetime.fromtimestamp(reset, timezone.utc).replace(tzinfo=None)
    now, asked = datetime.now(timezone.utc).replace(tzinfo=None), asked_week(request)
    now = asked + timedelta(hours=23) if isinstance(asked, datetime) else now - asked * WEEK
    start = reset + (now - reset) // WEEK * WEEK
    return start, start + WEEK


class Collector:
    def __init__(self, call_id):
        self.transcript = Transcript(call_id)
        asked_week(self.transcript.request)  # stops here if it is not clear
        self.week = None  # not known before the first figures
        self.first, self.start, self.end = "", "", "9"  # keep from, read back to, keep until
        self.sessions, self.rows = [], set()
        self.listed = ""  # list the sessions after this one, or None when all are known
        self.asked = None
        self.finished, self.ended, self.result = False, 0, ""
        self.told = 0  # failures that the model knows of
        self.left = 1  # calls that the model still makes in this batch
        self.calls = self.pages = self.tries = self.failures = 0
        self.problem = ""  # the last failure
        self.round = (time.time(), 0)  # when this round of calls started, and at which call
        self.began = time.time()

    def set_week(self):
        """Find the week with the newest figures, and drop the other sessions."""
        self.week = find_week(self.transcript.request, max(self.rows)[4])
        # The first 5-hour window of the week can start before the week does.
        self.first = self.start = (self.week[0] - WINDOW).isoformat()
        self.end = self.week[1].isoformat()
        self.sessions = [session for session in self.sessions if self.in_week(session)]
        for session in self.sessions:
            session.done = session.done or session.at < self.start

    def unread(self):
        return [session for session in self.sessions if not session.done]

    def in_week(self, session):
        return session.created < self.end and session.updated >= self.start

    def step(self, call_id, listing):
        """Handle the results of the previous call, and return what to read now."""
        if self.asked:
            previous, asked, listed = self.asked
            pages, lists = self.transcript.wait(previous, SLOTS + listed)
            if previous not in expired:  # else its hooks did not run, so ask again
                self.sort_out(asked, pages)
                if listed and self.listed is not None:
                    self.add_sessions(lists, [text for text in pages if "session_id is" not in text])
            if not self.week and self.rows:
                self.set_week()
        # Pages that can be unclear: one per call, the longest ago first.
        doubt = [session for session in self.unread() if session.unclear or not session.numbers]
        ready = [session for session in self.unread() if session not in doubt]
        if not self.week:  # one session is enough to find it: this one, or else the one before
            doubt.sort(key=lambda session: session.created, reverse=True)
            ready = [] if doubt else ready
        asked = sorted(doubt[:1] if not self.week else doubt, key=lambda session: session.asked)[:1]
        asked = (asked + ready)[:SLOTS]
        for session in asked:
            session.asked = self.calls + 1
        self.calls += 1
        if not asked and self.listed is None:
            self.asked = None
            return None
        self.asked = (call_id, asked, listing)
        texts = [text for session in asked for text in (session.name, session.cursor or "", "system")]
        texts += ["", "", "result"] * (SLOTS - len(asked))
        return [*texts, "none" if self.listed is None else self.listed]

    def add_sessions(self, lists, others):
        """Add the sessions of the week from a page of the list."""
        found = [text for text in lists if '{"ccr":' in text]
        if not found:
            self.fail("".join(lists[:1] or others[:1] or ["no answer"]))
            return
        page = json.JSONDecoder().raw_decode(found[0][found[0].index('{"ccr":'):])[0]["ccr"]
        found = [Session(row) for row in page.get("data", [])]
        self.sessions += [session for session in found if self.in_week(session)]
        # Long sessions need the most calls, so they start first.
        self.sessions.sort(key=lambda session: session.lasted, reverse=True)
        self.listed = page.get("last_id") if page.get("has_more") else None

    def sort_out(self, asked, results):
        """Give every page to the session that it belongs to."""
        pages, failures = [], []
        for text in results:
            page = parse(text)
            if page:
                pages.append(page)
                self.rows.update(page["rows"])
            elif "session_id is required" not in text:  # that is an empty slot
                failures.append(text)
        self.pages += len(pages)
        failures += ["no result"] * (len(results) < SLOTS)
        left = []  # the sessions that have no page yet
        for session in asked:
            mine = [page for page in pages if page["numbers"] & session.numbers]
            if len(mine) == 1:
                session.take(mine[0], self.start)
                pages.remove(mine[0])
            else:
                left.append(session)
        # A page with an unknown number can also be of a session that got a new number. So it
        # goes to a session only if all others have theirs; else they are asked again, apart.
        if len(left) == len(pages) == 1 and not failures:
            left.pop().take(pages[0], self.start)
        for session in left:
            session.unclear = True
        if failures:
            self.fail(failures[0])
        else:
            self.tries = 0

    def fail(self, text):
        """Count a failure. What failed is asked again, but not without end."""
        self.tries += 1
        self.failures += 1
        self.problem = " ".join(text.split())[:250]
        if self.tries >= TRIES:
            raise RuntimeError(self.problem)

    def next_round(self):
        """Say how many calls the model makes now."""
        began, first = self.round
        pace = (time.time() - began) / max(1, self.calls - first)
        self.round = (time.time(), self.calls)
        # They all start at the same time, and expire after the timeout in .mcp.json.
        self.left = max(5, min(len(TOOLS), int(ROUND / max(pace, .1))))
        return self.left

    def progress(self):
        new, self.told = self.failures - self.told, self.failures
        return (f"going well, {len(self.unread())} of {len(self.sessions)} sessions left, "
                f"{self.pages} pages read"
                + (f", {new} pages are asked again: {self.problem}" if new else ""))

    def finish(self):
        if not self.week:
            raise RuntimeError("no usage figures found")
        rows = sorted(row for row in self.rows if self.first <= row[0] < self.end)
        lines = [",".join(map(str, row)) for row in rows]
        text = HEADER + "".join(line + "\n" for line in lines)
        OUTPUT.write_text(text)
        end = self.week[1].replace(tzinfo=timezone.utc).timestamp()
        moved = rows and end not in {row[4] for row in rows}
        check = hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()[:16]
        text = (f"ALL DONE, week {self.week[0]:%Y-%m-%d %H:%M} to {self.week[1]:%Y-%m-%d %H:%M} UTC: "
                f"{len(rows)} rows from {len(self.sessions)} sessions; check {check}; "
                f"{self.pages} pages, {self.calls} calls, {self.failures} failures, "
                f"{time.time() - self.began:.0f} s; "
                f"file: {OUTPUT}")
        if moved:
            text += "; NOTE: the figures have other weekly reset times, so the reset moved since then"
        return text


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
        texts = collector.step(call_id, int(params["name"]) <= LISTERS)
        if texts:
            collector.left -= 1
            pages = sum(1 for name in texts[:-1:3] if name)
            text = f"reading {pages} pages"
            if not collector.left:
                text = f"{collector.progress()}. Next: 1 to {collector.next_round()}"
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
