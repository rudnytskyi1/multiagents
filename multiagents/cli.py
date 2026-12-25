"""Delegate tasks, report worker rounds and manage providers."""

from __future__ import annotations

import argparse
import math
import os
import shlex
import signal
import sys
from concurrent.futures import ThreadPoolExecutor
from getpass import getpass
from types import FrameType

from . import Problem, engines, prompts, providers, tasks, workers
from .providers import Provider
from .tasks import Round, Task

VERDICTS = {"pass": "approved", "fail": "changes needed", "": "no verdict"}
PASTE = "pbpaste" if sys.platform == "darwin" else "wl-paste"


def main(argv: list[str] | None = None) -> int:
    try:
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
        for name in ("SIGTERM", "SIGHUP"):
            number = getattr(signal, name, None)
            # nohup ignores SIGHUP on purpose.
            if number and signal.getsignal(number) != signal.SIG_IGN:
                signal.signal(number, _terminate)
        if "MULTIAGENTS_WORKER" in os.environ:
            raise Problem("Workers cannot start workers. Run multiagents from the lead session.")
        return _dispatch(_arguments(argv))
    except (Problem, OSError, EOFError) as error:
        print(f"multiagents: {str(error) or 'Check your input.'}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130


def _terminate(number: int, frame: FrameType | None) -> None:
    # Unwind finally blocks so the worker stops too.
    raise SystemExit(128 + number)


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="multiagents")
    commands = parser.add_subparsers(dest="command")
    run = commands.add_parser("run", help="Give a task to a worker")
    fix = commands.add_parser("fix", help="Send feedback to a worker")
    fix.add_argument("id", type=int)
    review = commands.add_parser("review", help="Have another worker review a task")
    review.add_argument("id", type=int)
    review.add_argument("--with", dest="review", required=True, metavar="PROVIDER[:MODEL]",
                        help="Who reviews it, for this and later rounds")
    for command, label in ((run, "TASK"), (fix, "FEEDBACK")):
        command.add_argument("text", nargs="?", metavar=label, help="Read from standard input if left out")
        command.add_argument("--with", dest="coder", metavar="PROVIDER[:MODEL]", help="Who writes the code")
        command.add_argument("--review", metavar="PROVIDER[:MODEL]",
                             help="Who reviews it, for this and later rounds, or none")
        command.add_argument("--network", action="store_true", help="Allow network access for this and later rounds")
    for command in (run, fix, review):
        command.add_argument("--minutes", type=float, default=60.0, help="Minutes per worker (default 60)")
    commands.add_parser("status", help="List open tasks")
    accept = commands.add_parser("accept", help="Merge a task into its starting branch")
    accept.add_argument("id", type=int)
    accept.add_argument("-m", dest="message", default="", help="Replace the task title as the commit message")
    commands.add_parser("drop", help="Throw a task away").add_argument("id", type=int)
    commands.add_parser("providers", help="Show available providers and roles")
    choice = "Choose who writes and who reviews for every project"
    use = commands.add_parser("use", help=choice, description=choice)
    use.add_argument("coder")
    use.add_argument("--review", default="", metavar="REVIEWER")
    add = commands.add_parser(
        "add", help="Add your own endpoint", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="The API key is read from standard input.\n"
                    f"{PASTE} | multiagents add NAME --url URL --model MODEL",
    )
    add.add_argument("name", nargs="?", help="Provider name to use with --with")
    add.add_argument("--url", help="Base URL, usually ending in /v1")
    add.add_argument("--model", help="Model name on the server")
    add.add_argument("--context", type=int, default=128000, help="Context window in tokens (default %(default)s)")
    add.add_argument("--no-key", action="store_true", help="Use a local server without a key")
    commands.add_parser("remove", help="Remove a custom provider").add_argument("name")
    # Older argparse versions put the text of fix 1 --with codex "text" into extra.
    args, extra = parser.parse_known_args(argv)
    if args.command == "fix" and args.text is None and len(extra) == 1 and not extra[0].startswith("-"):
        args.text = extra[0]
    elif extra:
        parser.error("unexpected arguments, see multiagents --help")
    if not args.command:
        parser.print_help()
    elif "minutes" in args and not (0 < args.minutes < math.inf):
        parser.error("--minutes must be a positive finite number")
    return args


