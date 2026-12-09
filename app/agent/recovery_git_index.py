"""Prepare and publish a scoped Git index update without running a host shell."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import TYPE_CHECKING

from app.tools.registry import ToolExecutionError
from app.util.process_sandbox import sandbox_mode

if TYPE_CHECKING:
    from app.agent.recovery_git import RecoveryScope


def _git(cwd: Path, *args: str, env=None, data: bytes | None = None, timeout: float = 5):
    return subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=cwd, env=env, input=data,
                          stdin=subprocess.DEVNULL if data is None else None,
                          capture_output=True, timeout=timeout)


def _required(result: subprocess.CompletedProcess) -> bytes:
    if result.returncode:
        raise ToolExecutionError(result.stderr.decode("utf-8", errors="replace").strip() or "Git 检查失败")
    return result.stdout


def _path(root: Path, name: str) -> Path:
    value = _required(_git(root, "rev-parse", "--path-format=absolute", "--git-path", name))
    return Path(os.fsdecode(value.rstrip(b"\r\n")))


def _index_entries(root: Path, env: dict) -> dict[str, list[str]]:
    output = _required(_git(root, "ls-files", "--stage", "-v", "-z", env=env))
    entries: dict[str, list[str]] = {}
    for row in filter(None, output.decode("utf-8", errors="surrogateescape").split("\0")):
        entry, path = row.split("\t", 1)
        entries.setdefault(path, []).append(entry)
    return entries


def _read_index(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _references(root: Path) -> tuple[str, str]:
    return tuple(
        _git(root, *args).stdout.decode("utf-8", errors="surrogateescape").strip()
        for args in (("rev-parse", "HEAD"), ("symbolic-ref", "--quiet", "HEAD"))
    )


@dataclass(frozen=True)
class RuleFile:
    path: Path
    contents: bytes | None
    follow_symlinks: bool = True

    @staticmethod
    def read(path: Path, follow_symlinks: bool) -> bytes | None:
        if (not follow_symlinks and path.is_symlink()) or not path.is_file():
            return None
        try:
            return path.read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            return None

    @classmethod
    def capture(cls, path: Path, *, follow_symlinks: bool = True):
        return cls(path, cls.read(path, follow_symlinks), follow_symlinks)

    def materialize(self, target: Path) -> None:
        if self.contents is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.contents)

    def unchanged(self) -> bool:
        return self.read(self.path, self.follow_symlinks) == self.contents


@dataclass(frozen=True)
class PreparedIndex:
    result: subprocess.CompletedProcess
    expected: dict[str, list[str] | None]
    index: Path
    original: bytes | None
    updated: bytes | None
    objects: Path
    new_objects: Path
    root: Path
    references: tuple[str, str]
    files: dict
    rules: tuple[RuleFile, ...]

    def publish(self, cancel=None) -> subprocess.CompletedProcess:
        from app.agent.recovery_git import scoped_file_states

        if cancel is not None:
            cancel.raise_if_cancelled()
        if self.result.returncode or self.updated == self.original:
            return self.result
        if sandbox_mode() == "read-only":
            raise ToolExecutionError("只读沙箱禁止更新 Git 暂存区。")
        lock = self.index.with_name(self.index.name + ".lock")
        try:
            fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError as exc:
            raise ToolExecutionError("Git 暂存区正被其他进程写入。") from exc
        try:
            with os.fdopen(fd, "wb") as handle:
                if _read_index(self.index) != self.original:
                    raise ToolExecutionError("Git 暂存区在恢复命令执行期间已变化。")
                if (_references(self.root) != self.references
                        or scoped_file_states({"root": str(self.root)}, self.expected.keys()) != self.files):
                    raise ToolExecutionError("Git 分支或待暂存文件在恢复命令执行期间已变化。")
                if any(not rule.unchanged() for rule in self.rules):
                    raise ToolExecutionError("Git 属性、忽略规则或稀疏检出规则在恢复命令执行期间已变化。")
                _publish_objects(self.new_objects, self.objects)
                handle.write(self.updated)
                handle.flush()
                os.fsync(handle.fileno())
            if cancel is not None:
                cancel.raise_if_cancelled()
            os.replace(lock, self.index)
        except BaseException:
            lock.unlink(missing_ok=True)
            raise
        return self.result


def _publish_objects(source: Path, destination: Path) -> None:
    for prefix in source.iterdir():
        if not re.fullmatch(r"[0-9a-f]{2}", prefix.name):
            continue
        folder = destination / prefix.name
        for obj in prefix.iterdir():
            if not re.fullmatch(r"(?:[0-9a-f]{38}|[0-9a-f]{62})", obj.name):
                continue
            target = folder / obj.name
            if target.exists():
                continue
            folder.mkdir(exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as handle:
                temporary = Path(handle.name)
                try:
                    with obj.open("rb") as raw:
                        shutil.copyfileobj(raw, handle)
                    handle.close()
                    os.replace(temporary, target)
                finally:
                    temporary.unlink(missing_ok=True)


def _worktree_rules(root: Path, paths: frozenset[str]) -> dict[str, RuleFile]:
    names = {
        (parent / rule).as_posix()
        for name in paths
        for parent in Path(name).parents
        for rule in (".gitattributes", ".gitignore")
    }
    return {name: RuleFile.capture(root / name, follow_symlinks=False) for name in sorted(names)}


def _snapshot_worktree(root: Path, destination: Path, files: dict, rules: dict[str, RuleFile]) -> None:
    from app.agent.recovery_git import scoped_file_states

    destination.mkdir()
    for name, state in sorted(files.items()):
        if state is None:
            continue  # A selected deletion remains absent in the snapshot.
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / name, target, follow_symlinks=False)
    if scoped_file_states({"root": str(destination)}, files.keys()) != files:
        raise ToolExecutionError("待暂存文件在复制快照时已变化。")
    for name, rule in rules.items():
        target = destination / name
        if name not in files:
            rule.materialize(target)
        elif rule.read(target, follow_symlinks=False) != rule.contents:
            raise ToolExecutionError("待暂存的 Git 规则文件在准备快照时已变化。")


def _capture_attribute_rules(root: Path, scratch: Path, env: dict, config: list[str]) -> list[RuleFile]:
    rules = []
    system = _git(root, "var", "GIT_ATTR_SYSTEM")
    if system.returncode == 0:
        env["GIT_ATTR_NOSYSTEM"] = "1"
        if name := os.fsdecode(system.stdout.rstrip(b"\r\n")):
            rules.append(RuleFile.capture(root / name))
    user = _git(root, "var", "GIT_ATTR_GLOBAL")
    if user.returncode:
        user = _git(root, "config", "--path", "core.attributesfile")
        name = os.fsdecode(user.stdout.rstrip(b"\r\n")) if not user.returncode else str(_user_git_dir() / "attributes")
    else:
        name = os.fsdecode(user.stdout.rstrip(b"\r\n"))
    if name:
        rules.append(RuleFile.capture(root / name))
    combined = scratch / "global-attributes"
    # Git reads the system rules before the user rules.
    combined.write_bytes(b"\n".join(
        rule.contents.removeprefix(b"\xef\xbb\xbf") for rule in rules if rule.contents is not None
    ))
    config.extend(["-c", f"core.attributesfile={combined}"])
    return rules


def _user_git_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "git"


@contextmanager
def prepare_index(scope: RecoveryScope, before: dict | None, *, before_files: dict | None = None,
                  timeout: float = 30):
    from app.agent.recovery_git import scoped_file_states

    if sandbox_mode() == "read-only":
        raise ToolExecutionError("只读沙箱禁止更新 Git 暂存区。")
    root = Path(os.fsdecode(_required(_git(scope.cwd, "rev-parse", "--show-toplevel")).rstrip(b"\r\n"))).resolve()
    if before is not None and str(root) != before["root"]:
        raise ToolExecutionError("Git 工作区在恢复命令执行前已变化。")
    refs = _references(root)
    files = scoped_file_states({"root": str(root)}, scope.index)
    if (files is None or (before_files is not None and any(files[p] != before_files[p] for p in scope.index))
            or (before is not None and refs != (before["head"], before["branch"]))):
        raise ToolExecutionError("Git 分支或待暂存文件在准备恢复命令前已变化。")
    worktree_rules = _worktree_rules(root, scope.index)
    metadata_names = ["info/attributes", "info/sparse-checkout"]
    if scope.patch is None:
        metadata_names.append("info/exclude")
    metadata = {name: RuleFile.capture(_path(root, name)) for name in metadata_names}
    index, objects = _path(root, "index"), _path(root, "objects")
    git_dir = Path(os.fsdecode(_required(_git(root, "rev-parse", "--absolute-git-dir")).rstrip(b"\r\n")))
    common_dir = Path(os.fsdecode(_required(
        _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"),
    ).rstrip(b"\r\n")))
    if (index.is_symlink() or objects.is_symlink()
            or index.resolve() != git_dir.resolve() / "index"
            or objects.resolve() != common_dir.resolve() / "objects"):
        raise ToolExecutionError("恢复暂存只允许更新当前 Git 工作树的标准索引和对象目录。")
    original = _read_index(index)
    with tempfile.TemporaryDirectory(prefix="agentlab-index-") as directory:
        scratch = Path(directory).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        if "GIT_ATTR_NOSYSTEM" in os.environ:
            env["GIT_ATTR_NOSYSTEM"] = os.environ["GIT_ATTR_NOSYSTEM"]
        global_config = scratch / "global-config"
        global_config.touch()
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(global_config))
        fmt = _required(_git(root, "rev-parse", "--show-object-format")).decode().strip()
        _required(_git(scratch, "init", "--bare", "--quiet", "--template=", f"--object-format={fmt}", env=env))
        new_objects = scratch / "objects"
        (new_objects / "info" / "alternates").write_bytes(os.fsencode(objects.resolve()) + b"\n")
        env.update(GIT_DIR=str(scratch), GIT_WORK_TREE=str(root))
        candidate = scratch / "index"
        if original is not None:
            candidate.write_bytes(original)
            shared = _required(_git(root, "rev-parse", "--shared-index-path")).rstrip(b"\r\n")
            if shared:
                shared_path = root / os.fsdecode(shared)
                shutil.copyfile(shared_path, scratch / shared_path.name)
        baseline = _index_entries(root, env)
        if before is not None and baseline != {
            path: [entry for entry in entries if entry != "intent-to-add"]
            for path, entries in before["index_inventory"].items()
        }:
            raise ToolExecutionError("Git 暂存区在准备恢复命令前已变化。")
        config = ["-c", "core.bare=false", "-c", "core.splitIndex=false"]
        # Import only Git settings that affect patch and staging semantics.
        settings = ["core.sparsecheckout", "core.sparsecheckoutcone", "index.sparse"]
        rules = [*worktree_rules.values(), *metadata.values()]
        rules.extend(_capture_attribute_rules(root, scratch, env, config))
        worktree = scratch / "worktree"
        command = ["apply", "--cached", "-"]
        if scope.patch is None:
            command = ["--literal-pathspecs", "add", "--", *sorted(scope.index)]
            settings.extend(("core.autocrlf", "core.eol", "core.safecrlf", "core.filemode", "core.symlinks",
                             "core.ignorecase"))
            excludes = _git(root, "config", "--path", "core.excludesfile")
            excluded = os.fsdecode(excludes.stdout.rstrip(b"\r\n")) if not excludes.returncode else str(_user_git_dir() / "ignore")
            ignore = scratch / "global-ignore"
            if excluded:
                ignore_rule = RuleFile.capture(root / excluded)
                ignore_rule.materialize(ignore)
                rules.append(ignore_rule)
            config.extend(["-c", f"core.excludesfile={ignore}"])
        else:
            settings.extend(("apply.whitespace", "apply.ignorewhitespace", "core.whitespace"))
        for key in settings:
            is_path = key.endswith("file")
            value = _git(root, "config", "--path" if is_path else "--get", key)
            if not value.returncode:
                setting = os.fsdecode(value.stdout.rstrip(b"\r\n"))
                if is_path and setting:
                    setting = str(root / setting)
                config.extend(["-c", f"{key}={setting}"])
        for name, rule in metadata.items():
            rule.materialize(scratch / name)
        _snapshot_worktree(root, worktree, files if scope.patch is None else {}, worktree_rules)
        env["GIT_WORK_TREE"] = str(worktree)
        if scope.patch is None:
            attrs = _required(_git(worktree, *config, "check-attr", "-z", "filter", "--",
                                   *sorted(scope.index), env=env))
            if any(value not in {b"unspecified", b"unset"} for value in attrs.split(b"\0")[2::3]):
                raise ToolExecutionError("恢复暂存不能运行外部 Git 过滤器。请使用精确的暂存区补丁。")
        result = _git(worktree, *config, *command, env=env, data=scope.patch, timeout=timeout)
        current = _index_entries(worktree, env) if result.returncode == 0 else baseline
        if any(baseline.get(path) != current.get(path)
               for path in (baseline.keys() | current.keys()) - scope.index):
            raise ToolExecutionError("恢复命令试图修改批准范围外的 Git 暂存区条目。")
        yield PreparedIndex(result, {path: current.get(path) for path in scope.index},
                            index, original, _read_index(candidate), objects, new_objects,
                            root, refs, files, tuple(rules))
