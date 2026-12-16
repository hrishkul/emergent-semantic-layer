import json

import pandas as pd
import pytest

from esl.compile import (
    HEADER,
    KPI_PATH,
    ONTOLOGY_PATH,
    ROOT,
    catalog,
    differences,
    plan_project,
    render,
    write,
)
from esl.kpi import parse_kpi_registry
from esl.ontology import parse_ontology
from esl.schema import SchemaError

# Version 1, the approved Phase 1 sales slice. The compiler's defaults are version 2.
ONTOLOGY = json.loads((ROOT / "specs" / "ontology_erp_mtdd.json").read_text())
REGISTRY = json.loads((ROOT / "specs" / "kpi_registry_erp_mtdd.json").read_text())
ONTOLOGY_V2 = json.loads(ONTOLOGY_PATH.read_text())
REGISTRY_V2 = json.loads(KPI_PATH.read_text())


def _docs(ontology: dict, registry: dict, drop: tuple[str, str] | None = None) -> dict:
    """A column dictionary with the keys, edge columns, and measures the specs name."""

    columns: dict[str, list[tuple[str, str]]] = {}
    keys: dict[str, str] = {}
    names = {}
    for node in ontology["nodes"]:
        for table in node["tables"]:
            names[table["name"]] = table["source_name"]
            key = table["source_name"].replace(" ", "_").rstrip("s") + "_ID"
            if table["source_name"] == "Companies":
                key = "Company_ID"
            if table["source_name"] == "Inventory Items":
                key = "Item_ID"
            if table["source_name"] == "Stock Levels":
                key = "Stock_Level_ID"
            if table["source_name"] == "Product Catalog":
                key = "Product_ID"
            keys[table["source_name"]] = key
            columns.setdefault(table["source_name"], []).append((key, "BIGINT"))
    authoritative = {
        node["id"]: next(t for t in node["tables"] if t["role"] == "authoritative")
        for node in ontology["nodes"]
    }
    for edge in ontology["edges"]:
        table = authoritative[edge["source"]]["source_name"]
        if (edge["column"], "BIGINT") not in columns[table]:
            columns[table].append((edge["column"], "BIGINT"))
    for kpi in registry["kpis"]:
        columns[names[kpi["measure"]["table"]]].append((kpi["measure"]["column"], "DECIMAL(18,2)"))
    rows = [
        {"Table": table, "Column Name": column, "Data Type": dtype}
        for table, cols in columns.items()
        for column, dtype in cols
        if (table, column) != drop
    ]
    index = [{"Table Name": table, "Primary Key": key} for table, key in keys.items()]
    return {"Table Index": pd.DataFrame(index), "Column Dictionary": pd.DataFrame(rows)}


def _plan(ontology=ONTOLOGY, registry=REGISTRY, drop=None):
    return plan_project(
        parse_ontology(json.dumps(ontology).encode()),
        parse_kpi_registry(json.dumps(registry).encode()),
        catalog(_docs(ontology, registry, drop)),
    )


def test_one_silver_table_per_node_and_a_fact_per_kpi_node() -> None:
    plan = _plan()
    assert sorted(plan.tables) == sorted(node["id"] for node in ONTOLOGY["nodes"])
    assert sorted(plan.facts) == ["invoice_line", "order", "quote"]
    assert plan.dims == ["customer", "invoice", "item", "legal_entity", "order", "quote"]
    line = {key.name: key.expression for key in plan.facts["invoice_line"].keys}
    assert line["invoice_key"] == "f.customer_invoice_id"
    assert line["legal_entity_key"] == "j_invoice_line_of_invoice.company_id"
    assert line["order_key"] == "j_invoice_line_of_invoice.order_id"


def test_rendering_is_deterministic_and_typed() -> None:
    files = render(_plan())
    assert files == render(_plan())
    silver = files["models/silver/silver_order.sql"]
    assert "cast(Total_Amount as {{ esl_type('DECIMAL(18,2)') }}) as total_amount" in silver
    assert "source('bronze_erp_mtdd', 'sales_orders')" in silver
    reconcile = files["tests/reconcile_invoiced_revenue.sql"]
    assert "sum(line_total) as value from {{ ref('fct_invoice_line') }}" in reconcile
    assert "source('bronze_erp_mtdd', 'customer_invoice_lines')" in reconcile
    silver_yml = files["models/silver/schema.yml"]
    assert "to: ref('silver_customer')" in silver_yml
    assert "invoices" not in files["models/bronze/sources.yml"].split("tables:")[1].split(
        "customer_invoices"
    )[0]
    manifest = json.loads(files["esl_compile.json"])
    assert manifest["reconciliations"] == [
        "reconcile_booked_value",
        "reconcile_invoiced_revenue",
        "reconcile_quoted_value",
    ]


