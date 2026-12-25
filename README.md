# multiagents

A Claude Code plugin. Claude plans and checks, Codex and Gemini write and review the code.

![Claude writes the task, Codex writes the code on a branch, Gemini reviews it, Claude merges it or sends it back](assets/flow.svg)

Codex runs on your ChatGPT plan and Gemini on your Google account, so the coding does not count against your Claude limit and you need no API key. Each task gets its own branch and folder, and your files do not change until Claude merges it.

## Install

```
claude plugin install multiagents --marketplace rudnytskyi1/multiagents
```

You also need git, Python 3.9 or newer, and at least one of these command-line tools, signed in: [Codex](https://github.com/openai/codex) or [Antigravity](https://antigravity.google/docs/cli), Google's agent for Gemini. Tested on macOS only.

Codex can lead instead of Claude:

```
codex plugin marketplace add rudnytskyi1/multiagents
codex plugin add multiagents@multiagents
```

## Use

Commit your work, open a new session and start your request with `/multiagents:lead`. In Codex, use `$multiagents:lead`.

![A shortened Claude Code session: Claude writes the task, Codex writes the CSV export, Antigravity approves it, Claude checks the diff, runs the tests and merges](assets/session.svg)

With both installed, Codex writes and Gemini (`antigravity`) reviews, unless you name someone else in your request. To swap them in all your projects, paste this into Claude Code:

```
!multiagents use antigravity --review codex
```

When Codex or Gemini hits its usage limit, Claude asks who should take over. If Claude itself runs out, Codex can take the lead. The work so far is kept.

## Your own model

Any service or local server with the OpenAI Responses API can write or review, for example OpenRouter, Fireworks, Kimi, Ollama or LM Studio. You need the Codex CLI for it, but no ChatGPT login. Paste this into Claude Code with your URL and model, then copy your API key and press Enter:

```
!pbpaste | multiagents add kimi --url https://api.moonshot.ai/v1 --model MODEL
```

The key is saved in the Keychain and does not show up in the chat. For a local server without a key, add `--no-key`.

## Safety

Use this only in repositories you trust. The agents work in a sandbox, but a repository's own Antigravity hooks and the tests that Claude runs are outside it. The agents can read your project, including ignored files such as `.env`. Codex and your own model can read your other files too. What they read goes to OpenAI, Google or the provider you added.
