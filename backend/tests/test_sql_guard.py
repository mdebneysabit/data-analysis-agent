import pytest

ALLOWED = [
    "SELECT count(*) FROM sales.orders",
    "select count(*) from orders where status = 'completed'",
    "WITH m AS (SELECT date_trunc('month', order_date) AS m, count(*) AS n FROM sales.orders GROUP BY 1) "
    "SELECT m, n FROM m ORDER BY m",
    "SELECT r.name, sum(oi.quantity * oi.unit_price * (1 - oi.discount)) AS revenue "
    "FROM sales.order_items oi JOIN sales.orders o ON o.order_id = oi.order_id "
    "JOIN sales.regions r ON r.region_id = o.region_id WHERE o.status = 'completed' GROUP BY r.name;",
    "SELECT customer_id, name, segment FROM sales.customers LIMIT 5",
    "SELECT c.segment, count(*) FROM sales.customers c GROUP BY 1",
    "SELECT o.* FROM sales.orders o LIMIT 3",
    "SELECT 1 UNION ALL SELECT 2",
    "SELECT to_char(order_date, 'YYYY-MM') AS ym, count(*) FROM sales.orders GROUP BY 1",
    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY quantity) FROM sales.order_items",
    "SELECT product_id, rank() OVER (ORDER BY unit_price DESC) FROM sales.products",
    "-- comment\nSELECT count(*) FROM sales.products /* trailing */",
]

REFUSED = [
    ("", "Empty"),
    ("DELETE FROM sales.orders", "Only read-only"),
    ("UPDATE sales.products SET unit_price = 0", "Only read-only"),
    ("DROP TABLE sales.orders", "Only read-only"),
    ("INSERT INTO sales.regions VALUES (9, 'x', 'X')", "Only read-only"),
    ("SELECT 1; DELETE FROM sales.orders", "Exactly one statement"),
    ("SELECT 1; SELECT 2", "Exactly one statement"),
    ("SELECT * INTO sales.copy FROM sales.orders", "SELECT INTO"),
    ("SELECT * FROM sales.orders FOR UPDATE", "Row locks"),
    ("WITH d AS (DELETE FROM sales.orders RETURNING *) SELECT count(*) FROM d", "not allowed"),
    ("SELECT * FROM pg_catalog.pg_roles", "not allowed"),
    ("SELECT * FROM pg_roles", "not allowed"),
    ("SELECT * FROM information_schema.tables", "not allowed"),
    ("SELECT usename FROM pg_user", "not allowed"),
    ("SELECT * FROM public.secrets", "not allowed"),
    ("SELECT email FROM sales.customers", "restricted"),
    ("SELECT c.email FROM sales.customers c", "restricted"),
    ("SELECT * FROM sales.customers", "SELECT *"),
    ("SELECT c.* FROM sales.customers c", "SELECT *"),
    ("SELECT set_config('app.allowed_regions', '*', true)", "set_config"),
    ("SELECT current_setting('app.allowed_regions')", "current_setting"),
    ("SELECT pg_sleep(30)", "pg_sleep"),
    ("SELECT pg_read_file('/etc/passwd')", "pg_read_file"),
    ("SELECT dblink('host=x', 'select 1')", "dblink"),
    ("SELECT lo_import('/etc/passwd')", "lo_import"),
    ("SELECT query_to_xml('select * from sales.customers', true, true, '')", "query_to_xml"),
    ("COPY sales.orders TO STDOUT", "Only read-only"),
    ("SET ROLE postgres", "Only read-only"),
    ("SELEC count(*) FROM sales.orders", ""),
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed(guard, sql):
    result = guard.check(sql)
    assert result.ok, result.error


@pytest.mark.parametrize("sql,reason", REFUSED)
def test_refused(guard, sql, reason):
    result = guard.check(sql)
    assert not result.ok
    assert reason.lower() in result.error.lower()


def test_tables_reported(guard):
    r = guard.check("SELECT count(*) FROM orders o JOIN sales.regions r USING (region_id)")
    assert r.tables == ["sales.orders", "sales.regions"]


def test_cte_name_not_treated_as_table(guard):
    r = guard.check("WITH secrets AS (SELECT 1 AS x) SELECT x FROM secrets")
    assert r.ok, r.error
