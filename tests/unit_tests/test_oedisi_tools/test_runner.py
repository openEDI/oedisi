"""Tests for the oedisi runner. They run real processes and only ever look at, or
stop, processes that they started themselves."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import click
import psutil
import pytest
from click.testing import CliRunner

from oedisi.tools import cli
from oedisi.tools.runner import INTERRUPT_EXIT_CODE, run_simulation

OK = "import sys; sys.exit(0)"
# Records its pid, then sleeps for a long time.
SLEEPER = """
import os, time
open("{name}.pid", "w").write(str(os.getpid()))
time.sleep(120)
"""
# Fails once every file it is told to wait for exists.
FAIL_AFTER = """
import os, sys, time
while not all(os.path.exists(p) for p in {wait_for!r}):
    time.sleep(0.05)
print("line one")
print("about to fail")
sys.exit(3)
"""
# Starts a child that sleeps, records both pids, then sleeps.
PARENT = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
open("child.pid", "w").write(str(child.pid))
open("parent.pid", "w").write(str(os.getpid()))
time.sleep(120)
"""
# Ignores requests to terminate.
STUBBORN = """
import os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
open("stubborn.pid", "w").write(str(os.getpid()))
time.sleep(120)
"""


def write_runner(tmp_path: Path, scripts: dict[str, str], **extra) -> str:
    federates = []
    for name, source in scripts.items():
        (tmp_path / f"{name}.py").write_text(source)
        federates.append({"directory": ".", "name": name, "exec": f"python {name}.py"})
    path = tmp_path / "runner.json"
    path.write_text(json.dumps({"name": "test", "federates": federates, **extra}))
    return str(path)


def read_pid(path: Path) -> int:
    return int(path.read_text())


def wait_for(path: Path, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while not (path.exists() and path.read_text()):
        assert time.time() < deadline, f"{path} never appeared"
        time.sleep(0.05)


def assert_gone(pid: int, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while psutil.pid_exists(pid):
        if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
            return
        assert time.time() < deadline, f"process {pid} is still running"
        time.sleep(0.05)


def test_success(tmp_path, capsys):
    runner = write_runner(tmp_path, {"a": OK, "b": OK})
    assert run_simulation(runner) == 0
    assert (tmp_path / "a.log").exists() and (tmp_path / "b.log").exists()
    assert "Done." in capsys.readouterr().out


def test_failure_stops_others_and_reports_only_first(tmp_path, capsys):
    runner = write_runner(
        tmp_path,
        {
            "sleeper": SLEEPER.format(name="sleeper"),
            "bad": FAIL_AFTER.format(wait_for=["sleeper.pid"]),
        },
    )
    assert run_simulation(runner) == 1
    assert_gone(read_pid(tmp_path / "sleeper.pid"))
    out = capsys.readouterr().out
    assert "Process bad exited with return code 3" in out
    assert "about to fail" in out
    assert "Process sleeper" not in out


def test_descendants_are_stopped(tmp_path):
    runner = write_runner(
        tmp_path,
        {"parent": PARENT, "bad": FAIL_AFTER.format(wait_for=["parent.pid"])},
    )
    assert run_simulation(runner) == 1
    assert_gone(read_pid(tmp_path / "parent.pid"))
    assert_gone(read_pid(tmp_path / "child.pid"))


@pytest.mark.skipif(os.name == "nt", reason="terminate cannot be ignored on Windows")
def test_killed_after_grace_period(tmp_path):
    runner = write_runner(
        tmp_path,
        {"stubborn": STUBBORN, "bad": FAIL_AFTER.format(wait_for=["stubborn.pid"])},
    )
    assert run_simulation(runner, grace=0.5) == 1
    assert_gone(read_pid(tmp_path / "stubborn.pid"))


def test_no_kill_on_error_lets_others_finish(tmp_path):
    slow_ok = "import time; time.sleep(1.5); open('finished', 'w').write('yes')"
    runner = write_runner(
        tmp_path, {"slow": slow_ok, "bad": FAIL_AFTER.format(wait_for=[])}
    )
    assert run_simulation(runner, kill_on_error=False) == 1
    assert (tmp_path / "finished").exists()


def test_no_log_files(tmp_path):
    runner = write_runner(tmp_path, {"a": OK})
    assert run_simulation(runner, log_files=False) == 0
    assert not (tmp_path / "a.log").exists()


def test_env_and_logging_path(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    runner = write_runner(
        tmp_path,
        {"a": "import os; print(os.environ['RUNNER_TEST_VALUE'])"},
        logging_path=str(logs),
    )
    config = json.loads(Path(runner).read_text())
    config["federates"][0]["env"] = {"RUNNER_TEST_VALUE": "hello"}
    Path(runner).write_text(json.dumps(config))
    assert run_simulation(runner) == 0
    assert (logs / "a.log").read_text().strip() == "hello"


def test_duplicate_names_start_nothing(tmp_path):
    runner = write_runner(tmp_path, {"a": "open('started', 'w').write('yes')"})
    config = json.loads(Path(runner).read_text())
    config["federates"] *= 2
    Path(runner).write_text(json.dumps(config))
    with pytest.raises(click.ClickException):
        run_simulation(runner)
    assert not (tmp_path / "started").exists()


def test_cli_missing_runner_fails(tmp_path):
    result = CliRunner().invoke(cli, ["run", "--runner", str(tmp_path / "nope.json")])
    assert result.exit_code != 0


def test_cli_exit_status_on_failure(tmp_path):
    bad = write_runner(tmp_path, {"bad": FAIL_AFTER.format(wait_for=[])})
    assert CliRunner().invoke(cli, ["run", "--runner", bad, "--silent"]).exit_code == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals and process groups")
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_to_runner_stops_federates_in_same_group(tmp_path, sig):
    runner = write_runner(tmp_path, {"parent": PARENT})
    process = subprocess.Popen(
        [sys.executable, "-m", "oedisi.tools.cli_tools", "run", "--runner", runner],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for(tmp_path / "parent.pid")
        parent = read_pid(tmp_path / "parent.pid")
        child = read_pid(tmp_path / "child.pid")
        for pid in (parent, child):
            assert os.getpgid(pid) == os.getpgid(process.pid)
            assert os.getsid(pid) == os.getsid(process.pid)
        process.send_signal(sig)
        out, _ = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode == INTERRUPT_EXIT_CODE
    assert "exited with return code" not in out
    assert_gone(parent)
    assert_gone(child)
