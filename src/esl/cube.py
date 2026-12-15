"""Compile an approved ontology and KPI registry into a Cube manifest.

A plain function, as for dbt: the same inputs give the same manifest. The
manifest is a ``cube_manifest`` artifact a person approves, and the files in
``cube/model/`` are rendered from it. Cube serves only the KPI registry's
measures; nothing else can be aggregated through it.

- One cube per gold fact. Its measures are the KPIs on that node.
- One cube per gold dimension. Dimensions only, no measures.
- A fact joins each dimension it holds a key to, many to one.

    python -m esl.cube build                  # writes cube/
    python -m esl.cube check                  # exit 1 if cube/ differs
    python -m esl.cube verify --duckdb PATH   # every table and column exists in the warehouse
    python -m esl.cube check-sql-api --duckdb PATH [--uri postgresql://...]
    python -m esl.cube submit                 # propose the manifest for review
"""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from esl.compile import (
    GOLD,
    HEADER,
    KPI_PATH,
    ONTOLOGY_PATH,
    Plan,
    catalog,
    load_docs,
    plan_project,
)
from esl.kpi import additivity, kpi_vertical, parse_kpi_registry
from esl.ontology import owner, parse_ontology
from esl.schema import SchemaError, canonical_json

ROOT = Path(__file__).resolve().parents[2]
CUBE_DIR = ROOT / "cube"
_NAME = r"^[a-z][a-z0-9_]{0,62}$"
_DIMENSION_TYPES = {
    "BIGINT": "number",
    "INT": "number",
    "DECIMAL": "number",
    "VARCHAR": "string",
    "TEXT": "string",
    "TIME": "string",
    "DATE": "time",
    "DATETIME": "time",
    "BOOLEAN": "boolean",
}


class Measure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=_NAME)
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    type: Literal["sum", "count", "count_distinct"]
    sql: str | None = None
    kpi: str = Field(pattern=_NAME)
    vertical: Literal["sales", "finance", "inventory", "procurement", "production"]
    # A snapshot is a balance: it adds up across things, never across time.
    additivity: Literal["additive", "snapshot"]

    @model_validator(mode="after")
    def _sql_matches_type(self) -> "Measure":
        if (self.type == "count") != (self.sql is None):
            raise ValueError(f"{self.name}: a count has no sql; sum and count_distinct do")
        return self


class Dimension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=_NAME)
    sql: str = Field(min_length=1)
    type: Literal["number", "string", "time", "boolean"]
    primary_key: bool = False


class Join(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=_NAME)
    relationship: Literal["many_to_one"]
    sql: str = Field(min_length=1)


