# Without the ChatDB commands

Use this path when you cannot run `uv run python -m chatdb.metadata_cli` — no ChatDB
checkout, no Python environment for it, or a database on another machine. It collects
the same facts with any database client, writes the files with a small script, and
validates them with the script shipped in this skill.

Do not rebuild the tools yourself. The rules in `SKILL.md` do not change: copy what the
database states, leave the rest empty, and ask the owner. ChatDB supports PostgreSQL,
MySQL and SQLite only.

## 1. Collect what the database states

Run the queries for your engine over a read-only connection. They read the catalog
only: nothing is written and no row data is read.

### PostgreSQL

Tables and views of the connection's default schema, with their comments. Materialized
views are left out because ChatDB does not see them.

```sql
SELECT c.relname AS table_name,
       CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'table' ELSE 'view' END AS kind,
       obj_description(c.oid, 'pg_class') AS comment
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p', 'v')
ORDER BY 1;
```

Columns of one table, with their comments. For a name that contains capitals, quote it
inside the string: `'"MixedCase"'::regclass`.

```sql
SELECT a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS data_type,
       NOT a.attnotnull AS nullable,
       col_description(a.attrelid, a.attnum) AS comment
FROM pg_attribute a
WHERE a.attrelid = 'orders'::regclass AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum;
```

Enum types with their labels, and the `CHECK` constraints:

```sql
SELECT t.typname AS type_name, e.enumlabel AS value
FROM pg_type t
JOIN pg_enum e ON e.enumtypid = t.oid
ORDER BY 1, e.enumsortorder;
```

```sql
SELECT conrelid::regclass AS table_name, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE contype = 'c' AND connamespace = current_schema()::regnamespace
ORDER BY 1;
```

### MySQL

```sql
SELECT TABLE_NAME AS table_name, TABLE_TYPE AS kind, TABLE_COMMENT AS comment
FROM information_schema.TABLES
WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE IN ('BASE TABLE', 'VIEW')
ORDER BY 1;
```

`TABLE_COMMENT` is the literal word `VIEW` for views; that is not a comment.

```sql
SELECT TABLE_NAME AS table_name, ORDINAL_POSITION, COLUMN_NAME AS column_name,
       COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, COLUMN_COMMENT AS comment
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = DATABASE()
ORDER BY TABLE_NAME, ORDINAL_POSITION;
```

```sql
SELECT tc.TABLE_NAME AS table_name, cc.CONSTRAINT_NAME, cc.CHECK_CLAUSE AS definition
FROM information_schema.CHECK_CONSTRAINTS cc
JOIN information_schema.TABLE_CONSTRAINTS tc
  ON tc.CONSTRAINT_SCHEMA = cc.CONSTRAINT_SCHEMA AND tc.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
WHERE cc.CONSTRAINT_SCHEMA = DATABASE()
ORDER BY 1;
```

### SQLite

```sql
SELECT type, name, sql FROM sqlite_master
WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'
ORDER BY name;
```

`sql` is the `CREATE` statement, which shows `CHECK` constraints, foreign keys and a
view's definition. For one table at a time, `PRAGMA table_info("orders")` lists the
columns and `PRAGMA foreign_key_list("orders")` the foreign keys. SQLite has no
comments.

## 2. Save the list of names

Write the result of this query to a file, one name per line (`schema.txt`). It is
exactly what ChatDB can see, and the validator uses it to catch a name that does not
match character for character.

### PostgreSQL

```sql
SELECT c.relname || '.' || a.attname AS name
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p', 'v')
ORDER BY 1;
```

### MySQL

```sql
SELECT CONCAT(TABLE_NAME, '.', COLUMN_NAME) AS name
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = DATABASE()
ORDER BY 1;
```

### SQLite

```sql
SELECT m.name || '.' || c.name AS name
FROM sqlite_master m
JOIN pragma_table_info(m.name) c
WHERE m.type IN ('table', 'view') AND m.name NOT LIKE 'sqlite_%';
```

