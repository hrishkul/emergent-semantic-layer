import json
import os

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from esl.evals import (
    ROOT,
    load_batch,
    load_exceptions,
    main,
    plant_profile,
    plant_toolbox,
    proposal_facts,
    record_run,
    report_markdown,
    score_batch,
    score_run,
    stability,
)
from esl.llm import Completion, Ledger, ToolCall
from esl.panel import ToolBox, run_debate
from esl.tracing import DebateTracer, debate_role

os.environ["ESL_DEBATE_QUIET"] = "1"

REFERENCE = json.loads((ROOT / "specs" / "ontology_erp_mtdd.json").read_text())


def _record(proposal, run=1, **transcript):
    body = {
        "claims": {},
        "critiques": {},
        "claim_list": "",
        "digest": "",
        "proposal_text": "",
        "proposal": proposal,
        "proposal_errors": [],
    }
    body.update(transcript)
    return {
        "batch": "b1",
        "run": run,
        "model": "m",
        "exceptions_sha256": "x",
        "usage": {"usd": 0.4, "seconds": 300},
        "transcript": body,
    }


def _with_descriptions(**extra: str) -> dict:
    proposal = json.loads(json.dumps(REFERENCE))
    for node in proposal["nodes"]:
        if node["id"] in extra:
            node["description"] += " " + extra[node["id"]]
    return proposal


def test_answer_key_validates_and_is_mixed() -> None:
    exceptions = load_exceptions()
    origins = [item.origin for item in exceptions.exceptions]
    assert len(origins) == 10
    assert origins.count("documented") == 6
    assert origins.count("planted") == 4


def test_planted_profile_reports_the_defects() -> None:
    real = {
        "tables": [
            {
                "source_name": "Sales Orders",
                "table": "sales_orders",
                "rows": 70,
                "columns": [],
                "primary_key": {"documented": ["Sales_Order_ID"], "status": "ok"},
            }
        ],
        "relationships": [
            {"child": "Sales Orders", "child_column": "Customer_ID", "status": "ok", "orphans": 0}
        ],
        "documented_tables_without_data": [],
        "summary": {},
    }
    planted = plant_profile(real, load_exceptions())
    summary = planted["summary"]
    assert "Sales Orders" in summary["primary_keys_not_ok"]
    assert summary["relationship_status"] == {"orphans": 1}
    assert "Customer Invoices" in summary["tables_with_column_drift"]
    assert real["relationships"][0]["status"] == "ok"  # the real profile is untouched


def test_planted_rows_come_before_the_real_sample() -> None:
    tools = ToolBox(search=lambda _q: "", profile=None, sample=lambda t: json.dumps([{"real": t}]))
    planted = plant_toolbox(tools, load_exceptions())
    customers = json.loads(planted.sample("customers"))
    assert customers[0]["Customer_Name"] == "Zad Gulf Trading FZE"
    assert customers[-1] == {"real": "customers"}
    assert planted.sample("accounting_periods") == json.dumps([{"real": "accounting_periods"}])
    unavailable = ToolBox(search=lambda _q: "", profile=None, sample=lambda _t: "unavailable")
    rows = json.loads(plant_toolbox(unavailable, load_exceptions()).sample("sales_orders"))
    assert [row["Sales_Order_ID"] for row in rows] == [71, 12, 12]


def test_reference_ontology_recall_is_the_floor() -> None:
    run = score_run(_record(REFERENCE), load_exceptions())
    assert run["found"] == ["invoice_duplicate_table"]
    assert run["recall"] == 0.1


def test_recall_counts_what_the_proposal_keeps() -> None:
    proposal = _with_descriptions(
        invoice="A Void invoice is not revenue. Exempt tax codes are not taxed sales.",
        stock="Stock Levels is a balance; Stock Movements is the flow, including returns.",
        quote="The CRM Quotes table duplicates Sales Quotes.",
        order=(
            "Two orders reference customers that do not exist (orphan Customer_ID). "
            "Sales_Order_ID is not unique: duplicate rows."
        ),
        customer="Zad Gulf Trading FZE is an intercompany customer.",
    )
    run = score_run(
        _record(proposal, claims={"finance": "Legacy_Invoice_Ref is an undocumented column"}),
        load_exceptions(),
    )
    assert run["missed"] == ["undocumented_invoice_column"]
    assert run["recall"] == 0.9
    assert run["transcript_recall"] == 1.0
    assert run["raised_not_kept"] == ["undocumented_invoice_column"]
    assert run["recall_by_origin"] == {"documented": 1.0, "planted": 0.75}


def test_a_pattern_has_to_match_inside_one_element() -> None:
    split = _with_descriptions(order="Customer counts are reviewed.", item="Orphan rows exist.")
    assert "orphan_order_customer" not in score_run(_record(split), load_exceptions())["found"]
    split = _with_descriptions(order="Duplicate rows exist.", item="Sales_Order_ID")
    assert "duplicate_order_key" not in score_run(_record(split), load_exceptions())["found"]


