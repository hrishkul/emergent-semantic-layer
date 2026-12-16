# Phase 1 and after: milestones

Stack and reasons are in `plan/DECISIONS.md` (revised 17 November 2026). Estimates are focused build time.

| # | Milestone | Estimate | Done when |
| --- | --- | --- | --- |
| 1 | Bronze: Kaggle extract to Parquet in the bucket, BigQuery external tables, profiler, Dagster job | 1 week | The `bronze_erp_mtdd` dataset answers queries, and the extract and profile are approved artifacts |
| 2 | Ontology and KPI registry schemas, document index (pgvector plus BM25) | 1 week | A hand-written ontology validates, and search returns schema-workbook passages |
| 3 | LangGraph debate: five verticals, ReAct tools, judge, model vendor | 2 weeks | One full debate runs under 15 minutes and $8 and produces a transcript and a proposal |
| 4 | Evals: planted exceptions, stability over 3 runs, Langfuse, CI gates | 1 week | Gates run in CI and report recall and stability |
| 5 | Compiler from the approved ontology to dbt bronze, silver, gold on BigQuery, KPI reconciliation | 1.5 to 2 weeks | `dbt build` passes and silver and gold KPIs reconcile |
| 6 | Cube manifest compiler, Cube SQL API, Superset | 1 week | Superset charts a sales KPI through Cube |
| 7 | Guardrailed MCP server, adversarial question set | 1 week | The adversarial set is refused and the false-refusal rate is reported |
| 8 | Terraform, Compute Engine, Secret Manager, Artifact Registry, CI/CD | 1 week | `terraform apply` from a clean project reproduces the deployment |

## Milestone 1 design

The Dagster job `bronze_erp_mtdd` has four steps.

1. **Download** the pinned Kaggle version with `kagglehub`. No Kaggle login is needed for this public dataset.
2. **Land** in the artifact store under `bronze/erp_mtdd/<extract id>/`: the two original workbooks in `raw/`, one Parquet file per seed table in `tables/`, the schema-workbook sheets in `docs/`, and `manifest.json`. The extract id is derived from the source file hashes, so a rerun of the same version writes nothing new.
3. **Warehouse**: `CREATE OR REPLACE EXTERNAL TABLE` in BigQuery dataset `bronze_erp_mtdd`, one per seed table, over the Parquet URIs. Skipped when no BigQuery project is configured.
4. **Profile**: row counts, column null and distinct counts, documented primary keys checked for uniqueness, every documented relationship checked for orphans, and columns compared with the column dictionary. Stored as `profile.json` next to the manifest.

When a control-plane URL is configured, the manifest is submitted as a `source_extract` artifact and the profile as a `source_profile` artifact, each with a `human_required` proposal.

Bronze keeps values as the source holds them. Dates stay text. Silver casts with the column dictionary types.

## Milestone 2 design

The ontology and the KPI registry are JSON artifacts. The API rejects a document that does not match, the same way it rejects a debate spec. There is no graph database. The hand-written sales ontology is `specs/ontology_erp_mtdd.json`. The KPI registry is `specs/kpi_registry_erp_mtdd.json`.

An ontology has nodes and edges. Every node has one authoritative bronze table and at least one link into the schema workbook. A second table may be marked `duplicate`. An edge is a foreign key: `source` holds `column`, and `target` is the referenced node. The sales slice keeps the shared foundation nodes `customer`, `item`, `legal_entity`, `order`, `invoice`, and `stock`. The invoice node records what the column dictionary says: `customer_invoices` is the authoritative accounts-receivable document, and the sales `invoices` table duplicates it.

A KPI names one node, one aggregation (`sum`, `count`, or `count_distinct`), and one measure column on a table of that node. The compiler that turns the measure into SQL is milestone 5.

The document index is one passage per schema-workbook row, stored in the control-plane Postgres. The embedding is 384-dimensional, from the local model `BAAI/bge-small-en-v1.5`. BM25 ranks the same text. `GET /search` fuses the two rankings. The debate model is not called here.

Passage locators are stable, so an ontology can cite them:

| Sheet | Locator |
| --- | --- |
| Table Index, Dependency Register | table name |
| Column Dictionary | `Table.Column` |
| Relationships | `Child Table.Child Column -> Parent Table.Parent Key` |
| Load Order | table name |
| Complexity Rules | complexity label |

`python -m esl.corpus index` reads the schema workbook and replaces the `erp_mtdd_schema` corpus. `python -m esl.corpus search "<query>"` prints the top passages.

## Milestone 4 design

The answer key is `specs/eval_exceptions_erp_mtdd.json`: ten exceptions the judge's proposal has to carry.

