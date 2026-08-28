import datetime
import json
import os

from . import capacity, config, llm, specs


def system_prompt(cfg):
    with open(config.path(cfg, "prompts", "router_system.md")) as f:
        tmpl = f.read()
    cap = capacity.summary(cfg)
    table = ", ".join(f"{k}≈{v}min" for k, v in cap["table"].items())
    return tmpl.replace("{{CAPACITY}}", cap["line"]).replace("{{SIZE_TABLE}}", table)


def _log_turn(cfg, user_msg, raw, action, parse_ok):
    """Every intake turn goes to runs/intake_log.jsonl — debugging now, and the
    labeled dataset for fine-tuning the router later."""
    try:
        os.makedirs(config.path(cfg, "runs"), exist_ok=True)
        with open(config.path(cfg, "runs", "intake_log.jsonl"), "a") as f:
            f.write(json.dumps({
                "ts": datetime.datetime.now().isoformat(timespec="seconds"),
                "model": cfg["router_model"],
                "user": user_msg,
                "raw": raw,
                "action": action,
                "parse_ok": parse_ok,
            }) + "\n")
    except Exception:
        pass


def route(cfg, history, message):
    """One intake turn: triage the user's message into reply / ask / queue.
    On queue, the spec file is written as a side effect."""
    msgs = (
        [{"role": "system", "content": system_prompt(cfg)}]
        + history[-16:]
        + [{"role": "user", "content": message}]
    )
    out = llm.chat(cfg, cfg["router_model"], msgs, max_tokens=800, temperature=0.2, timeout=180)
    text = out["message"].get("content") or ""
    data = llm.extract_json(text)

    if data is None and "{" in text:
        # The model attempted JSON but broke it — one corrective retry.
        retry = msgs + [
            {"role": "assistant", "content": text},
            {"role": "user", "content": "That was not valid JSON. Resend the exact same content as ONE valid JSON object and nothing else."},
        ]
        try:
            out2 = llm.chat(cfg, cfg["router_model"], retry, max_tokens=800, temperature=0.1, timeout=180)
            text2 = out2["message"].get("content") or ""
            data2 = llm.extract_json(text2)
            if data2 is not None:
                text, data = text2, data2
        except llm.LLMError:
            pass

    ok = bool(data) and data.get("action") in ("reply", "ask", "queue")
    _log_turn(cfg, message, text, (data or {}).get("action"), ok)

    if not ok:
        # Never dump raw broken JSON at the user.
        plain = text.strip()
        friendly = (
            plain if plain and "{" not in plain
            else "I fumbled the response format on that one (logged it). Mind resending or rephrasing?"
        )
        return {"action": "reply", "message": friendly, "raw": text}

    result = {
        "action": data["action"],
        "message": (data.get("message") or "").strip(),
        "raw": text,
    }

    if data["action"] == "queue":
        t = data.get("task") or {}
        if not isinstance(t, dict) or not (t.get("goal") or t.get("title")):
            result["action"] = "ask"
            result["message"] = result["message"] or "I need a bit more detail before queueing — what exactly should be done?"
            return result
        wd = os.path.expanduser(t.get("workdir", "").strip())
        if wd and not os.path.isdir(wd):
            result["warning"] = f"workdir not found on disk: {wd} — task will run in an isolated workspace instead"
            t["context"] = (t.get("context") or "") + f"\n(NOTE: user referred to workdir '{wd}' but it was not found at queue time.)"
            wd = ""
        t["workdir"] = wd
        task = specs.normalize(t)
        path = specs.write_task(cfg, task)
        result["task"] = task
        result["spec_path"] = path
        if not result["message"]:
            result["message"] = f"Queued: {task['title']} ({task['size']})"
        result["capacity"] = capacity.summary(cfg)["line"]

    return result
