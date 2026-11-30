#!/usr/bin/env python3
"""Subprocessos longos do pipeline: grupo próprio, morto inteiro em timeout, exceção ou falha, e `run.lock` herdado.

O flock do `run.lock` fica preso enquanto algum processo da cadeia que herdou o descritor viver: se o pipeline levar
SIGKILL, um worker órfão segue segurando o lock (ver `script/run_lock.py`). Um processo que abra outra sessão (setsid)
escapa do `killpg`.
"""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from script.run_lock import lock_inheritance

DRAIN_SECONDS: Final[float] = 2.0  # depois do SIGKILL, quanto esperar o fim dos pipes

_active: set[subprocess.Popen[str]] = set()
_active_guard = threading.Lock()
_closing = False


def kill_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def kill_active_groups() -> None:
    """Mata os grupos em execução e recusa novos: para quem encerra com trabalho em threads (dashboard)."""
    global _closing
    with _active_guard:
        _closing = True
        for proc in _active:
            kill_group(proc)


def _text(value: str | bytes | None) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""


def _drain(proc: subprocess.Popen[str]) -> tuple[str, str]:
    """Saída parcial depois de matar o grupo; um processo que escapou (setsid) com o pipe aberto não trava a coleta."""
    try:
        out, err = proc.communicate(timeout=DRAIN_SECONDS)
    except subprocess.TimeoutExpired as exc:
        return _text(exc.stdout), _text(exc.stderr)
    return out or "", err or ""


@contextmanager
def _signals_deferred() -> Iterator[None]:
    """Adia SIGINT/SIGTERM/SIGHUP tratados: no meio do `Popen`, uma exceção perderia o filho já criado (e o lock)."""
    if threading.current_thread() is not threading.main_thread():  # handlers só rodam na thread principal
        yield
        return
    pending: list[int] = []
    previous = {
        signum: handler
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        if callable(handler := signal.getsignal(signum))
    }

    def record(signum: int, frame: object) -> None:
        pending.append(signum)

    for signum in previous:
        signal.signal(signum, record)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if pending:
            signal.raise_signal(pending[0])


def _run_started(proc: subprocess.Popen[str], command: Sequence[str], timeout_s: float) -> tuple[str, str]:
    clean = False
    try:
        try:
            out, err = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            out, err = _drain(proc)
            raise subprocess.TimeoutExpired(list(command), timeout_s, output=out, stderr=err) from None
        clean = proc.returncode == 0
        return out, err
    finally:
        if not clean:  # falha, timeout, Ctrl-C, SIGTERM: não deixa o grupo órfão
            kill_group(proc)


def run_group(
    command: Sequence[str], *, cwd: Path, timeout_s: float, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Como `subprocess.run(capture_output=True, text=True)`, em grupo próprio e repassando o `run.lock` em uso.

    Mata o grupo em timeout (`TimeoutExpired` com a saída parcial em texto), em qualquer exceção (Ctrl-C e SystemExit
    inclusive) e em saída diferente de zero: um worker que falhou não deixa neto escrevendo na worktree. Com saída
    zero, o que o comando deixou rodando de propósito segue vivo.
    """
    fds, lock_env = lock_inheritance()
    started: list[subprocess.Popen[str]] = []
    try:
        with _signals_deferred(), _active_guard:
            if _closing:
                raise OSError(errno.ECANCELED, "processo encerrando: nenhum comando novo")
            started.append(subprocess.Popen(
                list(command), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
                env={**(os.environ if env is None else env), **lock_env}, start_new_session=True, pass_fds=fds,
            ))
            _active.add(started[0])
        proc = started[0]
        with proc:
            out, err = _run_started(proc, command, timeout_s)
    except BaseException:
        for proc in started:  # inclusive sinal entregue logo depois do Popen
            kill_group(proc)
        raise
    finally:
        with _active_guard:
            _active.difference_update(started)
    return subprocess.CompletedProcess(list(command), proc.returncode, out, err)


def _exit_on_signal(signum: int, frame: object) -> None:
    for handled in (signal.SIGTERM, signal.SIGHUP):  # um segundo sinal não interrompe a limpeza
        signal.signal(handled, signal.SIG_IGN)
    raise SystemExit(128 + signum)


@contextmanager
def exit_on_signals() -> Iterator[None]:
    """SIGTERM e SIGHUP viram SystemExit, para os grupos serem mortos e o lock solto. Só vale na thread principal."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {
        signum: signal.getsignal(signum)
        for signum in (signal.SIGTERM, signal.SIGHUP)
        if signal.getsignal(signum) is not signal.SIG_IGN  # respeita nohup
    }
    for signum in previous:
        signal.signal(signum, _exit_on_signal)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
