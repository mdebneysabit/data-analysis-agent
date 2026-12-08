"""Deterministic sample retail files for the uploaded-file golden questions.

    ../.venv/bin/python -m evals.sample_files            # writes backend/evals/sample_files/

store_orders.csv      2,000 orders in 2025: store, region, channel, category, product, units,
                      unit_price, discount_pct (blank on ~8% of rows), revenue, customer_email (PII)
store_returns.xlsx    sheet "Returns": a title row and a blank row above the header (like a real
                      report export); sheet "Stores": store details
"""
from __future__ import annotations

import csv
import datetime as dt
import random
from pathlib import Path

from openpyxl import Workbook

DEFAULT_DIR = Path(__file__).parent / "sample_files"

STORES = [  # store, region, city, opened, size_sqm
    ("Harbour Point", "North", "Leeds", dt.date(2016, 4, 1), 1200),
    ("Mill Lane", "North", "York", dt.date(2019, 9, 14), 850),
    ("Riverside", "South", "Bristol", dt.date(2012, 3, 3), 1500),
    ("Old Market", "South", "Bath", dt.date(2021, 6, 20), 640),
    ("Canal Street", "East", "Norwich", dt.date(2018, 11, 2), 980),
    ("Station Road", "West", "Cardiff", dt.date(2023, 2, 27), 720),
]
PRODUCTS = [  # category, product, unit_price
    ("Furniture", "Oak desk", 249.0), ("Furniture", "Task chair", 139.0), ("Furniture", "Bookshelf", 89.0),
    ("Lighting", "Floor lamp", 59.0), ("Lighting", "Desk lamp", 29.0),
    ("Textiles", "Wool rug", 119.0), ("Textiles", "Linen curtains", 45.0), ("Textiles", "Cushion set", 22.0),
    ("Kitchen", "Cast iron pan", 39.0), ("Kitchen", "Knife block", 75.0),
]
REASONS = ["Damaged", "Wrong size", "Changed mind", "Late delivery", "Faulty"]


def build(dest: Path = DEFAULT_DIR) -> list[Path]:
    rng = random.Random(7)
    dest.mkdir(parents=True, exist_ok=True)
    orders = []
    for i in range(1, 2001):
        store = rng.choices(STORES, weights=[5, 3, 6, 2, 4, 2])[0]
        category, product, price = rng.choice(PRODUCTS)
        day = dt.date(2025, 1, 1) + dt.timedelta(days=rng.randrange(365))
        units = rng.choice([1, 1, 1, 2, 2, 3, 4])
        discount = None if rng.random() < 0.08 else rng.choice([0, 0, 0, 5, 10, 15, 20])
        revenue = round(units * price * (1 - (discount or 0) / 100), 2)
        channel = rng.choices(["In store", "Online", "Click & collect"], weights=[5, 4, 1])[0]
        orders.append({"order_id": 10000 + i, "order_date": day.isoformat(), "store": store[0], "region": store[1],
                       "channel": channel, "category": category, "product": product, "units": units,
                       "unit_price": f"{price:.2f}", "discount_pct": "" if discount is None else discount,
                       "revenue": f"{revenue:.2f}", "customer_email": f"customer{rng.randrange(1, 700)}@example.com"})

    csv_path = dest / "store_orders.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(orders[0]))
        w.writeheader()
        w.writerows(orders)

    wb = Workbook()
    ws = wb.active
    ws.title = "Returns"
    ws.append(["Returns report, FY2025 (exported from the store system)"])
    ws.append([])
    ws.append(["return_id", "order_id", "return_date", "reason", "refund_amount"])
    returned = rng.sample(orders, 160)  # each order returned at most once
    for n, o in enumerate(sorted(returned, key=lambda o: o["order_id"]), start=1):
        when = dt.date.fromisoformat(o["order_date"]) + dt.timedelta(days=rng.randrange(1, 30))
        full = float(o["revenue"])
        refund = full if rng.random() < 0.8 else round(full / 2, 2)
        ws.append([f"R{n:04d}", o["order_id"], dt.datetime.combine(when, dt.time()), rng.choice(REASONS), refund])
    st = wb.create_sheet("Stores")
    st.append(["store", "city", "opened", "size_sqm"])
    for name, _region, city, opened, size in STORES:
        st.append([name, city, dt.datetime.combine(opened, dt.time()), size])
    xlsx_path = dest / "store_returns.xlsx"
    wb.save(xlsx_path)
    return [csv_path, xlsx_path]


if __name__ == "__main__":
    for p in build():
        print(p)
