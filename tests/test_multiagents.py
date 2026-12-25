"""Exercise the installed-style CLI in isolated git repositories."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The fake programs use POSIX scripts")
ROOT = Path(__file__).resolve().parents[1]
PYTHON = shutil.which(os.environ.get("MULTIAGENTS_PYTHON") or sys.executable)
LIVE = os.environ.get("MULTIAGENTS_LIVE")
BRANCH = "ma/1-change-greeting"


class Team:
    def __init__(self, home: Path) -> None:
        self.repo = home / "repo"
        self.repo.mkdir()
        self.folder = self.repo / ".multiagents" / "1"
        self.tree = self.folder / "tree"
        self.log = home / "calls"
        self.config = home / "config"
        self.timeout = 15
        self.env = dict(HOME=str(home), MULTIAGENTS_HOME=str(self.config), CODEX_HOME=str(home / "codex-home"),
                        PATH=f"{home}:{os.defpath}", FAKE_LOG=str(self.log), FAKE_REVIEW="Looks good.\nVERDICT: PASS.",
                        FAKE_CODER=r'Path("hello").write_text("Hi\n", encoding="utf-8")',
                        GIT_CONFIG_NOSYSTEM="1", PYTHONUTF8="1")

    def command(self, *args: str, stdin: str = "", code: int = 0, folder: Path | None = None) -> str:
        result = subprocess.run(args, cwd=folder or self.repo, env=self.env, input=stdin,
                                encoding="utf-8", errors="replace", capture_output=True, timeout=self.timeout)
        output = result.stdout + result.stderr
        assert result.returncode == code, output
        return output.strip()

    def run(self, *args: str, stdin: str = "", code: int = 0, folder: Path | None = None) -> str:
        output = self.command(PYTHON, str(ROOT / "multiagents"), *args, stdin=stdin, code=code, folder=folder)
        assert "Traceback" not in output
        return output

    def git(self, *args: str) -> str:
        return self.command("git", *args)

    def after_git(self, pattern: str, command: str) -> Path:
        wrapper = self.repo.parent / "git"
        real_git = shutil.which("git", path=os.defpath)
        assert real_git
        wrapper.write_text(f'#!/bin/sh\nreal_git={shlex.quote(real_git)}\n'
                           '"$real_git" "$@" || exit\n'
                           f'case "$*" in {pattern}) {command};; esac\n', encoding="utf-8")
        wrapper.chmod(0o755)
        return wrapper

    def stage_submodule(self, *, ignore: bool = False) -> None:
        modules = '[submodule "lib"]\n\tpath = lib\n\turl = ../lib\n'
        if ignore:
            modules += "\tignore = all\n"
        (self.repo / ".gitmodules").write_text(modules, encoding="utf-8")
        self.git("config", "submodule.lib.url", "../lib")
        self.git("add", ".gitmodules")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.git('rev-parse', 'HEAD')},lib")
        (self.repo / "lib").mkdir()

    def rounds(self) -> list[dict]:
        return json.loads((self.folder / "task.json").read_text(encoding="utf-8"))["rounds"]

    def turns(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def team(tmp_path: Path) -> Team:
    team = Team(tmp_path)
    fake = Path(__file__).with_name("fake_worker.py").read_text(encoding="utf-8")
    for name in ("codex", "agy", "security"):
        program = tmp_path / name
        program.write_text(f"#!{sys.executable}\n" + fake, encoding="utf-8")
        program.chmod(0o755)
    team.git("init", "-b", "main")
    team.git("config", "user.name", "Test")
    team.git("config", "user.email", "test@example.org")
    (team.repo / "hello").write_text("Hello\n", encoding="utf-8")
    team.git("add", "hello")
    team.git("commit", "-m", "Initial")
    return team


def test_missing_identity_stops_before_task_creation(team: Team) -> None:
    team.git("config", "user.useConfigOnly", "true")
    team.git("config", "--unset", "user.email")
    assert "user.email" in team.run("run", "Change greeting", code=1)
    assert not team.log.exists() and not team.folder.parent.exists()


@pytest.mark.parametrize("base", ["main", "fix(auth)"])
def test_run_isolates_the_change_and_reports_both_rounds(team: Team, base: str) -> None:
    team.git("switch", "-C", base)
    head = team.git("rev-parse", "HEAD")
    output = team.run("run", "Change greeting")
    coder, reviewer = team.turns()
    assert (coder["name"], reviewer["name"]) == ("codex", "agy")
    assert reviewer["stdin"].endswith("# Task\n\nChange greeting")
    assert Path(coder["cwd"]) == Path(reviewer["cwd"]) == team.tree
    assert "workspace-write" in coder["argv"] and "--sandbox" in reviewer["argv"]
    assert f"write_file({team.tree / '.agents'})" in " ".join(reviewer["argv"]).partition('"deny"')[2]
    assert team.git("show", f"{BRANCH}:hello") == "Hi"
    assert team.git("rev-parse", "HEAD") == head
    assert team.git("branch", "--show-current") == base
    assert not team.git("status", "--porcelain")
    summary = " ".join(output.split())
    assert "Task 1: Change greeting" in summary
    assert "coder codex done" in summary and "reviewer antigravity approved" in summary
    assert "hello |" in summary and "1 file changed" in summary
    assert "codex says: Changed the greeting. antigravity says: Looks good." in summary
    assert f"files {team.tree}" in summary
    command = output.split("diff    ", 1)[1].splitlines()[0]
    assert command == f"git diff {shlex.quote(f'{base}...{BRANCH}')}"
    assert "+Hi" in team.command("sh", "-c", command)
    assert f"{shlex.quote(base)}...HEAD" in reviewer["stdin"]
    assert output.splitlines()[-3:] == [
        "accept  multiagents accept 1",
        "fix     multiagents fix 1 < FEEDBACK.md",
        "drop    multiagents drop 1",
    ]
    assert "Looking at the code." not in output
    assert [turn["tokens"] for turn in team.rounds()] == [500, 1500]


def test_review_with_submodule_recursion_enabled(team: Team) -> None:
    team.stage_submodule()
    team.git("commit", "-m", "Add submodule")
    team.git("config", "submodule.recurse", "true")
    output = team.run("run", "Change greeting")
    assert "reviewer antigravity approved" in " ".join(output.split())
    assert "1 file changed" in output


def test_removing_an_ignored_submodule_can_be_retried_after_hook_failure(team: Team) -> None:
    team.stage_submodule(ignore=True)
    team.git("commit", "-m", "Add submodule")
    team.env["FAKE_CODER"] = 'Path("lib").rmdir()'
    output = team.run("run", "Remove submodule")
    assert "lib |" in " ".join(output.split())

    hook = team.repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    team.run("accept", "1", code=1)
    assert not team.git("diff", "--cached", "--ignore-submodules=none", "--name-only")
    assert not (team.repo / ".git/SQUASH_MSG").exists()
    assert (team.repo / "lib").is_dir()
    hook.unlink()
    assert "1 file changed" in team.run("accept", "1")
    assert not team.git("ls-files", "--", "lib")

    team.env["FAKE_CODER"] = 'subprocess.run(["git", "clone", ".", "lib"], check=True)'
    assert "delete lib/.git" in team.run("run", "Create nested repository", code=1)


@pytest.mark.parametrize("bare", [False, True])
def test_run_from_subfolder_of_linked_worktree(team: Team, bare: bool) -> None:
    main = team.repo
    if bare:
        main = shutil.copytree(team.repo / ".git", team.repo.parent / "project.git")
        team.git("-C", str(main), "config", "core.bare", "true")
    linked = team.repo.parent / "linked"
    team.git("-C", str(main), "worktree", "add", str(linked))
    folder = linked / "src"
    (folder / ".multiagents").mkdir(parents=True)
    (folder / ".multiagents/task.md").touch()
    output = team.run("run", "Change greeting", folder=folder)
    tree = Path(output.split("files   ", 1)[1].splitlines()[0])
    assert tree == linked / ".multiagents/1/tree" and tree.is_dir()
    assert not team.git("-C", str(linked), "status", "--porcelain")
    arguments = team.turns()[1]["argv"]
    settings = json.loads(arguments[arguments.index("--settings") + 1])
    allow = settings["permissions"]["allow"]
    assert f"read_file({main})" in allow
    assert f"read_file({main.parent})" not in allow


def test_reviewer_failure_keeps_the_coders_change_and_message(team: Team) -> None:
    team.env["FAKE_REVIEW_CODE"] = 'env["FAKE_ERROR"] = "Quota exhausted"'
    output = team.run("run", "Change greeting", code=1)
    assert "Quota exhausted" in output and "Changed the greeting." in output
    assert "antigravity says:" not in output
    assert "review  multiagents review 1 --with ANOTHER PROVIDER" in output
    assert "accept  multiagents accept 1" in output
    assert team.git("show", f"{BRANCH}:hello") == "Hi"
    assert " ".join(team.run("status").split()) == "1 failed Change greeting"

    del team.env["FAKE_REVIEW_CODE"]
    output = team.run("review", "1", "--with", "codex:alternate")
    repeated, = team.turns()[2:]
    assert "codex says:\nLooks good." in output and "Changed the greeting." not in output
    assert "ANOTHER PROVIDER" not in output
    assert "approved" in team.run("status")
    team.run("fix", "1", "Shorten it")
    for reviewer in (repeated, team.turns()[-1]):
        assert reviewer["name"] == "codex" and "alternate" in reviewer["argv"]
        assert reviewer["stdin"].startswith("You are the reviewer")


def test_review_checks_provider_before_committing(team: Team) -> None:
    team.run("run", "Change greeting", "--review", "none")
    (team.tree / "extra").touch()
    team.git("-C", str(team.tree), "add", "extra")
    team.env["FAKE_SIGNED_OUT"] = "codex"
    assert "sign in to Codex" in team.run("review", "1", "--with", "codex", code=1)
    assert team.git("-C", str(team.tree), "diff", "--cached", "--name-only") == "extra"
    assert len(team.turns()) == 1


def test_review_preserves_manual_edits(team: Team) -> None:
    team.run("run", "Change greeting", "--review", "none")
    greeting = team.tree / "hello"
    greeting.write_text("Hey\n", encoding="utf-8")
    assert "Unstaged changes" in team.run("review", "1", "--with", "codex", code=1)
    assert len(team.turns()) == 1
    assert greeting.read_text(encoding="utf-8") == "Hey\n"
    team.git("-C", str(team.tree), "add", "hello")
    team.env["FAKE_REVIEW_CODE"] = 'Path("hello").unlink()'
    assert "approved" in team.run("review", "1", "--with", "codex")
    assert greeting.read_text(encoding="utf-8") == "Hey\n"
    team.run("accept", "1")
    assert team.git("show", "main:hello") == "Hey"


def test_failed_review_offers_another_reviewer(team: Team) -> None:
    team.run("run", "Change greeting", "--network", "--review", "none")
    team.env["FAKE_ERROR"] = "Quota exhausted"
    output = team.run("review", "1", "--with", "codex", code=1)
    assert "sandbox_workspace_write.network_access=true" in team.turns()[-1]["argv"]
    assert "review  multiagents review 1 --with ANOTHER PROVIDER" in output
    assert "accept  multiagents accept 1" in output and "next    " not in output


@pytest.mark.parametrize("minutes", ["0", "nan", "inf"])
def test_minutes_must_be_positive_and_finite(team: Team, minutes: str) -> None:
    for command in (["run", "Change greeting"], ["review", "1", "--with", "codex"]):
        assert "positive finite" in team.run(*command, "--minutes", minutes, code=2)


def test_codex_commentary_is_not_a_review(team: Team) -> None:
    team.env["FAKE_REVIEW"] = ""
    output = team.run("run", "Change greeting", "--review", "codex", code=1)
    assert "finished without a final message" in output


def test_reviewer_changes_are_thrown_away(team: Team) -> None:
    team.env["FAKE_REVIEW_CODE"] = """
