# Emergent Semantic Layer

Agents propose an ontology, a KPI registry, and a Cube manifest. Deterministic pipelines compile those into a warehouse. A person approves every proposal until there is calibration data.

Phase 0 built the control plane: a versioned artifact store, a review queue, tracing, and the debate specification. Phase 1 milestones are in [plan/PHASE_1.md](plan/PHASE_1.md). Phase 2, every vertical materialized, is in [plan/PHASE_2.md](plan/PHASE_2.md).

## Decisions

- The first pipeline is sales, plus shared foundation. The ontology debate seats every vertical on that run.
- Data is the Kaggle ERP seed dataset (adapter `erp_mtdd`). An Epicor adapter comes later.
- The platform is Google Cloud: BigQuery, dbt, Dagster, Cube, Superset, an MCP server, LangGraph agents, Langfuse, and Terraform. See [plan/DECISIONS.md](plan/DECISIONS.md).
- BI is Apache Superset in Phase 2. The SQL API stays something Power BI can also connect to.
- The debate framework is locked in [plan/DEBATE_FRAMEWORK.md](plan/DEBATE_FRAMEWORK.md), from the taxonomy in [arXiv:2607.26212](https://arxiv.org/html/2607.26212v1). The document is [specs/ontology_debate.json](specs/ontology_debate.json).
- The debate model is Gemma 4 26B A4B IT on Vertex AI MaaS, `google/gemma-4-26b-a4b-it-maas`, one model for every role. See [plan/DECISIONS.md](plan/DECISIONS.md).
- The service map and console steps are in [plan/CLOUD.md](plan/CLOUD.md).
- Terraform builds the Google Cloud deployment, then GitHub Actions deploys it with no stored key. See [SETUP.md](SETUP.md).

The project license is the MIT license in the GitHub repository `hrishkul/emergent-semantic-layer`. That repository currently holds the license only.

## Run locally

Postgres 16 with the pgvector extension (`pgvector/pgvector:pg16` in Compose), then:

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m esl.migrate
.venv/bin/uvicorn esl.app:app --host 127.0.0.1 --port 8091
```

`GET /health` returns `{"status": "ok"}`.

Compose (`compose.yaml`) adds MinIO and an OpenTelemetry collector for a later machine. The API defaults to a directory artifact store so it runs without either.

```bash
.venv/bin/ruff check src tests
.venv/bin/pytest
```

## Milestone 1: bronze pipeline

The Dagster job `bronze_erp_mtdd` downloads the pinned Kaggle dataset, lands it under `bronze/erp_mtdd/<extract id>/` in the artifact store (raw workbooks, one Parquet file per table, documentation sheets, manifest), creates BigQuery external tables over the Parquet files, and profiles the extract against its documentation. Design: [plan/PHASE_1.md](plan/PHASE_1.md).

```bash
.venv/bin/pip install -e ".[dev,pipeline]"
.venv/bin/python -m esl.pipeline
```

Without settings it writes to a local directory and skips BigQuery. Against Google Cloud, set the bucket variables from `plan/CLOUD.md`, plus `BQ_PROJECT`, after `gcloud auth application-default login`. With `ESL_API_URL` and `ESL_ACTOR`, the manifest and profile are submitted as `source_extract` and `source_profile` proposals. A rerun with the same data writes nothing and proposes nothing.

`dagster dev -m esl.pipeline.definitions` opens the Dagster UI. Compose runs the same UI on port 3000.

## Milestone 2: ontology, KPI registry, document index

`POST /artifacts` validates `ontology` and `kpi_registry` before storing them. The hand-written sales ontology and KPI registry are `specs/ontology_erp_mtdd.json` and `specs/kpi_registry_erp_mtdd.json`. Design: [plan/PHASE_1.md](plan/PHASE_1.md).

The schema workbook is indexed in Postgres (pgvector plus BM25). Embeddings are local (`BAAI/bge-small-en-v1.5` via the `index` extra). The debate model is separate: `google/gemma-4-26b-a4b-it-maas`.

```bash
.venv/bin/pip install -e ".[index]"
ERP_MTDD_DIR=/path/to/the/kaggle/version .venv/bin/python -m esl.corpus index
.venv/bin/python -m esl.corpus search "final order value"
```

`GET /search?q=final+order+value` returns the same passages.

## Milestone 3: debate

`python -m esl.panel` runs one cross-vertical debate on `google/gemma-4-26b-a4b-it-maas`. Round 1 claims are isolated. Round 2 critiques the verbatim claim list. The judge writes an ontology proposal and does not approve it. With `ESL_API_URL` and `ESL_ACTOR` set, the transcript and the proposal are submitted for review. The run stops at 15 minutes or $8.

## API

`POST /artifacts` stores a version, or returns the latest version with `existing: true` and status 200 when the bytes are unchanged. `kind` is `source_extract`, `source_profile`, `ontology`, `kpi_registry`, `cube_manifest`, `debate_transcript`, or `debate_spec`. A `debate_spec` must match the locked framework. An `ontology` must be the sales slice plus the shared foundation nodes, and a `kpi_registry` must name one measure per KPI. `GET /search` returns schema-workbook passages for a query.

`POST /proposals` opens a review. The only policy is `human_required`.

`POST /proposals/{id}/decision` records `approved` or `rejected` with an actor and a reason. A second decision is refused.

## Warehouse

`dbt/` is compiled from the approved ontology and KPI registry. Do not edit it by hand.

```bash
.venv-dbt/bin/python -m esl.compile build
```

To compile from the newest approved versions in the review queue instead of `specs/`:

```bash
.venv-dbt/bin/python -m esl.compile build --from-api http://127.0.0.1:8091
```

dbt pins protobuf below what Dagster needs, so it gets its own virtual environment:

```bash
python -m venv .venv-dbt && .venv-dbt/bin/pip install -e ".[warehouse]"
```

Build silver and gold in BigQuery with application-default credentials (run from `dbt/`):

```bash
BQ_PROJECT=<project> ../.venv-dbt/bin/dbt build --profiles-dir .
```

The same build on DuckDB, as CI runs it:

```bash
.venv-dbt/bin/python -m esl.compile bronze-parquet
```

```bash
cd dbt && ESL_DBT_TARGET=duckdb ../.venv-dbt/bin/dbt build --profiles-dir .
```

## Specs for review

The checked-in ontology and KPI registry are proposed like any other artifact. The newest approved version becomes the parent:

```bash
ESL_API_URL=http://127.0.0.1:8091 .venv/bin/python -m esl.propose ontology specs/ontology_erp_mtdd_v2.json
```

```bash
ESL_API_URL=http://127.0.0.1:8091 .venv/bin/python -m esl.propose kpi_registry specs/kpi_registry_erp_mtdd_v2.json
```

One vertical of the dbt project builds on its own, with what it reads from: `dbt build -s +tag:finance`.

## Serving: Cube and Superset

`cube/` is compiled from the same specs. Do not edit it by hand:

```bash
.venv/bin/python -m esl.cube build
```

Propose the manifest for review:

```bash
ESL_API_URL=http://127.0.0.1:8091 .venv/bin/python -m esl.cube submit
```

Cube over BigQuery and Superset (needs `gcloud auth application-default login`, and silver and gold built):

```bash
BQ_PROJECT=<project> docker compose --profile serving up -d --build cube superset
```

Or over the DuckDB gold from the dbt build above:

```bash
docker compose --profile serving-duckdb up -d --build cube-duckdb superset
```

Then chart a KPI. It prints the chart URL; Superset is on http://127.0.0.1:8088 (admin / esl-local-admin):

```bash
.venv/bin/python -m esl.superset --measure booked_value
```

Cube's SQL API is on `postgresql://cube:cube@127.0.0.1:15432/cube`. `SELECT MEASURE(booked_value) FROM fct_order` works; `SELECT AVG(booked_value) FROM fct_order` is refused.

## MCP server

Approved KPIs only, through Cube. Install, then point an MCP client at it (Cube must be running, see above):

```bash
.venv/bin/pip install -e ".[mcp]"
```

```json
{
  "mcpServers": {
    "esl": {
      "command": "/path/to/emergent-semantic-layer/.venv/bin/python",
      "args": ["-m", "esl.mcp_server"],
      "env": {"ESL_CUBE_URL": "http://127.0.0.1:4000", "ESL_CUBE_SECRET": "esl-local-cube-secret"}
    }
  }
}
```

Or serve streamable HTTP on `http://127.0.0.1:8765/mcp`:

```bash
.venv/bin/python -m esl.mcp_server --http 8765
```

Score the adversarial and benign question sets (add `--no-cube` to check the guardrail without Cube):

```bash
.venv/bin/python -m esl.mcp_eval
```

## Deploy to Google Cloud

Terraform builds it and GitHub Actions deploys it. The steps, including moving from the earlier `scripts/gcp_setup.py`, are in [SETUP.md](SETUP.md).

Build silver and gold on the VM:

```bash
gcloud compute ssh esl-vm --zone us-central1-a --tunnel-through-iap -- sudo docker compose -p esl -f /opt/esl/compose.yaml --env-file /opt/esl/.env --profile jobs run --rm dbt
```

## Debate evals

Langfuse (optional) runs in Compose on `http://127.0.0.1:3001`, with local keys `pk-lf-esl-local` and `sk-lf-esl-local`:

```bash
docker compose --profile langfuse up -d langfuse-web langfuse-worker
```

A live batch of 3 debates needs Google application-default credentials, the indexed corpus, and `BQ_PROJECT`. It writes `evals/runs/<batch>/`, prints the gates, and exits 1 when one fails:

```bash
LANGFUSE_HOST=http://127.0.0.1:3001 LANGFUSE_PUBLIC_KEY=pk-lf-esl-local LANGFUSE_SECRET_KEY=sk-lf-esl-local .venv/bin/python -m esl.evals run
```

Score a recorded batch again (CI scores the latest one on every push):

```bash
.venv/bin/python -m esl.evals score
```

The answer key and the gates are described in [plan/PHASE_1.md](plan/PHASE_1.md#milestone-4-design).
