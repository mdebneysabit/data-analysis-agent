-- Demo sales warehouse for the data analysis agent.
-- Owned by the admin role. The agent queries it as the read-only role `analyst_ro`
-- (created in seed.py), with row-level security by region.

DROP SCHEMA IF EXISTS sales CASCADE;
CREATE SCHEMA sales;

CREATE TABLE sales.regions (
    region_id   int PRIMARY KEY,
    name        text NOT NULL,          -- e.g. 'North America'
    code        text NOT NULL UNIQUE    -- e.g. 'NA'
);

CREATE TABLE sales.customers (
    customer_id int PRIMARY KEY,
    name        text NOT NULL,
    email       text NOT NULL,          -- PII: blocked for the agent
    segment     text NOT NULL CHECK (segment IN ('Enterprise', 'SMB', 'Consumer')),
    region_id   int NOT NULL REFERENCES sales.regions,
    signup_date date NOT NULL
);

CREATE TABLE sales.products (
    product_id  int PRIMARY KEY,
    name        text NOT NULL,
    category    text NOT NULL,
    unit_price  numeric(10,2) NOT NULL, -- list price, USD
    unit_cost   numeric(10,2) NOT NULL  -- cost to us, USD
);

CREATE TABLE sales.orders (
    order_id    int PRIMARY KEY,
    customer_id int NOT NULL REFERENCES sales.customers,
    region_id   int NOT NULL REFERENCES sales.regions,
    order_date  date NOT NULL,
    status      text NOT NULL CHECK (status IN ('completed', 'cancelled', 'refunded')),
    channel     text NOT NULL CHECK (channel IN ('web', 'store', 'partner'))
);

CREATE TABLE sales.order_items (
    order_item_id int PRIMARY KEY,
    order_id      int NOT NULL REFERENCES sales.orders,
    product_id    int NOT NULL REFERENCES sales.products,
    quantity      int NOT NULL CHECK (quantity > 0),
    unit_price    numeric(10,2) NOT NULL, -- price actually charged per unit before discount
    discount      numeric(4,3) NOT NULL DEFAULT 0 CHECK (discount >= 0 AND discount < 1)
);

CREATE TABLE sales.monthly_targets (
    region_id      int NOT NULL REFERENCES sales.regions,
    month          date NOT NULL,          -- first day of the month
    revenue_target numeric(12,2) NOT NULL, -- USD
    PRIMARY KEY (region_id, month)
);

CREATE INDEX ON sales.orders (order_date);
CREATE INDEX ON sales.orders (customer_id);
CREATE INDEX ON sales.orders (region_id);
CREATE INDEX ON sales.order_items (order_id);
CREATE INDEX ON sales.order_items (product_id);
CREATE INDEX ON sales.customers (region_id);
