"""Git snapshots and write scopes for resuming a paused Direct turn."""
from __future__ import annotations

import ast
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from app.agent.exec_policy import analyze_command, is_read_only_command
from app.agent.execution_plan import READ_ONLY_TOOLS
from app.config.loader import workspace_root
from app.tools.registry import ToolExecutionError


shell_invocation = ContextVar("recovery_shell_invocation", default=None)
_recovery_files = ContextVar("recovery_files", default=None)


@dataclass(frozen=True)
class RecoveryScope:
    index: frozenset[str] = frozenset()
    worktree: frozenset[str] = frozenset()
    cwd: Path | None = None
    patch: bytes | None = None

    @property
    def paths(self) -> frozenset[str]:
        return self.index | self.worktree

    @property
    def writes(self) -> bool:
        return bool(self.index or self.worktree)


@contextmanager
def use_recovery_shell(scope: RecoveryScope, before: dict | None = None, *, timeout: float = 30,
                       before_files: dict | None = None):
    if not scope.index:
        yield {}
        return
    from app.agent.recovery_git_index import prepare_index

    with ExitStack() as stack:
        try:
            prepared = stack.enter_context(prepare_index(
                scope, before, before_files=before_files, timeout=float(timeout),
            ))
            expected = prepared.expected
        except (ToolExecutionError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            prepared = ToolExecutionError(str(exc))
            expected = None
        token = shell_invocation.set((scope, prepared))
        try:
            yield expected
        finally:
            shell_invocation.reset(token)


@contextmanager
def track_recovery_files(root: str | None, before: dict | None, paths: frozenset[str]):
    expected = {path: before[path] for path in paths} if before is not None else {}
    if not expected or root is None:
        yield expected
        return
    token = _recovery_files.set((Path(root), expected))
    try:
        yield expected
    finally:
        _recovery_files.reset(token)


@contextmanager
def check_recovery_file_change(path: Path, replacement: Path | None):
    tracking = _recovery_files.get()
    if tracking is None:
        yield
        return
    root, expected = tracking
    path = path.parent.resolve() / path.name
    if not path.is_relative_to(root):
        raise ToolExecutionError(f"file is outside recovery workspace: {path}")
    name = path.relative_to(root).as_posix()
    if name not in expected or _file_state(root, name) != expected[name]:
        raise ToolExecutionError(f"file changed during recovery: {path}")
    target = _file_state(root, replacement.relative_to(root).as_posix()) if replacement is not None else None
    yield
    expected[name] = target


def recovery_read_only(name: str, args: dict) -> bool:
    if name == "shell":
        return is_read_only_command(args.get("command") or args.get("cmd") or "")
    return name in READ_ONLY_TOOLS


def protected_index_paths(fingerprint: dict) -> set[str]:
    return (set(fingerprint.get("staged_paths", ())) | set(fingerprint.get("index_blobs", {}))
            | set(fingerprint.get("index_entries", {})))


def recovery_snapshot(fingerprint: dict) -> dict:
    return {key: value for key, value in fingerprint.items() if key != "index_inventory"}


def _git(cwd: Path, *args: str, input: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args], cwd=cwd, input=input,
        capture_output=True, timeout=5, check=False,
    )


def _file_state(root: Path, name: str) -> list[str | int] | None:
    path = root / name
    if not path.parent.resolve().is_relative_to(root):
        raise ValueError("file resolves outside Git root")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        return ["link:" + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest(), stat.S_IMODE(mode)]
    if stat.S_ISREG(mode):
        with path.open("rb") as handle:
            return [f"file:{hashlib.file_digest(handle, 'sha256').hexdigest()}", stat.S_IMODE(mode)]
    raise ValueError("unsupported file type")


