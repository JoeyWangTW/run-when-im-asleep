import json
import re
import time
import urllib.error
import urllib.request


class LLMError(Exception):
    pass


def chat(cfg, model, messages, tools=None, max_tokens=2048, temperature=0.3, timeout=900):
    """One chat-completions call against the configured OpenAI-compatible server."""
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    data = json.dumps(body).encode()
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"

    last = None
    for attempt in range(2):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                resp = json.load(r)
            choice = resp["choices"][0]
            return {
                "message": choice["message"],
                "finish_reason": choice.get("finish_reason"),
                "usage": resp.get("usage", {}),
            }
        except urllib.error.HTTPError as e:
            detail = e.read()[:400].decode(errors="replace")
            if e.code >= 500 and attempt == 0:
                last = f"HTTP {e.code}: {detail}"
                time.sleep(3)
                continue
            raise LLMError(f"HTTP {e.code}: {detail}") from None
        except Exception as e:  # connection refused, timeout, bad json
            last = repr(e)
            time.sleep(3)
    raise LLMError(f"request failed after retry: {last}")


def extract_json(text):
    """Pull the first JSON object out of model text, repairing common small-model
    damage: markdown fences, trailing prose, missing closing braces, trailing commas."""
    if not text:
        return None
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?)(?:```|$)", t, re.S)
    if m:
        t = m.group(1)
    i = t.find("{")
    if i < 0:
        return None
    t = t[i:]

    # Quote glitches must be normalized BEFORE balancing: a stray quote makes the
    # string-aware scanner mis-pair everything after it. '"""' is a real observed
    # gemma output (empty string plus stray quote).
    for base in (t, t.replace('"""', '""')):
        repaired = _balance(base)
        for candidate in (repaired, re.sub(r",\s*([}\]])", r"\1", repaired)):
            try:
                return json.loads(candidate)
            except (json.JSONDecodeError, ValueError):
                continue
    return None


def _balance(t):
    """Truncate at the first balanced closing brace, or append missing closers."""
    depth = 0
    in_str = False
    esc = False
    for j, ch in enumerate(t):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return t[: j + 1]
    if in_str:
        t += '"'
    return t + "}" * depth
