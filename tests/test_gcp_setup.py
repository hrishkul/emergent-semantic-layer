import importlib.util
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("esl_gcp_setup", ROOT / "scripts" / "gcp_setup.py")
gcp_setup = importlib.util.module_from_spec(_spec)
sys.modules["esl_gcp_setup"] = gcp_setup
_spec.loader.exec_module(gcp_setup)

ENV = """
# comment
export GCP_PROJECT_ID=esl-demo-123
GITHUB_REPO="hrishkul/emergent-semantic-layer"
S3_BUCKET=esl-artifacts-demo  # the bucket the S3 driver uses
S3_SECRET_KEY=never-read-by-setup
"""

SECRET = "hmac-secret-value-that-must-not-leak"


def setup_md_env() -> str:
    """The .env block that SETUP.md documents."""

    text = (ROOT / "SETUP.md").read_text()
    return text.split("```dotenv\n", 1)[1].split("```", 1)[0]


def write_env(tmp_path: Path, text: str = ENV) -> Path:
    path = tmp_path / ".env"
    path.write_text(text)
    return path


def no_subprocess(*args, **kwargs):
    raise AssertionError("a dry run must not run anything")


def test_bucket_defaults_to_the_s3_driver_bucket():
    cfg = gcp_setup.Config.from_env(gcp_setup.parse_env(ENV))
    assert cfg.bucket == "esl-artifacts-demo"
    assert cfg.zone == "us-central1-a"
    assert cfg.runtime_sa == "esl-runtime@esl-demo-123.iam.gserviceaccount.com"


def test_setup_md_env_needs_a_project_and_a_bucket():
    values = gcp_setup.parse_env(setup_md_env())
    with pytest.raises(gcp_setup.SetupError, match="GCP_PROJECT_ID"):
        gcp_setup.Config.from_env(values)
    values["GCP_PROJECT_ID"] = "esl-demo-123"
    with pytest.raises(gcp_setup.SetupError, match="GCS_BUCKET"):
        gcp_setup.Config.from_env(values)
    values["GCS_BUCKET"] = "esl-artifacts-demo"
    assert gcp_setup.Config.from_env(values).vm_name == "esl-control-plane"


def test_parse_env_error_names_the_line_not_the_value():
    with pytest.raises(gcp_setup.SetupError) as error:
        gcp_setup.parse_env("GOOD=1\nnot-a-pair supersecret\n")
    assert "line 2" in str(error.value)
    assert "supersecret" not in str(error.value)


def test_dry_run_prints_the_plan_and_runs_nothing(tmp_path, capsys):
    shell = gcp_setup.Shell(dry_run=True, run=no_subprocess)
    assert gcp_setup.main(["--env", str(write_env(tmp_path))], shell=shell) == 0
    out = capsys.readouterr().out
    assert "gcloud storage buckets create gs://esl-artifacts-demo" in out
    assert "--public-access-prevention" in out
    assert "--source-ranges=35.235.240.0/20" in out
    assert "instances create esl-control-plane" in out
    assert "--deletion-protection" in out
    assert "roles/storage.objectUser" in out
    condition = (
        "assertion.repository == 'hrishkul/emergent-semantic-layer'"
        " && assertion.ref == 'refs/heads/main'"
    )
    assert shlex.quote(f"--attribute-condition={condition}") in out
    assert "keys create" not in out
    assert "never-read-by-setup" not in out
    assert "ESL_VM_NAME=esl-control-plane" in out


class FakeGcloud:
    """Nothing exists yet; every create succeeds; hmac create returns a key."""

    def __init__(self):
        self.calls = []
        self.stdin = {}

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        if "input" in kwargs:
            self.stdin[tuple(args)] = kwargs["input"]
        if "describe" in args and "projects" not in args:
            return subprocess.CompletedProcess(args, 1, "", "NOT_FOUND")
        if args[:3] == ["gcloud", "auth", "list"]:
            return subprocess.CompletedProcess(args, 0, "me@example.com\n", "")
        if args[:3] == ["gcloud", "projects", "describe"]:
            return subprocess.CompletedProcess(args, 0, "987654321\n", "")
        if args[:4] == ["gcloud", "secrets", "versions", "list"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:4] == ["gcloud", "storage", "hmac", "create"]:
            body = {"metadata": {"accessId": "GOOGTESTACCESS"}, "secret": SECRET}
            return subprocess.CompletedProcess(args, 0, json.dumps(body), "")
        return subprocess.CompletedProcess(args, 0, "", "")


def test_hmac_key_goes_to_secret_manager_and_is_never_printed(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(gcp_setup.shutil, "which", lambda name: f"/usr/bin/{name}")
    fake = FakeGcloud()
    shell = gcp_setup.Shell(dry_run=False, run=fake, sleep=lambda s: None)
    assert gcp_setup.main(["--env", str(write_env(tmp_path))], shell=shell) == 0
    captured = capsys.readouterr()
    assert SECRET not in captured.out and SECRET not in captured.err
    assert "GOOGTESTACCESS" not in captured.out
    [(args, data)] = fake.stdin.items()
    assert args[:4] == ("gcloud", "secrets", "versions", "add")
    assert json.loads(data) == {"access_key": "GOOGTESTACCESS", "secret_key": SECRET}
    assert not any(SECRET in " ".join(call) for call in fake.calls)
    assert not any("keys" in call for call in fake.calls)
    assert "projects/987654321/locations/global/workloadIdentityPools/github" in captured.out


def test_second_run_creates_nothing_and_keeps_the_existing_key(tmp_path, monkeypatch):
    monkeypatch.setattr(gcp_setup.shutil, "which", lambda name: f"/usr/bin/{name}")
    calls = []

    def everything_exists(args, **kwargs):
        calls.append(args)
        if args[:3] == ["gcloud", "auth", "list"]:
            return subprocess.CompletedProcess(args, 0, "me@example.com\n", "")
        return subprocess.CompletedProcess(args, 0, "1\n", "")

    shell = gcp_setup.Shell(
        dry_run=False, run=everything_exists, sleep=lambda s: None, out=lambda s: None
    )
    assert gcp_setup.main(["--env", str(write_env(tmp_path))], shell=shell) == 0
    assert not any("create" in c or "create-oidc" in c for c in calls)
    assert not any(c[:4] == ["gcloud", "secrets", "versions", "add"] for c in calls)
    assert any("update-oidc" in c for c in calls)
    assert any(c[:4] == ["gcloud", "compute", "instances", "add-metadata"] for c in calls)


def test_unexpected_hmac_output_stops_without_echoing_it():
    with pytest.raises(gcp_setup.SetupError) as error:
        gcp_setup.hmac_payload('{"secret": "' + SECRET + '"}')
    assert SECRET not in str(error.value)


def test_startup_script_never_traces_or_prints_the_key():
    script = (ROOT / "deploy" / "gcp" / "vm-startup.sh").read_text()
    assert "set -x" not in script
    assert 'echo "$HMAC"' not in script
