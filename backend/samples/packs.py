"""Bangladeshi industry sample packs: realistic, made-up data a user can load into a chat in one click.

Each pack writes its files once (deterministic seed) under var/samples/<pack>/ and lists example
questions the page offers after loading. All money is Bangladeshi taka (BDT). Company and client
names are invented; people are identified only by made-up IDs, emails at example.com, or
phone numbers that follow the Bangladeshi mobile format, so the PII lock has something to catch.

    ../.venv/bin/python -m samples.packs        # writes both packs and prints the paths
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import random
import zipfile
from pathlib import Path

from openpyxl import Workbook

from app.config import VAR_DIR

SAMPLES_DIR = VAR_DIR / "samples"
YEAR = 2025


def _day(rng: random.Random, weights: list[float]) -> dt.date:
    return dt.date(YEAR, 1, 1) + dt.timedelta(days=rng.choices(range(len(weights)), weights=weights)[0])


def _xlsx_date(d: dt.date | None):
    return dt.datetime.combine(d, dt.time()) if d else None


# ---- Retail & e-commerce ----------------------------------------------------------------------
DIVISIONS = {  # division: (share of orders, districts)
    "Dhaka": (0.38, ["Dhaka", "Gazipur", "Narayanganj", "Tangail", "Faridpur"]),
    "Chattogram": (0.20, ["Chattogram", "Cumilla", "Cox's Bazar", "Noakhali", "Feni"]),
    "Rajshahi": (0.09, ["Rajshahi", "Bogura", "Pabna", "Naogaon"]),
    "Khulna": (0.09, ["Khulna", "Jashore", "Kushtia", "Satkhira"]),
    "Sylhet": (0.08, ["Sylhet", "Moulvibazar", "Habiganj", "Sunamganj"]),
    "Rangpur": (0.06, ["Rangpur", "Dinajpur", "Kurigram", "Thakurgaon"]),
    "Mymensingh": (0.05, ["Mymensingh", "Jamalpur", "Netrokona", "Sherpur"]),
    "Barishal": (0.05, ["Barishal", "Patuakhali", "Bhola", "Pirojpur"]),
}
RETAIL_PRODUCTS = {  # category: [(product, price range in BDT)]
    "Clothing": [("Panjabi", (1200, 4500)), ("Saree", (1800, 9000)), ("Salwar kameez", (1500, 5500)),
                 ("T-shirt", (350, 900)), ("Jeans", (900, 2400))],
    "Electronics": [("Smartphone", (11000, 42000)), ("Wireless earbuds", (1200, 4500)), ("Power bank", (1100, 3200)),
                    ("32-inch LED TV", (14500, 26000))],
    "Groceries": [("Miniket rice 5 kg", (380, 460)), ("Soybean oil 5 L", (820, 920)), ("Red lentils 2 kg", (240, 300)),
                  ("Tea 400 g", (220, 290))],
    "Beauty & personal care": [("Face wash", (250, 750)), ("Hair oil", (180, 450)), ("Lipstick", (300, 1500)),
                               ("Sunscreen", (450, 1400))],
    "Home & kitchen": [("Rice cooker", (2200, 4800)), ("Pressure cooker", (1800, 3900)), ("Bedsheet set", (1100, 3200)),
                       ("Ceiling fan", (3200, 6500))],
}
PAYMENT_RETURN_RATE = {"Cash on delivery": 0.13, "bKash": 0.05, "Nagad": 0.06, "Card": 0.04}


def _retail_day_weights() -> list[float]:
    """Daily demand: Eid al-Fitr (31 Mar 2025) and Eid al-Adha (7 Jun) rushes, Pohela Boishakh, 11.11, winter."""
    w = []
    for i in range(365):
        d = dt.date(YEAR, 1, 1) + dt.timedelta(days=i)
        x = 1.0
        if dt.date(YEAR, 3, 8) <= d <= dt.date(YEAR, 3, 29):
            x = 2.6                                   # Eid al-Fitr shopping
        elif dt.date(YEAR, 3, 30) <= d <= dt.date(YEAR, 4, 5):
            x = 0.4                                   # Eid holidays: shops and couriers closed
        elif dt.date(YEAR, 4, 6) <= d <= dt.date(YEAR, 4, 13):
            x = 1.5                                   # Pohela Boishakh
        elif dt.date(YEAR, 5, 22) <= d <= dt.date(YEAR, 6, 5):
            x = 1.6                                   # Eid al-Adha
        elif d.month == 11 and 9 <= d.day <= 13:
            x = 2.0                                   # 11.11 online sale
        elif d.month in (12, 1):
            x = 1.15                                  # winter, weddings
        if d.weekday() == 4:
            x *= 1.2                                  # Friday
        w.append(x)
    return w


def build_retail(dest: Path) -> list[Path]:
    rng = random.Random(880)
    weights = _retail_day_weights()
    divisions = list(DIVISIONS)
    rows, monthly = [], {}
    for i in range(1, 6001):
        d = _day(rng, weights)
        division = rng.choices(divisions, weights=[DIVISIONS[v][0] for v in divisions])[0]
        district = rng.choice(DIVISIONS[division][1])
        eid = dt.date(YEAR, 3, 8) <= d <= dt.date(YEAR, 3, 29)
        category = rng.choices(list(RETAIL_PRODUCTS), weights=[6 if eid else 3, 2, 3, 2, 2])[0]
        product, (lo, hi) = rng.choice(RETAIL_PRODUCTS[category])
        channel = rng.choices(["Website", "Mobile app", "Facebook page", "Outlet"], weights=[3, 4, 3, 2])[0]
        payment = "Card" if channel == "Outlet" and rng.random() < 0.3 else (
            "bKash" if channel == "Outlet" else rng.choices(list(PAYMENT_RETURN_RATE), weights=[5, 3, 2, 1])[0])
        qty = rng.choices([1, 1, 1, 2, 2, 3], k=1)[0] if category != "Electronics" else 1
        unit = round(rng.uniform(lo, hi), -1)
        discount = round(qty * unit * rng.choice([0, 0, 0, 0.05, 0.1, 0.15]), -1)
        total = qty * unit - discount
        r = rng.random()
        status = "Cancelled" if r < 0.04 else "Returned" if r < 0.04 + PAYMENT_RETURN_RATE[payment] else "Delivered"
        if channel == "Outlet":
            delivery = ""
        else:
            base = 1 if division == "Dhaka" else 3 if division in ("Chattogram", "Khulna", "Rajshahi") else 4
            delivery = base + rng.choice([0, 0, 1, 1, 2]) + (3 if dt.date(YEAR, 3, 25) <= d <= dt.date(YEAR, 4, 6) else 0)
        phone = f"+880 1{rng.choice('3456789')}{rng.randrange(10)}{rng.randrange(10)}-{rng.randrange(1000000):06d}"
        rows.append({"order_id": f"BD25-{i:05d}", "order_date": d.isoformat(), "division": division,
                     "district": district, "channel": channel, "payment_method": payment, "category": category,
                     "product": product, "qty": qty, "unit_price_bdt": int(unit), "discount_bdt": int(discount),
                     "total_bdt": int(total), "delivery_days": delivery, "status": status, "customer_phone": phone})
        if status == "Delivered":
            key = (division, d.month)
            monthly[key] = monthly.get(key, 0) + total
    orders = dest / "orders_2025.csv"
    with open(orders, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    wb = Workbook()
    ws = wb.active
    ws.title = "Targets"
    ws.append(["Sales targets by division, 2025 (delivered orders, BDT)"])
    ws.append([])
    ws.append(["division", "month", "target_bdt"])
    for division in divisions:
        for m in range(1, 13):
            actual = monthly.get((division, m), 0)
            ws.append([division, dt.datetime(YEAR, m, 1), int(round(actual * rng.uniform(0.85, 1.2), -4))])
    targets = dest / "division_targets_2025.xlsx"
    wb.save(targets)
    return [orders, targets]


# ---- Software company -------------------------------------------------------------------------
COUNTRIES = {"Bangladesh": 45, "United States": 15, "United Kingdom": 10, "Germany": 6, "Japan": 6,
             "Australia": 5, "Canada": 5, "United Arab Emirates": 4, "Singapore": 4}
SECTORS = ["Fintech", "Telecom", "Garments & textiles", "E-commerce", "Healthcare", "Education", "Government",
           "Logistics"]
SERVICES = {"Custom software": (2_500_000, 30_000_000), "Mobile app": (1_200_000, 9_000_000),
            "QA & testing": (600_000, 4_000_000), "Support & maintenance": (800_000, 6_000_000),
            "Cloud & DevOps": (1_000_000, 8_000_000)}
TEAMS = {"Web": 18, "Mobile": 12, "QA": 10, "DevOps": 6, "Data": 6}


def build_software(dest: Path) -> list[Path]:
    rng = random.Random(1971)
    clients = {}
    for n in range(1, 41):
        country = rng.choices(list(COUNTRIES), weights=list(COUNTRIES.values()))[0]
        sector = rng.choice(SECTORS if country == "Bangladesh" else [s for s in SECTORS if s != "Government"])
        clients[f"Client {n:02d}"] = (country, sector)
    projects = []
    for i in range(1, 91):
        client = rng.choice(list(clients))
        country, sector = clients[client]
        service = rng.choice(list(SERVICES))
        lo, hi = SERVICES[service]
        start = dt.date(YEAR - 1, 7, 1) + dt.timedelta(days=rng.randrange(480))
        months = rng.choice([2, 3, 4, 6, 9, 12])
        planned = start + dt.timedelta(days=30 * months)
        end = planned + dt.timedelta(days=rng.choice([0, 0, 0, 7, 14, 30, 45, 75]))   # most projects run late a bit
        status = ("Completed" if end <= dt.date(YEAR, 12, 31) else "Ongoing") if rng.random() > 0.06 else "On hold"
        value = round(rng.uniform(lo, hi) * (1.35 if country != "Bangladesh" else 1), -4)
        pricing = rng.choices(["Fixed price", "Time & materials", "Retainer"],
                              weights=[4, 4, 2 if service == "Support & maintenance" else 1])[0]
        projects.append({"project_id": f"P-{1000 + i}", "client": client, "client_country": country, "sector": sector,
                         "service": service, "start_date": start.isoformat(), "planned_end_date": planned.isoformat(),
                         "end_date": end.isoformat() if status == "Completed" else "", "status": status,
                         "pricing": pricing, "contract_value_bdt": int(value), "team_size": rng.randint(2, 12),
                         "project_manager_email": f"pm{rng.randint(1, 14):02d}@example.com"})
    # Two projects the project-manager examples talk about: one already late and stalling, one due soon.
    as_of = dt.date(YEAR, 12, 31)
    ongoing = sorted((p for p in projects if p["status"] == "Ongoing"), key=lambda p: p["project_id"])
    late = next(p for p in ongoing if dt.date.fromisoformat(p["planned_end_date"]) < as_of - dt.timedelta(days=30))
    soon = next(p for p in ongoing if p is not late and dt.date.fromisoformat(p["planned_end_date"]) > as_of)
    soon["planned_end_date"] = (as_of + dt.timedelta(days=19)).isoformat()
    featured = {"late": late["project_id"], "soon": soon["project_id"]}

    proj_path = dest / "projects_2025.csv"
    with open(proj_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(projects[0]))
        w.writeheader()
        w.writerows(projects)

    def active(p, month_start):
        s = dt.date.fromisoformat(p["start_date"])
        e = dt.date.fromisoformat(p["end_date"]) if p["end_date"] else dt.date(YEAR + 1, 12, 31)
        return s <= month_start + dt.timedelta(days=27) and e >= month_start and p["status"] != "On hold"

    wb = Workbook()
    ts = wb.active
    ts.title = "Timesheets"
    ts.append(["month", "team", "employee_id", "project_id", "billable_hours", "non_billable_hours"])
    employees = [(team, f"E-{n:03d}") for team, count in TEAMS.items() for n in range(count)]
    employees = [(team, f"E-{i + 1:03d}") for i, (team, _) in enumerate(employees)]
    for m in range(1, 13):
        month = dt.date(YEAR, m, 1)
        live = [p for p in projects if active(p, month)]
        holiday = 0.75 if m in (4, 6) else 1.0      # Eid months: fewer working days
        for team, emp in employees:
            picks = rng.sample(live, k=min(len(live), rng.choice([1, 1, 2]))) if live else []
            total = rng.uniform(150, 172) * holiday
            bench = rng.uniform(0.08, 0.35) * (1.4 if team == "Data" else 1)
            for p in picks:
                share = 1 / len(picks)
                if p is late and m >= 11:
                    share *= 0.25                    # the late project stalls: blocked, people moved elsewhere
                ts.append([_xlsx_date(month), team, emp, p["project_id"], round(total * (1 - bench) * share, 1),
                           round(total * bench * share, 1)])

    inv = wb.create_sheet("Invoices")
    inv.append(["Invoice register FY2025: amounts in BDT (foreign invoices converted at the invoice date)"])
    inv.append([])
    inv.append(["invoice_no", "project_id", "issue_date", "due_date", "paid_date", "amount_bdt", "billed_in"])
    n = 0
    for p in projects:
        s = dt.date.fromisoformat(p["start_date"])
        e = dt.date.fromisoformat(p["end_date"]) if p["end_date"] else s + dt.timedelta(days=360)
        months = max(1, round((e - s).days / 30))
        per = p["contract_value_bdt"] / months
        foreign = p["client_country"] != "Bangladesh"
        for k in range(months):
            issue = s + dt.timedelta(days=30 * (k + 1))
            if issue.year != YEAR or p["status"] == "On hold" and k > 1:
                continue
            n += 1
            due = issue + dt.timedelta(days=30 if foreign else 45)
            lag = rng.choice([10, 20, 28, 35, 50, 75]) if foreign else rng.choice([20, 35, 45, 60, 90, 120])
            paid = issue + dt.timedelta(days=lag)
            unpaid = paid > dt.date(YEAR, 12, 31) or rng.random() < 0.07
            inv.append([f"INV-25-{n:04d}", p["project_id"], _xlsx_date(issue), _xlsx_date(due),
                        None if unpaid else _xlsx_date(paid), int(round(per * rng.uniform(0.95, 1.05), -2)),
                        "USD" if foreign else "BDT"])
    ops = dest / "operations_2025.xlsx"
    wb.save(ops)
    docs = _software_documents(dest, late, soon)
    (dest / "featured.json").write_text(json.dumps(featured))
    return [proj_path, ops, *docs]


def _write_docx(path: Path, blocks: list[tuple[str, str]]) -> None:
    """A minimal Word document: ('h1'|'h2'|'p', text) blocks. Opens in Word, LibreOffice and Google Docs."""
    from xml.sax.saxutils import escape
    body = []
    for kind, text in blocks:
        style = {"h1": "Heading1", "h2": "Heading2"}.get(kind)
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        rpr = '<w:rPr><w:b/><w:sz w:val="%d"/></w:rPr>' % (32 if kind == "h1" else 26) if style else ""
        body.append(f'<w:p>{ppr}<w:r>{rpr}<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>')
    doc = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
           + "".join(body) + '</w:body></w:document>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                   '</Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
                   '</Relationships>')
        z.writestr("word/document.xml", doc)


def _software_documents(dest: Path, late: dict, soon: dict) -> list[Path]:
    L, S = late["project_id"], soon["project_id"]
    ls = dt.date.fromisoformat(late["start_date"])
    le = dt.date.fromisoformat(late["planned_end_date"])
    mid = ls + (le - ls) / 2
    fmt = lambda d: f"{d:%d %B %Y}".lstrip("0")  # noqa: E731
    sow = dest / f"Statement_of_Work_{L}.docx"
    _write_docx(sow, [
        ("h1", f"Statement of Work: {L}, {late['service']} for {late['client']}"),
        ("p", f"This statement of work describes the {late['service'].lower()} project {L} for {late['client']} "
              f"({late['sector']}, {late['client_country']}). It is governed by the master services agreement "
              f"between the parties. Pricing model: {late['pricing']}."),
        ("h2", "1. Scope"),
        ("p", "In scope: a customer web portal with sign-up and login; an order and payment module with bKash and "
              "card payments; an admin dashboard for the client's operations team; and integration with the "
              "client's existing ERP through its REST API."),
        ("p", "Out of scope: data migration from the client's legacy system, native mobile apps, and hosting costs. "
              "Any of these can be added through a change request."),
        ("h2", "2. Milestones"),
        ("p", f"M1 Requirements and design sign-off: {fmt(ls + dt.timedelta(days=21))}."),
        ("p", f"M2 Portal and admin dashboard ready for testing: {fmt(mid)}."),
        ("p", f"M3 Payment and ERP integration complete: {fmt(le - dt.timedelta(days=30))}."),
        ("p", f"M4 User acceptance testing finished and go-live: {fmt(le)}."),
        ("h2", "3. Client responsibilities"),
        ("p", "The client will provide sandbox credentials for the payment gateway and ERP API access within 10 working "
              "days of M1, name a product owner who can approve designs within 3 working days, and supply test data. "
              "Delays in these items move the affected milestones by the same number of days."),
        ("h2", "4. Acceptance"),
        ("p", "Each milestone is accepted when the client's product owner signs the acceptance form, or 10 working days "
              "after delivery if no defects of severity 1 or 2 have been reported in writing."),
        ("h2", "5. Payment terms"),
        ("p", "30% of the contract value on signing, 30% on acceptance of M2, 30% on acceptance of M3 and 10% at "
              "go-live. Invoices are payable within 30 days for overseas clients and 45 days for clients in Bangladesh."),
        ("h2", "6. Change control"),
        ("p", "Changes to scope, timeline or cost need a written change request approved by both project managers "
              "before work starts. Each change request states the impact on milestones and fees."),
        ("h2", "7. Risks and assumptions"),
        ("p", "The plan assumes the ERP API is documented and stable, and that the client's payment gateway account "
              "is approved before M3. If either is late, go-live will slip."),
    ])
    notes = dest / "PM_meeting_notes_Nov-Dec_2025.md"
    notes.write_text(f"""# Weekly delivery meeting notes, November to December 2025

