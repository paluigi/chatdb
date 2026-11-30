"""Shared fixtures: a small SQLite target database, settings factories, opt-in servers."""

import os
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from chatdb.config import DatabaseSettings, Settings

_SAMPLE_SCHEMA = """
CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE products (
    id INTEGER PRIMARY KEY,
    category_id INTEGER REFERENCES categories(id),
    name TEXT NOT NULL,
    price REAL NOT NULL
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    product_id INTEGER REFERENCES products(id),
    quantity INTEGER NOT NULL,
    ordered_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'shipped'))
);
CREATE TABLE order_tags (
    order_id INTEGER REFERENCES orders(id),
    tag_id INTEGER REFERENCES categories(id),
    note TEXT,
    PRIMARY KEY (order_id, tag_id)
);
CREATE VIEW shipped_orders AS SELECT * FROM orders WHERE status = 'shipped';
INSERT INTO categories VALUES (1, 'Widgets'), (2, 'Gadgets');
INSERT INTO products VALUES
    (1, 1, 'Small widget', 9.99),
    (2, 1, 'Large widget', 19.99),
    (3, 2, 'Gadget pro', 49.90);
INSERT INTO orders VALUES
    (1, 1, 3, '2025-01-15', 'shipped'),
    (2, 2, 1, '2025-02-20', 'pending'),
    (3, 3, 2, '2025-03-05', 'shipped');
"""


@pytest.fixture
def target_db_path(tmp_path):
    path = tmp_path / "target.db"
    connection = sqlite3.connect(path)
    try:
        connection.executescript(_SAMPLE_SCHEMA)
        connection.commit()
    finally:
        connection.close()
    return path


@pytest.fixture
def make_settings(tmp_path, target_db_path) -> Callable[..., Settings]:
    def _make(**overrides) -> Settings:
        values = {
            "database_url": f"sqlite:///{target_db_path}",
            "llm_base_url": "http://localhost:11434/v1",
            "llm_api_key": "not-needed",
            "llm_model": "test-model",
            "app_state_dir": tmp_path / "state",
            "metadata_dir": tmp_path / "metadata",
        }
        values.update(overrides)
        return Settings(**values)

    return _make


@pytest.fixture
def make_db_settings(tmp_path, target_db_path) -> Callable[..., DatabaseSettings]:
    """Database and metadata location only, as the metadata tools need them."""

    def _make(**overrides) -> DatabaseSettings:
        values = {
            "database_url": f"sqlite:///{target_db_path}",
            "metadata_dir": tmp_path / "metadata",
        }
        values.update(overrides)
        return DatabaseSettings(**values)

    return _make


# --- opt-in: real PostgreSQL / MySQL servers ------------------------------------
# Point the URL variables at scratch databases to run the ``server`` tests.

SERVERS = {"postgres": "CHATDB_TEST_POSTGRES_URL", "mysql": "CHATDB_TEST_MYSQL_URL"}
_SERVER_FIXTURES = Path(__file__).parent / "fixtures" / "servers"


def _statements(sql: str) -> Iterator[str]:
    """Fixture files keep one statement per line, each terminated by a newline."""
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    for chunk in body.split(";\n"):
        statement = chunk.strip()
        if statement:
            yield statement


@pytest.fixture(scope="session", params=list(SERVERS))
def server(request, tmp_path_factory) -> tuple[str, DatabaseSettings]:
    """``(dialect, settings)`` for a scratch server seeded with the probe schema.

    Skipped unless the matching URL variable is set, so the default run stays hermetic.
    """
    url = os.environ.get(SERVERS[request.param])
    if not url:
        pytest.skip(f"set {SERVERS[request.param]} to run against a real {request.param} server")

    admin = create_engine(url)
    try:
        with admin.begin() as connection:
            for statement in _statements((_SERVER_FIXTURES / f"{request.param}.sql").read_text()):
                connection.exec_driver_sql(statement)
    finally:
        admin.dispose()

    metadata_dir = tmp_path_factory.mktemp(f"metadata-{request.param}")
    return request.param, DatabaseSettings(database_url=url, metadata_dir=metadata_dir)
