"""Lock único por run/feature (flock) e recuperação explícita após crash (SIGKILL real, Git temporário, sem rede)."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import script.attempt_manifest as attempt_manifest
from script.attempt_manifest import ManifestError, rerun_eligibility, rerun_stage
from script.dashboard import status_payload
from script.events import Event, Json, read_events
from script.metrics import summarize_events
from script.pipeline import finish_stage, replay, start_stage
from script.recover_run import RecoverError, main as recover_main, recover
from script.run_lock import LOCK_FILE, LockBusy, hold_run_lock, probe_run_lock
from script import stage_runner
from tests.test_rerun import FEATURE, RUN, events, first_run, git, pass_gate, project  # noqa: F401  (fixture reutilizada)

BRANCH2 = f"harness/{FEATURE}/{RUN}/plan/2"


def as_json(value: object) -> Json:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [as_json(item) for item in value]
    assert isinstance(value, dict)
    converted: dict[str, Json] = {}
    for key, item in value.items():
        assert isinstance(key, str)
        converted[key] = as_json(item)
    return converted


def as_events(rows: list[dict[str, object]]) -> list[Event]:
    return [{key: as_json(item) for key, item in row.items()} for row in rows]


def stage_state(state: Mapping[str, object], stage: str) -> dict[str, object]:
    stages = state["stages"]
    assert isinstance(stages, dict)
    entry = stages[stage]
    assert isinstance(entry, dict)
    return entry


def base_dir(repo: Path) -> Path:
    return repo / ".harness" / "runs" / RUN / FEATURE


def worktree2(repo: Path) -> Path:
    return repo.parent / ".harness-worktrees" / repo.name / RUN / FEATURE / "plan" / "2"


CRASH_SCRIPT = """
import sys, time
from pathlib import Path
sys.path.insert(0, {root!r})
from script.pipeline import start_stage
from script.run_lock import hold_run_lock
from script.worktree import create_attempt_worktree
repo = Path({repo!r})
base = repo / ".harness" / "runs" / {run!r} / {feature!r}
with hold_run_lock(base, "rerun"):
    start_stage(base / "events.jsonl", {run!r}, {feature!r}, "plan", executor="fake", attempt=2)
    create_attempt_worktree(repo, {run!r}, {feature!r}, "plan", 2)
    print("ready", flush=True)
    time.sleep(120)