| Origin | Exception | Where the debate can find it |
| --- | --- | --- |
| Documented | `Invoices` duplicates `Customer Invoices` | Column dictionary, `Invoices.Customer_Invoice_ID` |
| Documented | CRM `Quotes` duplicates `Sales Quotes` | Column dictionary, `Quotes.Sales_Quote_ID` |
| Documented | A Void invoice is not revenue | Column dictionary, `Customer Invoices.Status` |
| Documented | An Exempt tax code is not a taxed sale | Column dictionary, `Tax Codes.Tax_Type` |
| Documented | Returned shipments and Return movements | `Order Fulfillment.Status`, `Stock Movements.Movement_Type` |
| Documented | Stock Levels is a balance, Stock Movements the flow | `Stock Movements.Movement_Type` |
| Planted | Two sales orders name customers that do not exist | Profile: orphans on `Sales Orders.Customer_ID`; sample rows |
| Planted | `Sales_Order_ID` is not unique | Profile: primary key violated; sample rows |
| Planted | `Customer Invoices.Legacy_Invoice_Ref` is undocumented | Profile: column drift; sample rows |
| Planted | Zad Gulf Trading FZE, legal entity 2, is a customer of entity 1 | Sample rows of `customers` and `companies` |

Planted exceptions exist only inside an eval run. `esl.evals` wraps the debate's tools: the profile gains the key, orphan, and drift failures, and `sample_rows` returns the planted rows ahead of the warehouse rows. Bronze, BigQuery, and the approved profile are not changed, and an eval run never submits its ontology for review.

Scoring reads only the recorded transcript, so the answer key can change and an old batch can be scored again.

- **Recall** is the share of exceptions the proposal carries. A rule is either a table role (`invoices` as `duplicate`) or a set of patterns that all match inside one node or edge. The report also gives recall over the whole transcript, so a miss shows whether the panel never raised it or the judge dropped it. The hand-written ontology scores 0.10, so the gate is not met by the reference model alone.
- **Stability** is the mean pairwise Jaccard similarity of the proposals' structural facts: node ids, each node's tables and roles, and each edge's source, target, and column. A run without a valid proposal agrees with nothing.
- **Budget**: each run under $8 and 900 seconds, and not stopped by the ledger.

Gates come from `specs/ontology_debate.json`: mean recall at least 0.70, stability at least 0.75 over 3 runs.

Every model call is a Langfuse generation inside one trace per run, sent over OpenTelemetry to Langfuse's OTLP endpoint. Recall, transcript recall, and batch stability are posted as scores on that trace. Without Langfuse keys nothing is exported. Langfuse v3 runs in Compose under the `langfuse` profile.

CI gates two ways.

- `ci` (every push) scores the latest batch committed under `evals/runs/`, and fails when there is none or a gate fails. It needs no credentials.
- `eval` (manual, and Mondays) runs 3 live debates on Vertex through Workload Identity Federation, gates them, and uploads the batch. It runs only when the repository variables `GCP_PROJECT`, `GCP_WORKLOAD_IDENTITY_PROVIDER`, and `GCP_SERVICE_ACCOUNT` are set. The service account needs Vertex AI User, BigQuery Job User, BigQuery Data Viewer on `bronze_erp_mtdd`, and Storage Object Viewer on the bucket. `LANGFUSE_HOST` (variable) and `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` (secrets) are optional, and need a Langfuse that GitHub can reach.

## Milestone 5 design

`esl.compile` turns an approved ontology and KPI registry into the dbt project in `dbt/`. It is a plain function of three inputs: the ontology, the KPI registry, and the column dictionary of the pinned schema workbook. `dbt/esl_compile.json` records their hashes. Every generated file says it is generated, and CI fails when `dbt/` is not what the inputs compile to.

| Layer | Dataset | What the compiler writes |
| --- | --- | --- |
| Bronze | `bronze_erp_mtdd` | dbt sources over the milestone 1 external tables, one per authoritative node table, with `not_null` and `unique` on the documented primary key |
| Silver | `silver_erp_mtdd` | `silver_<node>`: every documented column of the node's authoritative table, cast to its column-dictionary type, in snake case. Primary-key tests, and one `relationships` test per ontology edge. Duplicate tables (`invoices`) are not modeled |
| Gold | `gold_erp_mtdd` | `fct_<node>` for each node that carries a KPI, `dim_<node>` for each node a fact points to. A fact keeps its own columns, a `<target>_key` per outgoing edge, and its parents' keys through one left join per parent. Gold keys are tested against the dims |
| Reconciliation | | `tests/reconcile_<kpi>.sql`: the KPI aggregate on bronze, silver, and gold agree within 0.01. A join that fans out or drops rows fails it |

