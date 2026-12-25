"""Run headless workers and collect their results."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import TextIO

from . import executable
from .engines import ENGINES, Job, Result
from .prompts import CONTINUE
from .providers import Provider, redact

SECRETS = re.compile(r"KEY|TOKEN|SECRET|PASS|CREDENTIAL|AUTH|_(PWD|PAT)\Z", re.IGNORECASE)


def _environment() -> dict[str, str]:
    clean = {name: value for name, value in os.environ.items()
             if not name.upper().startswith(("CLAUDE", "ANTHROPIC"))
             and not SECRETS.search(name)}
    return dict(clean, MULTIAGENTS_WORKER="1", PYTHONDONTWRITEBYTECODE="1")


def _stop(process: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        taskkill = executable("taskkill")
        if taskkill:
            subprocess.run([taskkill, "/F", "/T", "/PID", str(process.pid)], capture_output=True)
        process.kill()
        process.wait()
        return
    try:
        # Codex needs TERM to clean up commands in their own process groups.
        os.killpg(process.pid, signal.SIGTERM)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            process.poll()
            os.killpg(process.pid, 0)
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # macOS reports EPERM for a group of zombies.
    process.wait()


def _execute(command: list[str], prompt: str, environment: dict[str, str], deadline: float,
             folder: Path | None = None, output: TextIO | int = subprocess.DEVNULL,
             errors: TextIO | int = subprocess.DEVNULL) -> int | None:
    if time.monotonic() >= deadline:
        return None
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=errors,
                          cwd=folder, env=environment, start_new_session=True,
                          encoding="utf-8", errors="replace") as process:
        try:
            process.communicate(prompt, timeout=deadline - time.monotonic())
            return process.returncode
        except subprocess.TimeoutExpired:
            return None
        finally:
            _stop(process)


@lru_cache
def problem(provider: Provider) -> str:
    if provider.url and os.name == "nt":
        return "custom endpoints need macOS, Linux or WSL"
    engine = ENGINES[provider.engine]
    program = executable(engine.program)
    install = f"install {engine.title} first: {engine.install}"
    if not program:
        return install
    if provider.url:
        return ""
    try:
        code = _execute([program, *engine.check], "", _environment(), time.monotonic() + 30)
    except OSError:
        return install
    if code is None:
        return f"{engine.title} did not answer within 30 seconds"
    if code:
        return f"sign in to {engine.title} first: {engine.login}"
    return ""


def _redact_logs(key: str, *logs: TextIO) -> None:
    if not key:
        return
    for log in logs:
        log.seek(0)
        text = log.read()
        cleaned = redact(text, key)
        if cleaned != text:
            log.seek(0)
            log.write(cleaned)
            log.truncate()


def _turn(job: Job, deadline: float, output: TextIO, errors: TextIO) -> Result:
    engine = ENGINES[job.provider.engine]
    arguments, extra = engine.start(job)
    environment = _environment() | extra
    command = [executable(engine.program), *arguments]
    start = output.seek(0, os.SEEK_END)
    error_start = errors.seek(0, os.SEEK_END)
    turn = Result(session=job.session, spent=job.spent)
    key = extra.get("MULTIAGENTS_API_KEY", "")
    try:
        code = _execute(command, job.prompt, environment, deadline, job.tree, output, errors)
    finally:
        _redact_logs(key, output, errors)
    output.seek(start)
    for line in output:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            engine.read(event, turn)
    if code is None:
        turn.error = f"stopped after {job.minutes:g} minutes, the time limit"
    elif not turn.finished:
        errors.seek(error_start)
        turn.error = errors.read().strip()[-500:] or f"stopped without an answer (exit {code})"
    elif turn.refused:
        turn.error = f"refused actions: {turn.refused}"
    elif not turn.text.strip() and not turn.error:
        turn.error = "finished without a final message"
    return turn


def run(job: Job) -> Result:
    started = time.monotonic()
    deadline = started + job.minutes * 60
    with job.log.with_suffix(".jsonl").open("w+", encoding="utf-8", errors="replace") as output, \
            job.log.with_suffix(".err").open("w+", encoding="utf-8", errors="replace") as errors:
        turn = _turn(job, deadline, output, errors)
        if turn.refused and turn.session:
            followup = replace(job, session=turn.session, prompt=CONTINUE)
            retry = _turn(followup, deadline, output, errors)
            retry.tokens += turn.tokens
            turn = retry
    turn.seconds = round(time.monotonic() - started)
    turn.error = turn.error[:500]
    return turn
