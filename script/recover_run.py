#!/usr/bin/env python3
"""Recuperação explícita de um run/feature interrompido (SIGKILL, OOM, queda da VM).

Uso: `python3 script/recover_run.py <raiz> --run <id> --feature <ID> [--apply]`. Sem `--apply` é só dry-run: lista o que
faria e não altera eventos nem disco. Nunca roda sozinho no startup.

Com `--apply`, sob o `run.lock` (recusa se houver holder vivo):
1. remove a worktree órfã da tentativa em `running` (`git worktree remove --force`, depois `git worktree prune`); a
   branch `harness/*` é preservada como evidência;
2. grava `stage_failed` com `reason="interrupted"` via `pipeline.finish_stage`;
3. grava `run_recovered` com stage, tentativa e o que foi limpo;
4. por último, remove o `rerun.lock` legado órfão (PID morto); o `run.lock` nunca é apagado.

A ordem é idempotente mesmo se este comando cair no meio: cada passo olha o estado em disco. O evento não se perde:
se a queda ocorre depois do `stage_failed/interrupted` e antes do `run_recovered`, a próxima execução vê a stage atual
interrompida sem `run_recovered` posterior (pendência; um `stage_started` seguinte, de rerun, a encerra) e grava só o
evento, com `cleaned` descritivo. Como o evento sai antes do unlink do lock legado, uma queda entre os dois deixa o
lock; a próxima execução o remove e grava o evento de novo (duplicidade aceita, nunca perda).

Marcar como falha uma stage que talvez tenha terminado sem registrar é aceitável: o rerun refaz, e o dry-run mostra
antes. A stage `plan` não tem worktree durante a geração (só `staging/<n>`, preservado como evidência); a publicação
do plano tem worktree e é tratada como qualquer outra.

Saídas: 0 ok (inclusive "nada a fazer"); 1 recusado ou falhou; 2 uso.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from script.attempt_manifest import ManifestError, run_dir
from script.events import Event, EventError, append_event, read_events
from script.pipeline import STAGES, TransitionError, finish_stage, replay
from script.run_lock import (
    LEGACY_LOCK_FILE,
    LockBusy,
    hold_run_lock,
    legacy_lock_state,
    probe_run_lock,
)
from script.worktree import WorktreeError, git, remove_attempt_worktree

INTERRUPTED: Final[str] = "interrupted"
EXIT_OK: Final[int] = 0
EXIT_REFUSED: Final[int] = 1
EXIT_USAGE: Final[int] = 2


class RecoverError(RuntimeError):
    pass


@dataclass
class Plan:
    """O que a recuperação faria (dry-run) ou fez (apply)."""

    stage: str | None
    attempt: int | None
    worktree: Path | None
    fail_stage: bool
    legacy_lock: bool
    event_pending: bool = False
    actions: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.actions


def _running_stage(state: dict[str, object]) -> str | None:
    stages = state["stages"]
    assert isinstance(stages, dict)
    for stage in STAGES:
        entry = stages[stage]
        if isinstance(entry, dict) and entry.get("status") == "running":
            return stage
    return None


def _last_attempt(events: list[Event], run_id: str, feature_id: str, stage: str) -> int | None:
    for event in reversed(events):
        if (
            event.get("event") == "stage_started" and event.get("run_id") == run_id
            and event.get("feature_id") == feature_id and event.get("stage") == stage
        ):
            attempt = event.get("attempt")
            return attempt if type(attempt) is int and attempt >= 1 else None
    return None


def _event_pending(events: list[Event], run_id: str, feature_id: str, stage: str) -> bool:
    """True se o último resultado da stage é `stage_failed/interrupted` sem `run_recovered` depois dele."""
    for event in reversed(events):
        if event.get("run_id") != run_id or event.get("feature_id") != feature_id:
            continue
        kind = event.get("event")
        if kind == "run_recovered":
            return False
        if event.get("stage") != stage:
            continue
        if kind == "stage_failed":
            return event.get("reason") == INTERRUPTED
        if kind in {"stage_started", "stage_passed", "stage_skipped", "needs_input"}:
            return False
    return False


def worktree_dir(root: Path, run_id: str, feature_id: str, stage: str, attempt: int) -> Path:
    return root.parent / ".harness-worktrees" / root.name / run_id / feature_id / stage / str(attempt)


def build_plan(root: Path, run_id: str, feature_id: str) -> Plan:
    base = run_dir(root, run_id, feature_id)  # valida run/feature (path traversal)
    events_path = base / "events.jsonl"
    if not events_path.is_file():
        raise RecoverError("execução inexistente")
    events = read_events(events_path)
    state = replay(run_id, feature_id, events)
    running = _running_stage(state)
    stage = running
    pending = False
    attempt: int | None = None
    if stage is None:
        # Stage já marcada como interrompida por uma recuperação anterior que caiu no meio.
        current = state["current_stage"]
        stages = state["stages"]
        assert isinstance(stages, dict)
        if isinstance(current, str):
            entry = stages[current]
            if isinstance(entry, dict) and entry.get("status") == "failed" and entry.get("reason") == INTERRUPTED:
                stage = current
                pending = _event_pending(events, run_id, feature_id, current)
    if stage is not None:
        attempt = _last_attempt(events, run_id, feature_id, stage)
    worktree = worktree_dir(root, run_id, feature_id, stage, attempt) if stage and attempt else None
    actions: list[str] = []
    has_worktree = worktree is not None and (worktree.exists() or worktree.is_symlink())
    if has_worktree and worktree is not None:
        actions.append(f"remover worktree órfã {worktree} (a branch harness/* é preservada)")
        actions.append("git worktree prune")
    fail = running is not None
    if fail:
        actions.append(f"gravar stage_failed (reason={INTERRUPTED}) para a stage {running} tentativa {attempt}")
    legacy, alive = legacy_lock_state(base)
    if legacy is not None and not alive:
        actions.append(f"remover {LEGACY_LOCK_FILE} legado órfão (pid {legacy.pid} morto)")
    if actions or pending:
        actions.append("gravar evento run_recovered")
    return Plan(
        stage=stage, attempt=attempt, worktree=worktree if has_worktree else None, fail_stage=fail,
        legacy_lock=legacy is not None and not alive, event_pending=pending, actions=actions,
    )


def _remove_worktree(root: Path, worktree: Path) -> str:
    try:
        remove_attempt_worktree(root, worktree, force=True, delete_branch=False)
    except WorktreeError as exc:
        # Diretório parcial (queda no meio do `git worktree add`): sem `.git` não é worktree; limpa se for seguro.
        harness_root = (root.parent / ".harness-worktrees" / root.name).resolve()
        target = worktree.resolve()
        if harness_root in target.parents and not (target / ".git").exists():
            shutil.rmtree(target)
            return f"diretório parcial removido: {worktree}"
        raise RecoverError(f"não foi possível remover a worktree {worktree}: {exc}") from exc
    return f"worktree removida: {worktree}"


def apply_plan(root: Path, run_id: str, feature_id: str, plan: Plan) -> list[str]:
    """Executa o plano sob o lock. Ordem: worktree, prune, stage_failed, evento, unlink do lock legado (último)."""
    base = run_dir(root, run_id, feature_id)
    events_path = base / "events.jsonl"
    cleaned: list[str] = []
    if plan.worktree is not None:
        cleaned.append(_remove_worktree(root, plan.worktree))
        try:
            git(root, "worktree", "prune")
        except WorktreeError as exc:
            raise RecoverError(f"git worktree prune falhou: {exc}") from exc
        cleaned.append("git worktree prune")
    if plan.fail_stage and plan.stage is not None:
        try:
            finish_stage(events_path, run_id, feature_id, plan.stage, passed=False, reason=INTERRUPTED,
                         executor=None, attempt=plan.attempt)
        except TransitionError as exc:
            raise RecoverError(str(exc)) from exc
        cleaned.append(f"stage {plan.stage} marcada como failed/{INTERRUPTED}")
    if plan.legacy_lock:
        cleaned.append(f"{LEGACY_LOCK_FILE} legado removido")  # o unlink vem depois do evento
    if plan.event_pending and not cleaned:
        cleaned.append("evento run_recovered de recuperação interrompida")
    if cleaned:
        event: Event = {
            "event": "run_recovered",
            "run_id": run_id,
            "feature_id": feature_id,
            "stage": plan.stage or _fallback_stage(events_path, run_id, feature_id),
            "reason": INTERRUPTED,
            "cleaned": list(cleaned),
        }
        if plan.attempt is not None:
            event["attempt"] = plan.attempt
        append_event(events_path, event)
    if plan.legacy_lock:
        (base / LEGACY_LOCK_FILE).unlink(missing_ok=True)
    return cleaned


def _fallback_stage(events_path: Path, run_id: str, feature_id: str) -> str:
    current = replay(run_id, feature_id, read_events(events_path))["current_stage"]
    return current if isinstance(current, str) else STAGES[-1]


def recover(root: Path, run_id: str, feature_id: str, *, apply: bool) -> tuple[Plan, list[str]]:
    root = root.resolve()
    base = run_dir(root, run_id, feature_id)
    if not apply:
        holder = probe_run_lock(base)
        if holder is not None:
            raise RecoverError(f"{LockBusy(holder)}; nada a recuperar enquanto estiver vivo")
        return build_plan(root, run_id, feature_id), []
    if not (base / "events.jsonl").is_file():
        raise RecoverError("execução inexistente")
    try:
        with hold_run_lock(base, "recover_run"):
            plan = build_plan(root, run_id, feature_id)  # relido sob o lock
            return plan, apply_plan(root, run_id, feature_id, plan)
    except LockBusy as exc:
        raise RecoverError(f"{exc}; recuperação recusada") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recupera um run/feature interrompido (dry-run por padrão).")
    parser.add_argument("project_root", type=Path)
    parser.add_argument("--run", required=True, dest="run_id")
    parser.add_argument("--feature", required=True, dest="feature_id")
    parser.add_argument("--apply", action="store_true", help="executa a recuperação (sem isso, só mostra)")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        plan, cleaned = recover(args.project_root, args.run_id, args.feature_id, apply=args.apply)
    except (RecoverError, ManifestError, EventError, TransitionError, WorktreeError, OSError,
            subprocess.SubprocessError) as exc:
        print(f"recover_run: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if plan.empty and not cleaned:
        print("recover_run: nada a recuperar")
        return EXIT_OK
    if args.apply:
        for item in cleaned:
            print(f"feito: {item}")
        return EXIT_OK
    print("dry-run (nada foi alterado); use --apply para executar:")
    for item in plan.actions:
        print(f"- {item}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
