"""Keep each task and its Git worktree under .multiagents."""

from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from textwrap import shorten
from typing import ContextManager, Iterator

from . import Problem, run

# A worker can edit repository hooks that would run outside its sandbox.
_INTERNAL = ("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", "-c", "submodule.recurse=false")
# The user's own merge settings could refuse a merge or hide a conflict.
_MERGE = ("merge", "--ff", "--no-verify-signatures", "--no-rerere-autoupdate")
_UNMERGED = ("diff", "--name-only", "--diff-filter=U")


def git(folder: Path, *arguments: str, stdin: str = "") -> str:
    result = run("git", "-c", "core.quotePath=false", *arguments, folder=folder, stdin=stdin)
    if result.returncode:
        raise _failure(result)
    return result.stdout.rstrip("\n")


def _failure(result: subprocess.CompletedProcess[str]) -> Problem:
    return Problem(result.stderr.strip() or result.stdout.strip() or "Git failed.")


def repository() -> Path:
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel"))
    task = root.parent
    if root.name == "tree" and task.name.isdecimal() and task.parent.name == ".multiagents":
        root = root.parents[2]
    # A cloned repository must not bring its own task records.
    if git(root, "ls-files", "--", ".multiagents"):
        raise Problem("This repository tracks a .multiagents folder. Remove it from Git first.")
    return root


def _reserve(repo: Path) -> int:
    folder = repo / ".multiagents"
    folder.mkdir(exist_ok=True)
    # A lead that started in a subfolder keeps its task files there.
    for place in (folder, Path.cwd() / ".multiagents"):
        if place.is_dir() and not (place / ".gitignore").exists():
            (place / ".gitignore").write_text("*\n", encoding="utf-8")
    branches = git(repo, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/heads/ma").splitlines()
    names = [path.name for path in folder.iterdir()]
    names.extend(branch.partition("-")[0] for branch in branches)
    number = max((int(name) for name in names if name.isdecimal()), default=0) + 1
    while True:
        try:
            (folder / str(number)).mkdir()
            return number
        except FileExistsError:
            number += 1


def create(repo: Path, spec: str) -> Task:
    if run("git", "rev-parse", "--verify", "--quiet", "HEAD", folder=repo).returncode:
        raise Problem("Make an initial commit before starting a task.")
    base = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if base == "HEAD":
        raise Problem("Switch to a branch before starting a task.")
    git(repo, "var", "GIT_COMMITTER_IDENT")
    line = spec.strip().splitlines()[0].lstrip("#-*> \t")
    title = shorten(line, 72, placeholder="", break_on_hyphens=False) or "Task"
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower())[:40].strip("-") or "task"
    number = _reserve(repo)
    task = Task(repo, number, title, base, f"ma/{number}-{slug}")
    try:
        (task.folder / "spec.md").write_text(spec, encoding="utf-8")
        git(repo, *_INTERNAL, "worktree", "add", "-b", task.branch, str(task.tree), "HEAD")
    except (Problem, OSError):
        shutil.rmtree(task.folder)
        raise
    task.save()
    return task


def find(repo: Path, number: int) -> Task:
    path = repo / ".multiagents" / str(number) / "task.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        record["rounds"] = [Round(**entry) for entry in record["rounds"]]
        task = Task(repo, number, **record)
        if not re.fullmatch(rf"ma/{number}-[a-z0-9-]+", task.branch):
            raise Problem(f"Check the branch name in {path}.")
        return task
    except FileNotFoundError as error:
        raise Problem(f"Task {number} does not exist. Check the task number.") from error
    except (ValueError, TypeError, KeyError, OSError) as error:
        raise Problem(f"Check the task record at {path}: {error}") from error


def all_tasks(repo: Path) -> list[Task]:
    records = (repo / ".multiagents").glob("*/task.json")
    numbers = (int(path.parent.name) for path in records if path.parent.name.isdecimal())
    return [find(repo, number) for number in sorted(numbers)]


