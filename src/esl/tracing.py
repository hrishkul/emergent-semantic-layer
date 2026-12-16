"""Debate traces for Langfuse, over OpenTelemetry.

Langfuse takes OTLP at ``/api/public/otel``. Each debate run is one trace,
each model call one generation inside it. Gate results are posted as scores
on that trace. With no Langfuse keys, nothing is exported and nothing fails.

    LANGFUSE_HOST=http://127.0.0.1:3001
    LANGFUSE_PUBLIC_KEY=pk-lf-...
    LANGFUSE_SECRET_KEY=sk-lf-...
"""

import base64
import json
import os
import re
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.trace import Tracer

from esl.debate import CHOSEN_MODEL_ID, VERTICALS


@dataclass(frozen=True)
class LangfuseConfig:
    host: str
    public_key: str
    secret_key: str

    @classmethod
    def from_env(cls) -> "LangfuseConfig | None":
        host = os.environ.get("LANGFUSE_HOST", "").rstrip("/")
        public = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
        secret = os.environ.get("LANGFUSE_SECRET_KEY", "")
        if not (host and public and secret):
            return None
        return cls(host, public, secret)

    @property
    def auth(self) -> str:
        raw = f"{self.public_key}:{self.secret_key}".encode()
        return "Basic " + base64.b64encode(raw).decode()


class DebateTracer:
    """One tracer provider per eval process. ``exporter`` overrides Langfuse in tests."""

    def __init__(
        self, config: LangfuseConfig | None = None, exporter: SpanExporter | None = None
    ) -> None:
        self.config = config
        self.provider = TracerProvider()
        if exporter is None and config is not None:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            exporter = OTLPSpanExporter(
                endpoint=f"{config.host}/api/public/otel/v1/traces",
                headers={"Authorization": config.auth},
            )
        self.enabled = exporter is not None
        if exporter is not None:
            self.provider.add_span_processor(BatchSpanProcessor(exporter))
        self.tracer: Tracer = self.provider.get_tracer("esl.debate")

    @contextmanager
    def run(self, name: str, session: str, metadata: dict):
        """The root span of one debate. Yields its trace id in hex."""

        with self.tracer.start_as_current_span(name) as span:
            span.set_attribute("langfuse.trace.name", name)
            span.set_attribute("langfuse.session.id", session)
            span.set_attribute("langfuse.trace.tags", ["debate", "eval"])
            for key, value in metadata.items():
                span.set_attribute(f"langfuse.trace.metadata.{key}", str(value))
            yield span, format(span.get_span_context().trace_id, "032x")

    def wrap(self, client, parent) -> "TracedClient":
        return TracedClient(client, self.tracer, trace.set_span_in_context(parent))

    def score(self, trace_id: str, name: str, value: float, comment: str = "") -> None:
        if self.config is None:
            return
        body = {"traceId": trace_id, "name": name, "value": value, "dataType": "NUMERIC"}
        if comment:
            body["comment"] = comment
        request = urllib.request.Request(
            f"{self.config.host}/api/public/scores",
            data=json.dumps(body).encode(),
            headers={"Authorization": self.config.auth, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30):
                pass
        except OSError as exc:
            print(f"langfuse score {name} not sent: {exc}", flush=True)

    def flush(self) -> None:
        self.provider.force_flush()


class TracedClient:
    """Records every completion as a Langfuse generation under one debate span.

    LangGraph runs the verticals on worker threads, so the parent context is
    passed explicitly instead of read from the thread.
    """

    def __init__(self, client, tracer: Tracer, parent_context) -> None:
        self.client = client
        self.tracer = tracer
        self.parent_context = parent_context

    def complete(self, messages, tools=None, max_tokens=1024, tool_choice=None):
        role = debate_role(messages)
        with self.tracer.start_as_current_span(role, context=self.parent_context) as span:
            span.set_attribute("langfuse.observation.type", "generation")
            span.set_attribute("gen_ai.request.model", CHOSEN_MODEL_ID)
            span.set_attribute("gen_ai.request.max_tokens", max_tokens)
            span.set_attribute("langfuse.observation.metadata.role", role)
            span.set_attribute("langfuse.observation.input", json.dumps(messages)[:60000])
            completion = self.client.complete(
                messages, tools=tools, max_tokens=max_tokens, tool_choice=tool_choice
            )
            output = {
                "content": completion.content,
                "tool_calls": [
                    {"name": call.name, "arguments": call.arguments}
                    for call in completion.tool_calls
                ],
            }
            span.set_attribute("langfuse.observation.output", json.dumps(output)[:60000])
            span.set_attribute("gen_ai.usage.input_tokens", completion.prompt_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", completion.completion_tokens)
            return completion


def debate_role(messages: list[dict]) -> str:
    system = str(messages[0].get("content") or "") if messages else ""
    if "You are the judge. You plan" in system:
        return "judge_plan"
    part = re.search(r"writing the part of the ontology proposal for the (\w+)", system)
    if part:
        return f"judge_{'shared' if part.group(1) == 'shared' else part.group(1)}"
    if "You are the judge" in system:
        return "judge"
    if "JSON was rejected" in system:
        return "judge_repair"
    if "Write a short digest" in system:
        return "summarizer"
    for vertical in VERTICALS:
        if f"You are the {vertical} vertical" in system:
            phase = "critique" if "verbatim claim list" in system else "claim"
            return f"{phase}_{vertical}"
    return "completion"
