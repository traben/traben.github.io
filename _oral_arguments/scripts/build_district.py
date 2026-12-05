#!/usr/bin/env python3
"""Build courts/oral-arguments/data/district.json for the hand-picked district court cases.

For each case in _oral_arguments/district_cases.json:
  * pulls the latest docket entries from CourtListener (needs COURTLISTENER_TOKEN; free account)
  * finds hearings ("… set for 11/12/2026 at 10:00 AM in Courtroom 12"), whether they were held
    or vacated, and whether the public phone line was announced for them
  * lists upcoming deadlines ("… due by 11/30/2026") and the most recent docket activity
  * attaches the case brief: overview, plain question, why it matters, and case history.
    Hand-written briefs in _oral_arguments/editorial/district.json are the base; when the docket
    shows major new events (opinions, orders on motions, appeals, hearings held), Claude adds to the
    history, at most once a week per case (needs ANTHROPIC_API_KEY). Additions are kept in
    _oral_arguments/district_ai.json.

Usage:  python _oral_arguments/scripts/build_district.py [--refresh-brief CASE_ID]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from summarize import write_history_update  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "_oral_arguments"
DATA = ROOT / "courts" / "oral-arguments" / "data"
CL = "https://www.courtlistener.com"
UA = "oral-argument-calendar-bot/1.0 (+https://traben.github.io/courts/oral-arguments/)"
DCD_LINES = "https://www.dcd.uscourts.gov/public-access-teleconference-information"

DATE = r"\d{1,2}/\d{1,2}/\d{4}"
TIME = r"\d{1,2}(?::\d{2})?\s*[AaPp]\.?\s?[Mm]\.?"     # 9:00 AM, 9:00 a.m., 12 p.m.
ROOM = r"Courtroom\s+\w+|[A-Z][\w ]{2,30}?(?=\s+(?:before|Judge)|\.|$)"
HEARING_RE = re.compile(
    r"(?P<type>[A-Z][A-Za-z/'\- ]{2,60}?)\s+(?:(?:is|was|has been|is hereby)\s+)?(?:(?:re)?set for|(?:will|to) be held(?: on)?)\s+"
    rf"(?P<date>{DATE})\s+at\s+(?P<time>{TIME})(?:\s+(?:in person\s+)?in\s+(?P<room>{ROOM}))?", re.I)
# "the hearing set for 11/16/2026 is moved to 12/2/2026 at 9:00 a.m. in person in Courtroom 1725"
RESCHEDULE_RE = re.compile(
    r"(?P<type>[A-Za-z/'\- ]{0,60}?\b(?:hearing|conference|argument|trial))\s+(?:currently\s+)?(?:set|scheduled)\s+for\s+"
    rf"(?P<old>{DATE})(?:\s+at\s+{TIME})?,?\s+(?:is|has been|will be)\s+(?:hereby\s+)?"
    r"(?:moved|reset|rescheduled|continued|advanced|changed)\s+to\s+"
    rf"(?P<date>{DATE})(?:\s+at\s+(?P<time>{TIME}))?(?P<rest>[^.;]*)", re.I)
HELD_RE = re.compile(rf"(?P<type>[A-Z][A-Za-z/'\- ]{{2,60}}?)\s+held\s+(?:on\s+)?(?P<date>{DATE})", re.I)
DUE_RE = re.compile(r"(?P<what>[A-Z][A-Za-z0-9/'\-,() ]{2,80}?)\s+due\s+(?:by|on)\s+(?P<date>\d{1,2}/\d{1,2}/\d{4})", re.I)
NOT_PUBLIC_RE = re.compile(r"settlement conference|grand jury", re.I)   # closed proceedings: not listed as hearings
SIGNIFICANT_RE = re.compile(r"MEMORANDUM|OPINION|NOTICE OF APPEAL|ORDER (?:granting|denying)|"
                            r"held (?:on )?\d|INJUNCTION|JUDGMENT|USCA|MOTION for (?:Preliminary|Summary|Temporary)", re.I)

session = requests.Session()
session.headers["User-Agent"] = UA


def mdY(s: str) -> str:
    m, d, y = s.split("/")
    return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"


def hhmm(s: str) -> str:
    t = re.sub(r"[\s.]", "", s.upper())                 # "9:00 a.m." -> "9:00AM", "12 p.m." -> "12PM"
    return dt.datetime.strptime(t, "%I:%M%p" if ":" in t else "%I%p").strftime("%H:%M")


def clean_type(t: str) -> str:
    t = re.sub(r"^(?:NOTICE of Hearing:|Set/Reset (?:Deadlines/)?Hearings:)\s*", "", t.strip(), flags=re.I).strip()
    t = re.sub(r"\s+(?:is|was|has been|will be|is hereby)$", "", t, flags=re.I).strip()   # "Evidentiary Hearing is set for"
    t = re.sub(r"^(?:a|an|the)\s+", "", t, flags=re.I).strip()
    return t[:1].upper() + t[1:]


def load(p: Path, default):
    return json.loads(p.read_text()) if p.exists() else default


PACE = 4            # seconds between CourtListener API calls
RETRIES = 4         # attempts per call when CourtListener says "too many requests"
BUDGET = 8 * 60     # most seconds this script will spend waiting on CourtListener in one run
_last = [0.0]
_waited = [0.0]
failures: list[str] = []


def _get(url: str, params: dict | None):
    """GET from the CourtListener API, spaced out, and waiting and retrying when throttled (HTTP 429)."""
    token = os.environ.get("COURTLISTENER_TOKEN")
    r = None
    for attempt in range(RETRIES):
        gap = PACE - (time.monotonic() - _last[0])
        if gap > 0:
            time.sleep(gap)
        _last[0] = time.monotonic()
        r = session.get(url, params=params, headers={"Authorization": f"Token {token}"}, timeout=40)
        if r.status_code != 429:
            return r
        # CourtListener says how long to wait in Retry-After or in the body ("Expected available in 37 seconds.")
        m = re.search(r"available in (\d+)", r.text or "")
        wait = int(r.headers.get("Retry-After") or (m.group(1) if m else 0) or 30 * (attempt + 1))
        print(f"CourtListener throttled ({(r.text or '').strip()[:160]}); waiting {wait}s")
        if wait > 300 or _waited[0] + wait > BUDGET:
            break
        _waited[0] += wait
        time.sleep(wait + 1)
    return r


def fetch_entries(docket_id: int, pages: int = 3) -> list[dict] | None:
    if not os.environ.get("COURTLISTENER_TOKEN"):
        print("::warning title=District cases::COURTLISTENER_TOKEN is not set; district dockets can't be refreshed.")
        return None
    url = f"{CL}/api/rest/v4/docket-entries/"
    params = {"docket": docket_id, "order_by": "-recap_sequence_number",
              "fields": "entry_number,date_filed,description,recap_documents", "page_size": 100}
    out = []
    for _ in range(pages):
        r = _get(url, params)
        if r.status_code != 200:
            msg = f"CourtListener returned HTTP {r.status_code} for docket {docket_id}: {(r.text or '').strip()[:200]}"
            print(f"::warning title=District cases::{msg}")
            failures.append(msg)
            return out or None
        body = r.json()
        out += body.get("results", [])
        url, params = body.get("next"), None
        if not url:
            break
    return out


def sibling_dockets(case: dict) -> list[int]:
    """All CourtListener docket records for this case number.

    CourtListener can hold several records for one PACER case (a multi-defendant criminal case gets one
    per defendant, filled from different PACER/RSS feeds), and new entries may land on any of them.
    Explicit ids in `courtlistener_dockets` are always included; the rest are found by docket number."""
    ids = [case["courtlistener_docket"], *case.get("courtlistener_dockets", [])]
    m = re.match(r"\d+:\d{2}-[a-z]{1,4}-\d+", case.get("docket_number", ""), re.I)
    if m and not case.get("courtlistener_dockets") and os.environ.get("COURTLISTENER_TOKEN"):
        try:
            r = _get(f"{CL}/api/rest/v4/dockets/", {"court": case["court"], "docket_number": m.group(0), "fields": "id"})
            if r.status_code == 200:
                ids += [d["id"] for d in r.json().get("results", [])]
        except requests.RequestException:
            pass
    return list(dict.fromkeys(ids))


def merge_entries(lists: list[list[dict]]) -> list[dict]:
    """Merge entries from sibling dockets by entry number, keeping the fullest text and every document."""
    merged: dict = {}
    for entries in lists:
        for e in entries:
            key = e.get("entry_number") or (e.get("date_filed"), (e.get("description") or "")[:80])
            cur = merged.get(key)
            if cur is None:
                merged[key] = {**e, "recap_documents": list(e.get("recap_documents") or [])}
                continue
            if len(e.get("description") or "") > len(cur.get("description") or ""):
                cur["description"] = e["description"]
            cur["date_filed"] = cur.get("date_filed") or e.get("date_filed")
            cur["recap_documents"] += [d for d in (e.get("recap_documents") or []) if d not in cur["recap_documents"]]
    return sorted(merged.values(), key=lambda e: (e.get("date_filed") or "", e.get("entry_number") or 0), reverse=True)


def parse(entries: list[dict], today: str) -> dict:
    """Hearings, deadlines and recent activity from docket entry text (newest first in `entries`)."""
    hearings: dict[tuple, dict] = {}
    def add(date, typ, time, room, text, filed):
        if NOT_PUBLIC_RE.search(typ):
            return
        h = hearings.setdefault((date, typ.lower()), {"date": date, "type": typ})
        h.update({"time": hhmm(time) if time else h.get("time"), "room": (room or "").strip() or h.get("room"),
                  "status": "scheduled",
                  "public_line": h.get("public_line", False) or bool(re.search(r"public access line", text, re.I)),
                  "noticed": filed})

    for e in sorted(entries, key=lambda e: (e.get("date_filed") or "", e.get("entry_number") or 0)):   # oldest first so resets win
        text = (e.get("description") or "").strip()
        filed = e.get("date_filed")
        moved_spans = []
        for m in RESCHEDULE_RE.finditer(text):
            moved_spans.append(m.span())
            old, new = mdY(m["old"]), mdY(m["date"])
            prior = [h for h in hearings.values() if h["date"] == old and h["status"] == "scheduled"]
            typ = prior[0]["type"] if len(prior) == 1 else clean_type(m["type"])
            for h in prior:
                if old != new:
                    h.update(status="rescheduled", moved_to=new)
            room = re.search(r"Courtroom\s+\w+", m["rest"] or "")
            add(new, typ, m["time"], room.group(0) if room else (prior[0].get("room") if prior else None), text, filed)
        for m in HEARING_RE.finditer(text):
            if any(a <= m.start() < b for a, b in moved_spans):
                continue
            add(mdY(m["date"]), clean_type(m["type"]), m["time"], m["room"], text, filed)
        for m in HELD_RE.finditer(text):
            date = mdY(m["date"])
            sched = [h for h in hearings.values() if h["date"] == date and h["status"] == "scheduled"]
            for h in sched:
                h["status"] = "held"
            typ = clean_type(m["type"])
            known = any(h["date"] == date for h in hearings.values())
            if not known and re.search(r"hearing|argument|conference|trial|sentencing|arraignment", typ, re.I) \
                    and not re.match(r"TRANSCRIPT", text) and not NOT_PUBLIC_RE.search(typ):
                hearings.setdefault((date, typ.lower()), {"date": date, "type": typ, "time": None, "room": None,
                                                           "status": "held", "public_line": False, "noticed": filed})
        if re.search(r"vacat|cancel", text, re.I):
            # only dates in the sentence that does the vacating ("The motion presentment dates of
            # 11/05/2026 and 11/10/2026 are hereby vacated" must not cancel a hearing set earlier in the entry)
            for sent in re.split(r"(?<=[.;])\s+(?=[A-Z])", text):
                if not re.search(r"vacat|cancel", sent, re.I) or HEARING_RE.search(sent):
                    continue
                gone = {mdY(d) for d in re.findall(r"\d{1,2}/\d{1,2}/\d{4}", sent)}
                for h in hearings.values():
                    if h["date"] in gone and h["status"] == "scheduled" and (h.get("noticed") or "") <= (filed or ""):
                        h["status"] = "vacated"
    # second pass: minute orders announcing the public line for a hearing
    # ("The hearing set for tomorrow, October 30, 2026, ... will be accessible to the public via ... dial-in line")
    for e in entries:
        text = e.get("description") or ""
        if not re.search(r"accessible to the public via the Court's public access", text, re.I):
            continue
        filed = e.get("date_filed") or ""
        dates = {mdY(d) for d in re.findall(r"\d{1,2}/\d{1,2}/\d{4}", text)}
        for mon, day, yr in re.findall(r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2}),\s+(\d{4})", text):
            dates.add(dt.datetime.strptime(f"{mon} {day} {yr}", "%B %d %Y").date().isoformat())
        for h in hearings.values():
            soon = filed and 0 <= (dt.date.fromisoformat(h["date"]) - dt.date.fromisoformat(filed)).days <= 1
            if h["date"] in dates or (soon and re.search(r"\b(today|tomorrow|this (?:morning|afternoon))\b", text, re.I)):
                h["public_line"] = True

    deadlines = {}
    for e in entries:
        text = e.get("description") or ""
        if not re.search(r"Set/Reset Deadlines|ORDER", text):
            continue
        for m in DUE_RE.finditer(text):
            date = mdY(m["date"])
            if date >= today:
                what = re.sub(r"^(?:Set/Reset Deadlines(?:/Hearings)?:)\s*", "", m["what"].strip(), flags=re.I)
                deadlines.setdefault((date, what.lower()), {"date": date, "what": what[:120]})

    # deadlines written out in minute orders: "By November 2, 2026, at 10:00 a.m., the Government will file ..."
    MONTH = r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2}),\s+(\d{4})"
    for e in entries:
        text = e.get("description") or ""
        if not re.match(r"\s*(?:MINUTE (?:entry|ORDER)|ORDER)", text, re.I):
            continue
        for sent in re.split(r"(?<!Dkt\.)(?<!No\.)(?<!Nos\.)(?<!U\.S\.)(?<=[.;:])\s+(?=[A-Z(\d])", text):
            m = re.search(r"\b(?:[Bb]y|[Oo]n or before)\s+(?:tomorrow,\s+)?"
                          r"(?:\d{1,2}:\d{2}\s*[ap]\.?m\.?,?\s+on\s+)?(?:" + MONTH + r"|(\d{1,2}/\d{1,2}/\d{4}))", sent)
            if not m:
                continue
            date = mdY(m.group(4)) if m.group(4) else \
                dt.datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").date().isoformat()
            if date < today:
                continue
            what = re.sub(r"^\(?\d\)?\.?\s*", "", sent.strip())
            what = re.sub(r"^(?:MINUTE entry before [^:]{3,60}:\s*)", "", what)
            what = re.sub(r"^(The Court (?:FURTHER )?ORDERS (?:that )?)", "", what)
            what = what[:1].upper() + what[1:]
            deadlines.setdefault((date, what.lower()), {"date": date, "what": what[:180] + ("…" if len(what) > 180 else "")})

    recent = []
    for e in entries:
        text = (e.get("description") or "").strip()
        if not text or re.match(r"(NOTICE of Appearance|RETURN OF SERVICE|LCvR|SUMMONS|MOTION for Leave to Appear Pro Hac)", text, re.I):
            continue
        doc = next((d.get("filepath_local") for d in (e.get("recap_documents") or []) if isinstance(d, dict) and d.get("filepath_local")), None)
        recent.append({"date": e.get("date_filed"), "entry": e.get("entry_number"),
                       "text": text[:600] + ("…" if len(text) > 600 else ""),
                       "doc": f"https://storage.courtlistener.com/{doc}" if doc else None})
        if len(recent) >= 10:
            break
    return {"hearings": sorted(hearings.values(), key=lambda h: (h["date"], h.get("time") or "")),
            "deadlines": sorted(deadlines.values(), key=lambda d: d["date"])[:15],
            "recent": recent}


def slugify(title: str) -> str:
    t = re.sub(r"\(.*?\)|[“”\"]", " ", title)
    return re.sub(r"[^a-z0-9]+", "-", t.lower().replace(" et al.", "")).strip("-")[:60] or "case"


def docket_url(docket_id: int, title: str) -> str:
    """CourtListener answers 404 for /docket/<id>/ without a name after it; any name works."""
    return f"{CL}/docket/{docket_id}/{slugify(title)}/"


def fix_cl_url(url: str, label: str) -> str:
    m = re.fullmatch(r"https://www\.courtlistener\.com/docket/(\d+)/?", url or "")
    return docket_url(int(m.group(1)), label) if m else url


def dcd_line(judge: str) -> dict | None:
    """D.D.C. publishes one toll-free number and a meeting ID per judge."""
    try:
        html = session.get(DCD_LINES, timeout=30).text
    except requests.RequestException:
        return None
    last = judge.split()[-1]
    m = re.search(rf"{re.escape(last)}[^<]{{0,60}}</td>\s*<td[^>]*>\s*([\d\-]{{10,14}})\s*</td>\s*<td[^>]*>\s*(\d{{6,12}})", html, re.I)
    if not m:
        return None
    return {"phone": m.group(1), "code": m.group(2), "source": DCD_LINES}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh-brief", default="", help="case id to re-brief now, regardless of the weekly limit")
    a = ap.parse_args()
    today = dt.date.today().isoformat()
    cases = load(TOOLS / "district_cases.json", {"cases": []})["cases"]
    editorial = load(TOOLS / "editorial" / "district.json", {"sources": {}, "cases": {}})
    ai = load(TOOLS / "district_ai.json", {"cases": {}})
    old = {c["id"]: c for c in load(DATA / "district.json", {"cases": []})["cases"]}
    out = []
    for c in cases:
        prev = old.get(c["id"], {})
        ids = sibling_dockets(c)
        got = {i: fetch_entries(i, pages=1) for i in ids}
        entries = merge_entries([v for v in got.values() if v]) or None
        if len(ids) > 1:
            print(f"{c['id']}: merged {len(entries or [])} entries from CourtListener dockets {ids}")
        # link to the record that has the newest entry
        newest = max((i for i in ids if got.get(i)), default=c["courtlistener_docket"],
                     key=lambda i: max((e.get("entry_number") or 0) for e in got[i]))
        parsed = parse(entries, today) if entries else {k: prev.get(k, []) for k in ("hearings", "deadlines", "recent")}

        listen = c.get("listen") or prev.get("listen")
        if not listen and c["court"] == "dcd" and c.get("judge"):
            line = dcd_line(c["judge"])
            if line:
                listen = {**line, "note": "The judge decides hearing by hearing whether to open the public line; "
                          "the docket says so when it's available. Recording or rebroadcasting is prohibited."}

        # brief = hand-written base + AI additions
        ed = editorial["cases"].get(c["id"], {})
        srcs = editorial.get("sources", {})
        add = ai["cases"].get(c["id"], {})
        through = max(filter(None, [ed.get("through"), add.get("through")]), default="")
        new_major = [e for e in (entries or []) if (e.get("date_filed") or "") > through
                     and SIGNIFICANT_RE.search(e.get("description") or "")]
        due = (a.refresh_brief == c["id"]) or (new_major and (not add.get("written") or
               (dt.date.fromisoformat(today) - dt.date.fromisoformat(add["written"])).days >= 7))
        if due and os.environ.get("ANTHROPIC_API_KEY"):
            upd = write_history_update(
                title=c["title"], court=c["court_name"], docket=c["docket_number"],
                overview=add.get("overview") or ed.get("overview", ""),
                history=[h["text"] for h in (ed.get("history", []) + add.get("history", []))],
                new_entries=[f"{e.get('date_filed')}: {e.get('description')}" for e in new_major][:40],
                docket_url=docket_url(c["courtlistener_docket"], c["title"]))
            if upd:
                add = {"through": today, "written": today,
                       "overview": upd.get("overview") or add.get("overview"),
                       "history": add.get("history", []) + upd.get("history", [])}
                ai["cases"][c["id"]] = add

        def src(key_or_obj):
            o = srcs.get(key_or_obj) if isinstance(key_or_obj, str) else key_or_obj
            return {**o, "url": fix_cl_url(o["url"], o.get("name") or c["title"])} if isinstance(o, dict) and o.get("url") else o

        history = [{"date": h["date"], "text": h["text"], "source": src(h["src"])} for h in ed.get("history", [])]
        history += add.get("history", [])
        out.append({
            "id": c["id"], "court": c["court"], "court_name": c["court_name"], "title": c["title"],
            "docket_number": c["docket_number"], "judge": c.get("judge"), "tz": c.get("tz", "America/New_York"),
            "links": {"docket": docket_url(newest, c["title"])},
            "related": [{**r, "url": fix_cl_url(r["url"], r.get("docket", ""))} if r.get("url") else r
                        for r in c.get("related", [])],
            "status_note": c.get("status_note"),      # e.g. "district case stayed; en banc decision pending"
            "listen": listen,
            **parsed,
            "brief": {
                "overview": add.get("overview") or ed.get("overview"),
                "question_plain": ed.get("question_plain"),
                "why_it_matters": [{"text": w["text"], "source": src(w["src"])} for w in ed.get("why_it_matters", [])],
                "history": sorted(history, key=lambda h: h["date"]),
                "through": add.get("through") or ed.get("through"),
                "author": "Claude (AI)",
            },
            "updated": today if entries else prev.get("updated"),
            "stale": not entries,              # this run couldn't reach the docket; data is from `updated`
        })
    (TOOLS / "district_ai.json").write_text(json.dumps(ai, indent=1, ensure_ascii=False))
    (DATA / "district.json").write_text(json.dumps({
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "cases": out},
        indent=1, ensure_ascii=False))
    print(f"wrote {len(out)} district case(s)")
    stale = [c["title"] for c in out if c["stale"]]
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("### District cases\n\n")
            for c in out:
                f.write(f"- {'⚠️ NOT refreshed' if c['stale'] else '✅ refreshed'}: {c['title']} "
                        f"({len(c['recent'])} recent entries, newest {c['recent'][0]['date'] if c['recent'] else '—'})\n")
            for m in failures:
                f.write(f"\n> {m}\n")
    if stale:
        print(f"::error title=District cases::Could not refresh {len(stale)} of {len(out)} case(s): {'; '.join(stale)}")


if __name__ == "__main__":
    main()
