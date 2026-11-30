-- Probe schema for the opt-in MySQL integration tests. Idempotent: safe to re-run.
DROP VIEW IF EXISTS shipped_orders;
DROP TABLE IF EXISTS order_items;
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS customers;
DROP TABLE IF EXISTS MixedCase;
CREATE TABLE customers (
    id INT AUTO_INCREMENT PRIMARY KEY,
    full_name VARCHAR(120) NOT NULL,
    email VARCHAR(255) NOT NULL,
    country_code CHAR(2) COMMENT 'ISO 3166-1 alpha-2 country code',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_customers_email (email)
) COMMENT='Registered customer accounts.';
CREATE TABLE orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    customer_id INT NOT NULL,
    status VARCHAR(20) NOT NULL,
    priority VARCHAR(10) NOT NULL,
    total_cents INT,
    CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id) REFERENCES customers (id),
    CONSTRAINT chk_orders_status CHECK (status IN ('pending', 'shipped', 'delivered', 'cancelled')),
    CONSTRAINT chk_orders_priority CHECK (priority IN ('low', 'high')),
    CONSTRAINT chk_orders_total CHECK (total_cents >= 0)
) COMMENT='One row per customer order header';
CREATE TABLE order_items (
    id INT AUTO_INCREMENT PRIMARY KEY,
    order_id INT NOT NULL,
    quantity INT NOT NULL,
    unit_price DECIMAL(10,2),
    CONSTRAINT fk_items_order FOREIGN KEY (order_id) REFERENCES orders (id),
    CONSTRAINT chk_items_quantity CHECK (quantity > 0)
);
CREATE VIEW shipped_orders AS SELECT o.id, o.customer_id, o.status FROM orders o WHERE o.status IN ('shipped', 'delivered');
CREATE TABLE MixedCase (Id INT PRIMARY KEY, SomeCol VARCHAR(50));
INSERT INTO customers (full_name, email, country_code) VALUES ('Ann', 'ann@example.com', 'IT'), ('Bob', 'bob@example.com', 'DE'), ('Cy', 'cy@example.com', 'IT');
INSERT INTO orders (customer_id, status, priority, total_cents) VALUES (1, 'shipped', 'high', 1999), (2, 'pending', 'low', 500);
