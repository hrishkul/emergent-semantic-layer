#!/usr/bin/env python3
"""Set up Google Cloud for emergent-semantic-layer, from your own machine.

    python scripts/gcp_setup.py --init-env   # asks for each value, writes .env
    python scripts/gcp_setup.py --dry-run
    python scripts/gcp_setup.py

It reads .env from the repository root and calls gcloud as you (`gcloud auth
login`). It never creates or downloads a service account key: GitHub Actions
signs in through Workload Identity Federation instead. Every step checks before
it creates, so running it again is safe. Standard library only.

What it sets up, following plan/DECISIONS.md: the APIs (BigQuery and Vertex AI
included, for the pipeline and the debate you run locally), the artifact bucket,
an Artifact Registry repository, a runtime service account, an HMAC key for the
S3 driver kept in Secret Manager (it is never printed), a Compute Engine VM that
runs Postgres and the API, a firewall rule that admits only IAP, a deploy
service account for GitHub Actions, and the federation that lets only this
repository's main branch act as that deploy account.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STARTUP_SCRIPT = ROOT / "deploy" / "gcp" / "vm-startup.sh"

APIS = [
    "compute.googleapis.com",
    "storage.googleapis.com",
    "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com",
    "bigquery.googleapis.com",
    "aiplatform.googleapis.com",
    "iap.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "sts.googleapis.com",
    "cloudresourcemanager.googleapis.com",
]

RUNTIME_PROJECT_ROLES = ["roles/logging.logWriter", "roles/monitoring.metricWriter"]
DEPLOY_INSTANCE_ROLE = "eslVmDeploy"
DEPLOY_INSTANCE_PERMISSIONS = ["compute.instances.get", "compute.instances.setMetadata"]
DEPLOY_OPERATIONS_ROLE = "eslVmOperations"
DEPLOY_OPERATIONS_PERMISSIONS = ["compute.zoneOperations.get"]
IAP_RANGE = "35.235.240.0/20"
NETWORK_TAG = "esl-api"
GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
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


def _check(key: str, value: str, pattern: str, hint: str) -> str:
    if not re.fullmatch(pattern, value):
        raise SetupError(f"{key} in .env does not look right: {hint}")
    return value


@dataclass(frozen=True)
class Config:
    project: str
    region: str
    zone: str
    github_repo: str
    github_owner_id: str
    bucket: str
    ar_repository: str
    runtime_sa_name: str
    deploy_sa_name: str
    hmac_secret: str
    vm_name: str
    machine_type: str
    disk_gb: str
    network: str
    wif_pool: str
    wif_provider: str
    set_github_variables: bool

    @property
    def runtime_sa(self) -> str:
        return f"{self.runtime_sa_name}@{self.project}.iam.gserviceaccount.com"

    @property
    def deploy_sa(self) -> str:
        return f"{self.deploy_sa_name}@{self.project}.iam.gserviceaccount.com"

    @property
    def registry(self) -> str:
        return f"{self.region}-docker.pkg.dev"

    @classmethod
    def from_env(cls, env: dict[str, str]) -> Config:
        def get(key: str, default: str | None = None) -> str:
            value = env.get(key, "").strip() or default
            if value is None:
                raise SetupError(
                    f"{key} is missing from .env (run: python scripts/gcp_setup.py --init-env)"
                )
            return value

        project = get("GCP_PROJECT_ID")
        if project == PLACEHOLDER_PROJECT:
            raise SetupError("Fill in GCP_PROJECT_ID in .env (gcloud projects list shows yours)")
        # The bucket the S3 driver already uses (S3_BUCKET) is the default.
        bucket = get("GCS_BUCKET", env.get("S3_BUCKET", "").strip() or None)
        if bucket == PLACEHOLDER_BUCKET:
            raise SetupError("Fill in GCS_BUCKET in .env (the artifact bucket)")
        region = _check(
            "GCP_REGION", get("GCP_REGION", "us-central1"), r"[a-z]+-[a-z]+\d+", "e.g. us-central1"
        )
        sa = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
        wif = r"[a-z0-9][a-z0-9-]{2,30}[a-z0-9]"
        name = r"[a-z]([a-z0-9-]{0,61}[a-z0-9])?"
        return cls(
            project=_check(
                "GCP_PROJECT_ID", project, r"[a-z][a-z0-9-]{4,28}[a-z0-9]", "a project id"
            ),
            region=region,
            zone=_check(
                "GCP_ZONE",
                get("GCP_ZONE", f"{region}-a"),
                r"[a-z]+-[a-z]+\d+-[a-z]",
                "e.g. us-central1-a",
            ),
            github_repo=_check(
                "GITHUB_REPO", get("GITHUB_REPO"), r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", "owner/repo"
            ),
            github_owner_id=_check(
                "GITHUB_OWNER_ID", get("GITHUB_OWNER_ID", ""), r"\d*", "digits only, or empty"
            ),
            bucket=_check(
                "GCS_BUCKET", bucket, r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]", "a bucket name"
            ),
            ar_repository=_check("AR_REPOSITORY", get("AR_REPOSITORY", "esl"), name, "lowercase"),
            runtime_sa_name=_check(
                "RUNTIME_SA_NAME", get("RUNTIME_SA_NAME", "esl-runtime"), sa, "6-30 chars"
            ),
            deploy_sa_name=_check(
                "DEPLOY_SA_NAME", get("DEPLOY_SA_NAME", "esl-deployer"), sa, "6-30 chars"
            ),
            hmac_secret=_check(
                "HMAC_SECRET_NAME",
                get("HMAC_SECRET_NAME", "esl-artifact-store-hmac"),
                r"[A-Za-z0-9_-]{1,255}",
                "letters, digits, - and _",
            ),
            vm_name=_check("VM_NAME", get("VM_NAME", "esl-control-plane"), name, "lowercase"),
            machine_type=_check(
                "VM_MACHINE_TYPE",
                get("VM_MACHINE_TYPE", "e2-micro"),
                r"[a-z0-9-]+",
                "e.g. e2-micro",
            ),
            disk_gb=_check("VM_DISK_GB", get("VM_DISK_GB", "30"), r"[1-9]\d{0,3}", "a size in GB"),
            network=_check("VPC_NETWORK", get("VPC_NETWORK", "default"), name, "a network name"),
            wif_pool=_check("WIF_POOL_ID", get("WIF_POOL_ID", "github"), wif, "4-32 chars"),
            wif_provider=_check(
                "WIF_PROVIDER_ID", get("WIF_PROVIDER_ID", "esl-github"), wif, "4-32 chars"
            ),
            set_github_variables=get("SET_GITHUB_VARIABLES", "0") == "1",
        )


# --- writing .env on your machine -------------------------------------------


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
    out(f"\nSaved {path}, readable by you only. Next: python scripts/gcp_setup.py --dry-run")


ENV_FIELDS = [
    Field("GCP_PROJECT_ID", "Your Google Cloud project id (gcloud projects list shows it)."),
    Field("GCP_REGION", "Region for the bucket, Artifact Registry and the VM.", "us-central1"),
    Field("GCP_ZONE", "Zone for the VM.", "us-central1-a"),
    Field(
        "GITHUB_REPO",
        "The only GitHub repository allowed to deploy, as owner/name.",
        "hrishkul/emergent-semantic-layer",
    ),
    Field(
        "GITHUB_OWNER_ID",
        "Optional: your numeric GitHub user id (gh api users/hrishkul --jq .id).",
    ),
    Field("GCS_BUCKET", "The artifact bucket. Empty means S3_BUCKET. An existing one is kept."),
    Field("AR_REPOSITORY", "Artifact Registry Docker repository for the API image.", "esl"),
    Field("RUNTIME_SA_NAME", "Service account the VM runs as.", "esl-runtime"),
    Field("DEPLOY_SA_NAME", "Service account GitHub Actions deploys as.", "esl-deployer"),
    Field(
        "HMAC_SECRET_NAME",
        "Secret Manager secret that will hold the VM's bucket HMAC key.",
        "esl-artifact-store-hmac",
    ),
    Field("VM_NAME", "The VM that runs Postgres and the API.", "esl-control-plane"),
    Field("VM_MACHINE_TYPE", "e2-micro is always free in us-central1.", "e2-micro"),
    Field("VM_DISK_GB", "Boot disk in GB. 30 is inside the free tier.", "30"),
    Field("VPC_NETWORK", "VPC network for the VM and its firewall rule.", "default"),
    Field("WIF_POOL_ID", "Workload Identity pool (can be shared across repos).", "github"),
    Field("WIF_PROVIDER_ID", "Provider for this repository in that pool.", "esl-github"),
    Field(
        "SET_GITHUB_VARIABLES",
        "1 sets the GitHub repository variables with gh, 0 prints them for you.",
        "0",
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


# --- running gcloud ----------------------------------------------------------


class Shell:
    """Prints every command. In a dry run nothing is executed, not even reads."""

    def __init__(
        self,
        dry_run: bool,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        out: Callable[[str], None] = print,
    ) -> None:
        self.dry_run = dry_run
        self._run = run
        self._sleep = sleep
        self.out = out

    def exists(self, args: Sequence[str]) -> bool:
        """A read-only describe. Returns False in a dry run, so every create is shown."""

        if self.dry_run:
            return False
        return self._run(list(args), capture_output=True, text=True).returncode == 0

    def read(self, args: Sequence[str], placeholder: str) -> str:
        if self.dry_run:
            return placeholder
        result = self._run(list(args), capture_output=True, text=True)
        if result.returncode != 0:
            raise SetupError(f"failed: {shlex.join(args)}\n{result.stderr.strip()}")
        return result.stdout.strip()

    def run(self, args: Sequence[str], *, retries: int = 1) -> None:
        self.out(f"  $ {shlex.join(args)}")
        if self.dry_run:
            return
        for attempt in range(1, retries + 1):
            result = self._run(list(args), capture_output=True, text=True)
            if result.returncode == 0:
                return
            if attempt < retries:
                # New service accounts take a few seconds to show up in IAM.
                self._sleep(5)
        raise SetupError(f"failed: {shlex.join(args)}\n{result.stderr.strip()}")

    def capture(self, args: Sequence[str]) -> str:
        """Runs a command whose output is sensitive. Its output is returned, never printed."""

        self.out(f"  $ {shlex.join(args)}  (output kept out of the log)")
        if self.dry_run:
            return ""
        result = self._run(list(args), capture_output=True, text=True)
        if result.returncode != 0:
            raise SetupError(f"failed: {shlex.join(args)}\n{result.stderr.strip()}")
        return result.stdout

    def feed(self, args: Sequence[str], data: str, label: str) -> None:
        """Runs a command with data on stdin. The data is never printed."""

        self.out(f"  $ {shlex.join(args)}  < {label}")
        if self.dry_run:
            return
        result = self._run(list(args), input=data, capture_output=True, text=True)
        if result.returncode != 0:
            raise SetupError(f"failed: {shlex.join(args)}\n{result.stderr.strip()}")


def step(out: Callable[[str], None], title: str) -> None:
    out(f"\n== {title}")


def ensure(sh: Shell, what: str, describe: list[str], create: list[str]) -> bool:
    if sh.exists(describe):
        sh.out(f"  {what} already exists, left as is")
        return False
    sh.run(create)
    return True


def bind_project(sh: Shell, project: str, member: str, role: str) -> None:
    sh.run(
        [
            "gcloud",
            "projects",
            "add-iam-policy-binding",
            project,
            f"--member={member}",
            f"--role={role}",
            "--condition=None",
            "--format=none",
        ],
        retries=6,
    )


def bind_service_account(sh: Shell, cfg: Config, target: str, member: str, role: str) -> None:
    sh.run(
        [
            "gcloud",
            "iam",
            "service-accounts",
            "add-iam-policy-binding",
            target,
            f"--member={member}",
            f"--role={role}",
            f"--project={cfg.project}",
            "--format=none",
        ],
        retries=6,
    )


def ensure_service_account(sh: Shell, cfg: Config, name: str, email: str, title: str) -> None:
    ensure(
        sh,
        f"service account {email}",
        ["gcloud", "iam", "service-accounts", "describe", email, f"--project={cfg.project}"],
        [
            "gcloud",
            "iam",
            "service-accounts",
            "create",
            name,
            f"--display-name={title}",
            f"--project={cfg.project}",
        ],
    )


def wif_condition(cfg: Config) -> str:
    condition = f"assertion.repository == '{cfg.github_repo}' && assertion.ref == 'refs/heads/main'"
    if cfg.github_owner_id:
        condition += f" && assertion.repository_owner_id == '{cfg.github_owner_id}'"
    return condition


def setup_federation(sh: Shell, cfg: Config, number: str) -> str:
    """Pool, provider, and the binding that lets this repo act as the deploy account."""

    p = f"--project={cfg.project}"
    ensure(
        sh,
        f"workload identity pool {cfg.wif_pool}",
        [
            "gcloud",
            "iam",
            "workload-identity-pools",
            "describe",
            cfg.wif_pool,
            "--location=global",
            p,
        ],
        [
            "gcloud",
            "iam",
            "workload-identity-pools",
            "create",
            cfg.wif_pool,
            "--location=global",
            "--display-name=GitHub Actions",
            p,
        ],
    )
    provider_args = [
        cfg.wif_provider,
        f"--workload-identity-pool={cfg.wif_pool}",
        "--location=global",
        f"--issuer-uri={GITHUB_ISSUER}",
        "--attribute-mapping=google.subject=assertion.sub,"
        "attribute.repository=assertion.repository,"
        "attribute.ref=assertion.ref,"
        "attribute.repository_owner_id=assertion.repository_owner_id",
        f"--attribute-condition={wif_condition(cfg)}",
        p,
    ]
    created = ensure(
        sh,
        f"provider {cfg.wif_provider}",
        [
            "gcloud",
            "iam",
            "workload-identity-pools",
            "providers",
            "describe",
            cfg.wif_provider,
            f"--workload-identity-pool={cfg.wif_pool}",
            "--location=global",
            p,
        ],
        ["gcloud", "iam", "workload-identity-pools", "providers", "create-oidc", *provider_args],
    )
    if not created:
        sh.out("  keeping its condition in step with .env:")
        sh.run(
            ["gcloud", "iam", "workload-identity-pools", "providers", "update-oidc", *provider_args]
        )

    pool_path = f"projects/{number}/locations/global/workloadIdentityPools/{cfg.wif_pool}"
    principal = (
        f"principalSet://iam.googleapis.com/{pool_path}/attribute.repository/{cfg.github_repo}"
    )
    bind_service_account(sh, cfg, cfg.deploy_sa, principal, "roles/iam.workloadIdentityUser")
    return f"{pool_path}/providers/{cfg.wif_provider}"


def github_variables(cfg: Config, provider: str) -> dict[str, str]:
    return {
        "GCP_PROJECT_ID": cfg.project,
        "GCP_REGION": cfg.region,
        "GCP_ZONE": cfg.zone,
        "GCP_WIF_PROVIDER": provider,
        "GCP_DEPLOY_SA": cfg.deploy_sa,
        "GCP_AR_REPOSITORY": cfg.ar_repository,
        "ESL_VM_NAME": cfg.vm_name,
    }


def publish_variables(sh: Shell, cfg: Config, variables: dict[str, str]) -> None:
    step(sh.out, "GitHub repository variables (names and ids, not secrets)")
    use_gh = cfg.set_github_variables and (sh.dry_run or shutil.which("gh"))
    if cfg.set_github_variables and not use_gh:
        sh.out("  gh is not installed, so set these by hand instead.")
    for name, value in variables.items():
        if use_gh:
            sh.run(["gh", "variable", "set", name, f"--body={value}", f"--repo={cfg.github_repo}"])
        else:
            sh.out(f"  {name}={value}")
    if not use_gh:
        sh.out(
            f"  Add them at https://github.com/{cfg.github_repo}/settings/variables/actions"
            " or set SET_GITHUB_VARIABLES=1 to have gh do it."
        )


# --- the plan ----------------------------------------------------------------


def hmac_payload(raw: str) -> str:
    """The secret's value, from `gcloud storage hmac create --format=json` output."""

    try:
        created = json.loads(raw)
        metadata = created.get("metadata") or created
        access_key = metadata.get("accessId") or created.get("accessId")
        secret_key = created.get("secret")
    except (ValueError, AttributeError):
        access_key = secret_key = None
    if not access_key or not secret_key:
        raise SetupError(
            "gcloud storage hmac create returned an unexpected shape. A key may have been"
            " created: check Cloud Storage, Settings, Interoperability."
        )
    return json.dumps({"access_key": access_key, "secret_key": secret_key})


