#!/usr/bin/env python3
"""Pulse collector: reads scheduler runs and project files on this Mac,
builds data.json, encrypts it to data.enc.json, and (with --push) pushes it
to GitHub so the phone app can show it.

Add a project tab: write a function that returns a tab dict and add it to TABS.
"""
import base64, datetime as dt, glob, json, os, re, subprocess, sys, time

HOME = os.path.expanduser("~")
ROOT = os.path.dirname(os.path.abspath(__file__))
CLAUDE = os.path.join(HOME, "Library/Application Support/Claude")
IG = os.path.join(HOME, "Downloads/claude-skill/reeldash")
TECH = os.path.join(HOME, "Downloads/claude-skill/daybyte")
GH_USER = "eshaananand"


def read(path, default=""):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return default


def iso(ms_or_str):
    if ms_or_str is None:
        return None
    if isinstance(ms_or_str, (int, float)):
        return dt.datetime.fromtimestamp(ms_or_str / 1000, dt.timezone.utc).isoformat()
    return ms_or_str


def parse_iso(s):
    if not s:
        return None
    if isinstance(s, (int, float)):
        return dt.datetime.fromtimestamp(s / 1000, dt.timezone.utc)
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------- cron ----------
def _field(spec, lo, hi):
    out = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, step = part.split("/")
            step = int(step)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = map(int, part.split("-"))
        else:
            a = b = int(part)
        out.update(range(a, b + 1, step))
    return out


def cron_sets(expr):
    m, h, dom, mon, dow = expr.split()
    dows = {d % 7 for d in _field(dow, 0, 7)}
    return (_field(m, 0, 59), _field(h, 0, 23), _field(dom, 1, 31),
            _field(mon, 1, 12), dows, dom == "*", dow == "*")


def cron_match(sets, t):
    M, H, D, MO, W, dom_any, dow_any = sets
    if t.minute not in M or t.hour not in H or t.month not in MO:
        return False
    cdow = (t.weekday() + 1) % 7  # cron: 0 = Sunday
    if dom_any or dow_any:
        return (t.day in D) and (cdow in W)
    return (t.day in D) or (cdow in W)


def cron_times(expr, start, end):
    """Local datetimes matching expr in [start, end)."""
    sets = cron_sets(expr)
    t = start.replace(second=0, microsecond=0)
    out = []
    while t < end:
        if t.hour in sets[1] and cron_match(sets, t):
            out.append(t)
        t += dt.timedelta(minutes=1)
    return out


def cron_human(expr):
    m, h, dom, mon, dow = expr.split()
    try:
        times = sorted(f"{hh:02d}:{mm:02d}" for hh in _field(h, 0, 23) for mm in _field(m, 0, 59))
    except ValueError:
        return expr
    names = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    days = "every day" if dow == "*" else ", ".join(names[d % 7] for d in sorted(_field(dow, 0, 7)))
    return f"{', '.join(times)} · {days}"


# ---------- schedulers ----------
def project_of(task_id, cwd=""):
    s = (task_id + " " + (cwd or "")).lower()
    if "continued tomorrow" in s or "continuedtomorrow" in s:
        return "Continued Tomorrow"
    if "daybyte" in s or "daybyte" in s:
        return "DayByte"
    if "reeldash" in s or "instagram" in s:
        return "ReelDash"
    if "pulse" in s:
        return "Pulse"
    return "Other"


def collect_schedulers():
    base = os.path.join(CLAUDE, "claude-code-sessions")
    tasks, runs = [], {}
    for acct in glob.glob(os.path.join(base, "*", "*")):
        try:
            cfg = json.load(open(os.path.join(acct, "scheduled-tasks.json")))
            tasks += cfg.get("scheduledTasks", [])
        except (OSError, ValueError):
            pass
        for f in glob.glob(os.path.join(acct, "local_*.json")):
            try:
                d = json.load(open(f))
            except (OSError, ValueError):
                continue
            tid = d.get("scheduledTaskId")
            if not tid:
                continue
            p = d.get("postTurnSummary") or {}
            created = d.get("createdAt")
            last = d.get("lastActivityAt") or created
            status = p.get("status_category")
            finished = d.get("postTurnSummaryFor") and d.get("postTurnSummaryFor") == d.get("lastAssistantUuid")
            if not status or not finished:
                age_min = (time.time() * 1000 - (last or 0)) / 60000
                status = "running" if age_min < 20 else (status or "stopped")
            runs.setdefault(tid, []).append({
                "at": iso(created),
                "lastActivity": iso(last),
                "status": status,
                "detail": p.get("status_detail", ""),
                "needs": p.get("needs_action", ""),
                "summary": (d.get("turnWrapUp") or {}).get("description", ""),
                "archived": bool(d.get("isArchived")),
            })

    now = dt.datetime.now().astimezone()
    out = []
    for t in tasks:
        tid = t["id"]
        r = sorted(runs.get(tid, []), key=lambda x: x["at"] or "", reverse=True)
        cron = t.get("cronExpression")
        fire = t.get("fireAt")
        nxt, missed, today = None, [], []
        if t.get("enabled"):
            if cron:
                upcoming = cron_times(cron, now, now + dt.timedelta(days=8))
                nxt = upcoming[0].isoformat() if upcoming else None
            elif fire and parse_iso(fire) > now:
                nxt = iso(fire)
        if cron:
            day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
            today = [x.strftime("%H:%M") for x in cron_times(cron, day0, day0 + dt.timedelta(days=1))] if t.get("enabled") else []
            if t.get("enabled"):
                floor = parse_iso(t.get("missedRunScanFloor")) or (now - dt.timedelta(days=2))
                created = dt.datetime.fromtimestamp(t.get("createdAt", 0) / 1000).astimezone()
                start = max(now - dt.timedelta(days=2), floor, created)
                run_times = [parse_iso(x["at"]) for x in r if x["at"]]
                for due in cron_times(cron, start.astimezone(), now - dt.timedelta(minutes=30)):
                    due = due.astimezone()
                    if not any(due - dt.timedelta(minutes=10) <= rt <= due + dt.timedelta(hours=3) for rt in run_times):
                        missed.append(due.isoformat())
        out.append({
            "id": tid,
            "title": t.get("displayName") or tid,
            "project": project_of(tid, t.get("cwd", "")),
            "enabled": bool(t.get("enabled")),
            "createdAt": iso(t.get("createdAt")),
            "quiet": tid.startswith("pulse"),
            "schedule": cron_human(cron) if cron else ("One-time · " + parse_iso(fire).astimezone().strftime("%d %b %H:%M") if fire else "Manual"),
            "cron": cron,
            "oneTime": bool(fire and not cron),
            "todayTimes": today,
            "next": nxt,
            "lastRun": t.get("lastRunAt"),
            "missed": missed,
            "runs": r[:8],
        })
    out.sort(key=lambda x: (not x["enabled"], x["next"] or "9999"))
    return out



def calendar7(scheds_raw):
    """Every scheduled run from today 00:00 for 7 days: [{at, id}]."""
    now = dt.datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + dt.timedelta(days=7)
    out = []
    for s in scheds_raw:
        if not s["enabled"]:
            continue
        if s["cron"]:
            for t in cron_times(s["cron"], start, end):
                if s.get("createdAt") and t < parse_iso(s["createdAt"]):
                    continue
                out.append({"at": t.isoformat(), "id": s["id"]})
        elif s["next"]:
            t = parse_iso(s["next"]).astimezone()
            if start <= t < end:
                out.append({"at": t.isoformat(), "id": s["id"]})
    # one-time tasks that already fired today still belong on today's calendar
    for s in scheds_raw:
        if s["oneTime"] and not s["enabled"] and s["runs"]:
            t = parse_iso(s["runs"][0]["at"]).astimezone()
            if start <= t < end:
                out.append({"at": t.isoformat(), "id": s["id"]})
    return sorted(out, key=lambda x: x["at"])


def collect_usage():
    """Live limits from usage.json (written by the pulse-refresh task from the Claude app),
    else the app's older plan-usage-history.json (5-hour and weekly only)."""
    hist = None
    try:
        d = json.load(open(os.path.join(CLAUDE, "plan-usage-history.json")))
        x = d["samples"][-1]
        hist = {"at": iso(x["t"]), "windows": [
            {"label": "5-hour limit", "used": x["u"].get("fh")},
            {"label": "Weekly · all models", "used": x["u"].get("sd")}]}
    except Exception:
        pass
    try:
        u = json.load(open(os.path.join(ROOT, "usage.json")))
        live = {"at": u["at"], "plan": u.get("plan"), "windows": [
            {"label": w["label"], "used": w.get("percentUsed", w.get("used")), "resetsAt": w.get("resetsAt")} for w in u.get("windows", [])]}
        if not hist or parse_iso(live["at"]) >= parse_iso(hist["at"]):
            return live
    except Exception:
        pass
    return hist