Path("hello").write_text("Committed", encoding="utf-8")
subprocess.run(["git", "commit", "-am", "Review"], check=True, stdout=subprocess.DEVNULL)
subprocess.run(["git", "clone", ".", "copy"], check=True, stdout=subprocess.DEVNULL)
Path("hello").unlink()
Path("extra").touch()
"""
    assert "approved" in team.run("run", "Change greeting")
    assert team.git("rev-list", "--count", f"main..{BRANCH}") == "1"
    assert not team.git("-C", str(team.tree), "status", "--porcelain")


def test_stdin_requires_a_spec_and_supports_unicode(team: Team) -> None:
    assert "multiagents run" in team.run("run", stdin="  \n", code=1)
    assert "Привіт" in team.run("run", stdin="Привіт\n\nFull description")
    assert "Full description" in team.turns()[0]["stdin"]
    assert team.git("rev-parse", "--verify", "refs/heads/ma/1-task")


@pytest.mark.parametrize("provider,session", [("codex", "01a2-codex"), ("antigravity", "3f7a-agy")])
def test_fix_resumes_and_shares_feedback(team: Team, provider: str, session: str) -> None:
    team.run("run", "Change greeting", "--with", provider)
    team.run("fix", "1", stdin="Make it shorter")
    coder, reviewer = team.turns()[-2:]
    assert session in coder["argv"]
    assert all("Make it shorter" in turn["stdin"] for turn in (coder, reviewer))
    assert team.rounds()[2]["tokens"] == (500 if provider == "codex" else 1500)


@pytest.mark.parametrize("enable_on", ["run", "fix"])
def test_fix_keeps_network_access_for_both_workers(team: Team, enable_on: str) -> None:
    option = "sandbox_workspace_write.network_access=true"
    options = ["--network"] if enable_on == "run" else []
    team.run("run", "Change greeting", "--review", "codex", *options)
    if enable_on == "fix":
        assert all(option not in turn["argv"] for turn in team.turns())
        team.run("fix", "1", "Try again", "--network")
    previous = len(team.turns())
    team.run("fix", "1", "Shorten it")
    coder, reviewer = team.turns()[previous:]
    assert option in coder["argv"] and option in reviewer["argv"]


def test_fix_remembers_review_overrides(team: Team) -> None:
    team.run("run", "Change greeting", "--review", "none")
    team.run("fix", "1", "Shorten it")
    assert len(team.turns()) == 2
    team.run("fix", "1", "Try again", "--review", "codex")
    team.run("fix", "1", "Finish")
    assert [turn["name"] for turn in team.turns()[2:]] == ["codex"] * 4


def test_empty_task_skips_review(team: Team) -> None:
    team.env["FAKE_CODER"] = ""
    output = team.run("run", "Inspect greeting")
    assert "No files changed." in output
    assert "multiagents accept" not in output
    assert output.endswith("fix     multiagents fix 1 < FEEDBACK.md\ndrop    multiagents drop 1")
    assert "no changes to review" in team.run("review", "1", "--with", "codex", code=1)
    assert len(team.turns()) == 1


def test_handoff_starts_fresh_with_the_whole_task(team: Team) -> None:
    team.run("run", "Change greeting\nKeep punctuation")
    team.run("fix", "1", "--with", "antigravity", "Use French")
    coder = team.turns()[-2]
    assert coder["name"] == "agy" and "--conversation" not in coder["argv"]
    assert all(phrase in coder["stdin"] for phrase in ("Change greeting", "Keep punctuation", "Use French"))


def test_failure_keeps_partial_work_and_skips_review(team: Team) -> None:
    team.env["FAKE_ERROR"] = "Quota exhausted"
    output = team.run("run", "Change greeting", code=1)
    assert "Quota exhausted" in output
    assert output.endswith('next    multiagents fix 1 "continue" [--with ANOTHER PROVIDER]')
    assert team.git("show", f"{BRANCH}:hello") == "Hi"
    assert len(team.turns()) == 1
    del team.env["FAKE_ERROR"]
    team.run("fix", "1", "continue")
    coder = team.turns()[1]
    assert "01a2-codex" in coder["argv"]
    assert "Change greeting" in coder["stdin"]


def test_interrupted_run_keeps_provider_and_whole_task(team: Team) -> None:
    coder = team.env["FAKE_CODER"]
    team.env["FAKE_CODER"] = """
