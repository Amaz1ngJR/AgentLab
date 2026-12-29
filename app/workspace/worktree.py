"""WorktreeManager —— Git worktree 隔离工作区。

Loop 模式的代码修改默认在隔离 worktree 内完成，验证通过后再由用户决定合并。

职责（PRD §7.6.6）：
  1. 从当前仓库创建隔离 worktree，命名包含 goal_id 或 loop_id
  2. 记录 base branch、base commit、worktree path 和 dirty state
  3. 所有写文件、shell、测试默认在 worktree 内执行
  4. loop 成功后生成 diff summary、测试证据和合并建议
  5. 合并、删除 worktree、覆盖主分支等动作必须由用户确认
  6. 如果原工作区已有用户未提交改动，不得自动覆盖或移动

安全边界：
  - 只在 Git 仓库内工作（非 Git 仓库抛出错误）
  - 自动清理：loop 失败/取消时，dirty worktree 保留供检查，clean worktree 自动删除
  - 用户明确确认后才合并回主分支
"""
from __future__ import annotations

import hashlib
import subprocess
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class WorktreeInfo:
    """Worktree 元数据。"""
    worktree_id: str
    path: Path
    base_branch: str
    base_commit: str
    is_dirty: bool = False
    auto_cleanup: bool = True
    detached: bool = False
    parent_commit: str | None = None
    parent_index_tree: str | None = None


