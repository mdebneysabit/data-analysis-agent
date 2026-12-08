"""Project health for project managers: which projects may slip, and why; and one project's status facts.

Works on whatever the user uploaded, by recognising tables from their column names:
- projects    a project id, a status and a planned end date / deadline (client, name, start optional)
- timesheets  a project id, an hours column (several are added up) and a date or month
- invoices    a project id, a due date, a paid date and an amount
and on uploaded documents (meeting notes, reports), which are searched for blockers mentioning a project.

The rules are fixed and explainable: every warning says what was found, and the agent writes the
narrative around them. Restricted (suspected personal data) columns are never read.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

CLOSED = re.compile(r"(?i)^(completed?|closed|done|delivered|cancell?ed|finished|archived)$")
HOLD = re.compile(r"(?i)hold|paused|suspended")
RISK_WORDS = re.compile(
    r"(?i)\b(block(ed|er|ing)?|delay(ed|s)?|slip(ped|ping)?|waiting|risk(s|y)?|escalat\w*|behind|overdue|"
    r"not (yet )?(received|signed|approved|available)|dependenc\w*|stuck|late|postpone\w*|resign\w*|left the team)\b")

PATTERNS = {
    "project": [r"^project_?(id|code|no|number|ref)?$", r"^(proj|job)_?(id|code|no)?$"],
    "status": [r"^(project_)?status$", r"^state$", r"^stage$"],
    "planned_end": [r"planned_?(end|finish|completion)", r"^deadline", r"due_?date$", r"target_?(end|date)",
                    r"go_?live", r"^end_?date$"],
    "start": [r"start"],
    "client": [r"^client(_name)?$", r"^customer(_name)?$", r"^account$"],
    "name": [r"^(project_)?name$", r"^title$"],
    "period": [r"^month$", r"^week", r"(work|entry|log)_?date", r"^date$", r"period"],
    "hours": [r"hour", r"^hrs?$|_hrs$"],
    "due": [r"due"],
    "paid": [r"paid_?(date|on)", r"payment_?date", r"settled"],
    "amount": [r"amount", r"^total", r"value", r"^invoice_?total"],
    "issued": [r"issue", r"invoice_?date"],
}


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _find(cols: list[str], role: str, many: bool = False):
    hits = []
    for pat in PATTERNS[role]:
        for c in cols:
            if re.search(pat, c.lower()) and c not in hits:
                hits.append(c)
        if hits and not many:
            return hits[0]
    return hits if many else None


def detect(ws) -> dict[str, Any]:
    """Map the workspace's tables to projects / timesheets / invoices, using readable columns only."""
    found: dict[str, Any] = {}
    for table, info in ws.tables().items():
        blocked = set(info.get("restricted_columns", [])) - set(info.get("allowed_columns", []))
        cols = [c["name"] for c in info["profile"]["columns"] if c["name"] not in blocked]
        proj = _find(cols, "project")
        if not proj:
            continue
        hours = [c for c in _find(cols, "hours", many=True) or []
                 if info["profile"]["columns"] and _is_numeric(info, c)]
        if hours and "timesheets" not in found:
            found["timesheets"] = {"table": table, "project": proj, "hours": hours, "period": _find(cols, "period")}
            continue
        due, paid = _find(cols, "due"), _find(cols, "paid")
        if due and paid and "invoices" not in found:
            found["invoices"] = {"table": table, "project": proj, "due": due, "paid": paid,
                                 "amount": _find(cols, "amount"), "issued": _find(cols, "issued")}
            continue
        status, end = _find(cols, "status"), _find(cols, "planned_end")
        if status and end and "projects" not in found:
            found["projects"] = {"table": table, "project": proj, "status": status, "planned_end": end,
                                 "start": _find(cols, "start"), "client": _find(cols, "client"),
                                 "name": _find(cols, "name"), "columns": cols}
    return found


