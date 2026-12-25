---
name: lead
description: Lead other coding agents. You plan, write the task and judge the result, while Codex, Google Antigravity (Gemini) or the user's own model writes and reviews the code in a separate git worktree. Use when the user asks to give coding work to Codex, Gemini, Antigravity or another model, or to set up such a worker.
argument-hint: <what to build or fix>
allowed-tools: Edit(/.multiagents/*.md) Bash(multiagents run *) Bash(multiagents fix *) Bash(multiagents review *) Bash(multiagents status) Bash(multiagents providers)
---

# You lead, other models write the code

You understand the request, write the task, judge the result and answer to the user. Workers write the code, run the tests and do a first review. Do not write the code yourself, apart from a fix of a few lines.

`multiagents` is on PATH in Claude Code. Anywhere else, run `../../bin/multiagents` relative to this file. In Codex, run it outside the sandbox: workers need the network and their own sign-in.

## The loop

1. **Look first.** Read the code the request touches, so the task can name real files and conventions. Ask the user only about something that would change the result.
2. **Split.** One task is one change that can be merged on its own. Tasks that touch different files can run at the same time, one `run` each. Tasks that touch the same files run one after another. A submodule is a project root of its own, with its own task numbers: write its task files and run every command for it there.
3. **Write the task** to a file in `.multiagents` in the project root, for example `.multiagents/csv-export.md`. `run` keeps this folder out of Git.

   ```
   Add CSV export to the orders page

   1. An "Export CSV" button next to the filters, exporting the filtered rows.
   2. Dates as YYYY-MM-DD, UTF-8 with BOM so Excel opens it.
   Follow src/invoices/export.ts. Do not touch the API client.
   Done when: npm test passes, with a new test for quoting commas.
   ```

   The first line is the title, at most 72 characters, and becomes the commit message. The worker starts with this text and the last commit, and knows nothing of this conversation or of uncommitted changes. Include everything it needs, and quote the user where the exact wording matters.
4. **Run it** in the background. It takes minutes and prints a summary at the end. Do not edit in the task's folder until then: a review throws your edits away.

   ```
   multiagents run < .multiagents/csv-export.md
   ```
5. **Judge the result yourself.** Compare the diff with every requirement. A new file that Git ignores is not in it and would be lost. Run the tests in the printed folder, in a command of their own, and go back to the project root. Open the UI if it changed. The folder is a fresh checkout: ignored files such as node_modules or .venv exist only in the main one. Use them from there, and make sure that the tests import the code of the printed folder. The worker's report and the review are claims: check a finding before you act on it.
6. **Decide.**
   - `multiagents fix ID < .multiagents/NAME.md` sends numbered, concrete points to the same worker, which remembers the task. Always use a file: in double quotes the shell runs whatever stands in backticks.
   - `multiagents accept ID` merges the task as one commit and does not push. It stops at changes in the folder that are not staged: undo what your tests or a stopped worker left there and `git add` your own edits. `-m "..."` sets another commit message.
   - `multiagents drop ID` throws the task away.
   - After three rounds, stop: finish it yourself in the printed folder, give it to another provider with `fix ID --with NAME --review OTHER`, which gets the task and all feedback, or ask the user.
7. **Report** what changed, how you checked it and what is still open.

`multiagents status` lists the open tasks, also after an interruption.

## Who works

`multiagents providers` shows who is ready and who does what. Without a choice, the first ready one writes and another one reviews. If only one is ready, it also reviews, in a new conversation.

- For one task: `--with antigravity`, `--review codex`, `--review none`, or with a model: `--with antigravity:MODEL`. `agy models` lists the names. When the user names a vendor or a model, use it. If it is also the usual reviewer, name another one with `--review`, or it reviews its own work.
- For all tasks, in every project: `multiagents use codex --review antigravity`.
- `--network` lets the worker's commands use the network, for example to install packages, and start local servers for tests. It is off by default, and `fix` keeps it on. In Antigravity, local servers never work: give such a task and its review to another worker.
- When a worker has used up its limit, the work so far stays in the task. Tell the user, with the reset time if the message names one, and ask which of the others should take over. If the user has already named a stand-in, switch without asking.
  - The coder ran out: `multiagents fix ID "continue" --with NAME --review OTHER` hands over the task, all feedback and the work so far. OTHER can be NAME again, but not the used-up worker.
  - The reviewer ran out: the code is finished, and `multiagents review ID --with NAME` repeats only the review.
- When a worker is missing or signed out, tell the user the command that `multiagents providers` prints. They run it themselves.

## The user's own model

Any endpoint with the OpenAI Responses API can be a worker. It runs on the Codex CLI, which must be installed. Signing in to it is not needed. Never ask for the key in the chat and never put one in a command. Ask the user to paste this line themselves, with the `!`, and only then to copy the key and press Enter. The other way round, the line replaces the key in the clipboard:

```
!pbpaste | multiagents add NAME --url URL --model MODEL
```

URL is the base URL the service gives for OpenAI clients, usually ending in `/v1`. `pbpaste` is for macOS, on Linux it is `wl-paste` or `xclip -selection clipboard -o`. In a terminal the line works without the `!` and with the full path from `command -v multiagents`. For a local server without a key, add `--no-key` and run it yourself. If the model's context window is not about 128,000 tokens, add `--context N`.
