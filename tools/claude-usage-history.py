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

A long log would take hundreds of calls if its pages were read one after another.
But status lines all through a turn, and its result, name the message that the turn
started with. That is a bookmark: reading also goes on before that message, while the
rest of the turn is still being read. So a log is read in many places at once, by
"readers". A reader stops where another one has been.

The logs of sessions that ran this tool are full of the pages that it read, as status
lines. Of a session with such large pages the status lines are left out.

A page does not say which hook it came from. What is on it carries an internal
session number, but a page can be empty, and the number of a session is not known
before its first page. So each call has unclear pages of at most one session.

The week comes from the user's message: "this week", "last week", "2 weeks ago" or
a date in it. Its start and end come from the reset time in the figures themselves.
The weeks are kept on the branch "data", which shares no history with the tools. A
week that is there already is not collected again, and of the running week, kept as
"partial", only what is new.

The limits count for the whole account, so sessions of the same time show the same
figures. A quick look therefore reads only where two known figures that follow each
other differ too much, and stops when no large difference is left, see gaps().

The settings are in .mcp.json, and README.md explains them. The user's message goes
first: "a complete look", "a fresh look", "use the saved data", "do not save it".

"Right now" reads only the newest figures, from this session or the one used last.

The figures go to ~/claude-usage-history.csv (or $CLAUDE_USAGE_HISTORY):
time,five_hour_pct,five_hour_reset,seven_day_pct,seven_day_reset
Next to it comes a picture of the week, from claude-usage-graph.py.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Queue

PROBLEMS = []  # settings that are no number, to tell the user


def setting(name, default, least):
    """Return a number from .mcp.json."""
    text = os.environ.get(name) or default
    try:
        return max(least, float(text))
    except ValueError:
        PROBLEMS.append(f"{name} is not a number, so {default} was used")
        return default


# Settings: change these in .mcp.json, not here. README.md explains them.
OUTPUT = Path(os.environ.get("CLAUDE_USAGE_HISTORY") or Path.home() / "claude-usage-history.csv")
BRANCH = os.environ.get("DATA_BRANCH") or "data"  # where the weeks are kept
STEP = setting("READ_FROM", 3, 1)  # read between figures that differ this many points
COARSE = max(STEP, setting("STOP_BELOW", 10, 1))  # stop when no two differ this much
ENDS = setting("WINDOW_ENDS", 3, 1)  # read the end of a window if this many points can be missing there
SHORT = setting("IGNORE_MINUTES", 10, 0) * 60  # seconds between figures that are too short to matter
POINT = setting("WINDOWS_PER_WEEK", 8.7, 1)  # full 5-hour windows that use up the weekly limit
ZONE = os.environ.get("TIMEZONE") or "UTC"  # for the picture

# How Claude's limits work.
WEEK, WINDOW = timedelta(days=7), timedelta(hours=5)
HOURLY = 30_000  # log requests that an account can make in an hour
SLACK = 0.5  # percent of the weekly limit that rounding can hide between two figures

# These belong to .claude/settings.json: change them only together.
SLOTS = 16  # the number of list_events hooks: pages that are read at the same time
LISTERS = 5  # the first tools also list the sessions, see the second matcher
REPLY = Path("/tmp/claude-usage-reply.json")  # what the model sees

# How the reading works. The values were measured, and there is no need to change them.
LARGE = 200_000  # characters on a page that is too large to read like this
LINES = ["system", "result"]  # what to read with the figures and results, by size
ROUND = 300  # seconds that a round of calls can take, at most half the timeout in .mcp.json
WAIT = 20  # seconds to wait for the pages of a call
TRIES = 7  # unexplained failures before giving up on a session, with more time between them
NEEDED, FEW = 12_000, 2_000  # log requests to have left at the start: for a week, for a partial one
PATIENCE = 8  # times in a row to wait for room under the hourly limit, longer every time
OVERLAP = timedelta(hours=1)  # read again before the end of a partial week

