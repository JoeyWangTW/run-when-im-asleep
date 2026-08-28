import os

from . import capacity, config, night


def build(cfg, night_id=None):
    night_id = night_id or night.latest_night(cfg)
    state = night.load_state(cfg, night_id) if night_id else None
    if not state or not state.get("tasks"):
        return "No completed night runs yet."

    tasks = state["tasks"]
    done = {k: v for k, v in tasks.items() if v.get("success")}
    failed = {k: v for k, v in tasks.items() if not v.get("success")}
    total_min = sum(v.get("actual_min") or 0 for v in tasks.values())
    total_tok = sum(v.get("tokens") or 0 for v in tasks.values())

    lines = [
        f"# Night report — {state['night']}",
        "",
        f"{len(tasks)} task(s): {len(done)} ✓ / {len(failed)} ✗ — "
        f"{total_min / 60:.1f}h of work, ~{total_tok:,} tokens generated",
        "",
    ]
    for tid, v in tasks.items():
        mark = "✓" if v.get("success") else "✗"
        ver = "" if v.get("verified") else " (unverified — no success_check)"
        lines.append(f"## {mark} {v['title']}  [{v['size']}, {v.get('actual_min')}m, {v.get('attempts')} attempt(s)]{ver if v.get('success') else ''}")
        if v.get("success") and v.get("summary"):
            lines.append(f"- {v['summary'][:400]}")
        if not v.get("success"):
            lines.append(f"- reason: {v.get('reason')}")
            hpath = _handoff_path(cfg, state["night"], tid)
            if hpath:
                with open(hpath) as f:
                    excerpt = f.read()[:600]
                lines.append(f"- handoff: `{os.path.relpath(hpath, cfg['root'])}`")
                lines.append("```\n" + excerpt + "\n```")
        lines.append("")

    table = capacity.size_table(cfg)
    lines.append(f"Size table (updated from telemetry): {table}")
    md = "\n".join(lines)

    out = os.path.join(config.path(cfg, "runs", state["night"]), "report.md")
    with open(out, "w") as f:
        f.write(md + "\n")
    return md


def _handoff_path(cfg, night_id, tid):
    for cand in (
        config.path(cfg, "runs", night_id, tid, "workspace", "handoff.md"),
        config.path(cfg, "runs", night_id, tid, "handoff.md"),
    ):
        if os.path.exists(cand):
            return cand
    return None
