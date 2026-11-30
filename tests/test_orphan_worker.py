"""Worker órfão: SIGKILL no pipeline não solta o run.lock enquanto a cadeia viver; timeout e sinais matam o grupo."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from script.attempt_manifest import rerun_eligibility
from script.recover_run import main as recover_main
from script.run_lock import LockBusy, hold_run_lock, probe_run_lock
from script.stage_runner import run_command
from tests.test_rerun import FEATURE, RUN, first_run, git, project  # noqa: F401  (fixture reutilizada)
from tests.test_run_lock import base_dir, snapshot, worktree2

DEADLINE = 10.0


def wait_until(condition: Callable[[], bool], what: str) -> None:
    limit = time.monotonic() + DEADLINE
    while not condition():
        assert time.monotonic() < limit, f"prazo estourado: {what}"
        time.sleep(0.02)


def running(pid: int) -> bool:
    """Vivo de verdade: zumbi (morto e ainda não colhido) não conta."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return stat.rpartition(")")[2].split()[0] not in {"Z", "X"}


class Pids:
    """Pids publicados em arquivo pelos processos de teste (`echo $$ > nome`), mortos no fim aconteça o que acontecer."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir()

    def path(self, name: str) -> Path:
        return self.folder / name

    def get(self, name: str) -> int:
        def ready() -> bool:
            return self.path(name).is_file() and self.path(name).read_text().strip().isdigit()

        wait_until(ready, f"pid de {name}")
        return int(self.path(name).read_text())

    def kill_all(self) -> None:
        for item in self.folder.iterdir():
            text = item.read_text().strip()
            if text.isdigit() and running(int(text)):
                os.kill(int(text), signal.SIGKILL)


@pytest.fixture()
def pids(tmp_path: Path) -> Iterator[Pids]:
    registry = Pids(tmp_path / "pids")
    try:
        yield registry
    finally:
        registry.kill_all()


def sleeper(pids: Pids, name: str) -> str:
    """Trecho de shell: vira um `sleep` longo e publica o próprio pid."""
    return f"sh -c 'echo $$ > {pids.path(name)}; exec sleep 60'"


PIPELINE = """
import sys
from pathlib import Path
sys.path.insert(0, {root!r})
from script.pipeline import start_stage
from script.run_lock import hold_run_lock
from script.stage_runner import run_command
from script.worktree import create_attempt_worktree
repo = Path({repo!r})
base = repo / ".harness" / "runs" / {run!r} / {feature!r}
with hold_run_lock(base, "rerun"):
    start_stage(base / "events.jsonl", {run!r}, {feature!r}, "plan", executor="fake", attempt=2)
    worktree = create_attempt_worktree(repo, {run!r}, {feature!r}, "plan", 2)
    run_command({command!r}, cwd=repo, timeout_s=60)
