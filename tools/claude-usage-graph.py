#!/usr/bin/env python3
"""Draw a week from claude-usage-history.py as a picture.

    python3 tools/claude-usage-graph.py week.csv week.png [--timezone UTC]
        [--mark "2026-01-31T19:00Z=Something started"]

Both lines go from 0 to 100% of the weekly limit. One is the recorded weekly figure. The
other is worked out from the 5-hour windows: each starts where the one before it stopped,
and all together are scaled to end at the recorded figure. A second chart shows how far
the two lines are apart. A window that was full is red until the
next one starts. After a full reset of the limits both lines start at 0 again.

A name that ends in .html gives the page itself. A picture needs Node with Playwright.
"""
import argparse
import csv
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

WEEK, WINDOW = 7 * 86400, 5 * 3600
RESET = 10  # a drop of so many points that lasts is a reset of the limits
WIDTH, LEFT, RIGHT = 800, 56, 16
HEIGHT, TOP, BOTTOM = 560, 28, 44  # the chart with both lines
HEIGHT2, TOP2, BOTTOM2 = 190, 14, 26  # the chart with the distance between them
JUST_BEFORE = 1e-3
STYLE = """
body{margin:0;--surface:#191919;--ink:#efefef;--ink2:#a6a6a6;--grid:#333;--s1:#338ced;--s2:#e76624;--bad:#e5484d;background:var(--surface);color:var(--ink);font:15px/1.45 system-ui,sans-serif;width:832px}
main{padding:22px 16px 18px}h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:24px 0 2px}p{margin:0 0 6px;color:var(--ink2)}
.k i{display:inline-block;width:18px;height:4px;border-radius:2px;margin-right:7px;vertical-align:middle}svg{display:block}svg text{fill:var(--ink2);font-size:13.5px;paint-order:stroke;stroke:var(--surface);stroke-width:4px;stroke-linejoin:round}svg text.v{fill:var(--ink);font-weight:600}"""
RENDER = """const{chromium}=require('playwright');(async()=>{const b=await chromium.launch();
const p=await b.newPage({viewport:{width:832,height:600},deviceScaleFactor:3});
await p.goto('file://'+process.argv[1]);await p.locator('body').screenshot({path:process.argv[2]});await b.close()})()"""


