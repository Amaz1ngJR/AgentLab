"""Parse a conservative subset of executable verification commands once, as argv."""
from __future__ import annotations

import os
import shlex
from dataclasses import dataclass
from pathlib import PureWindowsPath

PYTEST = frozenset({"pytest", "py.test"})
NON_EXECUTING = frozenset({"--version", "-V", "--help", "-h", "--collect-only", "--collectonly", "--co",
                           "--fixtures", "--fixtures-per-test", "--setup-plan", "--markers", "--trace-config",
                           "--listTests", "--showConfig", "--dry-run", "--no-run"})
_CONTROL = ";&|<>()"


@dataclass(frozen=True)
class Invocation:
    program: str
    args: tuple[str, ...]
    offset: int = 0
    wrapped: bool = False
    pytest_hint: bool = False

    @property
    def executes_tests(self):
        if NON_EXECUTING.intersection(self.args):
            return False
        if self.program in PYTEST | {"unittest", "jest", "vitest"}:
            return True
        return (self.program in {"npm", "pnpm", "yarn", "bun", "cargo", "go", "mvn", "gradle", "make", "dotnet"}
                and (self.args[:1] == ("test",) or self.args[:2] == ("run", "test")))


def render_command(argv: list[str], *, windows: bool | None = None) -> str:
    """Render generated argv in the dialect used by the host command runner."""
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return shlex.join(argv)
    # Use the PowerShell call operator even if the executable contains no spaces.
    # Quote only the executable; generated test paths and switches have a strict grammar.
    executable = "& '" + argv[0].replace("'", "''") + "'"
    if len(argv) == 1:
        return executable
    return executable + " " + " ".join(
        arg if arg.isascii() and arg and all(c.isalnum() or c in "_./-" for c in arg)
        else "'" + arg.replace("'", "''") + "'" for arg in argv[1:])


def parse_invocation(command: str) -> Invocation:
    """Recognize literal argv only. Execution always uses the original shell text."""
    source = command.lstrip()
    offset = len(command) - len(source)
    # Also classify Windows commands in portable transcripts on a POSIX host.
    powershell = os.name == "nt" or source.startswith(("& ", ".\\", "..\\")) or (
        "\\" in command and ".exe" in command.casefold())
    if powershell and source.startswith("& "):
        source = source[1:].lstrip()
        offset = len(command) - len(source)
    lexer = shlex.shlex(source, posix=True, punctuation_chars=_CONTROL)
    if powershell:
        # Backslashes in PowerShell paths are literal. Variable expansion and
        # backtick escapes are deliberately outside the supported grammar.
        lexer.escape = ""
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = [(word, offset + lexer.instream.tell()) for word in lexer]
    except ValueError:
        return Invocation("", (), pytest_hint=any(name in command.casefold() for name in PYTEST))
    argv = tuple(word for word, _ in tokens)
    hint = any(PureWindowsPath(arg).name.casefold().removesuffix(".exe") in PYTEST for arg in argv)
    unknown = Invocation("", argv, pytest_hint=hint)
    if (not argv or any(c in command for c in "$\x60\n\r")
            or any(word and not word.strip(_CONTROL) for word in argv)):
        return unknown
    wrapped = argv[:2] in (("poetry", "run"), ("uv", "run"))
    i = 2 if wrapped else 0
    if i >= len(argv):
        return unknown
    executable = PureWindowsPath(argv[i]).name
    program = (executable.casefold() if powershell else executable).removesuffix(".exe")
    version = program.removeprefix("python").split(".")
    if program == "python" or (program.startswith("python") and len(version) <= 2
                               and all(v.isascii() and v.isdecimal() for v in version)):
        i += 1
        while i < len(argv) and argv[i] in ("-B", "-u", "-I", "-E", "-s", "-S", "-O", "-OO"):
            i += 1
        if i + 1 >= len(argv) or argv[i] != "-m":
            return unknown
        i += 1
        program = argv[i]
    return Invocation(program, argv[i + 1:], tokens[i][1], wrapped, hint)
