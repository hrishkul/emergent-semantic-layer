import json
import os
import threading

from esl.debate import VERTICALS, parse_debate_spec
from esl.llm import Completion
from esl.ontology import FOUNDATION_NODES
from esl.panel import SPEC_PATH, ToolBox, _parse_plan, run_debate
from esl.tracing import debate_role
from tests.test_compile import ONTOLOGY_V2

os.environ["ESL_DEBATE_QUIET"] = "1"


def _plan_reply() -> str:
    nodes = []
    for node in ONTOLOGY_V2["nodes"]:
        table = next(t for t in node["tables"] if t["role"] == "authoritative")
        nodes.append(
            {
                "id": node["id"],
                "vertical": node["vertical"],
                "table": table["name"],
                "source_name": table["source_name"],
            }
        )
    return json.dumps({"nodes": nodes})


def _shard_reply(scope: str) -> str:
    ids = {n["id"] for n in ONTOLOGY_V2["nodes"] if n["vertical"] == scope}
    nodes = [
        {k: v for k, v in n.items() if k != "vertical"}
        for n in ONTOLOGY_V2["nodes"]
        if n["id"] in ids
    ]
    edges = [e for e in ONTOLOGY_V2["edges"] if e["source"] in ids]
    return json.dumps({"nodes": nodes, "edges": edges})


class Judge:
    """Claims and critiques are placeholders; the judge returns the version 2 spec."""

    def __init__(self, broken: dict | None = None) -> None:
        self.broken = dict(broken or {})
        self.roles: list[str] = []
        self.messages: dict[str, list[dict]] = {}
        self.lock = threading.Lock()

    def complete(self, messages, tools=None, max_tokens=1024, tool_choice=None):
        role = debate_role(messages)
        with self.lock:
            self.roles.append(role)
            self.messages.setdefault(role, messages)
        if role.startswith("claim_") or role.startswith("critique_"):
            return Completion('{"claims":[{"text":"x","citations":[]}]}')
        if role == "summarizer":
            return Completion("digest")
        if role == "judge_plan":
            return Completion(_plan_reply())
        if role == "judge_repair":
            scope = next(s for s in self.broken if f"{s} part" in messages[0]["content"])
            return Completion(_shard_reply(scope))
        scope = role.removeprefix("judge_")
        if scope in self.broken:
            return Completion(self.broken[scope])
        return Completion(_shard_reply(scope))


def _run(judge: Judge) -> dict:
    tools = ToolBox(search=lambda _q: "", profile=None, sample=lambda _t: "")
    return run_debate(judge, tools, parse_debate_spec(SPEC_PATH.read_bytes()))


def test_the_default_spec_is_phase_2() -> None:
    spec = parse_debate_spec(SPEC_PATH.read_bytes())
    assert spec.materialization.phase == 2
    assert sorted(spec.materialization.slices) == sorted(VERTICALS)


def test_the_judge_plans_then_writes_each_part_and_the_proposal_is_version_2() -> None:
    judge = Judge()
    transcript = _run(judge)
    assert transcript["phase"] == 2
    assert transcript["proposal_errors"] == []
    proposal = transcript["proposal"]
    assert proposal["schema_version"] == 2
    key = lambda doc: (  # noqa: E731
        sorted(json.dumps(n, sort_keys=True) for n in doc["nodes"]),
        sorted(json.dumps(e, sort_keys=True) for e in doc["edges"]),
    )
    assert key(proposal) == key(ONTOLOGY_V2)
    assert judge.roles.count("judge_plan") == 1
    assert sorted(r for r in judge.roles if r.startswith("judge_") and r != "judge_plan") == [
        "judge_finance",
        "judge_inventory",
        "judge_procurement",
        "judge_production",
        "judge_sales",
        "judge_shared",
    ]
    finance = judge.messages["judge_finance"][0]["content"]
    assert "ids and no others: receipt, vendor_invoice, vendor_invoice_line, payment" in finance
    assert '"id": "vendor"' in finance  # the whole plan, so edges can target other parts
    claims = judge.messages["claim_inventory"][0]["content"]
    assert "Every vertical is materialized in this phase, yours included" in claims


def test_a_broken_part_is_repaired_once() -> None:
    judge = Judge(broken={"production": "not json"})
    transcript = _run(judge)
    assert judge.roles.count("judge_repair") == 1
    assert transcript["proposal"] is not None
    assert transcript["proposal_errors"] == []


def test_what_stays_broken_is_left_out_and_listed() -> None:
    reply = json.loads(_shard_reply("procurement"))
    reply["edges"].append(
        {
            "id": "vendor_ghost",
            "source": "vendor",
            "target": "ghost",
            "name": "ghost",
            "description": "x",
            "column": "Ghost_ID",
            "documents": [{"sheet": "Relationships", "locator": "x"}],
        }
    )
    judge = Judge(broken={"procurement": json.dumps(reply)})
    transcript = _run(judge)
    assert transcript["proposal"] is not None
    assert "dropped edge vendor_ghost: target ghost has no node" in transcript["proposal_errors"]
    assert not any(e["id"] == "vendor_ghost" for e in transcript["proposal"]["edges"])


def test_a_plan_without_the_foundation_fails_after_one_repair() -> None:
    plan = json.loads(_plan_reply())
    plan["nodes"] = [n for n in plan["nodes"] if n["id"] != "stock"]
    parsed, errors = _parse_plan(json.dumps(plan))
    assert errors == ["plan: shared foundation nodes missing: stock"]
    plan["nodes"].append({"id": "stock", "vertical": "inventory", "table": "stock_levels"})
    parsed, errors = _parse_plan(json.dumps(plan))
    assert errors == []
    assert next(n for n in parsed if n["id"] == "stock")["vertical"] == "shared"
    assert set(FOUNDATION_NODES) <= {n["id"] for n in parsed}
