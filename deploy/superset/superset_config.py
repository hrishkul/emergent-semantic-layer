"""Local Superset for the Cube SQL API. Every secret here is a development value."""

import os

SECRET_KEY = os.environ.get("SUPERSET_SECRET_KEY", "esl-local-superset-secret")
SQLALCHEMY_DATABASE_URI = "sqlite:////app/superset_home/superset.db"
FEATURE_FLAGS = {"ENABLE_TEMPLATE_PROCESSING": False}