"""


def sigkill(child: subprocess.Popen[str]) -> None:
    child.send_signal(signal.SIGKILL)
    child.wait(timeout=DEADLINE)


def start_pipeline(repo: Path, command: list[str]) -> subprocess.Popen[str]:
    code = PIPELINE.format(root=str(ROOT), repo=str(repo), run=RUN, feature=FEATURE, command=command)
    return subprocess.Popen([sys.executable, "-c", code], text=True, start_new_session=True)


def assert_orphan_blocks(repo: Path, orphan: int, capsys: pytest.CaptureFixture[str]) -> None:
    base = base_dir(repo)
    before = snapshot(repo)
    holder = probe_run_lock(base)
    assert holder is not None, "lock solto com worker vivo"
    assert holder.orphaned and orphan in holder.orphan_pids
    capsys.readouterr()
    assert recover_main([str(repo), "--run", RUN, "--feature", FEATURE, "--apply"]) != 0
    captured = capsys.readouterr()
    message = captured.out + captured.err
    assert "em andamento" in message and "morreu" in message and "órfão" in message and str(orphan) in message
    check = rerun_eligibility(repo, RUN, FEATURE, "plan")
    assert not check.eligible and "órfão" in check.reason
    with pytest.raises(LockBusy, match="órfão"):
        with hold_run_lock(base, "rerun"):
            pass
    assert snapshot(repo) == before and worktree2(repo).is_dir()
    assert running(orphan)  # nunca morto automaticamente


def assert_recovers(repo: Path) -> None:
    wait_until(lambda: probe_run_lock(base_dir(repo)) is None, "lock solto depois de matar o órfão")
    assert recover_main([str(repo), "--run", RUN, "--feature", FEATURE, "--apply"]) == 0
    assert not worktree2(repo).exists()


def test_sigkill_with_live_worker_blocks_recover_until_worker_dies(
    project: Path, pids: Pids, capsys: pytest.CaptureFixture[str]  # noqa: F811
) -> None:
    assert first_run(project) is False
    child = start_pipeline(project, ["sh", "-c", f"echo $$ > {pids.path('worker')}; exec sleep 60"])
    try:
        worker = pids.get("worker")
    finally:
        sigkill(child)
    assert running(worker)
    assert_orphan_blocks(project, worker, capsys)
    os.kill(worker, signal.SIGKILL)
    assert_recovers(project)


def test_lock_survives_through_dispatch_and_cli_agent(
    project: Path, pids: Pids, capsys: pytest.CaptureFixture[str]  # noqa: F811
) -> None:
    """Morrem o pipeline, o dispatch e o cli_agent; só o CLI fica vivo e ele ainda segura o lock."""
    assert first_run(project) is False
    (project / "fake_worker.py").write_text(
        "import os, time\nfrom pathlib import Path\n"
        f"Path({str(pids.path('cli'))!r}).write_text(str(os.getpid()))\n"
        f"Path({str(pids.path('parent'))!r}).write_text(str(os.getppid()))\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    git(project, "commit", "-qam", "slow worker")  # a criação da worktree exige raiz limpa
    dispatch = [
        sys.executable, str(ROOT / "script" / "dispatch.py"), str(project), "--role", "planner", "--mode", "write",
        "--request", str(project / "request.md"), "--cwd", str(project),
    ]
    child = start_pipeline(project, ["sh", "-c", f"echo $$ > {pids.path('dispatch')}; exec \"$@\"", "sh", *dispatch])
    try:
        cli, parent, top = pids.get("cli"), pids.get("parent"), pids.get("dispatch")
    finally:
        sigkill(child)
    for pid in (top, parent):
        os.kill(pid, signal.SIGKILL)
    wait_until(lambda: not running(top) and not running(parent), "elos intermediários mortos")
    assert running(cli)
    assert_orphan_blocks(project, cli, capsys)
    os.kill(cli, signal.SIGKILL)
    assert_recovers(project)


@pytest.mark.parametrize("detached", [False, True], ids=["grupo", "setsid-segurando-pipe"])
def test_timeout_kills_grandchildren_and_keeps_partial_output(tmp_path: Path, pids: Pids, detached: bool) -> None:
    escaped = f"setsid {sleeper(pids, 'escaped')} & " if detached else ""
    script = f"echo parcial; echo erro >&2; {escaped}{sleeper(pids, 'grandchild')} & wait"
    started = time.monotonic()
    result = run_command(["sh", "-c", script], cwd=tmp_path, timeout_s=1)
    assert time.monotonic() - started < DEADLINE  # neto com o pipe aberto não trava a coleta
    assert (result.exit_code, result.failure_type) == (124, "timeout")
    assert "parcial" in result.output and "erro" in result.output
    grandchild = pids.get("grandchild")
    wait_until(lambda: not running(grandchild), "neto morto no timeout")


def test_failed_command_does_not_leave_group_behind(tmp_path: Path, pids: Pids) -> None:
    """Ex.: o timeout interno do cli_agent mata só o CLI e sai com erro; os netos não podem sobrar."""
    script = f"{sleeper(pids, 'left')} >/dev/null 2>&1 & while [ ! -s {pids.path('left')} ]; do sleep 0.02; done; exit 4"
    assert run_command(["sh", "-c", script], cwd=tmp_path, timeout_s=10).exit_code == 4
    left = pids.get("left")
    wait_until(lambda: not running(left), "sobra do grupo morta")


INTERRUPTED = """
import sys
from pathlib import Path
sys.path.insert(0, {root!r})
from script import {module} as module
def stage(*args, **kwargs):
    from script.stage_runner import run_command
    run_command(["sh", "-c", {script!r}], cwd=Path({cwd!r}), timeout_s=60)
{patch}
raise SystemExit(module.main({argv!r}))
"""


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
@pytest.mark.parametrize("module", ["run_feature", "stage_runner"])
def test_signal_on_pipeline_kills_the_whole_group(tmp_path: Path, pids: Pids, module: str, signum: int) -> None:
    argv = ["--run", RUN, "--feature", FEATURE]
    patch = "module.FeatureRunner.__init__ = lambda *a, **k: None\nmodule.FeatureRunner.run = stage"
    if module == "stage_runner":
        argv = ["--run", RUN, "--feature", FEATURE, "--stage", "plan", "--role", "r", "--request", "x", "--gate", "g",
                "--allowed-path", "a"]
        patch = "module.run_configured_stage = stage"
    script = f"{sleeper(pids, 'grandchild')} & echo $$ > {pids.path('worker')}; wait"
    code = INTERRUPTED.format(
        root=str(ROOT), module=module, script=script, cwd=str(tmp_path), patch=patch, argv=[str(tmp_path), *argv]
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code], stderr=subprocess.DEVNULL, start_new_session=True, text=True
    )
    try:
        worker, grandchild = pids.get("worker"), pids.get("grandchild")
        child.send_signal(signum)
        assert child.wait(timeout=DEADLINE) != 0
    finally:
        sigkill(child)
    wait_until(lambda: not running(worker) and not running(grandchild), "grupo morto com o sinal")


SPAWN_WINDOW = """
import signal, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, {root!r})
from script.process_group import exit_on_signals, run_group
spawned = Path({pid_file!r})
original = subprocess.Popen._execute_child
def interrupted(*args, **kwargs):
    original(*args, **kwargs)
    while not (spawned.is_file() and spawned.read_text().strip()):
        time.sleep(0.02)
    signal.raise_signal({signum})