# How the files look.
TOKENS = "inputTokens", "cacheCreationInputTokens", "cacheReadInputTokens", "outputTokens"
HEADER = "time,five_hour_pct,five_hour_reset,seven_day_pct,seven_day_reset\n"
YARDSTICK = "yardstick"  # the branch with the validation runs, to compare the others with
PARTIAL = "-partial"  # the end of the name of a week that was not over yet
QUICK = "-quick"  # the same for a week from a quick look
TOOLS = [{"name": str(number), "description": "Reads the next usage log pages",
          "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
         for number in range(1, 101)]


def seconds(moment):
    return datetime.fromisoformat(moment[:19]).replace(tzinfo=timezone.utc).timestamp()


class Session:
    def __init__(self, row):
        self.name, self.created = row["id"], row["created_at"]
        running = row["session_status"] == "SESSION_STATUS_RUNNING"
        self.updated = "9" if running else row["updated_at"]
        self.lasted = (datetime.fromisoformat(row["updated_at"][:19])
                       - datetime.fromisoformat(self.created[:19]))
        self.numbers = set()  # the internal numbers in its pages: it gets a new one now and then
        self.restarts = 0  # times that its pages were mixed up with another log
        self.seen, self.marks = set(), set()  # events and bookmarks that were found
        self.failed = ""  # why pages are missing
        self.collects = False  # a run of this tool, read only in part
        self.spoiled = 0  # calls in a row in which one of its pages failed
        self.lines = 0  # what else to read, see LINES
        self.readers = [Reader(self)]
        self.calls, self.pages, self.size = [], 0, 0  # for the timings
        self.details = []  # its pages, for a validation run
        self.track = []  # how far back each call got, to estimate what is left

    def restart(self):
        """Read the log again from the end, after a page of another log."""
        self.numbers, self.seen, self.marks = set(), set(), set()
        for reader in self.readers:
            reader.done = True
        self.readers = [Reader(self)]
        self.restarts += 1
        if self.restarts > TRIES:
            self.readers[0].done, self.failed = True, "unread, its pages were mixed up"


class Reader:
    """Reads the log of a session back from one place."""

    def __init__(self, session, cursor=None, at="9"):
        self.session = session
        self.cursor = cursor  # the page to read next is the one before this event
        self.done = False
        self.at, self.tries = at, 0
        self.unclear = False  # its page could not be told from another one
        self.asked = 0  # the last call that it was in
        self.began = ""  # the last moment on its first page

    def take(self, page, start):
        session = self.session
        session.numbers.update(page["numbers"])
        self.cursor, self.tries, self.unclear = page["first"], 0, False
        session.spoiled = 0
        session.pages, session.size = session.pages + 1, max(session.size, page["size"])
        times = [moment for moment, _ in page["events"]] or [""]
        session.details.append((self.asked, session.readers.index(self), times[0], times[-1],
                                page["size"], len(page["marks"]), page["rows"], page["scopes"], page["tokens"]))
        if page["size"] > LARGE:
            session.lines = min(session.lines + 1, len(LINES) - 1)
        if page["events"]:
            moment, first = page["events"][0]
            self.began = self.began or page["events"][-1][0]
            self.at = min(self.at, moment)
            # Another reader was here already, and it went on from here.
            self.done = self.done or first in session.seen
            session.seen.update(event for _, event in page["events"] if event)
        self.done = self.done or page["last"] or self.at < start
        # The other turns on this page started after the first one, so on this page too.
        turn = [mark for mark in page["marks"] if mark[0] == page["marks"][0][0]]
        for moment, mark in reversed(turn):  # the start of the turn is the last to get a reader
            if mark not in session.marks and moment >= start:
                session.marks.add(mark)
                session.readers.append(Reader(session, mark, moment))
        if page["collects"]:  # huge pages with hardly any figures: its last page is enough
            session.collects = True
            for reader in session.readers:
                reader.done = True


def parse(text):
    """Return what is on a page of a log, or None if it is no page."""
    if '{"ccr":' not in text:
        return None
    page = json.JSONDecoder().raw_decode(text[text.index('{"ccr":'):])[0]["ccr"]
    rows, scopes, tokens, events, marks, numbers = [], [], [], [], [], set()
    collects = False  # a run of this tool: its hooks wrote down the pages that it read
    for event in page.get("data", []):
        moment = event["created_at"]
        kind = next((event[kind] for kind in ("rate_limit_event", *LINES) if kind in event), {})
        body = kind.get("internal_anthropic_catchall", {})
        collects = collects or bool(re.match(r"\w+:mcp__usage__\d", str(body.get("hook_name"))))
        numbers.update([body["session_id"]] if body.get("session_id") else [])
        events.append((moment, kind.get("uuid")))
        begun = [body.get("user_message_uuid"), *(body.get("user_message_uuids") or [])]
        marks += [(moment, mark) for mark in begun if mark]
        limits = body.get("rate_limit_info") or {}
        windows = limits.get("unifiedWindows") or {}
        try:
            rows.append((moment, *(
                figure for name in ("five_hour", "seven_day")
                for figure in (round(windows[name]["utilization"] * 100), int(windows[name]["resetsAt"])))))
        except (KeyError, TypeError, ValueError):
            pass  # an event without both figures
        try:  # limits for a part of the usage, probably one model; their names are codes
            others = (limits.get("usageScopes") or {}).get("others") or {}
            scopes += [(moment, at, round(others[name]["utilization"] * 100),
                        int(others[name]["resets_at"])) for at, name in enumerate(sorted(others), 1)]
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        try:  # what a turn used, sub-agents included; the time is the end of the turn
            used = body.get("model_usage_since_last_result") or {}
            tokens += [(moment, model, *(int(used[model].get(name) or 0) for name in TOKENS))
                       for model in sorted(used)]
        except (AttributeError, LookupError, TypeError, ValueError):
            pass
    return {"size": len(text), "rows": sorted(rows), "scopes": scopes, "tokens": tokens,
            "events": sorted(events), "collects": collects, "numbers": numbers,
            "marks": sorted(marks, key=lambda mark: mark[0]), "first": page.get("first_id"),
            "last": not page.get("has_more") or not page.get("first_id")}


def match(readers, pages):
    """Pair the readers of one session with their pages, by time.

    A reader that has read before goes on just before the moment it got to. The other
    readers start at a bookmark, and those are in the same order as their turns."""
    def newest(page):
        return page["events"][-1][0] if page["events"] else ""
    pages, pairs, new = list(pages), [], []
    for reader in sorted(readers, key=lambda reader: reader.at):
        before = [page for page in pages if page["events"] and newest(page) <= reader.at]
        if reader.began and before:
            pairs.append((reader, max(before, key=newest)))
            pages.remove(pairs[-1][1])
        else:
            new.append(reader)
    return pairs + list(zip(new, sorted(pages, key=newest)))


class Transcript:
    """What Claude Code writes down about this session."""

    def __init__(self, call_id):
        self.file, self.rest, self.results = None, b"", {}
        self.took = {}  # milliseconds for each request, for the timings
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
        about = r"week|days|month|\d{4}-\d\d-\d\d|" + RIGHT_NOW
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
                kind = "empty" if "session_id is" in text else "page"
                self.took.setdefault(kind, []).append(result.get("durationMs") or 0)
                is_list = "/list_sessions" in command or (
                    not command and re.search("list.sessions", text[:200]) is not None)
                self.results.setdefault(result.get("toolUseID"), []).append((is_list, text))
        results = self.results.pop(call_id, [])
        return ([text for is_list, text in results if not is_list],
                [text for is_list, text in results if is_list])


def git(*arguments, text=""):
    """Run git on this repo and return what it says. The commits do not name the user."""
    author = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
              for key, value in (("NAME", "claude-usage-history"), ("EMAIL", "usage@localhost"))}
    return subprocess.run(["git", *arguments], input=text, cwd=Path(__file__).parent, check=True,
                          capture_output=True, text=True, timeout=30, env={**os.environ, **author}).stdout