def _dispatch(args: argparse.Namespace) -> int:
    if args.command in ("run", "fix"):
        return _work(args)
    if args.command == "review":
        return _repeat_review(args)
    if args.command == "status":
        open_tasks = [task for task in tasks.all_tasks(tasks.repository()) if task.state == "open"]
        for task in open_tasks:
            last = task.rounds[-1] if task.rounds else None
            state = "running" if task.running() else _state(last, "not reviewed")
            print(f"{task.number}  {state:<14}  {task.title}")
        if not open_tasks:
            print("No open tasks.")
    elif args.command in ("accept", "drop"):
        task = tasks.find(tasks.repository(), args.id)
        if args.command == "accept":
            commit = task.accept(args.message)
            stat = tasks.git(task.repo, "show", "--shortstat", "--ignore-submodules=none",
                             "--format=", commit, "--").strip()
            print(f"Task {task.number} merged into {task.base} as {commit}: {stat}")
        else:
            recovery = task.drop()
            print(f"Task {task.number} dropped. To bring it back: {recovery}")
        if task.tree.exists():
            print(f"Git could not delete all of {task.tree}. Delete the folder yourself.")
    elif args.command == "providers":
        _list_providers()
    elif args.command == "use":
        sentence = _team(args.coder, args.review)
        providers.use(args.coder, args.review)
        print(sentence)
    elif args.command == "add":
        _add(args)
    elif args.command == "remove":
        providers.remove(args.name)
        print(f"Removed {args.name}.")
    return 0


def _state(entry: Round | None, default: str) -> str:
    if entry is None:
        return default
    if entry.error:
        return "failed"
    return VERDICTS[entry.verdict] if entry.role == "reviewer" else default


def _add(args: argparse.Namespace) -> None:
    terminal = sys.stdin.isatty()
    for field in ("name", "url", "model"):
        value = getattr(args, field) or ""
        if not value.strip() and terminal:
            value = input(f"{field.capitalize()}: ")
        if not value.strip():
            raise Problem(f"Supply the {field} with multiagents add NAME --url URL --model MODEL.")
        setattr(args, field, value.strip())
    key = ""
    if not args.no_key:
        try:
            key = getpass("API key (input is hidden): ") if terminal else sys.stdin.readline()
        except EOFError:
            key = ""
        key = key.strip()
        if not key:
            raise Problem(f"No key received. Copy it and put '{PASTE} |' in front of the command. "
                          "An endpoint without a key needs --no-key.")
    provider, calls_tools = providers.add(args.name, args.url, args.model, key, args.context)
    print(f"Added {provider.name}: {provider.model}. "
          f'Use it with: multiagents run --with {provider.name} "..."')
    if not calls_tools:
        print(f"Warning: {provider.model} answered but did not use the test tool. "
              "A coding agent needs tools, so watch its first task.")
    reason = workers.problem(provider)
    if reason:
        print(f"Before the first task: {reason}")


def _choose(reference: str, coder: Provider | None = None) -> Provider:
    if reference:
        provider = providers.get(reference)
        reason = workers.problem(provider)
        if reason:
            raise Problem(f"{provider.name}: {reason}")
        return provider
    reasons = []
    for provider in providers.all_providers():
        if coder and provider.name == coder.name:
            continue
        reason = workers.problem(provider)
        if not reason:
            return provider
        reasons.append(f"  {provider.name}: {reason}")
    if coder:
        return coder
    raise Problem("\n".join(["No worker is ready.", *reasons, "Or add your own model with multiagents add."]))


def _list_providers() -> None:
    choices = providers.all_providers()
    with ThreadPoolExecutor() as pool:
        reasons = pool.map(workers.problem, choices)
    width = max(len(provider.name) for provider in choices)
    for provider, reason in zip(choices, reasons):
        fields = [provider.name.ljust(width), reason or "ready", provider.model, provider.url]
        print("  ".join(filter(None, fields)))
    print()
    try:
        print(_team(providers.role("coder"), providers.role("reviewer")))
    except Problem as error:
        print(error)


def _team(writer: str, review: str) -> str:
    coder = _choose(writer)
    reviewer = _reviewer(review, coder)
    writer = writer or coder.name
    if reviewer is None:
        return f"{writer} writes the code, nobody reviews it."
    review = review or (writer if reviewer == coder else reviewer.name)
    return f"{writer} writes the code, {review} reviews it."