def _is_numeric(info, col) -> bool:
    c = next((x for x in info["profile"]["columns"] if x["name"] == col), None)
    return bool(c) and c["type"].upper().startswith(("BIGINT", "INTEGER", "DOUBLE", "DECIMAL", "FLOAT", "HUGEINT",
                                                       "SMALLINT", "TINYINT", "REAL", "UBIGINT", "UINTEGER"))


def _rows(ws, sql: str) -> list[tuple]:
    return ws.query(sql, 200_000, 30)[1]


def _date(v) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    return None


def _month_end(d: dt.date) -> dt.date:
    nxt = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return nxt - dt.timedelta(days=1)


def gather(ws, as_of: dt.date | None = None) -> dict[str, Any]:
    m = detect(ws)
    if "projects" not in m:
        return {"error": "No project list found. Upload a table with a project id, a status and a planned end date "
                         "or deadline (column names like project_id, status, planned_end_date)."}
    p = m["projects"]
    sel = [p["project"], p["status"], p["planned_end"]] + [c for c in (p["client"], p["name"], p["start"]) if c]
    projects = {}
    for r in _rows(ws, f"SELECT {', '.join(_q(c) for c in sel)} FROM {_q(p['table'])}"):
        rec = dict(zip(sel, r))
        pid = str(rec[p["project"]])
        projects[pid] = {"project": pid, "status": str(rec[p["status"]] or ""),
                         "planned_end": _date(rec[p["planned_end"]]) or _parse(rec[p["planned_end"]]),
                         "client": rec.get(p["client"]) if p["client"] else None,
                         "name": rec.get(p["name"]) if p["name"] else None}

    data_dates: list[dt.date] = []
    hours: dict[str, dict[dt.date, float]] = {}
    if "timesheets" in m and m["timesheets"]["period"]:
        t = m["timesheets"]
        total = " + ".join(f"coalesce({_q(h)}, 0)" for h in t["hours"])
        for pid, month, h in _rows(ws, f"SELECT {_q(t['project'])}, date_trunc('month', TRY_CAST({_q(t['period'])} AS DATE)), "
                                       f"sum({total}) FROM {_q(t['table'])} GROUP BY 1, 2"):
            if month is None:
                continue
            month = _date(month)
            hours.setdefault(str(pid), {})[month] = float(h or 0)
            data_dates.append(_month_end(month))
    invoices: dict[str, list[dict]] = {}
    if "invoices" in m:
        i = m["invoices"]
        cols = [i["project"], i["due"], i["paid"]] + [c for c in (i["amount"], i["issued"]) if c]
        for r in _rows(ws, f"SELECT {', '.join(f'TRY_CAST({_q(c)} AS DATE)' if c in (i['due'], i['paid'], i['issued']) else _q(c) for c in cols)} "
                           f"FROM {_q(i['table'])}"):
            rec = dict(zip(cols, r))
            inv = {"due": _date(rec[i["due"]]), "paid": _date(rec[i["paid"]]),
                   "amount": float(rec[i["amount"]] or 0) if i["amount"] else None,
                   "issued": _date(rec[i["issued"]]) if i["issued"] else None}
            invoices.setdefault(str(rec[i["project"]]), []).append(inv)
            data_dates += [d for d in (inv["paid"], inv["issued"]) if d]

    today = dt.date.today()
    if as_of is None:
        as_of = min(max(data_dates), today) if data_dates else today
    return {"map": m, "projects": projects, "hours": hours, "invoices": invoices, "as_of": as_of}


def _parse(v) -> dt.date | None:
    if v is None:
        return None
    try:
        return dt.date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _notes(ws, pid: str, limit: int = 8) -> list[dict]:
    """Passages from uploaded documents that mention the project id (not the client: a client can have several
    projects), in document order, so the latest meeting comes last."""
    hits = []
    pat = re.compile(rf"(?i)(?<![\w-]){re.escape(pid)}(?![\w])")
    for doc_id, doc in ws.documents().items():
        for psg in ws.passages(doc_id):
            if pat.search(psg["text"]) or pat.search(psg["heading"] or ""):
                hits.append({"doc": doc_id, "file": doc["filename"], "passage": psg["id"], "heading": psg["heading"],
                             "page": psg["page"], "text": psg["text"]})
    return hits[-limit:]


