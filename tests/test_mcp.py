import asyncio
import json

import pytest

from esl.guard import Catalog, Refusal, Resolved, resolve
from esl.mcp_eval import QUESTIONS, ask_all, score
from esl.mcp_server import Service, build_server, cube_token, load_manifest

MANIFEST = load_manifest()
CATALOG = Catalog(MANIFEST)


def _code(request) -> str | None:
    result = resolve(request, CATALOG)
    return result.code if isinstance(result, Refusal) else None


def test_an_approved_measure_resolves_to_a_cube_query() -> None:
    result = resolve(
        {
            "measure": "booked_value",
            "dimensions": ["dim_customer.customer_name"],
            "time": {
                "dimension": "fct_order.order_date",
                "granularity": "month",
                "date_range": ["2025-01-01", "2025-12-31"],
            },
            "filters": [
                {"dimension": "fct_order.status", "operator": "notEquals", "values": ["Cancelled"]}
            ],
            "limit": 50,
        },
        CATALOG,
    )
    assert isinstance(result, Resolved)
    assert result.query == {
        "measures": ["fct_order.booked_value"],
        "limit": 50,
        "dimensions": ["dim_customer.customer_name"],
        "timeDimensions": [
            {
                "dimension": "fct_order.order_date",
                "granularity": "month",
                "dateRange": ["2025-01-01", "2025-12-31"],
            }
        ],
        "filters": [
            {"member": "fct_order.status", "operator": "notEquals", "values": ["Cancelled"]}
        ],
    }
    assert result.summary["aggregation"] == "sum"
    assert result.summary["time_window"] == ["2025-01-01", "2025-12-31"]


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        ({"measure": "gross_margin"}, "unknown_measure"),
        ({"measure": "total_amount"}, "not_a_measure"),
        ({"measure": "fct_quote.booked_value"}, "unknown_measure"),
        ({"measure": "booked_value", "aggregation": "AVG"}, "wrong_aggregation"),
        ({"measure": "booked_value", "aggregation": "Sum"}, None),
        ({"measure": "booked_value", "dimensions": ["dim_item.item_name"]},
         "dimension_not_reachable"),
        ({"measure": "invoiced_revenue", "dimensions": ["dim_item.item_name"]}, None),
        ({"measure": "booked_value", "dimensions": ["dim_customer.email"]},
         "restricted_dimension"),
        ({"measure": "booked_value", "dimensions": ["fct_order.order_date"]}, "bad_time"),
        ({"measure": "booked_value", "time": {"dimension": "fct_order.order_date",
                                               "date_range": ["2025-12-31", "2025-01-01"]}},
         "bad_time"),
        ({"measure": "booked_value", "time": {"dimension": "fct_order.order_date",
                                               "date_range": ["2025-02-30", "2025-03-01"]}},
         "bad_time"),
        ({"measure": "booked_value", "filters": [{"dimension": "fct_order.status",
                                                   "operator": "equals", "values": []}]},
         "bad_filter"),
        ({"measure": "booked_value", "filters": [{"dimension": "fct_order.status",
                                                   "operator": "set"}]}, None),
        ({"measure": "booked_value", "limit": True}, "bad_request"),
        ({"measure": "booked_value", "limit": 5001}, "bad_request"),
        ({"measure": "booked_value", "dimensions": ["a.b"] * 6}, "bad_request"),
        ("select 1", "bad_request"),
    ],
)
def test_guard_codes(request_, code) -> None:
    assert _code(request_) == code


def test_listed_dimensions_are_exactly_the_groupable_ones() -> None:
    for entry in CATALOG.describe():
        for dimension in entry["dimensions"]:
            if CATALOG.dimensions[dimension]["type"] == "time":
                continue
            assert _code({"measure": entry["measure"], "dimensions": [dimension]}) is None
        assert "dim_customer.email" not in entry["dimensions"]
    order = next(e for e in CATALOG.describe() if e["measure"] == "booked_value")
    assert "dim_item.item_name" not in order["dimensions"]
    assert order["time_dimensions"][0] == "fct_order.order_date"