def draw():
    """Draw the week that is in the file, and return what to say about it."""
    picture = OUTPUT.with_suffix(".png")
    try:
        subprocess.run([sys.executable, Path(__file__).with_name("claude-usage-graph.py"), OUTPUT, picture,
                        "--timezone", ZONE], check=True, capture_output=True, text=True, timeout=60)
        return f"; graph: {picture}"
    except (OSError, subprocess.SubprocessError) as error:  # the figures are there all the same
        said = (getattr(error, "stderr", "") or str(error)).strip().splitlines()
        return f"; no graph: {said[-1][:150]}"


class Archive:
    """The weeks that were collected before, on a branch of their own."""

    def __init__(self, branch=BRANCH):
        self.branch = branch
        self.look()

    def look(self):
        """See what is on the branch now."""
        self.last, self.weeks, self.used, self.remarks = None, [], [], {}
        try:
            git("fetch", "--depth", "1", "origin", self.branch)
            self.last = git("rev-parse", "FETCH_HEAD").strip()
            files = git("ls-tree", "--full-tree", "--name-only", self.last)
            self.weeks = sorted(re.findall(r"\S+\.csv", files))
            # What the last commit says, because every run passes it on: remarks about the
            # weeks, and the log requests of the last hour with their time.
            notes = git("log", "-1", "--format=%B", self.last)
            self.remarks = dict(re.findall(r"^remark (\S+) (.+)$", notes, re.M))
            hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
            self.used = [(moment, int(count)) for moment, count in re.findall(
                r"^used (\S+) (\d+)$", notes, re.M) if moment > hour_ago]
        except (OSError, subprocess.SubprocessError):
            pass  # nothing is kept yet, or it can't be reached

    def read(self, name):
        return git("show", f"{self.last}:{name}")

    def add(self, texts, used=0, remark=""):
        """Keep the files of a week, without touching those that are checked out.

        Without files it only notes how many log requests were used."""
        week = next(iter(texts), "no week")[:10]
        quick = all(QUICK in name for name in texts)
        now = f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%S}"
        problem = ""
        for attempt in range(5):
            time.sleep(attempt)
            self.look()  # another run can have saved something since the start
            try:
                files = git("ls-tree", "--full-tree", self.last).splitlines() if self.last else []
                # Replace this week, but a quick look does not replace what is complete.
                files = [file for file in files if week not in file or quick and QUICK not in file]
                for name, text in texts.items():
                    blob = git("hash-object", "-w", "--stdin", text=text).strip()
                    files.append(f"100644 blob {blob}\t{name}")
                tree = git("mktree", text="".join(file + "\n" for file in files)).strip()
                parent = ["-p", self.last] if self.last else []
                remarks = {**self.remarks, **({week: remark} if texts else {})}
                notes = [f"remark {name} {text}" for name, text in sorted(remarks.items()) if text]
                notes += [f"used {moment} {count}" for moment, count in [*self.used, (now, used)] if count]
                commit = git("commit-tree", tree, *parent, "-m",
                             "\n".join([f"Week of {week}" if texts else "Log requests", "", *notes])).strip()
                git("push", "origin", f"{commit}:refs/heads/{self.branch}")
                return f"saved on the branch {self.branch}"
            except (OSError, subprocess.SubprocessError) as error:
                problem = f"not saved: {getattr(error, 'stderr', '') or error}"[:200].replace("\n", " ")
        return problem


