#!/usr/bin/env python3
"""One-call coaching briefs: fetch what a workflow needs, do the arithmetic, print it compactly.

    coach.py ride [latest|TYPE|ID|URL] [--rpe N] [--fit FILE --ftp W --weight KG]
    coach.py today
    coach.py week [--start YYYY-MM-DD]
    coach.py save-ride [latest|ID|URL] --text FILE|- --score 1-5 --takeaway TEXT [--rpe N]
    coach.py save-week [--start YYYY-MM-DD] --text FILE|-
    coach.py zwo [FILE|-] [--out DIR] [--ftp W]      (steps or JSON, see parse_steps)

Read-only except: save-* (vault note + this ride's plan row), zwo (.zwo files), and week,
which reconciles plans/prediction_ledger.jsonl. Rule thresholds mirror references/
adaptation_rules.md and weekly_adaptation.md: change both together.
"""
import argparse
import contextlib
import glob
import io
import json
import math
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from batch_generate_zwo import batch_generate
from intervals_icu_api import (
    STRAVA_BLOCKED, IntervalsIcuClient, _is_cycling, analyze, detect_indoor, extract_id, fmt_time,
    is_blocked, load_env, readiness_check, wellness_summary,
)
from intervals_icu.activity import _build_lap_list
from intervals_icu.cli import _resolve_profile_ftp
from pmc_calculator import extract_peak_powers
from prediction_tracker import DEFAULT_LEDGER_PATH, run_reconcile
from rpe_trend import collect_reviews, summarize
from sparkline import render_sparkline
from zwo_lint import format_report, lint_file

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAN_PATH = os.path.join(ROOT, "plans", "active_plan.md")
VAULT_FOLDER = "🚴🏼cycling-fitness-coach"
FIELDS = ("id,name,type,trainer,start_date_local,moving_time,icu_training_load,icu_intensity,"
          "icu_weighted_avg_watts,average_heartrate,icu_efficiency_factor,icu_zone_times,"
          "interval_summary,icu_rpe,decoupling,_note")

# (type, name pattern, session IF range, first contaminating zone, intensity rank). First match wins.
TYPES = (
    ("ftp-test", r"ftp.?test|ramp test", (0.95, 1.05), None, 5),
    ("over-under", r"over.?under|\bo/u\b", (0.85, 0.92), None, 4),
    ("vo2max", r"vo2|30/15|30/30", (0.85, 0.92), None, 5),
    ("threshold", r"threshold|\bthr\b", (0.88, 0.95), None, 4),
    ("sweet-spot", r"sweet.?spot|\bss\b", (0.82, 0.88), 5, 3),
    ("recovery", r"recovery|easy spin|\bz1\b", (0.50, 0.60), 3, 1),
    ("endurance", r"endurance|\bz2\b", (0.65, 0.75), 4, 2),
)
INTERVAL_TYPES = ("ftp-test", "over-under", "vo2max", "threshold", "sweet-spot")
CASCADE = {
    ("yellow", "over"): ("keep intensity, cut duration 15-20% (or swap with the next day if that moves intensity later)", "no change"),
    ("yellow", "under"): ("hold as planned, add a readiness check", "no change"),
    ("red", "over"): ("demote to Z1-Z2 endurance or REST", "cut duration 15-20%"),
    ("red", "under"): ("hold as planned, add a readiness check, flag FTP set too high if it repeats", "no change"),
}
MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}
WEEKDAYS = "Mon Tue Wed Thu Fri Sat Sun".split()


# --- plan -------------------------------------------------------------------

def session_type(name):
    return next((t[0] for t in TYPES if re.search(t[1], name or "", re.I)), None)


def _iso(s):
    try:
        return date.fromisoformat((s or "").strip()[:10])
    except ValueError:
        return None


def _num(s):
    m = re.search(r"\d+(?:\.\d+)?", s or "")
    return float(m.group()) if m else None


def _row_date(day, week_start, anchor):
    m = re.search(r"(\d{1,2}) (%s)|(%s) (\d{1,2})" % (("|".join(MONTHS),) * 2), day)
    if m:
        dd, mm = int(m[1] or m[4]), MONTHS[m[2] or m[3]]
        return min((date(y, mm, dd) for y in range(anchor.year - 1, anchor.year + 2)
                    if not (mm == 2 and dd == 29 and y % 4)), key=lambda d: abs(d - anchor))
    wd = next((i for i, w in enumerate(WEEKDAYS) if day.strip().startswith(w)), None)
    return week_start + timedelta(days=wd) if week_start and wd is not None else None


def load_plan(path=None, today=None):
    """Parse plans/active_plan.md (references/plan_state_schema.md). None when there is no plan."""
    path = path or PLAN_PATH
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        text = f.read()
    fields = {}
    for k, v in re.findall(r"^\|([^|\n]+)\|([^|\n]*)\|[ \t]*$", text, re.M):
        fields.setdefault(k.strip(), v.strip())
    start, week = _iso(fields.get("Start Date")), int(_num(fields.get("Current Week")) or 1)
    plan = {"path": path, "text": text, "fields": fields, "start": start, "week": week,
            "end": _iso(fields.get("End Date")), "ftp": _num(fields.get("FTP")),
            "tested": _iso(fields.get("FTP Last Tested")), "rows": [], "targets": {}, "peaks": {}}
    for title, body in re.findall(r"^## (.+)\n((?:(?!^## ).*\n?)*)", text, re.M):
        rows = [[c.strip() for c in ln.strip().strip("|").split("|")]
                for ln in body.splitlines() if ln.startswith("|")]
        lines = [ln for ln in body.splitlines() if ln.startswith("|")]
        if m := re.match(r"(?:Current Week|Week (\d+)) Schedule", title):
            n = int(m[1]) if m[1] else week
            ws = start - timedelta(days=start.weekday()) + timedelta(weeks=n - 1) if start else None
            for line, c in list(zip(lines, rows))[2:]:
                if len(c) < 7:
                    continue
                kind, pcts = session_type(c[1]), re.findall(r"@\s*(\d+)(?:\s*-\s*(\d+))?\s*%", c[3])
                # A VO2max row can also hold sweet spot reps: its target is the one at or above FTP
                pct = next((p for p in pcts if kind == "vo2max" and int(p[0]) >= 100), pcts[0] if pcts else None)
                mins = re.search(r"(?:(\d+)\s*-\s*)?(\d+)\s*min", c[2])
                plan["rows"].append({
                    "line": line, "week": n, "day": c[0], "session": c[1], "interval": c[3],
                    "date": _row_date(c[0], ws, start or today or date.today()),
                    "minutes": (int(mins[1] or mins[2]) + int(mins[2])) / 2 if mins else None,
                    "pct": (int(pct[0]), int(pct[1] or pct[0])) if pct else None,
                    "tss": _num(c[4]), "zwo": c[5], "status": c[6], "keystone": "KEYSTONE" in c[1] + c[3],
                    "type": kind, "rest": bool(re.match(r"(rest|off)\b", c[1], re.I))})
        elif title.startswith("Block Structure"):
            plan["targets"] = {int(c[0]): (c[1], _num(c[3])) for c in rows[2:] if c[0].isdigit() and len(c) > 3}
        elif title.startswith("Peak Power Trends"):
            plan["peaks"] = {c[0]: [_num(v) for v in c[1:]] for c in rows[2:]}
    plan["rows"].sort(key=lambda r: r["date"] or date.max)
    return plan


# --- vault ------------------------------------------------------------------

def vault_dir():
    """The cycling folder: CYCLING_VAULT_PATH, else the one vault Obsidian knows that has it."""
    if env := os.environ.get("CYCLING_VAULT_PATH"):
        return os.path.expanduser(env).rstrip("/")
    try:
        with open(os.path.expanduser("~/Library/Application Support/obsidian/obsidian.json"), encoding="utf-8") as f:
            roots = [v["path"] for v in json.load(f)["vaults"].values()]
    except (OSError, ValueError, KeyError):
        return None
    found = [p for r in roots for depth in ("", "*/", "*/*/")
             for p in glob.glob(os.path.join(glob.escape(r), depth + VAULT_FOLDER))]
    return found[0] if len(found) == 1 else None


def reviews_of(quiet=True):
    """Scored workout reviews from the vault. The week brief reports unreadable notes, others stay quiet."""
    base = vault_dir()
    if not base:
        return []
    with contextlib.redirect_stderr(io.StringIO()) if quiet else contextlib.nullcontext():
        return collect_reviews(os.path.join(base, "workout-reviews"))[0]


def existing_review(day, name, activity_id):
    """Path of a review already written for this ride under any naming, or None."""
    folder = os.path.join(vault_dir() or "", "workout-reviews")
    if not os.path.isdir(folder):
        return None
    base = clean_name(name).lower()
    for f in sorted(os.listdir(folder)):
        if f.startswith(str(day)) and f.endswith(".md"):
            with open(os.path.join(folder, f), encoding="utf-8") as fh:
                if base in f.lower() or (activity_id and str(activity_id) in fh.read()):
                    return os.path.join(folder, f)
    return None


def last_advice(day):
    """What the latest review in the 2 weeks before this ride told the athlete to do next, or None."""
    notes = [p for p in sorted(glob.glob(os.path.join(glob.escape(vault_dir() or ""), "workout-reviews", "2*.md")))
             if (d := _iso(os.path.basename(p))) and day - timedelta(days=14) <= d < day]
    if not notes:
        return None
    with open(notes[-1], encoding="utf-8") as f:
        m = re.search(r"next session\W*(.+?)(?=\n#|\Z)", f.read(), re.I | re.S)
    return m and f"Advice in the review of {os.path.basename(notes[-1])[:10]}: {' '.join(m[1].replace('**', '').split())[:450]}"