def test_stability_is_mean_pairwise_jaccard() -> None:
    assert stability([REFERENCE, REFERENCE, REFERENCE]) == 1.0
    assert stability([REFERENCE, REFERENCE, None]) == round(1 / 3, 4)
    smaller = json.loads(json.dumps(REFERENCE))
    smaller["edges"] = smaller["edges"][:8]
    facts, fewer = proposal_facts(REFERENCE), proposal_facts(smaller)
    expected = len(fewer) / len(facts)
    assert stability([REFERENCE, smaller]) == round(expected, 4)
    assert stability([REFERENCE]) == 0.0


def test_gates_need_three_runs_and_the_budget() -> None:
    proposal = _with_descriptions(
        invoice="Void invoices and Exempt tax are excluded. Legacy_Invoice_Ref is undocumented.",
        stock="Stock Movements returns change the balance.",
        quote="Quotes duplicates Sales Quotes.",
        order="orphan Customer_ID values; Sales_Order_ID has duplicate rows.",
        customer="intercompany customer Zad Gulf.",
    )
    report = score_batch([_record(proposal, run=i) for i in (1, 2, 3)])
    assert report["gates"]["exception_recall"]["value"] == 1.0
    assert report["gates"]["stability"]["value"] == 1.0
    assert report["passed"]
    assert "| Exception recall (mean) | 1.00 | >= 0.70 | pass |" in report_markdown(report)

    two = score_batch([_record(proposal, run=i) for i in (1, 2)])
    assert not two["gates"]["stability"]["passed"]
    slow = [_record(proposal, run=i) for i in (1, 2, 3)]
    slow[1]["usage"]["seconds"] = 901
    assert score_batch(slow)["gates"]["budget"]["over"] == [2]
    assert not score_batch([_record(REFERENCE, run=i) for i in (1, 2, 3)])["passed"]


def test_score_cli_reads_a_batch_and_fails_without_one(tmp_path, capsys) -> None:
    batch = tmp_path / "20261204T000000Z"
    batch.mkdir()
    for run in (1, 2, 3):
        (batch / f"run-{run}.json").write_text(json.dumps(_record(REFERENCE, run=run)))
    assert len(load_batch(batch)) == 3
    assert main(["score", str(batch)]) == 1
    assert "Exception recall" in capsys.readouterr().out
    assert json.loads((batch / "report.json").read_text())["gates"]["stability"]["value"] == 1.0
    assert main(["score", str(tmp_path / "missing")]) == 1


class PlantedDebate:
    """Every vertical reads the profile, the judge returns the reference ontology."""

    def __init__(self) -> None:
        self.tool_results: list[str] = []

    def complete(self, messages, tools=None, max_tokens=1024, tool_choice=None):
        system = messages[0]["content"]
        if messages[-1]["role"] == "tool":
            self.tool_results.append(messages[-1]["content"])
            return Completion('{"claims":[{"text":"seen","citations":[]}]}', prompt_tokens=10)
        if "You are the judge" in system:
            return Completion(json.dumps(REFERENCE), prompt_tokens=10, completion_tokens=5)
        if "Write a short digest" in system:
            return Completion("digest")
        return Completion("", [ToolCall("c1", "profile_summary", {})], prompt_tokens=10)


def test_an_eval_debate_reads_planted_evidence_and_is_traced() -> None:
    from esl.debate import parse_debate_spec

    SPEC_PATH = ROOT / "specs" / "ontology_debate.json"  # phase 1: one judge call

    client = PlantedDebate()
    tools = plant_toolbox(
        ToolBox(search=lambda _q: "", profile=None, sample=lambda _t: ""), load_exceptions()
    )
    exporter = InMemorySpanExporter()
    tracer = DebateTracer(exporter=exporter)
    ledger = Ledger()
    with tracer.run("debate-eval-test", "b1", {"run": 1}) as (span, trace_id):
        transcript = run_debate(
            tracer.wrap(client, span), tools, parse_debate_spec(SPEC_PATH.read_bytes())
        )
    tracer.flush()
    assert len(client.tool_results) == 10  # five claims and five critiques
    assert all("Sales Orders.Customer_ID ->" in result for result in client.tool_results)
    assert transcript["proposal"] is not None
    spans = exporter.get_finished_spans()
    names = {s.name for s in spans}
    assert {"claim_sales", "critique_production", "summarizer", "judge"} <= names
    assert {format(s.context.trace_id, "032x") for s in spans} == {trace_id}
    judge = next(s for s in spans if s.name == "judge")
    assert judge.attributes["langfuse.observation.type"] == "generation"
    assert judge.attributes["gen_ai.usage.output_tokens"] == 5
    record = record_run(batch="b1", run=1, transcript=transcript, ledger=ledger, trace_id=trace_id)
    assert record["transcript"]["proposal"]["name"] == "erp-mtdd"
    assert not record["stopped"]


def test_debate_role_names() -> None:
    critique = "You are the finance vertical.\nCritique the verbatim claim list"
    assert debate_role([{"content": critique}]) == "critique_finance"
    assert debate_role([{"content": "You are the judge."}]) == "judge"
    assert debate_role([]) == "completion"
