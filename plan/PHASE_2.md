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

## Milestone 10 design

### The debate spec

`specs/ontology_debate_phase2.json` is the Phase 1 spec with one change: `materialization` is `{"phase": 2, "slices": [all five], "shared_foundation": true}`. The framework refuses a Phase 2 spec that leaves a vertical out. The panel, topology, judge, budgets, and gates are unchanged. `specs/ontology_debate.json` stays as the approved Phase 1 record and keeps its bytes. `python -m esl.panel` and `python -m esl.evals run` use the Phase 2 spec.

### Claims

In Phase 2 each vertical is told it is materialized too: it claims the entities it owns, with their bronze tables and the foreign keys between them, as well as the shared concepts it touches.

### A judge in two steps

The version 2 ontology is about 37,000 characters of JSON, more than one completion can hold. The judge is still one role with one authority, but it writes the proposal in two steps:

1. **Plan.** One call lists every node: id, owner (a vertical, or `shared`, which the foundation nodes always are), and its authoritative table.
2. **Parts.** One call per owner (shared, sales, finance, inventory, procurement, production), in parallel. Each sees the claims, the critiques, the digest, and the whole plan, and writes full nodes for its own ids and every edge whose source is one of them. Targets may be any planned id, so edges cross parts.

A plain function assembles the parts into one version 2 ontology and validates it. A plan or part that fails goes back to the judge once with its errors. Whatever still fails (a node that was not written, an edge to a node that does not exist) is left out and listed in `proposal_errors`, so the reviewer sees every gap. The proposal fails only if the whole document does not validate, for example when a foundation node is missing.

`GemmaClient` held one lock around every call, so the parallel verticals ran one at a time. The lock now covers only the cost ledger and the credentials, so claims, critiques, and parts run in parallel within the same 15-minute and $8 cap.

Langfuse names the new calls `judge_plan` and `judge_<owner>`.

### Evals

The answer key depends on the phase. `specs/eval_exceptions_erp_mtdd_phase2.json` has 21 exceptions: the 10 from Phase 1, each now tagged with a vertical, and 11 more.

| Vertical | Documented | Planted |
| --- | --- | --- |
| Finance | a receipt can be Reversed | `Receipt_ID` duplicated |
| Inventory | movement quantity is signed; a Transfer moves stock between warehouses | stock movements name warehouses that do not exist |
| Procurement | rejected on inspection is not stock; quantity received on a PO line is cumulative | goods receipt lines name PO lines that do not exist |
| Production | Work Orders holds maintenance too; scrap is not output | Production Logs carries an undocumented `Shift_Code` |

A run records its phase, and a batch is scored with its phase's key; a batch may not mix phases. The report adds recall by vertical. Stability also counts a node's owner, so a node that moves between verticals across runs lowers it. The gates are unchanged: mean recall at least 0.70, stability at least 0.75 over 3 runs.

The hand-written version 2 ontology scores 0.38 on the Phase 2 key: a floor, since its descriptions name some exceptions (transfers, maintenance, scrap) and none of the planted ones.

Done when a live Phase 2 batch passes the gates. That run needs Google credentials: `python -m esl.evals run`, or the `eval` workflow.
