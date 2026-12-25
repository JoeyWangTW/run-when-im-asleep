import datetime
import glob
import json
import os
import subprocess
import time

from . import capacity, config, executors, specs


def _night_id():
    return datetime.date.today().isoformat()


def _night_dir(cfg, night_id):
    d = config.path(cfg, "runs", night_id)
    os.makedirs(d, exist_ok=True)
    return d


def load_state(cfg, night_id=None):
    night_id = night_id or latest_night(cfg)
    if not night_id:
        return None
    p = os.path.join(_night_dir(cfg, night_id), "state.json")
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return None


def latest_night(cfg):
    root = config.path(cfg, "runs")
    if not os.path.isdir(root):
        return None
    nights = sorted(
        n for n in os.listdir(root)
        if os.path.isdir(os.path.join(root, n)) and n[:4].isdigit()
    )
    return nights[-1] if nights else None


def _save_state(cfg, state):
    p = os.path.join(_night_dir(cfg, state["night"]), "state.json")
    with open(p, "w") as f:
        json.dump(state, f, indent=2)


def _omlx_completion_tokens(cfg):
    try:
        p = os.path.expanduser(cfg.get("omlx_stats_path", ""))
        with open(p) as f:
            return json.load(f).get("total_completion_tokens", 0)
    except Exception:
        return None


def start(cfg, once=False, task_id=None, executor=None, dry=False):
    executor = executor or cfg["executor"]
    night_id = _night_id()
    state = load_state(cfg, night_id) or {"night": night_id, "started": None, "tasks": {}}
    state["started"] = state["started"] or datetime.datetime.now().isoformat(timespec="seconds")
    table = capacity.size_table(cfg)
    end_dt = capacity.night_end_datetime(cfg)

    st = runner_status(cfg)
    if st["running"] and st["pid"] != os.getpid():
        print(f"another night runner is already active (pid {st['pid']}, night {st['night']}) — not starting.")
        return
    recovered = recover_stale(cfg)
    if recovered:
        print(f"recovered {recovered} stale running task(s) back to pending")

    queue = specs.pending(cfg)
    if task_id:
        queue = [t for t in queue if t["id"] == task_id or t["id"].endswith(task_id)]
    if not queue:
        print("nothing to run: queue is empty" + (f" (no match for {task_id})" if task_id else ""))
        return

    print(f"night {night_id} — executor={executor}, {len(queue)} task(s) pending, window closes {end_dt:%H:%M}")
    if dry:
        for t in queue:
            print(f"  would run [{t['size']}] {t['id']} ({table.get(t['size'])}m est)")
        return

    ndir = _night_dir(cfg, night_id)
    pidfile = os.path.join(ndir, "runner.pid")
    with open(pidfile, "w") as f:
        f.write(str(os.getpid()))

    caff = None
    try:
        caff = subprocess.Popen(["caffeinate", "-ims"])
    except FileNotFoundError:
        pass

    infra_failures = 0
    ran = 0
    try:
        while True:
            queue = specs.pending(cfg)
            if task_id:
                queue = [t for t in queue if t["id"] == task_id or t["id"].endswith(task_id)]
            if not queue:
                print("queue drained.")
                break
            t = queue[0]
            est = table.get(t["size"], table["M"])
            remaining = (end_dt - datetime.datetime.now()).total_seconds() / 60
            if not (once or task_id) and remaining < est:
                print(f"window nearly closed ({remaining:.0f}m left < {est}m est) — stopping.")
                break

            result = run_one(cfg, t, night_id, executor, est, state)
            ran += 1
            if result.get("infra_error"):
                infra_failures += 1
                if infra_failures >= 2:
                    print("two consecutive infrastructure failures — aborting night (task returned to pending).")
                    break
            else:
                infra_failures = 0
            if once or task_id:
                break
    finally:
        if caff:
            caff.terminate()
        try:
            os.remove(pidfile)
        except OSError:
            pass
        state["finished"] = datetime.datetime.now().isoformat(timespec="seconds")
        _save_state(cfg, state)

    done = sum(1 for v in state["tasks"].values() if v.get("success"))
    print(f"night {night_id}: ran {ran}, {done} succeeded total. `./rwia report` for details.")