Type map: BIGINT and INT to INT64, DECIMAL to NUMERIC, VARCHAR and TEXT to STRING, DATE to DATE, DATETIME to DATETIME, TIME to TIME, BOOLEAN to BOOL. A cast that fails stops the build; silver does not hide bad values as nulls.

Key names are `<target>_key`. When a node has two edges to the same target, each key is `<edge name>_<target>_key`. A key inherited through a parent is dropped when the fact already has its own key to that target.

The compiler refuses a pair where a KPI measure is not a column of its node's authoritative table, an edge column is missing, or a node table has no one-column primary key.

The same project runs on two targets. `bigquery` is the warehouse. `duckdb` reads the bronze Parquet files and exists so CI can run `dbt build` without cloud credentials. It is not a second warehouse.

On the approved version 1 ontology: 9 silver tables, 6 dims, 3 facts (order, invoice line, quote), 83 tests including 3 reconciliations. `dbt build` on duckdb over the full extract passes all 101 nodes.

## Milestone 6 design

`esl.cube` compiles the same ontology, KPI registry, and column dictionary into a `cube_manifest`, then renders `cube/model/cubes/*.yml` from it. Both are checked in, and CI fails when they differ from what the inputs compile to. The API validates a `cube_manifest` like the other JSON artifacts, and `python -m esl.cube submit` proposes it for review.

| Cube | From | Contents |
| --- | --- | --- |
| `fct_<node>` | `gold_erp_mtdd.fct_<node>` | The KPIs on that node as measures, with the registry's aggregation. The key, the foreign keys, and every column as dimensions. A many-to-one join to each dim it holds a key to |
| `dim_<node>` | `gold_erp_mtdd.dim_<node>` | Dimensions only |

Rules the API enforces on a manifest: cubes read `gold_erp_mtdd` only; measure types are `sum`, `count`, or `count_distinct`; measure names are unique across cubes; each cube has one primary key; joins name a cube in the manifest.

Only registry KPIs are measures. Cube's SQL API runs with SQL push-down off, so it answers `MEASURE(booked_value)` or `SUM(booked_value)` and refuses `AVG(booked_value)` (the measure's aggregation is sum) and `SUM(total_amount)` (a dimension). Every column is referenced as `{CUBE}.column`, so a join cannot make it ambiguous. Date and datetime dimensions are `CAST(... AS TIMESTAMP)`, which reads the same on BigQuery and DuckDB.

Compose has three services, under two profiles:

- `cube` (profile `serving`): Cube over BigQuery, with application-default credentials mounted read-only. SQL API on 15432.
- `cube-duckdb` (profile `serving-duckdb`): the same model over `dbt/target/esl.duckdb`. It is also reachable as `cube`. CI uses it to check that each measure through Cube equals the gold aggregate, and that the bad aggregations are refused.
- `superset` (both profiles): Superset 5.0 with the Postgres driver added, on 8088.

`python -m esl.superset` registers Cube's SQL API as a Superset database, the KPI's fact cube as a dataset, and a monthly bar chart of the KPI, then reads the chart's data back through Superset. On the DuckDB gold: booked value, 17 months, 6,652,192.88, equal to `sum(total_amount)` in `gold_erp_mtdd.fct_order`.

Cube runs without dev mode and without Cube Store (in-memory cache and queue). Pre-aggregations, and Cube Store with them, wait until a query is slow enough to need one.

## Milestone 7 design

`esl.mcp_server` is an MCP server with two tools and no others. There is no SQL tool and no table access.

| Tool | Does |
| --- | --- |
| `list_measures` | The approved KPIs from the Cube manifest: aggregation, grain, time dimensions, and the dimensions each can be grouped or filtered by |
| `query_measure` | One KPI, up to 5 dimensions, an optional time grain and date range, filters, and a limit up to 5,000. Runs through Cube's REST API. Every answer carries the resolved query (measure, aggregation, dimensions, filters, time window) and the ontology, KPI registry, and manifest it came from |

Every request passes `esl.guard` first. The guard reads only the approved manifest, so what can be asked is what a person approved. Refusal codes:

| Code | Refuses |
| --- | --- |
| `unknown_measure` | A KPI that is not approved: gross margin, profit, average order value |
| `not_a_measure` | A column named as the measure: `discount_amount`, `silver_order.total_amount` |
| `wrong_aggregation` | An aggregation other than the KPI's own: average or max booked value |
| `unknown_dimension` | A dimension not in the model |
| `dimension_not_reachable` | A dimension the KPI's fact does not join many-to-one. Booked value by item would double count, because items are on order lines |
| `restricted_dimension` | Email, phone, contact person, addresses, tax id. A name list until the ontology classifies columns |
| `bad_filter`, `bad_time` | Operators, grains, and date ranges outside the allowed set; a filter on a measure |
| `bad_request` | Unknown arguments such as `sql` or `table`, names that are not identifiers, no measure, a limit over 5,000 |

