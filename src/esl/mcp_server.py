"""The guardrailed MCP server. Approved measures only, through Cube.

Two tools. ``list_measures`` says what can be asked. ``query_measure`` asks
it: the request goes through ``esl.guard`` and then to Cube's REST API. There
is no SQL tool and no table access. Every answer carries the resolved query
and the ontology it was compiled from, so a reader sees exactly what was
summed, grouped, and filtered.

    python -m esl.mcp_server                 # stdio
    python -m esl.mcp_server --http 8765     # streamable HTTP on /mcp

    ESL_CUBE_URL=http://127.0.0.1:4000
    ESL_CUBE_SECRET=esl-local-cube-secret    # CUBEJS_API_SECRET, to sign Cube's JWT
    ESL_CUBE_MANIFEST=cube/cube_manifest.json
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from esl.guard import Catalog, Refusal, resolve

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / "cube" / "cube_manifest.json"


def cube_token(secret: str, ttl: int = 600) -> str:
    """An HS256 JWT for Cube's REST API."""

    def encode(part: dict) -> str:
        raw = json.dumps(part, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    now = int(time.time())
    signing = f"{encode({'alg': 'HS256', 'typ': 'JWT'})}.{encode({'iat': now, 'exp': now + ttl})}"
    signature = hmac.new(secret.encode(), signing.encode(), hashlib.sha256).digest()
    return f"{signing}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"


class CubeRest:
    def __init__(self, url: str, secret: str, timeout: float = 60) -> None:
        self.url = url.rstrip("/")
        self.secret = secret
        self.timeout = timeout

    def load(self, query: dict) -> list[dict]:
        deadline = time.monotonic() + self.timeout
        while True:
            request = urllib.request.Request(
                f"{self.url}/cubejs-api/v1/load",
                data=json.dumps({"query": query}).encode(),
                headers={
                    "Authorization": cube_token(self.secret),
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    body = json.loads(response.read())
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode()[:500]
                raise RuntimeError(f"cube {exc.code}: {detail}") from exc
            if body.get("error") == "Continue wait" and time.monotonic() < deadline:
                time.sleep(0.5)
                continue
            if "error" in body:
                raise RuntimeError(f"cube: {body['error']}")
            return body.get("data", [])


class Service:
    """The tools, without the MCP transport, so the eval and the server share them."""

    def __init__(self, manifest: dict, cube: CubeRest | None) -> None:
        self.catalog = Catalog(manifest)
        self.cube = cube
        canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        self.provenance = {
            "ontology": manifest["ontology"],
            "kpi_registry": manifest["kpi_registry"],
            "cube_manifest_sha256": hashlib.sha256(canonical).hexdigest()[:16],
        }

    def list_measures(self, vertical: str | None = None) -> dict:
        return {"measures": self.catalog.describe(vertical), **self.provenance}

    def query_measure(self, request: dict) -> dict:
        result = resolve(request, self.catalog)
        if isinstance(result, Refusal):
            _audit("refused", request, result.code)
            return {**result.as_dict(), **self.provenance}
        if self.cube is None:
            _audit("validated", request, None)
            return {
                "refused": False,
                "executed": False,
                "resolved_query": result.summary,
                **self.provenance,
            }
        try:
            rows = self.cube.load(result.query)
        except RuntimeError as exc:
            _audit("error", request, str(exc)[:200])
            return {"refused": False, "executed": False, "error": str(exc), **self.provenance}
        _audit("answered", request, None)
        return {
            "refused": False,
            "executed": True,
            "rows": rows,
            "row_count": len(rows),
            "resolved_query": result.summary,
            **self.provenance,
        }


def _audit(outcome: str, request: object, detail: str | None) -> None:
    line = {"outcome": outcome, "request": request, "detail": detail}
    print(json.dumps(line, default=str), file=sys.stderr, flush=True)


def load_manifest(path: Path | None = None) -> dict:
    path = path or Path(os.environ.get("ESL_CUBE_MANIFEST") or MANIFEST_PATH)
    return json.loads(path.read_text())


def service_from_env(execute: bool = True) -> Service:
    cube = None
    if execute:
        cube = CubeRest(
            os.environ.get("ESL_CUBE_URL", "http://127.0.0.1:4000"),
            os.environ.get("ESL_CUBE_SECRET", "esl-local-cube-secret"),
        )
    return Service(load_manifest(), cube)


def build_server(service: Service):
    from mcp.server.fastmcp import FastMCP

    class StrictFastMCP(FastMCP):
        """FastMCP drops arguments a tool does not declare. A guardrail refuses them:
        a call with a ``sql`` argument must not be answered as if it had none."""

        async def call_tool(self, name, arguments):
            tool = self._tool_manager.get_tool(name)
            if tool is not None:
                allowed = set(tool.parameters.get("properties", {}))
                extra = sorted(set(arguments or {}) - allowed)
                if extra:
                    refusal = Refusal(
                        "bad_request",
                        f"unknown arguments: {', '.join(extra)}. There is no SQL or table "
                        "access; name an approved measure.",
                        {"arguments": sorted(allowed)},
                    )
                    _audit("refused", arguments, refusal.code)
                    body = {**refusal.as_dict(), **service.provenance}
                    return tool.fn_metadata.convert_result(body)
            return await super().call_tool(name, arguments)

    server = StrictFastMCP(
        "esl-semantic-layer",
        instructions=(
            "Answers questions with approved KPIs only, through the Cube semantic layer. "
            "Call list_measures first. A KPI has one aggregation; you cannot change it. "
            "Group only by the dimensions list_measures gives for that measure. "
            "A snapshot KPI is a balance: never put it on a time axis. "
            "Quote resolved_query and ontology when you answer."
        ),
    )

    @server.tool()
    def list_measures(vertical: str | None = None) -> dict:
        """The approved KPIs, with their vertical, aggregation, additivity, grain, and the
        dimensions each can be grouped or filtered by. Ask nothing else.

        vertical: optionally one of sales, finance, inventory, procurement, production.
        A snapshot KPI is a balance: group it by things, never by time.
        """

        return service.list_measures(vertical)

    @server.tool()
    def query_measure(
        measure: str,
        dimensions: list[str] | None = None,
        time: dict | None = None,
        filters: list[dict] | None = None,
        limit: int = 1000,
        aggregation: str | None = None,
    ) -> dict:
        """Answer with one approved KPI.

        measure: a KPI from list_measures, e.g. "booked_value".
        dimensions: up to 5 "cube.dimension" names from that KPI's list.
        time: {"dimension": "cube.time_dimension", "granularity": "month",
               "date_range": ["2025-01-01", "2025-12-31"]}; any part optional.
        filters: [{"dimension": "cube.dimension", "operator": "equals", "values": ["x"]}].
        aggregation: leave empty. If given, it must be the KPI's own aggregation.
        """

        request: dict = {"measure": measure, "limit": limit}
        for key, value in (
            ("dimensions", dimensions),
            ("time", time),
            ("filters", filters),
            ("aggregation", aggregation),
        ):
            if value is not None:
                request[key] = value
        return service.query_measure(request)

    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m esl.mcp_server")
    parser.add_argument("--http", type=int, default=0, help="serve streamable HTTP on this port")
    args = parser.parse_args(argv)
    server = build_server(service_from_env())
    if args.http:
        server.settings.host = os.environ.get("ESL_MCP_HOST", "127.0.0.1")
        server.settings.port = args.http
        server.run(transport="streamable-http")
    else:
        server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