def test_check_finds_edits_and_stale_files(tmp_path) -> None:
    files = render(_plan())
    write(files, tmp_path)
    assert differences(files, tmp_path) == []
    (tmp_path / "models/silver/silver_order.sql").write_text(f"-- {HEADER}\nselect 1\n")
    (tmp_path / "models/gold/fct_old.sql").write_text(f"-- {HEADER}\nselect 1\n")
    (tmp_path / "models/notes.md").write_text("hand-written, left alone\n")
    assert differences(files, tmp_path) == [
        "stale: models/gold/fct_old.sql",
        "edited or out of date: models/silver/silver_order.sql",
    ]
    write(files, tmp_path)
    assert differences(files, tmp_path) == []
    assert (tmp_path / "models/notes.md").exists()


def test_a_missing_measure_column_is_refused() -> None:
    with pytest.raises(SchemaError, match="has no column Total_Amount"):
        _plan(drop=("Sales Orders", "Total_Amount"))


def test_a_measure_on_a_duplicate_table_is_refused() -> None:
    registry = json.loads(json.dumps(REGISTRY))
    registry["kpis"][1]["node"] = "invoice"
    registry["kpis"][1]["measure"] = {"table": "invoices", "column": "Line_Total"}
    with pytest.raises(SchemaError, match="not the authoritative table of invoice"):
        _plan(registry=registry)


def test_two_edges_to_one_node_get_named_keys() -> None:
    ontology = json.loads(json.dumps(ONTOLOGY))
    ontology["edges"].append(
        {
            "id": "order_ship_to",
            "source": "order",
            "target": "customer",
            "name": "ship_to",
            "description": "Ship-to customer.",
            "column": "Ship_To_Customer_ID",
            "documents": [{"sheet": "Relationships", "locator": "x"}],
        }
    )
    names = [key.name for key in _plan(ontology=ontology).facts["order"].keys]
    assert "placed_by_customer_key" in names
    assert "ship_to_customer_key" in names
    assert "customer_key" not in names


def test_version_2_compiles_every_vertical_with_owner_tags() -> None:
    plan = _plan(ONTOLOGY_V2, REGISTRY_V2)
    assert len(plan.tables) == 24
    assert len(plan.facts) == 14
    files = render(plan)
    silver = files["models/silver/schema.yml"]
    assert "  - name: silver_payment\n" in silver
    assert "      tags: [finance]\n      meta:\n        node: payment" in silver
    assert "      tags: [shared]\n      meta:\n        node: customer" in silver
    gold = files["models/gold/schema.yml"]
    assert "  - name: fct_stock\n" in gold
    assert "      tags: [inventory, shared]" in gold  # stock is shared; stock_on_hand is inventory
    assert files["tests/reconcile_cash_collected.sql"].splitlines()[1] == (
        "{{ config(tags=['finance']) }}"
    )
    owners = json.loads(files["esl_compile.json"])["owners"]
    assert owners["production_log"] == "production"
    assert owners["invoice"] == "shared"
    receipt = {key.name: key.expression for key in plan.facts["receipt"].keys}
    assert receipt["invoice_key"] == "f.customer_invoice_id"
    assert receipt["order_key"] == "j_receipt_settles.order_id"  # through the invoice it settles
    assert "customer_key" in receipt and receipt["customer_key"] == "f.customer_id"


def test_a_kpi_named_like_a_column_of_its_table_is_refused() -> None:
    registry = json.loads(json.dumps(REGISTRY_V2))
    kpi = next(k for k in registry["kpis"] if k["id"] == "units_completed")
    kpi["id"] = "completed_quantity"
    with pytest.raises(SchemaError, match="same name"):
        _plan(ONTOLOGY_V2, registry)
