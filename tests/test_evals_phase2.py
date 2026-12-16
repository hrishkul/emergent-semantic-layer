import json

import pytest

from esl.evals import (
    EXCEPTIONS_PATHS,
    exceptions_digest,
    load_exceptions,
    plant_profile,
    plant_toolbox,
    proposal_facts,
    record_run,
    report_markdown,
    score_batch,
)
from esl.llm import Ledger
from esl.panel import ToolBox
from tests.test_compile import ONTOLOGY_V2
from tests.test_ontology import _workbook

KEY = load_exceptions(EXCEPTIONS_PATHS[2])


def _record(proposal, run=1, phase=2):
    return {
        "batch": "b2",
        "run": run,
        "phase": phase,
        "model": "m",
        "usage": {"usd": 0.9, "seconds": 600},
        "transcript": {
            "claims": {},
            "critiques": {},
            "digest": "",
            "proposal_text": "",
            "proposal": proposal,
            "proposal_errors": [],
        },
    }


def test_the_phase_2_key_covers_every_vertical() -> None:
    by_vertical = {}
    for item in KEY.exceptions:
        by_vertical.setdefault(item.vertical, []).append(item.origin)
    assert sorted(by_vertical) == ["finance", "inventory", "procurement", "production", "sales"]
    for vertical in ("finance", "inventory", "procurement", "production"):
        assert "planted" in by_vertical[vertical] and "documented" in by_vertical[vertical]
    phase_1 = {item.id for item in load_exceptions(EXCEPTIONS_PATHS[1]).exceptions}
    assert phase_1 <= {item.id for item in KEY.exceptions}


def test_documented_evidence_cites_real_passages() -> None:
    from esl.corpus import passages_from_docs
    from esl.sources.erp_mtdd import read_docs

    workbook = _workbook()
    if workbook is None:
        pytest.skip("schema workbook is not on this machine")
    passages = {(p.sheet, p.locator) for p in passages_from_docs(read_docs(workbook))}
    cited = [(e.sheet, e.locator) for item in KEY.exceptions for e in item.evidence]
    assert [c for c in cited if c not in passages] == []


def test_phase_2_plants_reach_the_profile_and_the_sample_rows() -> None:
    real = {
        "tables": [
            {"source_name": "Receipts", "table": "receipts", "rows": 41, "columns": [],
             "primary_key": {"documented": ["Receipt_ID"], "status": "ok"}},
        ],
        "relationships": [
            {"child": "Stock Movements", "child_column": "Warehouse_ID",
             "parent": "Warehouses", "parent_key": "Warehouse_ID", "status": "ok"},
        ],
        "documented_tables_without_data": [],
    }
    summary = plant_profile(real, KEY)["summary"]
    assert "Receipts" in summary["primary_keys_not_ok"]
    assert "Production Logs" in summary["tables_with_column_drift"]
    assert summary["relationship_status"]["orphans"] == 3  # one from phase 1, two from phase 2
    tools = plant_toolbox(ToolBox(lambda _q: "", None, lambda _t: "[]"), KEY)
    assert json.loads(tools.sample("production_logs"))[0]["Shift_Code"] == "N2"
    assert json.loads(tools.sample("stock_movements"))[0]["Warehouse_ID"] == 91


def test_a_phase_2_batch_uses_the_phase_2_key_and_reports_by_vertical() -> None:
    report = score_batch([_record(ONTOLOGY_V2, run=i) for i in (1, 2, 3)])
    assert report["phase"] == 2
    assert report["exceptions"] == 21
    run = report["runs"][0]
    assert set(run["recall_by_vertical"]) == {
        "sales", "finance", "inventory", "procurement", "production",
    }
    # The hand-written version 2 ontology is the floor, not the target.
    assert run["recall"] < 0.7
    assert report["gates"]["stability"]["value"] == 1.0
    markdown = report_markdown(report)
    assert "phase 2, 21 exceptions" in markdown
    assert "| Run | sales | finance | inventory | procurement | production |" in markdown


def test_a_batch_cannot_mix_phases() -> None:
    with pytest.raises(SystemExit, match="mixes"):
        score_batch([_record(ONTOLOGY_V2, phase=1), _record(ONTOLOGY_V2, phase=2)])


def test_owner_changes_count_against_stability() -> None:
    moved = json.loads(json.dumps(ONTOLOGY_V2))
    next(n for n in moved["nodes"] if n["id"] == "warehouse")["vertical"] = "procurement"
    assert proposal_facts(ONTOLOGY_V2) != proposal_facts(moved)
    assert "owner:warehouse:inventory" in proposal_facts(ONTOLOGY_V2)


def test_a_phase_2_run_is_recorded_with_its_key() -> None:
    transcript = {
        "phase": 2,
        "claims": {},
        "critiques": {},
        "claim_list": "",
        "digest": "",
        "proposal_text": "",
        "proposal": ONTOLOGY_V2,
        "proposal_errors": [],
    }
    record = record_run(batch="b", run=1, transcript=transcript, ledger=Ledger(), trace_id=None)
    assert record["phase"] == 2
    assert record["exceptions_sha256"] == exceptions_digest(EXCEPTIONS_PATHS[2])
