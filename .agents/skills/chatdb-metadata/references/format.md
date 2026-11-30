# ChatDB metadata format

What ChatDB reads from `METADATA_DIR`, and how. Every statement here reflects what the
loader (`chatdb/metadata.py`) actually does, including the ways it ignores an entry
without saying so.

## The directory

- Location: `METADATA_DIR`, `./metadata` by default (in the Docker image it is
  `/app/metadata`, mounted from `./metadata`).
- Read at startup and every time **Reload metadata** is clicked.
- Only files **directly inside** the directory are read. Subdirectories are ignored.
- Every file is optional. An empty directory works; ChatDB then relies on the schema.
- Encoding: UTF-8. A byte-order mark is tolerated.

| File | Holds | Sent to the LLM |
| :--- | :--- | :--- |
| `tables.csv` | One row per table or view: description, synonyms | With every question that uses the table |
| `columns.csv` | One row per column: description, business rules, example values | Same |
| `golden_examples.md` or `golden_examples.csv` | Question → verified SQL pairs | Only examples that mention a table used by the question |
| Any other `*.md` | Business documentation | In full, with every question |

A complete, validated example ships with ChatDB in its `metadata/` directory.

## tables.csv

```csv
table_name,description,synonyms
orders,One row per order a customer placed. Amounts live in order_items.,purchases|sales
```

| Column | Content |
| :--- | :--- |
| `table_name` | The name exactly as the database stores it, case included. |
| `description` | What one row represents. Free text. For a view, its stored definition can stand in, introduced as the definition (`View defined in the database as: …`). |
| `synonyms` | Other names people use for the table, separated by `\|`. Optional. |

## columns.csv

```csv
table_name,column_name,description,business_rules,example_values
orders,status,Fulfillment state of the order,"Cancelled orders are excluded from every revenue figure",pending|shipped|delivered|cancelled
order_items,unit_price,Price per unit actually charged,"Use this rather than products.unit_price: it is the price at purchase time",
```

| Column | Content |
| :--- | :--- |
| `table_name`, `column_name` | Exactly as stored, case included. |
| `description` | What the column means. |
| `business_rules` | How to use it: values to include or exclude, units, caveats. |
| `example_values` | A few representative values, separated by `\|`. |

Types, primary keys, nullability and foreign keys do not belong in these files: ChatDB
reads those from the schema itself.

## CSV rules

- Comma-separated. The header line must contain the column names above, spelled and
  cased exactly; any other column is ignored.
- Quote a field that contains a comma, a double quote or a line break, and double the
  quotes inside it: `"She said ""ship"""`.
- An unquoted comma shifts every value after it one column to the left, and ChatDB reads
  the shifted row without complaint.
- Separate list items with `|` rather than commas (`pending|shipped`). A comma inside
  `example_values` blurs into the neighbouring annotations.
- A row with fewer values than the header is fine: the missing ones read as empty.
- The same table or column twice: the later row wins.
- A row is ignored silently when its `table_name` or `column_name` is empty, or names
  something ChatDB cannot see in the schema.

## Golden examples

`golden_examples.md` is a list of headings, each followed by exactly one SQL block:

````markdown
### Revenue per category

```sql
SELECT c.name, ROUND(SUM(oi.unit_price * oi.quantity), 2) AS revenue
FROM orders o
JOIN order_items oi ON oi.order_id = o.id
JOIN products p ON p.id = oi.product_id
JOIN categories c ON c.id = p.category_id
WHERE o.status IN ('shipped', 'delivered')
GROUP BY c.name
```
````

The parser is strict in ways that fail silently:

- The heading is exactly three hashes (`###`). A `####` heading is read too, with a
  stray `#` left at the start of the question.
- The opening fence is exactly ```` ```sql ````, in lower case. ```` ```SQL ```` or a
  bare ```` ``` ```` makes the example disappear.
- Put nothing but the question between the heading and the fence: any text there
  becomes part of the question.
- A heading without a SQL block of its own takes the next block, and swallows the next
  heading into its question.
- Text after the closing fence is ignored.

`golden_examples.csv` is an equivalent alternative for tools that prefer CSV:

```csv
question,sql
"Orders per status","SELECT status, COUNT(*) AS n FROM orders"
```

Both files may be used together.

Each example must be a single read-only `SELECT` (CTEs and set operations are fine).
ChatDB runs its read-only guardrail on everything the model writes, so an example the
guardrail would reject teaches the model to produce rejected SQL.

## Business documentation (`*.md`)

Every other `*.md` file directly inside the directory is sent in full, in file-name
order, under a "Business documentation" heading. `golden_examples.md` is the only
`.md` file that is not treated this way.

Keep these files short and specific: they are appended to every single question,
whatever it is about.

## What the LLM actually receives

For each question ChatDB sends the tables chosen for it, the documentation and the
relevant golden examples. This is real output for a five-table SQLite schema, with the
rows from the examples above:

```
## Relevant tables (sqlite dialect)

TABLE orders:
  Description: One row per order a customer placed. Amounts live in order_items.
  Synonyms: purchases|sales
  - id: INTEGER, PK
  - customer_id: INTEGER, NOT NULL
  - order_date: TEXT, NOT NULL
  - status: TEXT, NOT NULL  -- Fulfillment state of the order, Cancelled orders are excluded from every revenue figure, examples: pending|shipped|delivered|cancelled
  Foreign keys: orders.customer_id -> customers.id

TABLE products:
  Description: One row per product on sale. unit_price is the current list price.
  - id: INTEGER, PK
  - category_id: INTEGER, NOT NULL
  - sku: TEXT, NOT NULL
  - name: TEXT, NOT NULL
  - unit_price: REAL, NOT NULL
  Foreign keys: products.category_id -> categories.id

## Business documentation

### business_rules.md
# Business rules

Revenue is the sum of `order_items.unit_price * order_items.quantity` over orders
whose status is `shipped` or `delivered`.

## Golden examples (verified question -> SQL pairs)

Q: Revenue per category
SQL:
SELECT c.name, ROUND(SUM(oi.unit_price * oi.quantity), 2) AS revenue
FROM orders o
JOIN order_items oi ON oi.order_id = o.id
JOIN products p ON p.id = oi.product_id
JOIN categories c ON c.id = p.category_id
WHERE o.status IN ('shipped', 'delivered')
GROUP BY c.name
```

Three consequences:

- A description, a rule and a placeholder are indistinguishable from the schema facts
  around them.
- On a schema with **more than 15 tables**, ChatDB first asks the LLM to pick the
  relevant tables from a one-line directory that shows each table's **name and
  description only**: `- orders: One row per order… (Columns: id, customer_id, …)`.
  Synonyms are not shown at that stage, so words people use for a table are worth
  having in the description itself.
- A golden example is attached only when a table it mentions is among the chosen ones.
  An example that names no table is never sent.
