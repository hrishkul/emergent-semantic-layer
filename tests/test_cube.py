import json

import pytest

from esl.cube import build_manifest, parse_cube_manifest, render
from esl.schema import SchemaError
from esl.superset import chart_payload, chart_spec
from tests.test_compile import _plan


def _manifest() -> dict:
    return build_manifest(_plan()).model_dump(mode="json")


def test_only_kpis_are_measures_and_only_facts_have_them() -> None:
    manifest = _manifest()
    cubes = {cube["name"]: cube for cube in manifest["cubes"]}
    assert sorted(cubes) == [
        "dim_customer",
        "dim_invoice",
        "dim_item",
        "dim_legal_entity",
        "dim_order",
        "dim_quote",
        "fct_invoice_line",
        "fct_order",
        "fct_quote",
    ]
    measures = {m["name"]: m for cube in cubes.values() for m in cube["measures"]}
    assert sorted(measures) == ["booked_value", "invoiced_revenue", "quoted_value"]
    assert measures["booked_value"]["type"] == "sum"
    assert measures["booked_value"]["sql"] == "{CUBE}.total_amount"
    assert all(not cube["measures"] for name, cube in cubes.items() if name.startswith("dim_"))
    order = cubes["fct_order"]
    assert order["sql_table"] == "gold_erp_mtdd.fct_order"
    joins = {join["name"]: join["sql"] for join in order["joins"]}
    assert joins["dim_customer"] == "{CUBE}.customer_key = {dim_customer}.customer_key"
    keys = [d for d in order["dimensions"] if d["primary_key"]]
    assert [d["name"] for d in keys] == ["order_key"]


def test_rendered_cubes_are_yaml_from_the_manifest() -> None:
    manifest = build_manifest(_plan())
    files = render(manifest)
    assert files == render(build_manifest(_plan()))
    assert json.loads(files["cube_manifest.json"]) == manifest.model_dump(mode="json")
    order = files["model/cubes/fct_order.yml"]
    assert "        type: sum\n" in order
    assert '        sql: "{CUBE}.total_amount"\n' in order
    assert "        primary_key: true\n        public: true\n" in order


def test_the_api_validates_a_manifest(client) -> None:
    good = _manifest()
    created = client.post(
        "/artifacts",
        json={"kind": "cube_manifest", "name": "erp-mtdd", "created_by": "rasika",
              "content_json": good},
    )
    assert created.status_code == 201, created.text
    bad = json.loads(json.dumps(good))
    bad["cubes"][0]["measures"][0]["type"] = "avg"
    refused = client.post(
        "/artifacts",
        json={"kind": "cube_manifest", "name": "erp-mtdd", "created_by": "rasika",
              "content_json": bad},
    )
    assert refused.status_code == 422


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda m: m["cubes"][0].update(sql_table="silver_erp_mtdd.silver_order"), "gold only"),
        (lambda m: m["cubes"][0]["joins"][0].update(name="dim_nowhere"), "unknown cube"),
        (
            lambda m: m["cubes"][1]["measures"].append(dict(m["cubes"][0]["measures"][0])),
            "unique across cubes",
        ),
        (lambda m: m["cubes"][0]["dimensions"][0].update(primary_key=False), "primary key"),
        (lambda m: m["cubes"][0]["measures"][0].update(type="count"), "a count has no sql"),
    ],
)
def test_manifest_rules(change, message) -> None:
    manifest = _manifest()
    change(manifest)
    with pytest.raises(SchemaError, match=message):
        parse_cube_manifest(json.dumps(manifest).encode())


def test_superset_charts_an_approved_measure_by_its_date() -> None:
    manifest = {
        "cubes": [
            {
                "name": "fct_order",
                "measures": [{"name": "booked_value", "title": "Booked value"}],
                "dimensions": [
                    {"name": "created_at", "type": "time"},
                    {"name": "order_date", "type": "time"},
                ],
            }
        ]
    }
    spec = chart_spec(manifest, "booked_value")
    assert spec == {
        "cube": "fct_order",
        "measure": "booked_value",
        "title": "Booked value",
        "time": "order_date",
    }
    payload = chart_payload(spec, 7)
    query = json.loads(payload["query_context"])["queries"][0]
    assert query["metrics"][0]["sqlExpression"] == "MEASURE(booked_value)"
    assert query["columns"][0]["timeGrain"] == "P1M"
    with pytest.raises(SystemExit, match="not an approved measure"):
        chart_spec(manifest, "total_amount")


def test_superset_will_not_chart_a_balance_over_time() -> None:
    manifest = {
        "cubes": [
            {
                "name": "fct_stock",
                "measures": [
                    {"name": "stock_on_hand", "title": "Stock on hand", "additivity": "snapshot"}
                ],
                "dimensions": [{"name": "last_count_date", "type": "time"}],
            }
        ]
    }
    with pytest.raises(SystemExit, match="balance"):
        chart_spec(manifest, "stock_on_hand")