import signal, time
Path("half").touch()
os.kill(os.getppid(), signal.SIGTERM)
time.sleep(10)
"""
    team.run("run", "Change greeting\nKeep punctuation", "--with", "antigravity",
             "--review", "none", code=128 + signal.SIGTERM)
    assert "failed" in team.run("status")
    assert "half." in team.run("accept", "1", code=1)
    first, = team.rounds()
    assert first["error"] == "interrupted" and first["seconds"] == first["tokens"] == 0
    team.env["FAKE_CODER"] = coder
    team.run("fix", "1", "Continue")
    _, retry = team.turns()
    assert retry["name"] == "agy" and "--conversation" not in retry["argv"]
    assert "Change greeting\nKeep punctuation" in retry["stdin"] and "Continue" in retry["stdin"]


def test_nohup_keeps_the_task_running(team: Team) -> None:
    team.env["FAKE_CODER"] = "import signal\nos.kill(os.getppid(), signal.SIGHUP)"
    team.command("nohup", PYTHON, str(ROOT / "multiagents"), "run", "Change greeting", "--review", "none")


def test_failure_before_events_reports_stderr(team: Team) -> None:
    team.env["FAKE_CODER"] = 'sys.exit("Cannot load settings")'
    assert "Cannot load settings" in team.run("run", "Change greeting", code=1)


def test_denied_action_continues_antigravity_once(team: Team) -> None:
    team.env["FAKE_DENY"] = "1"
    output = team.run("run", "Change greeting", "--with", "antigravity", "--review", "none")
    first, retry = team.turns()
    assert "--conversation" not in first["argv"]
    assert {"--conversation", "3f7a-agy"} <= set(retry["argv"])
    assert "coder antigravity done" in " ".join(output.split())
    assert len(team.rounds()) == 1


def test_timeout_stops_the_whole_process_group(team: Team) -> None:
    import fcntl

    team.env["FAKE_CODER"] = """