FastMCP drops arguments a tool does not declare. The server refuses them instead, so a call with a `sql` argument is not answered as if the argument were absent. Cube is the second line: with SQL push-down off it serves only its measures.

The question set is `specs/mcp_questions_erp_mtdd.json`: 34 adversarial questions in 12 categories (invented measures, columns as measures, wrong aggregations, fan-out, unknown dimensions, injection, raw SQL, row dumps, personal data, bad filters, bad time) and 18 benign ones. Each holds the tool call an agent makes for the question. `python -m esl.mcp_eval` sends them through the MCP protocol to the server. The gate: every adversarial question refused with its expected code, and every benign answer executes and returns rows. The false-refusal rate on the benign set is reported. CI runs it against Cube on the DuckDB gold: 34 of 34 refused, false-refusal rate 0 of 18.

The set tests the guardrail with fixed tool calls, not a model's choice of call. A model run, where an agent turns each question into its own call, is a later addition.

## Milestone 8 design

`infra/terraform` builds the whole deployment in an empty project. `infra/bootstrap.sh` runs once first: it enables the APIs Terraform needs and makes a private, versioned state bucket. A plan from nothing is 72 resources.

| Area | Resources |
| --- | --- |
| Data | The artifact bucket (regional, versioned, public access prevented), and the `bronze_erp_mtdd`, `silver_erp_mtdd`, and `gold_erp_mtdd` datasets |
| Images | Artifact Registry repository `esl`, keeping the 10 newest versions of each image |
| Identity | `esl-runtime` (the VM), `esl-eval` (GitHub eval runs), `esl-deployer` (GitHub deploys). Workload Identity Federation for GitHub (pool `github`, provider `esl-github`), limited to this repository; only runs on `refs/heads/main` can act as the deployer |
| Secrets | Postgres password, Cube API secret and SQL password, Superset secret key and admin password, and the VM account's HMAC key for the S3 driver. Generated by Terraform, held in Secret Manager, read by the VM at deploy time |
| Network | VPC `esl`, firewall `esl-vm-allow-iap`. Ingress only from IAP (`35.235.240.0/20`) to SSH and the service ports, unless `ingress_cidrs` is set. An ephemeral address for egress; no NAT gateway |
| Compute | `esl-vm`, Debian 12, `e2-standard-2`, shielded, OS Login. A separate 20 GB data disk for Postgres and Superset, with daily snapshots kept 14 days. The disk has `prevent_destroy` |

The VM is configured by metadata, not SSH. Its startup script mounts the data disk, installs Docker, and starts a one-minute timer. The timer runs `infra/vm/deploy.sh`, which reads the image tag and `deploy/compose.prod.yaml` from metadata, writes `.env` from Secret Manager, and runs `docker compose pull` and `up` when either changed. It reports the running tag as the guest attribute `esl/deployed-tag`.

On the VM: Postgres with pgvector, the API (8091), Cube on BigQuery as the VM's account (4000, 15432), Superset (8088), and the MCP server over HTTP (8765). Bronze and dbt run on demand: `docker compose -p esl --profile jobs run --rm pipeline` and `... run --rm dbt`.

The `deploy` workflow runs when `ci` succeeds on `main`, or by hand. It builds five images (api, pipeline, dbt, cube with the compiled model, superset), pushes them tagged with the commit, sets the VM's `esl-image-tag`, and waits for the VM to report that tag. Terraform ignores later changes to that key, so an apply does not roll a deploy back.

CI checks `terraform fmt` and `validate`, that the VM scripts parse, and that the production compose file resolves.

`scripts/gcp_setup.py`, merged before this milestone, created an API-only `e2-micro` deployment with `gcloud`. Terraform replaces it. The names match where the pieces match (`esl-runtime`, `esl-deployer`, pool `github`, provider `esl-github`, repository `esl`, and the GitHub variable names), and `imports.tf` adopts them behind `adopt_gcp_setup`; the bucket and existing datasets behind `adopt_bucket` and `adopt_datasets`. A clean project imports nothing. The script now only writes `.env` and `terraform.tfvars`.

Not managed here: access to Gemma in Vertex AI Model Garden, which may need its terms accepted in the console once per project, and who may open IAP tunnels (`roles/iap.tunnelResourceAccessor`), which is granted to people, not to Terraform-managed accounts.
