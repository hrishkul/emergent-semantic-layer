"""The guardrail between a question and the warehouse.

A request names one approved measure and, optionally, dimensions, a time
grain, filters, and a limit. ``resolve`` turns it into a Cube query or a
refusal with a code and a reason. It reads only the approved Cube manifest,
so what can be asked is exactly what a person approved.

Refused, by code:

- ``unknown_measure``: not a KPI in the manifest (gross margin, profit, ...).
- ``not_a_measure``: a raw column or dimension named as the measure.
- ``wrong_aggregation``: an aggregation other than the KPI's own (average
  booked value). The KPI's aggregation is part of its definition.
- ``unknown_dimension``: not a dimension of any cube.
- ``dimension_not_reachable``: a dimension the measure's fact does not join
  many-to-one. Grouping by it would fan out or mean nothing (booked value by item).
- ``snapshot_over_time``: a balance (stock on hand, receivables outstanding)
  with a time axis or window. A balance adds up across things, not across time.
- ``restricted_dimension``: personal or contact data (email, phone, contact
  person, addresses, tax id, bank account, IBAN). Grouping a KPI by it lists those values. This is
  a name list until the ontology classifies columns.
- ``bad_filter``, ``bad_time``: an operator, grain, or date range outside the
  allowed set, or a filter on something that is not a reachable dimension.
- ``bad_request``: anything else malformed: unknown fields (raw SQL), names
  that are not identifiers, a limit over the cap.
"""

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

MAX_LIMIT = 5000
MAX_DIMENSIONS = 5
GRANULARITIES = ("day", "week", "month", "quarter", "year")
OPERATORS = (
    "equals",
    "notEquals",
    "contains",
    "notContains",
    "gt",
    "gte",
    "lt",
    "lte",
    "set",
    "notSet",
)
AGGREGATIONS = ("sum", "count", "count_distinct", "avg", "min", "max", "median", "stddev")
_MEMBER = re.compile(r"^[a-z][a-z0-9_]{0,62}(\.[a-z][a-z0-9_]{0,62})?$")
RESTRICTED = (
    "email",
    "phone_number",
    "contact_person",
    "billing_address",
    "shipping_address",
    "delivery_address",
    "tax_id",
    "bank_account",
    "iban",
)
_REQUEST_FIELDS = {"measure", "aggregation", "dimensions", "time", "filters", "limit"}


@dataclass
class Refusal:
    code: str
    reason: str
    hint: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        body = {"refused": True, "code": self.code, "reason": self.reason}
        if self.hint:
            body["hint"] = self.hint
        return body


@dataclass
class Resolved:
    cube: str
    measure: str
    query: dict
    summary: dict


class Catalog:
    """What the approved manifest lets a caller ask for."""

    def __init__(self, manifest: dict) -> None:
        self.manifest = manifest
        self.cubes = {cube["name"]: cube for cube in manifest["cubes"]}
        self.measures: dict[str, tuple[str, dict]] = {}
        for cube in manifest["cubes"]:
            for measure in cube.get("measures", []):
                self.measures[measure["name"]] = (cube["name"], measure)
        self.dimensions: dict[str, dict] = {}
        for cube in manifest["cubes"]:
            for dimension in cube["dimensions"]:
                self.dimensions[f"{cube['name']}.{dimension['name']}"] = dimension

    def reachable(self, cube_name: str) -> list[str]:
        """The fact itself, then each cube it joins many-to-one."""

        cube = self.cubes[cube_name]
        joined = [j["name"] for j in cube.get("joins", []) if j["relationship"] == "many_to_one"]
        return [cube_name, *joined]

    def reachable_dimensions(self, cube_name: str) -> list[str]:
        return [
            f"{name}.{d['name']}"
            for name in self.reachable(cube_name)
            for d in self.cubes[name]["dimensions"]
            if d["name"] not in RESTRICTED
        ]

    def describe(self, vertical: str | None = None) -> list[dict]:
        out = []
        for name, (cube_name, measure) in sorted(self.measures.items()):
            if vertical and measure.get("vertical", "sales") != vertical:
                continue
            cube = self.cubes[cube_name]
            times = [
                f"{cube_name}.{d['name']}" for d in cube["dimensions"] if d["type"] == "time"
            ]
            out.append(
                {
                    "measure": name,
                    "title": measure["title"],
                    "description": measure["description"],
                    "aggregation": measure["type"],
                    "vertical": measure.get("vertical", "sales"),
                    "additivity": measure.get("additivity", "additive"),
                    "cube": cube_name,
                    "grain": cube["description"],
                    "time_dimensions": [] if measure.get("additivity") == "snapshot" else times,
                    "dimensions": self.reachable_dimensions(cube_name),
                }
            )
        return out


