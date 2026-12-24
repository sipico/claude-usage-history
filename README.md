# claude-usage-history

How much of your Claude plan did you use, and when? This collects the 5-hour and weekly percentages of a whole week from the logs of your Claude Code cloud sessions, and draws them. It does that for as few tokens as possible: about $0.02 for a busy week.

<img src="docs/example-week.png" width="600" alt="A made-up working week: the weekly limit goes up during office hours, one 5-hour window is full on Wednesday, and a reset on Thursday brings everything back to 0">

*An example with made-up figures. Red: a 5-hour window was full, and this person had to wait for the next one.*

## How is this different?

Most usage tools read the files on your computer and count tokens and costs, or show your limits live. This one looks back: it finds the real 5-hour and weekly percentages of past weeks in the logs of your Claude Code cloud sessions, also from before you started using it. It needs no login, token or cookie of yours.

Do you want costs per model? Use [ccusage](https://github.com/ryoppippi/ccusage). Do you want your limits live in the terminal? Use [Claude Code Usage Monitor](https://github.com/Maciek-roboblog/Claude-Code-Usage-Monitor).

This is not a product of Anthropic. It depends on parts of Claude Code that are not documented, so [it can break after an update](#limits). It was made and measured on one account with a Max plan; on other plans it was not tried.

## Start

You need Claude Code on the web, with GitHub connected.

1. Click **Use this template**, then **Create a new repository**, and make it **private**. Don't fork: a fork of a public repository is always public.
2. Start a cloud session on your new repository, with **Haiku**.
3. Ask one of the questions below.

Do you want to keep the weeks? Then change `SAVE` to `yes` in `.mcp.json`, in your private copy. See [Saved weeks](#saved-weeks).

## Use

Ask:

> Please collect the usage history of last week.

"This week", "2 weeks ago" or a date in the week, like 2026-01-31, also work. If the week is not clear, it asks. A first run takes a few minutes, a saved week about ten seconds. You then get a graph of the week, and the figures as a file, `claude-usage-history.csv`.

For only the newest figures, ask:

> What is my usage right now?

That takes a few calls. It gives the percentage of the 5-hour window and of the week, when they reset, and how old the figures are. "Current usage" and "at the moment" work too. Nothing is saved.

## Graph

Every run for a week sends a graph like the one at the top. The number along the line shows how much of each 5-hour window was used, and below the days is what each day took of the weekly limit. The times are in UTC. For another time zone, change `TIMEZONE` in `.mcp.json` to [a name from this list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones).

## Saved weeks

**Only save in a private repository of your own.** The times in the files show when you work and when you don't. The script also can't see whose data is saved: if several people use one copy, they get each other's figures. That is why `SAVE` is `no` until you change it.

With `SAVE` on `yes`, every week is saved as `<first day>.csv` on the branch `data`, which shares no history with `main`. Asking for a week again that was over takes one call. A week that is still running is saved as `<first day>-partial.csv`, and the next run only reads what is new. The files hold only times and percentages, no session names, and the commits do not name you. Saving needs the right to push. If a saved week is missing something, such as a session without access, the answer says so each time.

## Questions

Ask them in an [issue](https://github.com/sipico/claude-usage-history/issues). When something fails, say what you asked and copy the last line of the answer, without the names that start with `session_`.

**Don't post your data file or your graph:** they show when you work. **Never share the session itself:** its log holds parts of your other sessions, because the hooks write down every page that they read.

# Details

## How

The model only calls a small tool again and again. Hooks read the session logs with Claude Code's own `list_events` and `list_sessions` tools, and the script picks out the usage figures. The log pages do not pass through the model, which is why it is cheap. It only sees how many pages are being read. The 100 tools all do the same: the numbers only help the model to count. Up to 16 pages are read at the same time, also within one long session: the log lines name the message that their turn started with, and reading can go on from there. Nothing in your sessions is changed. The figures go nowhere except into the file and, if you switch that on, onto the `data` branch of your own repository.

## Settings

All settings are in `.mcp.json`, under `env`. After a change, start a new session. The first three can also be set for one time in your question, and that goes first.

| Setting | Now | `yes` | `no` | In your question |
|---|---|---|---|---|
| `QUICK` | `no` | Stop when the rest can hardly hold more usage | Read every session completely | "Take a complete look", "Take a quick look" |
| `USE_SAVED` | `yes` | Start from the saved data | Read everything again | "Take a fresh look", "Use the saved data" |
| `SAVE` | `no` | Save the result on the data branch | Only give the file | "Do not save it", "Save it" |

A quick look can miss usage, and is hardly faster: see the table below.

For example: "Please collect the usage history of last week. Take a fresh look and save it."

| Setting | Now | Meaning |
|---|---|---|
| `READ_FROM` | `3` | A quick look reads between two figures that differ this many points of a 5-hour window, or more |
| `STOP_BELOW` | `10` | It stops when no two figures differ this many points any more. Never lower than `READ_FROM` |
| `WINDOW_ENDS` | `3` | It also reads the last part of a 5-hour window if this many points can be missing there. A new window starts at 0, so only the weekly figure shows that something is missing. `10` is faster, but the highest figure of a window can then be too low |
| `IGNORE_MINUTES` | `10` | It does not read between two figures that are closer together than this |
| `WINDOWS_PER_WEEK` | `8.7` | How many full 5-hour windows use up the weekly limit. This can differ per plan: the graph says "100% of a 5-hour window = about 11.5% of the week", and 100 / 11.5 = 8.7. When in doubt, take a higher number: that reads more and misses less |
| `DATA_BRANCH` | `data` | The branch where the weeks are saved |
| `TIMEZONE` | `UTC` | The time zone of the graph |
| `CLAUDE_USAGE_HISTORY` | not set | Another place for the file than `~/claude-usage-history.csv`. The graph goes next to it |

The first five are only for a quick look. Lower numbers are more precise and slower. Figures are whole percentages, so below 2 there is nothing to gain. These are the settings above, measured in a replay of twelve weeks with a yardstick. The errors are the largest ones at the end of a 5-hour window, in points. It is no guarantee for other weeks:

| Weeks | Quick look | Error | Complete look | Error |
|---|---|---|---|---|
| Quiet, 4 weeks | 45 to 135 s | 4 | 47 to 134 s | 0 |
| Busy, 4 weeks | 130 to 252 s | **13** | 140 to 267 s | 0 |
| Very busy, 4 weeks | 254 to 459 s | **17** | 257 to 467 s | 0 |

Within a window, the quick look was at most 23 points off, the complete look at most 4.

The other fixed values are at the top of `tools/claude-usage-history.py`, with what they do and which ones belong together.

## Graph and file

The graph goes from 0 to 100% of the weekly limit. One line is the recorded weekly figure. The other is worked out from the 5-hour windows: they are added up, and scaled to end at the recorded figure. The closer the two lines are, the better the windows explain the week. A window that was full is red until the next one starts, and after a full reset both lines start at 0 again.

If the graph can't be drawn, you still get the figures, and the answer says why. To draw one yourself:

```bash
python3 tools/claude-usage-graph.py week.csv week.png --timezone UTC
```

`--mark "2026-01-31T19:00Z=Something started"` shows a moment. A picture needs Node with Playwright, which cloud sessions have; a name that ends in `.html` gives a page and needs only Python.

Each row of the file is one recorded moment: `time,five_hour_pct,five_hour_reset,seven_day_pct,seven_day_reset`. The first is in UTC, the resets are Unix times.

## Speed

A **complete** fresh look at a busy week takes 2 to 4.5 minutes and costs about $0.015 at Haiku 5.5 prices (December 2026). The slowest of twelve weeks takes about 8 minutes. Most of that time is one long session with many short turns: its pages can only be found one after another.

A **quick look** reads less. The limits count for your whole account, so sessions of the same time show the same figures, and the figures only go up. Every figure has a time. If two that follow each other are about the same, there is hardly any usage to find in between. So it reads only the parts of the logs between two times where the figures differ, and stops when no large difference is left. Quiet nights are skipped too: the weekly figure shows that nothing happened. A saved quick look has `-quick` in its name, also when a later run went on from it, and never replaces a complete week.

**Runs of this tool** are sessions too, with huge logs, because the hooks write down every page that they read. They hold hardly any figures of their own, so only the last part of such a session is read, also in a complete look and a validation run. The result says how many there were. Their own tokens, about $0.02 per run, can be missing in the details.

## Yardstick

A **validation run** reads every usage record of every session of a week that is over: "Please do a validation run of last week." It is slow, so with `SAVE` on `yes` its result is kept on the branch `yardstick` and is never replaced, unless you ask to "replace the yardstick". Next to the figures it keeps which log and page each one came from, with numbers for the sessions and no names, and when those sessions started and ended. Since the middle of December 2026, many records also have a third limit, with a code for a name (probably the weekly limit for Fable). It is kept there too, on the lines that start with `scope`; the graph and the other files do not show it. The lines that start with `tokens` hold what each turn used per model, sub-agents included: the time the turn ended, the model, and the tokens for input, cache writes, cache reads and output. Pages can overlap, so count a turn once.

Every other fresh look "with timings" of the same week says how close it came: how many windows it found, how much of the total, and its largest error.

Add "with timings" to your question to see where the time goes.

## Files

| File | What it does |
|---|---|
| `CLAUDE.md` | Tells the model what to do |
| `.mcp.json` | Starts the script |
| `.claude/settings.json` | Hooks that read the session logs, and everything that is switched off to save tokens |
| `tools/claude-usage-history.py` | Decides what to read and collects the figures; explains how it works |
| `tools/claude-usage-graph.py` | Draws a collected week as a picture |

## Limits

**Requests per hour.** An account can ask for log pages 30,000 times an hour, and list its sessions 1,000 times. That is shared by all your sessions. Every tool call of a run makes 16 page requests, and those count even when there are fewer pages left to read:

| Run | Tool calls | Page requests |
|---|---|---|
| The running week, saved earlier | 25 | 400 |
| A quiet week | 40 to 65 | 700 to 1,000 |
| A busy week, quick look | 150 to 700 | 2,400 to 11,300 |
| A busy week, complete look | 200 to 730 | 3,200 to 11,700 |

So one week is never a problem. To collect many weeks, start two or three at a time, and at most two busy weeks an hour.

Claude Code can't tell how much is left. So with `SAVE` on `yes`, each run also notes on the data branch how many requests it made. The next run counts those of the last hour before it starts. If fewer than 12,000 are left, it does not start, and says from what time it can. "Start anyway" in your question skips this. Runs with "do not save it", runs that are still going and other tools are not counted. If a run does reach the limit, it waits for room, at most about 3 minutes in a row, and then stops and says so.

**It can break after an update of Claude Code**

- The script reads the transcript of its own session. Its format is [internal and changes between versions](https://code.claude.com/docs/en/sessions#where-transcripts-are-stored).
- The tools `list_events` and `list_sessions`, what is in the log pages, and the number of requests per hour are not in the documentation. They were found by trying and measuring, in December 2026 with Claude Code 2.1.358.
- It is made for Claude Code cloud sessions, one run per machine at a time.

**Other limits**

- `.claude/settings.json` also switches off tools such as Bash and Edit, to save tokens. To work on the code itself, change that first.
- A session that refuses access is left out and named in the result. The others go on.
- Cowork sessions and scheduled runs are not in the session list, so their figures are missing.
- The week follows from the newest reset time in the figures, or in the saved data if that is less than a week old. If the weekly reset moved since the week you ask for, the last line of a run says so.
- For another week, just ask again, also in the same session.

## About the commits

The history of this repository was written afterwards: it builds up the tool in ten steps, and each of them works on its own.

## Licence

[MIT](LICENSE)
