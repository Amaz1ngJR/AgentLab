"""Immutable final-file review, with an index independent of the staging area."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.util.redact import redact


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    path: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    text: str


@dataclass(frozen=True)
class Candidate:
    root: Path
    head: str
    index: str
    tree: str
    base: str
    chunks: tuple[Chunk, ...]
    gaps: tuple[str, ...]
    paths: tuple[str, ...]


_HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', re.M)
_DIFF = ('diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--no-color')
_MAX_BYTES = 2 * 1024 * 1024
_SECRET = re.compile(r'(?i)(?:-----BEGIN [\w ]*PRIVATE KEY|gh[pousr]_[\w-]{12,}|github_pat_|'
                     r'AKIA[A-Z0-9]{16}|sk-[\w-]{20,}|\w+://[^\s/]+:[^\s/]+@|'
                     r'''\b(?:password|passwd|secret|(?:access_|refresh_)?token|access_key)["']?\s*[:=]\s*["']?[^\s"']{6,})''')

# Ignore cancellation primitives only in unquoted code. Never mask a literal
# assigned to a credential field, including a typed field with an initializer.
_CANCEL_TOKEN = re.compile(r'\btoken[ \t]*(?:=[ \t]*CancelToken[ \t]*\('
                           r'|:[ \t]*CancelToken\b(?=[ \t]*(?:[,)]|$|=[ \t]*field\()))', re.M)


def has_sensitive_text(text, pattern=_SECRET):
    return redact(text) != text or bool(pattern.search(_CANCEL_TOKEN.sub('cancel_handle(', text)))


def _git(root, *args, index=None, data=None):
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_LITERAL_PATHSPECS': '1'}
    for name in ('GIT_INDEX_FILE', 'GIT_DIR', 'GIT_WORK_TREE'):
        env.pop(name, None)
    if index:
        env['GIT_INDEX_FILE'] = str(index)
    return subprocess.run(['git', '-c', 'core.fsmonitor=false', *args], cwd=root, env=env,
                          input=data, capture_output=True, check=True, timeout=30).stdout


def _safe_path(name):
    return (redact(name) == name and not any(ord(c) < 32 or c in '\\:' for c in name)
            and not any(p in ('', '.', '..', '.ssh', '.git', '.aws', '.agentlab', '.npmrc', '.netrc',
                              'credentials.json', 'id_rsa', 'id_ed25519') or p.startswith('.env')
                        or p.endswith(('.pem', '.key', '.p12', '.pfx')) for p in name.lower().split('/')))


def _safe_text(content):
    if len(content) > _MAX_BYTES or b'\0' in content:
        return False
    try:
        text = content.decode()
    except UnicodeError:
        return False
    return not has_sensitive_text(text)


def _changed_blob(root, path, base, key):
    """Preflight both sides before copying the working blob to the object store."""
    if not _safe_path(path):
        return None
    file = root / path
    for component in (*reversed(file.parents), file):
        if not component.is_relative_to(root):
            continue
        try:
            info = component.lstat()
        except FileNotFoundError:
            break
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return None
    old = _git(root, 'ls-tree', '-z', base, '--', path)
    previous = None
    if old:
        mode, kind, previous = old.split(b'\t', 1)[0].split()
        if (mode not in (b'100644', b'100755') or int(_git(root, 'cat-file', '-s', previous)) > _MAX_BYTES
                or not _safe_text(_git(root, 'cat-file', 'blob', previous))):
            return None
    if not file.exists():
        return b'0 ' + b'0' * len(base) + b'\t' + key + b'\0' if old else b''
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
        return None
    data = file.read_bytes()
    if not _safe_text(data):
        return None
    new_mode = b'100755' if info.st_mode & stat.S_IXUSR else b'100644'
    if old and os.name == 'nt':
        new_mode = mode
    oid = _git(root, 'hash-object', '-w', '--stdin', data=data).strip()
    if previous == oid and mode == new_mode:
        return b''
    return new_mode + b' ' + oid + b'\t' + key + b'\0'


def _freeze(root, base):
    head = _git(root, 'rev-parse', 'HEAD').decode().strip()
    if _git(root, 'ls-files', '-u', '-z'):
        raise ValueError('conflicted_index')
    if any(row and (row[:1].islower() or row.startswith(b'S '))
           for row in _git(root, 'ls-files', '-v', '-z').split(b'\0')):
        raise ValueError('hidden_index_entries')
    index = hashlib.sha256(_git(root, 'ls-files', '--stage', '-z')).hexdigest()
    # Include index-only additions, ignored-after-staging files and final deletions.
    changed = _git(root, 'diff-index', '--ignore-submodules=none', '--no-renames', '--name-only', '-z', base)
    other = _git(root, 'ls-files', '-oz', '--exclude-standard')
    gaps, paths, updates = [], [], []
    for key in sorted(set((changed + other).split(b'\0')) - {b''}):
        if key.startswith((b'data/worktrees/', b'.agentlab/')):
            continue
        try:
            path = key.decode()
        except UnicodeError:
            gaps.append('invalid_path')
            continue
        update = _changed_blob(root, path, base, key) if len(paths) < 50 else None
        if update is None:
            gaps.append(redact(path))
        elif update:
            updates.append(update)
            paths.append(path)
    with tempfile.TemporaryDirectory() as folder:
        temp = Path(folder) / 'index'
        _git(root, 'read-tree', base, index=temp)
        if updates:
            _git(root, 'update-index', '-z', '--index-info', data=b''.join(updates), index=temp)
        tree = _git(root, 'write-tree', index=temp).decode().strip()
    return head, index, tree, tuple(gaps), tuple(paths)


def build_chunks(root, base, tree, paths, gaps):
    for path in paths:
        diff = _git(root, *_DIFF, '--unified=3', base, tree, '--', path).decode()
        matches = list(_HUNK.finditer(diff))
        if not matches:
            gaps.append(path)
        for i, match in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(diff)
            text = diff[match.start():end]
            key = hashlib.sha256((path + '\0' + text).encode()).hexdigest()[:20]
            yield Chunk('h_' + key, path, *map(int, match.groups('1')), text)


def capture(root: Path, base: str | None = None) -> Candidate:
    root = root.resolve()
    if _git(root, 'rev-parse', '--show-prefix').strip():
        raise ValueError('repository_root_required')
    initial = base is None
    base = base or _git(root, 'rev-parse', 'HEAD^{tree}').decode().strip()
    head, index, tree, gaps, paths = _freeze(root, base)
    if initial and _git(root, 'rev-parse', head + '^{tree}').decode().strip() != base:
        raise ValueError('workspace_changed')
    missing = list(gaps)
    chunks = tuple(build_chunks(root, base, tree, paths, missing))
    candidate = Candidate(root, head, index, tree, base, chunks, tuple(missing), paths)
    assert_unchanged(candidate)
    return candidate


def assert_unchanged(candidate: Candidate):
    head, index, tree, gaps, paths = _freeze(candidate.root, candidate.base)
    if ((head, index, tree, paths) != (candidate.head, candidate.index, candidate.tree, candidate.paths)
            or not set(gaps).issubset(candidate.gaps)):
        raise ValueError('workspace_changed')


def delivery(candidate: Candidate, start_tree: str) -> dict:
    args = (*_DIFF, '--binary', start_tree, candidate.tree)
    data = _git(candidate.root, *args)
    names = _git(candidate.root, *_DIFF, '--name-only', '-z', start_tree, candidate.tree)
    return {'paths': names.decode().split('\0')[:-1], 'sha256': hashlib.sha256(data).hexdigest(),
            'reproduce': 'git ' + ' '.join(args)}