def _work(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.text is None and not sys.stdin.isatty() else args.text
    if not text or not text.strip():
        if args.command == "run":
            raise Problem('say what to build: multiagents run "add a dark mode switch"')
        raise Problem(f'say what to change: multiagents fix {args.id} "make the switch smaller"')
    repo = tasks.repository()
    if args.command == "run":
        coder = _choose(args.coder or providers.role("coder"))
        reviewer = _reviewer(args.review or providers.role("reviewer"), coder)
        task = tasks.create(repo, text)
        if tasks.git(repo, "status", "--porcelain"):
            print("Note: the worker starts from the last commit, without your uncommitted changes.")
        with task.lock():
            return _execute(task, args, coder, reviewer, prompts.coder(text, repo))

    task = tasks.find(repo, args.id)
    with task.lock():
        task.reload()
        last = next((entry for entry in reversed(task.rounds) if entry.role == "coder"), None)
        previous = ":".join(filter(None, (last.provider, last.model))) if last else ""
        coder = _choose(args.coder or previous or providers.role("coder"))
        reviewer = _reviewer(args.review or task.review or providers.role("reviewer"), coder)
        task.add_feedback(text)
        session = last.session if last and (coder.name, coder.model) == (last.provider, last.model) else ""
        prompt = prompts.fix(text) if session and not last.error else prompts.takeover(task.spec, task.base, repo)
        return _execute(task, args, coder, reviewer, prompt, session)


def _repeat_review(args: argparse.Namespace) -> int:
    reviewer = _choose(args.review)
    task = tasks.find(tasks.repository(), args.id)
    with task.lock():
        task.reload()
        task.commit_staged()
        changes = task.changes()
        if not changes:
            raise Problem(f"Task {task.number} has no changes to review. Edit or drop it.")
        task.review = args.review
        print(f"Task {task.number}: {task.title}", flush=True)
        result = _review(task, args, reviewer)
        _summary(task, len(task.rounds), changes)
        return int(bool(result.error))


def _reviewer(reference: str, coder: Provider) -> Provider | None:
    return None if reference == "none" else _choose(reference, coder)


def _execute(task: Task, args: argparse.Namespace, coder: Provider, reviewer: Provider | None,
             prompt: str, session: str = "") -> int:
    if args.review:
        task.review = args.review
    if args.network:
        task.network = True
    print(f"Task {task.number}: {task.title}", flush=True)
    number = len(task.rounds) + 1
    result = _round(task, args, "coder", coder, prompt, session)
    # A failed worker has not settled the conflicts it leaves behind.
    if not (result.error and task.conflicts()):
        task.commit(f"Round {number} by {coder.name}")
    changes = task.changes()
    if reviewer and not result.error and changes:
        result = _review(task, args, reviewer)
    _summary(task, number, changes)
    return int(bool(result.error))


def _review(task: Task, args: argparse.Namespace, reviewer: Provider) -> engines.Result:
    head = task.head()
    try:
        return _round(task, args, "reviewer", reviewer, prompts.reviewer(task.spec, task.base, task.repo))
    finally:
        task.restore(head)


def _round(task: Task, args: argparse.Namespace, role: str, provider: Provider,
           prompt: str, session: str = "") -> engines.Result:
    log = task.folder / f"{len(task.rounds) + 1}-{role}"
    spent = sum(entry.tokens for entry in task.rounds if session and entry.session == session)
    job = engines.Job(provider, prompt, task.repo, task.tree, log, session=session, spent=spent,
                      network=task.network, minutes=args.minutes)
    entry = Round(role, provider.name, provider.model, session)
    task.rounds.append(entry)
    task.save()
    result = workers.run(job)
    log.with_suffix(".md").write_text(result.text, encoding="utf-8")
    entry.session = result.session
    entry.seconds = result.seconds
    entry.tokens = result.tokens
    entry.error = result.error
    if role == "reviewer":
        entry.verdict = prompts.verdict(result.text)
    task.save()
    state = _state(entry, "done")
    minutes, seconds = divmod(result.seconds, 60)
    elapsed = f"{minutes}m{seconds:02}s" if minutes else f"{seconds}s"
    tokens = f"{result.tokens / 1000:.0f}k" if result.tokens >= 1000 else str(result.tokens)
    print(f"  {role:<10}{provider.name:<11}  {state:<14} {elapsed:>7}  {tokens:>4} tokens", flush=True)
    if result.error:
        print(f"    {result.error}", flush=True)
    return result


def _summary(task: Task, first: int, stat: str) -> None:
    lines = stat.splitlines()
    if len(lines) > 40:
        path = task.folder / f"{first}-stat.txt"
        path.write_text(stat, encoding="utf-8")
        stat = "\n".join(lines[:38] + [lines[-1], f"Full stat: {path}"])
    print(f"\n{stat or 'No files changed.'}")
    rounds = task.rounds[first - 1:]
    if not rounds[0].error:
        for number, entry in enumerate(rounds, first):
            path = task.folder / f"{number}-{entry.role}.md"
            text = path.read_text(encoding="utf-8")
            if not text.strip():
                continue
            limit = 3000 if entry.role == "coder" else 6000
            if len(text) > limit:
                text = f"{text[:limit]}\nFull message: {path}"
            print(f"\n{entry.provider} says:\n{text.rstrip()}")
    print(f"\nfiles   {task.tree}")
    print(f"diff    git diff {shlex.quote(f'{task.base}...{task.branch}')}")
    number = task.number
    failed = rounds[-1].role if rounds[-1].error else ""
    if failed == "coder":
        print(f'next    multiagents fix {number} "continue" [--with ANOTHER PROVIDER]')
        return
    if failed == "reviewer":
        print(f"review  multiagents review {number} --with ANOTHER PROVIDER")
    if stat:
        print(f"accept  multiagents accept {number}")
    print(f"fix     multiagents fix {number} < FEEDBACK.md")
    print(f"drop    multiagents drop {number}")