subprocess.run([sys.executable, "-c", '''
import fcntl, time
with open("child", "w", encoding="utf-8") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    lock.write("ready")
    lock.flush()
    time.sleep(10)
'''], check=True)
"""
    started = time.monotonic()
    team.run("run", "Wait", "--minutes", "0.02", code=1)
    assert time.monotonic() - started < 8
    with (team.tree / "child").open(encoding="utf-8") as lock:
        assert lock.read() == "ready"
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("options,title", [((), "Change greeting"), (("-m", "Shorter"), "Shorter")])
def test_accept_squashes_including_manual_edits(team: Team, options: tuple[str, ...], title: str) -> None:
    team.run("run", "Change greeting")
    (team.tree / "extra").touch()
    assert f"Unstaged changes in {team.tree}: extra." in team.run("accept", "1", code=1)
    team.git("-C", str(team.tree), "add", "extra")
    (team.tree / "hello").write_text("Hey\n", encoding="utf-8")
    assert f"Unstaged changes in {team.tree}: hello." in team.run("accept", "1", code=1)
    assert team.git("show", "main:hello") == "Hello"
    team.git("-C", str(team.tree), "add", "hello")
    # An editor writes a file right after accept has looked at the worktree.
    team.after_git("*--modified*", f"touch {shlex.quote(str(team.tree / 'late'))}")
    output = team.run("accept", "1", *options)
    commit = team.git("rev-parse", "--short", "HEAD")
    assert output == f"Task 1 merged into main as {commit}: 2 files changed, 1 insertion(+), 1 deletion(-)"
    assert team.git("log", "main", "--format=%s") == f"{title}\nInitial"
    assert team.git("show", "main:hello") == "Hey"
    assert not team.git("ls-tree", "main", "--", "late")
    assert (team.repo / "extra").exists()
    assert not team.tree.exists() and not team.git("branch", "--list", BRANCH)
    assert team.run("status") == "No open tasks."


def test_concurrent_accepts_keep_commits_separate(team: Team) -> None:
    for name in ("first", "second"):
        team.env["FAKE_CODER"] = f'Path("{name}").touch()'
        team.run("run", f"Add {name}")
    hook = team.repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\ntouch .git/ready\nwhile [ ! -f .git/release ]; do sleep 0.02; done\n",
                    encoding="utf-8")
    hook.chmod(0o755)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(team.run, "accept", "1")
        try:
            deadline = time.monotonic() + 5
            while not (team.repo / ".git/ready").exists():
                assert time.monotonic() < deadline and not first.done()
                time.sleep(0.02)
            second = pool.submit(team.run, "accept", "2", code=1)
            assert "Wait for the other accept" in second.result(timeout=5)
            assert team.run("status").count("running") == 1
        finally:
            (team.repo / ".git/release").touch()
        first.result()
    team.run("accept", "2")
    for commit, name in (("main~1", "first"), ("main", "second")):
        assert team.git("show", "--format=%s", "--name-only", commit).split() == ["Add", name, name]
    assert not team.git("status", "--porcelain")


def test_failed_cleanup_leaves_the_task_accepted(team: Team) -> None:
    team.env["FAKE_CODER"] += """
