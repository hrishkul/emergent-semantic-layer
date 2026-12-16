"""KPI registry artifact. Each KPI is one measure on one ontology node."""

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from esl.ontology import AnyOntology, DocumentLink
from esl.schema import SchemaError, canonical_json

_ID = r"^[a-z][a-z0-9_]{0,62}$"
_COLUMN = r"^[A-Za-z][A-Za-z0-9_]*$"


class Measure(BaseModel):
    """A column as it landed in bronze. The compiler turns this into SQL later."""

    model_config = ConfigDict(extra="forbid")

    table: str = Field(pattern=_ID)
    column: str = Field(pattern=_COLUMN)


class Kpi(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=_ID)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    node: str = Field(pattern=_ID)
    aggregation: Literal["sum", "count", "count_distinct"]
    measure: Measure
    grain: str = Field(min_length=1)
    documents: list[DocumentLink] = Field(min_length=1)


class KpiV2(Kpi):
    """Owned by one vertical. A snapshot KPI is a balance at a point in time (stock on hand,
    receivables outstanding): it adds up across things, not across time."""

    vertical: Literal["sales", "finance", "inventory", "procurement", "production"]
    additivity: Literal["additive", "snapshot"]


class KpiRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    ontology_name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    kpis: list[Kpi] = Field(min_length=1)


class KpiRegistryV2(BaseModel):
    """Phase 2. A separate model so version 1 documents keep their bytes."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2]
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    ontology_name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    kpis: list[KpiV2] = Field(min_length=1)


AnyKpiRegistry = KpiRegistry | KpiRegistryV2


def additivity(kpi: Kpi) -> str:
    return kpi.additivity if isinstance(kpi, KpiV2) else "additive"


def kpi_vertical(kpi: Kpi) -> str:
    return kpi.vertical if isinstance(kpi, KpiV2) else "sales"


def parse_kpi_registry(data: bytes) -> AnyKpiRegistry:
    try:
        payload = json.loads(data)
    except json.JSONDecodeError as exc:
        raise SchemaError([f"kpi registry is not json: {exc.msg}"]) from exc
    model = KpiRegistryV2 if isinstance(payload, dict) and payload.get("schema_version") == 2 else (
        KpiRegistry
    )
    try:
        registry = model.model_validate(payload)
    except ValidationError as exc:
        raise SchemaError([err["msg"] for err in exc.errors()]) from exc
    enforce_registry(registry)
    return registry


def enforce_registry(registry: AnyKpiRegistry) -> None:
    ids = [kpi.id for kpi in registry.kpis]
    if len(ids) != len(set(ids)):
        raise SchemaError(["kpi ids must be unique"])


def check_against_ontology(registry: AnyKpiRegistry, ontology: AnyOntology) -> None:
    """The two artifacts are stored apart. This checks a pair before it is proposed."""

    errors: list[str] = []
    if registry.ontology_name != ontology.name:
        errors.append("ontology_name must match the ontology name")
    nodes = {node.id: node for node in ontology.nodes}
    for kpi in registry.kpis:
        node = nodes.get(kpi.node)
        if node is None:
            errors.append(f"{kpi.id} names unknown node {kpi.node}")
            continue
        if isinstance(kpi, KpiV2) and getattr(ontology, "slices", None) is not None:
            if kpi.vertical not in ontology.slices:
                errors.append(f"{kpi.id} belongs to {kpi.vertical}, which is not a slice")
        if isinstance(kpi, KpiV2) and kpi.additivity == "snapshot" and kpi.aggregation != "sum":
            errors.append(f"{kpi.id} is a snapshot; only a sum of a balance is a snapshot KPI")
        tables = {table.name for table in node.tables}
        if kpi.measure.table not in tables:
            errors.append(
                f"{kpi.id} measure table {kpi.measure.table} is not a table of {kpi.node}"
            )
    if errors:
        raise SchemaError(errors)


def registry_bytes(registry: AnyKpiRegistry) -> bytes:
    return canonical_json(registry)
