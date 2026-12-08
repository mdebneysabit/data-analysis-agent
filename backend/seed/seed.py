"""Create the demo sales warehouse, the read-only role and row-level security.

Deterministic: the same seed always produces the same data, so golden-question
answers do not change between runs.

    cd backend && ../.venv/bin/python -m seed.seed
"""
from __future__ import annotations

import random
from datetime import date, timedelta
from pathlib import Path

from app.config import settings
from app.db import admin_connect

SEED = 42
START = date(2024, 1, 1)
END = date(2025, 12, 31)

REGIONS = [(1, "North America", "NA"), (2, "Europe", "EMEA"), (3, "Asia Pacific", "APAC"), (4, "Latin America", "LATAM")]
REGION_WEIGHTS = [0.40, 0.30, 0.20, 0.10]
SEGMENTS = [("Enterprise", 0.15), ("SMB", 0.35), ("Consumer", 0.50)]
CHANNELS = [("web", 0.55), ("store", 0.30), ("partner", 0.15)]

PRODUCTS = [
    # name, category, list price, cost
    ("Laptop Pro 14", "Computers", 1899.00, 1300.00),
    ("Laptop Air 13", "Computers", 1199.00, 820.00),
    ("Desktop Tower", "Computers", 1499.00, 1010.00),
    ("Mini PC", "Computers", 649.00, 430.00),
    ("27in Monitor", "Displays", 429.00, 270.00),
    ("32in 4K Monitor", "Displays", 699.00, 450.00),
    ("Portable Monitor", "Displays", 249.00, 150.00),
    ("Wireless Mouse", "Accessories", 39.00, 14.00),
    ("Mechanical Keyboard", "Accessories", 129.00, 55.00),
    ("USB-C Dock", "Accessories", 199.00, 95.00),
    ("Webcam HD", "Accessories", 89.00, 38.00),
    ("Laptop Sleeve", "Accessories", 35.00, 9.00),
    ("Noise-Cancelling Headphones", "Audio", 349.00, 180.00),
    ("Wireless Earbuds", "Audio", 179.00, 80.00),
    ("Conference Speaker", "Audio", 279.00, 140.00),
    ("Office Suite (annual)", "Software", 99.00, 20.00),
    ("Security Suite (annual)", "Software", 79.00, 12.00),
    ("Design Studio (annual)", "Software", 599.00, 90.00),
    ("Cloud Backup 1TB (annual)", "Software", 119.00, 35.00),
    ("Extended Warranty 2y", "Services", 199.00, 60.00),
    ("Setup and Migration", "Services", 149.00, 70.00),
    ("Tablet 11", "Tablets", 799.00, 520.00),
    ("Tablet Mini", "Tablets", 499.00, 320.00),
    ("Stylus Pen", "Tablets", 99.00, 35.00),
]

FIRST = ["Acme", "Globex", "Initech", "Umbrella", "Stark", "Wayne", "Hooli", "Vandelay", "Wonka", "Soylent",
         "Cyberdyne", "Tyrell", "Nakatomi", "Oscorp", "Gringotts", "Monarch", "Aperture", "Pied Piper", "Massive", "Dunder"]
LAST = ["Labs", "Systems", "Group", "Holdings", "Partners", "Studio", "Works", "Retail", "Foods", "Logistics"]
PERSON_FIRST = ["Ana", "Ben", "Chen", "Dara", "Eli", "Fatima", "Goran", "Hana", "Ivan", "Jia", "Kofi", "Lena",
                "Mateo", "Nia", "Omar", "Priya", "Quinn", "Rosa", "Sami", "Tara", "Uma", "Victor", "Wei", "Yara", "Zane"]
PERSON_LAST = ["Smith", "Garcia", "Kim", "Nguyen", "Okafor", "Rossi", "Silva", "Tanaka", "Weber", "Khan", "Lopez", "Novak"]


def pick(rng: random.Random, pairs):
    names, weights = zip(*pairs)
    return rng.choices(names, weights=weights, k=1)[0]


def season(d: date) -> float:
    """Demand multiplier: growth over time, a Q4 peak and a summer dip."""
    months_since_start = (d.year - START.year) * 12 + d.month - 1
    growth = 1.0 + 0.02 * months_since_start
    month_factor = {11: 1.35, 12: 1.6, 7: 0.85, 8: 0.85, 1: 0.9}.get(d.month, 1.0)
    weekend = 0.8 if d.weekday() >= 5 else 1.0
    return growth * month_factor * weekend