## 3. Views

A view's name is not its definition. The definition is stored, so copy it (see *Views*
in `SKILL.md`); never infer one from the name.

### PostgreSQL

```sql
SELECT pg_get_viewdef('shipped_orders'::regclass);
```

### MySQL

```sql
SHOW CREATE VIEW shipped_orders;
```

The `Create View` column holds the definition. Its `DEFINER=…`, `ALGORITHM=…` and
`SQL SECURITY …` prefixes are server bookkeeping, not part of the definition.

### SQLite

```sql
SELECT name, sql FROM sqlite_master WHERE type = 'view' AND name NOT LIKE 'sqlite_%';
```

## 4. Turn constraints into value lists

The three engines print the same constraint, `status IN ('pending', 'shipped')`,
differently:

```
PostgreSQL   status::text = ANY (ARRAY['pending'::character varying, 'shipped'::character varying]::text[])
MySQL        (`status` in (_utf8mb4\'pending\',_utf8mb4\'shipped\'))
SQLite       status IN ('pending', 'shipped')
```

A plain list of literals for a single column states every value the column can hold:
copy those values into `example_values` as `pending|shipped`. The casts, the
`_utf8mb4` charset prefixes and the backslashes before the quotes are noise added by
the server, not part of the values.

Anything else is not a value list: a range such as `total_cents >= 0`, several
columns, a subquery. For a view, use its definition rather than the column's type — a
view can hold only part of what the type allows. Enum labels on PostgreSQL are a value
list in the same way: they are the full set, for a base table.

## 5. Read distinct values, only with the owner's agreement

Skip this unless the owner agreed (step 1 of the workflow). The values end up in the
prompt with every question.

```sql
SELECT COUNT(*) FROM (SELECT 1 FROM "orders" LIMIT 201) AS sample;
SELECT DISTINCT "status" FROM (SELECT "status" FROM "orders" LIMIT 10000) AS sample
LIMIT 11;
```

Quote every name with double quotes on PostgreSQL and SQLite (`"orders"`), and with
backticks on MySQL (`` `orders` ``): a double-quoted name is a string literal on
MySQL, so `"status"` there quietly returns the word `status`.

Record a column only when all of these hold:

- the first query returns at least 200 (the table is big enough for the count to mean
  something — in a six-row table every column has few values);
- the second returns at most 10 values, none of them `NULL`, each at most 100
  characters long.

Otherwise leave `example_values` empty. The values come from a slice of the table, so
they are examples, not a guaranteed complete list.

## 6. Write the files with a script

Write the CSV from the query results rather than by hand, so that names are copied
character for character and quoting is right. In Python:

```python
import csv

rows = [  # table, column, description, business_rules, example_values
    ("orders", "status", "", "", "pending|shipped"),
    ("orders", "total_cents", "", "", ""),
]
with open("metadata/columns.csv", "w", newline="", encoding="utf-8") as handle:
    writer = csv.writer(handle)
    writer.writerow(["table_name", "column_name", "description", "business_rules", "example_values"])
    writer.writerows(rows)
```

Leave `description` empty except for a comment copied from the database or a view's
definition, and leave `business_rules` and `synonyms` empty until the owner answers.
Keep the script and your notes next to `METADATA_DIR`, never inside it.

## 7. Validate

```
python3 validate_metadata.py /path/to/metadata --schema schema.txt
```

`validate_metadata.py` is in this skill's `scripts/` directory and needs nothing but
the standard library, so it can be copied to any machine. It reports everything that
needs no database: a wrong header, broken quoting, a row naming something outside the
schema list, placeholder text, a golden example that the parser or the guardrail would
reject, and files that do not belong in the directory. Exit code 0 means there are no
errors.

It cannot run golden examples or compare with the live schema. So once the files are
in place where ChatDB runs, run `check` there once, then have ChatDB reload its
metadata (sidebar button, or a restart). If a file cannot be read, an error banner
names it.