def write_note(folder, name, content, force):
    base = vault_dir()
    if not base or not os.path.isdir(base):
        raise RuntimeError("Vault folder not found. Ask the athlete for it, then set CYCLING_VAULT_PATH.")
    path = os.path.join(base, folder, name)
    if os.path.exists(path) and not force:
        raise RuntimeError(f"Note already exists, not overwritten: {path} (use --force to replace it)")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    root = base
    while root != os.path.dirname(root) and not os.path.isdir(os.path.join(root, ".obsidian")):
        root = os.path.dirname(root)
    print(f"Saved note: {path}")
    if root != os.path.dirname(root):
        print(f'Open: obsidian open path="{os.path.relpath(path, root)}"')


def frontmatter(pairs, tags):
    lines = [f"{k}: {'null' if v is None else v}" for k, v in pairs]
    return "\n".join(["---", *lines, "tags:", *[f"  - {t}" for t in tags], "---", ""])


# --- shared pieces ----------------------------------------------------------

def make_client():
    load_env()
    aid, key = os.environ.get("INTERVALS_ICU_ATHLETE_ID"), os.environ.get("INTERVALS_ICU_API_KEY")
    if not aid or not key:
        raise RuntimeError("Set INTERVALS_ICU_ATHLETE_ID and INTERVALS_ICU_API_KEY in .env (references/setup.md)")
    return IntervalsIcuClient(aid, key)


def list_rides(client, oldest, newest):
    acts = client.list_activities(str(oldest), f"{newest}T23:59:59", fields=FIELDS)
    return [a for a in acts if is_blocked(a) or _is_cycling(a)]


def _day(a):
    return _iso(a.get("start_date_local"))


def eftp_of(records):
    for w in reversed(records):
        for s in w.get("sportInfo") or []:
            if s.get("type") == "Ride" and s.get("eftp"):
                return s["eftp"]
    return None


def ftp_line(plan, ftp, eftp, today, source="intervals.icu"):
    out = [f"FTP {ftp:.0f}W ({source})" if ftp else "FTP not set in intervals.icu"]
    if plan and plan["ftp"]:
        out.append(f"plan {plan['ftp']:.0f}W" + (" DIFFERS" if ftp and plan["ftp"] != ftp else ""))
        if plan["tested"]:
            age = (today - plan["tested"]).days
            out.append(f"tested {plan['tested']} " + (f"({age // 7} week{'s' * (age // 7 != 1)} before)" if age >= 0 else "(after this date)") +
                       (" STALE >8 weeks: call power targets provisional, propose a field test" if age > 56 else ""))
    if eftp:
        out.append(f"eFTP {eftp:.0f}W" + (f" ({(eftp / ftp - 1) * 100:+.0f}% vs set)" if ftp else ""))
    return " | ".join(out)


def plan_line(plan, day):
    if not plan:
        return "No plans/active_plan.md: skip plan steps, offer Create Plan."
    name = f"{plan['fields'].get('Plan Type', 'Plan')}, week {plan['week']}/{plan['fields'].get('Total Weeks', '?')} ({plan['fields'].get('Current Phase', '?')})"
    if not plan["start"] or not plan["end"]:
        return f"{name}: no valid start/end date, so plan state is not usable. Offer to archive it and start a new plan."
    if not plan["start"] <= day <= plan["end"]:
        return f"{name} ran {plan['start']} to {plan['end']} and does not cover {day}. Treat as no active plan, offer to archive it."
    return name + (f". Goal: {plan['fields']['Goal']}" if plan["fields"].get("Goal") else "")


def fuel_cue(minutes, kind):
    """Matching row of the Quick-Reference table in references/fueling.md (its single source)."""
    with open(os.path.join(ROOT, "references", "fueling.md"), encoding="utf-8") as f:
        cues = re.findall(r"^\| .*\| `Fuel: (.+?)` \|", f.read(), re.M)
    hard = kind in INTERVAL_TYPES
    i = 0 if minutes < 45 else (2 if hard else 1) if minutes <= 60 else 3 if minutes <= 90 else 4 if minutes <= 120 else 5
    return cues[i]


def score_guide(measured=True):
    """Execution Score table of references/workout_analysis.md (its single source) on one line. Without power: its last column and the RPE table."""
    with open(os.path.join(ROOT, "references", "workout_analysis.md"), encoding="utf-8") as f:
        text = f.read()
    guide = " · ".join(f"{n} = {power if measured else effort}" for n, power, effort in re.findall(r"^\| ([1-5]) \| (.+?) \| (.+?) \|$", text, re.M))
    if measured:
        return guide
    rpe = re.findall(r"^\| ([\d-]+) \| .+? \| (.+?) \|$", text.partition("\n## Session RPE")[2], re.M)
    return guide + ". RPE by session: " + " · ".join(f"{n} = {session}" for n, session in rpe)


def n0(x, digits=0):
    return f"{x:.{digits}f}" if x else "-"


def table(head, rows):
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head),
                      *["| " + " | ".join("-" if c is None else str(c) for c in r) + " |" for r in rows]])


# --- ride -------------------------------------------------------------------

def main_set(laps, kind=None, ftp=None):
    """Work reps: laps above 75% of the hardest lap and at least half as long as the longest of those.
    VO2max session: only laps at or above FTP when there are two or more, so sweet spot reps in a mixed session do not count."""
    work = [l for l in laps if (l.get("average_watts") or 0) > 0 and l["moving_time"] >= 20 and l.get("type") != "RECOVERY"]
    if len(work) < 2:
        return []
    top = max(l["average_watts"] for l in work)
    hard = [l for l in work if l["average_watts"] >= 0.75 * top]
    above = [l for l in hard if kind == "vo2max" and ftp and l["average_watts"] >= ftp]
    hard = above if len(above) > 1 else hard
    longest = max(l["moving_time"] for l in hard)
    reps = [l for l in hard if l["moving_time"] >= 0.5 * longest]
    return reps if len(reps) > 1 else []


def main_set_text(reps, pct, ftp):
    """One line: rep powers, fade, HR change, and distance to the prescribed %FTP range."""
    w, hr = [l["average_watts"] for l in reps], [l["average_heartrate"] or 0 for l in reps]
    out = (f"{len(w)} reps, {'/'.join(f'{x:.0f}' for x in w)}W" + (f" ({sum(w) / len(w) / ftp * 100:.0f}% FTP)" if ftp else "") + ", "
           f"fade {(w[0] - w[-1]) / w[0] * 100:.1f}%, HR {n0(hr[0])} to {n0(hr[-1])}")
    if pct and ftp:
        off = off_target(w, pct, ftp)
        out += (f". Target {pct[0]}-{pct[1]}% = {pct[0] / 100 * ftp:.0f}-{pct[1] / 100 * ftp:.0f}W: "
                + ", ".join("on target" if not o else f"{o:+.1f}%" for o in off) + f". Within 3%: {sum(abs(o) <= 3 for o in off)}/{len(off)}")
    return out


def off_target(watts, pct, ftp):
    lo, hi = pct[0] / 100 * ftp, pct[1] / 100 * ftp
    return [0 if lo <= x <= hi else (x / lo - 1 if x < lo else x / hi - 1) * 100 for x in watts]


def best_drift(kind, reps, metrics):
    """(percent, how measured). Matched work reps beat the trimmed ride, which beats the whole ride."""
    if kind in INTERVAL_TYPES and reps and min(l["moving_time"] for l in reps) >= 240:
        a, b = reps[0], reps[-1]
        if a["average_heartrate"] and b["average_heartrate"] and abs(b["average_watts"] / a["average_watts"] - 1) <= 0.1:
            e1, e2 = a["average_watts"] / a["average_heartrate"], b["average_watts"] / b["average_heartrate"]
            return round((e1 - e2) / e1 * 100, 1), "first vs last work rep"
    if (metrics.get("variability_index") or 0) > 1.3:
        return None, "stop-start ride"
    if metrics.get("steady_drift") is not None:
        return metrics["steady_drift"], "without warm-up and cool-down"
    return metrics.get("cardiac_drift"), "whole ride, warm-up included"


def _sev(x, green, yellow):
    return "green" if x <= green else "yellow" if x <= yellow else "red"


def score_signals(kind, tss, if_, zones, drift, target_tss=None, minutes=None):
    """The 4 signals of adaptation_rules.md section 2 as (signal, target, actual, severity, over|under)."""
    out = []
    spec = next((t for t in TYPES if t[0] == kind), None)
    if target_tss and tss is not None:
        dev = (tss / target_tss - 1) * 100
        out.append(("TSS", f"{target_tss:.0f}", f"{tss:.0f} ({dev:+.0f}%)", _sev(abs(dev), 15, 30), "over" if dev > 0 else "under"))
    if target_tss and minutes:
        lo = hi = round(math.sqrt(target_tss / (minutes / 60 * 100)), 3)  # TSS = hours x IF^2 x 100
    else:
        lo, hi = spec[2] if spec else (None, None)
    if lo and if_:
        gap = round(max(if_ - hi, 0) or min(if_ - lo, 0), 3)
        out.append(("IF", f"{lo:.2f}" if lo == hi else f"{lo}-{hi}", f"{if_:.2f} (gap {gap:+.2f})", _sev(abs(gap), 0.05, 0.10), "over" if gap > 0 else "under"))
    if spec and spec[3] and zones:
        z = {int(k[1]): v for k, v in zones.items() if k[1:2].isdigit()}
        dirty = sum(v for k, v in z.items() if k >= spec[3])
        sev, way = "green" if dirty < 5 else "yellow" if dirty < 10 else "red", "over"
        want, got = f"Z{spec[3]}+ <5%", f"Z{spec[3]}+ {dirty:.0f}%"
        if kind == "endurance":
            want, got = "Z2 >=60%, " + want, f"Z2 {z.get(2, 0):.0f}%, " + got
            prim = "green" if z.get(2, 0) >= 60 else "yellow" if z.get(2, 0) >= 40 else "red"
            if SEV[prim] > SEV[sev]:
                sev, way = prim, "under" if z.get(1, 0) > sum(v for k, v in z.items() if k > 2) else "over"
        out.append(("Zone mix", want, got, sev, way))
    if drift is not None:
        out.append(("Drift", "<5%", f"{drift:.1f}%", "green" if drift < 5 else "yellow" if drift <= 8 else "red", "over"))
    return out


