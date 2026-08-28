"""Auto mode switching: watches the clock and flips between day (intake) and
night (execution) modes. Runs as a daemon thread inside the UI server.

Model load/unload: "load" is a 1-token warm-up ping; "unload" is delegated to
oMLX itself (per-model idle TTL + LRU eviction under its memory guard) since it
exposes no explicit unload endpoint.
"""
import datetime
import os
import signal
import subprocess
import sys
import time

from . import config, llm, night, report, specs

CHECK_SECONDS = 30
RESPAWN_SPACING_SECONDS = 300  # don't relaunch the runner more than once per 5 min

_last_spawn = [0.0]


def _hhmm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def in_window(cfg, now=None):
    """True when the current wall-clock time is inside the sleep window."""
    now = now or datetime.datetime.now()
    cur = now.hour * 60 + now.minute
    start, end = _hhmm(cfg["sleep"]["start"]), _hhmm(cfg["sleep"]["end"])
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def next_transition(cfg, now=None):
    now = now or datetime.datetime.now()
    best = None
    for kind, key in (("sleep", "start"), ("wake", "end")):
        h, m = (int(x) for x in cfg["sleep"][key].split(":"))
        at = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if at <= now:
            at += datetime.timedelta(days=1)
        if best is None or at < best[0]:
            best = (at, kind)
    return {"at": best[0].isoformat(timespec="minutes"), "kind": best[1]}


def warm(cfg, model):
    """Load a model by sending a 1-token request. Cheap if already resident."""
    try:
        llm.chat(cfg, model, [{"role": "user", "content": "ping"}],
                 max_tokens=1, temperature=0, timeout=600)
        return True
    except Exception:
        return False


def start_night_process(cfg):
    """Launch the night runner as a detached process (survives a UI restart)."""
    st = night.runner_status(cfg)
    if st["running"]:
        return st
    runs = config.path(cfg, "runs")
    os.makedirs(runs, exist_ok=True)
    rwia = os.path.join(cfg["root"], "rwia")
    log = open(os.path.join(runs, "autostart.log"), "a")
    log.write(f"\n--- spawn night runner {datetime.datetime.now().isoformat(timespec='seconds')} ---\n")
    log.flush()
    subprocess.Popen(
        [sys.executable, rwia, "night", "start"],
        cwd=cfg["root"], stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log.close()
    _last_spawn[0] = time.time()
    time.sleep(1.0)
    return night.runner_status(cfg)


def stop_night(cfg):
    """Terminate a running night (process group: runner + caffeinate + executor)."""
    st = night.runner_status(cfg)
    if not st["running"]:
        return st
    try:
        os.killpg(os.getpgid(st["pid"]), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(st["pid"], signal.SIGTERM)
        except OSError:
            pass
    time.sleep(1.5)
    night.recover_stale(cfg)
    return night.runner_status(cfg)


def _tick(cfg, prev_in):
    now_in = in_window(cfg)
    auto = cfg.get("auto_start")

    if auto and now_in:
        # Spawn (or respawn, e.g. for tasks queued after bedtime) whenever there is
        # pending work, no live runner, and we haven't just spawned.
        if (
            specs.pending(cfg)
            and not night.runner_status(cfg)["running"]
            and time.time() - _last_spawn[0] > RESPAWN_SPACING_SECONDS
        ):
            _last_spawn[0] = time.time()
            if cfg.get("warm_models"):
                warm(cfg, cfg["night_model"])
            start_night_process(cfg)

    if auto and prev_in and not now_in:
        # Wake transition: morning report, then bring the router back up.
        # The big model retires on its own via oMLX's idle TTL / LRU eviction.
        try:
            report.build(cfg)
        except Exception:
            pass
        if cfg.get("warm_models"):
            warm(cfg, cfg["router_model"])

    return now_in


def run_forever(cfg):
    prev = in_window(cfg)
    while True:
        try:
            prev = _tick(cfg, prev)
        except Exception:
            pass  # the scheduler must never die
        time.sleep(CHECK_SECONDS)


# --- launchd persistence (optional, installed only on request) ---

PLIST_LABEL = "com.joeywang.rwia.ui"


def _plist_path():
    return os.path.expanduser(f"~/Library/LaunchAgents/{PLIST_LABEL}.plist")


def _plist_body(cfg):
    log = config.path(cfg, "runs", "ui.log")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{sys.executable}</string>
    <string>{os.path.join(cfg["root"], "rwia")}</string>
    <string>ui</string>
  </array>
  <key>WorkingDirectory</key><string>{cfg["root"]}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
"""


def schedule(cfg, op):
    """rwia schedule install|remove|status — keep the UI (and its scheduler) alive via launchd."""
    path = _plist_path()
    uid = os.getuid()
    if op == "install":
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(_plist_body(cfg))
        r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", path], capture_output=True, text=True)
        if r.returncode != 0:
            r = subprocess.run(["launchctl", "load", "-w", path], capture_output=True, text=True)
        print(f"installed {path}" + ("" if r.returncode == 0 else f" (launchctl said: {r.stderr.strip() or r.stdout.strip()})"))
        print("the UI server now starts at login and stays alive; auto mode switching works whenever it runs.")
    elif op == "remove":
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{PLIST_LABEL}"], capture_output=True)
        subprocess.run(["launchctl", "unload", path], capture_output=True)
        if os.path.exists(path):
            os.remove(path)
        print("removed launchd agent")
    else:
        r = subprocess.run(["launchctl", "print", f"gui/{uid}/{PLIST_LABEL}"], capture_output=True, text=True)
        print("loaded" if r.returncode == 0 else "not loaded")
        print(f"plist {'present' if os.path.exists(path) else 'absent'}: {path}")
