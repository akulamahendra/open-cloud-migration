-- Sample source data for the OCM test environment (run on ocm-test-src-pg).
-- Exercises: serial ids, defaults, CHECK, UNIQUE, composite and foreign keys, indexes,
-- numeric/real/timestamptz/boolean/date/uuid/bytea, jsonb and text[] (type fallbacks),
-- a view and a sequence (listed in the Assessment_Report), about 330k rows.
BEGIN;
DROP VIEW IF EXISTS active_customers;
DROP TABLE IF EXISTS order_items, orders, products, customers CASCADE;

CREATE TABLE customers (
    id          serial PRIMARY KEY,
    public_id   uuid NOT NULL UNIQUE,
    email       varchar(200) NOT NULL UNIQUE,
    full_name   text NOT NULL,
    active      boolean NOT NULL DEFAULT true,
    signup_date date NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    status      varchar(20) NOT NULL CHECK (status IN ('new', 'active', 'closed'))
);
CREATE INDEX ix_customers_signup ON customers (signup_date);

CREATE TABLE products (
    id      integer PRIMARY KEY,
    sku     varchar(40) NOT NULL UNIQUE,
    name    text NOT NULL,
    price   numeric(10, 2) NOT NULL CHECK (price >= 0),
    weight  real,
    attrs   jsonb,
    tags    text[],
    picture bytea
);

CREATE TABLE orders (
    id          bigint PRIMARY KEY,
    customer_id integer NOT NULL REFERENCES customers (id),
    placed_at   timestamptz NOT NULL,
    total       numeric NOT NULL,
    note        varchar
);
CREATE INDEX ix_orders_customer ON orders (customer_id);
CREATE INDEX ix_orders_placed ON orders (placed_at);

CREATE TABLE order_items (
    order_id   bigint NOT NULL REFERENCES orders (id) ON DELETE CASCADE,
    line_no    smallint NOT NULL,
    product_id integer NOT NULL REFERENCES products (id),
    quantity   integer NOT NULL,
    PRIMARY KEY (order_id, line_no)
);

CREATE VIEW active_customers AS SELECT id, email FROM customers WHERE active;

INSERT INTO customers (public_id, email, full_name, active, signup_date, created_at, status)
SELECT md5('c' || i)::uuid, 'user' || i || '@example.com', 'Customer ' || i, i % 7 <> 0,
       date '2020-01-01' + (i % 1500), timestamptz '2020-01-01 00:00:00+00' + i * interval '17 minutes',
       (ARRAY['new', 'active', 'closed'])[1 + i % 3]
FROM generate_series(1, 50000) i;

INSERT INTO products
SELECT i, 'SKU-' || lpad(i::text, 6, '0'), 'Product ' || i, round((i % 500) * 1.37 + 0.99, 2),
       CASE WHEN i % 4 = 0 THEN NULL ELSE (i % 90) / 7.0 END,
       jsonb_build_object('color', (ARRAY['red', 'green', 'blue'])[1 + i % 3], 'size', i % 10),
       ARRAY['tag' || i % 5, 'tag' || i % 11], decode(md5(i::text), 'hex')
FROM generate_series(1, 2000) i;

INSERT INTO orders
SELECT i, 1 + (i * 7919) % 50000, timestamptz '2023-01-01 00:00:00+00' + i * interval '3 minutes 7.123456 seconds',
       round(((i * 31) % 100000) / 100.0, 2), CASE WHEN i % 10 = 0 THEN 'gift' END
FROM generate_series(1, 100000) i;

INSERT INTO order_items
SELECT o, l, 1 + (o * l * 13) % 2000, 1 + (o + l) % 5
FROM generate_series(1, 60000) o, generate_series(1, 3) l;
COMMIT;
ANALYZE;

SELECT 'customers' AS t, count(*) FROM customers UNION ALL
SELECT 'products', count(*) FROM products UNION ALL
SELECT 'orders', count(*) FROM orders UNION ALL
SELECT 'order_items', count(*) FROM order_items;