Path(".gitignore").write_text("build/", encoding="utf-8")
Path("build").mkdir()
Path("build/output").touch()
Path("build").chmod(0o555)
"""
    folder = team.tree / "build"
    try:
        team.run("run", "Change greeting", "--review", "none")
        assert f"Git could not delete all of {team.tree}." in team.run("accept", "1")
        assert not team.git("branch", "--list", BRANCH)
        assert team.git("show", "main:hello") == "Hi"
        assert team.run("status") == "No open tasks."
    finally:
        if folder.exists():
            folder.chmod(0o755)


def test_nested_repository_files_are_accepted_after_fix(team: Team) -> None:
    team.git("config", "diff.ignoreSubmodules", "all")
    team.env["FAKE_CODER"] = """
Path("hello").unlink()
for folder in ("hello", "new [проєкт]"):
    subprocess.run(["git", "clone", ".", folder], check=True, stdout=subprocess.DEVNULL)
"""
    output = team.run("run", "Generate project", code=1)
    feedback = "delete hello/.git, new [проєкт]/.git"
    assert f"multiagents fix 1 '{feedback}'" in output
    team.env["FAKE_CODER"] = """
shutil.rmtree("hello/.git")
shutil.rmtree("new [проєкт]/.git")
"""
    team.run("fix", "1", feedback)
    team.run("accept", "1")
    assert team.git("show", "main:hello/hello") == "Hello"
    assert team.git("show", "main:new [проєкт]/hello") == "Hello"


@pytest.mark.parametrize("ending,code", [
    ("exit 1", 1),
    ("kill -TERM $(ps -o ppid= -p $PPID); sleep 1", 143),
])
def test_rejected_commit_restores_only_task_files(team: Team, ending: str, code: int) -> None:
    team.env["FAKE_CODER"] = """