"""


def crash_midway(repo: Path) -> None:
    """Subprocess toma o lock, grava stage_started, cria a worktree e leva SIGKILL."""
    code = CRASH_SCRIPT.format(root=str(ROOT), repo=str(repo), run=RUN, feature=FEATURE)
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "ready"
        assert probe_run_lock(base_dir(repo)) is not None  # enquanto vivo, o lock está ocupado
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def snapshot(repo: Path) -> tuple[bytes, list[str]]:
    wt_root = repo.parent / ".harness-worktrees"
    listing = sorted(str(p) for p in wt_root.rglob("*") if ".git" not in p.parts) if wt_root.exists() else []
    return (base_dir(repo) / "events.jsonl").read_bytes(), listing


def test_crash_real_sigkill_then_recover_then_rerun(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert first_run(project) is False
    crash_midway(project)
    base = base_dir(project)

    assert probe_run_lock(base) is None  # o kernel liberou o flock; o arquivo continua lá
    assert (base / LOCK_FILE).exists()
    state = replay(RUN, FEATURE, as_events(events(project)))
    assert stage_state(state, "plan")["status"] == "running"
    check = rerun_eligibility(project, RUN, FEATURE, "plan")
    assert not check.eligible and "recover_run.py" in check.reason
    assert worktree2(project).is_dir()

    # dry-run: não altera nada
    before = snapshot(project)
    assert recover_main([str(project), "--run", RUN, "--feature", FEATURE]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and "worktree órfã" in out and "stage_failed" in out
    assert snapshot(project) == before

    assert recover_main([str(project), "--run", RUN, "--feature", FEATURE, "--apply"]) == 0
    capsys.readouterr()
    state = replay(RUN, FEATURE, as_events(events(project)))
    plan = stage_state(state, "plan")
    assert plan["status"] == "failed" and plan["reason"] == "interrupted"
    assert not worktree2(project).exists()
    assert BRANCH2 in git(project, "branch", "--list", "harness/*")  # branch preservada como evidência
    assert "prunable" not in git(project, "worktree", "list", "--porcelain")
    recovered = [e for e in events(project) if e["event"] == "run_recovered"]
    assert len(recovered) == 1 and recovered[0]["stage"] == "plan" and recovered[0]["attempt"] == 2
    assert (base / LOCK_FILE).exists()  # nunca apagado

    # idempotente: segunda execução não faz nada nem duplica evento
    after = snapshot(project)
    assert recover_main([str(project), "--run", RUN, "--feature", FEATURE, "--apply"]) == 0
    assert "nada a recuperar" in capsys.readouterr().out
    assert snapshot(project) == after

    # replay, métricas e dashboard aceitam run_recovered
    summarize_events(as_events(events(project)), engine_rates={})
    runs = status_payload(project)["runs"]
    assert isinstance(runs, list)
    first = runs[0]
    assert isinstance(first, dict)
    rerun = first["rerun"]
    assert isinstance(rerun, dict)
    assert rerun["eligible"] is True

    check = rerun_eligibility(project, RUN, FEATURE, "plan")
    assert check.eligible, check.reason
    pass_gate(project)
    result = rerun_stage(project, RUN, FEATURE, "plan")
    assert result["passed"] is True and result["attempts"] == 3  # tentativa N+1


def test_recover_is_idempotent_when_it_crashed_after_failing_the_stage(project: Path) -> None:
    """Stage já failed/interrupted mas worktree órfã e lock legado sobrando."""
    assert first_run(project) is False
    crash_midway(project)
    events_path = base_dir(project) / "events.jsonl"
    finish_stage(events_path, RUN, FEATURE, "plan", passed=False, reason="interrupted", attempt=2)
    (base_dir(project) / "rerun.lock").write_text("2147483646\n", encoding="utf-8")
    assert worktree2(project).is_dir()
    plan, cleaned = recover(project, RUN, FEATURE, apply=True)
    assert cleaned and not worktree2(project).exists() and not (base_dir(project) / "rerun.lock").exists()
    assert sum(1 for e in events(project) if e["event"] == "stage_failed" and e["attempt"] == 2) == 1
    assert recover(project, RUN, FEATURE, apply=True)[1] == []
    assert len([e for e in events(project) if e["event"] == "run_recovered"]) == 1


def test_recover_cleans_partial_directory_without_git(project: Path) -> None:
    assert first_run(project) is False
    start_stage(base_dir(project) / "events.jsonl", RUN, FEATURE, "plan", executor="fake", attempt=2)
    (worktree2(project)).mkdir(parents=True)
    (worktree2(project) / "lixo.txt").write_text("x", encoding="utf-8")
    recover(project, RUN, FEATURE, apply=True)
    assert not worktree2(project).exists()
    assert rerun_eligibility(project, RUN, FEATURE, "plan").eligible


def test_live_holder_blocks_recover_without_events(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert first_run(project) is False
    start_stage(base_dir(project) / "events.jsonl", RUN, FEATURE, "plan", executor="fake", attempt=2)
    before = snapshot(project)
    with hold_run_lock(base_dir(project), "run_feature"):
        assert recover_main([str(project), "--run", RUN, "--feature", FEATURE, "--apply"]) == 1
        assert "em andamento" in capsys.readouterr().err
        with pytest.raises(RecoverError):
            recover(project, RUN, FEATURE, apply=False)
    assert snapshot(project) == before
    assert not [e for e in events(project) if e["event"] == "run_recovered"]


def test_recover_rejects_invalid_ids_and_missing_run(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert recover_main([str(project), "--run", "../x", "--feature", FEATURE, "--apply"]) == 1
    assert recover_main([str(project), "--run", "nada", "--feature", FEATURE]) == 1
    assert "inexistente" in capsys.readouterr().err
    assert not (project / ".harness" / "runs" / "nada").exists()


def test_concurrent_rerun_exactly_one_runs(project: Path, tmp_path: Path) -> None:
    assert first_run(project) is False
    sync = tmp_path / "sync"
    sync.mkdir()
    code = f"""
