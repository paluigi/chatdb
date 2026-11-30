-- Probe schema for the opt-in PostgreSQL integration tests. Idempotent: safe to re-run.
DROP VIEW IF EXISTS shipped_orders;
DROP TABLE IF EXISTS order_items;
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS customers;
DROP TABLE IF EXISTS "MixedCase";
DROP SCHEMA IF EXISTS billing CASCADE;
DROP TYPE IF EXISTS order_status;
CREATE TYPE order_status AS ENUM ('pending', 'shipped', 'delivered', 'cancelled');
CREATE TABLE customers (
    id serial PRIMARY KEY,
    full_name varchar(120) NOT NULL,
    email varchar(255) NOT NULL UNIQUE,
    country_code char(2),
    created_at timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE customers IS 'Registered customer accounts.';
COMMENT ON COLUMN customers.country_code IS 'ISO 3166-1 alpha-2 country code';
CREATE TABLE orders (
    id serial PRIMARY KEY,
    customer_id integer NOT NULL REFERENCES customers(id),
    status order_status NOT NULL,
    priority varchar(10) NOT NULL CHECK (priority IN ('low', 'high')),
    total_cents integer CHECK (total_cents >= 0)
);
COMMENT ON TABLE orders IS 'One row per customer order header';
CREATE TABLE order_items (
    id serial PRIMARY KEY,
    order_id integer NOT NULL REFERENCES orders(id),
    quantity integer NOT NULL CHECK (quantity > 0),
    unit_price numeric(10,2)
);
CREATE TABLE "MixedCase" ("Id" integer PRIMARY KEY, "SomeCol" text);
CREATE VIEW shipped_orders AS SELECT o.id, o.customer_id, o.status FROM orders o WHERE o.status IN ('shipped', 'delivered');
CREATE SCHEMA billing;
CREATE TABLE billing.invoices (id serial PRIMARY KEY, amount numeric(12,2));
INSERT INTO customers (full_name, email, country_code) VALUES ('Ann', 'ann@example.com', 'IT'), ('Bob', 'bob@example.com', 'DE'), ('Cy', 'cy@example.com', 'IT');
INSERT INTO orders (customer_id, status, priority, total_cents) VALUES (1, 'shipped', 'high', 1999), (2, 'pending', 'low', 500);
