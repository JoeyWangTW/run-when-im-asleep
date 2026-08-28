import datetime
import json
import os
import re
import shutil
import subprocess
import time

from . import config, llm

MAX_TOOL_OUTPUT = 6000
MAX_TRANSCRIPT_CHARS = 140_000

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a shell command in the task working directory and get stdout+stderr.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write full content to a file (path relative to the working directory).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file (path relative to the working directory).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "task_done",
            "description": "Call when the task is complete and the success check passes.",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
]


def task_prompt(cfg, task, workdir):
    with open(config.path(cfg, "prompts", "executor_task.md")) as f:
        tmpl = f.read()
    check = task.get("success_check") or "(none defined — finish the goal and describe what you verified)"
    return (
        tmpl.replace("{{TITLE}}", task["title"])
        .replace("{{SIZE}}", task["size"])
        .replace("{{GOAL}}", task.get("goal") or task.get("body", ""))
        .replace("{{CONTEXT}}", task.get("context") or "(none)")
        .replace("{{WORKDIR}}", workdir)
        .replace("{{SUCCESS_CHECK}}", check)
    )


def _log(log_path, event, detail=""):
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    with open(log_path, "a") as f:
        f.write(f"[{ts}] {event} {detail}\n".replace("\n\n", "\n"))


def _resolve(workdir, p):
    p = os.path.expanduser(p)
    return p if os.path.isabs(p) else os.path.join(workdir, p)


def run_loop(cfg, task, workdir, log_path, deadline_ts):
    """Built-in agent loop: chat with the night model using native tool calls."""
    prompt = task_prompt(cfg, task, workdir)
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": "Begin now. You are unattended — never wait for input."},
    ]
    tokens = 0
    nudged = False
    _log(log_path, "loop:start", task["id"])

    for turn in range(60):
        remaining = deadline_ts - time.time()
        if remaining < 30:
            _log(log_path, "loop:timeout")
            return {"done": False, "reason": "wall-clock timeout", "turns": turn, "tokens": tokens}

        try:
            out = llm.chat(
                cfg, cfg["night_model"], messages, tools=TOOLS,
                max_tokens=3000, temperature=0.4, timeout=min(900, max(120, remaining)),
            )
        except llm.LLMError as e:
            _log(log_path, "loop:llm-error", str(e)[:300])
            return {"done": False, "reason": f"llm error: {e}", "turns": turn, "tokens": tokens, "infra_error": True}

        tokens += (out.get("usage") or {}).get("completion_tokens", 0) or 0
        m = out["message"]
        assistant = {"role": "assistant", "content": m.get("content") or ""}
        if m.get("tool_calls"):
            assistant["tool_calls"] = m["tool_calls"]
        messages.append(assistant)

        if not m.get("tool_calls"):
            _log(log_path, "loop:text", (m.get("content") or "")[:200])
            if nudged:
                return {"done": False, "reason": "model stopped without task_done", "turns": turn, "tokens": tokens}
            messages.append({
                "role": "user",
                "content": "If the task is complete and verified, call task_done with a summary. Otherwise continue working with tools.",
            })
            nudged = True
            continue
        nudged = False

        for tc in m["tool_calls"]:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if name == "task_done":
                summary = args.get("summary", "")
                _log(log_path, "loop:done", summary[:300])
                return {"done": True, "reason": "task_done", "summary": summary, "turns": turn, "tokens": tokens}
            result = _run_tool(name, args, workdir, log_path, deadline_ts)
            messages.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": result})

        _compact(messages)

    return {"done": False, "reason": "turn limit reached", "turns": 60, "tokens": tokens}


