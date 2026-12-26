"""Runs the real Plex recovery script with stand-ins for the NAS's own commands and /proc."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "nas-jobs" / "plex-recover.sh"

pytestmark = pytest.mark.skipif(not SCRIPT.is_file() or not shutil.which("sh"), reason="needs the script and a shell")

STUBS = {
    "getcfg": 'case "$2" in Enable) cat "$T/enable" ;; Install_Path) echo "$T/plex" ;; esac',
    "log_tool": 'echo "$*" >> "$T/nas.log"',
    "sleep": '[ ! -e "$T/comes-back" ] || { mkdir -p "$T/proc/7"; echo "Plex Media Serv" > "$T/proc/7/comm"; }',
}
# Like the real one: does nothing useful when the old .pid file is still there
PLEX = """
echo "$1" >> "$T/starts"
[ ! -e "$T/plex/Library/Plex Media Server/plexmediaserver.pid" ] || exit 1
[ ! -e "$T/broken" ] || exit 1
mkdir -p "$T/proc/9"; echo "Plex Media Serv" > "$T/proc/9/comm"
"""


class Nas:
    def __init__(self, root):
        self.root = root
        self.pid = root / "plex/Library/Plex Media Server/plexmediaserver.pid"

    def run(self):
        env = {
            **os.environ, "T": str(self.root), "PATH": f"{self.root}/bin:{os.environ['PATH']}",
            "PROC": str(self.root / "proc"), "TRIES_FILE": str(self.root / "tries"),
        }
        subprocess.run(["sh", str(SCRIPT)], env=env, check=True, timeout=20)

    def read(self, name):
        path = self.root / name
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def nas(tmp_path):
    """A NAS that has been up for an hour, where Plex was cut off."""
    nas = Nas(tmp_path)
    (tmp_path / "bin").mkdir()
    for name, body in STUBS.items():
        (tmp_path / "bin" / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / "bin" / name).chmod(0o755)
    nas.pid.parent.mkdir(parents=True)
    nas.pid.write_text("23440")
    (tmp_path / "plex/plex.sh").write_text(PLEX)
    (tmp_path / "enable").write_text("TRUE\n")
    (tmp_path / "proc/1").mkdir(parents=True)
    (tmp_path / "proc/1/comm").write_text("init\n")
    (tmp_path / "proc/uptime").write_text("3600.12 1.0\n")
    return nas


def test_starts_plex_after_a_sudden_stop(nas):
    nas.run()
    assert nas.read("starts") == ["start"]
    assert "started again" in nas.read("nas.log")[0]
    nas.run()
    assert nas.read("starts") == ["start"]


def test_leaves_a_running_plex_alone(nas):
    (nas.root / "proc/5").mkdir()
    (nas.root / "proc/5/comm").write_text("Plex Media Serv\n")
    nas.run()
    assert nas.read("starts") == [] and nas.pid.exists()


def test_the_scanner_does_not_count_as_plex(nas):
    (nas.root / "proc/5").mkdir()
    (nas.root / "proc/5/comm").write_text("Plex Media Scan\n")
    nas.run()
    assert nas.read("starts") == ["start"]


@pytest.mark.parametrize("case", ["disabled", "stopped normally", "still starting up", "comes back by itself"])
def test_does_nothing_when_it_should_not(nas, case):
    if case == "disabled":
        (nas.root / "enable").write_text("FALSE\n")
    elif case == "stopped normally":
        nas.pid.unlink()
    elif case == "still starting up":
        (nas.root / "proc/uptime").write_text("120.5 1.0\n")
    else:
        (nas.root / "comes-back").touch()
    nas.run()
    assert nas.read("starts") == [] and nas.read("nas.log") == []


def test_gives_up_after_three_tries_a_day(nas):
    (nas.root / "broken").touch()
    for _ in range(5):
        nas.run()
    log = nas.read("nas.log")
    assert len(nas.read("starts")) == len(log) == 3
    assert "after 3 tries" in log[-1] and str(nas.pid) in log[-1]


def test_tries_again_the_next_day(nas):
    (nas.root / "tries").write_text("2020-01-01 3\n")
    nas.run()
    assert nas.read("starts") == ["start"]


def test_successful_starts_do_not_use_up_the_tries(nas):
    for _ in range(4):
        nas.pid.write_text("23440")
        shutil.rmtree(nas.root / "proc/9", ignore_errors=True)
        nas.run()
    assert nas.read("starts") == ["start"] * 4
