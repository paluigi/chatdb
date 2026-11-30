---
name: chatdb-metadata
description: >-
  Set up, extend, validate or fill in the curated metadata ChatDB reads from a
  database's METADATA_DIR (tables.csv, columns.csv, golden_examples.md, business-rule
  .md files). Use whenever someone asks to bootstrap, generate, document, review or
  improve ChatDB metadata, hands over a database connection to "prepare this database
  for ChatDB", or wants to edit tables.csv, columns.csv or golden examples — even when
  the word "metadata" is not used. Fills in only what the database itself states and
  brings everything else to the owner as questions instead of guessing.
---

# ChatDB metadata

ChatDB answers questions about a database by sending an LLM the live schema **plus
everything in the metadata directory**, then running the SQL it writes. Every cell of
`tables.csv` and `columns.csv`, every golden example and every other `.md` file in that
directory is handed to that LLM as fact. Nothing checks it.

That makes a guessed description worse than a missing one. `orders` obviously holds
orders — but whether one row is an order or an order line, whether `total_cents` is
really in cents, and which `status` values count as a sale are stored nowhere in the
database. A confident guess there quietly steers every later answer, and nothing will
ever point at the metadata as the cause. An empty cell only costs some accuracy.

**Fill a cell only when its content is copied from the database or was given to you by
the owner. Leave everything else empty and ask.**

## What the database can and cannot tell you

| Field | Copy from the database | Ask the owner |
| :--- | :--- | :--- |
| `table_name`, `column_name` | Names, exactly as stored, case included | — |
| `description` | A comment stored on the table or column, verbatim. For a view, its stored definition | Everything else: what one row represents, what a column means |
| `example_values` | Enum labels, `CHECK (column IN (...))` lists, sampled values (once agreed) | What coded values stand for |
| `synonyms` | — | Every other name people use for the table |
| `business_rules` | — | All of it: which values count as what, exclusions, units, caveats |
| Golden examples | — | Confirmation that the result really answers the question |
| `*.md` documentation | — | All of it |

### Views

A view's name is not its definition: `upcoming_appointments` may filter on status and
never look at a date. The database stores the definition, so copying it is allowed where
guessing from the name is not.

- When the definition is short, put it in `description` as
  `View defined in the database as: …`, and fill `example_values` only where the
  definition itself fixes the values (a `WHERE status IN ('booked', 'confirmed')`).
- When it is long, leave `description` for the owner: the whole description is sent with
  every question.
- What a view is *for* is theirs to say. Raise any mismatch between its name and its
  definition as a question.

### "Obvious" is not a source

The database stores facts, not intentions. Each of these reads as a safe inference and
is still a guess:

| Tempting inference | Why it is a guess | Do this instead |
| :--- | :--- | :--- |
| `customers` → "Customers of the shop" | It could hold prospects, companies or contacts | Ask what one row represents |
| `total_cents` → "Total in cents" | Names go stale; the unit may have changed | Ask |
| `status` is `pending`/`shipped` → "shipped means done" | Meaning and grouping are business decisions | Ask which values to include or exclude, and for what |
| `created_at TIMESTAMP` → "in UTC" | A time zone is a convention, not a type | Ask |
| A column holding `0` and `1` → "boolean flag" | `0|1` is a fact; what it flags is not | Record the values, ask the meaning |
| Two tables look related → "join them on `customer_id`" | Only a declared foreign key is a fact | Put joins the schema does not declare in the documentation, once the owner confirms them |
| `cust_mst` → "Customer master" | A stored comment means exactly what it says | Copy stored comments character for character — no expanding, translating or tidying |
| A description found elsewhere, for a table with the same name | It was written for another database | Leave the cell empty and ask (ChatDB ships a demo metadata set; it describes the demo database only) |

A technical-looking name (`django_migrations`, `_audit_log`) does not make a table
irrelevant either: ask which tables to document.

### You may check; you may not infer

A claim about the *data* — a date column is stored as text in `YYYY-MM-DD` order, a code
column holds exactly four values — can be verified with a read-only query instead of
guessed. If you verify it, you may write down what you checked, and say so when you
report.

Two limits apply, and one question in step 1 settles both:

- Some data should not pass through a model at all. Know which tables and columns are
  off limits before your first query that returns rows. Reading the catalog is always
  fine.
- Reading a value is not being allowed to publish it. A value written into the metadata
  is sent to the LLM with every question from then on, so copying values from rows into
  a cell needs the owner's explicit yes.

If nobody can answer, the default is safe: read nothing but the catalog, and write no
values.

## Workflow

Run every command from the root of the ChatDB checkout. `DATABASE_URL` and
`METADATA_DIR` come from the environment or `.env` exactly as for the app;
`--database-url` and `--metadata-dir` override them. Ask for a read-only account if
you get a choice: nothing in this workflow needs to write.

### 1. Agree on four things before touching any file

- **Target and location.** Which database, and which directory is `METADATA_DIR`.
  ChatDB reflects a single schema, the connection's default one, so make sure that is
  the schema the owner means.
- **Existing work.** If `tables.csv` or `columns.csv` are already there they hold the
  owner's wording. `sync` only adds rows for tables and columns that have none yet;
  leave the rest as it is.
- **Priorities.** Above roughly twenty tables, ask which subject areas matter first.
  Nobody answers six hundred column questions in one sitting.
- **What you may read.** Ask once, before your first query that returns rows: *"I will
  run read-only queries to check facts and to test SQL. Are there tables or columns I
  must not read? And may I copy a few distinct values per column into the metadata?
  Those would be sent to the LLM with every question."* Without a clear yes to the
  second part, never pass `--sample-values`, and never write a value you read from a
  row into a cell.

### 2. Generate the skeleton

