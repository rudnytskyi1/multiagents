"""Build worker commands and interpret their events."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import Problem, providers
from .providers import Provider
from .tasks import git

PRIVATE = (".claude", ".claude.json", ".codex", ".gemini", ".ssh", ".gnupg", ".aws", ".azure",
           ".config/gh", ".config/gcloud", ".config/git/credentials", ".docker", ".kube",
           ".git-credentials", ".netrc", ".npmrc", ".pypirc", ".pgpass", ".cargo/credentials.toml",
           ".zsh_history", ".bash_history", "Library/Keychains")

CODEX_SETTINGS: dict[str, object] = {
    "approval_policy": "never",
    "agents.enabled": False,
    "analytics.enabled": False,
    "shell_environment_policy.ignore_default_excludes": False,
    "tools.experimental_request_user_input.enabled": False,
}

Command = tuple[list[str], dict[str, str]]


@dataclass(frozen=True)
class Job:
    provider: Provider
    prompt: str
    repo: Path
    tree: Path
    log: Path
    session: str
    spent: int
    network: bool
    minutes: float


@dataclass
class Result:
    text: str = ""
    session: str = ""
    tokens: int = 0
    seconds: int = 0
    error: str = ""
    refused: str = ""
    finished: bool = False
    spent: int = 0


@dataclass(frozen=True)
class Engine:
    title: str
    program: str
    install: str
    check: tuple[str, ...]
    login: str
    start: Callable[[Job], Command]
    read: Callable[[dict, Result], None]


def _private_paths() -> list[str]:
    paths = [Path.home() / name for name in PRIVATE]
    paths.append(providers.HOME)
    paths.extend(Path(os.environ[name]) for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR") if os.getenv(name))
    return [str(path.resolve()) for path in paths if path.exists()]


def _toml(value: object) -> str:
    if isinstance(value, dict):
        fields = [f"{_toml(key)}={_toml(item)}" for key, item in value.items()]
        return "{" + ",".join(fields) + "}"
    return json.dumps(value, ensure_ascii=False)


def _options(settings: dict[str, object]) -> list[str]:
    arguments = []
    for name, value in settings.items():
        arguments += ["-c", f"{name}={_toml(value)}"]
    return arguments


def _codex_defaults() -> list[str]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        config = (home / "config.toml").read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    # --ignore-user-config also ignores the user's model, and Python 3.9 has no TOML parser.
    top = re.split(r"^[ \t]*\[", config, maxsplit=1, flags=re.MULTILINE)[0]
    values = dict(re.findall(r"""(?m)^[ \t]*(model|model_reasoning_effort)\s*=\s*["']([^"'\n]+)["']""", top))
    options = ["-m", values["model"]] if "model" in values else []
    if "model_reasoning_effort" in values:
        options += _options({"model_reasoning_effort": values["model_reasoning_effort"]})
    return options


def _codex(job: Job) -> Command:
    options, environment = _custom_endpoint(job) if job.provider.url else _codex_login(job)
    resume = ["resume", job.session] if job.session else []
    arguments = ["exec", "--json", "--ignore-user-config", "--ignore-rules", "-C", str(job.tree),
                 "--disable", "apps", "--disable", "plugins", "--disable", "goals",
                 "--disable", "unbounded_connection_retries", *_options(CODEX_SETTINGS)]
    return [*arguments, *options, *resume, "-"], environment


def _codex_login(job: Job) -> Command:
    model = ["-m", job.provider.model] if job.provider.model else _codex_defaults()
    network = _options({"sandbox_workspace_write.network_access": True}) if job.network else []
    return ["-s", "workspace-write", *network, *model], {}


def _custom_endpoint(job: Job) -> Command:
    provider = job.provider
    home = providers.HOME / "codex"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = {
        "default_permissions": "worker",
        "permissions.worker": {
            "extends": ":workspace",
            "filesystem": dict.fromkeys(_private_paths(), "deny"),
            "network": {"enabled": job.network},
        },
        "model_provider": "worker",
        "web_search": "disabled",
        "model_context_window": provider.context,
        "model_providers.worker": {
            "name": "worker", "base_url": provider.url, "env_key": "MULTIAGENTS_API_KEY",
            "request_max_retries": 2, "stream_max_retries": 2,
        },
    }
    key = providers.key(provider.name) or providers.NO_KEY
    environment = {"CODEX_HOME": str(home.absolute()), "MULTIAGENTS_API_KEY": key}
    return ["-m", provider.model, *_options(settings)], environment


def _read_codex(event: dict, turn: Result) -> None:
    kind = event.get("type")
    item = event.get("item") or {}
    if kind == "thread.started":
        turn.session = event["thread_id"]
    elif kind == "item.completed" and item.get("type") == "agent_message":
        if item.get("phase") != "commentary":
            turn.text = item.get("text") or ""
    elif kind == "turn.completed":
        turn.finished = True
        usage = event.get("usage") or {}
        total = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
        # Codex counts the whole conversation, not only this turn.
        turn.tokens = max(0, total - usage.get("cached_input_tokens", 0) - turn.spent)
    elif kind == "turn.failed":
        turn.finished = True
        turn.error = (event.get("error") or {}).get("message") or "turn failed"


def _antigravity(job: Job) -> Command:
    if len(job.prompt.encode("utf-8")) > 180_000:
        raise Problem("This task is too long for Antigravity. "
                      "Move its long part into a project file or use another worker.")
    common = Path(git(job.tree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    # A bare repository has no checkout around it.
    main = common.parent if common.name == ".git" else common
    allow = [f"write_file({job.tree})", f"read_file({job.repo})", f"read_file({main})"]
    if job.network:
        allow.append("read_url(*)")
    # Antigravity runs hooks from these folders outside its sandbox.
    deny = [f"write_file({job.tree / name})" for name in (".agents", ".agent", "_agents", "_agent")]
    settings = {
        "agentMode": "",  # Unset means auto mode, which can approve commands outside the sandbox.
        "toolPermission": "proceed-in-sandbox",
        "allowNonWorkspaceAccess": False,
        "permissions": {"allow": allow, "ask": [], "deny": deny},
    }
    arguments = ["--output-format", "stream-json", "--sandbox", "--disable-slash-commands",
                 "--print-timeout", f"{job.minutes + 1:g}m", "--settings", json.dumps(settings)]
    if job.provider.model:
        arguments += ["--model", job.provider.model]
    if job.session:
        arguments += ["--conversation", job.session]
    return arguments, {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}


def _read_antigravity(event: dict, turn: Result) -> None:
    kind = event.get("event")
    if kind == "init":
        turn.session = event["conversation_id"]
    elif kind == "step_update":
        step = event["step_update"]
        if step.get("state") == "DONE" and step.get("step_type") == "agent_response":
            turn.tokens += (step.get("usage") or {}).get("total_tokens", 0)
    elif kind == "result":
        result = event["result"]
        turn.finished = True
        turn.text = result.get("response") or ""
        if result.get("status") != "SUCCESS":
            turn.error = result.get("error") or result.get("status") or "Antigravity failed"
        elif not turn.text.strip() and result.get("denied_actions"):
            turn.refused = ", ".join(action["action"] for action in result["denied_actions"])


ENGINES: dict[str, Engine] = {
    "codex": Engine("Codex", "codex", "npm install -g @openai/codex",
                    ("login", "status"), "codex login", _codex, _read_codex),
    "antigravity": Engine("Antigravity", "agy", "curl -fsSL https://antigravity.google/cli/install.sh | bash",
                          ("login", "--status"), "agy login", _antigravity, _read_antigravity),
}