def store_hmac_key(sh: Shell, cfg: Config) -> None:
    """An HMAC key for the runtime account, straight into Secret Manager.

    The S3 driver talks to Cloud Storage's XML endpoint, which needs an HMAC
    key. The VM reads it from Secret Manager at deploy time. The key passes
    through this process's memory only and is never printed or written to disk.
    """

    p = f"--project={cfg.project}"
    ensure(
        sh,
        f"secret {cfg.hmac_secret}",
        ["gcloud", "secrets", "describe", cfg.hmac_secret, p],
        ["gcloud", "secrets", "create", cfg.hmac_secret, "--replication-policy=automatic", p],
    )
    existing = sh.read(
        [
            "gcloud",
            "secrets",
            "versions",
            "list",
            cfg.hmac_secret,
            "--filter=state:ENABLED",
            "--format=value(name)",
            "--limit=1",
            p,
        ],
        "",
    )
    if existing:
        sh.out("  the secret already holds a key, left as is")
    else:
        raw = sh.capture(
            ["gcloud", "storage", "hmac", "create", cfg.runtime_sa, p, "--format=json"]
        )
        payload = ""
        if not sh.dry_run:
            payload = hmac_payload(raw)
        sh.feed(
            ["gcloud", "secrets", "versions", "add", cfg.hmac_secret, "--data-file=-", p],
            payload,
            "the HMAC key from the step above (not shown)",
        )
    sh.run(
        [
            "gcloud",
            "secrets",
            "add-iam-policy-binding",
            cfg.hmac_secret,
            f"--member=serviceAccount:{cfg.runtime_sa}",
            "--role=roles/secretmanager.secretAccessor",
            p,
            "--format=none",
        ],
        retries=6,
    )