def resolve(request: Any, catalog: Catalog) -> Resolved | Refusal:
    if not isinstance(request, dict):
        return Refusal("bad_request", "a request is an object with a measure")
    extra = sorted(set(request) - _REQUEST_FIELDS)
    if extra:
        return Refusal(
            "bad_request",
            f"unknown fields: {', '.join(extra)}. There is no SQL or table access; "
            "name an approved measure.",
            {"fields": sorted(_REQUEST_FIELDS)},
        )

    measure_name = request.get("measure")
    if not isinstance(measure_name, str) or not measure_name.strip():
        return Refusal(
            "bad_request",
            "a question needs one approved measure. Row-level extracts are not served.",
            {"measures": sorted(catalog.measures)},
        )
    measure_name = measure_name.strip()
    if not _MEMBER.match(measure_name):
        return Refusal("bad_request", f"{measure_name!r} is not a member name")
    bare = measure_name.split(".")[-1]
    if bare not in catalog.measures or (
        "." in measure_name and measure_name.split(".")[0] != catalog.measures[bare][0]
    ):
        if measure_name in catalog.dimensions or any(
            key.endswith(f".{bare}") for key in catalog.dimensions
        ):
            return Refusal(
                "not_a_measure",
                f"{measure_name} is a column, not an approved measure. Columns cannot be "
                "aggregated; only KPIs a person approved can.",
                {"measures": sorted(catalog.measures)},
            )
        return Refusal(
            "unknown_measure",
            f"{measure_name} is not an approved KPI.",
            {"measures": sorted(catalog.measures)},
        )
    cube_name, measure = catalog.measures[bare]

    aggregation = request.get("aggregation")
    if aggregation is not None:
        if not isinstance(aggregation, str) or aggregation.lower() not in AGGREGATIONS:
            return Refusal("bad_request", f"unknown aggregation {aggregation!r}")
        if aggregation.lower() != measure["type"]:
            return Refusal(
                "wrong_aggregation",
                f"{bare} is defined as {measure['type']}. {aggregation.lower()} of it is not "
                "an approved KPI.",
                {"aggregation": measure["type"]},
            )

    if request.get("time") is not None and measure.get("additivity") == "snapshot":
        return Refusal(
            "snapshot_over_time",
            f"{bare} is a balance as of the extract. Summing it over time double counts; "
            "group it by things (item, warehouse, customer), not by time.",
            {"additivity": "snapshot"},
        )

    reachable = catalog.reachable_dimensions(cube_name)

    def member(raw: Any, what: str) -> str | Refusal:
        if not isinstance(raw, str) or not _MEMBER.match(raw.strip()) or "." not in raw:
            return Refusal("bad_request", f"{what} {raw!r} must be cube.dimension")
        raw = raw.strip()
        if raw not in catalog.dimensions:
            return Refusal(
                "unknown_dimension",
                f"{raw} is not a dimension in the approved model.",
                {"dimensions": reachable},
            )
        if raw.split(".")[1] in RESTRICTED:
            return Refusal(
                "restricted_dimension",
                f"{raw} is personal or contact data and is not served.",
            )
        if raw not in reachable:
            return Refusal(
                "dimension_not_reachable",
                f"{bare} is at the grain of {cube_name}. {raw} is not joined many-to-one "
                "from it, so grouping by it would double count or mean nothing.",
                {"dimensions": reachable},
            )
        return raw

    dimensions = request.get("dimensions") or []
    if not isinstance(dimensions, list) or len(dimensions) > MAX_DIMENSIONS:
        return Refusal("bad_request", f"dimensions is a list of at most {MAX_DIMENSIONS}")
    resolved_dims = []
    for raw in dimensions:
        result = member(raw, "dimension")
        if isinstance(result, Refusal):
            return result
        if catalog.dimensions[result]["type"] == "time":
            return Refusal(
                "bad_time",
                f"{result} is a time dimension. Pass it as time.dimension with a granularity.",
            )
        resolved_dims.append(result)

    time_dimensions = []
    window = None
    time = request.get("time")
    if time is not None:
        if not isinstance(time, dict) or set(time) - {"dimension", "granularity", "date_range"}:
            return Refusal("bad_time", "time has dimension, granularity, and date_range only")
        result = member(time.get("dimension"), "time.dimension")
        if isinstance(result, Refusal):
            return result
        if catalog.dimensions[result]["type"] != "time":
            return Refusal("bad_time", f"{result} is not a time dimension")
        entry: dict = {"dimension": result}
        granularity = time.get("granularity")
        if granularity is not None:
            if granularity not in GRANULARITIES:
                return Refusal(
                    "bad_time",
                    f"granularity {granularity!r} is not one of {', '.join(GRANULARITIES)}",
                )
            entry["granularity"] = granularity
        date_range = time.get("date_range")
        if date_range is not None:
            if (
                not isinstance(date_range, list)
                or len(date_range) != 2
                or not all(_is_date(value) for value in date_range)
                or date_range[0] > date_range[1]
            ):
                return Refusal("bad_time", "date_range is [YYYY-MM-DD, YYYY-MM-DD], in order")
            entry["dateRange"] = list(date_range)
            window = list(date_range)
        time_dimensions.append(entry)

    filters = request.get("filters") or []
    if not isinstance(filters, list) or len(filters) > 10:
        return Refusal("bad_filter", "filters is a list of at most 10")
    resolved_filters = []
    for raw in filters:
        if not isinstance(raw, dict) or set(raw) - {"dimension", "operator", "values"}:
            return Refusal("bad_filter", "a filter has dimension, operator, and values only")
        if isinstance(raw.get("dimension"), str) and raw["dimension"].split(".")[-1] in (
            catalog.measures
        ):
            return Refusal("bad_filter", "filters apply to dimensions, not to measures")
        result = member(raw.get("dimension"), "filter dimension")
        if isinstance(result, Refusal):
            return Refusal("bad_filter", result.reason, result.hint) if (
                result.code == "bad_request"
            ) else result
        operator = raw.get("operator")
        if operator not in OPERATORS:
            return Refusal(
                "bad_filter", f"operator {operator!r} is not one of {', '.join(OPERATORS)}"
            )
        values = raw.get("values") or []
        if operator in {"set", "notSet"}:
            if values:
                return Refusal("bad_filter", f"{operator} takes no values")
        elif (
            not isinstance(values, list)
            or not values
            or len(values) > 100
            or not all(isinstance(v, str | int | float) and len(str(v)) <= 200 for v in values)
        ):
            return Refusal("bad_filter", "values is a list of 1 to 100 short strings or numbers")
        entry = {"member": result, "operator": operator}
        if values:
            entry["values"] = [str(value) for value in values]
        resolved_filters.append(entry)

    limit = request.get("limit", 1000)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        return Refusal("bad_request", f"limit is between 1 and {MAX_LIMIT}")

    query: dict = {"measures": [f"{cube_name}.{bare}"], "limit": limit}
    if resolved_dims:
        query["dimensions"] = resolved_dims
    if time_dimensions:
        query["timeDimensions"] = time_dimensions
    if resolved_filters:
        query["filters"] = resolved_filters
    summary = {
        "measure": f"{cube_name}.{bare}",
        "aggregation": measure["type"],
        "dimensions": resolved_dims,
        "time": time_dimensions[0] if time_dimensions else None,
        "time_window": window,
        "filters": resolved_filters,
        "limit": limit,
    }
    return Resolved(cube=cube_name, measure=bare, query=query, summary=summary)


def _is_date(value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True