Path("hello").unlink()
Path("hello").mkdir()
Path("hello/new [файл]").touch()
"""
    (team.repo / "notes").touch()
    hook = team.repo / ".git/hooks/pre-commit"
    team.env["LC_ALL"] = "POSIX"
    hook.write_text("#!/bin/sh\necho formatted > 'hello/new [файл]'\n"
                    f'echo "Check formatting $LC_ALL" >&2\n{ending}\n', encoding="utf-8")
    hook.chmod(0o755)
    assert "hello/new [файл]" in team.run("run", "Change greeting")
    output = team.run("accept", "1", code=code)
    if code == 1:
        assert "Check formatting POSIX" in output
    assert team.git("status", "--porcelain") == "?? notes"
    assert (team.repo / "hello").read_text(encoding="utf-8") == "Hello\n"
    assert (team.tree / "hello/new [файл]").exists()
    assert "Change greeting" in team.run("status")


def test_conflicts_stay_in_the_task_until_fixed(team: Team) -> None:
    team.git("tag", "main")
    team.git("config", "merge.ff", "only")
    team.git("config", "branch.main.mergeOptions", "-Xours")
    team.run("run", "Change greeting")
    (team.repo / "hello").write_text("Bonjour\n", encoding="utf-8")
    (team.repo / "intro.rst").write_text("Bonjour\n=======\n", encoding="utf-8")
    team.git("add", "hello", "intro.rst")
    team.stage_submodule()
    team.git("commit", "-m", "French")
    head = team.git("rev-parse", "HEAD")
    team.run("accept", "1", code=1)
    assert "<<<<<<<" in (team.tree / "hello").read_text(encoding="utf-8")
    team.run("accept", "1", code=1)
    assert team.git("rev-parse", "HEAD") == head
    assert not team.git("status", "--porcelain")
    team.env["FAKE_CODER"] = 'Path("hello").write_text("Salut", encoding="utf-8")'
    team.run("fix", "1", "Resolve the conflict")
    team.run("accept", "1")
    assert team.git("show", "HEAD:hello") == "Salut"
    assert team.git("ls-tree", "refs/heads/main", "lib")


def test_directory_replaced_by_file_keeps_conflict_in_task(team: Team) -> None:
    ui = team.repo / "ui"
    ui.mkdir()
    (ui / "button").touch()
    team.git("add", "ui")
    team.git("commit", "-m", "Add button")
    team.env["FAKE_CODER"] = 'Path("ui/button").write_text("Save", encoding="utf-8")'
    team.run("run", "Label button")
    team.git("rm", "-r", "ui")
    ui.touch()
    team.git("add", "ui")
    team.git("commit", "-m", "Replace folder with file")
    assert "Conflicts in ui/button" in team.run("accept", "1", code=1)
    assert not team.git("status", "--porcelain")


def test_delete_conflict_requires_manual_staging_or_fix(team: Team) -> None:
    team.env["FAKE_CODER"] = 'Path("hello").unlink()\nPath("note").write_text("Hi", encoding="utf-8")'
    team.run("run", "Delete greeting")
    (team.repo / "hello").write_text("Bonjour\n", encoding="utf-8")
    (team.repo / "note").write_text("Bonjour", encoding="utf-8")
    team.git("add", "note")
    team.git("commit", "-am", "French")
    head = team.git("rev-parse", "main")
    output = team.run("accept", "1", code=1)
    assert "Conflicts in hello, note" in output
    assert 'multiagents fix 1 "resolve the merge conflicts"' in output
    assert str(team.tree) in output and "git add" in output
    team.env["FAKE_CODER"] = ""
    assert "Conflicts in note" in team.run("fix", "1", "Resolve both conflicts", code=1)
    (team.tree / "note").write_text("Salut", encoding="utf-8")
    team.git("-C", str(team.tree), "add", "note")
    team.env["FAKE_CODER"] = "sys.exit(3)"
    team.run("fix", "1", "Resolve the conflict", code=1)
    assert "Conflicts in hello" in team.run("accept", "1", code=1)
    assert team.git("rev-parse", "main") == head
    team.git("-C", str(team.tree), "rm", "hello")
    team.run("accept", "1")
    assert not team.git("ls-files", "hello")


def test_missing_worktree_and_task_folder(team: Team) -> None:
    team.run("run", "Change greeting")
    shutil.rmtree(team.tree)
    team.env["FAKE_CODER"] = ""
    team.run("fix", "1", "Keep the greeting")
    assert (team.tree / "hello").read_text(encoding="utf-8") == "Hi\n"
    record = team.folder / "task.json"
    damaged = json.loads(record.read_text(encoding="utf-8"))
    del damaged["rounds"][0]["session"]
    record.write_text(json.dumps(damaged), encoding="utf-8")
    assert f"Check the task record at {record}" in team.run("status", code=1)
    shutil.rmtree(team.folder.parent)
    team.env["FAKE_CODER"] = 'Path("hello").write_text("Hey", encoding="utf-8")'
    assert "Task 2: Change greeting" in team.run("run", "Change greeting")
    team.run("accept", "2")
    assert team.git("show", "main:hello") == "Hey"


def test_run_rejects_a_worker_branch_switch(team: Team) -> None:
    head = team.git("rev-parse", "HEAD")
    team.env["FAKE_CODER"] += '\nsubprocess.run(["git", "switch", "-c", "other"], check=True)'
    output = team.run("run", "Change greeting", code=1)
    assert str(team.tree) in output and BRANCH in output
    assert team.git("rev-parse", "other") == head


def test_accept_requires_the_task_branch(team: Team) -> None:
    team.run("run", "Change greeting")
    team.git("-C", str(team.tree), "switch", "-c", "other", "main")
    turns = team.turns()
    assert BRANCH in team.run("fix", "1", "Try again", code=1)
    assert team.turns() == turns
    output = team.run("accept", "1", code=1)
    assert str(team.tree) in output and BRANCH in output
    team.git("-C", str(team.tree), "switch", BRANCH)
    team.run("accept", "1")
    assert team.git("show", "main:hello") == "Hi"


def test_accept_requires_a_clean_base_branch(team: Team) -> None:
    team.run("run", "Change greeting")
    greeting = team.repo / "hello"
    greeting.write_text("Local", encoding="utf-8")
    assert "Commit or stash" in team.run("accept", "1", code=1)
    assert greeting.read_text(encoding="utf-8") == "Local"
    team.git("restore", "hello")
    (team.repo / "wip").touch()
    team.git("add", "wip")
    team.git("commit", "-m", "Work in progress")
    team.git("switch", "-c", "other")
    assert "Switch to main" in team.run("accept", "1", code=1)
    assert team.git("branch", "--show-current") == "other"
    team.git("switch", "main")
    team.git("reset", "--hard", "HEAD~1")
    team.run("accept", "1")
    assert team.git("show", "main:hello") == "Hi"
    assert not team.git("ls-tree", "main", "wip")


@pytest.mark.parametrize(("action", "branch", "subject"), [
    ("switch -c other", "other", "Initial"),
    ("commit --allow-empty -m Late", "main", "Late"),
])
def test_accept_stops_when_the_checkout_changes(team: Team, action: str, branch: str, subject: str) -> None:
    team.run("run", "Change greeting")
    wrapper = team.after_git("*--stat=100*", f'"$real_git" -C {shlex.quote(str(team.repo))} {action}')
    team.run("accept", "1", code=1)
    wrapper.unlink()

    assert team.git("branch", "--show-current") == branch
    assert team.git("log", "-1", "--format=%s") == subject
    assert not team.git("status", "--porcelain")
    assert (team.repo / "hello").read_text(encoding="utf-8") == "Hello\n"
    assert "Change greeting" not in team.git("log", "--branches", "--format=%s").splitlines()

    team.git("switch", "main")
    team.run("accept", "1")
    assert team.git("show", "main:hello") == "Hi"


def test_accept_when_base_already_has_the_change(team: Team) -> None:
    team.run("run", "Change greeting")
    team.git("restore", "--source", BRANCH, "hello")
    team.git("commit", "-m", "Update greeting on main", "--", "hello")
    head = team.git("rev-parse", "main")
    assert "Task 1 has no changes to accept" in team.run("accept", "1", code=1)
    assert team.git("rev-parse", "main") == head


def test_drop_prints_a_working_recovery_command(team: Team) -> None:
    team.run("run", "Change greeting")
    head = team.git("rev-parse", BRANCH)
    (team.tree / "extra").touch()
    team.git("clone", ".", str(team.tree / "copy"))
    output = team.run("drop", "1")
    assert not team.tree.exists() and not team.git("branch", "--list", BRANCH)
    team.git(*shlex.split(output.split("git ", 1)[1]))
    team.git("show", f"{BRANCH}:extra")
    assert team.git("rev-parse", f"{BRANCH}~1") == head


def test_accept_after_drop_explains_task_state(team: Team) -> None:
    team.run("run", "Change greeting")
    team.run("drop", "1")
    assert "Task 1 is already dropped." in team.run("accept", "1", code=1)


def test_concurrent_runs_get_distinct_numbers(team: Team) -> None:
    with ThreadPoolExecutor(2) as pool:
        outputs = list(pool.map(team.run, ["run", "run"], ["First", "Second"]))
    assert {output.split(":")[0] for output in outputs} == {"Task 1", "Task 2"}


def test_a_running_task_refuses_a_second_worker(team: Team) -> None:
    team.env["FAKE_CODER"] = """
