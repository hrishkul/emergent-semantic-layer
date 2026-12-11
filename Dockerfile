# Control plane API, and the MCP server (same image, another command).
FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[mcp]"
COPY cube/cube_manifest.json ./cube/cube_manifest.json

ENV ESL_CUBE_MANIFEST=/app/cube/cube_manifest.json
EXPOSE 8091 8765
CMD python -m esl.migrate && uvicorn esl.app:app --host 0.0.0.0 --port 8091
