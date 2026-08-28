import copy
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULTS = {
    "base_url": "http://127.0.0.1:8000/v1",
    "api_key": "",
    "router_model": "mlx-community--gemma-4-e2b-it-4bit",
    "night_model": "Qwen3.8-27B-oQ4e-mtp",
    "executor": "loop",  # "loop" (built-in tool loop) or "codex" (codex exec harness)
    "ui_port": 8377,
    "sleep": {"start": "23:30", "end": "07:30"},
    "auto_start": False,   # scheduler flips modes automatically when the UI server is running
    "warm_models": True,   # 1-token warm-up ping on each mode switch
    "size_minutes": {"S": 15, "M": 45, "L": 90},
    "overhead_factor": 0.9,  # fraction of the sleep window considered usable
    "codex": {"bin": "codex", "extra_args": []},
    "omlx_stats_path": "~/.omlx/stats.json",
}


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v


def load():
    cfg = copy.deepcopy(DEFAULTS)
    p = os.path.join(ROOT, "config.json")
    if os.path.exists(p):
        with open(p) as f:
            _merge(cfg, json.load(f))
    cfg["root"] = ROOT
    return cfg


def path(cfg, *parts):
    p = os.path.join(cfg["root"], *parts)
    return p


EDITABLE = ("sleep", "auto_start", "warm_models", "executor", "router_model", "night_model")


def save(cfg, changes):
    """Merge validated changes into the live cfg and persist them to config.json,
    preserving any keys the changes don't touch."""
    _merge(cfg, changes)
    p = os.path.join(ROOT, "config.json")
    disk = {}
    if os.path.exists(p):
        with open(p) as f:
            disk = json.load(f)
    _merge(disk, changes)
    with open(p, "w") as f:
        json.dump(disk, f, indent=2)
        f.write("\n")