def seconds(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def rising(points):
    """Return (time, figure) as (time, total that keeps going up), and the times of resets."""
    totals, resets, highest, base = [], [], 0, 0
    for i, (moment, figure) in enumerate(points):
        if (figure <= highest - RESET and len(points) - i > 2
                and all(n < highest - RESET / 2 for _, n in points[i:i + 12])):
            base += highest
            highest = 0
            resets.append(moment)
        highest = max(highest, figure)
        totals.append((moment, base + highest))
    return totals, resets


class Usage:
    """The figures of one week."""

    def __init__(self, file):
        with open(file) as rows:
            self.rows = sorted((seconds(row[0]), *map(int, row[1:])) for row in list(csv.reader(rows))[1:])
        if not self.rows or not any(row[1] and row[3] for row in self.rows):
            raise SystemExit("There is not enough usage in this file to draw yet.")
        ends = [row[4] for row in self.rows]
        self.end = max(set(ends), key=ends.count)
        self.start = self.end - WEEK
        self.over = time.time() >= self.end
        self.now = self.end if self.over else min(self.rows[-1][0], self.end)
        self.windows, self.total, self.fullest = [], 0, (0, 0)
        for reset in sorted({row[2] for row in self.rows if row[2] > self.start and row[2] - WINDOW < self.end}):
            self.add_window(reset)
        figures, self.resets = rising([(row[0], row[3]) for row in self.rows
                                       if row[4] >= self.end and self.start <= row[0] < self.end])
        self.weekly = 0
        self.week = [(self.start, 0)]
        for window in self.windows:  # a full reset starts a new window
            last = window["points"][-1][0]
            window["to"] = min([window["to"]] + [moment for moment in self.resets if moment > last])
        for moment, figure in figures:
            if figure > self.weekly:
                self.weekly = figure
                self.week.append((moment, figure))

    def add_window(self, reset):
        rows = [(row[0], row[1]) for row in self.rows if row[2] == reset]
        figures, _ = rising([row for row in rows if row[0] < self.end])
        before = max([figure for moment, figure in figures if moment < self.start], default=0)
        points = [(moment, figure - before) for moment, figure in figures if moment >= self.start]
        if not points or not points[-1][1]:
            return
        self.fullest = max(self.fullest, (max(figure for _, figure in rows), reset))
        self.windows.append({
            "from": max(reset - WINDOW, self.start), "to": min(reset, self.now), "points": points,
            "used": points[-1][1], "base": self.total,
            "full": next((moment for moment, figure in rows
                          if figure >= 100 and self.start <= moment < self.end), None)})
        self.total += points[-1][1]

    def windows_at(self, moment):
        """Return what all windows together had used at a time."""
        return max([window["base"] + figure for window in self.windows
                    for then, figure in window["points"] if then <= moment], default=0)

    def week_at(self, moment):
        return max(figure for then, figure in self.week if then <= moment)

    def before_reset(self, total_at, moment):
        """Return the total at the last full reset, which the lines leave out after it."""
        return max([(reset, total_at(reset - JUST_BEFORE)) for reset in self.resets if reset <= moment],
                   default=(0, 0))[1]


class Picture:
    def __init__(self, usage, zone, marks):
        self.usage, self.zone, self.marks = usage, zone, marks
        self.scale = usage.total / usage.weekly
        self.right = usage.end
        tallest = max([usage.windows_at(reset - JUST_BEFORE) - self.cut(reset - JUST_BEFORE)
                       for reset in usage.resets] + [usage.total - self.cut(usage.now)])
        self.top = max(100, tallest / self.scale)
        self.waited = 0  # seconds in windows that were full
        self.days = []
        day = datetime.fromtimestamp(usage.start, zone).replace(hour=0, minute=0)
        while day.timestamp() < self.right:
            self.days.append((day.timestamp(), (day + timedelta(days=1)).timestamp()))
            day += timedelta(days=1)

    def cut(self, moment):
        return self.usage.before_reset(self.usage.windows_at, moment)

    def cut_week(self, moment):
        return self.usage.before_reset(self.usage.week_at, moment)

    def show(self, moment, form):
        return datetime.fromtimestamp(moment, self.zone).strftime(form)

    def x(self, moment):
        return LEFT + (moment - self.usage.start) / (self.right - self.usage.start) * (WIDTH - LEFT - RIGHT)

    def y(self, points):
        """Return the height for points of the weekly limit."""
        return HEIGHT - BOTTOM - points / self.top * (HEIGHT - TOP - BOTTOM)

    def up(self, total):
        """Return the height for 5-hour windows that are added up."""
        return self.y(total / self.scale)

    def grid(self, ticks, y, height, top, bottom, totals, form):
        usage, x, parts = self.usage, self.x, []
        for tick in ticks:
            parts.append(f'<line x1="{LEFT}" x2="{WIDTH - RIGHT}" y1="{y(tick)}" y2="{y(tick)}" stroke="var(--grid)"/>'
                         f'<text x="{LEFT - 7}" y="{y(tick) + 4}" text-anchor="end">{form.format(tick)}</text>')
        for day, next_day in self.days:
            first, last = max(day, usage.start), min(next_day, self.right)
            if day > usage.start:
                parts.append(f'<line x1="{x(day)}" x2="{x(day)}" y1="{top}" y2="{height - bottom}" stroke="var(--grid)"/>')
            if x(last) - x(first) > 34:
                middle = (x(first) + x(last)) / 2
                parts.append(f'<text x="{middle}" y="{height - bottom + 17}" text-anchor="middle">'
                             f'{self.show(day + 3600, "%a")}</text>')
                if totals and first < usage.now:
                    used = usage.week_at(min(last, usage.now)) - usage.week_at(first)
                    parts.append(f'<text class="v" x="{middle}" y="{height - bottom + 34}" text-anchor="middle">+{used}%</text>')
        return "".join(parts)

    def upright(self, moment, dashes):
        return (f'<line x1="{self.x(moment)}" x2="{self.x(moment)}" y1="{TOP - 6}" y2="{HEIGHT - BOTTOM}" '
                f'stroke="var(--ink2)" stroke-width="1.5" stroke-dasharray="{dashes}"/>')

    def window_line(self, window):
        def y(moment, figure):
            return f'{self.up(window["base"] + figure - self.cut(moment)):.1f}'
        path, now = f'M{self.x(window["from"]):.1f},{y(window["from"], 0)}', 0
        resets = [(reset, None) for reset in self.usage.resets if window["from"] < reset < window["to"]]
        for moment, figure in sorted(window["points"] + resets, key=lambda point: point[0]):
            if figure is None:
                path += f"H{self.x(moment):.1f}V{y(moment, now)}"
            elif figure != now:
                path += f"H{self.x(moment):.1f}V{y(moment, figure)}"
                now = figure
        return path + f'H{self.x(window["to"]):.1f}'

    def full_window(self, window):
        """Mark the time between a full window and the next one."""
        since = window["full"]
        until = min([window["to"]] + [reset for reset in self.usage.resets if reset > since])
        self.waited += until - since
        x, y = self.x(since), self.up(self.usage.windows_at(since) - self.cut(since))
        return (f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(self.x(until) - x, 2):.1f}" '
                f'height="{HEIGHT - BOTTOM - y:.1f}" fill="var(--bad)" opacity=".55"/>'
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="var(--bad)" stroke="var(--surface)" stroke-width="2"/>')

    def both_lines(self):
        usage, x, y, up_to = self.usage, self.x, self.y, self.up
        parts = [self.grid(range(0, 101, 20), y, HEIGHT, TOP, BOTTOM, True, "{}%")]
        for moment, words in self.marks:
            if usage.start < moment < usage.now:
                parts.append(self.upright(moment, "6 4")
                             + f'<text x="{x(moment)}" y="{TOP - 12}" text-anchor="middle">{words}</text>')
        for reset in usage.resets:
            parts.append(self.upright(reset, "2 4") + f'<text x="{x(reset) - 6}" y="{HEIGHT - BOTTOM - 12}" '
                         'text-anchor="end">Full reset</text>')
        labels, last = [], None
        for i, window in enumerate(usage.windows):
            path = self.window_line(window)
            parts.append(f'<path d="{path}V{y(0)}H{x(window["from"]):.1f}Z" fill="var(--s1)" opacity="{.30 if i % 2 else .16}"/>'
                         f'<path d="{path}" fill="none" stroke="var(--s1)" stroke-width="2.5" stroke-linejoin="round"/>')
            resets = [reset for reset in usage.resets if window["from"] < reset < window["to"]]
            if resets:
                before = resets[0] - JUST_BEFORE
                left, up = x(resets[0]) - 6, up_to(usage.windows_at(before) - self.cut(before)) - 7
            else:
                left = x(window["to"]) - 4
                up = up_to(window["base"] + window["used"] - self.cut(window["to"] - 1)) - 7
            if window["full"]:
                parts.append(self.full_window(window))
            crosses = any(left - 8 * len(f'{window["used"]}%') < x(reset) < left for reset in usage.resets)
            if left < LEFT + 44:
                left, up = LEFT + 44, up - 6
            if window["used"] >= 10 and not crosses and (
                    last is None or abs(last[1] - up) >= 16 or left - last[0] >= 44):
                labels.append(f'<text class="v" x="{left:.1f}" y="{up:.1f}" text-anchor="end">{window["used"]}%</text>')
                last = left, up
        path = f"M{x(usage.start)},{y(0)}"  # the recorded weekly figure
        for moment, figure in sorted(usage.week[1:] + [(reset - JUST_BEFORE, None) for reset in usage.resets],
                                     key=lambda point: point[0]):
            height = 0 if figure is None else figure - self.cut_week(moment)
            path += f"H{x(moment):.1f}V{y(height):.1f}"
        parts.append(f'<path d="{path}H{x(usage.now):.1f}" fill="none" stroke="var(--s2)" stroke-width="2.5" stroke-linejoin="round"/>')
        end = f'<circle cx="{x(usage.now)}" cy="{y(usage.weekly - self.cut_week(usage.now))}" r="5" fill="var(--s2)" stroke="var(--surface)" stroke-width="2"/>'
        return "".join(parts + labels + [end])

    def distance(self):
        """Draw how far the lines are apart, in points of the weekly limit."""
        usage, x = self.usage, self.x
        moments = {moment for window in usage.windows for moment, _ in window["points"]} | {moment for moment, _ in usage.week}
        apart = [(moment, usage.week_at(moment) - usage.windows_at(moment) / self.scale) for moment in sorted(moments)]
        limit = 4
        while limit <= max(abs(points) for _, points in apart):
            limit += 2

        def y(points):
            return HEIGHT2 - BOTTOM2 - (points + limit) / (2 * limit) * (HEIGHT2 - TOP2 - BOTTOM2)
        path = f"M{x(usage.start)},{y(0)}" + "".join(f"H{x(moment):.1f}V{y(points):.1f}" for moment, points in apart)
        path += f"H{x(usage.now):.1f}"
        grid = self.grid((-limit, -limit // 2, 0, limit // 2, limit), y, HEIGHT2, TOP2, BOTTOM2, False, "{:+d}")
        return (grid.replace(">+0<", ">0<")
                + f'<path d="{path}V{y(0)}H{x(usage.start)}Z" fill="var(--s2)" opacity=".18"/>'
                f'<path d="{path}" fill="none" stroke="var(--s2)" stroke-width="2"/>'
                f'<line x1="{LEFT}" x2="{WIDTH - RIGHT}" y1="{y(0)}" y2="{y(0)}" stroke="var(--ink2)" stroke-width="1.5"/>')

    def page(self):
        usage = self.usage
        lines, distance = self.both_lines(), self.distance()
        full = sum(1 for window in usage.windows if window["full"])
        if full:
            note = (f'<p class="k"><i style="background:var(--bad)"></i>Window full, waiting for the next one: {full} '
                    f'time{"s" * (full > 1)}, {int(self.waited // 3600)} h {int(self.waited % 3600 // 60):02d} min in total</p>')
        else:
            figure, reset = usage.fullest
            note = f'<p>No 5-hour window was full. The fullest was {figure}%, the one until {self.show(reset, "%a %H:%M")}.</p>'
        form = "%a %d %b %H:%M"
        return f'''<!DOCTYPE html><html><head><meta charset="utf-8"><style>{STYLE}</style></head><body><main>
<h1>Claude usage, {self.show(usage.start, "week of %-d %B") if usage.over else "this week"}</h1><p>{self.show(usage.start, form)} to {self.show(usage.now, form)} ({self.zone})</p>
<h2>Weekly limit used: {usage.weekly}%</h2><p class="k"><i style="background:var(--s2)"></i>Recorded weekly figure<i style="background:var(--s1);margin-left:18px"></i>Worked out from the 5-hour windows</p><p>100% of a 5-hour window = about {usage.weekly / usage.total * 100:.1f}% of the week.</p><p>The numbers along the line show how much of each window was used.</p>{note}
<svg width="{WIDTH}" height="{HEIGHT}">{lines}</svg><h2>How far the lines are apart</h2><p>In points of the weekly limit. Above 0, the week went up faster than the windows.</p><svg width="{WIDTH}" height="{HEIGHT2}">{distance}</svg></main></body></html>'''


def mark(text):
    moment, _, words = text.partition("=")
    return seconds(moment), words


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("week", help="the file from claude-usage-history.py")
    parser.add_argument("picture", help="the picture to make, .png or .html")
    parser.add_argument("--timezone", type=ZoneInfo, default=ZoneInfo("UTC"), help="a name from the tz database")
    parser.add_argument("--mark", type=mark, action="append", default=[], help='a moment to show, as "time=words"')
    options = parser.parse_args()
    page = Picture(Usage(options.week), options.timezone, options.mark).page()
    picture = Path(options.picture).resolve()
    if picture.suffix == ".html":
        picture.write_text(page)
        return
    with tempfile.NamedTemporaryFile("w", suffix=".html") as file:
        file.write(page)
        file.flush()
        subprocess.run(["node", "-e", RENDER, file.name, str(picture)], check=True)


if __name__ == "__main__":
    main()