def ensure_custom_role(
    sh: Shell, cfg: Config, role: str, title: str, permissions: list[str]
) -> str:
    ensure(
        sh,
        f"custom role {role}",
        ["gcloud", "iam", "roles", "describe", role, f"--project={cfg.project}"],
        [
            "gcloud",
            "iam",
            "roles",
            "create",
            role,
            f"--project={cfg.project}",
            f"--title={title}",
            f"--permissions={','.join(permissions)}",
            "--stage=GA",
        ],
    )
    return f"projects/{cfg.project}/roles/{role}"


def setup(cfg: Config, sh: Shell) -> dict[str, str]:
    out = sh.out
    p = f"--project={cfg.project}"
    runtime = f"serviceAccount:{cfg.runtime_sa}"
    deployer = f"serviceAccount:{cfg.deploy_sa}"
    loc = f"--location={cfg.region}"
    zone = f"--zone={cfg.zone}"

    step(out, "Check your gcloud login and the project")
    account = sh.read(
        ["gcloud", "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"],
        "you@example.com",
    )
    if not account:
        raise SetupError("No active gcloud login. Run: gcloud auth login")
    out(f"  signed in as {account.splitlines()[0]}")
    number = sh.read(
        ["gcloud", "projects", "describe", cfg.project, "--format=value(projectNumber)"],
        "PROJECT_NUMBER",
    )
    out(f"  project {cfg.project} (number {number})")

    step(out, "Enable APIs")
    sh.run(["gcloud", "services", "enable", *APIS, p])

    step(out, f"Artifact bucket gs://{cfg.bucket}")
    created = ensure(
        sh,
        f"bucket gs://{cfg.bucket}",
        ["gcloud", "storage", "buckets", "describe", f"gs://{cfg.bucket}", p],
        [
            "gcloud",
            "storage",
            "buckets",
            "create",
            f"gs://{cfg.bucket}",
            loc,
            "--default-storage-class=STANDARD",
            "--uniform-bucket-level-access",
            "--public-access-prevention",
            p,
        ],
    )
    if created:
        sh.run(["gcloud", "storage", "buckets", "update", f"gs://{cfg.bucket}", "--versioning", p])

    step(out, "Artifact Registry repository for the API image")
    ensure(
        sh,
        f"repository {cfg.ar_repository}",
        ["gcloud", "artifacts", "repositories", "describe", cfg.ar_repository, loc, p],
        [
            "gcloud",
            "artifacts",
            "repositories",
            "create",
            cfg.ar_repository,
            "--repository-format=docker",
            loc,
            "--description=emergent-semantic-layer images",
            p,
        ],
    )

    step(out, "Runtime service account for the VM")
    ensure_service_account(
        sh, cfg, cfg.runtime_sa_name, cfg.runtime_sa, "ESL control plane runtime"
    )
    for role in RUNTIME_PROJECT_ROLES:
        bind_project(sh, cfg.project, runtime, role)
    sh.run(
        [
            "gcloud",
            "storage",
            "buckets",
            "add-iam-policy-binding",
            f"gs://{cfg.bucket}",
            f"--member={runtime}",
            "--role=roles/storage.objectUser",
            p,
            "--format=none",
        ],
        retries=6,
    )
    sh.run(
        [
            "gcloud",
            "artifacts",
            "repositories",
            "add-iam-policy-binding",
            cfg.ar_repository,
            loc,
            f"--member={runtime}",
            "--role=roles/artifactregistry.reader",
            p,
            "--format=none",
        ],
        retries=6,
    )

    step(out, "HMAC key for the bucket, kept in Secret Manager")
    store_hmac_key(sh, cfg)

    step(out, "Firewall: SSH and the API (8091) only through IAP, nothing public")
    ensure(
        sh,
        "firewall rule esl-allow-iap",
        ["gcloud", "compute", "firewall-rules", "describe", "esl-allow-iap", p],
        [
            "gcloud",
            "compute",
            "firewall-rules",
            "create",
            "esl-allow-iap",
            f"--network={cfg.network}",
            "--direction=INGRESS",
            "--allow=tcp:22,tcp:8091",
            f"--source-ranges={IAP_RANGE}",
            f"--target-tags={NETWORK_TAG}",
            p,
        ],
    )

    step(out, f"VM {cfg.vm_name} ({cfg.machine_type}) for Postgres and the API")
    startup = f"--metadata-from-file=startup-script={STARTUP_SCRIPT}"
    metadata = (
        f"--metadata=enable-oslogin=TRUE,esl-bucket={cfg.bucket},"
        f"esl-hmac-secret={cfg.hmac_secret},esl-region={cfg.region},esl-registry={cfg.registry}"
    )
    created = ensure(
        sh,
        f"VM {cfg.vm_name}",
        ["gcloud", "compute", "instances", "describe", cfg.vm_name, zone, p],
        [
            "gcloud",
            "compute",
            "instances",
            "create",
            cfg.vm_name,
            zone,
            f"--machine-type={cfg.machine_type}",
            "--image-family=debian-12",
            "--image-project=debian-cloud",
            f"--boot-disk-size={cfg.disk_gb}GB",
            "--boot-disk-type=pd-standard",
            f"--service-account={cfg.runtime_sa}",
            "--scopes=cloud-platform",
            f"--tags={NETWORK_TAG}",
            f"--network={cfg.network}",
            "--shielded-secure-boot",
            "--shielded-vtpm",
            "--shielded-integrity-monitoring",
            "--deletion-protection",
            metadata,
            startup,
            p,
        ],
    )
    if not created:
        out("  keeping its startup script and settings in step (applies at the next boot):")
        sh.run(
            [
                "gcloud",
                "compute",
                "instances",
                "add-metadata",
                cfg.vm_name,
                zone,
                metadata,
                startup,
                p,
            ]
        )

    step(out, "Deploy service account for GitHub Actions")
    ensure_service_account(sh, cfg, cfg.deploy_sa_name, cfg.deploy_sa, "ESL deployer")
    sh.run(
        [
            "gcloud",
            "artifacts",
            "repositories",
            "add-iam-policy-binding",
            cfg.ar_repository,
            loc,
            f"--member={deployer}",
            "--role=roles/artifactregistry.writer",
            p,
            "--format=none",
        ],
        retries=6,
    )
    # Deploying means changing one metadata key on this one VM, nothing more.
    instance_role = ensure_custom_role(
        sh, cfg, DEPLOY_INSTANCE_ROLE, "ESL VM deploy", DEPLOY_INSTANCE_PERMISSIONS
    )
    sh.run(
        [
            "gcloud",
            "compute",
            "instances",
            "add-iam-policy-binding",
            cfg.vm_name,
            zone,
            f"--member={deployer}",
            f"--role={instance_role}",
            p,
            "--format=none",
        ],
        retries=6,
    )
    operations_role = ensure_custom_role(
        sh,
        cfg,
        DEPLOY_OPERATIONS_ROLE,
        "ESL VM deploy, wait on operations",
        DEPLOY_OPERATIONS_PERMISSIONS,
    )
    bind_project(sh, cfg.project, deployer, operations_role)
    # Changing metadata on a VM that runs as the runtime account needs actAs on it.
    bind_service_account(sh, cfg, cfg.runtime_sa, deployer, "roles/iam.serviceAccountUser")

    step(out, f"Workload Identity Federation: only {cfg.github_repo} on main may deploy")
    provider = setup_federation(sh, cfg, number)

    variables = github_variables(cfg, provider)
    publish_variables(sh, cfg, variables)
    return variables