SEV = {"green": 0, "yellow": 1, "red": 2}


def overall(signals):
    if not signals:
        return None, None
    worst = max((s[3] for s in signals), key=SEV.get)
    return worst, "over" if any(s[3] == worst and s[4] == "over" for s in signals) else "under"


def day_intent_severity(row, tss, if_, zones, z4_min):
    """adaptation_rules.md section 5: absolute load of an unplanned ride against the day's intent."""
    z = {int(k[1]): v for k, v in (zones or {}).items() if k[1:2].isdigit()}
    z4, z5 = sum(v for k, v in z.items() if k >= 4), sum(v for k, v in z.items() if k >= 5)
    tss, if_ = tss or 0, if_ or 0
    if row is None or row["rest"]:
        return "red" if tss > 50 or z4_min > 5 else "yellow"
    if row["type"] == "recovery":
        return "red" if tss > 60 or if_ > 0.75 else "yellow" if tss > 40 or if_ > 0.65 else "green"
    return ("red" if tss > 100 or z4 > 20 or z5 > 10 else "yellow" if tss > 80 or z4 > 10 or z5 > 5 else "green")


def rpe_check(rpe, if_):
    if not rpe or not if_:
        return None
    if rpe >= 9 and 0.75 <= if_ <= 0.85:
        return "OVERCOOKING: possible illness, deep fatigue or dehydration. Recommend 2-3 easy days before the next hard session."
    if rpe >= 7 and if_ < 0.75:
        return "FATIGUE SIGNAL: harder than the data says. Ask about sleep, stress and recovery, consider an extra rest day."
    if rpe <= 5 and if_ > 0.85:
        return "FTP MAY BE SET TOO LOW: flag a retest, do not change FTP from this."
    return "no RPE:power mismatch"


def cascade_text(plan, day, worst, way):
    nxt = [r for r in plan["rows"] if r["date"] and r["date"] > day and not r["rest"] and r["status"] == "pending"][:2]
    out = []
    if not nxt:
        return ["No later pending session in the plan, so there is nothing to cascade to."]
    acts = CASCADE[(worst, way)]
    for r, act in zip(nxt, acts):
        if r["type"] == "ftp-test" and (r["date"] - day).days <= 3:
            act = "FTP TEST within 3 days: never demote it. Go on green/yellow readiness, on RED move it by up to 2 days"
        elif r["keystone"] and worst == "yellow" and act != "no change":
            act = "KEYSTONE: keep as planned on yellow, add a readiness check"
        out.append(f"- {r['date']:%a %d %b} {r['session']} ({r['interval']}, TSS {r['tss'] or 0:.0f}): {act}")
    if any(r["rest"] and day < r["date"] <= nxt[0]["date"] for r in plan["rows"]):
        out.append("- A planned REST day comes first: it stays a rest day")
    if "taper" in plan["fields"].get("Current Phase", "").lower():
        out.append("- TAPER: only downgrades allowed, never add load")
    log = plan["text"].partition("## Adaptation Log")[2]
    if re.search(r"\b(ill|illness|sick|fever|severity [12])\b", log, re.I):
        out.append("- Adaptation Log mentions illness: if within 14 days, skip this cascade and use weekly_adaptation.md Illness rules")
    if nxt[0]["date"] < date.today():
        out.append("- These dates are in the past: report the check, propose no edits")
    return out


def clean_name(name):
    base = re.sub(r"^(zwift\s*-\s*)?(adhoc\s*-\s*)?", "", name or "", flags=re.I)
    return " ".join(re.sub(r"[^\w\s.,&()+'-]", "", base).split()) or "Ride"


def note_name(day, name, indoor, row):
    base = clean_name(name)
    if row:
        tag = re.search(r"W\d+[_ ]D\d+", row["zwo"])
        tag = tag.group().replace("_", " ") if tag else f"W{row['week']}"
        return f"{day} - {base if tag in base else f'{tag} {base}'}.md"
    return f"{day} {'AdHoc' if indoor else 'Outdoor'} - {base}.md"


def similar_rides(rides, day, kind, a):
    """Newest first: 3 rides of the same type plus the latest other interval session, else 4 of like length and place."""
    earlier = [x for x in rides if _day(x) and _day(x) < day]
    if not kind:
        indoor = a["context"] == "indoor"
        return [x for x in earlier if detect_indoor(x.get("trainer"), x.get("type")) == indoor
                and abs((x.get("moving_time") or 0) / max(a["moving_time"], 1) - 1) < 0.35][:4]
    types = [(x, session_type(x.get("name"))) for x in earlier]
    other = [x for x, t in types if t != kind and t in INTERVAL_TYPES][:1] if kind in INTERVAL_TYPES else []
    return [x for x, t in types if t == kind][:3] + other


def ride_data(args, today):
    """Fetch and score one ride. Returns everything both the brief and the saved note need."""
    if args.fit:
        from fit_ingest import analyze_local, parse_fit
        if not args.ftp or not args.weight:
            raise RuntimeError("--fit needs --ftp and --weight")
        client, r = None, analyze_local(*parse_fit(args.fit), args.ftp, args.weight)
        rides, blocked, aid = [], 0, None
    else:
        client = make_client()
        with ThreadPoolExecutor(2) as pool:
            fut = pool.submit(list_rides, client, today - timedelta(days=365), today)
            wanted = session_type(args.target)  # "ride threshold": the newest ride of that type
            aid = None if wanted or args.target == "latest" else extract_id(args.target)
            early = aid and pool.submit(analyze, client, aid, args.ftp, args.weight)
            listed = fut.result()
            blocked = next((i for i, a in enumerate(listed) if not is_blocked(a)), len(listed))
            rides = [a for a in listed if not is_blocked(a)]
            pick = aid or next((a["id"] for a in rides if not wanted or session_type(a.get("name")) == wanted), None)
            if not pick:
                raise RuntimeError(f"No readable {wanted + ' ' if wanted else ''}ride in the last 365 days ({len(listed) - len(rides)} blocked). {STRAVA_BLOCKED}")
            r = early.result() if early else analyze(client, pick, args.ftp, args.weight)
    a, m = r["activity"], r["metrics"]
    if any(w.startswith("heart_rate_stuck") for w in r["data_warnings"]):
        m.update(efficiency_factor=None, cardiac_drift=None, steady_drift=None)
        for x in (a, *r["laps"]):
            x["average_heartrate"] = x["max_heartrate"] = None
    measured = a["power_data_quality"] == "measured"
    if not measured:  # estimated watts: keep only the load that intervals.icu gives the ride
        r["metrics"] = m = {"tss": m.get("tss")}
        for x in r["laps"]:
            x["average_watts"] = None
    day = _iso(a["start_date_local"]) or today
    plan = load_plan(today=today)
    covered = bool(plan and plan["start"] and plan["end"] and plan["start"] <= day <= plan["end"])
    row = next((p for p in plan["rows"] if p["date"] == day), None) if covered else None
    named = session_type(a["name"])
    kind = named or (row and not row["rest"] and row["type"]) or None
    past = similar_rides(rides, day, kind, a)
    with ThreadPoolExecutor(3) as pool:
        ready = pool.submit(readiness_check, client, 14, day) if client else None
        records = pool.submit(client.get_wellness, str(day - timedelta(days=14)), str(day)) if client else None
        before = pool.submit(_laps, client, past[0]["id"]) if past and kind in INTERVAL_TYPES else None
        ready, eftp = ready.result() if ready else {}, eftp_of(records.result()) if records else None
        past_reps = main_set(before.result(), session_type(past[0].get("name")), r["ftp_reference"]) if before else []
    mismatch = bool(row and named and named != row["type"])
    reps = main_set(r["laps"], kind, r["ftp_reference"])
    drift, how = best_drift(kind, reps, m)
    tss, if_, zones = m.get("tss"), m.get("intensity_factor"), m.get("zone_percent")
    z4_min = sum(v for k, v in (m.get("zone_seconds") or {}).items() if k[1:2].isdigit() and int(k[1]) >= 4) / 60
    if not measured or not (tss or zones):
        signals = []
    elif row and not row["rest"] and not mismatch:
        signals = score_signals(kind, tss, if_, zones, drift, row["tss"], row["minutes"])
    elif covered and (row is None or row["rest"] or row["type"] in ("recovery", "endurance")):
        sev = day_intent_severity(row, tss, if_, zones, z4_min)
        intent = row["session"] if row else "no session planned"
        signals = [("Load vs day intent", intent, f"TSS {tss or 0:.0f}, IF {if_ or 0:.2f}, Z4+ {z4_min:.0f}min", sev, "over")]
    else:
        signals = score_signals(kind, tss, if_, zones, drift)
    return {"r": r, "a": a, "m": m, "day": day, "plan": plan, "covered": covered, "row": row, "kind": kind,
            "mismatch": mismatch, "reps": reps, "drift": drift, "how": how, "measured": measured,
            "signals": signals, "ready": ready, "eftp": eftp, "rides": rides, "blocked": blocked,
            "newest_blocked": blocked and _day(listed[0]), "by_id": bool(aid), "past": past, "past_reps": past_reps,
            "rpe": args.rpe or a.get("rpe")}


