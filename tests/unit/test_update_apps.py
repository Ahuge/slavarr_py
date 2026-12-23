"""Runs the real weekly update script with stand-ins for docker, curl and the backup."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

JOBS = Path(__file__).parents[2] / "scripts" / "nas-jobs"

pytestmark = pytest.mark.skipif(
    not JOBS.is_dir() or not shutil.which("sh") or not shutil.which("flock"), reason="needs the scripts and a shell"
)

# Each app has the image it runs in $T/<app>.runs; $T/<app>.tag is what its image name points at
DOCKER = """#!/bin/sh
echo "$*" >> "$T/docker.log"
for last; do :; done
case "$1 $2" in
  "inspect -f") case "$3" in *Running*) echo true ;; *Config.Image*) echo "$last" ;; *) cat "$T/$last.runs" ;; esac ;;
  "pull -q") [ ! -e "$T/$last.new" ] || cp "$T/$last.new" "$T/$last.tag" ;;
  "image inspect") cat "$T/$last.tag" ;;
  tag*) echo "$2" > "$T/$3.tag" ;;
  compose*) cp "$T/$last.tag" "$T/$last.runs" ;;
esac
"""
CURL = """#!/bin/sh
for last; do :; done
app=$(echo "$last" | sed 's#http://\\([a-z]*\\):.*#\\1#')
[ -e "$T/$app.dead" ] || grep -q bad "$T/$app.runs" && { printf 000; exit 1; }
[ "$app" = transmission ] && printf 401 || printf 200
"""


@pytest.fixture
def run(tmp_path):
    for name in ("common.sh", "update-apps.sh"):
        shutil.copy(JOBS / name, tmp_path / name)
    (tmp_path / "bin").mkdir()
    for path, text in {"bin/docker": DOCKER, "bin/curl": CURL, "backup.sh": "#!/bin/sh\n[ ! -e $T/no-backup ]\n"}.items():
        (tmp_path / path).write_text(text)
        (tmp_path / path).chmod(0o755)
    (tmp_path / "env").write_text("")
    for app in ("sonarr", "radarr", "prowlarr", "transmission"):
        (tmp_path / f"{app}.runs").write_text("old\n")
        (tmp_path / f"{app}.tag").write_text("old\n")

    def go():
        env = {**os.environ, "T": str(tmp_path), "PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "TRIES": "2", "WAIT": "0",
               "HOME_DIR": str(tmp_path / "home"), "BOT_ENV": str(tmp_path / "env"), "JOBS": str(tmp_path)}
        return subprocess.run(["sh", str(tmp_path / "update-apps.sh")], env=env, capture_output=True, text=True)

    go.dir = tmp_path
    go.ups = lambda: [x.split()[-1] for x in (tmp_path / "docker.log").read_text().splitlines() if " up -d" in x]
    go.runs = lambda app: (tmp_path / f"{app}.runs").read_text().strip()
    return go


def test_leaves_apps_alone_without_updates(run):
    result = run()
    assert result.returncode == 0, result.stderr
    assert run.ups() == []
    assert "Weekly app updates" not in result.stdout


def test_updates_only_what_changed(run):
    (run.dir / "sonarr.new").write_text("new\n")
    (run.dir / "transmission.new").write_text("new\n")
    result = run()
    assert run.ups() == ["sonarr", "transmission"]
    assert "Updated: sonarr transmission." in result.stdout
    assert "Problems" not in result.stdout


def test_puts_the_old_version_back(run):
    (run.dir / "sonarr.new").write_text("bad\n")
    (run.dir / "radarr.new").write_text("new\n")
    result = run()
    assert run.runs("sonarr") == "old"
    assert run.runs("radarr") == "new"
    assert "sonarr: the new version didn't start, so the old one is back" in result.stdout
    assert "Updated: radarr." in result.stdout


def test_says_when_an_app_is_down(run):
    (run.dir / "sonarr.new").write_text("bad\n")
    (run.dir / "sonarr.dead").touch()
    assert "sonarr: IT IS DOWN" in run().stdout


def test_no_updates_without_a_backup(run):
    (run.dir / "no-backup").touch()
    (run.dir / "sonarr.new").write_text("new\n")
    result = run()
    assert result.returncode == 1
    assert "skipped" in result.stdout
    assert run.runs("sonarr") == "old"
