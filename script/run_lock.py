#!/usr/bin/env python3
"""Lock único por run/feature (`.harness/runs/<run>/<feature>/run.lock`), baseado em `fcntl.flock`.

O kernel libera o `flock` quando o processo morre (SIGKILL, OOM, queda da VM), então não existe lock órfão. O arquivo
**nunca é apagado**: apagar abriria uma corrida de inode, com dois processos travando arquivos diferentes. O conteúdo
é só diagnóstico (pid, host, boot_id, início e comando), regravado depois de adquirir; nunca guarda argumentos,
variáveis de ambiente nem caminhos de segredo.

Limitação: `flock` só vale em sistema de arquivos local (não em NFS); `.harness/` é local por projeto.

O descritor vem de `os.open`, que o Python cria não herdável (PEP 446): um worker filho que sobreviva ao pai não
segura o lock. Quem segura o lock (`run_feature`, `rerun_stage`) não pode chamar `rerun_eligibility` sem
`lock_held=True`, senão o `probe` abriria outro descritor e recusaria o próprio processo.

Compatibilidade: o `rerun.lock` legado (criado com `O_EXCL`, só com o PID) bloqueia apenas se o PID gravado estiver
vivo; com PID morto é órfão, diagnosticado e removido somente por `script/recover_run.py --apply`.
"""

from __future__ import annotations

import fcntl
import json
import os
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

LOCK_FILE: Final[str] = "run.lock"
LEGACY_LOCK_FILE: Final[str] = "rerun.lock"
ACQUIRE_TRIES: Final[int] = 5
ACQUIRE_DELAY_SECONDS: Final[float] = 0.05
BOOT_ID_PATH: Final[Path] = Path("/proc/sys/kernel/random/boot_id")


@dataclass(frozen=True)
class LockInfo:
    """Metadados de diagnóstico do holder; qualquer campo pode faltar se o arquivo estiver incompleto."""

    pid: int | None = None
    hostname: str | None = None
    boot_id: str | None = None
    started_at: str | None = None
    command: str | None = None

    def describe(self) -> str:
        parts = [self.command or "processo desconhecido"]
        if self.pid is not None:
            parts.append(f"pid {self.pid}")
        if self.hostname:
            parts.append(f"em {self.hostname}")
        if self.started_at:
            parts.append(f"desde {self.started_at}")
        return " ".join(parts)


class LockBusy(RuntimeError):
    """O run/feature já está em uso por outro processo vivo."""

    def __init__(self, holder: LockInfo | None, *, legacy: bool = False) -> None:
        self.holder = holder
        self.legacy = legacy
        detail = holder.describe() if holder is not None else "holder desconhecido"
        super().__init__(f"execução já em andamento ({detail})")


def current_boot_id() -> str | None:
    try:
        text = BOOT_ID_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def _read_info(path: Path) -> LockInfo:
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return LockInfo()
    if not isinstance(data, dict):
        return LockInfo()
    pid = data.get("pid")

    def text(key: str) -> str | None:
        value = data.get(key)
        return value if isinstance(value, str) else None

    return LockInfo(
        pid=pid if type(pid) is int else None,
        hostname=text("hostname"),
        boot_id=text("boot_id"),
        started_at=text("started_at"),
        command=text("command"),
    )


def _own_info(command: str) -> LockInfo:
    return LockInfo(
        pid=os.getpid(),
        hostname=socket.gethostname(),
        boot_id=current_boot_id(),
        started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        command=command,
    )


def _write_info(fd: int, info: LockInfo) -> None:
    payload = json.dumps({
        "pid": info.pid, "hostname": info.hostname, "boot_id": info.boot_id,
        "started_at": info.started_at, "command": info.command,
    }, sort_keys=True) + "\n"
    os.ftruncate(fd, 0)
    os.pwrite(fd, payload.encode("utf-8"), 0)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_legacy_lock(base: Path) -> LockInfo | None:
    """`rerun.lock` legado (só o PID); None se o arquivo não existe."""
    path = base / LEGACY_LOCK_FILE
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError:
        return LockInfo(command="rerun (legado)")
    pid = int(raw) if raw.isdigit() else None
    return LockInfo(pid=pid, command="rerun (legado)")


def legacy_lock_alive(info: LockInfo) -> bool:
    """O legado não tem boot_id: vale só o PID vivo (um reboot com PID reaproveitado é raro e vira recusa segura)."""
    return info.pid is not None and pid_alive(info.pid)


def legacy_lock_state(base: Path) -> tuple[LockInfo | None, bool]:
    """(info do legado, vivo?). `(None, False)` quando não há arquivo legado."""
    info = read_legacy_lock(base)
    if info is None:
        return None, False
    return info, legacy_lock_alive(info)


def probe_run_lock(base: Path) -> LockInfo | None:
    """Holder vivo do run/feature, ou None. Tentativa não bloqueante: arquivo existente sem holder não bloqueia.

    Usa lock compartilhado e solta na hora, para não impedir quem estiver adquirindo o lock exclusivo por muito tempo.
    """
    lock_path = base / LOCK_FILE
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:  # sem arquivo (ou ilegível): ninguém segurou o lock
        fd = -1
    if fd >= 0:
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return _read_info(lock_path)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    legacy, alive = legacy_lock_state(base)
    return legacy if alive else None


@contextmanager
def hold_run_lock(base: Path, command: str) -> Iterator[LockInfo]:
    """Segura o lock exclusivo do run/feature até sair do bloco; levanta `LockBusy` se estiver ocupado."""
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / LOCK_FILE
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)  # nunca herdável; nunca apagado
    try:
        for remaining in range(ACQUIRE_TRIES - 1, -1, -1):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                # Um `probe` (dashboard) segura o lock compartilhado por instantes: não é execução concorrente.
                if not remaining:
                    raise LockBusy(_read_info(lock_path)) from exc
                time.sleep(ACQUIRE_DELAY_SECONDS)
        legacy, alive = legacy_lock_state(base)
        if legacy is not None and alive:
            raise LockBusy(legacy, legacy=True)
        info = _own_info(command)
        _write_info(fd, info)
        try:
            yield info
        finally:
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass
    finally:
        os.close(fd)  # fecha e libera o flock; o arquivo permanece