def ride_card(d, takeaway=None):
    a, m = d["a"], d["m"]
    z = {int(k[1]): v for k, v in (m.get("zone_percent") or {}).items() if k[1:2].isdigit()}
    stopped = (a.get("elapsed_time") or 0) - a["moving_time"]
    pause = f" + {stopped / 60:.0f}min stopped" if stopped >= 60 else ""
    if pause and sum(l["moving_time"] for l in d["r"]["laps"]) > a["moving_time"] + 60:
        pause += " (lap times include the stops)"
    out = [f"- **{a['name']}** ({a['context']}) {d['day']:%a %d %b %Y} {a['start_date_local'][11:16]} · {a['moving_time_fmt']}{pause} · {a['distance_km']:.1f}km · {a['elevation_gain']:.0f}m"]
    if d["measured"]:
        out.append(f"- **Load:** NP {m.get('normalized_power') or 0:.0f}W · IF {n0(m.get('intensity_factor'), 2)} · TSS {n0(m.get('tss'))} · VI {m.get('variability_index') or 0:.2f}" + (f" · EF {m['efficiency_factor']:.2f}" if m.get("efficiency_factor") else ""))
        if z:
            out.append("- **Zone time:** " + " · ".join(f"Z{k} {v:.0f}%" for k, v in sorted(z.items()) if v >= 0.5))
    out.append(f"- **Effort:** HR avg {n0(a['average_heartrate'])} max {n0(a['max_heartrate'])} · cadence {n0(a['average_cadence'])}rpm · RPE {d['rpe'] or 'not given'}")
    if takeaway:
        out.append(f"- **Takeaway:** {takeaway}")
    return "\n".join(out)


def ride_sections(d):
    """(title, markdown) blocks shared by the brief and the vault note."""
    a, m, r, row, ftp = d["a"], d["m"], d["r"], d["row"], d["r"]["ftp_reference"]
    out = []
    if d["measured"] and r["laps"]:
        pct = row and not d["mismatch"] and row["pct"]
        rep_ids = {l["lap_index"] for l in d["reps"]} if d["kind"] in INTERVAL_TYPES else set()
        shown = r["laps"] if len(r["laps"]) <= 14 else [l for l in r["laps"] if l["lap_index"] in rep_ids]
        rows = [(("★" if l["lap_index"] in rep_ids else "") + str(l["lap_index"] + 1), fmt_time(l["moving_time"]),
                 f"{l['average_watts'] or 0:.0f}W", f"{(l['average_watts'] or 0) / ftp * 100:.0f}%" if ftp else None,
                 f"{n0(l['average_heartrate'])}/{n0(l['max_heartrate'])}", n0(l["average_cadence"])) for l in shown]
        mine = next((x for x in d["rides"] if x["id"] == a["id"]), {})
        body = table(("Lap", "Time", "Power", "%FTP", "HR avg/max", "Cad"), rows) if rows else f"{len(r['laps'])} laps, no structured set: {', '.join(mine.get('interval_summary') or [])}"
        if rep_ids:
            body += f"\n\nMain set (★): {main_set_text(d['reps'], pct, ftp)}"
            if d["kind"] == "vo2max" and a.get("max_hr_profile"):
                top = max(l["max_heartrate"] or 0 for l in d["reps"]) / a["max_hr_profile"] * 100
                body += f". Peak HR {top:.0f}% of max"
                if top < 90 or (d["rpe"] or 0) >= 9:
                    body += ". VO2MAX GATE: next VO2max session drops one progression level"
        out.append(("Intervals", body))
    ctx = []
    rd = d["ready"]
    if rd.get("verdict_band") == "INSUFFICIENT-DATA":
        ctx.append("- **Readiness that morning:** no wellness data for that day")
    elif rd.get("verdict_band"):
        hrv, rhr = rd["hrv"], rd["resting_hr"]
        ctx.append(f"- **Readiness that morning:** {rd['verdict_band']} · recovery {n0(rd['recovery']['score'])} · sleep {rd['sleep']['hours'] or '-'}h · "
                   f"HRV {n0(hrv['today'])} (baseline {n0(hrv['baseline'])}) · RHR {n0(rhr['today'])} (baseline {n0(rhr['baseline'])})")
    if a.get("ctl") is not None:
        ctx.append(f"- **Fitness after the ride:** CTL {a['ctl']:.1f} · ATL {a['atl']:.1f} · TSB {a['ctl'] - a['atl']:+.1f}")
    if d["drift"] is not None:
        ctx.append(f"- **Cardiac drift:** {d['drift']:.1f}% ({d['how']})")
    if m.get("durability_pct") is not None:
        ctx.append(f"- **Durability:** final-third NP {m['durability_pct']:+.1f}% vs first third")
    pk = {k: v for k, v in (m.get("peak_powers") or {}).items() if k in ("5s", "1min", "5min", "20min")}
    if pk and d["measured"]:
        ctx.append("- **Best power in this ride:** " + " · ".join(f"{k} {v:.0f}W" for k, v in pk.items()))
    out.append(("Context", "\n".join(ctx) or "No wellness or fitness data."))
    if d["past"]:
        rpes = {v["date"]: f"{v['rpe']:.0f}" for v in reviews_of()}
        out.append(("Similar past rides", table(("ID", "Date, start", "Ride", "NP", "IF", "TSS", "HR", "EF", "RPE", "Laps"), [
            (x["id"], x["start_date_local"][:16].replace("T", " "), (x.get("name") or "")[:32], x.get("icu_weighted_avg_watts"), f"{(x.get('icu_intensity') or 0) / 100:.2f}", x.get("icu_training_load"),
             x.get("average_heartrate"), f"{x.get('icu_efficiency_factor') or 0:.2f}", x.get("icu_rpe") or rpes.get(str(_day(x))),
             ", ".join((x.get("interval_summary") or [])[:6])) for x in d["past"]]) +
            (f"\n\nMain set on {_day(d['past'][0])}: {main_set_text(d['past_reps'], None, ftp)}" if d["past_reps"] else "")))
    if d["signals"]:
        worst, way = overall(d["signals"])
        out.append(("Adaptation check", table(("Signal", "Target", "Actual", "Severity"), [s[:4] for s in d["signals"]]) +
                    f"\n\nOverall: **{worst}**" + ("" if worst == "green" else f" ({way}shoot)")))
    return out


def cmd_ride(args, today):
    d = ride_data(args, today)
    a, m, plan, row = d["a"], d["m"], d["plan"], d["row"]
    print(f"# Ride brief: {a['id']}\n")
    if d["blocked"] and not d["by_id"]:
        kind = session_type(args.target)
        print(f"WARNING: the {d['blocked']} most recent ride(s) are not readable. The newest is from {d['newest_blocked']}. This brief is for the latest readable {kind + ' ' if kind else ''}ride, {d['day']}: say so first. {STRAVA_BLOCKED}\n")
    for w in d["r"]["data_warnings"]:
        print(f"DATA WARNING: {w}")
    if not d["measured"]:
        print("ESTIMATED POWER: judge by HR, duration and RPE only. Do not rate intervals, do not discuss FTP.\n")
    print(ride_card(d))
    for title, body in ride_sections(d):
        print(f"\n## {title}\n{body}")
    print(f"\n## Plan\n{plan_line(plan, d['day'])}")
    if advice := last_advice(d["day"]):
        print(advice)
    if row:
        print(f"Planned today: {row['session']} | {row['interval']} | {row['minutes'] or 0:.0f}min | TSS {row['tss'] or 0:.0f} | status {row['status']}"
              + (" | TYPE DIFFERS from the ride: record it as modified" if d["mismatch"] else ""))
    elif d["covered"]:
        print("No session planned that day: scored against day intent.")
    worst, way = overall(d["signals"])
    if d["covered"] and worst and worst != "green":
        print(f"\n## Proposed cascade ({worst} {way}shoot): ask yes / no / modify before any plan edit")
        print("\n".join(cascade_text(plan, d["day"], worst, way)))
    elif d["covered"] and not worst:
        print("Cascade: no signal could be scored, so none is proposed.")
    elif d["covered"]:
        print("Cascade: all signals green, none needed. Upside rule needs 2+ consecutive sessions at or above target.")
    nxt = next((r for r in plan["rows"] if r["date"] and r["date"] > d["day"] and not r["rest"]), None) if d["covered"] else None
    if nxt:
        print(f"Next planned: {nxt['date']:%a %d %b} {nxt['session']} ({nxt['interval']}). Fuel: {fuel_cue(nxt['minutes'] or 60, nxt['type'])}")
    print("\n## Checks\n- " + ftp_line(plan, d["r"]["ftp_reference"], d["eftp"], d["day"], "--ftp" if args.ftp else "intervals.icu"))
    no_if = d["rpe"] and f"{d['rpe']}, no IF to compare it with"
    print(f"- RPE: {rpe_check(d['rpe'], m.get('intensity_factor')) or no_if or 'not given, ask for it (1-10)'}")
    t = m.get("ftp_test") or {}
    est = t.get("estimated_ftp_ramp") or t.get("estimated_ftp_20min") or 0
    # Unnamed rides count as a test only near FTP: the detector's own floor is 80% of FTP.
    if t.get("likely_ftp_test") and ("activity_name" in t["detection_methods"] or est >= 0.95 * (d["r"]["ftp_reference"] or 0)):
        print(f"- FTP TEST DETECTED ({', '.join(t['detection_methods'])}): estimate {est}W. FTP CHANGE GATE: follow workflows/analyze.md, change nothing before the athlete confirms.")
    if a["context"] == "outdoor":
        print("- Outdoor: VI 1.05-1.20 is normal, city traffic 1.30-1.70. Judge pacing leniently.")
    if (m.get("durability_pct") or 0) <= -5:
        print("- Durability limiter: final-third power fell 5% or more (references/durability_strength.md).")
    if d["measured"]:
        print(f"- Score guide: {score_guide()}")
    else:
        print(f"- Score guide (no power: effort against intent{', ' + d['kind'] if d['kind'] else ''}): {score_guide(False)}")
        if gaps := [x for x, known in (("the intent of the ride", d["kind"]), ("RPE", d["rpe"])) if not known]:
            print(f"- NO SCORE YET: {' and '.join(gaps)} not known. Unless the athlete already told you, ask: give no score and save no review before the answer.")
    old = existing_review(d["day"], a["name"], a["id"])
    print(f"- Vault note: {'ALREADY SAVED as ' + os.path.basename(old) + ', do not save again unless asked' if old else 'not saved yet'}")
    if d["ready"] and (today - d["day"]).days > 7:
        print(f"\nOLD RIDE, {(today - d['day']).days} days ago: judge it as history. Advice for the next session must fit the state of today:\n")
        cmd_today(args, today)


