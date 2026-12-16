"""Chart an approved KPI in Superset, through the Cube SQL API.

Idempotent. Registers Cube as a database, the KPI's cube as a dataset, and a
monthly bar chart of the KPI. Then it asks Superset for the chart's data, so a
run proves the path Superset -> Cube -> warehouse end to end.

The chart only names the measure. Cube decides how it aggregates; a metric
other than the measure's own aggregation is refused by Cube, not by Superset.

    python -m esl.superset [--measure booked_value]
"""

import argparse
import http.cookiejar
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "cube" / "cube_manifest.json"
DATABASE_NAME = "Cube (ESL)"


def chart_spec(manifest: dict, measure: str) -> dict:
    """The cube, measure, and time dimension to chart, from the compiled manifest."""

    for cube in manifest["cubes"]:
        for item in cube.get("measures", []):
            if item["name"] != measure:
                continue
            if item.get("additivity") == "snapshot":
                raise SystemExit(
                    f"{measure} is a balance; it is never charted over time. "
                    "Chart it by a dimension instead."
                )
            times = [d["name"] for d in cube["dimensions"] if d["type"] == "time"]
            preferred = [t for t in times if t not in {"created_at", "updated_at"}]
            if not times:
                raise SystemExit(f"{cube['name']} has no time dimension to chart {measure} by")
            return {
                "cube": cube["name"],
                "measure": measure,
                "title": item["title"],
                "time": (preferred or times)[0],
            }
    approved = [m["name"] for c in manifest["cubes"] for m in c.get("measures", [])]
    raise SystemExit(f"{measure} is not an approved measure. Approved: {', '.join(approved)}")


def chart_payload(spec: dict, dataset_id: int) -> dict:
    metric = {
        "expressionType": "SQL",
        "sqlExpression": f"MEASURE({spec['measure']})",
        "label": spec["title"],
        "hasCustomLabel": True,
    }
    axis = {
        "timeGrain": "P1M",
        "columnType": "BASE_AXIS",
        "sqlExpression": spec["time"],
        "label": spec["time"],
        "expressionType": "SQL",
    }
    params = {
        "datasource": f"{dataset_id}__table",
        "viz_type": "echarts_timeseries_bar",
        "x_axis": spec["time"],
        "time_grain_sqla": "P1M",
        "metrics": [metric],
        "groupby": [],
        "adhoc_filters": [],
        "row_limit": 10000,
        "truncate_metric": True,
        "show_legend": False,
        "y_axis_title": spec["title"],
    }
    query_context = {
        "datasource": {"id": dataset_id, "type": "table"},
        "force": False,
        "queries": [
            {
                "columns": [axis],
                "metrics": [metric],
                "orderby": [],
                "row_limit": 10000,
                "filters": [],
                "extras": {"having": "", "where": ""},
                "series_columns": [],
            }
        ],
        "form_data": params,
        "result_format": "json",
        "result_type": "full",
    }
    return {
        "slice_name": f"{spec['title']} by month",
        "description": f"Approved measure {spec['measure']} on {spec['cube']}, served by Cube.",
        "viz_type": "echarts_timeseries_bar",
        "datasource_id": dataset_id,
        "datasource_type": "table",
        "params": json.dumps(params),
        "query_context": json.dumps(query_context),
    }


class Superset:
    def __init__(self, url: str, user: str, password: str) -> None:
        self.url = url.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        token = self._call(
            "POST",
            "/api/v1/security/login",
            {"username": user, "password": password, "provider": "db", "refresh": True},
            auth=False,
        )["access_token"]
        self.headers = {"Authorization": f"Bearer {token}"}
        csrf = self._call("GET", "/api/v1/security/csrf_token/")["result"]
        self.headers.update({"X-CSRFToken": csrf, "Referer": self.url})

    def _call(self, method: str, path: str, body: dict | None = None, auth: bool = True):
        headers = {} if body is None else {"Content-Type": "application/json"}
        if auth:
            headers.update(self.headers)
        request = urllib.request.Request(
            self.url + path,
            data=None if body is None else json.dumps(body).encode(),
            headers=headers,
            method=method,
        )
        try:
            with self.opener.open(request, timeout=120) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode()[:800]
            raise SystemExit(f"superset {method} {path}: {exc.code} {detail}") from exc

    def find(self, resource: str, **match) -> dict | None:
        result = self._call("GET", f"/api/v1/{resource}/?q=(page_size:100)")["result"]
        for row in result:
            if all(_field(row, key) == value for key, value in match.items()):
                return row
        return None

    def database(self, uri: str) -> int:
        body = {"database_name": DATABASE_NAME, "sqlalchemy_uri": uri, "expose_in_sqllab": True}
        found = self.find("database", database_name=DATABASE_NAME)
        if found:
            self._call("PUT", f"/api/v1/database/{found['id']}", body)
            return found["id"]
        return self._call("POST", "/api/v1/database/", body)["id"]

    def dataset(self, database_id: int, table: str) -> int:
        found = self.find("dataset", table_name=table, database_id=database_id)
        if found:
            self._call("PUT", f"/api/v1/dataset/{found['id']}/refresh")
            return found["id"]
        body = {"database": database_id, "schema": "public", "table_name": table}
        return self._call("POST", "/api/v1/dataset/", body)["id"]

    def chart(self, payload: dict) -> int:
        found = self.find("chart", slice_name=payload["slice_name"])
        if found:
            self._call("PUT", f"/api/v1/chart/{found['id']}", payload)
            return found["id"]
        return self._call("POST", "/api/v1/chart/", payload)["id"]

    def chart_data(self, chart_id: int) -> list[dict]:
        result = self._call("GET", f"/api/v1/chart/{chart_id}/data/?format=json&force=true")
        return result["result"][0]["data"]


def _field(row: dict, key: str):
    if key == "database_id":
        return (row.get("database") or {}).get("id")
    return row.get(key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m esl.superset")
    parser.add_argument("--measure", default="booked_value")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    args = parser.parse_args(argv)

    spec = chart_spec(json.loads(args.manifest.read_text()), args.measure)
    client = Superset(
        os.environ.get("ESL_SUPERSET_URL", "http://127.0.0.1:8088"),
        os.environ.get("ESL_SUPERSET_USER", "admin"),
        os.environ.get("ESL_SUPERSET_PASSWORD", "esl-local-admin"),
    )
    database = client.database(
        os.environ.get("ESL_CUBE_SQL_URI", "postgresql://cube:cube@cube:15432/cube")
    )
    dataset = client.dataset(database, spec["cube"])
    chart = client.chart(chart_payload(spec, dataset))
    rows = client.chart_data(chart)
    total = sum(float(row.get(spec["title"]) or 0) for row in rows)
    print(f"chart {chart}: {spec['title']} by month on {spec['cube']}, through Cube")
    print(f"{len(rows)} months, total {total:,.2f}")
    print(f"{client.url}/explore/?slice_id={chart}")
    return 0 if rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
