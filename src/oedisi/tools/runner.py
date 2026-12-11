"""Run the federates described by a HELICS runner JSON and stop them reliably.

Federates are started as plain child processes: they stay in the process group and
session of the caller, and are only ever signalled individually.
"""

from __future__ import annotations

import collections
import json
import os
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import IO

import click
import psutil

POLL_INTERVAL = 0.2
"Seconds between checks for exited federates"
GRACE_PERIOD = 5.0
"Seconds between asking processes to terminate and killing them"
INTERRUPT_EXIT_CODE = 130

_COLORS = {"info": "green", "warn": "yellow", "error": "red"}


def _echo(level: str, msg: str) -> None:
    click.echo(click.style(f"[{level}] {msg}", fg=_COLORS[level]))


def _quietly(action) -> None:
    """Call ``action``, ignoring a process that is already gone or out of reach."""
    try:
        action()
    except (psutil.Error, OSError):
        pass


@contextmanager
def stop_signals_raise() -> Iterator[None]:
    """Make SIGTERM, SIGHUP and SIGBREAK raise KeyboardInterrupt like Ctrl-C does.

    Does nothing when not called from the main thread.
    """

    def handler(signum, frame):
        raise KeyboardInterrupt

    previous = {}
    try:
        for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is not None:
                previous[sig] = signal.signal(sig, handler)
    except ValueError:
        pass
    try:
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, signal.SIG_DFL if old is None else old)


@dataclass
class RunningFederate:
    """A federate process started by a Simulation."""

    name: str
    process: psutil.Popen
    log_path: str
    log_file: IO | None


class Simulation:
    """The federate processes of one runner JSON: ``start``, ``wait``, ``stop``.

    Creating a Simulation reads and checks the runner JSON without starting anything.
    """

    def __init__(self, path: str, silent: bool = False):
        self.silent = silent
        self.federates: list[RunningFederate] = []
        self._reported: set[str] = set()

        path = os.path.abspath(path)
        if not os.path.isfile(path):
            raise click.ClickException(f"Unable to find runner file: {path}")
        with open(path) as f:
            config = json.load(f)
        self._base = os.path.dirname(path)
        self._logging_path = config.get("logging_path", self._base)
        self._config: list[dict] = list(config["federates"])
        self.info(f"Running federation: {config.get('name', '')}")

        if config.get("broker", False) is not False:
            exec_ = f"helics_broker -f{len(self._config)}"
            self.info(f"Adding auto broker (i.e. `{exec_}`) to subprocesses.")
            self._config.append({"directory": ".", "exec": exec_, "name": "broker"})

        counts = collections.Counter(fed["name"] for fed in self._config)
        repeated = [f'"{name}"' for name, count in counts.items() if count > 1]
        if repeated:
            raise click.ClickException(
                "Repeated names found in runner federates: " + ", ".join(repeated)
            )

    def info(self, msg: str) -> None:
        """Print a progress message unless silent."""
        if not self.silent:
            _echo("info", msg)

    def start(self, log_files: bool = True) -> None:
        """Start every federate, in the caller's process group and session."""
        for fed in self._config:
            name = fed["name"]
            args = shlex.split(fed["exec"])
            command = shutil.which(args[0]) if args else None
            if command is None:
                raise click.ClickException(
                    f"The exec string of federate {name} is not a recognized "
                    f"command: {fed['exec']}"
                )
            self.info(f"Running federate {name} as a background process")
            directory = os.path.expanduser(os.path.join(self._base, fed["directory"]))
            log_path = os.path.abspath(os.path.join(self._logging_path, f"{name}.log"))
            log_file = open(log_path, "w") if log_files else None
            try:
                process = psutil.Popen(
                    [command, *args[1:]],
                    cwd=os.path.abspath(directory),
                    stdout=log_file,
                    stderr=log_file,
                    env={**os.environ, **fed.get("env", {})},
                )
            except OSError as e:
                if log_file is not None:
                    log_file.close()
                raise click.ClickException(f"Could not start federate {name}: {e}")
            self.federates.append(RunningFederate(name, process, log_path, log_file))

    def running(self) -> list[RunningFederate]:
        """Federates that have not exited."""
        return [f for f in self.federates if f.process.poll() is None]

    def _report_new_failures(self) -> bool:
        new = [
            f
            for f in self.federates
            if f.process.poll() not in (None, 0) and f.name not in self._reported
        ]
        if not new:
            return False
        # Federates share our process group, so a Ctrl-C reaches them when it reaches
        # us. Give a pending interrupt the chance to win over reporting a failure.
        time.sleep(0.1)
        for f in new:
            self._reported.add(f.name)
            code = f.process.returncode
            _echo("error", f"Process {f.name} exited with return code {code}")
            if f.log_file is not None:
                with open(f.log_path, errors="replace") as log:
                    _echo("warn", f"Last 10 lines of {f.name}.log:")
                    click.echo("...")
                    for line in log.readlines()[-10:]:
                        click.echo(line, nl=False)
                    click.echo("...")
        return True

    def wait(self, kill_on_error: bool = True) -> bool:
        """Wait for the federates to exit, reporting failures as they happen.

        Returns True if every federate exited successfully. With ``kill_on_error``,
        returns as soon as one fails; the caller is expected to call ``stop``.
        """
        while True:
            done = not self.running()
            if self._report_new_failures() and kill_on_error and not done:
                _echo("error", "Killing other processes")
                break
            if done:
                break
            time.sleep(POLL_INTERVAL)
        return not self._reported

    def stop(self, grace: float = GRACE_PERIOD) -> None:
        """Terminate running federates and their descendants, then kill stragglers."""
        processes: list[psutil.Process] = []
        for f in self.running():
            processes.append(f.process)
            try:
                processes.extend(f.process.children(recursive=True))
            except psutil.Error:
                pass
        try:
            for p in processes:
                _quietly(p.terminate)
            _, processes = psutil.wait_procs(processes, timeout=grace)
        except KeyboardInterrupt:
            pass  # a second interrupt skips the grace period
        for p in processes:
            _quietly(p.kill)
        for f in self.federates:
            try:
                f.process.wait(timeout=GRACE_PERIOD)
            except (psutil.Error, OSError, subprocess.TimeoutExpired):
                pass
            if f.log_file is not None:
                f.log_file.close()


@contextmanager
def background_simulation(
    path: str, silent: bool = False, log_files: bool = True, grace: float = GRACE_PERIOD
) -> Iterator[Simulation]:
    """Start a simulation and guarantee its processes are stopped on exit."""
    simulation = Simulation(path, silent)
    with stop_signals_raise():
        try:
            simulation.start(log_files)
            yield simulation
        finally:
            simulation.stop(grace)


def run_simulation(
    path: str,
    silent: bool = False,
    log_files: bool = True,
    kill_on_error: bool = True,
    grace: float = GRACE_PERIOD,
) -> int:
    """Run the runner JSON at ``path`` to completion and return an exit status."""
    try:
        with background_simulation(path, silent, log_files, grace) as simulation:
            simulation.info(f"Waiting for {len(simulation.federates)} processes ...")
            succeeded = simulation.wait(kill_on_error)
    except KeyboardInterrupt:
        _echo("warn", "User interrupted processes. Terminating safely ...")
        return INTERRUPT_EXIT_CODE
    if succeeded:
        simulation.info("Done.")
    return 0 if succeeded else 1