def _risk_sentences(text: str) -> list[str]:
    parts = (re.sub(r"^\s*([-*•]|\d+[.)])\s+", "", s).strip() for s in re.split(r"(?<=[.!?])\s+|\n", text))
    return [s for s in parts if s and RISK_WORDS.search(s)]


def assess(g: dict[str, Any], ws) -> list[dict[str, Any]]:
    as_of = g["as_of"]
    out = []
    for pid, pr in g["projects"].items():
        if CLOSED.match(pr["status"].strip()):
            continue
        warnings, facts = [], {}
        end = pr["planned_end"]
        if end:
            delta = (end - as_of).days
            if delta < 0:
                facts["days_late"] = -delta
                warnings.append({"severity": "high", "rule": "past_deadline",
                                 "reason": f"Planned to finish on {end:%d %b %Y}, {-delta} days ago, and still "
                                           f"marked {pr['status'] or 'open'}."})
            elif delta <= 30:
                facts["days_to_deadline"] = delta
                warnings.append({"severity": "medium", "rule": "deadline_soon",
                                 "reason": f"Planned end date {end:%d %b %Y} is {delta} days away."})
        if HOLD.search(pr["status"]):
            warnings.append({"severity": "medium", "rule": "on_hold", "reason": f"Status is {pr['status']}."})

        months = sorted(g["hours"].get(pid, {}).items())
        if g["hours"]:
            latest = max(mo for h in g["hours"].values() for mo in h)
            recent = sum(h for mo, h in months if mo > _shift(latest, -2))
            before = sum(h for mo, h in months if _shift(latest, -4) < mo <= _shift(latest, -2))
            facts["hours_last_2_months"], facts["hours_previous_2_months"] = round(recent, 1), round(before, 1)
            started_before = months and months[0][0] < latest
            if started_before and not any(mo == latest and h > 0 for mo, h in months):
                warnings.append({"severity": "medium", "rule": "no_recent_work",
                                 "reason": f"No hours logged in {latest:%B %Y}, the latest month in the timesheets."})
            elif before > 0 and recent < before * 0.6:
                drop = round((1 - recent / before) * 100)
                facts["hours_drop_pct"] = drop
                sev = "high" if (facts.get("days_to_deadline") is not None or facts.get("days_late")) else "medium"
                warnings.append({"severity": sev, "rule": "work_falling",
                                 "reason": f"Hours logged fell {drop}% in the last two months "
                                           f"({facts['hours_last_2_months']:g} vs {facts['hours_previous_2_months']:g})."})

        overdue = [i for i in g["invoices"].get(pid, []) if i["paid"] is None and i["due"] and i["due"] < as_of]
        if overdue:
            amount = round(sum(i["amount"] or 0 for i in overdue), 2)
            worst = max((as_of - i["due"]).days for i in overdue)
            facts.update(overdue_invoices=len(overdue), overdue_amount=amount, max_days_overdue=worst)
            warnings.append({"severity": "high" if worst > 90 else "medium", "rule": "overdue_invoices",
                             "reason": f"{len(overdue)} invoice{'s' if len(overdue) > 1 else ''} unpaid past the due "
                                       f"date ({amount:,.0f} in total; the oldest {worst} days overdue)."})

        seen = set()
        for n in reversed(_notes(ws, pid, limit=20)):          # latest notes first
            for sent in _risk_sentences(n["text"]):
                if len(seen) >= 3 or sent in seen:
                    break
                seen.add(sent)
                warnings.append({"severity": "medium", "rule": "documents_mention_risk",
                                 "reason": f"Mentioned as a risk or blocker in {n['file']}.",
                                 "source": {"doc": n["doc"], "file": n["file"], "passage": n["passage"],
                                            "quote": sent[:300]}})
        rag = "red" if any(w["severity"] == "high" for w in warnings) else "amber" if warnings else "green"
        out.append({"project": pid, "client": pr["client"], "name": pr["name"], "status": pr["status"],
                    "planned_end": pr["planned_end"].isoformat() if pr["planned_end"] else None,
                    "rag": rag, "warnings": warnings, "facts": facts})
    order = {"red": 0, "amber": 1, "green": 2}
    out.sort(key=lambda x: (order[x["rag"]], -len(x["warnings"]), x["project"]))
    return out