```bash
uv run python -m chatdb.metadata_cli sync --dry-run   # what ChatDB will see
uv run python -m chatdb.metadata_cli sync [--sample-values] [--exclude TABLE[.COLUMN]]...
```

This creates or extends `tables.csv` and `columns.csv` with one row per table and
column, views included: stored comments go into `description`, declared value lists go
into `example_values`, and `synonyms` and `business_rules` are left empty. Nothing is
invented, and no existing row is changed. For a view, add its definition yourself as
described under *Views*.

### 3. Get the open items

```bash
uv run python -m chatdb.metadata_cli check
```

It loads the metadata exactly as the app does and prints **errors** (entries ChatDB
ignores or misreads), **warnings**, and the **open items**: every table and column
still without a description. Fix every error before going on; exit code 1 means there
is at least one.

Trust `check`: `OK: 0 error(s)` means ChatDB will read exactly what is there. Checking
that again with scripts of your own adds nothing.

### 4. Bring the open items to the owner

- Go table by table, in the owner's order of priority, a few tables per message.
- Show what the database already states next to each question, so the owner can answer
  quickly.
- Ask neutrally. Offering a meaning to approve ("Customers of the shop?") turns your
  guess into their answer.
- Rules and synonyms are optional: ask for them once per table and accept "nothing
  special".

```
Table `orders`

  id           INTEGER  primary key
  customer_id  INTEGER  NOT NULL  → customers.id
  status       VARCHAR(20)         values: pending | shipped | delivered | cancelled
  priority     VARCHAR(10)         values: low | high
  total_cents  INTEGER

The database stores no comment on this table.

1. What does one row of `orders` represent?
2. What do `status`, `priority` and `total_cents` mean?
3. Any rules for using this table — values to include or exclude, units, caveats?
4. Other names people use for it?
```

### 5. Record the answers exactly as given

```bash
uv run python -m chatdb.metadata_cli set-table  --table orders --description "…" --synonyms "purchases|sales"
uv run python -m chatdb.metadata_cli set-column --table orders --column status --description "…" --business-rules "…"
```

- Write the owner's wording, not a tidied-up version of it. If they say "abandoned
  baskets, mostly", that is the description.
- If an answer is ambiguous or contradicts the database (a "date" that is an
  `INTEGER`), ask again rather than interpret.
- "I don't know" or "leave it" means leave the cell empty. That is a valid end state.

What good looks like — every rule below came from the owner; none of it could have been
derived:

```csv
table_name,description,synonyms
orders,One row per order a customer placed. Amounts live in order_items.,purchases|sales
```

```csv
table_name,column_name,description,business_rules,example_values
orders,status,Fulfillment state of the order,"Cancelled orders are excluded from every revenue figure",pending|shipped|delivered|cancelled
order_items,unit_price,Price per unit actually charged,"Use this rather than products.unit_price: it is the price at purchase time",
```

### 6. Write the business documentation (`*.md`)

- Write it from what the owner told you: metric definitions, which status counts as
  what, joins the schema does not declare, data caveats.
- Joins that follow declared foreign keys are already sent to the LLM automatically;
  documenting them again only adds length.
- Keep it short: the full text of every `.md` file is appended to every question
  (`check` warns past 12,000 characters). One topic per file, for example
  `business_rules.md` and `joins.md`.

### 7. Add golden examples only once they are verified

Golden examples reach the LLM labelled *verified*, and it imitates them — so a wrong
one teaches the wrong answer with authority. An example goes into `golden_examples.md`
only after all three of these:

1. You wrote SQL for a question the owner actually asks.
2. `check` accepts it: read-only, and it runs on the database. Test drafts on a scratch
   copy of the metadata directory (`check --metadata-dir /scratch/copy`), not on the
   real one.
3. **The owner has looked at the result and confirmed that it answers the question.**

Until then keep drafts outside `METADATA_DIR`, for example as `golden_examples.draft.md`
next to it, with a first line saying they are unconfirmed and why. Show the owner each
question with its result. If a term the question uses is undefined in the database —
what "revenue" adds up, which statuses count — say so and ask, instead of choosing.

### 8. Finish

- Run `check` until it reports `OK: 0 error(s)`. Fix the warnings, or explain them.
- Tell the owner what came from the database, what they supplied, and how many
  descriptions are still open (`check` prints the counts).
- Remind them to click **Reload metadata** in ChatDB's sidebar, or restart it, to load
  the changes.

## Editing rules

- Never put placeholder text in a cell (`TODO`, `TBD`, `<describe>`, `?`). ChatDB sends
  it to the LLM as the description. Not knowing is an empty cell.
- Keep nothing but metadata inside `METADATA_DIR`: every `.md` file there except
  `golden_examples.md` is sent to the LLM in full. Your questions, notes and scratch
  files belong next to the directory, not in it.
- Use the `set-table` / `set-column` commands for values: they quote commas, quotes and
  line breaks correctly. If you must edit a CSV by hand, read `references/format.md`
  first.
- Do not change ChatDB's code or settings. The metadata directory is the only thing you
  edit.

## When you are asked to guess

If the owner says "just fill something in, you can guess", keep the rule and make the
smallest ask instead:

> I can, but ChatDB shows these descriptions to its model as fact on every question, so
> a wrong guess would quietly skew the answers. Give me one line each for these five
> tables and I will handle everything else.

Then continue with whatever they do answer, and leave the rest empty.

## Without the commands

If you cannot run the ChatDB checkout (no Python, or a different machine), read
`references/without-the-cli.md`: the queries that collect the same facts with any
database client, how to write the files by hand, and `scripts/validate_metadata.py`, a
validator that needs nothing but the standard library. Do not rebuild the tools
yourself.

The exact file formats, including the ways ChatDB silently ignores an entry, are in
`references/format.md`.