def main(argv: Sequence[str] | None = None, shell: Shell | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="print the commands, run nothing")
    parser.add_argument("--env", type=Path, default=ROOT / ".env", help="path to the .env file")
    parser.add_argument(
        "--init-env",
        action="store_true",
        help="ask for each setting and write .env, readable by you only",
    )
    args = parser.parse_args(argv)

    try:
        if args.init_env:
            init_env(args.env)
            return 0
        if not args.env.is_file():
            raise SetupError(f"No .env at {args.env}. Run: python scripts/gcp_setup.py --init-env")
        cfg = Config.from_env(parse_env(args.env.read_text()))
        sh = shell or Shell(dry_run=args.dry_run)
        if not sh.dry_run and not shutil.which("gcloud"):
            raise SetupError("gcloud is not installed: https://cloud.google.com/sdk/docs/install")
        if sh.dry_run:
            sh.out("Dry run: printing the commands. Nothing is run and nothing is created.")
        setup(cfg, sh)
    except SetupError as exc:
        print(f"\nStopped: {exc}", file=sys.stderr)
        return 1

    if sh.dry_run:
        sh.out("\nDry run done. Run again without --dry-run to apply.")
    else:
        sh.out(
            "\nDone. The VM installs Docker and starts Postgres on its first boot, which takes a"
            " few minutes. Once the variables are set, run the deploy workflow from the Actions"
            " tab (or merge to main) to start the API. See SETUP.md for reaching it through IAP."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
