"""Propose a checked-in spec for review: an ontology or a KPI registry.

The parent is the newest approved version of the same artifact, so the
reviewer sees what the proposal replaces. A person approves; nothing here does.

    ESL_API_URL=http://127.0.0.1:8091 python -m esl.propose ontology specs/ontology_erp_mtdd_v2.json
    ESL_API_URL=... python -m esl.propose kpi_registry specs/kpi_registry_erp_mtdd_v2.json
"""

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

from esl.kpi import parse_kpi_registry
from esl.ontology import parse_ontology
from esl.schema import SchemaError, canonical_json

PARSERS = {"ontology": parse_ontology, "kpi_registry": parse_kpi_registry}


def newest_approved(artifacts: list[dict], kind: str, name: str) -> dict | None:
    """The approved artifact of this kind and name with the highest version."""

    matching = [a for a in artifacts if a["kind"] == kind and a["logical_name"] == name]
    return max(matching, key=lambda a: a["version"], default=None)


def summary_for(kind: str, document) -> str:
    if kind == "ontology":
        slices = getattr(document, "slices", None) or [getattr(document, "slice", "sales")]
        return (
            f"Ontology schema version {document.schema_version}: {len(document.nodes)} nodes, "
            f"{len(document.edges)} edges, slices {', '.join(slices)}."
        )
    return (
        f"KPI registry schema version {document.schema_version}: "
        f"{len(document.kpis)} KPIs: {', '.join(k.id for k in document.kpis)}."
    )


def _get(api_url: str, path: str):
    with urllib.request.urlopen(f"{api_url}{path}", timeout=30) as response:
        return json.loads(response.read())


def main(argv: list[str] | None = None) -> int:
    from esl.control_plane import ControlPlane

    parser = argparse.ArgumentParser(prog="python -m esl.propose")
    parser.add_argument("kind", choices=sorted(PARSERS))
    parser.add_argument("path", type=Path)
    parser.add_argument("--summary", default="")
    args = parser.parse_args(argv)

    api_url = os.environ.get("ESL_API_URL", "").rstrip("/")
    if not api_url:
        print("ESL_API_URL is required", file=sys.stderr)
        return 1
    try:
        document = PARSERS[args.kind](args.path.read_bytes())
    except SchemaError as exc:
        for error in exc.errors:
            print(f"error: {error}", file=sys.stderr)
        return 1

    approved = [
        _get(api_url, f"/artifacts/{proposal['artifact_id']}")
        for proposal in _get(api_url, "/proposals?status=approved")
    ]
    parent = newest_approved(approved, args.kind, document.name)
    plane = ControlPlane(api_url, os.environ.get("ESL_ACTOR") or "spec", timeout=60)
    result = plane.propose(
        kind=args.kind,
        name=document.name,
        content=json.loads(canonical_json(document)),
        summary=args.summary or summary_for(args.kind, document),
        parent_artifact_id=parent["id"] if parent else None,
    )
    artifact, proposal = result["artifact"], result.get("proposal")
    if proposal is None:
        print(f"{args.kind} unchanged: version {artifact['version']}")
    else:
        base = f", replacing version {parent['version']}" if parent else ""
        print(f"{args.kind} version {artifact['version']}{base}: proposal {proposal['id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