# ---------- markdown helpers ----------
def md_sections(text, level=2):
    """Split markdown into [(heading, body)] at the given heading level."""
    parts, cur, buf = [], None, []
    mark = "#" * level + " "
    for line in text.splitlines():
        if line.startswith(mark):
            if cur is not None or buf:
                parts.append((cur, "\n".join(buf).strip()))
            cur, buf = line[len(mark):].strip(), []
        else:
            buf.append(line)
    parts.append((cur, "\n".join(buf).strip()))
    return parts


def md_tables(text):
    """Return list of tables: {'head': [...], 'rows': [[...]]}."""
    tables, lines = [], text.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].strip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|[\s:\-|]+\|\s*$", lines[i + 1]):
            cells = lambda l: [c.strip() for c in l.strip().strip("|").split("|")]
            head, rows = cells(lines[i]), []
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(cells(lines[i]))
                i += 1
            tables.append({"head": head, "rows": rows})
        else:
            i += 1
    return tables


def strip_tables(text):
    return "\n".join(l for l in text.splitlines() if not l.strip().startswith("|")).strip()


# ---------- ReelDash ----------
def tab_reeldash():
    queue_md = read(os.path.join(IG, "content/QUEUE.md"))
    rows, head = [], None
    for t in md_tables(queue_md):
        if t["head"] and t["head"][0].lower() == "id":
            head = t["head"]
            break
    if head:  # rows may continue after text without a new header
        for line in queue_md.splitlines():
            if line.strip().startswith("|") and not re.match(r"^\s*\|[\s:\-|]+\|\s*$", line):
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if len(cells) == len(head) and cells[0].lower() != "id":
                    rows.append(dict(zip(head, cells)))
    post_md = read(os.path.join(IG, "content/POST-LOG.md"))
    posted = {}
    for title, body in md_sections(post_md, 2):
        tbl = md_tables(body)
        if tbl:
            posted[title or "Instagram"] ={"head": tbl[0]["head"], "rows": list(reversed(tbl[0]["rows"]))}
    def plat(name):
        for k, v in posted.items():
            if name.lower() in k.lower():
                return v
        return {"head": [], "rows": []}
    ig, yt = plat("Instagram"), plat("YouTube")
    today = dt.date.today().isoformat()
    upcoming = [r for r in rows if "to post" in (r.get("Instagram", "") + r.get("YouTube", "")).lower()]
    waiting = [r for r in rows if "needs-approval" in r.get("status", "").lower() or "needs approval" in r.get("status", "").lower()]

    stats = md_sections(read(os.path.join(IG, "reviews/STATS-LOG.md")), 2)
    stats = [s for s in stats if s[0]]
    latest_stats = stats[-1] if stats else (None, "")

    return {
        "id": "reeldash", "title": "ReelDash", "icon": "🎬",
        "kpis": [
            {"label": "Posted today", "value": sum(1 for r in ig["rows"] + yt["rows"] if len(r) > 1 and today in r[1]), "hint": "IG + YT"},
            {"label": "Still to post", "value": len(upcoming)},
            {"label": "Waiting your OK", "value": len(waiting), "warn": len(waiting) > 0},
            {"label": "YouTube Shorts", "value": len(yt["rows"])},
            {"label": "Instagram reels", "value": len(ig["rows"])},
        ],
        "sections": [
            {"title": "Today", "short": "Today", "kind": "md", "body": read(os.path.join(IG, "content/TODAY.md")).split("\n", 1)[-1]},
            {"title": "Queue (upcoming + recent)", "short": "Queue", "kind": "cards", "rows": rows, "titleKey": "id", "subKey": "topic / format"},
            {"title": "Latest numbers · " + (latest_stats[0] or ""), "short": "Numbers", "kind": "md", "body": latest_stats[1]},
            {"title": "Posted on YouTube", "short": "YouTube", "kind": "table", "table": yt, "limit": 8},
            {"title": "Posted on Instagram", "short": "Instagram", "kind": "table", "table": ig, "limit": 8},
        ],
    }


# ---------- DayByte ----------
def tab_daybyte():
    plan = read(os.path.join(TECH, "MONTH-01.txt"))
    planned = {}
    cur = None
    for line in plan.splitlines():
        m = re.match(r"^Day (\d+)\s+A:\s*(.*)", line)
        if m:
            cur = int(m.group(1)); planned[cur] = {"A": m.group(2).strip()}
            continue
        m = re.match(r"^\s+B:\s*(.*)", line)
        if m and cur:
            planned[cur]["B"] = m.group(1).strip()
    days, posted = [], 0
    for d in sorted(glob.glob(os.path.join(TECH, "content/day*"))):
        n = int(re.sub(r"\D", "", os.path.basename(d)) or 0)
        text = read(os.path.join(d, "TEXT.md"))
        titles = re.findall(r"YOUTUBE TITLE:\s*(.+)", text)
        pm = re.search(r"POSTED\s+(\S+)", text)
        vids = glob.glob(os.path.join(TECH, "videos", "*", os.path.basename(d), "*.mp4"))
        status = f"posted {pm.group(1)}" if pm else ("built, not posted" if vids else "in progress")
        posted += 1 if pm else 0
        days.append({"day": f"Day {n:02d}", "status": status, "videos": len(vids),
                     "titles": " / ".join(titles) or " / ".join(planned.get(n, {}).values())})
    next_days = [k for k in sorted(planned) if k > len(days)][:3]
    upcoming = [{"day": f"Day {k:02d}", "status": "planned", "titles": planned[k].get("A", "") + " / " + planned[k].get("B", "")} for k in next_days]

    report = md_sections(read(os.path.join(TECH, "content/REPORT.md")), 2)
    report = [s for s in report if s[0]]
    sections = [
        {"title": "Days built / posted", "short": "Days", "kind": "cards", "rows": list(reversed(days)), "titleKey": "day", "subKey": "titles"},
        {"title": "Coming up (Month 1 plan)", "short": "Plan", "kind": "cards", "rows": upcoming, "titleKey": "day", "subKey": "titles"},
    ]
    if report:
        sections.insert(0, {"title": "Latest report · " + report[-1][0], "short": "Report", "kind": "md", "body": report[-1][1]})
    else:
        sections.append({"title": "Report", "short": "Report", "kind": "md", "body": "No content/REPORT.md yet. The 9 PM daily run writes views, likes, subscribers and comments here."})
    return {
        "id": "daybyte", "title": "DayByte", "icon": "💡",
        "kpis": [
            {"label": "Days posted", "value": f"{posted}/30"},
            {"label": "Videos built", "value": sum(d["videos"] for d in days)},
            {"label": "Next topic", "value": f"Day {len(days) + 1:02d}" if len(days) < 30 else "done"},
        ],
        "sections": sections,
    }


TABS = []  # old project tabs replaced by SOCIAL

DAYBYTE_START = dt.date(2026, 12, 15)  # DayByte day N goes out on 15 Dec + N


def dlabel(d):
    """'Sun 20 Dec' from a date or 'YYYY-MM-DD'."""
    if isinstance(d, str):
        try:
            d = dt.date.fromisoformat(d[:10])
        except ValueError:
            return d
    return d.strftime("%a %-d %b")

# ---------- Social: page -> platform -> videos / numbers / upcoming ----------

def parse_queue(queue_md):
    """Queue rows as dicts; tolerates stray '|' inside the topic text."""
    head = None
    for t in md_tables(queue_md):
        if t["head"] and t["head"][0].lower() == "id":
            head = t["head"]; break
    rows = []
    if not head:
        return rows
    n = len(head)
    for line in queue_md.splitlines():
        if not line.strip().startswith("|") or re.match(r"^\s*\|[\s:\-|]+\|\s*$", line):
            continue
        c = [x.strip() for x in line.strip().strip("|").split("|")]
        if len(c) < 2 or c[0].lower() == "id" or not re.match(r"^(day\d|quote-)", c[0]):
            continue
        if any(x.lower().startswith("dropped") for x in c[3:]):  # owner dropped it: the slot is open again
            continue
        c += [""] * (n - len(c))  # rows still being written: missing cells are empty
        if len(c) > n:  # fold the extras back into the topic column (index 2)
            extra = len(c) - n
            c = c[:2] + [" | ".join(c[2:3 + extra])] + c[3 + extra:]
        rows.append(dict(zip(head, c)))
    return rows


MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
SLOT_NUM = {"10am": 1, "10:00": 1, "3pm": 2, "15:00": 2, "7pm": 3, "19:00": 3, "2pm": 2, "14:00": 2, "6pm": 3, "18:00": 3}
NEW_TIMES = dt.date(2026, 12, 22)  # owner timetable: everything done by 18:00


# Holiday pace (owner, 23 Dec 2026): ReelDash 10:00 + 18:00; DayByte and the story stay at two a day
HOLIDAY = (dt.date(2026, 12, 28), dt.date(2027, 1, 7))


def holiday(d):
    return HOLIDAY[0] <= d <= HOLIDAY[1]


ONE_A_DAY = dt.date(2027, 1, 2)  # owner, 29 Dec: one video a day; DayByte from 5 Jan


def rd_times(d):
    if d >= ONE_A_DAY:
        return ("10:00",)
    return ("10:00", "14:00", "18:00") if d >= NEW_TIMES else ("10:00", "15:00", "19:00")


def db_times(d):
    if d >= dt.date(2027, 1, 5):
        return ("11:00",)
    return ("11:00", "16:00") if d >= NEW_TIMES else ("12:00", "18:00")
SLOT_TIME = {1: "10:00", 2: "15:00", 3: "19:00"}


POSTS = []


def reeldash_posts():
    """Every real ReelDash post in POST-LOG.md, one per link, any row format."""
    out, seen = [], set()
    for line in read(os.path.join(IG, "content/POST-LOG.md")).splitlines():
        if not line.strip().startswith("|") or re.search(r"\|\s*(NOT POSTED|SKIPPED)\s*\|", line, re.I):
            continue
        link = re.search(r"https?://(?:www\.)?(instagram\.com/\S+?|youtube\.com/shorts/[\w-]+|youtu\.be/[\w-]+)(?=[\s|)]|$)", line)
        if not link or link.group(0) in seen:
            continue
        seen.add(link.group(0))
        m = re.search(r"(\d{4})-(\d\d)-(\d\d)", line)
        if m:
            date = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        else:
            m = re.search(r"\b(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*", line)
            if not m:
                continue
            today = dt.date.today(); mo = MONTHS[m.group(2).lower()]
            date = dt.date(today.year - (1 if mo > today.month + 1 else 0), mo, int(m.group(1)))
        vid = re.search(r"day\d+-\d+b?", line)
        slot = re.search(r"\b(10am|2pm|3pm|6pm|7pm|10:00|14:00|15:00|18:00|19:00) slot", line)
        num = int(re.match(r"day\d+-(\d)", vid.group(0)).group(1)) if vid else None
        if slot and (not num or num > 3):
            num = SLOT_NUM[slot.group(1)]
        if not num:
            c = [x.strip() for x in line.strip().strip("|").split("|")]
            num = int(c[1]) if len(c) > 1 and c[1] in ("1", "2", "3") else None
        tm = re.search(r"~(\d{1,2}):(\d\d)", line) or re.search(r"\|\s*(\d{1,2}):(\d\d)\s*\|", line)
        hhmm = f"{int(tm.group(1)):02d}:{tm.group(2)}" if tm else (rd_times(date)[num - 1] if num in (1, 2, 3) else "")
        title = re.search(r'Title "([^"]+)"', line)
        fname = re.search(r"day\d+-\d+b? \(([^)]+)\)", line) or re.search(r"day\d+-\d+b? ([A-Z][\w' ]+?)\s*\|", line)
        out.append({"platform": "Instagram" if "instagram" in link.group(1) else "YouTube", "date": date, "time": hhmm,
                    "num": num, "vid": vid.group(0) if vid else "", "link": link.group(0),
                    "title": title.group(1) if title else (fname.group(1) if fname else "")})
    out.sort(key=lambda e: (e["date"], e["time"]))
    return out


def has_num(x):
    return bool(re.search(r"\d", x or "")) and " / " not in (x or "") and "not available" not in (x or "")


def latest_numbers(stats_md, platform):
    """Newest STATS-LOG section with real numbers for this platform."""
    secs = [x for x in md_sections(stats_md, 2) if x[0]]
    for title, body in reversed(secs):
        out = []
        for t in md_tables(body):
            h = [c.lower() for c in t["head"]]
            if "platform" not in h or "views" not in h:
                continue
            for r in t["rows"]:
                row = dict(zip(h, r))
                if platform.lower() in row.get("platform", "").lower() and has_num(row.get("views")):
                    stats = []
                    for key, lab in (("views", "views"), ("stayed / non-follower %", "stayed"), ("likes", "likes"),
                                     ("comments", "comments"), ("saves", "saves"), ("shares", "shares"), ("follows/subs", "new subs")):
                        v = row.get(key, "")
                        v = re.sub(r"\s*stayed$", "", v or "")
                        if v and v not in ("-", "n/a") and "not " not in v:
                            stats.append({"k": lab, "v": v})
                    out.append({"title": row.get("video", ""), "stats": stats})
        if out:
            return {"asOf": title, "rows": out}
    return {"asOf": None, "rows": []}


def reeldash_social():
    global POSTS
    POSTS = reeldash_posts()
    queue_md = read(os.path.join(IG, "content/QUEUE.md"))
    qrows = parse_queue(queue_md)
    stats_md = read(os.path.join(IG, "reviews/STATS-LOG.md"))
    plats = []
    for pid, name in (("instagram", "Instagram"), ("youtube", "YouTube")):
        vids = [{"title": e["title"] or e["vid"], "link": e["link"], "note": "",
                 "when": dlabel(e["date"]) + (", " + e["time"] if e["time"] else "") + (f" ({e['vid']})" if e["vid"] else "")}
                for e in reversed(POSTS) if e["platform"] == name]
        up = [{"id": r["id"], "when": dlabel(r.get("slot", "")[:10]) + (", " + r.get("slot", "")[11:16] if re.match(r"\d{4}-\d\d-\d\d \d", r.get("slot", "")) else ""), "title": r.get("topic / format", ""), "status": r.get("status", "")}
              for r in qrows if "to post" in r.get(name, "").lower()]
        nums = latest_numbers(stats_md, name)
        total_views = 0
        for r in nums["rows"]:
            v = next((x["v"] for x in r["stats"] if x["k"] == "views"), "")
            m = re.match(r"[\d,]+", v.strip())
            total_views += int(m.group(0).replace(",", "")) if m else 0
        plats.append({"id": pid, "title": name, "handle": "@reeldashx",
                      "kpis": [{"label": "Posted", "value": len(vids)}, {"label": "To post", "value": len(up)},
                               {"label": "Views (latest read)", "value": f"{total_views:,}" if total_views else "—"}],
                      "videos": vids, "numbers": nums, "upcoming": up})
    return {"id": "reeldash", "title": "ReelDash", "sub": "Discipline & focus", "platforms": plats}