def _run_tool(name, args, workdir, log_path, deadline_ts):
    if name == "bash":
        cmd = args.get("command", "")
        _log(log_path, "tool:bash", cmd[:300])
        timeout = min(300, max(20, deadline_ts - time.time()))
        try:
            p = subprocess.run(
                ["/bin/sh", "-c", cmd], cwd=workdir, capture_output=True,
                text=True, timeout=timeout,
            )
            out = (p.stdout or "") + (p.stderr or "")
            out = out[:MAX_TOOL_OUTPUT] + ("\n...[truncated]" if len(out) > MAX_TOOL_OUTPUT else "")
            return f"exit={p.returncode}\n{out}"
        except subprocess.TimeoutExpired:
            return f"error: command timed out after {int(timeout)}s"
        except Exception as e:
            return f"error: {e}"
    if name == "write_file":
        p = _resolve(workdir, args.get("path", "out.txt"))
        _log(log_path, "tool:write_file", p)
        try:
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            with open(p, "w") as f:
                f.write(args.get("content", ""))
            return f"wrote {len(args.get('content', ''))} chars to {p}"
        except Exception as e:
            return f"error: {e}"
    if name == "read_file":
        p = _resolve(workdir, args.get("path", ""))
        _log(log_path, "tool:read_file", p)
        try:
            with open(p) as f:
                data = f.read(MAX_TOOL_OUTPUT + 1)
            return data[:MAX_TOOL_OUTPUT] + ("\n...[truncated]" if len(data) > MAX_TOOL_OUTPUT else "")
        except Exception as e:
            return f"error: {e}"
    return f"error: unknown tool {name}"


def _compact(messages):
    total = sum(len(str(m.get("content") or "")) for m in messages)
    if total <= MAX_TRANSCRIPT_CHARS:
        return
    # Drop oldest tool outputs first; the model keeps its own NOTES.md as durable memory.
    for m in messages[2:-6]:
        if m.get("role") == "tool" and len(m.get("content") or "") > 200:
            m["content"] = "[older tool output truncated — re-run the command if needed]"
            total = sum(len(str(x.get("content") or "")) for x in messages)
            if total <= MAX_TRANSCRIPT_CHARS:
                return


def run_codex(cfg, task, workdir, log_path, deadline_ts):
    """Codex CLI harness: `codex exec` pointed at omlx via an isolated CODEX_HOME.
    Model/provider/sandbox policy live in night/codex_home/config.toml."""
    env = dict(os.environ)
    home = config.path(cfg, "night", "codex_home")
    # config.toml is untracked (codex appends local state to it) — seed it on fresh clones.
    if not os.path.exists(os.path.join(home, "config.toml")) and os.path.exists(os.path.join(home, "config.example.toml")):
        shutil.copy(os.path.join(home, "config.example.toml"), os.path.join(home, "config.toml"))
    env["CODEX_HOME"] = home
    env["OMLX_API_KEY"] = cfg.get("api_key", "")
    prompt = task_prompt(cfg, task, workdir) + "\n\nWork in the current directory. You are unattended."
    cmd = [cfg["codex"]["bin"], "exec", "--skip-git-repo-check", *cfg["codex"].get("extra_args", []), prompt]
    _log(log_path, "codex:start", " ".join(cmd[:3]))
    try:
        with open(log_path, "a") as lf:
            proc = subprocess.Popen(cmd, cwd=workdir, env=env, stdout=lf, stderr=subprocess.STDOUT)
            try:
                proc.wait(timeout=max(60, deadline_ts - time.time()))
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                _log(log_path, "codex:killed", "wall-clock timeout")
                return {"done": False, "reason": "wall-clock timeout", "tokens": 0}
    except FileNotFoundError:
        return {"done": False, "reason": f"codex binary not found: {cfg['codex']['bin']}", "infra_error": True, "tokens": 0}
    _log(log_path, "codex:exit", str(proc.returncode))
    return {
        "done": proc.returncode == 0,
        "reason": f"codex exit {proc.returncode}",
        "tokens": _codex_tokens(log_path),
        "summary": _codex_summary(log_path),
    }


def _codex_summary(log_path):
    """The task prompt asks the executor to end with a 'DONE: ...' line — surface it in reports."""
    try:
        with open(log_path) as f:
            matches = re.findall(r"^DONE:\s*(.+)$", f.read(), re.M)
        return matches[-1].strip() if matches else ""
    except Exception:
        return ""


def _codex_tokens(log_path):
    """codex exec prints 'tokens used\\n<n>' — omlx's stats.json flushes lazily, so this is the reliable count."""
    try:
        with open(log_path) as f:
            matches = re.findall(r"tokens used\s*\n?\s*([\d,]+)", f.read())
        return int(matches[-1].replace(",", "")) if matches else 0
    except Exception:
        return 0


def run(cfg, executor, task, workdir, log_path, deadline_ts):
    fn = run_codex if executor == "codex" else run_loop
    return fn(cfg, task, workdir, log_path, deadline_ts)