def cmd_save_ride(args, today):
    d = ride_data(args, today)
    a, m, rd, row = d["a"], d["m"], d["ready"], d["row"]
    name = note_name(d["day"], a["name"], a["context"] == "indoor", row)
    path = existing_review(d["day"], a["name"], a["id"])
    if args.text is None:
        if not args.rpe or not path:
            raise RuntimeError("Nothing to save: pass --text for a new note, or --rpe N for an existing one.")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        text, n = re.subn(r"(?m)^rpe:.*$", f"rpe: {args.rpe}", text, count=1)
        if not n:
            raise RuntimeError(f"No rpe: line in {path}")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"RPE {args.rpe} saved in {path}\n{rpe_check(args.rpe, m.get('intensity_factor'))}")
        return
    if path and not args.force:
        raise RuntimeError(f"A review of this ride exists, nothing written: {path} (--force writes {name} anyway)")
    if not args.score:
        raise RuntimeError("--score 1-5 is required (references/workout_analysis.md, Execution Score)")
    rating = "pass" if args.score >= 4 else "warn" if args.score == 3 else "fail"
    body = _read_text(args.text)
    full = bool(rd.get("verdict_band"))
    session = name[:-3].partition(" - ")[2]
    head = frontmatter([
        ("date", f'"{d["day"]}"'), ("type", "workout-review"), ("area", "Personal"), ("up", '"[[Cycling Coach]]"'),
        ("session", json.dumps(session, ensure_ascii=False)), ("session_type", d["kind"] or "mixed"),
        ("tss", m.get("tss") and round(m["tss"])), ("if", m.get("intensity_factor") and round(m["intensity_factor"], 2)),
        ("rating", rating), ("rpe", d["rpe"]),
        ("whoop_recovery", rd["recovery"]["score"] if full else None), ("whoop_sleep_h", rd["sleep"]["hours"] if full else None),
        ("whoop_hrv", rd["hrv"]["today"] and round(rd["hrv"]["today"], 1) if full else None),
    ], ["cycling", "workout-review", d["kind"] or "mixed", a["context"]])
    link = f"\n\n[intervals.icu](https://intervals.icu/activities/{a['id']})" if d["r"].get("source") == "intervals.icu" else ""
    write_note("workout-reviews", name, f"{head}\n# {session} ({d['day']:%a %d %b %Y})\n\n## Ride Card\n{ride_card(d, args.takeaway)}{link}\n\n"
               f"Execution score: {args.score}/5\n\n{body.strip()}\n\n" + "\n\n".join(f"## {t}\n{b}" for t, b in ride_sections(d)) + "\n", args.force)
    if d["covered"]:
        record_in_plan(d, args)
    else:
        print("Plan: not updated, no active plan covers this date.")


def record_in_plan(d, args):
    """Mark this ride's row and log one line. Never touches future rows."""
    plan, row, m, text = d["plan"], d["row"], d["m"], d["plan"]["text"]
    status = "modified" if d["mismatch"] or overall(d["signals"])[0] == "red" else "completed"
    tag = f"{d['day']:%d %b}"
    if re.search(rf"^- \*\*[^*]*{tag}[^*]*\*\*", text, re.M):
        print(f"Plan: a completed-session note for {tag} already exists, plan left unchanged.")
        return
    head = re.search(r"^## Current Week Schedule.*\n(?:(?!^## ).*\n?)*", text, re.M)
    if row:
        cells = row["line"].rstrip().rstrip("|").split("|")
        cells[-1] = f" {status} "
        text = text.replace(row["line"], "|".join(cells) + "|", 1)
    elif head:
        last = [ln for ln in head.group().splitlines() if ln.startswith("|")][-1]
        new = f"| {d['day']:%a %d %b} | {d['a']['name'].replace('|', '/')} (unplanned) | {d['a']['moving_time'] / 60:.0f}min | - | {m.get('tss') or 0:.0f} | - | completed |"
        text = text.replace(last, f"{last}\n{new}", 1)
    w = [f"{l['average_watts']:.0f}" for l in d["reps"]] if d["kind"] in INTERVAL_TYPES else []
    line = (f"- **{d['day']:%a} ({tag})**: " + (f"{'/'.join(w)}W, " if w else "") + (f"NP {m.get('normalized_power') or 0:.0f}W, IF {n0(m.get('intensity_factor'), 2)}, " if d["measured"] else "no power meter, ") +
            f"TSS {n0(m.get('tss'))}" + (f", drift {d['drift']:.1f}%" if d["drift"] is not None else "") + f". {args.score}/5." + (f" RPE {d['rpe']}." if d["rpe"] else ""))
    head = re.search(r"^## Current Week Schedule.*\n(?:(?!^## ).*\n?)*", text, re.M)
    if head:
        block = head.group().rstrip("\n")
        if "**Completed session notes:**" not in block:
            block += "\n\n**Completed session notes:**"
        text = text[:head.start()] + f"{block}\n{line}\n\n" + text[head.end():]
    tmp = plan["path"] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, plan["path"])
    print(f"Plan: {'row marked ' + status if row else 'unplanned row added'}, session note logged.\n{line}")


def _read_text(src):
    if src == "-":
        return sys.stdin.read()
    with open(src, encoding="utf-8") as f:
        return f.read()


# --- today ------------------------------------------------------------------

def cmd_today(args, today):
    client, plan = make_client(), load_plan(today=today)
    with ThreadPoolExecutor(3) as pool:
        ready = pool.submit(readiness_check, client, 14)
        well = pool.submit(client.get_wellness, str(today - timedelta(days=27)), str(today))
        rides = pool.submit(list_rides, client, today - timedelta(days=90), today)
        ready, well, rides = ready.result(), well.result(), rides.result()
    print(f"# Today: {today:%a %d %b %Y}\n\n## Readiness")
    print(ready.get("error") or re.sub(r"─{5,}\n", "", ready["verdict_text"]))
    band, s = ready.get("verdict_band"), ready.get("subjective") or {}
    if band == "YELLOW-HIGH" and any((s.get(k) or 0) >= 3 for k in ("soreness", "fatigue", "mood")):
        band = "YELLOW-LOW"
        print("SUBJECTIVE OVERRIDE: soreness, fatigue or mood is 3+, so the ceiling steps down to YELLOW-LOW (Sweet Spot).")
    if any(f["signal"].lower().startswith("spo2") for f in ready.get("flags") or []):
        print("SPO2 FLAG: ask for 3 Apple Watch readings. All >=96% clears it (one band up), 94-96% holds it, any <=94% confirms it.")
    if ready.get("data_age_days"):
        print(f"STALE: the latest wellness record is {ready['data_age_days']} day(s) old. This is not today's state.")
    loads = [w.get("ctlLoad") or 0 for w in well]
    last = max((w["id"] for w in well if w.get("ctlLoad")), default=None)
    blocked = [a for a in rides if is_blocked(a)]
    print(f"\n## Load\n- Last 7 days {sum(loads[-7:]):.0f} TSS, last 28 days {sum(loads):.0f} TSS. Last recorded load: {last or 'none in 28 days'}")
    for a in [a for a in rides if not is_blocked(a)][:3]:
        print(f"- {_day(a)} {a.get('name')}: TSS {a.get('icu_training_load') or 0}, IF {(a.get('icu_intensity') or 0) / 100:.2f}, RPE {a.get('icu_rpe') or '-'}")
    if blocked:
        print(f"- {len(blocked)} ride(s) in 90 days are not readable, latest {_day(blocked[0])}. {STRAVA_BLOCKED}")
    ftp = _profile_ftp(client)
    print(f"\n## Plan\n{plan_line(plan, today)}\n{ftp_line(plan, ftp, eftp_of(well), today)}")
    if not (plan and plan["start"] and plan["end"] and plan["start"] <= today <= plan["end"]):
        return
    rows = [r for r in plan["rows"] if r["week"] == plan["week"]]
    print(table(("Day", "Session", "Key interval", "TSS", "Status"), [(r["day"], r["session"], r["interval"], f"{r['tss'] or 0:.0f}", r["status"]) for r in rows]))
    nxt = next((r for r in plan["rows"] if r["status"] == "pending" and not r["rest"] and (r["date"] is None or r["date"] >= today)), None)
    if nxt:
        rank = next((t[4] for t in TYPES if t[0] == nxt["type"]), None)
        cap = {"GREEN": 5, "YELLOW-HIGH": 4, "YELLOW-LOW": 3, "RED": 2}.get(band)
        fit = "ceiling not comparable" if not rank or not cap else "within today's ceiling" if rank <= cap else f"ABOVE today's ceiling: downgrade to {ready['ceiling']}"
        print(f"\nNext session: {nxt['day']} {nxt['session']} | {nxt['interval']} | {nxt['minutes'] or 0:.0f}min | TSS {nxt['tss'] or 0:.0f} | {nxt['zwo']}\n- {fit} (applies only if ridden today)\n- Fuel: {fuel_cue(nxt['minutes'] or 60, nxt['type'])}")


