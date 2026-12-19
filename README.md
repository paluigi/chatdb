# ChatDB

Chat with your database: a single-container, self-hosted web app that answers
natural-language questions with **strictly read-only SQL**, and shows the result as a
preview table with an Excel (`.xlsx`) download.

## How it stays safe

Defense in depth — the LLM is never trusted:

1. **AST guardrail** (`src/chatdb/guardrail.py`): every generated query is
   parsed with [sqlglot](https://github.com/tobymao/sqlglot). Exactly one
   statement, root must be a `SELECT` (CTEs and set operations allowed), and a
   walk over the full AST rejects `INSERT`/`UPDATE`/`DELETE`/`DROP`/`ALTER`/
   `TRUNCATE`/`CREATE`/`GRANT`/`PRAGMA`/… — including anything hidden in
   subqueries or chained after a `;`.
2. **Database-level lock** (`db_target.py`): every pooled connection is forced
   read-only (`SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY` on
   PostgreSQL, `SET SESSION TRANSACTION READ ONLY` on MySQL,
   `PRAGMA query_only = ON` on SQLite) with a 30 s statement timeout.
3. **Row cap**: `MAX_RETURNED_ROWS` (default 5000) is injected or clamped into
   every query's `LIMIT`; the UI warns when the cap was hit.
4. **Privacy gate**: with `SEND_DATA_TO_LLM=false` (default) result rows never
   leave the database–server–browser triangle; the LLM only sees your question,
   schema context and the SQL it generated.

Both write protections are covered by tests against real PostgreSQL, MySQL and
SQLite servers (see [Development](#development)). What a `SELECT` may *read* is
governed by the database account: connect with one that can see only what you
are willing to have sent to the LLM as schema and shown in the browser.

## Quickstart (local)

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync                                  # create .venv from uv.lock
cp .env.example .env                     # then edit as needed
uv run python scripts/make_sample_db.py  # demo SQLite database in ./data
ollama pull qwen2.5-coder                # or point .env at another endpoint
uv run uvicorn chatdb.main:app --reload
```

Open http://127.0.0.1:8000 and ask e.g. *"What was the revenue per month in
2025?"* or *"Top 5 products by units sold"*.

## Docker

A prebuilt image for `linux/amd64` and `linux/arm64` is on Docker Hub:

```bash
docker pull paluigi/chatdb:v0.1.0
```

[`docker-compose.yml`](docker-compose.yml) is a complete deployment example: it
lists every setting ChatDB reads, the four required ones included.

```bash
uv run python scripts/make_sample_db.py  # demo SQLite database into ./data (needs Python and uv)
docker compose up                         # app on http://localhost:8000
```

Any setting can be overridden without editing the compose file, so secrets stay
out of it: set it in the shell, or in an env file passed with `--env-file`:

```bash
cat > .env.docker <<'EOF'   # only the settings you want to change; never commit it
LLM_BASE_URL=http://host.docker.internal:11434/v1   # Ollama on the host
LLM_MODEL=qwen2.5-coder
EOF
docker compose --env-file .env.docker up
```

Compose also picks up a plain `.env` next to it. Beware that one written for
running ChatDB directly on the host — as `.env.example` is — does not fit the
container unchanged: its `LLM_BASE_URL` points at `localhost`, which inside a
container is the container itself. That is why the example uses a separate file.

Two things to know when deploying:

- **No authentication.** Anyone who can reach the port can query the database. The
  compose file binds it to localhost; put a reverse proxy that authenticates in
  front of it before exposing it further, and connect with a database account that
  may read only what may be shown.
- **Ollama on the host.** Ollama listens on `127.0.0.1` by default, which a
  container cannot reach. Start it with `OLLAMA_HOST=0.0.0.0` (Ollama has no
  authentication, so keep that port behind a firewall), or point `LLM_BASE_URL` at
  a hosted endpoint.

To run an image built from this checkout instead of the published one:
`docker buildx build --load -t paluigi/chatdb:local .`, then change the `image`
line of the compose file (or replace it with `build: .`).

### Publishing a release

```bash
docker buildx build --platform linux/amd64,linux/arm64 \
    --build-arg VERSION=v0.1.0 \
    --build-arg REVISION="$(git rev-parse HEAD)" \
    -t paluigi/chatdb:v0.1.0 --push .
```

Building the ARM64 image on an x86 machine needs emulation, which Docker Desktop
has built in; on Linux follow Docker's multi-platform documentation to install it.

## Configuration (environment variables / `.env`)

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `DATABASE_URL` | **Yes** | — | Target DB: `postgresql+psycopg://…`, `mysql+pymysql://…` or `sqlite:///…`. |
| `LLM_BASE_URL` | **Yes** | — | Any OpenAI-compatible endpoint (OpenAI, Ollama, vLLM, LiteLLM…). |
| `LLM_API_KEY` | **Yes** | — | API key (`not-needed` for local endpoints). |
| `LLM_MODEL` | **Yes** | — | Model name, e.g. `qwen2.5-coder:32b`, `gpt-4o`. |
| `SEND_DATA_TO_LLM` | No | `false` | If `true`, preview rows are sent to the LLM for a natural-language summary. |
| `MAX_RETURNED_ROWS` | No | `5000` | Hard row cap enforced via AST `LIMIT` injection/clamping. |
| `PREVIEW_ROWS` | No | `25` | Rows rendered inline in the chat table. |
| `MAX_RETRIES` | No | `5` | Self-correction attempts on validation/execution failures. |
| `METADATA_DIR` | No | `./metadata` | Curated `.md`/`.csv` metadata directory (mount read-only in Docker). |
| `APP_STATE_DIR` | No | `./data` | Where `app_state.db` (chat history, cached results) persists. |

ChatDB reflects one schema: the connection's default one.

## Curated metadata (`METADATA_DIR`)

Schema introspection gives ChatDB the structure — tables, columns, types, primary
keys, foreign keys. The curated files give it the meaning: what a table holds,
which status counts as a sale, how "revenue" is defined. Everything in them is
sent to the LLM with each question, so it has to be right.

| File | Columns / format |
| :--- | :--- |
| `tables.csv` | `table_name,description,synonyms` |
| `columns.csv` | `table_name,column_name,description,business_rules,example_values` |
| `golden_examples.md` | `### Question` + a ` ```sql ` block per verified query (also `.csv` with `question,sql`) |
| other `*.md` | Business documentation: metric definitions, joins the schema does not declare… |

Files are re-read on demand: click **Reload metadata** in the sidebar, no restart
needed. On schemas with more than 15 tables a lightweight routing call first
selects the 10–15 relevant tables (plus FK-connected ones) before the full
context is assembled, keeping prompts small on large databases.

### Let an AI agent prepare it

The [`chatdb-metadata` skill](.agents/skills/chatdb-metadata/SKILL.md) walks an
agent through the whole job given nothing but a read-only connection to the
database. It fills in only what the database itself states — names, comments
stored in the database, declared value lists — and brings everything else to you
as questions, because a guessed description is sent to the LLM as fact. Agents
working in this repository pick the skill up automatically; for any other agent,
point it at the file.

The skill is built on three commands, which are just as usable by hand:

```bash
uv run python -m chatdb.metadata_cli sync     # one row per table and column, from the live schema
uv run python -m chatdb.metadata_cli check    # errors, warnings, and what only you can supply
uv run python -m chatdb.metadata_cli set-column --table orders --column status \
    --description "Fulfillment state of the order"
```

- `sync` creates or extends `tables.csv` and `columns.csv`. It never modifies a
  row that already exists, so it is also the way to pick up new tables and
  columns after the schema changes. With `--sample-values` it also reads distinct
  values from columns to fill `example_values`; those values are then sent to the
  LLM, so it is opt-in.
- `check` loads the metadata exactly as the app does. It reports entries ChatDB
  would ignore or misread (a misspelled table, placeholder text, a golden example
  its guardrail rejects), and lists every table and column still without a
  description.
- `set-table` / `set-column` write a value into one row with correct CSV quoting.

`DATABASE_URL` and `METADATA_DIR` are read from the environment or `.env`, as for
the app. The exact file formats are documented in the skill's
[format reference](.agents/skills/chatdb-metadata/references/format.md).

## Development

```bash
uv run pytest          # unit + web tests (LLM stubbed, SQLite fixtures)
uv run ruff check .    # lint
uv run black .         # format
```

The default test run is hermetic. To also run the tests against real PostgreSQL
and MySQL servers, point two variables at scratch databases (a small probe
schema is created there):

```bash
docker run --rm -d --name chatdb-pg -e POSTGRES_PASSWORD=verify -e POSTGRES_DB=shop \
    -p 127.0.0.1:55432:5432 postgres:16-alpine
docker run --rm -d --name chatdb-mysql -e MYSQL_ROOT_PASSWORD=verify -e MYSQL_DATABASE=shop \
    -p 127.0.0.1:53306:3306 mysql:8.4

export CHATDB_TEST_POSTGRES_URL='postgresql+psycopg://postgres:verify@127.0.0.1:55432/shop'
export CHATDB_TEST_MYSQL_URL='mysql+pymysql://root:verify@127.0.0.1:53306/shop'
uv run pytest
```

Layout: `src/chatdb/` — `config` (settings), `guardrail` (AST validation),
`db_target` (read-only engine + introspection), `db_state` (chat persistence),
`metadata` (hybrid context), `metadata_sync` / `metadata_check` /
`metadata_files` / `metadata_cli` (the metadata tools), `agent` (retry loop +
privacy gate), `main` (FastAPI + HTMX templates). Frontend is zero-build:
Pico.css + HTMX vendored under `src/chatdb/static/vendor/`.

## Notes & limits (MVP)

- Single-user internal tool: no authentication.
- Chat history and cached query results (for instant Excel export) live in
  `APP_STATE_DIR/app_state.db`; delete a chat to purge its cached rows.