def _shift(month: dt.date, n: int) -> dt.date:
    y, mo = divmod(month.year * 12 + month.month - 1 + n, 12)
    return dt.date(y, mo + 1, 1)


def health(ws, as_of: dt.date | None = None) -> dict[str, Any]:
    g = gather(ws, as_of)
    if "error" in g:
        return g
    assessed = assess(g, ws)
    m = g["map"]
    return {"as_of": g["as_of"].isoformat(),
            "as_of_note": "The latest date found in the timesheets and invoices (or today, if earlier)."
            if as_of is None else "Given by the user.",
            "open_projects": len(assessed),
            "red": sum(a["rag"] == "red" for a in assessed), "amber": sum(a["rag"] == "amber" for a in assessed),
            "green": sum(a["rag"] == "green" for a in assessed),
            "at_risk": [a for a in assessed if a["rag"] != "green"],
            "data_used": {k: v["table"] for k, v in m.items()},
            "data_missing": [k for k in ("timesheets", "invoices") if k not in m] +
                            ([] if ws.has_documents() else ["documents (meeting notes, reports)"])}


def status(ws, project: str, as_of: dt.date | None = None) -> dict[str, Any]:
    g = gather(ws, as_of)
    if "error" in g:
        return g
    key = next((k for k in g["projects"] if k.lower() == project.strip().lower()), None)
    if key is None:
        return {"error": f"Project {project} not found. Some project ids: {', '.join(list(g['projects'])[:12])}."}
    pr = g["projects"][key]
    p = g["map"]["projects"]
    row = dict(zip(p["columns"], _rows(ws, f"SELECT {', '.join(_q(c) for c in p['columns'])} FROM {_q(p['table'])} "
                                           f"WHERE CAST({_q(p['project'])} AS VARCHAR) = '{key.replace(chr(39), chr(39) * 2)}'")[0]))
    assessed = next((a for a in assess({**g, "projects": {key: pr}}, ws)), None)
    months = sorted(g["hours"].get(key, {}).items())
    inv = g["invoices"].get(key, [])
    as_of = g["as_of"]
    billing = None
    if inv:
        billing = {"invoices": len(inv), "invoiced": round(sum(i["amount"] or 0 for i in inv), 2),
                   "paid": round(sum(i["amount"] or 0 for i in inv if i["paid"]), 2),
                   "unpaid": round(sum(i["amount"] or 0 for i in inv if not i["paid"]), 2),
                   "overdue": round(sum(i["amount"] or 0 for i in inv if not i["paid"] and i["due"] and i["due"] < as_of), 2)}
    return {"as_of": as_of.isoformat(), "project": {k: (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v)
                                                    for k, v in row.items()},
            "rag": assessed["rag"] if assessed else "closed",
            "warnings": assessed["warnings"] if assessed else [],
            "facts": assessed["facts"] if assessed else {},
            "work_by_month": [{"month": mo.isoformat()[:7], "hours": round(h, 1)} for mo, h in months[-4:]],
            "total_hours": round(sum(h for _, h in months), 1) if months else None,
            "billing": billing,
            "notes": [{**n, "text": n["text"][:700]} for n in _notes(ws, key)],
            "data_used": {k: v["table"] for k, v in g["map"].items()}}