subprocess.Popen._execute_child = interrupted
with exit_on_signals():
    run_group(["sh", "-c", {script!r}], cwd=Path({cwd!r}), timeout_s=60)
"""


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_signal_between_fork_and_wait_does_not_lose_the_child(tmp_path: Path, pids: Pids, signum: int) -> None:
    code = SPAWN_WINDOW.format(
        root=str(ROOT), pid_file=str(pids.path("worker")), signum=int(signum), cwd=str(tmp_path),
        script=f"echo $$ > {pids.path('worker')}; exec sleep 60",
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=DEADLINE, start_new_session=True)
    assert result.returncode != 0
    worker = pids.get("worker")
    wait_until(lambda: not running(worker), "filho morto mesmo com sinal durante o Popen")


def test_daemon_left_by_worker_does_not_hold_the_lock_after_clean_end(tmp_path: Path, pids: Pids) -> None:
    base = tmp_path / "run"
    script = f"setsid {sleeper(pids, 'daemon')} >/dev/null 2>&1 </dev/null & true"
    with hold_run_lock(base, "teste"):
        assert run_command(["sh", "-c", script], cwd=tmp_path, timeout_s=10).exit_code == 0
        daemon = pids.get("daemon")
        assert any(
            os.path.exists(link) and os.path.samefile(link, base / "run.lock")
            for link in Path(f"/proc/{daemon}/fd").iterdir()
        ), "o daemon deveria ter herdado o descritor"
    assert running(daemon) and probe_run_lock(base) is None
    with pytest.raises(RuntimeError, match="^falha$"):  # também na saída por exceção
        with hold_run_lock(base, "teste"):
            raise RuntimeError("falha")
    assert probe_run_lock(base) is None


def test_thread_only_passes_its_own_lock(tmp_path: Path) -> None:
    """Dashboard: reruns em threads; o worker de uma não pode herdar (e prender) o lock da outra."""
    outputs: list[str] = []
    show = ["sh", "-c", "readlink /proc/$$/fd/* | grep run.lock || true"]

    def other() -> None:
        with hold_run_lock(tmp_path / "b", "teste"):
            outputs.append(run_command(show, cwd=tmp_path, timeout_s=10).output)

    with hold_run_lock(tmp_path / "a", "teste"):
        thread = threading.Thread(target=other)
        thread.start()
        thread.join()
        outputs.append(run_command(show, cwd=tmp_path, timeout_s=10).output)
    outputs.append(run_command(show, cwd=tmp_path, timeout_s=10).output)
    assert [line.split() for line in outputs] == [
        [str(tmp_path / "b" / "run.lock")], [str(tmp_path / "a" / "run.lock")], [],
    ]


def test_inherited_fd_is_not_trusted_when_it_is_another_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from script.run_lock import LOCK_FD_ENV, inherited_lock_fds

    with (tmp_path / "x").open("w") as handle:
        stat = os.fstat(handle.fileno())
        monkeypatch.setenv(LOCK_FD_ENV, f"{handle.fileno()}:{stat.st_dev}:{stat.st_ino}")
        assert inherited_lock_fds() == (handle.fileno(),)
        for bad in (f"{handle.fileno()}:{stat.st_dev}:{stat.st_ino + 1}", "99999:1:1", "-1:1:1", "lixo", "1:2", ""):
            monkeypatch.setenv(LOCK_FD_ENV, bad)
            assert inherited_lock_fds() == ()


DASHBOARD = """
import sys, threading
from pathlib import Path
sys.path.insert(0, {root!r})
from script import dashboard
from script.stage_runner import run_command
def rerun():
    run_command(["sh", "-c", {script!r}], cwd=Path({cwd!r}), timeout_s=60)
threading.Thread(target=lambda: dashboard._swallow(rerun), daemon=True).start()
raise SystemExit(dashboard.main([{cwd!r}, "--port", "0"]))
"""


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_dashboard_exit_kills_rerun_started_in_thread(tmp_path: Path, pids: Pids, signum: int) -> None:
    script = f"{sleeper(pids, 'grandchild')} & echo $$ > {pids.path('worker')}; wait"
    code = DASHBOARD.format(root=str(ROOT), script=script, cwd=str(tmp_path))
    child = subprocess.Popen(
        [sys.executable, "-uc", code], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, text=True
    )
    try:
        worker, grandchild = pids.get("worker"), pids.get("grandchild")
        assert child.stdout is not None and "dashboard:" in child.stdout.readline()
        child.send_signal(signum)
        child.wait(timeout=DEADLINE)
    finally:
        sigkill(child)
        if child.stdout is not None:
            child.stdout.close()
    wait_until(lambda: not running(worker) and not running(grandchild), "rerun morto com o dashboard")