def run_one(cfg, task, night_id, executor, est_min, state):
    ndir = _night_dir(cfg, night_id)
    tdir = os.path.join(ndir, task["id"])
    os.makedirs(tdir, exist_ok=True)
    log_path = os.path.join(tdir, "executor.log")

    task = specs.move(cfg, task, "running")
    workdir = task["workdir"]
    if workdir and not os.path.isdir(workdir):
        task = specs.move(cfg, task, "failed")
        _record(cfg, state, task, est_min, 0, 0, False, False, executor, 0, "workdir missing")
        print(f"  ✗ {task['id']}: workdir missing, skipped")
        return {"infra_error": False}
    if not workdir:
        workdir = os.path.join(tdir, "workspace")
        os.makedirs(workdir, exist_ok=True)

    budget_min = max(2 * est_min, est_min + 20)
    deadline_ts = time.time() + budget_min * 60
    tokens_before = _omlx_completion_tokens(cfg)
    t0 = time.time()
    print(f"  ▶ {task['id']} [{task['size']}] est {est_min}m, budget {budget_min:.0f}m, workdir {workdir}")

    attempts = 0
    success = False
    verified = False
    last = {}
    run_task = dict(task)
    for attempt in range(1, task["max_attempts"] + 1):
        attempts = attempt
        last = executors.run(cfg, executor, run_task, workdir, log_path, deadline_ts)
        if last.get("infra_error"):
            break
        ok, verified, check_out = _success_check(task, workdir, last)
        if ok:
            success = True
            break
        # Fresh context on retry, with a note about what just failed.
        note = f"\nPREVIOUS ATTEMPT FAILED. Executor said: {last.get('reason')}. "
        if check_out:
            note += f"Success check output:\n{check_out[:1500]}"
        run_task = dict(task)
        run_task["context"] = (task.get("context") or "") + note
        if time.time() > deadline_ts - 120:
            break

    actual_min = round((time.time() - t0) / 60, 1)
    tokens_after = _omlx_completion_tokens(cfg)
    # omlx flushes stats.json lazily, so the delta can read 0 — trust whichever count is larger.
    stats_delta = (tokens_after - tokens_before) if (tokens_before is not None and tokens_after is not None) else 0
    tokens = max(stats_delta, last.get("tokens", 0) or 0)

    if last.get("infra_error"):
        task = specs.move(cfg, task, "pending")
        print(f"  ⚠ {task['id']}: infra error ({last.get('reason')}) — returned to pending")
        _record(cfg, state, task, est_min, actual_min, attempts, False, False, executor, tokens, last.get("reason", ""), record_telemetry=False)
        return {"infra_error": True}

    if success:
        task = specs.move(cfg, task, "done")
        print(f"  ✓ {task['id']} in {actual_min}m ({attempts} attempt(s), ~{tokens} tok)")
    else:
        task = specs.move(cfg, task, "failed")
        _ensure_handoff(tdir, workdir, log_path, last)
        print(f"  ✗ {task['id']} after {actual_min}m: {last.get('reason')}")

    _record(cfg, state, task, est_min, actual_min, attempts, success, verified, executor, tokens, last.get("reason", ""), summary=last.get("summary", ""))
    return {"infra_error": False}


def _success_check(task, workdir, result):
    check = task.get("success_check")
    if not check:
        # Nothing to verify — trust the executor, but only if it actually claims to be
        # done. A timeout, turn limit or non-zero codex exit is a failure.
        return bool(result.get("done")), False, ""
    try:
        p = subprocess.run(
            ["/bin/sh", "-c", check], cwd=workdir, capture_output=True,
            text=True, timeout=300, env={**os.environ, "WORKDIR": workdir},
        )
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode == 0, True, out
    except Exception as e:
        return False, True, f"check error: {e}"


def _ensure_handoff(tdir, workdir, log_path, last):
    for cand in (os.path.join(workdir, "handoff.md"), os.path.join(tdir, "handoff.md")):
        if os.path.exists(cand):
            return
    tail = ""
    if os.path.exists(log_path):
        with open(log_path) as f:
            tail = "".join(f.readlines()[-60:])
    with open(os.path.join(tdir, "handoff.md"), "w") as f:
        f.write(f"# Auto-handoff (executor did not write one)\n\nOutcome: {last.get('reason')}\n\n## Log tail\n```\n{tail}\n```\n")


def _record(cfg, state, task, est_min, actual_min, attempts, success, verified, executor, tokens, reason, summary="", record_telemetry=True):
    entry = {
        "title": task["title"], "size": task["size"], "est_min": est_min,
        "actual_min": actual_min, "attempts": attempts, "success": success,
        "verified": verified, "executor": executor, "tokens": tokens,
        "reason": reason, "summary": summary,
        "finished": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    state["tasks"][task["id"]] = entry
    _save_state(cfg, state)
    if record_telemetry:
        capacity.record(cfg, {"night": state["night"], "task_id": task["id"], **entry})


def runner_status(cfg):
    """Is a night runner alive right now? Detected via runs/<night>/runner.pid,
    so manually-started and auto-started runs are both visible."""
    result = {"running": False, "pid": None, "night": None, "done": 0, "failed": 0, "current": None}
    for pf in glob.glob(os.path.join(config.path(cfg, "runs"), "*", "runner.pid")):
        try:
            pid = int(open(pf).read().strip())
        except (ValueError, OSError):
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                os.remove(pf)  # stale pidfile from a killed runner
            except OSError:
                pass
            continue
        except PermissionError:
            pass
        nid = os.path.basename(os.path.dirname(pf))
        st = load_state(cfg, nid) or {}
        vals = list(st.get("tasks", {}).values())
        running_dir = config.path(cfg, "queue", "running")
        cur = sorted(n for n in os.listdir(running_dir) if n.endswith(".md")) if os.path.isdir(running_dir) else []
        result.update(
            running=True, pid=pid, night=nid,
            done=sum(1 for v in vals if v.get("success")),
            failed=sum(1 for v in vals if not v.get("success")),
            current=cur[0][:-3] if cur else None,
        )
        return result
    return result


def recover_stale(cfg):
    """Move specs stranded in queue/running/ (crashed or killed runner) back to pending."""
    if runner_status(cfg)["running"]:
        return 0
    d = config.path(cfg, "queue", "running")
    n = 0
    if os.path.isdir(d):
        for name in sorted(os.listdir(d)):
            if name.endswith(".md"):
                specs.move(cfg, specs.parse(os.path.join(d, name)), "pending")
                n += 1
    return n