import sys, time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {str(ROOT)!r})
from script.attempt_manifest import ManifestError, rerun_stage
sync = Path({str(sync)!r})
me = sys.argv[1]
def runner(*a, **k):
    (sync / "in-runner").write_text(me)
    deadline = time.time() + 30
    while not (sync / "release").exists() and time.time() < deadline:
        time.sleep(0.05)
    return SimpleNamespace(passed=True)
(sync / ("ready-" + me)).write_text("")
while not (sync / "go").exists():
    time.sleep(0.01)
try:
    rerun_stage(Path({str(project)!r}), {RUN!r}, {FEATURE!r}, "plan", runner=runner)
    print("OK")
except ManifestError as exc:
    print("BUSY:" + str(exc))
"""
    kids = [subprocess.Popen([sys.executable, "-c", code, name], stdout=subprocess.PIPE, text=True) for name in "ab"]
    try:
        deadline = time.time() + 30
        while not all((sync / f"ready-{n}").exists() for n in "ab") and time.time() < deadline:
            time.sleep(0.02)
        (sync / "go").write_text("")
        while not (sync / "in-runner").exists() and time.time() < deadline:
            time.sleep(0.02)
        loser = next(k for k, n in zip(kids, "ab") if n != (sync / "in-runner").read_text())
        out_loser = loser.communicate(timeout=30)[0]
        (sync / "release").write_text("")
        outs = [out_loser, next(k for k in kids if k is not loser).communicate(timeout=30)[0]]
    finally:
        for kid in kids:
            if kid.poll() is None:
                kid.kill()
    assert out_loser.startswith("BUSY:") and "em andamento" in out_loser
    assert outs[1].strip() == "OK"


def test_run_feature_holding_lock_blocks_rerun(project: Path) -> None:
    assert first_run(project) is False
    calls: list[object] = []
    with hold_run_lock(base_dir(project), "run_feature"):
        assert "run_feature" in rerun_eligibility(project, RUN, FEATURE, "plan").reason
        with pytest.raises(ManifestError, match="em andamento"):
            rerun_stage(project, RUN, FEATURE, "plan", runner=lambda *a, **k: calls.append(1))
    assert calls == []


def test_holder_of_the_lock_does_not_refuse_itself(project: Path) -> None:
    assert first_run(project) is False
    with hold_run_lock(base_dir(project), "run_feature"):
        assert rerun_eligibility(project, RUN, FEATURE, "plan", lock_held=True).eligible


def test_toctou_state_change_under_lock_is_rechecked(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert first_run(project) is False
    assert rerun_eligibility(project, RUN, FEATURE, "plan").eligible  # checagem do dashboard passou
    real = hold_run_lock

    @contextlib.contextmanager
    def racing(base: Path, command: str) -> Iterator[object]:
        with real(base, command) as info:  # entre a checagem e a aquisição, uma aprovação entra
            path = base / "events.jsonl"
            start_stage(path, RUN, FEATURE, "plan", executor="fake", attempt=2)
            finish_stage(path, RUN, FEATURE, "plan", passed=True, executor="fake", attempt=2)
            yield info

    monkeypatch.setattr(attempt_manifest, "hold_run_lock", racing)
    calls: list[object] = []
    with pytest.raises(ManifestError, match="não é a atual"):
        rerun_stage(project, RUN, FEATURE, "plan", runner=lambda *a, **k: calls.append(1))
    assert calls == []


def test_legacy_rerun_lock_live_blocks_dead_is_orphan_removed_only_by_recover(project: Path) -> None:
    assert first_run(project) is False
    base = base_dir(project)
    legacy = base / "rerun.lock"
    legacy.write_text(f"{os.getpid()}\n", encoding="utf-8")
    assert "em andamento" in rerun_eligibility(project, RUN, FEATURE, "plan").reason
    assert probe_run_lock(base) is not None
    with pytest.raises(LockBusy):
        with hold_run_lock(base, "run_feature"):
            pass
    with pytest.raises(RecoverError):
        recover(project, RUN, FEATURE, apply=True)
    assert legacy.exists()

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    legacy.write_text(f"{dead.pid}\n", encoding="utf-8")
    assert probe_run_lock(base) is None
    reason = rerun_eligibility(project, RUN, FEATURE, "plan").reason
    assert "órfão" in reason and "recover_run.py" in reason
    with hold_run_lock(base, "run_feature"):  # run_feature não é bloqueado por órfão
        pass
    plan, cleaned = recover(project, RUN, FEATURE, apply=False)
    assert not plan.empty and legacy.exists() and cleaned == []
    recover(project, RUN, FEATURE, apply=True)
    assert not legacy.exists() and (base / LOCK_FILE).exists()
    assert rerun_eligibility(project, RUN, FEATURE, "plan").eligible
    assert recover(project, RUN, FEATURE, apply=True)[1] == []


def test_child_process_does_not_inherit_the_lock(project: Path) -> None:
    base = base_dir(project)
    base.mkdir(parents=True)
    with hold_run_lock(base, "run_feature"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert probe_run_lock(base) is None  # o filho sobrevivente não segura o lock
        with hold_run_lock(base, "rerun"):
            pass
    finally:
        child.kill()
        child.wait()


def test_lock_metadata_is_diagnostic_only(project: Path) -> None:
    base = base_dir(project)
    with hold_run_lock(base, "rerun") as info:
        data = json.loads((base / LOCK_FILE).read_text(encoding="utf-8"))
        assert set(data) == {"pid", "hostname", "boot_id", "started_at", "command"}
        assert data["pid"] == os.getpid() and data["command"] == "rerun" and info.pid == os.getpid()
        holder = probe_run_lock(base)
        assert holder is not None and holder.pid == os.getpid()
    assert probe_run_lock(base) is None and (base / LOCK_FILE).exists()


def test_invalid_ids_cannot_reach_the_lock(project: Path) -> None:
    with pytest.raises(ManifestError):
        rerun_stage(project, "../x", FEATURE, "plan")
    with pytest.raises(ManifestError):
        rerun_stage(project, RUN, "../E1-F01", "plan")


def test_standalone_stage_runner_holds_the_lock(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = [str(project), "--run", RUN, "--feature", FEATURE, "--stage", "plan", "--role", "planner",
            "--request", "request.md", "--gate", "lint", "--allowed-path", "out.txt"]
    seen: list[str | None] = []

    class Result:
        passed = True

    def fake(*_args: object, **_kwargs: object) -> Result:
        holder = probe_run_lock(base_dir(project))
        seen.append(holder.command if holder else None)
        with pytest.raises(RecoverError):
            recover(project, RUN, FEATURE, apply=True)
        return Result()

    monkeypatch.setattr(stage_runner, "run_configured_stage", fake)
    assert stage_runner.main(argv) == 0
    assert seen == ["stage_runner"]
    with hold_run_lock(base_dir(project), "rerun"):
        assert stage_runner.main(argv) == 2
    assert seen == ["stage_runner"]
    assert "em andamento" in capsys.readouterr().err


def test_momentary_probe_does_not_refuse_the_holder(project: Path) -> None:
    base = base_dir(project)
    with hold_run_lock(base, "rerun"):
        pass
    fd = os.open(base / LOCK_FILE, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH)
    timer = threading.Timer(0.06, lambda: fcntl.flock(fd, fcntl.LOCK_UN))
    timer.start()
    try:
        with hold_run_lock(base, "run_feature") as info:
            assert info.command == "run_feature"
    finally:
        timer.join()
        os.close(fd)
