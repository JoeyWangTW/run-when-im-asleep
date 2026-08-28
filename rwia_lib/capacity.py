import datetime
import json
import os
import statistics

from . import config, specs


def telemetry_path(cfg):
    return config.path(cfg, "runs", "telemetry.jsonl")


def telemetry(cfg):
    p = telemetry_path(cfg)
    rows = []
    if os.path.exists(p):
        with open(p) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return rows


def record(cfg, row):
    os.makedirs(os.path.dirname(telemetry_path(cfg)), exist_ok=True)
    with open(telemetry_path(cfg), "a") as f:
        f.write(json.dumps(row) + "\n")


def size_table(cfg):
    """Configured size->minutes defaults, overridden by measured medians once
    a class has >=3 successful runs. Estimates come from telemetry, not model vibes."""
    table = dict(cfg["size_minutes"])
    samples = {}
    for row in telemetry(cfg):
        if row.get("success") and row.get("actual_min"):
            samples.setdefault(row.get("size", "M"), []).append(row["actual_min"])
    for k, v in samples.items():
        if len(v) >= 3 and k in table:
            table[k] = max(5, round(statistics.median(v)))
    return table


def window_minutes(cfg):
    start = _parse_hhmm(cfg["sleep"]["start"])
    end = _parse_hhmm(cfg["sleep"]["end"])
    minutes = (end - start) % (24 * 60)
    if minutes == 0:
        minutes = 8 * 60
    return int(minutes * cfg.get("overhead_factor", 0.9))


def night_end_datetime(cfg, now=None):
    """The wall-clock datetime when tonight's window closes."""
    now = now or datetime.datetime.now()
    eh, em = divmod(_parse_hhmm(cfg["sleep"]["end"]), 60)
    end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
    if end <= now:
        end += datetime.timedelta(days=1)
    return end


def _parse_hhmm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def summary(cfg):
    table = size_table(cfg)
    tasks = specs.pending(cfg)
    est = sum(table.get(t["size"], table["M"]) for t in tasks)
    usable = window_minutes(cfg)
    room = usable - est
    smallest = min(table.values())
    if room >= smallest:
        verdict = f"room for more (~{room // smallest} more S-size)"
    elif room >= 0:
        verdict = "effectively full"
    else:
        verdict = f"OVER BUDGET by {-room} min — consider dropping something"
    line = (
        f"{len(tasks)} task(s) queued ≈ {est / 60:.1f}h planned of "
        f"{usable / 60:.1f}h usable — {verdict}"
    )
    return {
        "count": len(tasks),
        "est_min": est,
        "usable_min": usable,
        "room_min": room,
        "table": table,
        "line": line,
    }
