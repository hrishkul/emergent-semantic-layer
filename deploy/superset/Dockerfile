# Superset 5.0 ships lean. Cube's SQL API speaks the Postgres protocol, so add that driver.
FROM apache/superset:5.0.0
USER root
RUN uv pip install --python /app/.venv/bin/python --no-cache-dir "psycopg2-binary==2.9.10"
USER superset
