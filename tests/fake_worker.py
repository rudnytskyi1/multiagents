"""Stand in for the worker CLIs and macOS security."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

env = os.environ
name = Path(sys.argv[0]).name
args = sys.argv[1:]

if name == "security":
    command = shlex.split(sys.stdin.readline()) if args == ["-i"] else args
    store = Path(env["HOME"]) / "keychain"
    items = json.loads(store.read_text(encoding="utf-8")) if store.exists() else {}
    item = json.dumps([command[command.index(flag) + 1] for flag in ("-s", "-a")])
    if command[0] == "add-generic-password":
        items[item] = command[command.index("-w") + 1]
    elif item not in items:
        sys.exit(44)
    elif command[0] == "find-generic-password":
        print(items[item])
        sys.exit()
    else:
        assert command[0] == "delete-generic-password"
        del items[item]
    store.write_text(json.dumps(items), encoding="utf-8")
    sys.exit()


def emit(**event: object) -> None:
    print(json.dumps(event), flush=True)


if (name, args) in (("codex", ["login", "status"]), ("agy", ["login", "--status"])):
    sys.exit(int(name in env.get("FAKE_SIGNED_OUT", "").split(",")))

if name == "codex":
    assert "--ignore-rules" in args

prompt = sys.stdin.read()
call = dict(name=name, argv=args, cwd=os.getcwd(), stdin=prompt, environment=dict(env))
with open(env["FAKE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(call) + "\n")

denied = name == "agy" and "FAKE_DENY" in env and "--conversation" not in args
if denied:
    message = ""
elif "VERDICT" in prompt:
    exec(env.get("FAKE_REVIEW_CODE", ""))
    message = env["FAKE_REVIEW"]
else:
    exec(env["FAKE_CODER"])
    message = "Changed the greeting."

error = env.get("FAKE_ERROR")
turns = 2 if name == "codex" and "resume" in args else 1
usage = dict(input_tokens=1200 * turns, output_tokens=300 * turns)
if name == "codex":
    emit(type="thread.started", thread_id="01a2-codex")
    emit(type="turn.started")
    if error:
        if "MULTIAGENTS_API_KEY" in env:
            key = env["MULTIAGENTS_API_KEY"]
            escaped = json.dumps(key).replace("/", r"\/").replace("<", r"\u003c")
            error += f" {key} {escaped}"
            print(error, file=sys.stderr)
        emit(type="error", message=error)
        emit(type="turn.failed", error=dict(message=error))
    else:
        emit(type="item.completed", item=dict(id="item_0", type="agent_message",
             text="Looking at the code.", phase="commentary"))
        if message:
            emit(type="item.completed", item=dict(id="item_1", type="agent_message",
                 text=message, phase="final_answer"))
        emit(type="turn.completed", usage=dict(usage, cached_input_tokens=1000 * turns, reasoning_output_tokens=0))
elif name == "agy":
    conversation = "3f7a-agy"
    usage.update(thinking_tokens=50, cache_read_tokens=0, total_tokens=1500)
    emit(event="init", conversation_id=conversation, init=dict(model="some-model", cwd=os.getcwd(), tools=[]))
    emit(event="step_update", step_update=dict(conversation_id=conversation, step_index=1,
         state="DONE", step_type="agent_response", usage=usage))
    result = dict(conversation_id=conversation, status="SUCCESS", response=message,
                  duration_seconds=8.9, num_turns=1, usage=usage)
    if denied:
        result["denied_actions"] = [dict(action="command", display_name="Bash")]
    if error:
        result.update(status="ERROR", response="", error=error)
    emit(event="result", result=result)
sys.exit(int(bool(error)))
