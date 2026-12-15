# Phase 2: every vertical materialized

Phase 1 materialized sales, with the shared foundation. Phase 2 gives finance, inventory, procurement, and production their own silver, gold, and metrics, as `plan/DEBATE_FRAMEWORK.md` set out. The panel does not change: all five verticals sat in the debate from the start.

| # | Milestone | Done when |
| --- | --- | --- |
| 9 | Multi-vertical artifacts: ontology and KPI registry schema version 2, hand-written for the five verticals, through dbt, Cube, and the MCP guard | Every vertical's KPIs build and reconcile on DuckDB in CI, Cube serves them, and the guard refuses a balance over time |
| 10 | The debate writes version 2: the debate spec moves to Phase 2 materialization, the judge assigns owners, and the eval answer key gains per-vertical exceptions | A live batch passes the gates |
| 11 | Serving per vertical: a Superset dashboard per vertical and per-vertical MCP question sets | Each vertical has a dashboard and a passing question set |

## Milestone 9 design

### Schema version 2

Version 2 is a sibling model, chosen by `schema_version`, not optional fields added to version 1. A version 1 document parses and serializes to the bytes it was approved as, so approved artifacts keep their hashes.

| Artifact | Version 2 adds |
| --- | --- |
| Ontology | `slices`, the materialized verticals (sales is always one), in place of `slice`. Every node has a `vertical`: the owning vertical, or `shared` for the foundation nodes (customer, item, legal entity, order, invoice, stock), which must be `shared`. A node's owner must be a slice |
| KPI registry | Every KPI has a `vertical` (a slice) and an `additivity`: `additive` for a flow, `snapshot` for a balance. A snapshot is a `sum`; it adds up across things, never across time |

"A balance is not a flow" is the finance stance in the debate spec. `additivity` is how the registry says it, so the guard can enforce it.

### The version 2 specs

`specs/ontology_erp_mtdd_v2.json`: the nine version 1 nodes, plus fifteen.

| Vertical | Nodes |
| --- | --- |
| Finance | receipt, vendor invoice, vendor invoice line, payment |
| Inventory | warehouse, stock movement (stock stays shared, now held in a warehouse) |
| Procurement | vendor, purchase order, purchase order line, goods receipt, goods receipt line |
| Production | product, production order, work order, production log |

24 nodes and 49 edges. Every edge is one row of the Relationships sheet, and its locator is that row's; every document link cites a passage in the index, which CI checks.

`specs/kpi_registry_erp_mtdd_v2.json`: the three sales KPIs plus fourteen.

| Vertical | KPIs (snapshot in italics) |
| --- | --- |
| Sales | booked value, invoiced revenue, quoted value |
| Finance | cash collected, *receivables outstanding*, vendor invoiced amount, payments made, *payables outstanding* |
| Inventory | *stock on hand*, net units moved, movement cost |
| Procurement | ordered value, units accepted, units rejected |
| Production | units completed, units scrapped, units produced |

A KPI may not share its name with a column of its own table; the compiler refuses that, since in Cube the measure and the column would collide. That is why the quantity KPIs are `units_*`.

### Through the pipeline

- **dbt**: 24 silver tables, 15 dims, 14 facts, 17 reconciliations. Each model is tagged with its owner, each fact also with its KPIs' verticals, and each reconciliation with its KPI's vertical, so `dbt build -s +tag:finance` builds one vertical with what it reads from. On DuckDB over the full extract: 325 of 325 pass.
- **Cube**: each cube carries its owner, each measure its vertical and additivity. Through Cube's SQL API every one of the 17 KPIs equals its gold aggregate.
- **MCP guard**: a snapshot KPI with a time axis or a date range is refused (`snapshot_over_time`); `list_measures` filters by vertical and gives a snapshot KPI no time dimensions. Bank account and IBAN joined the restricted dimensions. The question set grew to 46 adversarial and 33 benign questions: all 46 refused with the expected code, false-refusal rate 0 of 33, executed against Cube.
- **Superset**: `esl.superset` will not chart a snapshot KPI over time.

`python -m esl.propose ontology specs/ontology_erp_mtdd_v2.json` and `... kpi_registry specs/kpi_registry_erp_mtdd_v2.json` put the two specs in the review queue, with the newest approved version as the parent. A person approves them. The committed `dbt/` and `cube/` are compiled from version 2, and the deploy workflow builds from them, so approve both specs before the next deploy to `main`.

### Data notes

`Stock Movements.Total_Cost` is signed like the quantity, so movement cost is negative when more moves out than in. `Work Orders` also holds maintenance work orders; only those with a production order roll up to production orders. Stock on hand sums quantities in each item's own unit, so it compares within an item, not across items.