def build(rng: random.Random):
    customers = []
    for cid in range(1, 2001):
        segment = pick(rng, SEGMENTS)
        if segment == "Consumer":
            name = f"{rng.choice(PERSON_FIRST)} {rng.choice(PERSON_LAST)}"
        else:
            name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        region_id = rng.choices([r[0] for r in REGIONS], weights=REGION_WEIGHTS, k=1)[0]
        signup = START - timedelta(days=365) + timedelta(days=rng.randint(0, 365 + 600))
        email = f"user{cid}@example.com"
        customers.append((cid, name, email, segment, region_id, signup))

    products = [(i + 1, *p) for i, p in enumerate(PRODUCTS)]
    by_segment = {s: [c for c in customers if c[3] == s] for s, _ in SEGMENTS}

    orders, items = [], []
    oid, iid = 0, 0
    d = START
    while d <= END:
        n_orders = int(rng.gauss(26, 4) * season(d))
        for _ in range(max(n_orders, 0)):
            segment = pick(rng, SEGMENTS)
            pool = [c for c in by_segment[segment] if c[5] <= d] or by_segment[segment]
            cust = rng.choice(pool)
            oid += 1
            status = rng.choices(["completed", "cancelled", "refunded"], weights=[0.90, 0.06, 0.04], k=1)[0]
            channel = pick(rng, CHANNELS) if segment != "Enterprise" else rng.choice(["partner", "web"])
            orders.append((oid, cust[0], cust[4], d, status, channel))
            n_lines = rng.choices([1, 2, 3, 4], weights=[0.5, 0.3, 0.15, 0.05], k=1)[0]
            for prod in rng.sample(products, n_lines):
                iid += 1
                qty_max = 20 if segment == "Enterprise" else (5 if segment == "SMB" else 2)
                qty = rng.randint(1, qty_max)
                discount = 0.0
                if segment == "Enterprise":
                    discount = rng.choice([0.05, 0.10, 0.15, 0.20])
                elif d.month in (11, 12) and rng.random() < 0.4:
                    discount = rng.choice([0.10, 0.15, 0.25])
                elif rng.random() < 0.1:
                    discount = 0.05
                items.append((iid, oid, prod[0], qty, prod[3], discount))
        d += timedelta(days=1)
    return customers, products, orders, items


RLS_AND_ROLE = """
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{ro}') THEN
    CREATE ROLE {ro} LOGIN;
  END IF;
END $$;
ALTER ROLE {ro} SET default_transaction_read_only = on;
ALTER ROLE {ro} SET statement_timeout = '{timeout}s';
REVOKE ALL ON SCHEMA public FROM {ro};
GRANT USAGE ON SCHEMA sales TO {ro};
GRANT SELECT ON sales.regions, sales.products, sales.orders, sales.order_items, sales.monthly_targets TO {ro};
-- Column-level grant: the PII column `email` is not granted.
GRANT SELECT (customer_id, name, segment, region_id, signup_date) ON sales.customers TO {ro};

-- Row-level security. The backend sets app.allowed_regions per request:
-- '*' for all regions, or a comma-separated list of region ids such as '2'.
CREATE OR REPLACE FUNCTION sales.region_allowed(r int) RETURNS boolean
LANGUAGE sql STABLE AS $f$
  SELECT CASE
           WHEN s = '*' THEN true
           WHEN s = ''  THEN false
           ELSE r = ANY (string_to_array(s, ',')::int[])
         END
  FROM (SELECT coalesce(current_setting('app.allowed_regions', true), '') AS s) AS setting
$f$;
GRANT USAGE ON SCHEMA sales TO {ro};
GRANT EXECUTE ON FUNCTION sales.region_allowed(int) TO {ro};

ALTER TABLE sales.customers ENABLE ROW LEVEL SECURITY;
ALTER TABLE sales.orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE sales.order_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE sales.monthly_targets ENABLE ROW LEVEL SECURITY;
CREATE POLICY region_rls ON sales.customers FOR SELECT TO {ro} USING (sales.region_allowed(region_id));
CREATE POLICY region_rls ON sales.orders FOR SELECT TO {ro} USING (sales.region_allowed(region_id));
CREATE POLICY region_rls ON sales.monthly_targets FOR SELECT TO {ro} USING (sales.region_allowed(region_id));
CREATE POLICY region_rls ON sales.order_items FOR SELECT TO {ro}
  USING (EXISTS (SELECT 1 FROM sales.orders o WHERE o.order_id = order_items.order_id));
"""


def main() -> None:
    rng = random.Random(SEED)
    customers, products, orders, items = build(rng)

    # Monthly targets: last year's actual completed revenue per region-month times 1.15 (2025)
    # and a flat plan for 2024.
    price = {p[0]: p[3] for p in products}
    order_region = {o[0]: (o[2], o[3], o[4]) for o in orders}
    actual: dict[tuple[int, date], float] = {}
    for it in items:
        region, d, status = order_region[it[1]]
        if status != "completed":
            continue
        key = (region, date(d.year, d.month, 1))
        actual[key] = actual.get(key, 0.0) + it[3] * it[4] * (1 - it[5])
    targets = []
    for (region, month), revenue in sorted(actual.items()):
        if month.year == 2024:
            targets.append((region, month, round(revenue * rng.uniform(0.9, 1.1), -2)))
            nxt = date(2025, month.month, 1)
            targets.append((region, nxt, round(revenue * 1.15, -2)))

    schema_sql = (Path(__file__).parent / "schema.sql").read_text()
    with admin_connect() as conn:
        conn.execute(schema_sql)
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO sales.regions VALUES (%s, %s, %s)", REGIONS)
            cur.executemany("INSERT INTO sales.products VALUES (%s, %s, %s, %s, %s)", products)
            with cur.copy("COPY sales.customers FROM STDIN") as cp:
                for row in customers:
                    cp.write_row(row)
            with cur.copy("COPY sales.orders FROM STDIN") as cp:
                for row in orders:
                    cp.write_row(row)
            with cur.copy("COPY sales.order_items FROM STDIN") as cp:
                for row in items:
                    cp.write_row(row)
            with cur.copy("COPY sales.monthly_targets FROM STDIN") as cp:
                for row in targets:
                    cp.write_row(row)
        conn.execute(RLS_AND_ROLE.format(ro=settings.readonly_user, timeout=settings.query_timeout_s))
        conn.execute("ANALYZE")
    print(f"seeded: {len(customers)} customers, {len(products)} products, "
          f"{len(orders)} orders, {len(items)} order items, {len(targets)} monthly targets")


if __name__ == "__main__":
    main()