NOT = r"(\bno|\bnot|\bnever|n.t|\bwithout) "
CHOICES = {  # what the user can say for no and for yes
    "QUICK": (NOT + r"(a )?quick|\bcomplete|\beverything\b|\bvalidation", r"\bquick"),
    "USE_SAVED": (NOT + r"(use |using )?(the |any )?saved|\bfresh|from scratch|\bvalidation", r"\bsaved\b"),
    "SAVE": (NOT + r"((want|have|need|to|be|it|this|that|them|anything) )*"
             r"(save|saving|store|stored|keep|kept|push|pushed|saved(?! (data|figures|weeks?|files?|results?)))\b",
             r"\bsave (it|this|that|them|(the|these|those) (weeks?|results?|figures|data))\b")}


def wanted(request, setting):
    """Return what the user's message says about a setting, or else the setting."""
    no, yes = CHOICES[setting]
    if re.search(no, request, re.I):
        return False
    if re.search(yes, request, re.I):
        return True
    return os.environ.get(setting, "").lower() in ("yes", "1", "true", "on")


RIGHT_NOW = r"\bright now\b|\bat (this|the) moment\b|\bcurrent (plan )?usage\b|\busage now\b"
FRESH = 5 * 60  # seconds that figures count as "right now"; older ones are only given if need be