def _profile_ftp(client):
    try:
        return _resolve_profile_ftp(client.get_athlete())[0]
    except RuntimeError as e:
        print(f"WARNING: athlete profile unavailable: {e}", file=sys.stderr)
        return None


# --- week -------------------------------------------------------------------

def audit_due(today):
    """Authorities in governance/bibliography.md whose Next due quarter has started."""
    with open(os.path.join(ROOT, "governance", "bibliography.md"), encoding="utf-8") as f:
        rows = re.findall(r"^\| ([^|]+) \| [\d-]+ \| [^|]* \| (\d{4})-Q([1-4]) \|", f.read(), re.M)
    return [n.strip() for n, y, q in rows if date(int(y), 3 * int(q) - 2, 1) <= today]


def week_rules(w):
    """Triggered weekly_adaptation.md rules as (priority, text). 1 safety, 2 fatigue, 3 performance, 4 load."""
    out, acwr, tsb = [], w["acwr"], w["tsb"]
    def load(factor): return f"about {w['tss'] * factor:.0f} TSS"
    if acwr is not None:
        if acwr > 1.5: out.append((1, f"ACWR {acwr:.2f} >1.5: 2-3 days Z1-Z2 only, next week TSS -20% ({load(0.8)})"))
        elif acwr > 1.3: out.append((2, f"ACWR {acwr:.2f} >1.3: next week TSS -10% ({load(0.9)}), add no volume"))
        elif acwr < 0.8: out.append((4, f"ACWR {acwr:.2f} <0.8: underprepared, next week TSS up by at most 10% on this week's actual load ({load(1.1)}), even if the plan asks for more"))
        else: out.append((4, f"ACWR {acwr:.2f}: safe zone, no load change needed"))
    if tsb is not None:
        if tsb < -40: out.append((1, f"TSB {tsb:+.0f} <-40: replace the next hard session with Z1-Z2, no intensity until TSB >-25"))
        elif tsb < -30: out.append((2, f"TSB {tsb:+.0f} <-30: add an easy day before the next hard session"))
        elif tsb > 15 and not w["taper"]: out.append((4, f"TSB {tsb:+.0f} >+15 outside a taper: detraining, next week TSS +10% or one more session"))
    n = len(w["missed"])
    if n >= 3: out.append((2, "3+ sessions missed: involuntary rest week. Shift the block 1 week, no catch-up. With ACWR <0.8, start with 3 days at 50% volume"))
    elif n == 2: out.append((4, "2 sessions missed: keep the key remaining session in full, cut the others 20%, never double up"))
    elif n == 1: out.append((4, f"1 session missed ({w['missed'][0]}): mark skipped, do not compensate"))
    if w["planned"] and w["done"] / w["planned"] < 0.6: out.append((4, "Under 60% of sessions done: drop one intensity day, 3 sessions next week"))
    if w["light"] >= 2: out.append((4, "2+ sessions under 80% of target TSS: next week TSS -5 to -10%, one interval level down"))
    if w["planned_tss"] and w["tss"] > 1.1 * w["planned_tss"]: out.append((3, "Week over 110% of planned TSS: if last week was too, flag an FTP retest"))
    if w["easy_pct"] is not None and w["easy_pct"] < 55: out.append((4, f"Z1-Z2 only {w['easy_pct']:.0f}% of time (<55%): aerobic base squeezed, protect easy volume"))
    for dur, limit, text in (("20min", 3, "flag an FTP retest, never derive FTP from a training peak"), ("5min", 5, "VO2max responds well, keep or progress it")):
        now, prev = w["peaks"].get(dur), w["prev_peaks"].get(dur)
        if now and prev and (now / prev - 1) * 100 > limit: out.append((3, f"{dur} peak {(now / prev - 1) * 100:+.1f}%: {text}"))
    if w["eftp_high"]: out.append((3, "eFTP over 5% above set FTP for 2+ weeks: flag a retest, do not raise FTP silently"))
    for name, drop in w["hr_up"]: out.append((2, f"{name}: HR about {drop:.0f}% higher for the same power than in the prior 4 weeks. Ask about sleep, stress, heat, hydration"))
    for dur, vals in w["trend"].items():
        s = [v for v in vals[:w["week_no"]] if v] + [w["peaks"].get(dur) or 0]
        if dur in ("5min", "20min") and s[-1] and len(s) >= 4 and max(s[-3:]) <= s[-4]: out.append((3, f"{dur} peak flat or falling for 3 weeks: plateau, propose a different block stimulus"))
    for name, drift in w["drifty"]: out.append((4, f"{name}: decoupling {drift:.0f}% on an endurance ride (>8%, warm-up included): check fueling and heat, add Z2 volume"))
    for day, reps, pct in w["sets"]:
        if (reps[0]["average_watts"] - reps[-1]["average_watts"]) / reps[0]["average_watts"] > 0.1: out.append((4, f"{day} main set faded over 10%: pacing or recovery problem"))
    off = [off_target([l["average_watts"] for l in reps], pct, w["ftp"]) for _, reps, pct in w["sets"] if pct and w["ftp"]]
    if sum(max(o) <= -5 for o in off) >= 2: out.append((3, "Main sets 5%+ under target in 2+ sessions: FTP set too high or fatigue. With TSB >-20, consider an FTP reduction"))
    if sum(min(o) >= 5 for o in off) >= 2: out.append((3, "Main sets 5%+ over target in 2+ sessions: flag an FTP retest, do not raise targets untested"))
    for kind in w["rpe_flags"]: out.append((2, f"RPE rising at constant IF ({kind}): functional overreaching, 5 days Z1 only, then reassess. No recovery after that: NFOR/OTS tiers in weekly_adaptation.md"))
    if any(f["severity"] == "red" for f in w["flags"]): out.append((1, "RED wellness flag at week end: recovery first"))
    return sorted(out)


def _laps(client, activity_id):
    try:
        return _build_lap_list(client.get_intervals(activity_id))
    except RuntimeError as e:
        print(f"WARNING: intervals of {activity_id} unavailable: {e}", file=sys.stderr)
        return []