def _submodule_state(root: Path, name: str, index: list[str]) -> dict:
    if len(index) != 1:
        raise ValueError("unmerged submodule")
    _, mode, commit, stage = index[0].split()
    if mode != "160000" or stage != "0":
        raise ValueError("unmerged submodule")

    path = root / name
    if not path.parent.resolve().is_relative_to(root):
        raise ValueError("submodule resolves outside Git root")
    try:
        path_mode = path.lstat().st_mode
    except FileNotFoundError:
        return {"index": commit, "state": "missing"}
    if not stat.S_ISDIR(path_mode):
        raise ValueError("expected a submodule directory")

    def run(*args: str) -> bytes:
        result = _git(path, "--no-optional-locks", *args)
        if result.returncode != 0:
            raise ValueError("unable to read submodule Git state")
        return result.stdout

    marker = path / ".git"
    try:
        marker_mode = marker.lstat().st_mode
    except FileNotFoundError:
        if any(path.iterdir()):
            raise ValueError("submodule metadata is missing from a nonempty directory")
        return {"index": commit, "state": "uninitialized"}
    if not (stat.S_ISREG(marker_mode) or stat.S_ISDIR(marker_mode)):
        raise ValueError("unsupported submodule Git metadata")
    top = Path(os.fsdecode(run("rev-parse", "--show-toplevel").removesuffix(b"\n"))).resolve()
    if top != path.resolve():
        raise ValueError("submodule is not its own Git worktree")

    head = run("rev-parse", "--verify", "HEAD").strip().decode("ascii")
    entries = run("ls-files", "--stage", "-v", "-z")
    for row in entries.rstrip(b"\0").split(b"\0") if entries else ():
        tag, mode, _, stage = row.partition(b"\t")[0].split()
        if mode == b"160000" or tag != b"H" or stage != b"0":
            raise ValueError("unsupported nested, hidden or unmerged submodule index entry")

    def content_digest(*args: str) -> str:
        names = [os.fsdecode(file) for file in run(*args).split(b"\0") if file]
        states = {name: _file_state(path, name) for name in names}
        return hashlib.sha256(json.dumps(states, sort_keys=True).encode()).hexdigest()

    # The index captures staged content. Hash the actual bytes of dirty and
    # untracked files so two edits with the same Git status cannot compare equal.
    return {
        "index": commit,
        "state": "initialized",
        "head": head,
        "index_sha256": hashlib.sha256(entries).hexdigest(),
        "status_sha256": hashlib.sha256(
            run("status", "--porcelain=v2", "-z", "--untracked-files=no", "--ignore-submodules=none")
        ).hexdigest(),
        "worktree_sha256": content_digest("diff", "--name-only", "--no-renames", "--no-ext-diff", "-z"),
        "untracked_sha256": content_digest("ls-files", "--others", "--exclude-standard", "-z"),
    }


def workspace_fingerprint() -> dict:
    root = workspace_root().resolve()
    unreadable = False

    def run(*args: str, allow_failure: bool = False) -> str:
        nonlocal unreadable
        try:
            result = _git(root, *args)
            unreadable |= result.returncode != 0 and not allow_failure
            return result.stdout.decode("utf-8", errors="surrogateescape")
        except (OSError, subprocess.TimeoutExpired):
            unreadable = True
            return ""

    def names(output: str) -> list[str]:
        return [name for name in output.split("\0") if name]

    def digest(output: str) -> str:
        # Keep the newline normalization used by the previous on-disk hashes.
        output = output.replace("\r\n", "\n").replace("\r", "\n")
        return hashlib.sha256(output.encode(errors="surrogateescape")).hexdigest()

    top = run("rev-parse", "--show-toplevel").rstrip("\r\n")
    if not top:
        return {"unreadable": True}
    root = Path(top).resolve()
    head = run("rev-parse", "HEAD", allow_failure=True).strip()
    branch = run("symbolic-ref", "--quiet", "HEAD", allow_failure=True).strip()
    status = run("status", "--porcelain=v2", "-z")
    index = run("diff", "--cached", "--raw")
    worktree = run("diff", "--no-ext-diff", "--no-textconv", "--binary")
    staged_paths = names(run("diff", "--cached", "--name-only", "-z"))
    raw_entries = names(run("diff", "--cached", "--raw", "--no-renames", "--abbrev=64", "-z"))
    index_entries = dict(zip(raw_entries[1::2], raw_entries[::2]))
    unreadable |= len(raw_entries) % 2 != 0
    index_inventory = {}
    for row in names(run("ls-files", "--stage", "-v", "-z")):
        entry, sep, path = row.partition("\t")
        if not sep:
            unreadable = True
            continue
        index_inventory.setdefault(path, []).append(entry)
    status_rows = iter(names(status))
    for row in status_rows:
        if row.startswith("2 "):
            next(status_rows, None)  # The rename's original pathname is its own record.
        elif row.startswith("1 .A "):
            path = row.split(" ", 8)[-1]
            index_inventory.setdefault(path, []).append("intent-to-add")
    index_blobs = {}
    for path in staged_paths:
        if entry := index_entries.get(path):
            _, _, _, blob, _ = entry.split()
            if blob.strip("0"):
                index_blobs[path] = blob
    dirty = names(run("diff", "--name-only", "--no-renames", "-z"))
    untracked = names(run("ls-files", "--others", "--exclude-standard", "-z"))
    gitlinks = {path: entries for path, entries in index_inventory.items()
                if any(entry.split()[1:2] == ["160000"] for entry in entries)}
    submodules = {}
    for path, entries in gitlinks.items():
        try:
            submodules[path] = _submodule_state(root, path, entries)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            unreadable = True
    worktree_entries = {}
    for name in (set(dirty) | set(untracked)) - gitlinks.keys():
        try:
            worktree_entries[name] = _file_state(root, name)
        except (OSError, ValueError):
            unreadable = True
    return {
        "root": str(root),
        "head": head, "branch": branch,
        "status_sha256": digest(status), "index_sha256": digest(index), "worktree_sha256": digest(worktree),
        "staged_paths": staged_paths, "index_blobs": index_blobs, "index_entries": index_entries,
        "index_inventory": index_inventory,
        "index_inventory_sha256": digest(json.dumps(index_inventory, sort_keys=True)),
        "worktree_entries": worktree_entries,
        "submodules": submodules,
        "untracked_blobs": {name: state[0] for name in untracked if (state := worktree_entries.get(name))},
        "unreadable": unreadable,
    }


