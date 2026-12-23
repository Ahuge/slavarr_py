"""Runs the real auto-deploy script with stand-ins for docker, curl and nas.sh."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

JOBS = Path(__file__).parents[2] / "scripts" / "nas-jobs"
NEW, OLD = "a" * 40, "b" * 40

pytestmark = pytest.mark.skipif(not JOBS.is_dir() or not shutil.which("sh"), reason="needs the scripts and a shell")

DOCKER = """#!/bin/sh
echo "$*" >> "$T/docker.log"
case "$1 $2" in
  "pull -q") [ ! -e "$T/pull-fails" ] || { echo denied >&2; exit 1; } ;;
  "image inspect") case "$*" in *revision*) cat "$T/new" ;; *) echo "Fix a thing" ;; esac ;;
  images*) printf '%s\\n%s\\nold1\\n' "$(cat "$T/new")" "$(cat "$T/current")" ;;
esac
"""
NAS = """
echo "$2 ${3:-}" >> "$T/nas.log"
case "$2" in
  current|previous) cat "$T/current" ;;
  deploy) cat "$T/deploy-output"; [ ! -e "$T/deploy-fails" ] ;;
esac
"""


@pytest.fixture
def run(tmp_path):
    for name in ("common.sh", "auto-deploy.sh"):
        shutil.copy(JOBS / name, tmp_path / name)
    (tmp_path / "nas.sh").write_text(NAS)
    (tmp_path / "bin").mkdir()
    for name, text in {"docker": DOCKER, "curl": "#!/bin/sh\nexit 1\n", "jq": "#!/bin/sh\nexit 1\n"}.items():
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "env").write_text("")
    (tmp_path / "new").write_text(NEW)
    (tmp_path / "current").write_text(OLD)
    (tmp_path / "deploy-output").write_text("The bot is running and healthy.\n")

    def go():
        env = {**os.environ, "T": str(tmp_path), "PATH": f"{tmp_path}/bin:{os.environ['PATH']}",
               "HOME_DIR": str(tmp_path / "home"), "BOT_ENV": str(tmp_path / "env"), "JOBS": str(tmp_path)}
        return subprocess.run(["sh", str(tmp_path / "auto-deploy.sh")], env=env, capture_output=True, text=True)

    go.dir = tmp_path
    go.deploys = lambda: [x for x in (tmp_path / "nas.log").read_text().splitlines() if x.startswith("deploy")] \
        if (tmp_path / "nas.log").exists() else []
    return go


def test_deploys_a_new_version_once(run):
    first = run()
    assert first.returncode == 0, first.stderr
    assert "updated to aaaaaaa: Fix a thing" in first.stdout
    run()
    assert run.deploys() == [f"deploy {NEW}"]
    removed = [x for x in (run.dir / "docker.log").read_text().splitlines() if x.startswith("rmi")]
    assert removed == ["rmi ghcr.io/ahuge/slavarr_py:old1"]


def test_does_nothing_when_already_running(run):
    (run.dir / "current").write_text(NEW)
    assert run().returncode == 0
    assert run.deploys() == []


def test_going_back_by_hand_lasts_until_the_next_merge(run):
    run()
    (run.dir / "current").write_text(OLD)
    run()
    assert len(run.deploys()) == 1
    (run.dir / "new").write_text("c" * 40)
    run()
    assert run.deploys()[-1] == "deploy " + "c" * 40


def test_a_failed_version_is_reported_and_not_retried(run):
    (run.dir / "deploy-fails").touch()
    (run.dir / "deploy-output").write_text("The previous version is running again.\n")
    result = run()
    assert result.returncode == 1
    assert "put the previous one back" in result.stdout
    run()
    assert len(run.deploys()) == 1


def test_says_so_when_the_old_version_is_down_too(run):
    (run.dir / "deploy-fails").touch()
    assert "may be down" in run().stdout


def test_reports_only_once_when_it_cannot_check(run):
    (run.dir / "pull-fails").touch()
    (run.dir / "home" / "state").mkdir(parents=True)
    (run.dir / "home" / "state" / "pull-fails").write_text("70")
    said = ["haven't been able to check" in run().stdout for _ in range(3)]
    assert said == [False, True, False]
    assert run.deploys() == []


def test_ignores_an_image_without_a_commit(run):
    (run.dir / "new").write_text("<no value>")
    assert run().returncode == 1
    assert run.deploys() == []
