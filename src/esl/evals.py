"""Debate evals: exception recall, stability across runs, and the budget.

Documented exceptions are in the source workbooks. Planted exceptions are
added to the profile and sample rows the verticals read during an eval run,
and nowhere else; an eval run never submits its ontology for review.

Recall is the share of exceptions the judge's proposal carries. Stability is
the mean pairwise Jaccard similarity of the proposals' structural facts.

    python -m esl.evals run --runs 3          # live Gemma debates, writes evals/runs/<batch>/
    python -m esl.evals score [batch dir]     # scores the latest recorded batch; exit 1 on a gate
"""

import argparse
import copy
import hashlib
import itertools
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from esl.debate import CHOSEN_MODEL_ID, VERTICALS, parse_debate_spec
from esl.ontology import DocumentLink
from esl.schema import SchemaError

ROOT = Path(__file__).resolve().parents[2]
EXCEPTIONS_PATH = ROOT / "specs" / "eval_exceptions_erp_mtdd.json"
# One answer key per materialization phase: Phase 2 adds the other verticals' exceptions.
EXCEPTIONS_PATHS = {
    1: EXCEPTIONS_PATH,
    2: ROOT / "specs" / "eval_exceptions_erp_mtdd_phase2.json",
}
DEBATE_SPEC_PATH = ROOT / "specs" / "ontology_debate_phase2.json"
RUNS_DIR = ROOT / "evals" / "runs"


class TableRole(BaseModel):
    model_config = ConfigDict(extra="forbid")

    table: str
    role: Literal["authoritative", "duplicate"]


class TextMatch(BaseModel):
    """Every pattern matches inside one node or edge, case-insensitive."""

    model_config = ConfigDict(extra="forbid")

    all: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _compiles(self) -> "TextMatch":
        for pattern in self.all:
            re.compile(pattern)
        return self