def _workspace_file(raw: str, base: Path, root: Path, workspace: Path) -> str:
    if not raw or raw.startswith(("-", ":")):
        raise ValueError("expected a literal file path")
    path = Path(os.path.abspath(base / raw))
    if (path == workspace or not path.is_relative_to(workspace)
            or not path.parent.resolve().is_relative_to(workspace) or path.is_dir()
            or any(part.casefold() == ".git" for part in path.relative_to(root).parts)):
        raise ValueError("expected a workspace file")
    # Git stages a symlink itself. Resolve its parents to catch aliases to protected paths.
    return (path.parent.resolve() / path.name).relative_to(root).as_posix()


def recovery_write_scope(
    name: str, args: dict, protected: set[str], fingerprint: dict,
) -> tuple[RecoveryScope, str]:
    workspace = workspace_root().resolve()
    root = Path(fingerprint.get("root") or workspace)
    try:
        if name in {"write_file", "edit_file", "apply_patch"}:
            if name == "apply_patch":
                from app.tools.builtin.patch import patch_paths

                paths = patch_paths(args)
            else:
                paths = [(workspace / Path(args["path"]).expanduser()).resolve()]
            files = frozenset(_workspace_file(str(path), workspace, root, workspace) for path in paths)
            scope = RecoveryScope(worktree=files)
        elif name == "shell":
            scope = _git_write_scope(args, protected, root, workspace)
        else:
            return RecoveryScope(), "恢复期间仅允许可核对路径的写入。请用文件工具或 shell 的精确 Git 写入命令。"
        modules = {module.casefold() for module in fingerprint.get("submodules", {})}
        if any(Path(path.casefold()).is_relative_to(module) for path in scope.paths for module in modules):
            raise ValueError("恢复期间不允许写入或暂存子模块。")
        return scope, ""
    except (KeyError, OSError, SyntaxError, ValueError, subprocess.TimeoutExpired, ToolExecutionError) as exc:
        return RecoveryScope(), f"恢复期间拒绝写入：{exc}"


def _patch_source_paths(patch: bytes, root: Path, workspace: Path) -> set[str]:
    renamed = set()
    for row in patch.splitlines():
        kind, separator, raw = row.partition(b" from ")
        if not separator or kind not in {b"rename", b"copy"}:
            continue
        if raw.startswith(b'"'):
            # Git uses C quoting with octal escapes for pathname bytes.
            if not re.fullmatch(rb'"(?:[^"\\]|\\[\\abfnrtv"]|\\[0-3][0-7]{2})*"', raw):
                raise ValueError("invalid quoted pathname in Git patch")
            raw = ast.literal_eval("b" + raw.decode("ascii"))
        source = _workspace_file(os.fsdecode(raw), root, root, workspace)
        if kind == b"rename":
            renamed.add(source)
    return renamed


