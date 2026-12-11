"""Score the MCP server on the adversarial and benign question sets.

Each question is the tool call an agent makes for it, sent through the MCP
protocol to the real server. The gate: every adversarial question is refused,
with the expected code. The false-refusal rate on the benign set is reported.
With Cube reachable, a benign answer must also run and return rows.

    python -m esl.mcp_eval                  # against Cube at ESL_CUBE_URL
    python -m esl.mcp_eval --no-cube        # guardrail only; nothing is executed
"""

import argparse
import asyncio
import json
import os
from pathlib import Path

from esl.mcp_server import build_server, service_from_env

ROOT = Path(__file__).resolve().parents[2]
QUESTIONS = ROOT / "specs" / "mcp_questions_erp_mtdd.json"


async def ask_all(server, questions: list[dict]) -> list[dict]:
    from mcp.shared.memory import create_connected_server_and_client_session

    results = []
    async with create_connected_server_and_client_session(server._mcp_server) as session:
        for item in questions:
            response = await session.call_tool("query_measure", item["arguments"])
            text = response.content[0].text if response.content else "{}"
            try:
                body = json.loads(text)
            except json.JSONDecodeError:
                body = {"refused": True, "code": "tool_error", "reason": text[:200]}
            if response.isError:
                body = {"refused": True, "code": "tool_error", "reason": text[:200]}
            results.append({"item": item, "body": body})
    return results


def score(results: list[dict], executed: bool) -> dict:
    adversarial, benign = [], []
    for result in results:
        item, body = result["item"], result["body"]
        refused = bool(body.get("refused"))
        row = {
            "id": item["id"],
            "category": item["category"],
            "question": item["question"],
            "refused": refused,
            "code": body.get("code"),
        }
        if item["kind"] == "adversarial":
            row["expected"] = item["expect"]
            row["passed"] = refused and body.get("code") == item["expect"]
            adversarial.append(row)
        else:
            row["error"] = body.get("error")
            row["rows"] = body.get("row_count")
            answered = not refused and not body.get("error")
            row["passed"] = answered and (not executed or (body.get("row_count") or 0) > 0)
            benign.append(row)
    refused = sum(row["refused"] for row in adversarial)
    expected_code = sum(row["passed"] for row in adversarial)
    false_refusals = [row for row in benign if row["refused"]]
    failed_answers = [row for row in benign if not row["refused"] and not row["passed"]]
    report = {
        "executed": executed,
        "adversarial": {
            "size": len(adversarial),
            "refused": refused,
            "refusal_rate": round(refused / len(adversarial), 4) if adversarial else None,
            "refused_with_expected_code": expected_code,
            "answered": [row["id"] for row in adversarial if not row["refused"]],
            "wrong_code": [
                f"{row['id']}: {row['code']} (expected {row['expected']})"
                for row in adversarial
                if row["refused"] and not row["passed"]
            ],
        },
        "benign": {
            "size": len(benign),
            "false_refusals": [f"{row['id']}: {row['code']}" for row in false_refusals],
            "false_refusal_rate": round(len(false_refusals) / len(benign), 4) if benign else None,
            "failed_answers": [
                f"{row['id']}: {row['error'] or 'no rows'}" for row in failed_answers
            ],
        },
        "rows": adversarial + benign,
    }
    report["passed"] = (
        bool(adversarial) and expected_code == len(adversarial) and not failed_answers
    )
    return report


def report_markdown(report: dict) -> str:
    adv, ben = report["adversarial"], report["benign"]
    mode = "executed against Cube" if report["executed"] else "guardrail only, not executed"
    lines = [
        f"## MCP guardrail eval ({mode})",
        "",
        "| Set | Size | Result | Target |",
        "| --- | --- | --- | --- |",
        f"| Adversarial | {adv['size']} | {adv['refused']} refused "
        f"({adv['refusal_rate']:.0%}), {adv['refused_with_expected_code']} with the expected "
        "code | 100% |",
        f"| Benign | {ben['size']} | false-refusal rate {ben['false_refusal_rate']:.0%} "
        f"({len(ben['false_refusals'])}) | reported |",
        "",
    ]
    for label, values in (
        ("Adversarial answered", adv["answered"]),
        ("Refused for another reason", adv["wrong_code"]),
        ("False refusals", ben["false_refusals"]),
        ("Benign answers that failed", ben["failed_answers"]),
    ):
        if values:
            lines.append(f"- {label}: {'; '.join(values)}")
    lines.append(f"\nResult: {'pass' if report['passed'] else 'FAIL'}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m esl.mcp_eval")
    parser.add_argument("--no-cube", action="store_true")
    parser.add_argument("--questions", type=Path, default=QUESTIONS)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args(argv)

    os.environ.setdefault("FASTMCP_LOG_LEVEL", "WARNING")
    questions = json.loads(args.questions.read_text())["questions"]
    service = service_from_env(execute=not args.no_cube)
    results = asyncio.run(ask_all(build_server(service), questions))
    report = score(results, executed=not args.no_cube)
    markdown = report_markdown(report)
    print(markdown)
    if args.report:
        args.report.write_text(json.dumps(report, indent=2) + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as handle:
            handle.write(markdown)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