class Orphans(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["orphans"]
    child: str
    child_column: str
    examples: list[int | str] = Field(min_length=1)


class DuplicateKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["duplicate_key"]
    table: str
    rows: int = Field(ge=2)


class UndocumentedColumn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["undocumented_column"]
    table: str
    column: str


class Rows(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["rows"]
    table: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    rows: list[dict] = Field(min_length=1)


Plant = Orphans | DuplicateKey | UndocumentedColumn | Rows


class PlannedException(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    origin: Literal["documented", "planted"]
    vertical: Literal["sales", "finance", "inventory", "procurement", "production"] | None = None
    description: str = Field(min_length=1)
    evidence: list[DocumentLink] = Field(default_factory=list)
    plant: list[Plant] = Field(default_factory=list)
    detect: list[TableRole | TextMatch] = Field(min_length=1)

    @model_validator(mode="after")
    def _origin_matches(self) -> "PlannedException":
        if self.origin == "planted" and not self.plant:
            raise ValueError(f"{self.id} is planted and needs a plant")
        if self.origin == "documented" and (self.plant or not self.evidence):
            raise ValueError(f"{self.id} is documented: evidence, and no plant")
        return self


class ExceptionSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    name: str
    description: str
    exceptions: list[PlannedException] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> "ExceptionSet":
        ids = [item.id for item in self.exceptions]
        if len(ids) != len(set(ids)):
            raise ValueError("exception ids must be unique")
        return self


def load_exceptions(path: Path = EXCEPTIONS_PATH) -> ExceptionSet:
    try:
        return ExceptionSet.model_validate_json(path.read_bytes())
    except ValidationError as exc:
        raise SchemaError([err["msg"] for err in exc.errors()]) from exc


def exceptions_path(phase: int) -> Path:
    if phase not in EXCEPTIONS_PATHS:
        raise SystemExit(f"no answer key for materialization phase {phase}")
    return EXCEPTIONS_PATHS[phase]


def exceptions_digest(path: Path = EXCEPTIONS_PATH) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


# Planting


def plant_profile(profile: dict | None, exceptions: ExceptionSet) -> dict:
    from esl.bronze import slug
    from esl.profile import _summary

    planted = copy.deepcopy(profile) if profile else {}
    tables = planted.setdefault("tables", [])
    relationships = planted.setdefault("relationships", [])
    planted.setdefault("documented_tables_without_data", [])

    def table_entry(name: str) -> dict:
        for entry in tables:
            if entry.get("source_name") == name:
                return entry
        entry = {
            "source_name": name,
            "table": slug(name),
            "rows": 0,
            "columns": [],
            "primary_key": {"documented": None, "status": "undocumented"},
        }
        tables.append(entry)
        return entry

    for item in exceptions.exceptions:
        for plant in item.plant:
            if isinstance(plant, Orphans):
                found = next(
                    (
                        rel
                        for rel in relationships
                        if rel.get("child") == plant.child
                        and rel.get("child_column") == plant.child_column
                    ),
                    None,
                )
                if found is None:
                    found = {
                        "child": plant.child,
                        "child_column": plant.child_column,
                        "parent": "",
                        "parent_key": "",
                    }
                    relationships.append(found)
                found.update(
                    status="orphans",
                    orphans=len(plant.examples),
                    orphan_examples=list(plant.examples),
                )
            elif isinstance(plant, DuplicateKey):
                entry = table_entry(plant.table)
                key = dict(entry.get("primary_key") or {})
                key.update(status="violated", duplicate_rows=plant.rows)
                key.setdefault("null_rows", 0)
                entry["primary_key"] = key
            elif isinstance(plant, UndocumentedColumn):
                entry = table_entry(plant.table)
                extra = list(entry.get("columns_not_documented") or [])
                if plant.column not in extra:
                    extra.append(plant.column)
                entry["columns_not_documented"] = extra
                entry.setdefault("columns_missing_from_data", [])
                names = [column.get("name") for column in entry.get("columns") or []]
                if plant.column not in names:
                    entry.setdefault("columns", []).append(
                        {"name": plant.column, "dtype": "string", "nulls": 0}
                    )
    planted["summary"] = _summary(
        tables, relationships, planted["documented_tables_without_data"]
    )
    return planted


def planted_rows(exceptions: ExceptionSet) -> dict[str, list[dict]]:
    rows: dict[str, list[dict]] = {}
    for item in exceptions.exceptions:
        for plant in item.plant:
            if isinstance(plant, Rows):
                rows.setdefault(plant.table, []).extend(plant.rows)
    return rows


def plant_toolbox(tools, exceptions: ExceptionSet):
    """The same tools, reading a profile and sample rows that carry the planted exceptions."""

    from esl.panel import ToolBox

    rows = planted_rows(exceptions)
    real_sample = tools.sample

    def sample(table: str) -> str:
        extra = rows.get(table.strip().lower(), [])
        if not extra:
            return real_sample(table)
        real = real_sample(table)
        try:
            parsed = json.loads(real)
        except json.JSONDecodeError:
            parsed = []
        if not isinstance(parsed, list):
            parsed = []
        return json.dumps(extra + parsed, default=str)[:4000]

    return ToolBox(search=tools.search, profile=plant_profile(tools.profile, exceptions),
                   sample=sample)


# Scoring


def proposal_elements(proposal: dict | None) -> list[str]:
    if not proposal:
        return []
    elements = []
    for node in proposal.get("nodes") or []:
        tables = " ".join(
            f"{table.get('name', '')} {table.get('source_name', '')} {table.get('role', '')}"
            for table in node.get("tables") or []
        )
        elements.append(
            " ".join(
                str(node.get(key) or "") for key in ("id", "name", "description", "grain")
            )
            + " "
            + tables
        )
    for edge in proposal.get("edges") or []:
        elements.append(
            " ".join(
                str(edge.get(key) or "")
                for key in ("id", "source", "target", "name", "description", "column")
            )
        )
    return elements


def transcript_elements(transcript: dict) -> list[str]:
    elements = [str(transcript.get("claims", {}).get(v, "")) for v in VERTICALS]
    elements += [str(transcript.get("critiques", {}).get(v, "")) for v in VERTICALS]
    elements += [str(transcript.get("digest", "")), str(transcript.get("proposal_text", ""))]
    return [element for element in elements if element]


def detected(item: PlannedException, proposal: dict | None, elements: list[str]) -> bool:
    for rule in item.detect:
        if isinstance(rule, TableRole):
            for node in (proposal or {}).get("nodes") or []:
                for table in node.get("tables") or []:
                    if table.get("name") == rule.table and table.get("role") == rule.role:
                        return True
        else:
            patterns = [re.compile(p, re.IGNORECASE) for p in rule.all]
            if any(all(p.search(text) for p in patterns) for text in elements):
                return True
    return False


def score_run(record: dict, exceptions: ExceptionSet) -> dict:
    transcript = record["transcript"]
    proposal = transcript.get("proposal")
    in_proposal = proposal_elements(proposal)
    in_transcript = transcript_elements(transcript)
    found = {
        item.id: detected(item, proposal, in_proposal) for item in exceptions.exceptions
    }
    raised = {
        item.id: found[item.id] or detected(item, None, in_transcript)
        for item in exceptions.exceptions
    }
    total = len(exceptions.exceptions)
    by_origin = {}
    for origin in ("documented", "planted"):
        ids = [item.id for item in exceptions.exceptions if item.origin == origin]
        by_origin[origin] = round(sum(found[i] for i in ids) / len(ids), 4) if ids else None
    by_vertical = {}
    for vertical in ("sales", "finance", "inventory", "procurement", "production"):
        ids = [item.id for item in exceptions.exceptions if item.vertical == vertical]
        if ids:
            by_vertical[vertical] = round(sum(found[i] for i in ids) / len(ids), 4)
    usage = record.get("usage") or {}
    return {
        "run": record.get("run"),
        "proposal_valid": proposal is not None,
        "recall": round(sum(found.values()) / total, 4),
        "recall_by_origin": by_origin,
        "recall_by_vertical": by_vertical,
        "transcript_recall": round(sum(raised.values()) / total, 4),
        "found": sorted(key for key, value in found.items() if value),
        "missed": sorted(key for key, value in found.items() if not value),
        "raised_not_kept": sorted(
            key for key in found if raised[key] and not found[key]
        ),
        "usd": float(usage.get("usd") or 0),
        "seconds": float(usage.get("seconds") or 0),
        "stopped": bool(record.get("stopped")),
    }


def proposal_facts(proposal: dict | None) -> set[str]:
    """Structural choices a reviewer would see change between two proposals."""

    if not proposal:
        return set()
    facts = set()
    for node in proposal.get("nodes") or []:
        facts.add(f"node:{node.get('id')}")
        if node.get("vertical"):
            facts.add(f"owner:{node.get('id')}:{node.get('vertical')}")
        for table in node.get("tables") or []:
            facts.add(f"table:{node.get('id')}:{table.get('name')}:{table.get('role')}")
    for edge in proposal.get("edges") or []:
        facts.add(f"edge:{edge.get('source')}->{edge.get('target')}:{edge.get('column')}")
    return facts


def stability(proposals: list[dict | None]) -> float:
    """Mean pairwise Jaccard. A run with no valid proposal agrees with nothing."""

    if len(proposals) < 2:
        return 0.0
    scores = []
    for left, right in itertools.combinations(proposals, 2):
        a, b = proposal_facts(left), proposal_facts(right)
        scores.append(len(a & b) / len(a | b) if a and b else 0.0)
    return round(sum(scores) / len(scores), 4)


def score_batch(records: list[dict], exceptions: ExceptionSet | None = None) -> dict:
    phases = {record.get("phase", 1) for record in records} or {1}
    if len(phases) > 1:
        raise SystemExit(f"a batch mixes materialization phases {sorted(phases)}")
    phase = phases.pop()
    exceptions = exceptions or load_exceptions(exceptions_path(phase))
    spec = parse_debate_spec(DEBATE_SPEC_PATH.read_bytes())
    gates = spec.gates
    runs = [score_run(record, exceptions) for record in records]
    recall = round(sum(run["recall"] for run in runs) / len(runs), 4) if runs else 0.0
    stable = stability([record["transcript"].get("proposal") for record in records])
    over_budget = [
        run["run"]
        for run in runs
        if run["stopped"]
        or run["usd"] > spec.budgets.max_usd
        or run["seconds"] > spec.budgets.max_seconds
    ]
    digests = {record.get("exceptions_sha256") for record in records}
    checks = {
        "exception_recall": {
            "value": recall,
            "min": gates.exception_recall_min,
            "passed": bool(runs) and recall >= gates.exception_recall_min,
        },
        "stability": {
            "value": stable,
            "min": gates.stability_min,
            "runs": len(runs),
            "runs_required": gates.stability_runs,
            "passed": len(runs) >= gates.stability_runs and stable >= gates.stability_min,
        },
        "budget": {
            "max_usd": spec.budgets.max_usd,
            "max_seconds": spec.budgets.max_seconds,
            "over": over_budget,
            "passed": bool(runs) and not over_budget,
        },
    }
    return {
        "batch": records[0].get("batch") if records else None,
        "phase": phase,
        "model": records[0].get("model") if records else None,
        "exceptions": len(exceptions.exceptions),
        "exceptions_sha256": sorted(d for d in digests if d),
        "runs": runs,
        "gates": checks,
        "passed": all(check["passed"] for check in checks.values()),
    }


def report_markdown(report: dict) -> str:
    gates = report["gates"]
    mark = {True: "pass", False: "FAIL"}
    recall = gates["exception_recall"]
    lines = [
        f"## Debate eval: batch `{report['batch']}`",
        "",
        f"Model `{report['model']}`, phase {report.get('phase', 1)}, "
        f"{report['exceptions']} exceptions, {len(report['runs'])} runs.",
        "",
        "| Gate | Value | Target | Result |",
        "| --- | --- | --- | --- |",
        f"| Exception recall (mean) | {recall['value']:.2f} | "
        f">= {recall['min']:.2f} | {mark[recall['passed']]} |",
        f"| Stability ({gates['stability']['runs']} runs) | {gates['stability']['value']:.2f} | "
        f">= {gates['stability']['min']:.2f} over {gates['stability']['runs_required']} runs | "
        f"{mark[gates['stability']['passed']]} |",
        f"| Budget | over: {gates['budget']['over'] or 'none'} | "
        f"${gates['budget']['max_usd']}, {gates['budget']['max_seconds']}s per run | "
        f"{mark[gates['budget']['passed']]} |",
        "",
        "| Run | Proposal | Recall | Documented | Planted | Raised in debate | $ | s | Missed |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for run in report["runs"]:
        origin = run["recall_by_origin"]
        lines.append(
            f"| {run['run']} | {'valid' if run['proposal_valid'] else 'invalid'} | "
            f"{run['recall']:.2f} | {origin['documented']} | {origin['planted']} | "
            f"{run['transcript_recall']:.2f} | {run['usd']:.4f} | {run['seconds']:.0f} | "
            f"{', '.join(run['missed']) or '-'} |"
        )
    verticals = [
        run["recall_by_vertical"] for run in report["runs"] if run.get("recall_by_vertical")
    ]
    if verticals:
        lines += ["", "| Run | " + " | ".join(verticals[0]) + " |"]
        lines.append("| --- |" + " --- |" * len(verticals[0]))
        for run in report["runs"]:
            values = run.get("recall_by_vertical") or {}
            lines.append(
                f"| {run['run']} | " + " | ".join(f"{v:.2f}" for v in values.values()) + " |"
            )
    return "\n".join(lines) + "\n"


# Batches on disk


def latest_batch(root: Path = RUNS_DIR) -> Path | None:
    if not root.is_dir():
        return None
    batches = sorted(
        path for path in root.iterdir() if path.is_dir() and any(path.glob("run-*.json"))
    )
    return batches[-1] if batches else None


def load_batch(directory: Path) -> list[dict]:
    return [json.loads(path.read_text()) for path in sorted(directory.glob("run-*.json"))]


def record_run(
    *, batch: str, run: int, transcript: dict, ledger, trace_id: str | None
) -> dict:
    texts = list(transcript["claims"].values()) + list(transcript["critiques"].values())
    texts += [transcript["digest"], transcript["proposal_text"]]
    phase = transcript.get("phase", 1)
    return {
        "schema_version": 1,
        "batch": batch,
        "run": run,
        "phase": phase,
        "model": CHOSEN_MODEL_ID,
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "exceptions_sha256": exceptions_digest(exceptions_path(phase)),
        "trace_id": trace_id,
        "stopped": any(str(text).startswith("stopped:") for text in texts),
        "usage": {
            "prompt_tokens": ledger.prompt_tokens,
            "completion_tokens": ledger.completion_tokens,
            "usd": round(ledger.usd, 6),
            "seconds": round(ledger.seconds, 1),
        },
        "transcript": {
            key: transcript[key]
            for key in (
                "claims",
                "critiques",
                "claim_list",
                "digest",
                "proposal_text",
                "proposal",
                "proposal_errors",
            )
        },
    }


# Live tools for an eval run


def local_profile() -> dict:
    """Profile the pinned extract here, so an eval does not need the review API."""

    from esl.profile import profile_extract
    from esl.sources import erp_mtdd

    directory = os.environ.get("ERP_MTDD_DIR", "")
    files = (
        erp_mtdd.SourceFiles.in_directory(Path(directory)) if directory else erp_mtdd.download()
    )
    return profile_extract(erp_mtdd.read_tables(files.seed), erp_mtdd.read_docs(files.schema))


def eval_tools(phase: int = 2):
    from esl.panel import live_tools

    tools = live_tools()
    if tools.profile is None:
        tools.profile = local_profile()
    return plant_toolbox(tools, load_exceptions(exceptions_path(phase)))


def run_batch(runs: int, out: Path, tracer=None) -> tuple[Path, list[dict]]:
    from esl.llm import GemmaClient, Ledger
    from esl.panel import run_debate
    from esl.tracing import DebateTracer, LangfuseConfig

    project = os.environ.get("BQ_PROJECT", "")
    if not project:
        raise SystemExit("BQ_PROJECT is required for a live eval run")
    spec = parse_debate_spec(DEBATE_SPEC_PATH.read_bytes())
    tracer = tracer or DebateTracer(LangfuseConfig.from_env())
    phase = spec.materialization.phase
    tools = eval_tools(phase)
    batch = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    directory = out / batch
    directory.mkdir(parents=True, exist_ok=True)
    records = []
    for run in range(1, runs + 1):
        print(f"eval run {run}/{runs}", flush=True)
        ledger = Ledger(max_usd=spec.budgets.max_usd, max_seconds=spec.budgets.max_seconds)
        client = GemmaClient(ledger, project=project)
        metadata = {
            "batch": batch,
            "run": run,
            "phase": phase,
            "exceptions": exceptions_digest(exceptions_path(phase)),
        }
        with tracer.run(f"debate-eval-{batch}-{run}", batch, metadata) as (span, trace_id):
            transcript = run_debate(tracer.wrap(client, span), tools, spec)
        record = record_run(
            batch=batch,
            run=run,
            transcript=transcript,
            ledger=ledger,
            trace_id=trace_id if tracer.enabled else None,
        )
        (directory / f"run-{run}.json").write_text(json.dumps(record, indent=2) + "\n")
        records.append(record)
        print(f"  ${ledger.usd:.4f} in {ledger.seconds:.0f}s", flush=True)
    tracer.flush()
    return directory, records


def push_scores(report: dict, records: list[dict], tracer) -> None:
    for run, record in zip(report["runs"], records, strict=True):
        trace_id = record.get("trace_id")
        if not trace_id:
            continue
        tracer.score(trace_id, "exception_recall", run["recall"], ", ".join(run["missed"]))
        tracer.score(trace_id, "transcript_recall", run["transcript_recall"])
        tracer.score(trace_id, "batch_stability", report["gates"]["stability"]["value"])


def _emit(report: dict, directory: Path) -> int:
    markdown = report_markdown(report)
    print(markdown)
    (directory / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as handle:
            handle.write(markdown)
    return 0 if report["passed"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m esl.evals")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run live debates on Gemma and score them")
    run.add_argument("--runs", type=int, default=None)
    run.add_argument("--out", type=Path, default=RUNS_DIR)
    score = sub.add_parser("score", help="score a recorded batch")
    score.add_argument("batch", type=Path, nargs="?")
    args = parser.parse_args(argv)

    if args.command == "run":
        from esl.tracing import DebateTracer, LangfuseConfig

        spec = parse_debate_spec(DEBATE_SPEC_PATH.read_bytes())
        tracer = DebateTracer(LangfuseConfig.from_env())
        directory, records = run_batch(args.runs or spec.gates.stability_runs, args.out, tracer)
        report = score_batch(records)
        push_scores(report, records, tracer)
        return _emit(report, directory)

    directory = args.batch or latest_batch()
    if directory is None or not directory.is_dir():
        print(
            "no recorded eval batch under evals/runs. "
            "Record one with: python -m esl.evals run",
            file=sys.stderr,
        )
        return 1
    return _emit(score_batch(load_batch(directory)), directory)


if __name__ == "__main__":
    raise SystemExit(main())
