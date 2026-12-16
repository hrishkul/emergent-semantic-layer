import importlib.util
import json
import stat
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
ADOPT_GCP_SETUP=1
ADOPT_DATASETS=bronze, silver
"""

SECRET = "hmac-secret-value-that-must-not-leak"


def _hcl(text: str) -> dict:
    """terraform.tfvars as written here is one `key = json` per line."""

    values = {}
    for line in text.splitlines():
        if line and not line.startswith("#"):
            key, _, value = line.partition(" = ")
            values[key] = json.loads(value)
    return values


def test_tfvars_come_from_env_and_hold_no_secret():
    text = gcp_setup.tfvars(gcp_setup.parse_env(ENV))
    assert "never-read-by-setup" not in text
    assert _hcl(text) == {
        "project_id": "esl-demo-123",
        "region": "us-central1",
        "zone": "us-central1-a",
        "bucket_name": "esl-artifacts-demo",
        "github_repository": "hrishkul/emergent-semantic-layer",
        "machine_type": "e2-standard-2",
        "adopt_gcp_setup": True,
        "adopt_bucket": False,
        "adopt_datasets": ["bronze", "silver"],
    }


def test_tfvars_cli_writes_the_file(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text(ENV)
    target = tmp_path / "terraform.tfvars"
    code = gcp_setup.main(["--env", str(env), "--tfvars", "--tfvars-path", str(target)])
    assert code == 0
    assert _hcl(target.read_text())["project_id"] == "esl-demo-123"
    assert "never-read-by-setup" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("ADOPT_DATASETS=bronze,platinum", "ADOPT_DATASETS"),
        ("GCP_ZONE=central", "GCP_ZONE"),
        ("GCS_BUCKET=your-bucket-name", "GCS_BUCKET"),
    ],
)
def test_tfvars_refuse_bad_values(line, message):
    with pytest.raises(gcp_setup.SetupError, match=message):
        gcp_setup.tfvars(gcp_setup.parse_env(ENV + line + "\n"))


def test_without_a_flag_it_points_to_terraform(capsys):
    assert gcp_setup.main([]) == 2
    assert "Terraform" in capsys.readouterr().out


def test_parse_env_error_names_the_line_not_the_value():
    with pytest.raises(gcp_setup.SetupError) as error:
        gcp_setup.parse_env("GOOD=1\nnot-a-pair supersecret\n")
    assert "line 2" in str(error.value)
    assert "supersecret" not in str(error.value)


def test_terraform_tfvars_is_ignored_by_git():
    assert "infra/terraform/terraform.tfvars" in (ROOT / ".gitignore").read_text()


def answers(values: dict[str, str], local: str = "n"):
    def ask(prompt: str) -> str:
        if "local-run" in prompt:
            return local
        return values.get(prompt.split(" ")[0], "")

    return ask


def test_init_env_writes_a_private_env_from_answers(tmp_path):
    (tmp_path / ".gitignore").write_text(".env\n")
    path = tmp_path / ".env"
    gcp_setup.init_env(
        path,
        ask=answers({"GCP_PROJECT_ID": "esl-demo-123", "GCS_BUCKET": "esl-artifacts-demo"}),
        ask_secret=lambda p: "",
        out=lambda s: None,
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    values = gcp_setup.parse_env(path.read_text())
    assert values["GCP_PROJECT_ID"] == "esl-demo-123"
    assert values["GCS_BUCKET"] == "esl-artifacts-demo"
    assert "S3_SECRET_KEY" not in path.read_text()  # local values skipped


def test_init_env_never_prints_hidden_values(tmp_path, capsys):
    (tmp_path / ".gitignore").write_text(".env\n")
    path = tmp_path / ".env"
    path.write_text(f"GCP_PROJECT_ID=esl-demo-123\nS3_BUCKET=b-demo\nS3_SECRET_KEY={SECRET}\n")
    typed = {"S3_ACCESS_KEY": "GOOGTYPEDACCESS"}

    def ask_secret(prompt: str) -> str:
        return typed.get(prompt.split(" ")[0], "")

    gcp_setup.init_env(path, ask=answers({}, local="y"), ask_secret=ask_secret)
    out = capsys.readouterr().out
    assert SECRET not in out and "GOOGTYPEDACCESS" not in out
    values = gcp_setup.parse_env(path.read_text())
    assert values["S3_SECRET_KEY"] == SECRET  # kept when Enter is pressed
    assert values["S3_ACCESS_KEY"] == "GOOGTYPEDACCESS"
    assert values["S3_BUCKET"] == "b-demo"


def test_init_env_refuses_when_git_would_track_env(tmp_path):
    with pytest.raises(gcp_setup.SetupError, match="gitignore"):
        gcp_setup.init_env(tmp_path / ".env", ask=answers({}), ask_secret=lambda p: "")
    assert not (tmp_path / ".env").exists()


def test_missing_project_points_to_init_env():
    with pytest.raises(gcp_setup.SetupError, match="--init-env"):
        gcp_setup.tfvars({})


def test_repo_gitignore_covers_env():
    assert gcp_setup._gitignored(ROOT)


@pytest.mark.parametrize(
    "value",
    ["plain-value", "a b # c", 'p$w`d\\x"y', "it's here", "abc+/=xyz"],
)
def test_env_lines_read_back_and_source_in_a_shell(tmp_path, value):
    line = gcp_setup._env_line("K", value)
    assert gcp_setup.parse_env(line) == {"K": value}
    (tmp_path / "e").write_text(line + "\n")
    shown = subprocess.run(
        ["bash", "-c", 'set -a; . "$1"; printf %s "$K"', "_", str(tmp_path / "e")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert shown == value