def _git_write_scope(args: dict, protected: set[str], root: Path, workspace: Path) -> RecoveryScope:
    cwd = (workspace / (args.get("cwd") or ".")).resolve()
    command = args.get("command") or args.get("cmd") or ""
    analysis = analyze_command(command, cwd=cwd, workspace=workspace)
    if cwd.is_relative_to(workspace) and len(analysis.commands) == 1:
        program, *tokens = (token.strip("\"'") for token in analysis.commands[0])
        if tokens[:1] == ["--no-pager"]:
            tokens = tokens[1:]
        if program == "git" and tokens and not any(
            marker in token for token in tokens for marker in ("$", "`", "*", "?", "[", "]", "\n", "\r")
        ):
            top = _git(cwd, "rev-parse", "--show-toplevel")
            if (top.returncode != 0
                    or Path(os.fsdecode(top.stdout).rstrip("\r\n")).resolve() != root):
                raise ValueError("Git 命令的工作目录与恢复记录不属于同一仓库。")
            if tokens[0] in {"add", "stage"}:
                paths = tokens[2:] if tokens[1:2] == ["--"] else tokens[1:]
                if paths:
                    files = frozenset(_workspace_file(path, cwd, root, workspace) for path in paths)
                    protected_keys = {path.casefold() for path in protected}
                    if any(path.casefold() in protected_keys for path in files):
                        raise ValueError("禁止 git add 整文件暂存已暂存的路径；请用 git apply --cached 精确补丁。")
                    return RecoveryScope(index=files, cwd=cwd)
            if tokens[:2] == ["apply", "--cached"]:
                paths = tokens[3:] if tokens[2:3] == ["--"] else tokens[2:]
                if len(paths) == 1:
                    patch = _workspace_file(paths[0], cwd, root, workspace)
                    patch_path = (root / patch).resolve()
                    if not patch_path.is_relative_to(workspace):
                        raise ValueError("Git 补丁文件必须位于当前工作区内。")
                    patch_data = patch_path.read_bytes()
                    result = _git(root, "apply", "--numstat", "--whitespace=nowarn", "-z", "-", input=patch_data)
                    if result.returncode == 0 and result.stdout:
                        rows = result.stdout.decode("utf-8", errors="surrogateescape").rstrip("\0").split("\0")
                        files = frozenset(
                            _workspace_file(row.split("\t", 2)[2], root, root, workspace)
                            for row in rows if row.count("\t") >= 2
                        )
                        if files and len(files) == len(rows):
                            # Git's numstat reports only destinations for renames and copies.
                            files |= _patch_source_paths(patch_data, root, workspace)
                            return RecoveryScope(index=files, cwd=cwd, patch=patch_data)
    raise ValueError("请使用 shell 的 git add -- <文件> 或 git apply --cached -- <补丁文件>。")


def scoped_file_states(fingerprint: dict, paths: frozenset[str]) -> dict | None:
    if not fingerprint.get("root") or fingerprint.get("unreadable"):
        return None
    root = Path(fingerprint["root"])
    try:
        return {path: _file_state(root, path) for path in paths}
    except (OSError, ValueError):
        return None


def checkpoint_matches_scope(
    before: dict, after: dict, scope: RecoveryScope, before_files: dict, expected_writes: dict,
    expected_index: dict | None,
) -> bool:
    if after.get("unreadable") or any(before.get(key) != after.get(key) for key in ("head", "branch", "root", "submodules")):
        return False
    for key, allowed in (("index_entries", scope.index), ("index_inventory", scope.index),
                         ("worktree_entries", scope.paths)):
        before_other = {path: state for path, state in before[key].items() if path not in allowed}
        after_other = {path: state for path, state in after[key].items() if path not in allowed}
        if before_other != after_other:
            return False
    # Only the checked filesystem operations can account for changes to scoped files.
    if expected_index != {path: after["index_inventory"].get(path) for path in scope.index}:
        return False
    expected = {path: before_files[path] for path in scope.index} | expected_writes
    return scoped_file_states(after, scope.paths) == expected