class Cube(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=_NAME)
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    node: str = Field(pattern=_NAME)
    vertical: Literal["shared", "sales", "finance", "inventory", "procurement", "production"]
    sql_table: str = Field(pattern=r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
    measures: list[Measure] = Field(default_factory=list)
    dimensions: list[Dimension] = Field(min_length=1)
    joins: list[Join] = Field(default_factory=list)


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    sha256: str


class CubeManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    ontology: Source
    kpi_registry: Source
    cubes: list[Cube] = Field(min_length=1)


def parse_cube_manifest(data: bytes) -> CubeManifest:
    try:
        manifest = CubeManifest.model_validate_json(data)
    except ValidationError as exc:
        raise SchemaError([err["msg"] for err in exc.errors()]) from exc
    enforce_manifest(manifest)
    return manifest


def enforce_manifest(manifest: CubeManifest) -> None:
    errors: list[str] = []
    names = [cube.name for cube in manifest.cubes]
    if len(names) != len(set(names)):
        errors.append("cube names must be unique")
    known = set(names)
    measures = [m.name for cube in manifest.cubes for m in cube.measures]
    if len(measures) != len(set(measures)):
        errors.append("measure names must be unique across cubes")
    for cube in manifest.cubes:
        if not cube.sql_table.startswith(f"{GOLD}."):
            errors.append(f"{cube.name}: Cube reads gold only, not {cube.sql_table}")
        keys = [d.name for d in cube.dimensions if d.primary_key]
        if len(keys) != 1:
            errors.append(f"{cube.name} needs exactly one primary key dimension")
        dims = [d.name for d in cube.dimensions]
        if len(dims) != len(set(dims)):
            errors.append(f"{cube.name}: dimension names must be unique")
        if set(dims) & {m.name for m in cube.measures}:
            errors.append(f"{cube.name}: a measure and a dimension share a name")
        for join in cube.joins:
            if join.name not in known:
                errors.append(f"{cube.name} joins unknown cube {join.name}")
    if errors:
        raise SchemaError(errors)


def build_manifest(plan: Plan) -> CubeManifest:
    nodes = {node.id: node for node in plan.ontology.nodes}
    kpis: dict[str, list] = {}
    for kpi in plan.registry.kpis:
        kpis.setdefault(kpi.node, []).append(kpi)
    cubes = []
    for node, fact in plan.facts.items():
        table = plan.tables[node]
        dimensions = [Dimension(name=f"{node}_key", sql=f"{{CUBE}}.{node}_key", type="number",
                                primary_key=True)]
        dimensions += [
            Dimension(name=key.name, sql=f"{{CUBE}}.{key.name}", type="number")
            for key in fact.keys
        ]
        dimensions += _columns(table)
        measures = []
        for kpi in kpis[node]:
            column = table.column(kpi.measure.column)
            measures.append(
                Measure(
                    name=kpi.id,
                    title=kpi.name,
                    description=kpi.description,
                    type=kpi.aggregation,
                    sql=None if kpi.aggregation == "count" else f"{{CUBE}}.{column.name}",
                    kpi=kpi.id,
                    vertical=kpi_vertical(kpi),
                    additivity=additivity(kpi),
                )
            )
        joins = [
            Join(
                name=f"dim_{key.target}",
                relationship="many_to_one",
                sql=f"{{CUBE}}.{key.name} = {{dim_{key.target}}}.{key.target}_key",
            )
            for key in fact.keys
        ]
        cubes.append(
            Cube(
                name=f"fct_{node}",
                title=nodes[node].name,
                description=f"{nodes[node].description} Grain: {nodes[node].grain}.",
                node=node,
                vertical=owner(plan.ontology, node),
                sql_table=f"{GOLD}.fct_{node}",
                measures=measures,
                dimensions=_unique(dimensions),
                joins=joins,
            )
        )
    for node in plan.dims:
        table = plan.tables[node]
        dimensions = [Dimension(name=f"{node}_key", sql=f"{{CUBE}}.{node}_key", type="number",
                                primary_key=True)]
        cubes.append(
            Cube(
                name=f"dim_{node}",
                title=nodes[node].name,
                description=nodes[node].description,
                node=node,
                vertical=owner(plan.ontology, node),
                sql_table=f"{GOLD}.dim_{node}",
                dimensions=_unique(dimensions + _columns(table)),
            )
        )
    manifest = CubeManifest(
        schema_version=1,
        name=plan.ontology.name,
        ontology=Source(name=plan.ontology.name, sha256=plan.digests["ontology"]),
        kpi_registry=Source(name=plan.registry.name, sha256=plan.digests["kpi_registry"]),
        cubes=cubes,
    )
    enforce_manifest(manifest)
    return manifest


def _columns(table) -> list[Dimension]:
    out = []
    for column in table.columns:
        kind = _DIMENSION_TYPES[column.dtype.split("(")[0].strip()]
        # CAST to TIMESTAMP reads the same on BigQuery and DuckDB for DATE and DATETIME.
        sql = f"{{CUBE}}.{column.name}"
        if kind == "time":
            sql = f"CAST({sql} AS TIMESTAMP)"
        out.append(Dimension(name=column.name, sql=sql, type=kind))
    return out


def _unique(dimensions: list[Dimension]) -> list[Dimension]:
    seen, out = set(), []
    for dimension in dimensions:
        if dimension.name not in seen:
            seen.add(dimension.name)
            out.append(dimension)
    return out


# Rendering


def _q(value: str) -> str:
    return json.dumps(value)


def render_cube(cube: Cube) -> str:
    lines = [
        f"# {HEADER}",
        "cubes:",
        f"  - name: {cube.name}",
        f"    sql_table: {cube.sql_table}",
        f"    title: {_q(cube.title)}",
        f"    description: {_q(cube.description)}",
        "    meta:",
        f"      node: {cube.node}",
        f"      vertical: {cube.vertical}",
    ]
    if cube.joins:
        lines.append("    joins:")
        for join in cube.joins:
            lines += [
                f"      - name: {join.name}",
                f"        relationship: {join.relationship}",
                f"        sql: {_q(join.sql)}",
            ]
    if cube.measures:
        lines.append("    measures:")
        for measure in cube.measures:
            lines += [
                f"      - name: {measure.name}",
                f"        title: {_q(measure.title)}",
                f"        description: {_q(measure.description)}",
                f"        type: {measure.type}",
            ]
            if measure.sql is not None:
                lines.append(f"        sql: {_q(measure.sql)}")
            lines += [
                "        meta:",
                f"          kpi: {measure.kpi}",
                f"          vertical: {measure.vertical}",
                f"          additivity: {measure.additivity}",
            ]
    lines.append("    dimensions:")
    for dimension in cube.dimensions:
        lines += [
            f"      - name: {dimension.name}",
            f"        sql: {_q(dimension.sql)}",
            f"        type: {dimension.type}",
        ]
        if dimension.primary_key:
            lines += ["        primary_key: true", "        public: true"]
    return "\n".join(lines) + "\n"


def render(manifest: CubeManifest) -> dict[str, str]:
    files = {f"model/cubes/{cube.name}.yml": render_cube(cube) for cube in manifest.cubes}
    files["cube_manifest.json"] = json.dumps(manifest.model_dump(mode="json"), indent=2) + "\n"
    return files


def manifest_from_specs(ontology_path: Path, kpi_path: Path, docs: dict | None = None):
    ontology = parse_ontology(Path(ontology_path).read_bytes())
    registry = parse_kpi_registry(Path(kpi_path).read_bytes())
    return build_manifest(plan_project(ontology, registry, catalog(docs or load_docs())))


# Drift against the warehouse


def verify_duckdb(manifest: CubeManifest, path: str) -> list[str]:
    """Every cube's table and every column a cube reads exists in the built gold tables."""

    import duckdb

    problems = []
    with duckdb.connect(path, read_only=True) as conn:
        rows = conn.execute(
            "select table_schema, table_name, column_name from information_schema.columns"
        ).fetchall()
    columns: dict[str, set[str]] = {}
    for schema, table, column in rows:
        columns.setdefault(f"{schema}.{table}", set()).add(column.lower())
    for cube in manifest.cubes:
        present = columns.get(cube.sql_table)
        if present is None:
            problems.append(f"{cube.name}: table {cube.sql_table} is not in the warehouse")
            continue
        wanted = [d.sql for d in cube.dimensions] + [m.sql for m in cube.measures if m.sql]
        for sql in wanted:
            column = sql.removeprefix("CAST(").removeprefix("{CUBE}.").split(" AS ")[0]
            if column.lower() not in present:
                problems.append(f"{cube.name}: column {column} is not in {cube.sql_table}")
    return problems


def check_sql_api(manifest: CubeManifest, uri: str, duckdb_path: str) -> list[str]:
    """Through Cube's SQL API: every measure equals the gold aggregate, and an
    aggregation other than the measure's own, or over a dimension, is refused."""

    import duckdb
    import psycopg

    def cube(sql: str):
        with psycopg.connect(uri, autocommit=True, connect_timeout=30) as conn:
            return conn.execute(sql).fetchall()

    import shutil
    import tempfile

    problems = []
    # Cube holds the file's lock while it serves, so read gold from a copy.
    copy = Path(tempfile.mkdtemp()) / "gold.duckdb"
    shutil.copyfile(duckdb_path, copy)
    with duckdb.connect(str(copy), read_only=True) as warehouse:
        for item in manifest.cubes:
            for measure in item.measures:
                column = (measure.sql or "").removeprefix("{CUBE}.")
                expected_sql = {
                    "sum": f"sum({column})",
                    "count": "count(*)",
                    "count_distinct": f"count(distinct {column})",
                }[measure.type]
                expected = warehouse.execute(
                    f"select {expected_sql} from {item.sql_table}"
                ).fetchone()[0]
                try:
                    served = cube(f"SELECT MEASURE({measure.name}) FROM {item.name}")[0][0]
                except psycopg.Error as exc:
                    problems.append(f"{measure.name}: Cube refused its own measure: {exc}")
                    continue
                if abs(float(served or 0) - float(expected or 0)) > 0.01:
                    problems.append(f"{measure.name}: Cube {served} but gold {expected}")
                else:
                    print(f"{measure.name}: {float(served):,.2f} through Cube, equal to gold")
                wrong = "AVG" if measure.type != "count" else "SUM"
                refused = [f"SELECT {wrong}({measure.name}) FROM {item.name}"]
                numbers = [
                    d.name for d in item.dimensions if d.type == "number" and not d.primary_key
                ]
                # The bypass that matters: summing the measure's raw column as a dimension.
                raw = column if column in numbers else (numbers[-1] if numbers else "")
                if raw:
                    refused.append(f"SELECT SUM({raw}) FROM {item.name}")
                for sql in refused:
                    try:
                        cube(sql)
                        problems.append(f"Cube answered a query it must refuse: {sql}")
                    except psycopg.Error:
                        print(f"refused: {sql}")
    return problems


# CLI


def _differences(files: dict[str, str], directory: Path) -> list[str]:
    from esl.compile import differences

    return differences(files, directory)


def submit(manifest: CubeManifest) -> None:
    from esl.control_plane import ControlPlane

    api_url = os.environ.get("ESL_API_URL", "").rstrip("/")
    if not api_url:
        raise SystemExit("ESL_API_URL is required to submit the manifest")
    plane = ControlPlane(api_url, os.environ.get("ESL_ACTOR") or "cube-compiler", timeout=60)
    result = plane.propose(
        kind="cube_manifest",
        name=manifest.name,
        content=json.loads(canonical_json(manifest)),
        summary=(
            f"Cube manifest compiled from ontology {manifest.ontology.sha256} and KPI registry "
            f"{manifest.kpi_registry.sha256}. Measures: "
            + ", ".join(m.name for cube in manifest.cubes for m in cube.measures)
            + "."
        ),
    )
    artifact, proposal = result["artifact"], result.get("proposal")
    if proposal is None:
        print(f"cube_manifest unchanged: version {artifact['version']}")
    else:
        print(f"cube_manifest version {artifact['version']}: proposal {proposal['id']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m esl.cube")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "check", "verify", "check-sql-api", "submit"):
        command = sub.add_parser(name)
        command.add_argument("--ontology", default=str(ONTOLOGY_PATH))
        command.add_argument("--kpis", default=str(KPI_PATH))
        command.add_argument("--out", type=Path, default=CUBE_DIR)
        if name in ("verify", "check-sql-api"):
            command.add_argument("--duckdb", required=True)
        if name == "check-sql-api":
            command.add_argument("--uri", default="postgresql://cube:cube@127.0.0.1:15432/cube")
    args = parser.parse_args(argv)

    try:
        manifest = manifest_from_specs(Path(args.ontology), Path(args.kpis))
    except SchemaError as exc:
        for error in exc.errors:
            print(f"error: {error}", file=sys.stderr)
        return 1
    files = render(manifest)
    if args.command == "build":
        from esl.compile import write

        write(files, args.out)
        print(f"wrote {len(files)} files to {args.out}")
        return 0
    if args.command == "check":
        problems = _differences(files, args.out)
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            print("run: python -m esl.cube build", file=sys.stderr)
            return 1
        print(f"{args.out} matches the compiled manifest")
        return 0
    if args.command == "verify":
        problems = verify_duckdb(manifest, args.duckdb)
        for problem in problems:
            print(problem, file=sys.stderr)
        if not problems:
            print(f"every cube table and column is in {args.duckdb}")
        return 1 if problems else 0
    if args.command == "check-sql-api":
        problems = check_sql_api(manifest, args.uri, args.duckdb)
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1 if problems else 0
    submit(manifest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
