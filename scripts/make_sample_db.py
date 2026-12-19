"""Generate a deterministic sample SQLite database for local development and demos.

Usage (from the repository root):
    uv run python scripts/make_sample_db.py [--output data/sample_target.db]
"""

import argparse
import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE categories (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE products (
    id INTEGER PRIMARY KEY,
    category_id INTEGER NOT NULL REFERENCES categories(id),
    sku TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    unit_price REAL NOT NULL CHECK (unit_price >= 0)
);
CREATE TABLE customers (
    id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    country TEXT NOT NULL,
    signup_date TEXT NOT NULL
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    order_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'shipped', 'delivered', 'cancelled'))
);
CREATE TABLE order_items (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price REAL NOT NULL
);
CREATE INDEX idx_orders_customer ON orders(customer_id);
CREATE INDEX idx_order_items_order ON order_items(order_id);
CREATE INDEX idx_order_items_product ON order_items(product_id);
"""

CATEGORIES = ["Electronics", "Books", "Home & Garden", "Sports", "Toys"]
COUNTRIES = ["IT", "DE", "FR", "ES", "NL", "US"]
FIRST_NAMES = [
    "Alice",
    "Bruno",
    "Chiara",
    "David",
    "Elena",
    "Franco",
    "Greta",
    "Hans",
    "Iris",
    "Jonas",
]
LAST_NAMES = ["Rossi", "Bianchi", "Mueller", "Dupont", "Garcia", "De Vries", "Smith", "Ferrari"]
PRODUCT_WORDS = ["Compact", "Deluxe", "Pro", "Mini", "Classic", "Ultra", "Eco", "Premium"]
PRODUCT_NOUNS = {
    "Electronics": ["Headphones", "Charger", "Keyboard", "Webcam", "Speaker"],
    "Books": ["Cookbook", "Novel", "Guide", "Atlas", "Biography"],
    "Home & Garden": ["Lamp", "Planter", "Kettle", "Toolset", "Cushion"],
    "Sports": ["Yoga Mat", "Dumbbell", "Bottle", "Jump Rope", "Backpack"],
    "Toys": ["Puzzle", "Board Game", "Building Set", "Puppet", "Kite"],
}
STATUSES = ["pending", "shipped", "delivered", "delivered", "shipped", "cancelled"]


def populate(connection: sqlite3.Connection) -> None:
    rng = random.Random(42)
    today = date.today()

    categories = list(enumerate(CATEGORIES, start=1))
    connection.executemany("INSERT INTO categories (id, name) VALUES (?, ?)", categories)

    products = []
    product_id = 0
    for category_id, category_name in categories:
        for noun in PRODUCT_NOUNS[category_name]:
            for word in PRODUCT_WORDS:
                product_id += 1
                products.append(
                    (
                        product_id,
                        category_id,
                        f"SKU-{product_id:04d}",
                        f"{word} {noun}",
                        round(rng.uniform(4.5, 199.0), 2),
                    )
                )
    connection.executemany(
        "INSERT INTO products (id, category_id, sku, name, unit_price) VALUES (?, ?, ?, ?, ?)",
        products,
    )

    customers = []
    for i in range(1, 61):
        name = f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}"
        email = f"{name.lower().replace(' ', '.')}{i}@example.com"
        signup = today - timedelta(days=rng.randint(30, 1000))
        customers.append((i, name, email, rng.choice(COUNTRIES), signup.isoformat()))
    connection.executemany(
        "INSERT INTO customers (id, full_name, email, country, signup_date) VALUES (?, ?, ?, ?, ?)",
        customers,
    )

    orders = []
    order_items = []
    item_id = 0
    for order_id in range(1, 301):
        customer = rng.choice(customers)
        order_date = today - timedelta(days=rng.randint(0, 730))
        orders.append((order_id, customer[0], order_date.isoformat(), rng.choice(STATUSES)))
        for _ in range(rng.randint(1, 4)):
            product = rng.choice(products)
            item_id += 1
            order_items.append(
                (
                    item_id,
                    order_id,
                    product[0],
                    rng.randint(1, 5),
                    product[4],  # price at purchase time (no historical drift in the sample)
                )
            )
    connection.executemany(
        "INSERT INTO orders (id, customer_id, order_date, status) VALUES (?, ?, ?, ?)", orders
    )
    connection.executemany(
        "INSERT INTO order_items (id, order_id, product_id, quantity, unit_price) "
        "VALUES (?, ?, ?, ?, ?)",
        order_items,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path("data/sample_target.db"), help="Output database path"
    )
    args = parser.parse_args()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.output.exists():
        args.output.unlink()

    connection = sqlite3.connect(args.output)
    try:
        connection.executescript(SCHEMA)
        populate(connection)
        connection.commit()
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("categories", "products", "customers", "orders", "order_items")
        }
    finally:
        connection.close()

    print(f"Sample database written to {args.output}")
    for table, count in counts.items():
        print(f"  {table}: {count} rows")


if __name__ == "__main__":
    main()
