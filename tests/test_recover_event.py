"""O evento run_recovered não se perde se o processo cai entre as ações e a gravação (Git temporário, sem rede)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import script.recover_run as recover_run
from script.attempt_manifest import rerun_stage
from script.events import Event, append_event
from script.pipeline import finish_stage, start_stage
from script.recover_run import recover
from test_rerun import FEATURE, RUN, events, first_run, pass_gate, project  # noqa: F401  (fixture reutilizada)


def base_dir(repo: Path) -> Path:
    return repo / ".harness" / "runs" / RUN / FEATURE


def worktree2(repo: Path) -> Path:
    return repo.parent / ".harness-worktrees" / repo.name / RUN / FEATURE / "plan" / "2"


class Crash(RuntimeError):
    pass


def recovered(repo: Path) -> list[dict[str, object]]:
    return [e for e in events(repo) if e["event"] == "run_recovered"]


def break_recovered_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simula a queda do processo exatamente na gravação do run_recovered."""

    def failing(path: Path, event: Event) -> None:
        if event.get("event") == "run_recovered":
            raise Crash("queda simulada")
        append_event(path, event)

    monkeypatch.setattr(recover_run, "append_event", failing)


def interrupted_stage(repo: Path) -> None:
    """Estado de uma recuperação que gravou stage_failed/interrupted e caiu antes do evento."""
    assert first_run(repo) is False
    start_stage(base_dir(repo) / "events.jsonl", RUN, FEATURE, "plan", executor="fake", attempt=2)
    worktree2(repo).mkdir(parents=True)
    (worktree2(repo) / "lixo.txt").write_text("x", encoding="utf-8")


def test_crash_before_event_after_stage_failed_is_recorded_next_run(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted_stage(project)
    with monkeypatch.context() as patch:
        break_recovered_event(patch)
        with pytest.raises(Crash):
            recover(project, RUN, FEATURE, apply=True)
    assert recovered(project) == []
    assert not worktree2(project).exists()

    plan, cleaned = recover(project, RUN, FEATURE, apply=True)
    assert cleaned and all(item for item in cleaned)
    assert len(recovered(project)) == 1
    assert sum(1 for e in events(project) if e["event"] == "stage_failed" and e["attempt"] == 2) == 1
    cleaned_field = recovered(project)[0]["cleaned"]
    assert isinstance(cleaned_field, list) and cleaned_field and all(isinstance(c, str) and c for c in cleaned_field)


def test_crash_before_event_with_legacy_lock_keeps_lock_then_records_once(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert first_run(project) is False
    lock = base_dir(project) / "rerun.lock"
    lock.write_text("2147483646\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        break_recovered_event(patch)
        with pytest.raises(Crash):
            recover(project, RUN, FEATURE, apply=True)
    assert lock.exists()  # o unlink é o último passo: a queda não perde o evento
    assert recovered(project) == []

    assert recover(project, RUN, FEATURE, apply=True)[1]
    assert not lock.exists()
    assert len(recovered(project)) == 1
    assert recover(project, RUN, FEATURE, apply=True)[1] == []
    assert len(recovered(project)) == 1


def test_dry_run_shows_pending_event_without_changing_anything(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted_stage(project)
    with monkeypatch.context() as patch:
        break_recovered_event(patch)
        with pytest.raises(Crash):
            recover(project, RUN, FEATURE, apply=True)
    before = (base_dir(project) / "events.jsonl").read_bytes()
    plan, cleaned = recover(project, RUN, FEATURE, apply=False)
    assert cleaned == [] and not plan.empty
    assert any("run_recovered" in action for action in plan.actions)
    assert (base_dir(project) / "events.jsonl").read_bytes() == before


def test_complete_recovery_is_idempotent(project: Path) -> None:
    interrupted_stage(project)
    assert recover(project, RUN, FEATURE, apply=True)[1]
    after = (base_dir(project) / "events.jsonl").read_bytes()
    plan, cleaned = recover(project, RUN, FEATURE, apply=True)
    assert plan.empty and cleaned == []
    assert recover(project, RUN, FEATURE, apply=False)[0].empty
    assert (base_dir(project) / "events.jsonl").read_bytes() == after
    assert len(recovered(project)) == 1


def test_later_rerun_does_not_resurrect_pending_event(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted_stage(project)
    with monkeypatch.context() as patch:
        break_recovered_event(patch)
        with pytest.raises(Crash):
            recover(project, RUN, FEATURE, apply=True)
    # A pendência é resolvida por um stage_started seguinte (rerun) sem ninguém gravar o evento.
    pass_gate(project)
    assert rerun_stage(project, RUN, FEATURE, "plan")["passed"] is True
    count = len(events(project))
    plan, cleaned = recover(project, RUN, FEATURE, apply=True)
    assert plan.empty and cleaned == []
    assert len(events(project)) == count and recovered(project) == []


def test_later_ordinary_failure_is_not_pending(project: Path) -> None:
    interrupted_stage(project)
    recover(project, RUN, FEATURE, apply=True)
    path = base_dir(project) / "events.jsonl"
    start_stage(path, RUN, FEATURE, "plan", executor="fake", attempt=3)
    finish_stage(path, RUN, FEATURE, "plan", passed=False, reason="gate", attempt=3)
    count = len(events(project))
    assert recover(project, RUN, FEATURE, apply=True)[1] == []
    assert len(events(project)) == count