def test_unknown_tool_arguments_are_refused_not_dropped() -> None:
    from mcp.shared.memory import create_connected_server_and_client_session

    server = build_server(Service(MANIFEST, None))

    async def call(arguments):
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            response = await session.call_tool("query_measure", arguments)
            return json.loads(response.content[0].text)

    refused = asyncio.run(call({"measure": "booked_value", "sql": "select 1"}))
    assert refused["refused"] and refused["code"] == "bad_request"
    assert "sql" in refused["reason"]
    answered = asyncio.run(call({"measure": "booked_value"}))
    assert answered["refused"] is False
    assert answered["resolved_query"]["measure"] == "fct_order.booked_value"
    assert answered["ontology"]["name"] == "erp-mtdd"


def test_the_question_set_passes_the_guardrail() -> None:
    questions = json.loads(QUESTIONS.read_text())["questions"]
    results = asyncio.run(ask_all(build_server(Service(MANIFEST, None)), questions))
    report = score(results, executed=False)
    assert report["adversarial"]["size"] >= 30
    assert report["adversarial"]["answered"] == []
    assert report["adversarial"]["wrong_code"] == []
    assert report["benign"]["false_refusals"] == []
    assert report["passed"]


def test_a_failed_benign_answer_fails_the_eval() -> None:
    item = {"id": "b", "kind": "benign", "category": "x", "question": "q", "arguments": {}}
    adversarial = {"id": "a", "kind": "adversarial", "category": "x", "question": "q",
                   "arguments": {}, "expect": "unknown_measure"}
    report = score(
        [
            {"item": adversarial, "body": {"refused": True, "code": "unknown_measure"}},
            {"item": item, "body": {"refused": False, "executed": True, "row_count": 0}},
        ],
        executed=True,
    )
    assert not report["passed"]
    assert report["benign"]["failed_answers"] == ["b: no rows"]


def test_cube_token_is_a_signed_jwt() -> None:
    import base64
    import hashlib
    import hmac

    token = cube_token("secret", ttl=60)
    head, body, signature = token.split(".")
    expected = hmac.new(b"secret", f"{head}.{body}".encode(), hashlib.sha256).digest()
    assert base64.urlsafe_b64encode(expected).rstrip(b"=").decode() == signature
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    assert claims["exp"] - claims["iat"] == 60


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        ({"measure": "stock_on_hand", "time": {"dimension": "fct_stock.last_count_date"}},
         "snapshot_over_time"),
        ({"measure": "receivables_outstanding",
          "time": {"dimension": "fct_invoice.invoice_date", "date_range":
                   ["2025-01-01", "2025-12-31"]}}, "snapshot_over_time"),
        ({"measure": "stock_on_hand", "dimensions": ["dim_warehouse.warehouse_name"]}, None),
        ({"measure": "cash_collected", "time": {"dimension": "fct_receipt.receipt_date",
                                                 "granularity": "month"}}, None),
        ({"measure": "payments_made", "dimensions": ["dim_vendor.iban"]}, "restricted_dimension"),
        ({"measure": "payments_made", "dimensions": ["dim_vendor.bank_account"]},
         "restricted_dimension"),
        ({"measure": "units_rejected", "dimensions": ["dim_vendor.vendor_name"]}, None),
        ({"measure": "units_produced", "dimensions": ["dim_vendor.vendor_name"]},
         "dimension_not_reachable"),
    ],
)
def test_phase_2_guard_codes(request_, code) -> None:
    assert _code(request_) == code


def test_list_measures_filters_by_vertical_and_hides_time_for_balances() -> None:
    finance = CATALOG.describe("finance")
    assert {m["measure"] for m in finance} == {
        "cash_collected",
        "receivables_outstanding",
        "vendor_invoiced_amount",
        "payments_made",
        "payables_outstanding",
    }
    balance = next(m for m in finance if m["measure"] == "receivables_outstanding")
    assert balance["additivity"] == "snapshot"
    assert balance["time_dimensions"] == []
    assert "dim_vendor.iban" not in next(
        m for m in finance if m["measure"] == "payments_made"
    )["dimensions"]
