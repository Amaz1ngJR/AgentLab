"""Bounded, cancellable subprocess execution shared by tools and verifiers."""
from __future__ import annotations

import codecs
import locale
import os
import platform
import signal
import subprocess
import threading
import time

from app.agent.cancel import CancelToken


def _decode_windows_output(data: bytes) -> str:
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    wide_newline = b"\r\x00\n\x00"
    if wide_newline not in data:
        return _decode_windows_text(data)

    # WSL diagnostics use UTF-16LE without a BOM. Other commands can write
    # ordinary LF- or CRLF-terminated text to the same pipe.
    *lines, tail = data.split(wide_newline)
    parts = []
    for line in lines:
        first_nul = line.find(b"\x00")
        end = len(line) if first_nul == -1 else first_nul
        split = line.rfind(b"\n", 0, end) + 1
        # A 0x0a byte can be part of a UTF-16 code unit rather than a newline.
        # A narrow prefix must leave complete UTF-16 code units before CRLF.
        while split and (len(line) - split) % 2:
            split = line.rfind(b"\n", 0, split - 1) + 1
        if split:
            parts.append(_decode_windows_text(line[:split]))
        parts.extend((line[split:].decode("utf-16-le", errors="replace"), "\n"))
    parts.append(tail.decode("utf-16-le", errors="replace") if b"\x00" in tail
                 else _decode_windows_text(tail))
    return "".join(parts)


def _decode_windows_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False), errors="replace")


def decode_process_output(data: bytes | str | None, *, windows: bool) -> str | None:
    if not isinstance(data, bytes):
        return data
    text = (_decode_windows_output(data) if windows
            else data.decode(locale.getpreferredencoding(False), errors="replace"))
    return text.replace("\r\n", "\n").replace("\r", "\n")


def terminate_process_tree(proc: subprocess.Popen) -> None:
    """Stop a subprocess started in its own process group."""
    if platform.system() == "Windows":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            if proc.poll() is None:
                proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_process(argv: list[str], *, cwd: str, timeout: float, cancel: CancelToken | None = None):
    windows = platform.system() == "Windows"
    if cancel is None:
        result = subprocess.run(
            argv, cwd=cwd, timeout=timeout, capture_output=True, stdin=subprocess.DEVNULL,
        )
        return subprocess.CompletedProcess(
            argv, result.returncode, decode_process_output(result.stdout, windows=windows),
            decode_process_output(result.stderr, windows=windows),
        )
    cancel.raise_if_cancelled()
    options = dict(cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if windows:
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    proc = subprocess.Popen(argv, **options)
    stop_lock = threading.RLock()
    stopping = False

    def stop() -> None:
        nonlocal stopping
        with stop_lock:
            if stopping:
                return
            stopping = True
        # Windows tree termination can itself block; keep it off the input thread.
        if windows:
            threading.Thread(target=terminate_process_tree, args=(proc,),
                             name="agentlab-process-stop", daemon=True).start()
        else:
            terminate_process_tree(proc)

    def reap() -> None:
        try:
            proc.communicate(timeout=2)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    deadline = time.monotonic() + timeout
    partial_stdout = partial_stderr = None
    try:
        with cancel.callback(stop):
            while True:
                cancel.raise_if_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stop()
                    raise subprocess.TimeoutExpired(
                        argv, timeout, output=partial_stdout, stderr=partial_stderr,
                    )
                try:
                    stdout, stderr = proc.communicate(timeout=min(0.05, remaining))
                    cancel.raise_if_cancelled()
                    return subprocess.CompletedProcess(
                        argv, proc.returncode, decode_process_output(stdout, windows=windows),
                        decode_process_output(stderr, windows=windows),
                    )
                except subprocess.TimeoutExpired as exc:
                    partial_stdout, partial_stderr = exc.output, exc.stderr
                    continue
    except BaseException:
        stop()
        raise
    finally:
        # Reaping never delays returning control to the composer.
        if proc.poll() is None:
            threading.Thread(target=reap, name="agentlab-process-reap", daemon=True).start()
