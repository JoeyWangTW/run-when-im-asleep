import datetime
import os
import re
import shutil

from . import config

INT_FIELDS = {"priority", "max_attempts"}
FM_FIELDS = [
    "id", "title", "size", "priority", "status", "created",
    "workdir", "success_check", "max_attempts",
]


def _qdir(cfg, name):
    d = config.path(cfg, "queue", name)
    os.makedirs(d, exist_ok=True)
    return d


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:40] or "task"


def new_id(title):
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + slugify(title)


def normalize(task):
    t = dict(task)
    t["title"] = (t.get("title") or "untitled task").strip()
    t.setdefault("id", new_id(t["title"]))
    if t.get("size") not in ("S", "M", "L"):
        t["size"] = "M"
    try:
        t["priority"] = int(t.get("priority", 5))
    except (TypeError, ValueError):
        t["priority"] = 5
    try:
        t["max_attempts"] = int(t.get("max_attempts", 2))
    except (TypeError, ValueError):
        t["max_attempts"] = 2
    t.setdefault("status", "pending")
    t.setdefault("created", datetime.datetime.now().isoformat(timespec="seconds"))
    t["workdir"] = (t.get("workdir") or "").strip()
    t["success_check"] = (t.get("success_check") or "").strip()
    t["goal"] = (t.get("goal") or "").strip()
    t["context"] = (t.get("context") or "").strip()
    return t


def to_text(t):
    lines = ["---"]
    for k in FM_FIELDS:
        v = t.get(k, "")
        lines.append(f"{k}: {v}")
    lines += ["---", "", "## Goal", t.get("goal", ""), "", "## Context", t.get("context", ""), ""]
    return "\n".join(lines)


def parse(path):
    with open(path) as f:
        raw = f.read()
    t = {"path": path}
    lines = raw.split("\n")
    if lines and lines[0].strip() == "---":
        try:
            close = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
        except StopIteration:
            close = 0
        for line in lines[1:close]:
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            k, v = k.strip(), v.strip()
            if k in INT_FIELDS:
                try:
                    v = int(v)
                except ValueError:
                    v = 5 if k == "priority" else 2
            t[k] = v
        body = "\n".join(lines[close + 1:])
    else:
        body = raw
    t["body"] = body.strip()
    for section in ("Goal", "Context"):
        m = re.search(rf"^##\s*{section}\s*\n(.*?)(?=^##\s|\Z)", body, re.S | re.M)
        if m:
            t[section.lower()] = m.group(1).strip()
    return normalize(t)


def write_task(cfg, task):
    t = normalize(task)
    p = os.path.join(_qdir(cfg, "pending"), f"{t['id']}.md")
    with open(p, "w") as f:
        f.write(to_text(t))
    return p


def pending(cfg):
    d = _qdir(cfg, "pending")
    tasks = [parse(os.path.join(d, n)) for n in sorted(os.listdir(d)) if n.endswith(".md")]
    return sorted(tasks, key=lambda t: (t["priority"], t["created"]))


def move(cfg, task, dest_status):
    """Move a spec file into queue/<dest_status>/ and update its status field."""
    task = dict(task)
    task["status"] = dest_status
    dest = os.path.join(_qdir(cfg, dest_status), os.path.basename(task["path"]))
    with open(task["path"]) as f:
        raw = f.read()
    raw = re.sub(r"^status:.*$", f"status: {dest_status}", raw, count=1, flags=re.M)
    with open(dest, "w") as f:
        f.write(raw)
    os.remove(task["path"])
    task["path"] = dest
    return task


def trash(cfg, task):
    dest = os.path.join(_qdir(cfg, "trash"), os.path.basename(task["path"]))
    shutil.move(task["path"], dest)


def set_priority(cfg, task, priority):
    with open(task["path"]) as f:
        raw = f.read()
    raw = re.sub(r"^priority:.*$", f"priority: {int(priority)}", raw, count=1, flags=re.M)
    with open(task["path"], "w") as f:
        f.write(raw)


def min_priority(cfg):
    tasks = pending(cfg)
    return min((t["priority"] for t in tasks), default=5)