## 4 November 2025
Attendees: delivery head, project managers, QA lead.

### {L} ({late['client']})
- M2 accepted last week. The team started the payment and ERP integration.
- Risk: the client has not yet sent the payment gateway sandbox credentials promised in the SOW. Asked again by email.
- Action: PM to escalate to the client's product owner by 7 November.

### {S} ({soon['client']})
- On track. Sprint 6 demo went well; the client asked for Bangla labels on the customer screens.
- Action: PM to raise a change request for the Bangla labels.

## 18 November 2025

### {L} ({late['client']})
- Still blocked: no gateway credentials, and the ERP API returns errors for order sync. Two developers moved to other projects until this is fixed.
- Decision: hold M3 work on payments; continue only with admin dashboard fixes.
- Action: delivery head to call the client's IT manager this week.

### {S} ({soon['client']})
- Change request CR-014 sent to the client for Bangla labels and a bKash payment option.
- QA found 14 defects in sprint 7, none severity 1.

## 2 December 2025

### {L} ({late['client']})
- Gateway credentials received on 28 November, three weeks late. ERP order sync still failing; waiting for the client's vendor to fix their API.
- The planned go-live date has passed. Proposed new go-live: end of February 2026, to be agreed with the client.
- Action: PM to send a revised plan and update the risk register by 5 December.