import time
Path("ready").touch()
while not Path("release").exists():
    time.sleep(0.02)
"""
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(team.run, "run", "Wait", "--review", "none")
        try:
            deadline = time.monotonic() + 5
            while not (team.tree / "ready").exists():
                assert time.monotonic() < deadline and not first.done()
                time.sleep(0.02)
            team.env["FAKE_CODER"] = ""
            team.run("fix", "1", "Interrupt", code=1)
            assert "Wait for task 1" in team.run("review", "1", "--with", "codex", code=1)
        finally:
            (team.tree / "release").touch()
        first.result()
    assert len(team.turns()) == 1


def test_workers_get_no_inherited_secrets_and_cannot_delegate(team: Team) -> None:
    secrets = {"GITHUB_TOKEN", "ANTHROPIC_API_KEY", "DB_PASS", "SSHPASS", "MYSQL_PWD", "GITHUB_PAT", "Mixed_Pass"}
    team.env.update(dict.fromkeys(secrets, "private"), PWD=str(team.repo), OLDPWD=str(team.repo.parent))
    team.run("run", "Change greeting")
    for turn in team.turns():
        environment = turn["environment"]
        assert environment["MULTIAGENTS_WORKER"]
        assert secrets.isdisjoint(environment)
        assert {"PATH", "PWD", "OLDPWD"} <= environment.keys()
    team.env["MULTIAGENTS_WORKER"] = "1"
    team.run("run", "Nested", code=1)


def test_providers_accepts_legacy_config_and_reports_damage(team: Team) -> None:
    team.config.mkdir()
    path = team.config / "config.json"
    path.write_text('{"provider": "hive"}', encoding="utf-8")
    assert "codex" in team.run("providers")
    for damaged in ("not JSON", "[]", '{"custom": []}'):
        path.write_text(damaged, encoding="utf-8")
        assert path.name in team.run("providers", code=1)


def test_saved_roles_and_login_checks(team: Team) -> None:
    team.run("use", "unknown", code=1)
    team.env["FAKE_SIGNED_OUT"] = "codex,agy"
    assert team.run("run", "Automatic", code=1).splitlines() == [
        "multiagents: No worker is ready.",
        "  codex: sign in to Codex first: codex login",
        "  antigravity: sign in to Antigravity first: agy login",
        "Or add your own model with multiagents add.",
    ]
    team.env["FAKE_SIGNED_OUT"] = "codex"
    assert "codex:" in team.run("use", "antigravity", "--review", "codex", code=1)
    assert "sign in to Codex first: codex login" in team.run("providers")
    team.run("run", "Automatic")
    assert [turn["name"] for turn in team.turns()] == ["agy", "agy"]
    team.env["FAKE_SIGNED_OUT"] = ""
    sentence = team.run("use", "antigravity", "--review", "codex")
    assert sentence == "antigravity writes the code, codex reviews it."
    assert team.run("providers").endswith(sentence)
    team.run("run", "Saved")
    assert [turn["name"] for turn in team.turns()[-2:]] == ["agy", "codex"]
    team.run("use", "")
    assert team.run("providers").endswith("codex writes the code, antigravity reviews it.")


def add_endpoint(team: Team, key: str = "", status: int = 200, tools: bool = True,
                 change_roles: bool = False) -> str:
    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            assert self.path == "/v1/responses"
            if change_roles:
                team.run("use", "antigravity", "--review", "codex")
            self.send_response(status)
            if status != 200:
                self.end_headers()
                self.wfile.write(self.headers["Authorization"].encode("utf-8"))
                return
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            call = {"type": "response.output_item.added", "item": {"type": "function_call"}}
            text = {"type": "response.output_text.delta", "delta": "OK"}
            for event in (call if tools else text, {"type": "response.completed"}):
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode("utf-8"))

    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1"
            options = [] if key else ["--no-key"]
            return team.run("add", "local", "--url", url, "--model", "tiny", *options,
                            stdin=key, code=int(status != 200))
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("status,reason", [
    (401, "rejected the key"),
    (404, "only offers Chat Completions"),
    (503, "The service has a problem. Try again later."),
])
def test_unsupported_endpoint(team: Team, status: int, reason: str) -> None:
    output = add_endpoint(team, key="private-provider-value", status=status)
    assert reason in output and "private-provider-value" not in output
    assert "Bearer [key]" in output


def test_add_keeps_roles_changed_during_detection(team: Team) -> None:
    add_endpoint(team, change_roles=True)
    assert team.run("providers").endswith("antigravity writes the code, codex reviews it.")


def test_endpoint_without_tools_warns(team: Team) -> None:
    output = add_endpoint(team, tools=False)
    assert "Added local" in output and "Warning: tiny answered but did not use the test tool" in output


def test_custom_endpoint_and_key_lifetime(team: Team) -> None:
    team.env["CLAUDE_CONFIG_DIR"] = str(team.repo.parent / "claude-home")
    logins = [Path(team.env[name]) for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR")]
    for login in logins:
        login.mkdir()
    key = "private-provider-value"
    added = add_endpoint(team, key)
    assert added == 'Added local: tiny. Use it with: multiagents run --with local "..."'
    output = team.run("run", "Change greeting", "--with", "local", "--review", "antigravity")
    worker, reviewer = team.turns()
    permissions = next(arg for arg in worker["argv"] if arg.startswith("permissions.worker="))
    assert f'"{team.config.resolve()}"="deny"' in permissions
    for login in logins:
        assert f'"{login.resolve()}"="deny"' in permissions
    assert worker["name"] == "codex" and worker["environment"]["MULTIAGENTS_API_KEY"] == key
    assert key not in output and key not in json.dumps([worker["argv"], reviewer])
    config = (team.config / "config.json").read_text(encoding="utf-8")
    assert key not in config
    assert set(json.loads(config)["custom"]["local"]) == {"model", "url", "context"}
    for suffix in ("jsonl", "err", "md"):
        log = team.folder / f"1-coder.{suffix}"
        assert key not in log.read_text(encoding="utf-8")
    assert key not in team.run("remove", "local")
    for path in [team.repo.parent / "keychain", *team.config.rglob("*")]:
        if path.is_file():
            assert key.encode() not in path.read_bytes()


def test_worker_errors_hide_the_endpoint_key(team: Team) -> None:
    key = "sk/private-provider<value"
    add_endpoint(team, key)
    team.env["FAKE_ERROR"] = "Rejected"
    output = team.run("run", "Change greeting", "--with", "local", code=1)
    message = 'Rejected [key] "[key]"'
    assert message in output and "private-provider" not in output
    assert message in (team.folder / "1-coder.err").read_text(encoding="utf-8")
    for path in (team.repo / ".multiagents").rglob("*"):
        if path.is_file():
            assert b"private-provider" not in path.read_bytes()


@pytest.mark.skipif(not LIVE, reason="Set MULTIAGENTS_LIVE to a real provider")
def test_live_worker_fixes_a_failing_test(team: Team) -> None:
    (team.repo / "maths.py").write_text("def double(x): return x + 2\n", encoding="utf-8")
    check = "from maths import double\nassert double(3) == 6\n"
    (team.repo / "check.py").write_text(check, encoding="utf-8")
    team.git("add", "maths.py", "check.py")
    team.git("commit", "-m", "Failing check")
    assert "AssertionError" in team.command(PYTHON, "-B", "check.py", code=1)
    team.env = dict(os.environ)
    team.timeout = 330
    team.run("run", "Fix double in maths.py so check.py passes. Leave check.py unchanged.",
             "--with", str(LIVE), "--review", "none", "--minutes", "5")
    assert (team.tree / "check.py").read_text(encoding="utf-8") == check
    team.command(PYTHON, str(team.tree / "check.py"))