def week_data(args, today):
    client, plan = make_client(), load_plan(today=today)
    day = _iso(args.start) if args.start else today if today.weekday() >= 3 else today - timedelta(days=7)
    if not day:
        raise RuntimeError("--start must be YYYY-MM-DD")
    ws = day - timedelta(days=day.weekday())
    we, before = ws + timedelta(days=6), ws - timedelta(days=28)
    upto = min(we, today)
    with ThreadPoolExecutor(3) as pool:
        rides = pool.submit(list_rides, client, before, upto)
        well = pool.submit(client.get_wellness, str(before), str(upto))
        summary = pool.submit(wellness_summary, client, 21, upto)
        rides, well, summary = rides.result(), {w["id"]: w for w in well.result()}, summary.result()
    mine = [a for a in rides if ws <= _day(a) <= we]
    open_, blocked = [a for a in mine if not is_blocked(a)], [a for a in mine if is_blocked(a)]
    covered = bool(plan and plan["start"] and plan["end"] and plan["start"] <= we and ws <= plan["end"])
    week_no = (ws - (plan["start"] - timedelta(days=plan["start"].weekday()))).days // 7 + 1 if covered else None
    hard = [a for a in open_ if session_type(a.get("name")) in INTERVAL_TYPES][:4]
    with ThreadPoolExecutor(4) as pool:
        laps = list(pool.map(lambda a: _laps(client, a["id"]), hard))
    planned_pct = {r["date"]: r["pct"] for r in plan["rows"]} if covered else {}
    ftp = _profile_ftp(client)
    sets = [(f"{_day(a):%a}", reps, planned_pct.get(_day(a))) for a, l in zip(hard, laps) if (reps := main_set(l, session_type(a.get("name")), ftp))]
    rows, missed, light, table_rows, used = [], [], 0, [], set()
    for r in plan["rows"] if covered else []:
        if not r["date"] or not ws <= r["date"] <= we or r["rest"]:
            continue
        rows.append(r)
        hit = [a for a in mine if _day(a) == r["date"]]
        used |= {a["id"] for a in hit}
        load = (well.get(str(r["date"])) or {}).get("ctlLoad") or 0
        state = ("done" if hit else "done (no ride data)" if load else "MISSED" if r["date"] < today else "to do")
        if state == "MISSED":
            missed.append(f"{r['date']:%a} {r['session']}")
        elif state != "to do" and r["tss"] and load < 0.8 * r["tss"]:
            light += 1
        table_rows.append((r["day"], r["session"], r["interval"], r["tss"] and round(r["tss"]), round(load), ", ".join((a.get("name") or "Strava ride, no data")[:32] for a in hit), state, r["status"]))
    for a in mine:
        if a["id"] not in used:
            table_rows.append((f"{_day(a):%a %d %b}", "unplanned", "", None, a.get("icu_training_load") or round((well.get(str(_day(a))) or {}).get("ctlLoad") or 0), (a.get("name") or "Strava ride, no data")[:32], "done", "-"))
    zones = {}
    for a in open_:
        for z in a.get("icu_zone_times") or []:
            if re.fullmatch(r"Z\d", z["id"]):
                zones[z["id"]] = zones.get(z["id"], 0) + z["secs"]
    total = sum(zones.values())
    start, end = well.get(str(ws - timedelta(days=1))) or {}, well.get(str(upto)) or {}
    ctl, atl = end.get("ctl"), end.get("atl")
    trend = plan["peaks"] if covered else {}
    prev = {k: next((v for v in reversed(vals[:week_no]) if v), None) for k, vals in trend.items()}
    hr_up = []
    for a in open_:
        kind, ef = session_type(a.get("name")), a.get("icu_efficiency_factor")
        past = [b["icu_efficiency_factor"] for b in rides if _day(b) < ws and kind and session_type(b.get("name")) == kind and b.get("icu_efficiency_factor")]
        if ef and past and sum(past) / len(past) / ef > 1.05:
            hr_up.append((a["name"], (sum(past) / len(past) / ef - 1) * 100))
    eftps = [eftp_of([w for i, w in sorted(well.items()) if i <= str(upto - timedelta(days=b))]) for b in (0, 14)]
    reviews = [r for r in reviews_of(quiet=False) if r["date"] <= str(we)]
    rpe = summarize(reviews, vault_dir(), 2) if reviews else {}
    w = {"client": client, "plan": plan, "covered": covered, "week_no": week_no, "ws": ws, "we": we, "upto": upto, "rows": table_rows,
         "missed": missed, "light": light, "planned": len(rows), "done": sum(r[6].startswith("done") for r in table_rows if r[1] != "unplanned"),
         "planned_tss": sum(r["tss"] or 0 for r in rows), "blocked": blocked,
         "tss": sum((well.get(str(ws + timedelta(days=i))) or {}).get("ctlLoad") or 0 for i in range(7)),
         "last_tss": sum((well.get(str(ws - timedelta(days=i))) or {}).get("ctlLoad") or 0 for i in range(1, 8)),
         "minutes": sum(a.get("moving_time") or 0 for a in open_) / 60, "zones": {k: v / total * 100 for k, v in sorted(zones.items())} if total else {},
         "easy_pct": (zones.get("Z1", 0) + zones.get("Z2", 0)) / total * 100 if total else None, "start": start, "ctl": ctl, "atl": atl,
         "tsb": ctl - atl if ctl is not None else None, "acwr": atl / ctl if ctl else None, "peaks": extract_peak_powers(open_, client) if open_ else {},
         "prev_peaks": prev, "trend": trend, "ftp": ftp, "eftp": eftps[0], "eftp_high": bool(ftp and all(e and e > 1.05 * ftp for e in eftps)),
         "sets": sets, "drifty": [(a["name"], a["decoupling"]) for a in open_ if session_type(a.get("name")) == "endurance" and (a.get("decoupling") or 0) > 8],
         "hr_up": hr_up, "rpe": rpe, "rpe_flags": rpe.get("flagged_session_types") or [], "summary": summary, "flags": summary.get("flags") or [],
         "phase": plan["targets"].get(week_no, (plan["fields"].get("Current Phase", ""), None))[0] if covered else ""}
    w["taper"] = "taper" in w["phase"].lower()
    w["rules"] = week_rules(w)
    return w


def week_sections(w):
    out = []
    plan_total = f"planned {w['planned_tss']:.0f}, " if w["planned_tss"] else ""
    body = table(("Day", "Session", "Key interval", "Target TSS", "Actual TSS", "Ride", "Result", "Plan status"), w["rows"]) if w["rows"] else "No rides and no planned sessions."
    pct = f" ({w['tss'] / w['planned_tss'] * 100:.0f}% of plan)" if w["planned_tss"] else ""
    body += f"\n\nTSS: {plan_total}actual {w['tss']:.0f}{pct}, previous week {w['last_tss']:.0f}. Ride time {w['minutes'] / 60:.1f}h."
    if w["planned"]:
        body += f" Sessions {w['done']}/{w['planned']} ({w['done'] / w['planned'] * 100:.0f}%)."
    if w["blocked"]:
        body += f"\n{len(w['blocked'])} ride(s) count in TSS and fitness but have no detail. {STRAVA_BLOCKED}"
    if w["zones"]:
        body += "\nZone time: " + " · ".join(f"{k} {v:.0f}%" for k, v in w["zones"].items() if v >= 0.5)
    if w["sets"] and w["ftp"]:
        body += "\n\nMain sets:\n" + "\n".join(f"- {day}: {main_set_text(reps, pct, w['ftp'])}" for day, reps, pct in w["sets"])
    out.append(("Planned vs actual", body))
    if w["ctl"] is not None and w["start"].get("ctl") is not None:
        c0, a0 = w["start"]["ctl"], w["start"]["atl"]
        out.append(("Fitness (intervals.icu, all rides included)", f"CTL {c0:.1f} -> {w['ctl']:.1f} | ATL {a0:.1f} -> {w['atl']:.1f} | TSB {c0 - a0:+.1f} -> {w['tsb']:+.1f} | ACWR {w['acwr'] or 0:.2f}"))
    s = w["summary"]
    if not s.get("error"):
        days = [d for d in s["daily"] if str(w["ws"]) <= (d.get("date") or "") <= str(w["we"])]
        def avg(key):
            v = [d[key] for d in days if d.get(key) is not None]
            return f"{sum(v) / len(v):.1f}" if v else "-"
        lines = [f"Week average: recovery {avg('readiness')} · sleep {avg('sleep_hours')}h · HRV {avg('hrv')}ms · RHR {avg('resting_hr')}bpm · respiration {avg('respiration')} · SpO2 {avg('spo2')}%",
                 f"End of week: **{s['overall_status']}**, baseline {s['baseline_maturity']}" + (f". {s['baseline_note']}" if s.get("baseline_note") else "")]
        lines += [f"- [{f['severity'].upper()}] {f['rule']}" for f in s["flags"]]
        lines.append("- No other wellness threshold was crossed")
        if s.get("progression_signal"):
            lines.append("- PROGRESSION SIGNAL: HRV above band 3+ days with CTL rising, +5-10% TSS on the next quality session is allowed")
        out.append(("Readiness", "\n".join(lines)))
    if w["rpe"].get("by_session_type"):
        out.append(("RPE trend (last 2 weeks of training vs the 2 before)", table(("Type", "n", "RPE", "IF", "dRPE", "dIF", "Flag"), [
            (k, v["n_recent"], v["recent_avg_rpe"], v["recent_avg_if"], v.get("delta_rpe"), v.get("delta_if"), v["flag"]) for k, v in sorted(w["rpe"]["by_session_type"].items())]) +
            f"\nLatest review: {w['rpe']['date_range'][1]}"))
    if w["peaks"]:
        rows = [(k, w["prev_peaks"].get(k) and f"{w['prev_peaks'][k]:.0f}W", f"{v:.0f}W", f"{(v / w['prev_peaks'][k] - 1) * 100:+.1f}%" if w["prev_peaks"].get(k) else None) for k, v in w["peaks"].items()]
        body = table(("Duration", "Previous", "This week", "Change"), rows)
        lines = [render_sparkline(k, [int(x) if x else None for x in w["trend"][k][:w["week_no"]]] + [round(w["peaks"][k])], "W") for k in w["trend"] if k in w["peaks"]]
        out.append(("Peak power", body + ("\n\n```\n" + "\n".join(lines) + "\n```" if lines else "")))
    out.append(("Triggered rules (priority 1 wins, apply the most protective)", "\n".join(f"- P{p}: {t}" for p, t in w["rules"]) or "- None"))
    return out


def cmd_week(args, today):
    w = week_data(args, today)
    plan = w["plan"]
    print(f"# Week brief: {w['ws']:%d %b} to {w['we']:%d %b %Y}" + (f", plan week {w['week_no']} ({w['phase']})" if w["covered"] else ""))
    print(plan_line(plan, w["upto"]) + "\n" + ftp_line(plan, w["ftp"], w["eftp"], w["upto"]))
    for title, body in week_sections(w):
        print(f"\n## {title}\n{body}")
    if os.path.isfile(DEFAULT_LEDGER_PATH) and vault_dir():
        with contextlib.redirect_stderr(io.StringIO()):
            p = run_reconcile(argparse.Namespace(ledger_path=DEFAULT_LEDGER_PATH, vault_path=os.path.join(vault_dir(), "workout-reviews"), new_ftp=None, ftp_test_date=None))
        print(f"\n## Forecast accuracy\nReconciled now {p['reconciled_this_run']}, open {p['open_remaining']}. RPE: "
              + ("; ".join(f"{k} {v['status']} (n={v['n']}, mean delta {v.get('mean_delta', '-')})" for k, v in p["rpe_trigger"].items()) or "no data")
              + f". FTP gain: {p['ftp_trigger'].get('status')}.")
        if "recalibration_needed" in json.dumps([p["rpe_trigger"], p["ftp_trigger"]]):
            print("RECALIBRATION: propose and confirm, see references/prediction_calibration.md")
    if w["covered"]:
        nxt = [r for r in plan["rows"] if r["date"] and w["we"] < r["date"] <= w["we"] + timedelta(days=7)]
        phase, target = plan["targets"].get(w["week_no"] + 1, ("", None))
        print(f"\n## Next week in the plan: {phase or 'none, this was the final week: do the block rollover'}" + (f", target TSS {target:.0f}" if target else ""))
        if nxt:
            print(table(("Day", "Session", "Key interval", "TSS", "Fuel"), [(r["day"], r["session"], r["interval"], f"{r['tss'] or 0:.0f}", fuel_cue(r["minutes"] or 60, r["type"])) for r in nxt]))
    due = audit_due(today)
    if due:
        print(f"\n## Skill maintenance\nQuarterly audit due for {len(due)} authorities: {', '.join(due)}. Mention in one line (governance/audit_protocol.md).")