def daybyte_social():
    plan = read(os.path.join(TECH, "MONTH-01.txt"))
    planned, cur = {}, None
    for line in plan.splitlines():
        m = re.match(r"^Day (\d+)\s+A:\s*(.*)", line)
        if m:
            cur = int(m.group(1)); planned[cur] = [m.group(2).strip()]; continue
        m = re.match(r"^\s+B:\s*(.*)", line)
        if m and cur:
            planned[cur].append(m.group(1).strip())
    yt, ig, done = [], [], 0
    for d in sorted(glob.glob(os.path.join(TECH, "content/day*"))):
        n = int(re.sub(r"\D", "", os.path.basename(d)) or 0)
        text = read(os.path.join(d, "TEXT.md"))
        titles = re.findall(r"YOUTUBE TITLE:\s*(.+)", text)
        pm = re.search(r"## POSTED\s+(\S+)(.*)", text, re.S)
        go_live = DAYBYTE_START + dt.timedelta(days=n)
        if not pm and re.search(r"## SCHEDULED", text) and go_live <= dt.date.today():
            pm = re.search(r"## (SCHEDULED)\s+\S+(.*)", text, re.S)
            pm = type("M", (), {"group": lambda self, i, _m=pm, _d=go_live.isoformat(): _d if i == 1 else _m.group(2)})()
        if not pm:
            continue
        done = max(done, n)
        block = pm.group(2)
        ytline = next((l for l in block.splitlines() if "youtube" in l.lower()), "")
        links = re.findall(r"https?://\S+?(?=[\s,]|$)", ytline)
        for i, t in enumerate(titles):
            yt.append({"title": t, "when": f"{dlabel(pm.group(1))} (Day {n})", "link": links[i] if i < len(links) else None, "note": ""})
            ig.append({"title": t, "when": f"{dlabel(pm.group(1))} (Day {n})", "link": None, "note": ""})
    up = []
    for k in sorted(planned):
        if k > done and len(up) < 6:
            for i, t in enumerate(planned[k]):
                up.append({"id": f"Day {k} {'AB'[i]}", "when": dlabel(DAYBYTE_START + dt.timedelta(days=k)) + ", " + db_times(DAYBYTE_START + dt.timedelta(days=k))[i], "title": t, "status": "planned"})
    report = read(os.path.join(TECH, "content/REPORT.md"))
    plats = []
    for pid, name, handle, vids in (("instagram", "Instagram", "@daybytetech", ig), ("youtube", "YouTube", "@daybyte", yt)):
        nums = latest_numbers(report, name) if report else {"asOf": None, "rows": []}
        plats.append({"id": pid, "title": name, "handle": handle,
                      "kpis": [{"label": "Posted", "value": len(vids)}, {"label": "Day", "value": f"{done}/30"}],
                      "videos": list(reversed(vids)), "numbers": nums, "upcoming": up,
                      "numbersNote": None if report else "Numbers appear after the first 9 PM DayByte report."})
    return {"id": "daybyte", "title": "DayByte", "sub": "Tech explained", "platforms": plats}



# ---------- Mishti & Dadi (kids YouTube): Mon/Wed/Fri at 17:00, Sat at 10:00, from 21 Dec ----------
KIDS_EPS = []
KIDS = os.path.join(HOME, "Downloads/claude-skill/mishti-dadi")
KIDS_START = dt.date(2026, 12, 21)
KIDS_CHANNEL = "UCx3lP21qEoOriqtp5lXVZbA"  # @MishtiAndDadi, public feed (no login, no tokens)
KIDS_OFFSETS = (0, 2, 4, 5)