### {S} ({soon['client']})
- CR-014 approved by the client. Adds about two weeks of work.
- Risk: with CR-014, the current planned end date is tight. QA capacity is shared with two other projects.
- Action: PM to confirm whether the go-live date moves or extra QA is added.

## 16 December 2025

### {L} ({late['client']})
- Client agreed to the revised plan in principle but has not signed the change to the timeline.
- Invoice for M3 is on hold until the integration is accepted.

### {S} ({soon['client']})
- Bangla labels done and in testing. bKash option in development, due 9 January.
- Decision: keep the go-live date; add one QA engineer from the bench for three weeks.
""", encoding="utf-8")
    cr = dest / f"Change_request_CR-014_{S}.txt"
    cr.write_text(f"""CHANGE REQUEST CR-014
Project: {S}, {soon['service']} for {soon['client']}
Raised: 18 November 2025      Approved by client: 1 December 2025

Requested change
Add Bangla labels to all customer-facing screens, and add bKash as a payment option at checkout.

Reason
The client's customers in Bangladesh asked for Bangla screens, and most of them pay through bKash.

Impact on schedule
About 10 working days of development and 4 working days of testing. The planned end date stays the same only if one more QA engineer joins for three weeks; otherwise the end date moves by two weeks.

Impact on cost
Fixed fee of BDT 6,80,000, invoiced on acceptance of the change.