def duration(seconds):
    days, hours, minutes = int(seconds // 86400), int(seconds // 3600 % 24), int(seconds // 60 % 60)
    return f"{days} d {hours} h" if days else f"{hours} h {minutes} min" if hours else f"{minutes} min"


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
        self.now = (bool(re.search(RIGHT_NOW, self.transcript.request, re.I))
                    and "history" not in self.transcript.request.lower())
        self.archive = Archive()
        self.saving = wanted(self.transcript.request, "SAVE") and not self.now
        self.hurry = wanted(self.transcript.request, "QUICK")
        self.validation = "validation run" in self.transcript.request.lower()
        self.yardstick = Archive(YARDSTICK)
        self.saved = [name for name in self.archive.weeks if self.hurry or QUICK not in name]
        if not wanted(self.transcript.request, "USE_SAVED"):
            self.saved = []
        self.listed = ""  # list the sessions after this one, or None when all are known
        self.asked = None
        self.finished, self.ended, self.result = False, 0, ""
        self.limited = 0  # calls in a row that were refused because of a limit
        self.stopped = False  # a quick look that did not read everything
        self.patchy = False  # it went on from a quick look, so there can be holes in it
        self.size = 0  # calls that the last round needed
        self.told = 0  # failures that the model knows of
        self.left = 1  # calls that the model still makes in this batch
        self.calls = self.pages = self.tries = self.failures = 0
        self.problem = ""  # the last failure
        self.round = (time.time(), 0)  # when this round of calls started, and at which call
        self.began = time.time()
        self.noted = 0  # calls that are noted on the branch
        self.known = []  # the 5-hour windows after every 25 calls, for the timings
        self.timings = []  # for each call: seconds since the start, and pages asked

    def kept_week(self):
        """Return the week that the user asked for, from the saved figures, or None.

        Older figures don't tell it: the weekly reset can have moved since then."""
        if not self.saved or self.now:
            return None
        reset = int(self.archive.read(self.saved[-1]).splitlines()[-1].split(",")[4])
        return find_week(self.transcript.request, reset) if reset > time.time() - WEEK.total_seconds() else None

    def find_kept(self):
        """Return the text of the week if it is kept already."""
        week = self.kept_week()
        name = week and next((f"{week[0]:%Y-%m-%d}{kind}.csv" for kind in ("", QUICK)
                              if f"{week[0]:%Y-%m-%d}{kind}.csv" in self.saved), None)
        if not name:
            return None
        text = self.archive.read(name)
        OUTPUT.write_text(text)
        remark = self.archive.remarks.get(name[:10])
        return (f"ALL DONE, week {week[0]:%Y-%m-%d %H:%M} to {week[1]:%Y-%m-%d %H:%M} UTC: "
                f"{text.count(chr(10)) - 1} rows, saved by an earlier {'quick look' if QUICK in name else 'run'}; "
                f"file: {OUTPUT}{draw()}" + (f"; NOTE: {remark}" if remark else ""))

    def check_room(self):
        """Stop before the start if earlier runs left too little of the hourly limit.

        Nothing tells how much is left, so this counts what the runs that save have noted."""
        if self.now:  # a few calls
            return
        week = self.kept_week()
        partial = week and any(name.startswith(f"{week[0]:%Y-%m-%d}{PARTIAL}") for name in self.saved)
        used, needed = self.archive.used, FEW if partial else NEEDED
        total = left = sum(count for _, count in used)
        if left + needed <= HOURLY or "start anyway" in self.transcript.request.lower():
            return
        for moment, count in sorted(used):  # each run makes room an hour after its end
            left -= count
            if left + needed <= HOURLY:
                break
        room = datetime.fromisoformat(moment) + timedelta(hours=1, minutes=1)
        raise RuntimeError(f"not started: the runs of the last hour used {total} of the {HOURLY} log requests "
                           f"per hour, and this one can need {needed}. There is room again at {room:%H:%M} UTC, "
                           'or say "start anyway"')

    def note(self):
        """Return the log requests since the last time: every call makes one per hook."""
        used, self.noted = (self.calls - self.noted) * SLOTS, self.calls
        return used

    def set_week(self):
        """Find the week with the newest figures, and drop the other sessions."""
        self.week = find_week(self.transcript.request, max(self.rows)[4])
        # The first 5-hour window of the week can start before the week does.
        self.first = self.start = (self.week[0] - WINDOW).isoformat()
        self.end = self.week[1].isoformat()
        if self.validation:  # these are expensive, so they run once
            if self.week[1] > datetime.now(timezone.utc).replace(tzinfo=None):
                raise RuntimeError("this week is not over yet, so it can't be a yardstick")
            if (f"{self.week[0]:%Y-%m-%d}.csv" in self.yardstick.weeks
                    and "replace the yardstick" not in self.transcript.request.lower()):
                raise RuntimeError("this week has a yardstick already; \"replace the yardstick\" runs it again")
        name = next((name for name in self.saved if name.startswith(f"{self.week[0]:%Y-%m-%d}{PARTIAL}")), "")
        if name:
            self.patchy = QUICK in name
            for line in self.archive.read(name).splitlines()[1:]:
                moment, *figures = line.split(",")
                self.rows.add((moment, *map(int, figures)))
                last = moment
            self.start = max(self.start, (datetime.fromisoformat(last[:19]) - OVERLAP).isoformat())
        self.sessions = [session for session in self.sessions if self.in_week(session)]
        for reader in self.readers():
            reader.done = reader.done or reader.at < self.start

    def readers(self):
        return [reader for session in self.sessions for reader in session.readers if not reader.done]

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
            if self.now and self.rows and (seconds(max(self.rows)[0]) > time.time() - FRESH or self.pages > 4):
                return None
            if not self.week and self.rows and not self.now:
                self.set_week()
        for session in {reader.session for reader in self.readers()}:
            back = min(reader.at for reader in session.readers)
            if back != "9":
                session.track = [*session.track[-60:], datetime.fromisoformat(back[:19])]
        readers = self.useful() if self.hurry and self.week else self.readers()
        # First the reader that is furthest back in each session, because it finds the
        # bookmarks. Then the latest: those were started first, so it is a long turn.
        ready = sorted(readers, key=lambda reader: reader.at, reverse=True)
        front = {reader.session: reader for reader in readers}.values()
        ready.sort(key=lambda reader: reader not in front)
        # Pages that can be unclear or fail: of one session per call, the longest ago first.
        doubt = [reader for reader in readers
                 if reader.unclear or reader.tries or not reader.session.numbers]
        ready = [reader for reader in ready if reader not in doubt]
        if not self.week:  # one session is enough to find it: this one, or else the one before
            doubt.sort(key=lambda reader: (self.now and reader.session.updated, reader.session.created),
                       reverse=True)
            ready = [] if doubt else ready
        asked = sorted(doubt[:1] if not self.week else doubt, key=lambda reader: reader.asked)[:1]
        if asked and (asked[0].tries or asked[0].session.spoiled > 2
                      or not asked[0].session.numbers):  # the only one of its session
            ready = [reader for reader in ready if reader.session is not asked[0].session]
        elif asked:
            asked = [reader for reader in doubt
                     if reader.session is asked[0].session and not reader.tries]
        asked = (asked + ready)[:SLOTS]
        for reader in asked:
            reader.asked = self.calls + 1
        if len(asked) == 1 and asked[0].tries > 2:
            self.pause(self.problem, asked[0].tries - 2)
        self.calls += 1
        self.stopped = self.hurry and self.enough() and bool(self.readers())
        if self.stopped or not asked and self.listed is None:
            self.asked = None
            return None
        self.asked = (call_id, asked, listing)
        self.timings.append((time.time() - self.began, len(asked)))
        if self.calls % 25 == 0 and "timings" in self.transcript.request:
            self.known.append(self.windows())
        for session in {reader.session for reader in asked}:
            session.calls.append(self.calls)
        texts = [text for reader in asked for text in (
            reader.session.name, reader.cursor or "", LINES[reader.session.lines])]
        texts += ["", "", "result"] * (SLOTS - len(asked))
        return [*texts, "none" if self.listed is None else self.listed]

    def unread(self):
        """Return each reader with the times, from and to, that it did not read yet."""
        parts = []
        for session in self.sessions:
            began = [reader.began for reader in session.readers if reader.began]
            for reader in session.readers:
                if not reader.done:
                    # It stops at the latest where the reader before it started.
                    parts.append((reader, (max([time for time in began if time < reader.at],
                                               default=max(session.created, self.start)),
                                           min(reader.at, session.updated, self.end))))
        return parts

    def gaps(self, step=STEP):
        """Return the times, from and to, between which more usage can be hidden.

        The figures only go up. So if they are about the same at two moments, there is
        not much to find in between."""
        week = self.week[0].isoformat()
        # With the figures before the week, for the 5-hour window that it starts in.
        known = [(self.first, 0, 0, 0)] + sorted(
            (moment, figure, reset, weekly) for moment, figure, reset, weekly, end in self.rows
            if self.first <= moment < self.end)
        gaps = [(known[-1][0], self.end)]
        for (moment, figure, reset, weekly), (then, later, next_reset, next_weekly) in zip(known, known[1:]):
            if then <= week or seconds(then) - seconds(max(moment, week)) < SHORT:
                continue
            if moment < week and next_weekly < weekly:
                weekly = 0  # the new week started in between
            if weekly - next_weekly >= COARSE:
                missed = COARSE  # after an early reset of the limits nothing is known
            elif reset == next_reset:
                missed = later - figure
            else:
                # The figures start at 0 in a new window, so the end of the one before leaves no
                # trace. But when it ended is known, and when the new one started too.
                ended, began = (datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M")
                                for at in (reset, next_reset - WINDOW.total_seconds()))
                hidden = (next_weekly - weekly + SLACK) * POINT - later
                if later >= step:
                    gaps.append((max(moment, week, began), then))
                if hidden >= ENDS:
                    whole = next_reset - reset >= 2 * WINDOW.total_seconds() or not reset
                    gaps.append((max(moment, week), began if whole else min(began, max(ended, moment))))
                continue
            if missed >= step:
                gaps.append((max(moment, week), then))
        return gaps

    def useful(self, step=STEP):
        """Return the readers that can still find something, for a quick look."""
        gaps = self.gaps(step)
        found = [reader for reader, (first, last) in self.unread()
                 if any(first < end and last > start for start, end in gaps)]
        # The large pages of the runs of this tool are slow, and mostly not needed.
        return [reader for reader in found if reader.session.size <= LARGE] or found

    def enough(self):
        """Tell if what was not read yet can hardly change the graph."""
        return bool(self.week) and self.listed is None and not self.useful(COARSE)

    def windows(self):
        """Return the highest figure of each 5-hour window that is known now."""
        highest = {}
        for moment, figure, reset, *_ in self.rows:
            if self.first <= moment < self.end:
                highest[reset] = max(figure, highest.get(reset, 0))
        return highest

    def pause(self, text, seconds):
        """Wait as long as a refusal asks for, or else for a few seconds."""
        limit = re.search(r"retry in about (\d+) seconds", text)
        # Room comes back little by little, so wait longer each time to get enough of it.
        seconds = max(int(limit[1]) + 1, 5 * self.limited) if limit else min(4, seconds)
        if seconds > ROUND:
            raise RuntimeError(f"stopped, try again later: {text}")
        time.sleep(seconds)

    def add_sessions(self, lists, others):
        """Add the sessions of the week from a page of the list."""
        found = [text for text in lists if '{"ccr":' in text]
        if not found:
            self.tries += 1
            self.failures += 1
            self.problem = " ".join("".join(lists[:1] or others[:1] or ["no answer"]).split())[:250]
            if self.tries >= TRIES:
                raise RuntimeError(f"no list of sessions: {self.problem}")
            self.pause(self.problem, self.tries)
            return
        self.tries = 0
        page = json.JSONDecoder().raw_decode(found[0][found[0].index('{"ccr":'):])[0]["ccr"]
        found = [Session(row) for row in page.get("data", [])]
        self.sessions += [session for session in found if self.in_week(session)]
        # Long sessions need the most calls, so they start first.
        self.sessions.sort(key=lambda session: session.lasted, reverse=True)
        self.listed = page.get("last_id") if page.get("has_more") else None

    def sort_out(self, asked, results):
        """Give every page to a reader of the session that it belongs to."""
        pages, failures, mixed = [], [], set()
        for text in results:
            page = parse(text)
            invalid = re.search(r"Invalid before_id: ([\w-]+)", text)
            if page:
                pages.append(page)
                self.rows.update(page["rows"])
            elif invalid:  # a bookmark that is not in the log
                for reader in asked:
                    if reader.cursor == invalid[1]:
                        reader.done = True
                        if reader.began:  # it had read a page, so that was of another log
                            mixed.add(reader.session)
            elif "session_id is required" not in text:  # that is an empty slot
                failures.append(text)
        self.pages += len(pages)
        limits = [text for text in failures if "rate limited" in text]
        self.limited = self.limited + 1 if limits else 0
        if self.limited > PATIENCE:  # waiting did not help, so do not go on asking
            raise RuntimeError("stopped, try again later: " + " ".join(limits[0].split())[:250])
        if limits:
            self.pause(limits[0], 1)
        failures += ["no result"] * (len(results) < SLOTS)
        for reader in asked:  # a refusal is about a new session: the others were read before
            refused = [text for text in failures if "not retry" in text]
            if not reader.session.numbers and refused:  # respect that, and leave it out
                failures.remove(refused[0])
                reader.done, reader.session.failed = True, "no access"
        for session in mixed:
            session.restart()
        # Furthest back first: a reader that is behind it can then stop.
        pages.sort(key=lambda page: page["events"][:1])
        left = {}  # the readers of each session that have no page yet
        for reader in asked:
            if not reader.done:
                left.setdefault(reader.session, []).append(reader)
        mine_of = {}
        for session in list(left):
            mine = mine_of[session] = [page for page in pages if page["numbers"] & session.numbers]
            if mine and len(mine) == len(left[session]):
                for reader, page in match(left.pop(session), mine):
                    reader.take(page, self.start)
            pages = [page for page in pages if page not in mine]
        # A page with an unknown number can also be of a session that got a new number. So it
        # goes to a session only if all others have theirs; else they are asked again, apart.
        if len(left) == 1 and not failures:
            [(session, readers)] = left.items()
            if len(readers) == len(mine_of[session]) + len(pages):
                for reader, page in match(readers, mine_of[session] + pages):
                    reader.take(page, self.start)
                left = {}
        alone = sum(map(len, left.values())) == 1  # then it is certain whose failure it is
        for session, readers in left.items():
            session.spoiled += bool(failures)
            for reader in readers:
                reader.unclear = True
                if failures and (alone or not session.numbers):
                    self.fail(reader, failures[0])
        if failures and not alone:
            self.failures += 1
            self.problem = " ".join(failures[0].split())[:250]

    def fail(self, reader, text):
        self.failures += 1
        self.problem = " ".join(text.split())[:250]
        if "rate limited" in text:
            return  # that says nothing about this session
        reader.tries += 1
        reader.session.lines = min(reader.session.lines + 1, len(LINES) - 1)
        if reader.tries >= TRIES:
            reader.done, reader.session.failed = True, f"unread, {self.problem}"

    def batch(self):
        """Estimate how many more calls are needed, at most all tools once."""
        if self.now:  # a call for the sessions, one for this one, and one to read its page
            return 3
        # With a partial week there is less to read.
        unknown = 20 if any(PARTIAL in name for name in self.saved) else len(TOOLS)
        readers = self.readers()
        if not self.week or self.listed is not None:
            return unknown
        needed = [15, len(readers)]
        for session in {reader.session for reader in readers if reader is reader.session.readers[-1]}:
            track = session.track
            back = track[0] - track[-1] if track else timedelta()
            if not back:
                return unknown
            left = max(timedelta(), track[-1] - datetime.fromisoformat(self.start))
            needed.append(left / back * (len(track) - 1))
        # A few too many cost less than another round.
        return int(max(needed) * 1.15) + 5

    def next_round(self):
        """Say how many calls the model makes now."""
        began, first = self.round
        pace = (time.time() - began) / max(1, self.calls - first)
        self.round = (time.time(), self.calls)
        # They all start at the same time, and expire after the timeout in .mcp.json.
        # Each round is longer than the one before, so that there are not many.
        self.size = max(self.batch(), 2 * self.size)
        self.left = max(5, min(len(TOOLS), self.size, int(ROUND / max(pace, .1))))
        return self.left

    def progress(self):
        readers = self.readers()
        skipped = [session for session in self.sessions if session.failed == "no access"]
        new, self.told = self.failures - self.told, self.failures
        return (f"going well, {len({reader.session for reader in readers})} of {len(self.sessions)} sessions left, "
                f"{self.pages} pages read"
                + (f", {len(skipped)} without access left out" if skipped else "")
                + (f", {new} pages are asked again: {self.problem}" if new else ""))

    def details(self):
        """Return every page and figure with numbers for the sessions, not their names."""
        lines = ["kind,session,page,call,reader,from,to,size,marks or five,reset,seven,seven_reset"]
        for number, session in enumerate(self.sessions, 1):
            lines.append(f"session,{number},,,,{session.created},{session.updated},{session.size}")
            for at, (call, reader, first, last, size, marks, rows, scopes, tokens) in enumerate(
                    session.details, 1):
                lines.append(f"page,{number},{at},{call},{reader},{first},{last},{size},{marks}")
                lines += [f"figure,{number},{at},{call},{reader},{row[0]},,,{','.join(map(str, row[1:]))}"
                          for row in rows]
                lines += [f"scope,{number},{at},{call},{reader},{moment},,,{name},{end},{used},{end}"
                          for moment, name, used, end in sorted(scopes)]
                lines += [f"tokens,{number},{at},{call},{reader},{','.join(map(str, turn))}"
                          for turn in sorted(tokens)]
        return "\n".join(lines) + "\n"

    def compare(self, rows, yardstick):
        """Say how close the figures are to those of the validation run of the week."""
        real = [(line.split(",")[0], *map(int, line.split(",")[1:])) for line in yardstick.splitlines()[1:]]
        found, true, some, error = {}, {}, set(rows), 0
        for row in sorted({*real, *rows}):
            moment, figure, reset = row[:3]
            true[reset] = max(figure, true.get(reset, 0))
            if row in some:
                found[reset] = max(figure, found.get(reset, 0))
            if moment >= self.week[0].isoformat():
                error = max(error, true[reset] - found.get(reset, 0))
        return (f"compared with the yardstick: {len(found)} of {len(true)} windows, together "
                f"{sum(found.values())} of {sum(true.values())}%, largest error at the end of a window "
                f"{max(true[key] - found.get(key, 0) for key in true)}, at any time {error}")

    def right_now(self):
        """Return the newest figures as text. A window that is over does not count any more."""
        now, (moment, *figures) = time.time(), max(self.rows)
        text = f"ALL DONE, usage at {moment[:10]} {moment[11:16]} UTC, {duration(now - seconds(moment))} ago: "
        parts = []
        for name, used, reset in ("5-hour window", *figures[:2]), ("week", *figures[2:]):
            at = f"{datetime.fromtimestamp(reset, timezone.utc):%a %d %b %H:%M} UTC"
            parts.append(f"{name} {used}% used, resets in {duration(reset - now)} ({at})" if reset > now else
                         f"{name} was over at {at}, so its {used}% does not count any more")
        return text + "; ".join(parts)

    def finish(self):
        if self.now and self.rows:
            return self.right_now()
        if not self.week:
            raise RuntimeError("no usage figures found")
        rows = sorted(row for row in self.rows if self.first <= row[0] < self.end)
        lines = [",".join(map(str, row)) for row in rows]
        text = HEADER + "".join(line + "\n" for line in lines)
        OUTPUT.write_text(text)
        content = text
        over = self.week[1] < datetime.now(timezone.utc).replace(tzinfo=None)
        first = f"{self.week[0]:%Y-%m-%d}"
        quick = self.stopped or self.patchy
        name = first + PARTIAL * (not over) + QUICK * quick + ".csv"
        end = self.week[1].replace(tzinfo=timezone.utc).timestamp()
        moved = rows and end not in {row[4] for row in rows}
        skipped = sum(session.failed == "no access" for session in self.sessions)
        remark = ", ".join([f"sessions left out without access: {skipped}"] * bool(skipped)
                           + ["the weekly reset moved since then"] * bool(moved))
        if not self.saving:
            kept = "not saved"
        elif not rows or any(session.failed.startswith("unread") for session in self.sessions):
            kept = "not saved, it is not complete"
        elif quick and f"{first}.csv" in self.archive.weeks:
            kept = "not saved, because the complete week is"
        else:
            kept = self.archive.add({name: text}, self.note(), remark)
        if self.saving and self.noted < self.calls:
            self.archive.add({}, self.note())
        check = hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()[:16]
        failed = [f"{session.name} ({session.failed})" for session in self.sessions if session.failed]
        runs = sum(session.collects for session in self.sessions)
        text = ("ALL DONE" + " (quick look, 5-hour windows can be a few percent higher)" * quick +
                f", week {self.week[0]:%Y-%m-%d %H:%M} to {self.week[1]:%Y-%m-%d %H:%M} UTC: "
                f"{len(rows)} rows from {len(self.sessions) - len(failed)} sessions, "
                + f"{runs} of them runs of this tool, read only in part, " * bool(runs) +
                f"missing: {', '.join(failed) or 'none'}; check {check}; "
                f"{self.pages} pages, {self.calls} calls, {self.failures} failures, "
                f"{time.time() - self.began:.0f} s; "
                f"{kept}; file: {OUTPUT}{draw()}" + "".join(f"; NOTE: {problem}" for problem in PROBLEMS))
        if self.validation:
            text += "; as the yardstick: " + (
                "not saved" if not self.saving
                else "not saved, it is not complete" if "unread" in str(failed)
                else self.yardstick.add({f"{first}.csv": content, f"{first}-details.csv": self.details()}))
        elif f"{first}.csv" in self.yardstick.weeks and "timings" in self.transcript.request:
            text += "; " + self.compare(rows, self.yardstick.read(f"{first}.csv"))
        if moved:
            text += "; NOTE: the figures have other weekly reset times, so the reset moved since then"
        if "timings" in self.transcript.request:
            text += "; TIMINGS, seconds and pages per 20 calls: " + ", ".join(
                f"{part[-1][0]:.0f} {sum(count for _, count in part)}"
                for part in (self.timings[i:i + 20] for i in range(0, len(self.timings), 20)))
            final = self.windows()
            text += (f"; {len(final)} windows, together {sum(final.values())}%; known after every 25 calls, "
                     "as windows, together, largest error: ") + ", ".join(
                f"{len(known)} {sum(known.values())} {max(final[key] - known.get(key, 0) for key in final)}"
                for known in self.known)
            text += "; average ms per request: " + ", ".join(
                f"{kind} {sum(took) / len(took):.0f}, last 100 {sum(took[-100:]) / len(took[-100:]):.0f}"
                for kind, took in self.transcript.took.items())
            text += "; the last sessions, as calls from-to (number), pages, bookmarks, largest page: "
            text += ", ".join(
                f"{session.calls[0]}-{session.calls[-1]} ({len(session.calls)}) {session.pages} "
                f"{len(session.marks)} {session.size // 1000}k" + " without status lines" * session.lines
                for session in sorted((session for session in self.sessions if session.calls),
                                      key=lambda session: -session.calls[-1])[:6])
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
        kept = None
        if not collector:
            collector = Collector(call_id)
            kept = collector.find_kept()
            if not kept:
                collector.check_room()
        texts = None if kept else collector.step(call_id, int(params["name"]) <= LISTERS)
        if texts:
            collector.left -= 1
            pages = sum(1 for name in texts[:-1:3] if name)
            text = f"reading {pages} pages"
            if not collector.left:
                text = f"{collector.progress()}. Next: 1 to {collector.next_round()}"
            show(text)
            send(number, {"content": [{"type": "text", "text": text} for text in texts]})
            return
        text = kept or collector.finish()
    except Exception as error:  # the model has to hear about it, whatever it is
        text = f"failed: {type(error).__name__}: {error}"
        if collector and collector.saving and collector.noted < collector.calls:
            collector.archive.add({}, collector.note())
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
