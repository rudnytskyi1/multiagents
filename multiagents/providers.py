"""Choose workers, detect custom endpoints and keep their keys separate."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from . import Problem, run

HOME = Path(os.environ.get("MULTIAGENTS_HOME") or Path.home() / ".multiagents")
NO_KEY = "no-key-needed"
_BUILTINS = ("codex", "antigravity")
_FIELDS = {"model": str, "url": str, "context": int}
_ROLES = ("coder", "reviewer")
_LOCAL = ("localhost", "127.0.0.1", "::1")
_PING = [{"role": "user", "content": "Call the ping tool once."}]


@dataclass(frozen=True)
class Provider:
    name: str
    engine: str
    model: str = ""
    url: str = ""
    context: int = 0


def get(reference: str) -> Provider:
    _, providers = _config()
    name, _, model = reference.partition(":")
    if name not in providers:
        raise Problem(f"Unknown provider {name!r}. Choose from {', '.join(providers)}.")
    provider = providers[name]
    return replace(provider, model=model) if model else provider


def all_providers() -> list[Provider]:
    _, providers = _config()
    return list(providers.values())


def role(name: str) -> str:
    config, _ = _config()
    return config.get(name, "")


def use(coder: str, reviewer: str = "") -> None:
    config, _ = _config()
    config.update(coder=coder, reviewer=reviewer)
    _save(config)


def add(name: str, url: str, model: str, key: str, context: int) -> tuple[Provider, bool]:
    _check_name(name)
    if context <= 0:
        raise Problem("Enter a positive context window in tokens.")
    if not re.fullmatch(r"[!-~]*", key) or any(char in key for char in "\\'\""):
        raise Problem("Use a printable ASCII key without spaces, quotes or backslashes.")
    url = _endpoint(url, bool(key))
    base, tools = _detect(url, model, key)
    _store_key(name, key)
    config, _ = _config()
    entry = dict(model=model, url=base, context=context)
    config["custom"][name] = entry
    _save(config)
    return Provider(name, "codex", **entry), tools


def remove(name: str) -> None:
    _check_name(name)
    get(name)
    _store_key(name, "")
    config, _ = _config()
    config["custom"].pop(name, None)
    for role_name in _ROLES:
        if config.get(role_name, "").partition(":")[0] == name:
            del config[role_name]
    _save(config)


def key(name: str) -> str:
    _check_name(name)
    if sys.platform == "darwin":
        return _security("find", name)
    path = HOME / "keys" / name
    try:
        return path.read_text(encoding="utf-8").rstrip("\n")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as error:
        raise Problem(f"Check read access to {path}.") from error


def _config() -> tuple[dict, dict[str, Provider]]:
    path = HOME / "config.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if any(not isinstance(config.get(role, ""), str) for role in _ROLES):
            raise ValueError
        providers = {name: Provider(name, name) for name in _BUILTINS}
        for name, entry in config.setdefault("custom", {}).items():
            fields = {field: type(value) for field, value in entry.items()}
            if fields != _FIELDS:
                raise ValueError
            providers.setdefault(name, Provider(name, "codex", **entry))
        return config, providers
    except (ValueError, TypeError, AttributeError, OSError) as error:
        raise Problem(f"Fix or delete {path}.") from error


def _save(config: dict) -> None:
    _write(HOME / "config.json", json.dumps(config, indent=2) + "\n")


def _write(path: Path, text: str) -> None:
    try:
        HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        stream = NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False)
        try:
            with stream:
                stream.write(text)
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)
    except OSError as error:
        raise Problem(f"Check write access to {path}.") from error


def _check_name(name: str) -> None:
    if name in (*_BUILTINS, "none"):
        raise Problem("Choose a name other than codex, antigravity or none.")
    if not re.fullmatch("[a-z0-9][a-z0-9-]*", name):
        raise Problem("Use lowercase letters, digits and hyphens, starting with a letter or digit.")


def _store_key(name: str, secret: str) -> None:
    path = HOME / "keys" / name
    if sys.platform == "darwin":
        _security("add" if secret else "delete", name, secret)
    elif secret:
        _write(path, secret)
    else:
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            raise Problem(f"Check write access to {path}.") from error


def _security(action: str, name: str, secret: str = "") -> str:
    service = f"multiagents-{name}"
    if action == "add":
        command = f"add-generic-password -U -s {service} -a multiagents -w {secret}\n"
        result = run("security", "-i", stdin=command)
    else:
        flags = ["-w"] if action == "find" else []
        result = run("security", f"{action}-generic-password", "-s", service, "-a", "multiagents", *flags)
        if result.returncode == 44:
            return ""
    # Interactive security can exit successfully after a failed write.
    if result.returncode or (secret and key(name) != secret):
        reason = result.stderr.strip().rpartition("\n")[2] or "Keychain operation failed."
        raise Problem(f"{redact(reason, secret)} Unlock the login Keychain and try again.")
    return result.stdout.rstrip("\n")


def redact(text: str, secret: str) -> str:
    # JSON can write a character of the key as "\/" or "\u002f".
    pattern = "".join(rf"(?:\\*{re.escape(char)}|\\+u{ord(char):04x})" for char in secret)
    return re.sub(pattern, "[key]", text, flags=re.IGNORECASE) if secret else text


def _endpoint(url: str, has_key: bool) -> str:
    if not re.fullmatch(r"[!-~]+", url) or "\\" in url:
        raise Problem("Use a printable ASCII URL without spaces or backslashes.")
    try:
        if "://" not in url.split("?")[0]:
            local = urlsplit(f"//{url}").hostname in _LOCAL
            url = ("http://" if local else "https://") + url
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            raise ValueError
        _ = parts.port  # urlsplit validates the port only on access.
    except ValueError as error:
        raise Problem("Use an HTTP or HTTPS URL with a host and no username or password.") from error
    if has_key and parts.scheme == "http" and parts.hostname not in _LOCAL:
        raise Problem("Use HTTPS to send a key outside localhost.")
    path = re.sub(r"/(chat/completions|completions|responses|models)$", "", parts.path.rstrip("/"))
    return f"{parts.scheme}://{parts.netloc}{path}"


def _post(url: str, key: str, body: dict) -> tuple[int, str]:
    headers = ["Content-Type: application/json", f"Authorization: Bearer {key or NO_KEY}"]
    options = ["globoff", f"url = {json.dumps(url)}", f"data = {json.dumps(json.dumps(body))}"]
    options.extend(f"header = {json.dumps(header)}" for header in headers)
    # Python on some Macs has no certificates, curl always does.
    result = run("curl", "-q", "-sS", "--connect-timeout", "10", "--max-time", "90",
                 "-w", "\n%{http_code}", "-K", "-", stdin="\n".join(options) + "\n")
    if result.returncode:
        raise Problem(redact(result.stderr.strip(), key) or "Check the endpoint connection.")
    answer, _, status = result.stdout.rpartition("\n")
    return int(status), redact(answer, key)


def _detect(url: str, model: str, key: str) -> tuple[str, bool]:
    tool = {
        "type": "function",
        "name": "ping",
        "description": "Answers pong.",
        "parameters": {"type": "object", "properties": {}},
    }
    body = dict(model=model, stream=True, input=_PING, store=False, tools=[tool])
    bases = [url] if re.search(r"/v\d+$", urlsplit(url).path) else [url + "/v1", url]
    answers = []
    for base in bases:
        endpoint = base + "/responses"
        status, text = _post(endpoint, key, body)
        if status == 200 and '"response.completed"' in text:
            return base, '"function_call"' in text
        answers.append((status, endpoint, " ".join(text.split())[:200]))
    raise Problem(_explain(answers))


def _explain(answers: list[tuple[int, str, str]]) -> str:
    codes = {status for status, _, _ in answers}
    text = " ".join(answer.lower() for _, _, answer in answers)
    if codes & {401, 403} or re.search(r"api[ _-]?key|unauthorized|token (expired|is invalid)", text):
        cause = "The provider rejected the key. Check the API key."
    elif codes & {402, 429}:
        cause = "The account is out of credit or rate limited. Check billing or try again later."
    elif re.search(r"model.{0,40}not|not.{0,40}model", text):
        cause = "The provider does not know this model name. Check the model."
    elif any(status >= 500 for status in codes):
        cause = "The service has a problem. Try again later."
    else:
        cause = ("This URL does not speak the OpenAI Responses API. Check the URL. "
                 "A service that only offers Chat Completions needs a LiteLLM proxy in front of it.")
    return cause + "".join(f"\n  HTTP {status} {url} {answer}" for status, url, answer in answers)
