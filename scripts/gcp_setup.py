#!/usr/bin/env python3
"""Write your local .env and Terraform's variables, on your own machine.

    python scripts/gcp_setup.py --init-env   # asks for each value, writes .env
    python scripts/gcp_setup.py --tfvars     # writes infra/terraform/terraform.tfvars from .env

Terraform in infra/terraform builds the Google Cloud deployment (SETUP.md).
This script no longer calls gcloud: it only writes the two local files, both
ignored by git. Values are never printed. Standard library only.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TFVARS = ROOT / "infra" / "terraform" / "terraform.tfvars"
PLACEHOLDER_PROJECT = "your-project-id"
PLACEHOLDER_BUCKET = "your-bucket-name"


class SetupError(RuntimeError):
    pass


# --- .env --------------------------------------------------------------------


def parse_env(text: str) -> dict[str, str]:
    """KEY=value lines. Comments, blank lines, `export` and quotes are allowed.

    Errors name the line number only, never a value.
    """

    values: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise SetupError(f".env line {number}: expected KEY=value")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


@dataclass(frozen=True)
class Field:
    key: str
    help: str
    default: str = ""
    secret: bool = False  # typed hidden, never echoed or printed
    local: bool = False  # only for local runs, not read by this script


_PLAIN = re.compile(r"[A-Za-z0-9_./:@%+=,-]*")


def _env_line(key: str, value: str) -> str:
    """One KEY=value line that parse_env reads back and a shell can source as is."""

    if "\n" in value or "\r" in value:
        raise SetupError(f"{key}: a value cannot span lines")
    if _PLAIN.fullmatch(value):
        return f"{key}={value}"
    if "'" not in value:
        return f"{key}='{value}'"
    if not any(c in value for c in '$`\\"!'):
        return f'{key}="{value}"'
    raise SetupError(f'{key}: this value mixes a single quote with $, `, \\, " or !')


def _gitignored(root: Path) -> bool:
    gitignore = root / ".gitignore"
    if not gitignore.is_file():
        return False
    return any(line.strip() in {".env", "/.env"} for line in gitignore.read_text().splitlines())


def init_env(
    path: Path,
    ask: Callable[[str], str] = input,
    ask_secret: Callable[[str], str] = getpass.getpass,
    out: Callable[[str], None] = print,
) -> None:
    """Asks for each setting and writes .env, readable by you only.

    Press Enter to keep the value in brackets. Hidden values are typed without
    echo and are never printed. Keys already in .env that this script does not
    know are kept as they are.
    """

    if not _gitignored(path.parent):
        raise SetupError(f".env is not in {path.parent / '.gitignore'}; add it before writing one")
    existing = parse_env(path.read_text()) if path.is_file() else {}
    out(f"Writing {path}. Press Enter to keep the value in brackets.")
    lines = [
        "# Written by scripts/gcp_setup.py --init-env.",
        "# It stays on this computer: git ignores it. Rerun --init-env to change it.",
    ]
    want_local = None
    for field in ENV_FIELDS:
        current = existing.get(field.key, field.default)
        if field.local:
            if want_local is None:
                answer = ask("\nAlso set the local-run values (pipeline, debate)? [y/N]: ")
                want_local = answer.strip().lower() in {"y", "yes"}
            if not want_local:
                if field.key in existing:
                    lines.append(_env_line(field.key, current))
                continue
        out(f"\n{field.help}")
        if field.secret:
            hint = "keep current" if current else "empty"
            value = ask_secret(f"{field.key} (hidden) [{hint}]: ") or current
        else:
            value = ask(f"{field.key} [{current}]: ").strip() or current
        lines.append(_env_line(field.key, value))
    known = {field.key for field in ENV_FIELDS}
    for key, value in existing.items():
        if key not in known:
            lines.append(_env_line(key, value))
    text = "\n".join(lines) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.chmod(path, 0o600)
    out(f"\nSaved {path}, readable by you only. Next: python scripts/gcp_setup.py --tfvars")


ENV_FIELDS = [
    Field("GCP_PROJECT_ID", "Your Google Cloud project id (gcloud projects list shows it)."),
    Field("GCP_REGION", "Region for the bucket, BigQuery, Artifact Registry and the VM.",
          "us-central1"),
    Field("GCP_ZONE", "Zone for the VM.", "us-central1-a"),
    Field(
        "GITHUB_REPO",
        "The only GitHub repository allowed to deploy, as owner/name.",
        "hrishkul/emergent-semantic-layer",
    ),
    Field("GCS_BUCKET", "The artifact bucket. Empty means S3_BUCKET."),
    Field("VM_MACHINE_TYPE", "e2-standard-2 runs the whole stack.", "e2-standard-2"),
    Field(
        "ADOPT_GCP_SETUP",
        "1 if the old gcp_setup.py already ran in this project, so Terraform adopts its pieces.",
        "0",
    ),
    Field("ADOPT_BUCKET", "1 if the bucket already exists.", "0"),
    Field(
        "ADOPT_DATASETS",
        "BigQuery layers that already exist, comma-separated: bronze, silver, gold.",
    ),
    Field(
        "DATABASE_URL",
        "Local control-plane Postgres URL.",
        "postgresql://esl:esl@127.0.0.1:5432/esl",
        secret=True,
        local=True,
    ),
    Field("ARTIFACT_BACKEND", "dir for a local folder, s3 for the bucket.", "dir", local=True),
    Field("ARTIFACT_DIR", "Local artifact folder.", "/tmp/esl-artifacts", local=True),
    Field("S3_ENDPOINT", "Bucket endpoint.", "https://storage.googleapis.com", local=True),
    Field("S3_REGION", "Bucket region.", "us-central1", local=True),
    Field("S3_BUCKET", "Bucket for local runs.", local=True),
    Field("S3_ACCESS_KEY", "Your HMAC access key for local runs.", secret=True, local=True),
    Field("S3_SECRET_KEY", "Your HMAC secret for local runs.", secret=True, local=True),
    Field("BQ_PROJECT", "BigQuery project for the bronze dataset.", local=True),
    Field("BQ_DATASET", "BigQuery bronze dataset.", "bronze_erp_mtdd", local=True),
    Field("BQ_LOCATION", "BigQuery location.", "us-central1", local=True),
    Field(
        "ESL_API_URL", "Where the pipeline submits proposals.", "http://127.0.0.1:8091", local=True
    ),
    Field("ESL_ACTOR", "Name recorded on proposals.", local=True),
    Field("ERP_MTDD_DIR", "Folder with the pinned Kaggle extract.", local=True),
]


# --- terraform.tfvars ------------------------------------------------------------

_PROJECT = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
_BUCKET = r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]"
_REGION = r"[a-z]+-[a-z]+\d+"


def tfvars(env: dict[str, str]) -> str:
    """Terraform's variables from .env. No secret is in .env's infra fields or here."""

    def get(key: str, default: str = "") -> str:
        return env.get(key, "").strip() or default

    def check(key: str, value: str, pattern: str, hint: str) -> str:
        if not re.fullmatch(pattern, value):
            raise SetupError(f"{key} in .env does not look right: {hint}")
        return value

    project = get("GCP_PROJECT_ID")
    if not project or project == PLACEHOLDER_PROJECT:
        raise SetupError(
            "Fill in GCP_PROJECT_ID in .env (run: python scripts/gcp_setup.py --init-env)"
        )
    bucket = get("GCS_BUCKET", get("S3_BUCKET"))
    if not bucket or bucket == PLACEHOLDER_BUCKET:
        raise SetupError("Fill in GCS_BUCKET in .env (the artifact bucket)")
    region = check("GCP_REGION", get("GCP_REGION", "us-central1"), _REGION, "e.g. us-central1")
    datasets = [d.strip() for d in get("ADOPT_DATASETS").split(",") if d.strip()]
    for layer in datasets:
        if layer not in {"bronze", "silver", "gold"}:
            raise SetupError("ADOPT_DATASETS lists bronze, silver, or gold")
    values = {
        "project_id": check("GCP_PROJECT_ID", project, _PROJECT, "a project id"),
        "region": region,
        "zone": check(
            "GCP_ZONE", get("GCP_ZONE", f"{region}-a"), _REGION + r"-[a-z]", "e.g. us-central1-a"
        ),
        "bucket_name": check("GCS_BUCKET", bucket, _BUCKET, "a bucket name"),
        "github_repository": check(
            "GITHUB_REPO",
            get("GITHUB_REPO", "hrishkul/emergent-semantic-layer"),
            r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+",
            "owner/repo",
        ),
        "machine_type": check(
            "VM_MACHINE_TYPE", get("VM_MACHINE_TYPE", "e2-standard-2"), r"[a-z0-9-]+", "e2-..."
        ),
        "adopt_gcp_setup": get("ADOPT_GCP_SETUP", "0") == "1",
        "adopt_bucket": get("ADOPT_BUCKET", "0") == "1",
        "adopt_datasets": datasets,
    }
    lines = ["# Written by scripts/gcp_setup.py --tfvars from .env. Git ignores it."]
    lines += [f"{key} = {json.dumps(value)}" for key, value in values.items()]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--env", type=Path, default=ROOT / ".env", help="path to the .env file")
    parser.add_argument("--init-env", action="store_true", help="ask for each setting, write .env")
    parser.add_argument("--tfvars", action="store_true", help="write terraform.tfvars from .env")
    parser.add_argument("--tfvars-path", type=Path, default=TFVARS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    try:
        if args.init_env:
            init_env(args.env)
            return 0
        if args.tfvars:
            if not args.env.is_file():
                raise SetupError(
                    f"No .env at {args.env}. Run: python scripts/gcp_setup.py --init-env"
                )
            args.tfvars_path.write_text(tfvars(parse_env(args.env.read_text())))
            print(f"Wrote {args.tfvars_path}. Next: see SETUP.md, terraform init and apply.")
            return 0
    except SetupError as exc:
        print(f"\nStopped: {exc}", file=sys.stderr)
        return 1
    parser.print_help()
    print("\nGoogle Cloud itself is built by Terraform now: see SETUP.md.")
    return 2


if __name__ == "__main__":
    sys.exit(main())