def kids_date(ep):
    return KIDS_START + dt.timedelta(days=7 * ((ep - 1) // 4) + KIDS_OFFSETS[(ep - 1) % 4])


def kids_time(d):
    return "10:00" if d.weekday() == 5 else "17:00"  # Saturday mornings (owner)


def kids_ep_on(d):
    w, r = divmod((d - KIDS_START).days, 7)
    return 4 * w + KIDS_OFFSETS.index(r) + 1 if w >= 0 and r in KIDS_OFFSETS else None


def kids_feed():
    """Public videos from the channel's RSS feed; last good copy kept for offline runs."""
    cache = os.path.join(ROOT, "kids-feed.json")
    try:
        import html  # system curl: uses the Mac's own certificates
        x = subprocess.run(["curl", "-sf", "--max-time", "8", f"https://www.youtube.com/feeds/videos.xml?channel_id={KIDS_CHANNEL}"],
                           capture_output=True, text=True, check=True).stdout
        if "<feed" not in x:
            raise ValueError("no feed")
        vids = []
        for e in re.findall(r"<entry>(.*?)</entry>", x, re.S):
            g = lambda pat: (re.search(pat, e, re.S) or [None, ""])[1]
            vids.append({"id": g(r"<yt:videoId>(.*?)<"), "title": html.unescape(g(r"<title>(.*?)<")),
                         "published": g(r"<published>(.*?)<"), "views": int(g(r'views="(\d+)"') or 0)})
        json.dump(vids, open(cache, "w"))
        return vids
    except Exception:
        try:
            return json.load(open(cache))
        except Exception:
            return []


def _kids_led():
    try:
        return ledger_last()
    except Exception:
        return {}


def kids_eps():
    plan = read(os.path.join(KIDS, "scripts/plan-weeks-01-02.md"))
    names = {int(n): t.strip() for n, t in re.findall(r"Ep (\d+): ([^|]+)", plan)}
    feed = sorted(kids_feed(), key=lambda v: v["published"])
    out = []
    # episodes past the first plan: take them from the ledger and the finished files
    more = [int(m.group(1)) for k in _kids_led() if (m := re.match(r"kids:yt:ep(\d+)$", k))]
    for f in glob.glob(os.path.join(KIDS, "videos", "*", "Ep*", "Ep*.mp4")):
        m = re.match(r"Ep(\d+)-(.+)\.mp4$", os.path.basename(f))
        if m:
            more.append(int(m.group(1))); names.setdefault(int(m.group(1)), m.group(2).replace("-", " "))
    for ep in range(1, max(list(names) + more + [len(feed)]) + 1):
        d = kids_date(ep)
        vid = None
        for v in feed:  # match by release date, else by order
            pub = parse_iso(v["published"])
            if pub and pub.astimezone().date() == d:
                vid = v
        if not vid and ep <= len(feed):
            vid = feed[ep - 1]
        files = glob.glob(os.path.join(KIDS, "videos", "*", f"Ep{ep:02d}", f"Ep{ep:02d}-*.mp4"))
        if vid:
            state = "posted"
        elif files:
            state = "late" if dt.datetime.combine(d, dt.time.fromisoformat(kids_time(d))) < dt.datetime.now() else "waiting"
        else:
            state = "missing"
        if state != "posted" and _kids_led().get(f"kids:yt:ep{ep:02d}") in ("scheduled", "scheduled-done"):
            state = "scheduled"  # scheduled in YouTube Studio (ledger); the public feed only shows it once live
        pub = parse_iso(vid["published"]).astimezone() if vid else None
        out.append({"ep": ep, "date": d, "name": names.get(ep, ""), "state": state, "vid": vid,
                    "time": pub.strftime("%H:%M") if pub else kids_time(d)})
    return out


def kids_social():
    eps = kids_eps()
    posted = [e for e in eps if e["state"] == "posted"]
    up = [e for e in eps if e["state"] != "posted" and e["date"] >= dt.date.today() - dt.timedelta(days=2)]
    views = sum(e["vid"]["views"] for e in posted)
    st_txt = {"scheduled": "scheduled", "waiting": "needs your OK", "ready": "made, not on YouTube yet", "late": "not on YouTube yet", "missing": "not made"}
    return {"id": "kids", "title": "Mishti & Dadi", "sub": "Kids · Mon, Wed, Fri, Sat",
            "platforms": [{"id": "youtube", "title": "YouTube", "handle": "@MishtiAndDadi",
                           "kpis": [{"label": "Posted", "value": len(posted)}, {"label": "To post", "value": len(up)},
                                    {"label": "Views", "value": f"{views:,}"}],
                           "videos": [{"title": e["vid"]["title"], "when": f"{dlabel(e['date'])}, {e['time']} (Ep {e['ep']})",
                                       "link": f"https://youtube.com/watch?v={e['vid']['id']}", "note": ""} for e in reversed(posted)],
                           "numbers": {"asOf": "live from YouTube", "rows": [{"title": f"Ep {e['ep']}: {e['name']}", "stats": [{"k": "views", "v": str(e["vid"]["views"])}]} for e in reversed(posted)]},
                           "upcoming": [{"id": f"Ep {e['ep']}", "when": f"{dlabel(e['date'])}, {e['time']}", "title": e["name"], "status": st_txt[e["state"]]} for e in up]}]}


# ---------- Continued Tomorrow (serial stories): 13:00 and 17:00, rows in continued-tomorrow/scripts/QUEUE.md ----------
CT_Q = os.path.join(HOME, "Downloads/claude-skill/continued-tomorrow/scripts/QUEUE.md")


def ct_parts():
    out = []
    now = dt.datetime.now()
    for line in read(CT_Q).splitlines():
        c = [x.strip() for x in line.strip().strip("|").split("|")]
        m = re.match(r"(\d{4}-\d\d-\d\d) (\d\d:\d\d)", c[1]) if len(c) >= 7 and re.match(r"^\d+$", c[0]) else None
        if not m:
            continue
        date, hhmm = dt.date.fromisoformat(m.group(1)), m.group(2)
        due = dt.datetime.combine(date, dt.time(*map(int, hhmm.split(":"))))
        links = {}
        for name, cell in (("Instagram", c[5]), ("YouTube", c[6])):
            url = re.search(r"https?://[^\s)|]+", cell)
            if url and not (cell.upper().startswith("SCHEDULED") and due > now):
                links[name] = url.group(0)
        st = c[4].lower()
        if len(links) == 2:
            state = "posted"
        elif links and due <= now:
            state = "partial"
        elif "needs-approval" in st:
            state = "waiting"
        elif st.startswith("approved"):
            state = "late" if due + dt.timedelta(minutes=45) < now else "ready"
        elif st.startswith("fixing"):
            state = "fixing"
        else:
            state = "missing"
        out.append({"part": int(c[0]), "date": date, "time": hhmm, "title": c[2], "critic": c[3], "links": links, "state": state})
    return out


def ct_social():
    parts = ct_parts()
    st_txt = {"scheduled": "scheduled", "halfsched": "one platform scheduled", "ready": "approved", "late": "not posted yet", "missing": "not made", "fixing": "being made", "waiting": "needs your OK", "partial": "to post"}
    plats = []
    for pid, name in (("instagram", "Instagram"), ("youtube", "YouTube")):
        done = [p for p in parts if name in p["links"]]
        up = [p for p in parts if name not in p["links"]]
        plats.append({"id": pid, "title": name, "handle": "@continuedtomorrow",
                      "kpis": [{"label": "Posted", "value": len(done)}, {"label": "To post", "value": len(up)}, {"label": "Parts", "value": len(parts)}],
                      "videos": [{"title": p["title"], "when": f"{dlabel(p['date'])}, {p['time']}", "link": p["links"][name], "note": ""} for p in reversed(done)],
                      "numbers": {"asOf": "", "rows": []}, "numbersNote": "Numbers appear after the 12:30 critics run.",
                      "upcoming": [{"id": f"Part {p['part']}", "when": f"{dlabel(p['date'])}, {p['time']}", "title": p["title"], "status": st_txt.get(p["state"], p["state"])} for p in up]})
    return {"id": "ct", "title": "Continued Tomorrow", "sub": "Animated stories · 1 part a day", "platforms": plats}


SOCIAL = [reeldash_social, daybyte_social, ct_social, kids_social]


# ---------- Next 7 days: is each slot's video made and approved? ----------
def slot_state(status, ig="", yt="", past=False):
    st = (status or "").lower()
    both = (ig + " " + yt).lower()
    if st.startswith("posted") and "to post" not in both and "still to post" not in st:
        return "posted"
    if "needs-approval" in st or "needs approval" in st:
        return "waiting"
    if st.startswith("approved"):
        return "late" if past else "ready"
    if any(w in st for w in ("critic", "fix", "draft", "improv", "render", "not made")):
        return "fixing"  # below 90 or not yet scored: not shown to the owner for approval
    if "waiting" in st:
        return "waiting"
    if "approved" in st:
        return "late" if past else "ready"
    return "waiting"



def posted_events(social):
    """Feed of posted videos, newest first: page, date, video number, platform, time."""
    ev = []
    for e in POSTS:
        ev.append({"at": f"{e['date'].isoformat()}T{e['time'] or '00:00'}:00", "page": "ReelDash", "platform": e["platform"],
                   "date": dlabel(e["date"]), "num": e["num"], "time": e["time"], "title": e["title"], "link": e["link"]})
    for d in sorted(glob.glob(os.path.join(TECH, "content/day*"))):
        n = int(re.sub(r"\D", "", os.path.basename(d)) or 0)
        text = read(os.path.join(d, "TEXT.md"))
        go = DAYBYTE_START + dt.timedelta(days=n)
        live = "## POSTED" in text or ("SCHEDULED" in text and go <= dt.date.today())
        if not live:
            continue
        titles = re.findall(r"YOUTUBE TITLE:\s*(.+)", text)
        for i, ttl in enumerate(titles[:2]):
            hhmm = db_times(go)[i]
            if go == dt.date.today() and dt.datetime.now().strftime("%H:%M") < hhmm:
                continue
            for plat in ("Instagram", "YouTube"):
                ev.append({"at": f"{go.isoformat()}T{hhmm}:00", "page": "DayByte", "platform": plat, "date": dlabel(go),
                           "num": i + 1, "time": hhmm, "title": ttl.strip(), "link": None})
    for e in kids_eps():
        if e["state"] == "posted":
            ev.append({"at": f"{e['date'].isoformat()}T{e['time']}:00", "page": "Mishti & Dadi", "platform": "YouTube",
                       "date": dlabel(e["date"]), "num": e["ep"], "time": e["time"], "title": e["vid"]["title"],
                       "link": f"https://youtube.com/watch?v={e['vid']['id']}"})
    for p in ct_parts():
        for plat, link in p["links"].items():
            ev.append({"at": f"{p['date'].isoformat()}T{p['time']}:00", "page": "Continued Tomorrow", "platform": plat, "date": dlabel(p["date"]),
                       "num": p["part"], "time": p["time"], "title": p["title"], "link": link})
    ev.sort(key=lambda e: e["at"], reverse=True)
    return ev[:40]


LEDGER = os.path.expanduser("~/Downloads/claude-skill/posting/ledger.tsv")


def ledger_last(with_note=False):
    """Latest ledger status per key (dup rows ignored); with_note gives (status, note)."""
    last = {}
    for line in read(LEDGER).splitlines():
        f = line.split("\t")
        if len(f) >= 3 and f[1] != "dup":
            last[f[2]] = (f[1], f[4] if len(f) > 4 else "") if with_note else f[1]
    return last


def apply_ledger(slot, prefix, vid, last):
    """Upgrade a slot to scheduled/posted from the posting ledger (both platforms)."""
    if not vid:
        return
    ig, yt = last.get(f"{prefix}:ig:{vid}", ""), last.get(f"{prefix}:yt:{vid}", "")
    slot["key"] = f"{prefix}:{{}}:{vid}"
    if slot.get("state") == "posted":
        return
    done = ("posted", "scheduled-done")
    ok = done + ("scheduled",)
    if ig in done and yt in done:
        slot["state"], slot["note"] = "posted", ""
    elif ig in ok and yt in ok:
        slot["state"], slot["note"] = "scheduled", ""
    elif ig in ok or yt in ok:
        slot["state"] = "halfsched"
        slot["note"] = ("Instagram" if yt in ok else "YouTube") + " not scheduled yet"


TRACKER = os.path.expanduser("~/Downloads/claude-skill/SCHEDULE.xlsx")


def write_tracker(plan):
    """One sheet, one row per video per platform, for the next 7 days. Built from the posting ledger + queues."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        return
    last = ledger_last(with_note=True)
    SLOT = {"waiting": "Needs your OK", "missing": "Not made", "ready": "Approved, NOT scheduled",
            "late": "Approved, NOT posted", "partial": "Approved, NOT scheduled", "halfsched": "Approved, NOT scheduled",
            "scheduled": "Approved, NOT scheduled", "posted": "Posted"}
    COLOR = {"Posted": "D9D9D9", "Scheduled": "C6EFCE", "Needs your OK": "FFEB9C", "Approved, NOT scheduled": "FFC7CE",
             "Approved, NOT posted": "FFC7CE", "Not made": "F4CCCC", "Made, check in YouTube Studio": "FFEB9C"}
    rows = []
    for e in plan:
        d = dt.date.fromisoformat(e["date"])
        for page, key, plats in (("ReelDash", "reeldash", ("Instagram", "YouTube")), ("DayByte", "daybyte", ("Instagram", "YouTube")),
                                 ("Continued Tomorrow", "ct", ("Instagram", "YouTube")), ("Mishti & Dadi", "kids", ("YouTube",))):
            for x in e.get(key, []):
                for pl in plats:
                    st, note, link = SLOT.get(x["state"], x["state"]), "", ""
                    if key == "kids":
                        st = {"ready": "Made, check in YouTube Studio", "scheduled": "Scheduled"}.get(x["state"], st)
                    elif x.get("key"):
                        ls, ln = last.get(x["key"].format("ig" if pl == "Instagram" else "yt"), ("", ""))
                        if ls in ("posted", "scheduled-done") or (ls == "scheduled" and x["state"] == "posted"):
                            st, link = "Posted", ln if ln.startswith("http") else ""
                        elif ls == "scheduled":
                            st, note = "Scheduled", ln
                        elif ls == "fail" and st.startswith("Approved"):
                            note = ln[:120]
                    title = x.get("title", "")
                    title = title.split(": ", 1)[1] if key == "reeldash" and ": " in title else title
                    rows.append([d, x["time"], page, pl, x.get("id", ""), title, st, link or note])
    rows.sort(key=lambda r: (r[0], r[1]))
    for r in rows:
        r[0] = r[0].strftime("%a %d %b")
    wb = Workbook(); ws = wb.active; ws.title = "Next 7 days"
    ws.append(["Schedule tracker, next 7 days. Updated " + dt.datetime.now().strftime("%d %b %H:%M") + " from the posting ledger. If you schedule something yourself, tell Claude so it is logged here."])
    ws.append([])
    ws.append(["Date", "Time", "Page", "Platform", "Video", "Title", "Status", "Link / note"])
    for c in ws[3]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append(r)
        fill = COLOR.get(r[6])
        if fill:
            ws.cell(ws.max_row, 7).fill = PatternFill("solid", fgColor=fill)
    for col, w in zip("ABCDEFGH", (12, 7, 19, 10, 11, 48, 26, 60)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A4"
    counts = {}
    for r in rows:
        counts[r[6]] = counts.get(r[6], 0) + 1
    ws2 = wb.create_sheet("Summary")
    ws2.append(["Status", "Count"])
    for k in ("Posted", "Scheduled", "Approved, NOT scheduled", "Approved, NOT posted", "Needs your OK", "Made, check in YouTube Studio", "Not made"):
        if counts.get(k):
            ws2.append([k, counts[k]])
            ws2.cell(ws2.max_row, 1).fill = PatternFill("solid", fgColor=COLOR.get(k, "FFFFFF"))
    ws2.column_dimensions["A"].width = 30
    tmp = TRACKER + ".tmp.xlsx"
    wb.save(tmp); os.replace(tmp, TRACKER)


def plan5():
    global KIDS_EPS
    KIDS_EPS = kids_eps()
    now = dt.datetime.now()
    days = [(now + dt.timedelta(days=i)).date() for i in range(21)]
    # ReelDash slots from QUEUE.md (10/14/18 from 22 Dec)
    queue_md = read(os.path.join(IG, "content/QUEUE.md"))
    rows = parse_queue(queue_md)
    # DayByte: day N goes out on 15 Dec + N (11:00/16:00 from 22 Dec)
    db_start = dt.date(2026, 12, 15)
    plan = read(os.path.join(TECH, "MONTH-01.txt"))
    planned, cur = {}, None
    for line in plan.splitlines():
        m = re.match(r"^Day (\d+)\s+A:\s*(.*)", line)
        if m:
            cur = int(m.group(1)); planned[cur] = [m.group(2).strip()]; continue
        m = re.match(r"^\s+B:\s*(.*)", line)
        if m and cur:
            planned[cur].append(m.group(1).strip())
    out = []
    for d in days:
        entry = {"date": d.isoformat(), "reeldash": [], "daybyte": []}
        for hhmm in rd_times(d):
            slot_dt = dt.datetime.combine(d, dt.time(int(hhmm[:2]), int(hhmm[3:])))
            match = sorted([r for r in rows if r.get("slot", "").startswith(f"{d.isoformat()} {hhmm}")],
                           key=lambda r: not r.get("status", "").lower().startswith("posted"))
            num = rd_times(d).index(hhmm) + 1
            done = {e["platform"] for e in POSTS if e["date"] == d and e["num"] == num}
            if match or done:
                r = match[0] if match else {"id": next((e["vid"] for e in POSTS if e["date"] == d and e["num"] == num), "")}
                st = "posted" if len(done) == 2 else "partial" if done else slot_state(r.get("status"), r.get("Instagram", ""), r.get("YouTube", ""), slot_dt < now)
                entry["reeldash"].append({"time": hhmm, "id": r["id"], "title": r.get("topic / format", "")[:70], "state": st,
                                          "note": ("only on " + next(iter(done))) if st == "partial" else ""})
            elif not (d >= HOLIDAY[0] and hhmm == "14:00"):  # two a day for good (owner, 28 Dec)
                entry["reeldash"].append({"time": hhmm, "id": "", "title": "", "state": "missing"})
        for r in rows:  # extra ReelDash slots (e.g. a 12:00 quote reel)
            sl = r.get("slot", "")
            if sl.startswith(d.isoformat()) and sl[11:16] not in rd_times(d) and re.match(r"\d\d:\d\d", sl[11:16]):
                past = dt.datetime.combine(d, dt.time(int(sl[11:13]), int(sl[14:16]))) < now
                entry["reeldash"].append({"time": sl[11:16], "id": r.get("id", ""), "title": r.get("topic / format", "")[:70],
                                          "state": slot_state(r.get("status"), r.get("Instagram", ""), r.get("YouTube", ""), past)})
        entry["reeldash"].sort(key=lambda x: x["time"])
        n = (d - db_start).days
        folder = os.path.join(TECH, "content", f"day{n:02d}")
        text = read(os.path.join(folder, "TEXT.md"))
        vids = glob.glob(os.path.join(TECH, "videos", "*", f"day{n:02d}", "*.mp4"))
        titles = re.findall(r"YOUTUBE TITLE:\s*(.+)", text) or planned.get(n, [])
        if "## POSTED" in text or ("SCHEDULED" in text and d < dt.date.today()):
            state = "posted"
        elif re.search(r"SCHEDULED", text):
            state = "ready"
        elif vids:  # owner, 23 Dec: only a 90+ video is shown for approval; below that it is still being improved
            state = "waiting"
        else:
            state = "missing"
        crit = (re.search(r"^Critic:(.*)", text, re.M) or [None, ""])[1]
        score = lambda i: int((re.search(r"\b%s:? (\d{2,3})\b" % "AB"[i], crit) or [0, 0])[1])
        for i, hhmm in enumerate(db_times(d)):
            if state in ("waiting", "fixing"):
                state = "waiting" if score(i) >= 90 else "fixing"
            gone = state == "ready" and dt.datetime.combine(d, dt.time(int(hhmm[:2]))) <= now  # scheduled on the platforms, time passed
            entry["daybyte"].append({"time": hhmm, "id": f"Day {n} {'AB'[i]}", "title": titles[i][:70] if i < len(titles) else titles[-1][:70] if titles else "", "state": "posted" if gone else state})
        entry["ct"] = [{"time": p["time"], "id": f"Part {p['part']}", "title": p["title"].split(": ", 1)[-1], "state": p["state"],
                        "note": ("only on " + next(iter(p["links"]))) if p["state"] == "partial" else ""} for p in ct_parts() if p["date"] == d]
        k = kids_ep_on(d)
        entry["kids"] = []
        if k:
            e = next((x for x in KIDS_EPS if x["ep"] == k), None)
            entry["kids"].append({"time": kids_time(d), "id": f"Ep {k}", "title": e["name"] if e else "",
                                  "state": e["state"] if e else ("late" if d < dt.date.today() else "missing")})
        last = ledger_last()
        for x in entry["reeldash"]:
            apply_ledger(x, "reeldash", x.get("id", ""), last)
        for x in entry["daybyte"]:
            m = re.match(r"Day (\d+) ([AB])", x["id"])
            if m:
                vid = f"day{int(m.group(1)):02d}-{m.group(2).lower()}"
                apply_ledger(x, "daybyte", vid, last)
                # "SCHEDULED" in TEXT.md is per day, not per video: a video with no ledger row is not approved.
                if x["state"] == "ready" and d >= dt.date(2026, 12, 28) and not (last.get(f"daybyte:ig:{vid}") or last.get(f"daybyte:yt:{vid}")):
                    x["state"] = "waiting" if score("AB".index(m.group(2))) >= 90 else "fixing"
        for x in entry["ct"]:
            m = re.match(r"Part (\d+)", x["id"])
            if m:
                apply_ledger(x, "ct", f"part{int(m.group(1)):02d}", last)
        out.append(entry)
    return out



def fixed_later(s, run):
    """A ReelDash run that got stuck is fixed if a post went out after it."""
    at = parse_iso(run["at"])
    if s.get("project") != "ReelDash" or not at:
        return False
    at = at.astimezone().replace(tzinfo=None)
    return any(dt.datetime.combine(e["date"], dt.time(*map(int, (e["time"] or "23:59").split(":")))) > at for e in POSTS)


def check_line(data):
    """One-line verdict for the 4-hourly check: what was due by now and what is missing."""
    now = dt.datetime.now(); miss = []
    today = next((e for e in data["plan5"] if e["date"] == now.date().isoformat()), None)
    if today:
        for page, key in (("ReelDash", "reeldash"), ("DayByte", "daybyte"), ("Continued Tomorrow", "ct"), ("Mishti & Dadi", "kids")):
            for x in today.get(key, []):
                due = dt.datetime.combine(now.date(), dt.time(*map(int, x["time"].split(":")))) + dt.timedelta(minutes=45)
                if due < now and x["state"] not in ("posted", "scheduled"):  # scheduled = the platform posts it itself
                    miss.append(f"{page} {x['time']} {('(' + x['note'] + ')') if x.get('note') else 'not posted'}")
    probs = [a for a in data["alerts"] if a["task"] != "Claude usage"]
    if not miss and not probs:
        return "All good: everything due today is posted, no stuck runs."
    return "Needs you: " + "; ".join(miss + [f"{a['task']}: {a['text']}"[:90] for a in probs])

def status_text(data):
    """Plain answer to "is all okay?": today per page, next 2 days, problems."""
    MARK = {"posted": "✓", "ready": "approved, NOT scheduled", "waiting": "needs your OK", "missing": "not made",
            "late": "NOT POSTED", "partial": "posted on one platform only", "scheduled": "scheduled ✓", "halfsched": "only one platform scheduled"}
    now = dt.datetime.now()
    pages = (("ReelDash", "reeldash"), ("DayByte", "daybyte"), ("Continued Tomorrow", "ct"), ("Mishti & Dadi", "kids"))
    out = []
    for i, e in enumerate(data["plan5"][:3]):
        d = dt.date.fromisoformat(e["date"])
        out.append(("Today, " if i == 0 else "") + dlabel(d))
        for name, key in pages:
            slots = e.get(key, [])
            if not slots:
                out.append(f"  {name}: no post this day"); continue
            if i == 0:
                parts = []
                for x in slots:
                    due = dt.datetime.combine(d, dt.time(*map(int, x["time"].split(":"))))
                    st = x["state"] if x["state"] in ("posted", "partial") or due < now else ("coming, " + MARK.get(x["state"], x["state"]))
                    parts.append(f"{x['time']} {MARK.get(st, st)}")
                out.append(f"  {name}: " + " · ".join(parts))
            else:
                states = [x["state"] for x in slots]
                if key == "kids" and states == ["ready"]:
                    out.append(f"  {name}: {slots[0]['id']} made; make sure it is scheduled on YouTube for 17:00")
                elif key == "kids" and states == ["scheduled"]:
                    out.append(f"  {name}: {slots[0]['id']} scheduled on YouTube")
                elif all(st == "scheduled" for st in states):
                    out.append(f"  {name}: " + ("scheduled on both platforms" if len(states) == 1 else ("both" if len(states) == 2 else f"all {len(states)}") + " scheduled on both platforms"))
                elif all(st == "ready" for st in states):
                    out.append(f"  {name}: " + ("approved, NOT scheduled yet" if len(states) == 1 else f"all {len(states)} approved, NOT scheduled yet"))
                else:
                    out.append(f"  {name}: " + " · ".join(f"{x['time']} {MARK.get(x['state'], x['state'])}" for x in slots))
    probs = [a for a in data["alerts"] if a["task"] != "Claude usage"]
    use = [a["text"] for a in data["alerts"] if a["task"] == "Claude usage"]
    out.append("Problems: " + ("; ".join(f"{a['task']}: {a['text']}"[:100] for a in probs) if probs else "none"))
    if use:
        out.append("Usage: " + "; ".join(use))
    return "\n".join(out)

# ---------- alerts ----------
def alerts(scheds, usage):
    out = []
    for s in scheds:
        if not s["enabled"]:
            continue
        last = s["runs"][0] if s["runs"] else None
        if last and last["status"] in ("blocked", "failed", "needs_input", "stopped") and not fixed_later(s, last):
            out.append({"level": "bad" if last["status"] == "failed" else "warn", "task": s["title"],
                        "text": last["needs"] or last["detail"] or last["summary"] or last["status"], "at": last["at"]})
        for m in s["missed"]:
            out.append({"level": "warn", "task": s["title"], "text": "Missed run (Mac asleep or app closed?)", "at": m})
    for x in post_issues():
        out.append({"level": "bad", "task": f'{x.get("page", "")} {x.get("date", "")} {x.get("time", "")}',
                    "text": x.get("text") or "Scheduled but not found on " + x.get("platform", "the platform"), "at": x.get("found") or dt.datetime.now().astimezone().isoformat()})
    if usage:
        for w in usage.get("windows", []):
            v = w.get("used") or 0
            if v >= 80:
                out.append({"level": "bad" if v >= 95 else "warn", "task": "Claude usage", "text": f"{w['label']} at {v}%", "at": usage["at"]})
    return out


AWAY_FILE = os.path.join(os.path.dirname(ROOT), "AWAY.json")  # days the Mac is off, set by the owner


def away_load():
    try:
        a = json.load(open(AWAY_FILE))
        return {"ranges": [list(r) for r in a.get("ranges", [])], "at": a.get("at", ""), "source": a.get("source", "")}
    except (OSError, ValueError):
        return {"ranges": [], "at": "", "source": ""}


INBOX_FILE = os.path.join(os.path.dirname(ROOT), "RELAY-INBOX.json")  # owner's messages from the phone
NOTE_FILE = os.path.join(os.path.dirname(ROOT), "RELAY-NOTE.md")      # Relay's short note to the owner


def inbox_load():
    try:
        return json.load(open(INBOX_FILE))
    except (OSError, ValueError):
        return []


def relay_note():
    if not os.path.exists(NOTE_FILE):
        return {"md": "", "at": ""}
    return {"md": read(NOTE_FILE)[:1500], "at": dt.datetime.fromtimestamp(os.path.getmtime(NOTE_FILE)).astimezone().isoformat()}


ISSUES_FILE = os.path.join(os.path.dirname(ROOT), "POST-ISSUES.json")  # written by the daily check


def post_issues():
    """Scheduled videos the daily check could not find on the platform. Entries older than 3 days are ignored."""
    try:
        lim = (dt.date.today() - dt.timedelta(days=3)).isoformat()
        return [x for x in json.load(open(ISSUES_FILE)) if x.get("date", "") >= lim]
    except (OSError, ValueError):
        return []


def plan_days():
    """At least 7 days; longer while later days have videos, or cover days the Mac is off (plus 3)."""
    p, keep, ranges = plan5(), 7, away_load()["ranges"]
    now, bad = dt.datetime.now(), {(x.get("page"), x.get("date"), x.get("time")): x for x in post_issues()}
    names = {"reeldash": "ReelDash", "daybyte": "DayByte", "ct": "Continued Tomorrow", "kids": "Mishti & Dadi"}
    for e in p:  # a scheduled video whose time has passed was posted by the platform itself,
        for k, nm in names.items():  # unless the daily check found it missing (POST-ISSUES.json)
            for s in e.get(k) or []:
                if (nm, e["date"], s["time"]) in bad:
                    s["state"], s["note"] = "late", bad[(nm, e["date"], s["time"])].get("text", "")[:80]
                elif s["state"] == "scheduled" and dt.datetime.fromisoformat(f'{e["date"]}T{s["time"]}:00') <= now:
                    s["state"] = "posted"
    for i, e in enumerate(p):
        e["away"] = any(a <= e["date"] <= b for a, b in ranges)
        if e["away"]:
            keep = max(keep, min(len(p), i + 4))
        if any(s["state"] != "missing" for k in ("reeldash", "daybyte", "ct", "kids") for s in e.get(k) or []):
            keep = max(keep, i + 1)
    return p[:keep]


def decrypt(e, passphrase):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
    d = base64.b64decode
    if e.get("kdf") != "PBKDF2-SHA256" or not 100_000 <= int(e["iter"]) <= 2_000_000:
        raise ValueError("bad envelope")
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=d(e["salt"]), iterations=int(e["iter"])).derive(passphrase.encode())
    return json.loads(AESGCM(key).decrypt(d(e["iv"]), d(e["ct"]), None))


def sync_away():
    """Phone -> Mac. The phone files a note on the pulse repo, encrypted with the Pulse passphrase.
    Only a note that decrypts with that passphrase and is newer than what we hold is accepted."""
    os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + os.environ.get("PATH", "")
    r = subprocess.run(["gh", "api", f"repos/{GH_USER}/pulse/issues?state=open&per_page=30"], capture_output=True, text=True, timeout=25)
    if r.returncode != 0:
        return "notes: could not read"
    secret, cur, got = read(os.path.join(ROOT, ".secret")).strip(), away_load(), 0
    iso = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    for it in json.loads(r.stdout):
        if it.get("title") != "pulse-note" or "pull_request" in it:
            continue
        m = re.search(r"[A-Za-z0-9+/=]{120,}", it.get("body") or "")
        try:
            obj = decrypt(json.loads(base64.b64decode(m.group(0))), secret)
        except Exception:
            continue  # not ours: leave it alone
        ranges = [[a, b] for a, b in obj.get("ranges", []) if iso.match(a) and iso.match(b) and a <= b][:12]
        if obj.get("type") == "msg" and str(obj.get("text", "")).strip():
            box = inbox_load()
            if str(obj.get("at", "")) not in {m["at"] for m in box}:
                box.append({"at": str(obj.get("at", "")), "text": str(obj["text"]).strip()[:600], "seen": False})
                json.dump(box[-40:], open(INBOX_FILE, "w"), ensure_ascii=False, indent=1)
                got += 1
        if obj.get("type") == "away" and str(obj.get("at", "")) > cur["at"]:
            cur = {"ranges": sorted(ranges), "at": str(obj["at"]), "source": "phone"}
            json.dump(cur, open(AWAY_FILE, "w"), indent=1)
            got += 1
        tok = subprocess.run(["gh", "auth", "token", "--user", GH_USER], capture_output=True, text=True).stdout.strip()
        if tok:
            subprocess.run(["gh", "api", "-X", "PATCH", f"repos/{GH_USER}/pulse/issues/{it['number']}", "-f", "state=closed"],
                           capture_output=True, text=True, timeout=25, env={**os.environ, "GH_TOKEN": tok})
    return f"notes: {got} new"


def coverage(plan):
    """Per page: how many days from today are fully scheduled, and the first gap."""
    out = []
    for key, name in (("reeldash", "ReelDash"), ("daybyte", "DayByte"), ("ct", "Continued Tomorrow"), ("kids", "Mishti & Dadi")):
        days, gap, last = 0, "", ""
        for e in plan:
            slots = e.get(key) or []
            bad = [s for s in slots if s["state"] not in ("scheduled", "posted")]
            if slots and not bad:
                last = e["date"]
            if bad and not gap:
                gap = f'{e["date"]} {bad[0]["time"]}'.strip()
            if key == "ct" and not slots and last and not gap and e["date"] > last:
                gap = e["date"] + " no story yet"
            if not gap:
                days += 1
        out.append({"page": name, "days": days, "of": len(plan), "until": last, "gap": gap})
    return out


def collect_critics():
    """Daily critic summary written by the 12:30 critics task (reeldash/reviews/CRITIC-SUMMARY.md)."""
    p = os.path.join(IG, "reviews/CRITIC-SUMMARY.md")
    if not os.path.exists(p):
        return {"md": "", "asOf": ""}
    text, cards, head = read(p), [], None
    for line in text.splitlines():  # the first table in the file is the scorecard
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if head is None:
                head = cells
            elif not set("".join(cells)) <= set("-: "):
                cards.append({"name": cells[0], "verdict": cells[-1], "points": [[h, c] for h, c in zip(head[1:-1], cells[1:-1]) if c and c != "-"]})
        elif head:
            break
    return {"md": text, "cards": cards, "asOf": dt.datetime.fromtimestamp(os.path.getmtime(p)).strftime("%a %d %b, %H:%M")}


def build():
    scheds = collect_schedulers()
    usage = collect_usage()
    tabs = []
    for fn in TABS:
        try:
            tabs.append(fn())
        except Exception as e:  # one broken tab must not kill the rest
            tabs.append({"id": fn.__name__, "title": fn.__name__, "kpis": [], "sections": [{"title": "Error", "kind": "md", "body": f"Collector error: {e}"}]})
    social = []
    for fn in SOCIAL:
        try:
            social.append(fn())
        except Exception as e:
            social.append({"id": fn.__name__, "title": fn.__name__, "platforms": [], "error": str(e)})
    d = {"generatedAt": dt.datetime.now().astimezone().isoformat(), "host": os.uname().nodename, "social": social, "plan5": (lambda p: (write_tracker(p), p)[1])(plan_days()), "calendar": calendar7(scheds), "daybyteStart": DAYBYTE_START.isoformat(), "check": "", "posted": posted_events(social),
            "usage": usage, "schedulers": scheds, "alerts": alerts(scheds, usage), "tabs": tabs, "critics": collect_critics()}
    d["coverage"] = coverage(d["plan5"])
    d["away"] = away_load()
    d["note"] = relay_note()
    d["inbox"] = inbox_load()[-5:]
    return d


# ---------- encrypt + push ----------
KDF_ITER = 600_000  # OWASP 2023 minimum for PBKDF2-SHA256
ALLOWED = {"data.enc.json"}  # the only file the collector may ever commit


def enc_ok(path):
    """True only if the file is the encrypted envelope and nothing readable."""
    try:
        e = json.load(open(path))
    except (OSError, ValueError):
        return False
    return set(e) == {"v", "kdf", "iter", "salt", "iv", "ct"} and len(base64.b64decode(e["ct"])) > 16


def encrypt(obj, passphrase):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=KDF_ITER).derive(passphrase.encode())
    ct = AESGCM(key).encrypt(iv, json.dumps(obj, ensure_ascii=False).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iter": KDF_ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)}


def git(*args, check=True):
    return subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True, check=check)


def push():
    helper = f"!f() {{ echo username={GH_USER}; echo password=$(gh auth token --user {GH_USER}); }}; f"
    env_path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    os.environ["PATH"] = env_path + ":" + os.environ.get("PATH", "")
    if not enc_ok(os.path.join(ROOT, "data.enc.json")):
        return "blocked: data.enc.json is not encrypted, nothing pushed"
    git("add", "data.enc.json")
    staged = set(git("diff", "--cached", "--name-only").stdout.split())
    if not staged:
        return "no change"
    if staged - ALLOWED:
        git("reset", "-q")
        return "blocked: other files were staged (" + ", ".join(sorted(staged - ALLOWED)) + "), nothing pushed"
    git("commit", "-q", "-m", "data: refresh")
    r = subprocess.run(["git", "-C", ROOT, "-c", "credential.helper=", "-c", f"credential.helper={helper}", "push", "-q", "origin", "main"],
                       capture_output=True, text=True)
    return "pushed" if r.returncode == 0 else "push failed: " + r.stderr.strip()[-300:]


def main():
    import fcntl  # one run at a time (several sessions may finish together)
    lock = open(os.path.join(ROOT, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another run in progress"); return
    try:
        sync_away()
    except Exception as e:
        print("away sync skipped:", str(e)[:80])
    data = build()
    data["check"] = check_line(data)
    plain = os.path.join(ROOT, "data.json")
    # only republish when something other than the timestamp changed, or hourly
    old = {}
    try:
        old = json.load(open(plain))
    except (OSError, ValueError):
        pass
    strip = lambda d: {k: v for k, v in d.items() if k != "generatedAt"}
    changed = strip(old) != strip(data)
    stale = True
    if old.get("generatedAt"):
        stale = (dt.datetime.now().astimezone() - parse_iso(old["generatedAt"])).total_seconds() > 3500
    if not (changed or stale or "--force" in sys.argv):
        print("unchanged"); return
    json.dump(data, open(plain, "w"), ensure_ascii=False, indent=1)
    secret = read(os.path.join(ROOT, ".secret")).strip()
    if len(secret) < 20:
        sys.exit("missing or weak .secret passphrase file; nothing written")
    json.dump(encrypt(data, secret), open(os.path.join(ROOT, "data.enc.json"), "w"))
    print("built", "changed" if changed else "heartbeat")
    if "--push" in sys.argv:
        print(push())
    if "--check" in sys.argv:
        print(data["check"])
    if "--status" in sys.argv:
        print(status_text(data))


if __name__ == "__main__":
    main()