Risks
bKash merchant approval for the client can take two to three weeks. If it is not approved in time, the bKash option goes live after the main release.
""", encoding="utf-8")
    return [sow, notes, cr]


PACKS = {
    "retail": {
        "title": "Retail & e-commerce",
        "blurb": "6,000 orders across all eight divisions in 2025: website, app, Facebook page and outlets; "
                 "cash on delivery, bKash, Nagad and card; Eid and 11.11 rushes. Plus monthly division targets.",
        "build": build_retail,
        "questions": [
            "Show monthly sales for 2025 as a chart. How big was the Eid al-Fitr rush?",
            "Which divisions beat their 2025 sales target, and by how much?",
            "Compare cash on delivery, bKash, Nagad and card: share of orders and return rate.",
            "Which districts wait longest for delivery?",
            "What are the top 10 products by sales, and which category do they belong to?",
        ],
    },
    "software": {
        "title": "Software company",
        "blurb": "90 projects for 40 local and overseas clients, a year of timesheets and invoices, plus a "
                 "statement of work, weekly meeting notes and a change request. Status reports, risks and documents.",
        "build": build_software,
        "questions": [
            "Which projects are at risk of slipping, and why?",
            "Write this week's status report for {late}.",
            "What does the statement of work for {late} say about acceptance and payment terms?",
            "What blockers and decisions came up in the project meetings in December?",
            "Write a status report for {soon}. Will change request CR-014 affect the deadline?",
        ],
    },
}


def pack_questions(pack_id: str, base: Path = SAMPLES_DIR) -> list[str]:
    """Example questions, with the pack's featured project ids filled in."""
    pack_files(pack_id, base)
    featured = base / pack_id / "featured.json"
    names = json.loads(featured.read_text()) if featured.exists() else {}
    return [q.format(**names) for q in PACKS[pack_id]["questions"]]


def pack_files(pack_id: str, base: Path = SAMPLES_DIR) -> list[Path]:
    """The pack's files, built on first use."""
    pack = PACKS[pack_id]
    dest = base / pack_id
    dest.mkdir(parents=True, exist_ok=True)
    marker = dest / ".built-v2"
    if not marker.exists():
        paths = pack["build"](dest)
        marker.write_text("\n".join(p.name for p in paths))
    return [dest / name for name in marker.read_text().split("\n")]


if __name__ == "__main__":
    for pid in PACKS:
        for p in pack_files(pid):
            print(p)
