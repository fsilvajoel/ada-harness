#!/usr/bin/env python3
"""Lock único por run/feature (`.harness/runs/<run>/<feature>/run.lock`), baseado em `fcntl.flock`.

O kernel libera o `flock` quando morre o último processo que tem o descritor (SIGKILL, OOM, queda da VM). O arquivo
**nunca é apagado**: apagar abriria uma corrida de inode, com dois processos travando arquivos diferentes. O conteúdo
é só diagnóstico (pid, host, boot_id, início e comando), regravado depois de adquirir; nunca guarda argumentos,
variáveis de ambiente nem caminhos de segredo.

Limitação: `flock` só vale em sistema de arquivos local (não em NFS); `.harness/` é local por projeto.

O descritor não é herdável por padrão (PEP 446), mas `process_group.run_group` o repassa de propósito ao worker, aos
gates e ao resto da cadeia (`pass_fds`; `dispatch` e `cli_agent` o reconhecem por `LOCK_FD_ENV`). Se o pipeline levar
SIGKILL, o worker órfão segue segurando o lock, e recover/rerun recusam até ele acabar. Na saída normal (ou por
exceção) o `LOCK_UN` é explícito: um daemon deixado pelo worker não segura o lock.

Quem segura o lock (`run_feature`, `rerun_stage`) não pode chamar `rerun_eligibility` sem `lock_held=True`, senão o
`probe` abriria outro descritor e recusaria o próprio processo.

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
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

LOCK_FILE: Final[str] = "run.lock"
LEGACY_LOCK_FILE: Final[str] = "rerun.lock"
ACQUIRE_TRIES: Final[int] = 5
ACQUIRE_DELAY_SECONDS: Final[float] = 0.05
BOOT_ID_PATH: Final[Path] = Path("/proc/sys/kernel/random/boot_id")
PROC: Final[Path] = Path("/proc")
LOCK_FD_ENV: Final[str] = "ADA_RUN_LOCK_FD"

# ContextVar e não global: o dashboard roda reruns em threads, e cada uma só pode repassar o próprio lock.
_held_fd: ContextVar[int | None] = ContextVar("ada_run_lock_fd", default=None)


@dataclass(frozen=True)
class LockInfo:
    """Metadados de diagnóstico do holder; qualquer campo pode faltar se o arquivo estiver incompleto."""

    pid: int | None = None
    hostname: str | None = None
    boot_id: str | None = None
    started_at: str | None = None
    command: str | None = None
    orphaned: bool = False  # o pid registrado morreu, mas alguém que herdou o descritor ainda segura o lock
    orphan_pids: tuple[int, ...] = ()

    def describe(self) -> str:
        parts = [self.command or "processo desconhecido"]
        if self.pid is not None:
            parts.append(f"pid {self.pid}")
        if self.hostname:
            parts.append(f"em {self.hostname}")
        if self.started_at:
            parts.append(f"desde {self.started_at}")
        text = " ".join(parts)
        if self.orphaned:
            pids = f" (pid {', '.join(str(pid) for pid in self.orphan_pids)})" if self.orphan_pids else ""
            text += f"; esse processo morreu, mas worker órfão ainda segura o lock{pids}: espere ou encerre-o"
        return text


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


def _lock_holder_pids(path: Path) -> tuple[int, ...]:
    """Pids (visíveis a este usuário) com um descritor que detém o flock exclusivo; vazio se não der para saber."""
    try:
        target = path.stat()
        entries = [entry for entry in PROC.iterdir() if entry.name.isdigit()]
    except OSError:
        return ()
    found: list[int] = []
    for entry in entries:
        try:
            for link in (entry / "fd").iterdir():
                try:
                    stat = link.stat()
                    if (stat.st_dev, stat.st_ino) != (target.st_dev, target.st_ino):
                        continue
                    info = (entry / "fdinfo" / link.name).read_text(encoding="utf-8")
                except OSError:
                    continue
                if any(line.startswith("lock:") and "FLOCK" in line and "WRITE" in line for line in info.splitlines()):
                    found.append(int(entry.name))
                    break
        except OSError:  # processo acabou ou é de outro usuário
            continue
    return tuple(sorted(found))


def _busy_info(path: Path) -> LockInfo:
    """Info do lock ocupado; diz se o processo registrado já morreu e quem ainda segura o lock."""
    info = _read_info(path)
    if info.pid is None or info.hostname != socket.gethostname():
        return info
    if info.boot_id == current_boot_id() and pid_alive(info.pid):
        return info
    return replace(info, orphaned=True, orphan_pids=_lock_holder_pids(path))


def inherited_lock_fds() -> tuple[int, ...]:
    """Descritor do `run.lock` herdado do processo pai, conferido pelo inode (a variável sozinha não vale nada)."""
    try:
        fd, device, inode = (int(part) for part in os.environ.get(LOCK_FD_ENV, "").split(":"))
        stat = os.fstat(fd)
    except (ValueError, OverflowError, OSError):
        return ()
    return (fd,) if fd > 2 and (stat.st_dev, stat.st_ino) == (device, inode) else ()


def lock_inheritance() -> tuple[tuple[int, ...], dict[str, str]]:
    """(`pass_fds`, variáveis) para um subprocesso herdar o lock em uso: o desta thread ou o recebido do pai."""
    fd = _held_fd.get()
    if fd is None:
        return inherited_lock_fds(), {}
    stat = os.fstat(fd)
    return (fd,), {LOCK_FD_ENV: f"{fd}:{stat.st_dev}:{stat.st_ino}"}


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
                return _busy_info(lock_path)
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
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)  # só herdado via pass_fds; nunca apagado
    try:
        for remaining in range(ACQUIRE_TRIES - 1, -1, -1):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                # Um `probe` (dashboard) segura o lock compartilhado por instantes: não é execução concorrente.
                if not remaining:
                    raise LockBusy(_busy_info(lock_path)) from exc
                time.sleep(ACQUIRE_DELAY_SECONDS)
        legacy, alive = legacy_lock_state(base)
        if legacy is not None and alive:
            raise LockBusy(legacy, legacy=True)
        info = _own_info(command)
        _write_info(fd, info)
        token = _held_fd.set(fd)
        try:
            yield info
        finally:
            _held_fd.reset(token)
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)  # solta mesmo se um daemon herdou o descritor
    finally:
        os.close(fd)  # o arquivo permanece