class WorktreeManager:
    """Git worktree 生命周期管理。"""

    def __init__(self, repo_root: str | Path | None = None):
        """初始化 WorktreeManager。

        Args:
            repo_root: Git 仓库根目录，默认为当前目录
        """
        self.repo_root = Path(repo_root) if repo_root else Path.cwd()
        self._validate_git_repo()

    def _validate_git_repo(self) -> None:
        """校验当前目录是否为 Git 仓库。"""
        try:
            subprocess.run(
                ["git", "rev-parse", "--git-dir"],
                cwd=self.repo_root,
                capture_output=True,
                check=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError):
            raise ValueError(f"不是 Git 仓库: {self.repo_root}")

    def _run_git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        """运行 git 命令。"""
        return subprocess.run(
            ["git", *args],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
            check=check,
        )

    def _get_current_branch(self) -> str:
        """获取当前分支名。"""
        result = self._run_git("rev-parse", "--abbrev-ref", "HEAD")
        return result.stdout.strip()

    def _get_current_commit(self) -> str:
        """获取当前 commit SHA。"""
        result = self._run_git("rev-parse", "HEAD")
        return result.stdout.strip()

    def _is_dirty(self) -> bool:
        """检查工作区是否有未提交改动。"""
        result = self._run_git("status", "--porcelain", "--", ".", ":(exclude)data/worktrees")
        return bool(result.stdout.strip())

    def snapshot_tree(self) -> str:
        """Capture working files and nonignored untracked files using a temporary index."""
        fd, index = tempfile.mkstemp(prefix="agentlab-baseline-")
        os.close(fd)
        os.unlink(index)
        env = {**os.environ, "GIT_INDEX_FILE": index}
        try:
            def git(*args):
                return subprocess.run(["git", *args], cwd=self.repo_root, env=env,
                                      capture_output=True, check=True).stdout.decode().strip()
            git("read-tree", "HEAD")
            git("add", "-A", "--", ".", ":(exclude)data/worktrees")
            return git("write-tree")
        finally:
            Path(index).unlink(missing_ok=True)
            Path(index + ".lock").unlink(missing_ok=True)

    def create(self, worktree_id: str, require_clean_base: bool = False, *,
               detached: bool = False, include_uncommitted: bool = False,
               frozen_tree: str | None = None) -> WorktreeInfo:
        """创建隔离 worktree。

        Args:
            worktree_id: worktree 标识符（如 goal-123 或 loop-456）
            require_clean_base: 是否要求原工作区干净（无未提交改动）

        Returns:
            WorktreeInfo

        Raises:
            ValueError: 原工作区有未提交改动且 require_clean_base=True
            RuntimeError: git worktree 创建失败
        """
        # worktree_id 来自计划，不能用 ../ 或绝对路径逃离管理目录。
        if (not worktree_id or worktree_id in {".", ".."}
                or any(char in worktree_id for char in "/\\\0\r\n")):
            raise ValueError("非法 worktree_id")
        # 检查原工作区状态
        if require_clean_base and self._is_dirty():
            raise ValueError(
                "原工作区有未提交改动，不能创建 worktree。"
                "请先自行保存并提交改动，或设置 require_clean_base=False（不保证包含未提交改动）。"
            )

        base_branch = self._get_current_branch()
        base_commit = self._get_current_commit()
        parent_commit = base_commit if include_uncommitted else None
        # Review has already preflighted a private tree. Never re-add untrusted files
        # or refresh the user's index between that check and worktree creation.
        parent_index_tree = (self._run_git("write-tree").stdout.strip()
                             if include_uncommitted and frozen_tree is None else None)
        if include_uncommitted:
            fingerprint = None if frozen_tree else self.state_fingerprint()
            tree = frozen_tree or self.snapshot_tree()
            # A private Git object, not a commit on the user's branch or index.
            base_commit = self._run_git(
                "-c", "user.name=AgentLab", "-c", "user.email=agentlab@localhost",
                "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", parent_commit,
                "-m", "AgentLab isolated workspace baseline",
            ).stdout.strip()
            if fingerprint is not None and self.state_fingerprint() != fingerprint:
                raise ValueError("工作区在快照期间发生变化，请重试")

        # worktree 路径：data/worktrees/<worktree_id>
        worktree_path = self.repo_root / "data" / "worktrees" / worktree_id
        if worktree_path.exists():
            raise ValueError(f"Worktree 已存在: {worktree_path}")

        # 创建目录
        worktree_path.parent.mkdir(parents=True, exist_ok=True)

        # 创建新分支并关联 worktree
        branch_name = f"worktree/{worktree_id}"
        try:
            if frozen_tree and detached:
                self._run_git("-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false",
                              "worktree", "add", "--detach",
                              str(worktree_path), base_commit)
            elif detached:
                self._run_git("worktree", "add", "--detach", str(worktree_path), base_commit)
            else:
                self._run_git("worktree", "add", "-b", branch_name, str(worktree_path), base_commit)
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"创建 worktree 失败: {exc.stderr}") from exc

        return WorktreeInfo(
            worktree_id=worktree_id,
            path=worktree_path,
            base_branch=base_branch,
            base_commit=base_commit,
            detached=detached, parent_commit=parent_commit, parent_index_tree=parent_index_tree,
            is_dirty=False,
        )

    def current_commit(self) -> str:
        """获取当前主工作区 HEAD，用于检测子 Agent 运行期间的分支漂移。"""
        return self._get_current_commit()

    def changed_files(self, worktree: WorktreeInfo) -> list[str]:
        """返回相对 base_commit 的已提交和未提交文件路径，稳定去重排序。"""
        if not worktree.path.exists():
            return []
        changed: set[str] = set()
        # --no-renames 包含新旧路径，便于保守判定 rename 与 delete 冲突。
        diff = subprocess.run(
            ["git", "-C", str(worktree.path), "diff", "--name-only", "--no-renames", "-z",
             worktree.base_commit], capture_output=True, check=True,
        )
        changed.update(path.decode("utf-8", errors="surrogateescape")
                       for path in diff.stdout.split(b"\0") if path)
        untracked = subprocess.run(
            ["git", "-C", str(worktree.path), "ls-files", "--others", "--exclude-standard", "-z"],
            capture_output=True, check=True,
        )
        changed.update(path.decode("utf-8", errors="surrogateescape")
                       for path in untracked.stdout.split(b"\0") if path)
        return sorted(changed)

    def state_fingerprint(self) -> str:
        """HEAD、索引、工作文件和未跟踪内容指纹（不读取 worktree 管理目录）。"""
        digest = hashlib.sha256()
        excluded = ("--", ".", ":(exclude)data/worktrees")
        for args in [("rev-parse", "HEAD"), ("diff", "--binary", "HEAD", *excluded),
                     ("diff", "--cached", "--binary", *excluded),
                     ("status", "--porcelain", "-z", "--untracked-files=all", *excluded)]:
            output = subprocess.run(["git", *args], cwd=self.repo_root,
                                    capture_output=True, check=True).stdout
            digest.update(output)
        files = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z", *excluded],
            cwd=self.repo_root, capture_output=True, check=True,
        ).stdout
        for name in sorted(path for path in files.split(b"\0") if path):
            path = self.repo_root / name.decode("utf-8", errors="surrogateescape")
            digest.update(name)
            if path.is_symlink():
                digest.update(str(path.readlink()).encode("utf-8", errors="surrogateescape"))
            elif path.is_file():
                digest.update(path.read_bytes())
        return digest.hexdigest()

    def get_diff_summary(self, worktree: WorktreeInfo) -> str:
        """生成 worktree 的 diff 摘要（统计 + 文件列表）。"""
        if not worktree.path.exists():
            return f"Worktree 不存在: {worktree.path}"
        try:
            stat = self._run_git(
                "-C", str(worktree.path), "diff", "--stat", worktree.base_commit,
            ).stdout.strip()
            status = self._run_git(
                "-C", str(worktree.path), "status", "--short",
            ).stdout.strip()
            if not stat and not status:
                return "无改动"
            return f"改动统计:\n{stat or '(仅包含未跟踪文件，暂无 diff 统计)'}\n\n工作区状态:\n{status}"
        except subprocess.CalledProcessError as exc:
            return f"获取 diff 失败: {exc.stderr}"

    def has_commits(self, worktree: WorktreeInfo) -> bool:
        """返回 worktree 分支是否包含 base_commit 之后的新提交。"""
        result = self._run_git(
            "-C", str(worktree.path),
            "rev-list", "--count", f"{worktree.base_commit}..HEAD",
            check=False,
        )
        if result.returncode != 0:
            return False
        try:
            return int(result.stdout.strip() or "0") > 0
        except ValueError:
            return False

    def commit_all(self, worktree: WorktreeInfo, message: str) -> str:
        """把 worktree 中全部改动提交，返回 commit SHA。

        调用方必须在执行前完成用户审批。本方法不会操作主工作区或自动合并。
        """
        if not worktree.path.exists():
            raise ValueError(f"Worktree 不存在: {worktree.path}")
        if not self.check_dirty(worktree):
            if self.has_commits(worktree):
                result = self._run_git("-C", str(worktree.path), "rev-parse", "HEAD")
                return result.stdout.strip()
            raise ValueError("Worktree 没有可提交的改动")

        try:
            self._run_git("-C", str(worktree.path), "add", "-A")
            self._run_git(
                "-C", str(worktree.path),
                "-c", "user.name=AgentLab",
                "-c", "user.email=agentlab@localhost",
                "commit", "-m", message,
            )
            result = self._run_git("-C", str(worktree.path), "rev-parse", "HEAD")
            return result.stdout.strip()
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"提交 worktree 改动失败: {exc.stderr}") from exc

    def check_dirty(self, worktree: WorktreeInfo) -> bool:
        """检查 worktree 是否有未提交改动。"""
        if not worktree.path.exists():
            return False
        result = self._run_git(
            "-C", str(worktree.path),
            "status", "--porcelain",
            check=False,
        )
        return bool(result.stdout.strip())

    def remove(self, worktree: WorktreeInfo, force: bool = False) -> None:
        """删除 worktree。

        Args:
            worktree: WorktreeInfo
            force: 是否强制删除（即使有未提交改动）

        Raises:
            ValueError: worktree 有未提交改动且 force=False
            RuntimeError: git worktree 删除失败
        """
        if not worktree.path.exists():
            return  # 已删除，幂等

        # 检查是否有未提交改动
        if not force and self.check_dirty(worktree):
            raise ValueError(
                f"Worktree 有未提交改动: {worktree.path}\n"
                "若确认放弃改动，请使用 force=True"
            )

        try:
            # 删除 worktree
            args = ["worktree", "remove"]
            if force:
                args.append("--force")
            args.append(str(worktree.path))
            self._run_git(*args)

            # Detached worktrees never own a named branch.
            if not worktree.detached:
                branch_name = f"worktree/{worktree.worktree_id}"
                self._run_git("branch", "-D", branch_name, check=False)
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"删除 worktree 失败: {exc.stderr}") from exc

    def merge_suggestion(self, worktree: WorktreeInfo) -> str:
        """生成合并建议（用户手动执行）。

        不自动合并，只返回命令供用户确认执行。

        Args:
            worktree: WorktreeInfo

        Returns:
            合并命令建议
        """
        if worktree.detached:
            return "独立快照工作区没有命名分支；请使用 integrate_agent 验证并回收新增补丁。"
        branch_name = f"worktree/{worktree.worktree_id}"
        if self.check_dirty(worktree):
            return (
                "验证已通过，但 worktree 仍有未提交改动，不能直接合并。\n"
                f"请先检查并提交: git -C {worktree.path} status --short\n"
                "提交完成后再执行合并。"
            )
        if not self.has_commits(worktree):
            return "验证已通过，但 worktree 分支没有新提交，无需执行 git merge。"
        return (
            f"验证通过！建议合并步骤：\n"
            f"1. 切换到目标分支: git checkout {worktree.base_branch}\n"
            f"2. 合并改动: git merge {branch_name}\n"
            f"3. 推送（如需要）: git push\n"
            f"4. 清理 worktree: 使用 /loop clean 或手动 git worktree remove"
        )