class _Busy(Problem):
    """Another process holds the lock."""


@contextmanager
def _lock(path: Path, busy: str) -> Iterator[None]:
    with path.open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise _Busy(busy) from error
            raise Problem(f"Cannot lock {path}: {error}") from error
        yield


@dataclass
class Round:
    role: str
    provider: str
    model: str
    session: str
    seconds: int = 0
    tokens: int = 0
    error: str = "interrupted"
    verdict: str = ""


@dataclass
class Task:
    repo: Path
    number: int
    title: str
    base: str
    branch: str
    state: str = "open"
    rounds: list[Round] = field(default_factory=list)
    review: str = ""
    network: bool = False

    @property
    def folder(self) -> Path:
        return self.repo / ".multiagents" / str(self.number)

    @property
    def tree(self) -> Path:
        return self.folder / "tree"

    @property
    def spec(self) -> str:
        return (self.folder / "spec.md").read_text(encoding="utf-8")

    def save(self) -> None:
        record = {name: value for name, value in vars(self).items() if name not in ("repo", "number")}
        temporary = self.folder / "task.json.tmp"
        text = json.dumps(record, ensure_ascii=False, indent=2, default=vars)
        temporary.write_text(text + "\n", encoding="utf-8")
        temporary.replace(self.folder / "task.json")

    def add_feedback(self, text: str) -> None:
        with (self.folder / "spec.md").open("a", encoding="utf-8") as stream:
            stream.write(f"\n\n## Feedback\n\n{text}\n")

    def lock(self) -> ContextManager[None]:
        return _lock(self.folder / "lock", f"Wait for task {self.number} to finish running.")

    def running(self) -> bool:
        try:
            with self.lock():
                return False
        except _Busy:
            return True

    def _git(self, *arguments: str) -> str:
        # Without the worktree link Git would walk up to the main checkout.
        if self.tree.is_symlink() or not (self.tree / ".git").is_file():
            raise Problem(f"{self.tree} is no longer a Git worktree. Move the folder away and try again.")
        return git(self.tree, *_INTERNAL, *arguments)

    def head(self) -> str:
        return self._git("rev-parse", "HEAD")

    def conflicts(self) -> list[str]:
        return self._git(*_UNMERGED).splitlines()

    def commit(self, message: str, *, add: bool = True, check: bool = True) -> None:
        self._check_branch()
        merging = (self.tree / self._git("rev-parse", "--git-path", "MERGE_HEAD")).exists()
        if merging and check:
            self._check_markers()
        if add:
            self._git("add", "-A")
        # In a merge, what is new on the base branch is not the worker's.
        staged = self._git("diff-index", "--cached", "--ignore-submodules=none", "-z",
                           "MERGE_HEAD" if merging else "HEAD")
        if check:
            self._check_nested_repositories(staged)
        if staged or merging:
            self._git("commit", "-m", message)

    def _check_nested_repositories(self, staged: str) -> None:
        fields = staged.split("\0")
        folders = [path for header, path in zip(fields[::2], fields[1::2])
                   if " 160000 " in header and not header.startswith(":160000")]
        if not folders:
            return
        self._git("--literal-pathspecs", "rm", "--cached", "-f", "--", *folders)
        paths = ", ".join(f"{folder}/.git" for folder in folders)
        feedback = shlex.quote(f"delete {paths}")
        raise Problem("To save the files inside nested repositories, run "
                      f"multiagents fix {self.number} {feedback}.")

    def _check_branch(self) -> None:
        if self._git("branch", "--show-current") != self.branch:
            raise Problem(f"Switch {self.tree} back to branch {self.branch}.")

    def _check_checkout(self) -> None:
        if git(self.repo, "rev-parse", "--abbrev-ref", "HEAD") != self.base:
            raise Problem(f"Switch to {self.base} before accepting task {self.number}.")
        if git(self.repo, "status", "--porcelain", "--untracked-files=no"):
            raise Problem("Commit or stash tracked changes before accepting the task.")

    def _check_markers(self) -> None:
        files = self._git("diff", "HEAD", "--name-only", "-G", "^(<{7,}|>{7,}) ").splitlines()
        if files:
            raise self._conflict(files)

    def restore(self, commit: str) -> None:
        self._git("checkout", "-f", "-B", self.branch, commit)
        self._git("clean", "-ffd")

    def changes(self) -> str:
        return git(self.repo, "diff", "--stat=100", "--ignore-submodules=none", f"{self.base}...{self.branch}", "--")

    def reload(self) -> None:
        # Another command may have changed the record before this one got the lock.
        vars(self).update(vars(find(self.repo, self.number)))
        if self.state != "open":
            raise Problem(f"Task {self.number} is already {self.state}.")
        if not self.tree.exists():
            git(self.repo, *_INTERNAL, "worktree", "add", "--force", str(self.tree), self.branch)
        self._check_branch()

    def commit_staged(self) -> None:
        files = self.conflicts()
        if files:
            raise self._conflict(files)
        changed = self._git("ls-files", "--others", "--modified", "--exclude-standard", "--directory",
                            "--no-empty-directory")
        if changed:
            names = ", ".join(changed.splitlines())
            raise Problem(f"Unstaged changes in {self.tree}: {names}. "
                          "Undo them or git add them, then try again.")
        self.commit(self.title, add=False)

    def accept(self, message: str = "") -> str:
        with self.lock(), _lock(self.repo / ".multiagents" / "lock", "Wait for the other accept to finish."):
            self.reload()
            self.commit_staged()
            self._check_checkout()
            self._merge_base()
            if not self.changes():
                raise Problem(f"Task {self.number} has no changes to accept. Edit or drop it.")
            # The user may have switched branches during the merge.
            self._check_checkout()
            git(self.repo, *_MERGE, "--ff-only", "--squash", self.branch)
            self._commit_squash(message or self.title)
            commit = git(self.repo, "rev-parse", "--short", "HEAD")
            self._finish("accepted")
            return commit

    def _merge_base(self) -> None:
        # A conflict belongs in the task's folder, not in the user's checkout.
        merge = run("git", *_INTERNAL, *_MERGE, "--no-edit", self.base, folder=self.tree)
        files = self.conflicts()
        if files:
            raise self._conflict(files)
        if merge.returncode:
            raise _failure(merge)

    def _commit_squash(self, message: str) -> None:
        # Added files go first: one of them can stand where a deleted file was.
        changed = [git(self.repo, "diff", "--cached", "--ignore-submodules=none", "--no-renames",
                       "--name-only", "-z", f"--diff-filter={kind}")
                   for kind in "Aa"]
        try:
            git(self.repo, "commit", "-m", message)
        except BaseException:
            for paths in filter(None, changed):
                git(self.repo, "--literal-pathspecs", "restore", "--source=HEAD", "--staged",
                    "--worktree", "--pathspec-from-file=-", "--pathspec-file-nul", stdin=paths)
            # Otherwise Git offers the squash message for the user's next commit.
            git(self.repo, "reset", "--quiet")
            raise

    def _conflict(self, files: list[str]) -> Problem:
        paths = ", ".join(dict.fromkeys(files))
        return Problem(f'Conflicts in {paths}. Run multiagents fix {self.number} "resolve the merge conflicts" '
                       f'or resolve them in {self.tree} and git add the files, then try again.')

    def drop(self) -> str:
        with self.lock():
            self.reload()
            self.commit(self.title, check=False)
            commit = self.head()
            self._finish("dropped")
            return f"git branch {self.branch} {commit}"

    def _finish(self, state: str) -> None:
        self.state = state
        self.save()
        run("git", *_INTERNAL, "worktree", "remove", "--force", str(self.tree), folder=self.repo)
        run("git", *_INTERNAL, "branch", "-D", self.branch, folder=self.repo)
