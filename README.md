# run-when-im-asleep (rwia)

Bedtime task intake + overnight execution on local models. A small fast **router** model
(gemma-4-e2b — phone-class, so the intake client can later live on a phone) triages tasks
while you're awake; a big slow **night** model (Qwen3.8-27B via oMLX) executes them
unattended while you sleep. Latency stops mattering at night — quality is free.

Everything is stdlib Python (3.10+), zero dependencies. Both models are served by the
oMLX multi-model server already running on `:8000`.

## Quickstart

```bash
./rwia ui                 # bedtime web UI at http://127.0.0.1:8377 (chat + queue + capacity bar)
./rwia intake             # same thing as a terminal REPL; or one-shot: ./rwia intake "tonight do X"
./rwia status             # queue + capacity
./rwia night start        # run the queue (wraps caffeinate so the Mac can't sleep)
./rwia report             # morning report (also saved to runs/<night>/report.md)
```

Useful variants: `night start --once` (single task), `--task <id>`, `--dry-run`,
`--executor loop|codex`.

## Auto mode switching

The ⚙ settings panel in the UI configures sleep/wake times, executor, models, and the
**auto-switch** toggle. When enabled, a scheduler thread inside the UI server flips
modes on its own:

- **At sleep time** (and any time pending tasks appear during the window): warm the
  night model with a 1-token ping, then launch the night runner as a detached process.
  Tasks queued after bedtime get picked up within ~30s.
- **At wake time**: stop launching tasks (the runner's window guard), auto-generate the
  morning report, and warm the router model back up. The big model unloads itself via
  oMLX's idle TTL / LRU eviction — no explicit unload API exists, none is needed.
- The "Start night now" / "Stop night" button in the sidebar does the same switch
  manually; stopping kills the runner's whole process group and returns the interrupted
  task to pending.

Auto-switch only works while the UI server is running. To make that permanent, install
the launchd agent (starts at login, kept alive): `./rwia schedule install`
(`remove` / `status` to manage it). Config changes land in `config.json`, so CLI runs
see them too.

## How it works

**Router (intake).** Every message is triaged into one of three actions — `reply`
(answer inline), `ask` (≤3 clarifying questions while you're still awake), or `queue`.
A queued task is a markdown spec in `queue/pending/` with four load-bearing fields:
goal, context, size class (S/M/L), and a **mechanical success check** — a shell command
that must exit 0. Tasks without a checkable outcome get reshaped at intake.

**Capacity.** The router only classifies size; hour math comes from measured telemetry
(`runs/telemetry.jsonl`). Defaults S=15/M=45/L=90 min are replaced by real medians once a
class has 3+ successful runs. The UI bar shows planned vs usable sleep-window hours.

**Night runner.** Sequential execution under `caffeinate -ims`. Per task: isolated
workspace (unless the spec names a workdir), hard wall-clock budget (2× estimate),
success check after the executor claims done, one retry with *fresh* context, then
`handoff.md` on failure so a failed night still pays rent. Two consecutive infra
failures (server down) abort the night and return the task to pending.

**Executors.**
- `loop` (default): built-in agent loop using oMLX's native OpenAI function calling
  (bash / write_file / read_file / task_done). No external binaries.
- `codex`: Codex CLI as the harness via `codex exec`, pointed at oMLX through an
  **isolated `CODEX_HOME`** (`night/codex_home/` — your personal `~/.codex` is never
  touched). Flip `"executor": "codex"` in `config.json` once the binary runs.

### Codex setup (one-time)

macOS Gatekeeper may flag the npm-installed codex binary ("malware" popup) because it's
unsigned. Either allow it in System Settings → Privacy & Security after running
`codex --version`, or reinstall via Homebrew: `brew install codex`. Then verify the
omlx wiring:

```bash
cd ~/Documents/Joey-HQ-projects/run-when-im-asleep
CODEX_HOME=$PWD/night/codex_home OMLX_API_KEY=<key from config.json> \
  codex exec --skip-git-repo-check "create hello.txt containing OMLX-OK"
```

## Task spec format

```markdown
---
id: 20260827-2130-dedupe-feed-entries
title: Dedupe feed entries before storage
size: M
priority: 5
status: pending
created: 2026-08-27T21:30:00
workdir: /Users/joeywang/Documents/Joey-HQ-projects/focus-lab-feed-collector
success_check: npm test
max_attempts: 2
---

## Goal
...

## Context
...
```

Specs are plain files — edit, add, or delete them by hand freely.

## Roadmap

- git worktree isolation per repo task (morning review = `git diff`)
- router self-serve enrichment (let it read files/repos while triaging)
- launchd bedtime trigger; later Garmin sleep detection for automatic mode switch
- LoRA fine-tune of the router from its own logs (intake transcript → night outcome
  is labeled training data; mlx_lm trains locally)
- phone intake client hitting oMLX over LAN (gemma e2b runs on-device too)
- thermal printer morning receipt (deliberately left out of v0)