def cmd_save_week(args, today):
    w = week_data(args, today)
    n = w["week_no"] or w["ws"].isocalendar()[1]
    day = min(today, w["we"] + timedelta(days=1))
    head = frontmatter([("date", f'"{day}"'), ("type", "weekly-review"), ("area", "Personal"), ("up", '"[[Cycling Coach]]"'), ("week", n),
                        ("phase", json.dumps(w["phase"] or "No active plan", ensure_ascii=False)), ("planned_tss", round(w["planned_tss"]) or None), ("actual_tss", round(w["tss"])),
                        ("completion", f"{w['done'] / w['planned'] * 100:.0f}%" if w["planned"] else None)], ["cycling", "weekly-review"])
    write_note("weekly-reviews", f"{day} Week {n} Review.md", f"{head}\n# Week {n} Review ({w['ws']:%d %b} to {w['we']:%d %b %Y})\n\n{_read_text(args.text).strip()}\n\n"
               + "\n\n".join(f"## {t}\n{b}" for t, b in week_sections(w)) + "\n", args.force)


# --- zwo --------------------------------------------------------------------

def _secs(s):
    m = re.fullmatch(r"(?:(\d+)m)?(?:(\d+)s)?", s)
    if not s or not m:
        raise ValueError(f"bad duration '{s}', write 20m, 90s or 2m30s")
    return int(m[1] or 0) * 60 + int(m[2] or 0)


def _range(s, scale=1.0):
    if not re.fullmatch(r"\d+(\.\d+)?(-\d+(\.\d+)?)?", s):
        raise ValueError(f"bad value '{s}', write 90 or 85-95")
    lo, _, hi = s.partition("-")
    return round(float(lo) * scale, 4), round(float(hi or lo) * scale, 4)


STEPS = {"warmup": "warmup", "cooldown": "cooldown", "ramp": "ramp", "steady": "steadystate", "free": "freeride",
         "max": "maxeffort", "intervals": "intervals"}


def parse_steps(text):
    """Plain-text workouts, one step per line, power in % FTP, into workout_from_dict() input.

        workout FILE_NAME | Workout name | Description
        warmup 5m 40-65                 ramp 2m 75-95          cooldown 5m 55-35
        steady 20m 90 @85-95 | 10s First cue | 15m Second cue  (@ = cadence, cue time from step start)
        intervals 5x 4m/4m 110/45 @95   free 20m avg           max 30s
    """
    out = []
    for no, line in enumerate(text.splitlines(), 1):
        head, *cues = [p.strip() for p in line.split("|")]
        words = head.split()
        if not words:
            continue
        try:
            if words[0] == "workout":
                name = cues[0] if cues else " ".join(words[1:])
                out.append({"filename": words[1].removesuffix(".zwo") + ".zwo", "name": name, "description": " | ".join(cues[1:]),
                            "is_ftp_test": session_type(name) == "ftp-test", "workout": []})
                continue
            if words[0] not in STEPS:
                raise ValueError(f"unknown step '{words[0]}', use workout, {', '.join(STEPS)}")
            step = {"type": STEPS[words[0]]}
            args = [w for w in words[1:] if not w.startswith("@")]
            if cadence := next((w[1:] for w in words if w.startswith("@")), None):
                lo, hi = _range(cadence)
                step.update({"cadence": int(lo)} if lo == hi else {"cadence_low": int(lo), "cadence_high": int(hi)})
            if words[0] == "intervals":
                (on, off), (p_on, p_off) = args[1].split("/"), args[2].split("/")
                step.update(repeat=int(args[0].rstrip("x")), on_duration=_secs(on), off_duration=_secs(off),
                            on_power=_range(p_on, 0.01)[0], off_power=_range(p_off, 0.01)[0])
            else:
                step["duration"] = _secs(args[0])
                if words[0] == "free":
                    step["show_avg"] = "avg" in args
                elif words[0] == "steady":
                    if "-" in args[1]:
                        raise ValueError("steady needs one power value, use ramp for a range")
                    step["power"] = _range(args[1], 0.01)[0]
                elif words[0] != "max":
                    step["power_low"], step["power_high"] = _range(args[1], 0.01)
            if cues:
                step["text_events"] = [{"timeoffset": _secs(c.split()[0]), "message": c.partition(" ")[2]} for c in cues if c]
            out[-1]["workout"].append(step)
        except (ValueError, IndexError) as e:
            raise RuntimeError(f"Nothing written. Line {no} '{line.strip()[:60]}': {'missing value or no workout line above it' if isinstance(e, IndexError) else e}") from e
    return out


def cmd_zwo(args, today):
    text = _read_text(args.file).strip()
    data = json.loads(text) if text[:1] in ("{", "[") else parse_steps(text)
    data = data if isinstance(data, list) else [data]
    if not data:
        raise RuntimeError("No workout in the input")
    for w in data:
        w.setdefault("filename", re.sub(r"[^\w.-]+", "_", w.get("name") or "workout") + ".zwo")
    out = args.out or os.environ.get("ZWIFT_WORKOUT_DIR")
    if not out:
        found = glob.glob(os.path.expanduser("~/Documents/Zwift/Workouts/*/"))
        raise RuntimeError(f"Confirm the Zwift workout folder with the athlete, then pass --out. Found: {', '.join(found) or 'none on this machine'}")
    saved = plan = load_plan(today=today)
    if plan and not (plan["start"] and plan["end"] and plan["start"] <= today <= plan["end"]):
        plan = None
    ftp, source = (args.ftp, "--ftp") if args.ftp else (int(plan["ftp"]), "active plan") if plan and plan["ftp"] else (_profile_ftp(make_client()), "intervals.icu")
    if not ftp or not 50 <= ftp <= 500:
        raise RuntimeError(f"No usable FTP (got {ftp}). Pass --ftp 50-500.")
    clash = [w["filename"] for w in data if os.path.exists(os.path.join(out, os.path.basename(w["filename"])))]
    if clash and not args.force:
        raise RuntimeError(f"Already in {out}, not overwritten: {', '.join(clash)} (use --force to replace)")
    check = batch_generate(data, out, ftp, dry_run=True)
    if check["errors"]:
        raise RuntimeError("Nothing written. " + "; ".join(f"#{e['index']} {e['error']}" for e in check["errors"]))
    print(f"{ftp_line(saved, ftp, None, today, source)}\nFolder: {out} ({'--out' if args.out else 'ZWIFT_WORKOUT_DIR, the standing choice of the athlete'})")
    failed = 0
    for w in batch_generate(data, out, ftp)["workouts"]:
        lint = lint_file(w["path"], ftp=ftp)
        failed += lint["error_count"]
        print(format_report(w["path"], lint["findings"], lint["stats"]))
        if w["tss_check"]["message"]:
            print(f"  {w['tss_check']['message']}")
    if failed:
        raise RuntimeError(f"{failed} lint error(s): fix the input and run again with --force")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    ride = argparse.ArgumentParser(add_help=False)
    ride.add_argument("target", nargs="?", default="latest", help="latest, a session type (threshold, vo2max, ...), activity ID or intervals.icu URL")
    ride.add_argument("--rpe", type=int, choices=range(1, 11), metavar="1-10")
    ride.add_argument("--fit", help="local .fit file instead of intervals.icu")
    ride.add_argument("--ftp", type=int)
    ride.add_argument("--weight", type=float)
    week = argparse.ArgumentParser(add_help=False)
    week.add_argument("--start", help="any date in the week to review (default: this week from Thursday, else last week)")
    note = argparse.ArgumentParser(add_help=False)
    note.add_argument("--force", action="store_true", help="replace an existing note")
    sub.add_parser("ride", parents=[ride]).set_defaults(run=cmd_ride)
    sub.add_parser("today").set_defaults(run=cmd_today)
    sub.add_parser("week", parents=[week]).set_defaults(run=cmd_week)
    sr = sub.add_parser("save-ride", parents=[ride, note])
    sr.add_argument("--text", help="coaching text, markdown file or - for stdin. Omit to only set --rpe on an existing note")
    sr.add_argument("--score", type=int, choices=range(1, 6), metavar="1-5")
    sr.add_argument("--takeaway")
    sr.set_defaults(run=cmd_save_ride)
    sw = sub.add_parser("save-week", parents=[week, note])
    sw.add_argument("--text", required=True, help="coaching text, markdown file or - for stdin")
    sw.set_defaults(run=cmd_save_week)
    z = sub.add_parser("zwo")
    z.add_argument("file", nargs="?", default="-", help="steps (see parse_steps) or JSON, default stdin")
    z.add_argument("--out", help="target folder (default: ZWIFT_WORKOUT_DIR)")
    z.add_argument("--ftp", type=int)
    z.add_argument("--force", action="store_true")
    z.set_defaults(run=cmd_zwo)
    args = p.parse_args()
    if getattr(args, "ftp", None) and not 50 <= args.ftp <= 500:
        p.error("--ftp must be 50-500")
    if getattr(args, "weight", None) and not 30 <= args.weight <= 200:
        p.error("--weight must be 30-200")
    try:
        args.run(args, date.today())
    except (RuntimeError, OSError, ValueError) as e:
        sys.exit(f"ERROR: {e}")


if __name__ == "__main__":
    main()
