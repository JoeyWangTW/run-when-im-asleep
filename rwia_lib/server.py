import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import capacity, config, night, router, scheduler, specs

_lock = threading.Lock()

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

_LOCAL_HOSTS = ("127.0.0.1", "localhost")


def request_allowed(headers, port):
    """Queued tasks run shell commands, so only the local UI may talk to this server.
    Binding to 127.0.0.1 doesn't stop web pages open in the browser: check Host (DNS
    rebinding) and, when the browser sends one, Origin (cross-site requests)."""
    hosts = {f"{h}:{port}" for h in _LOCAL_HOSTS}
    if port == 80:
        hosts.update(_LOCAL_HOSTS)
    if (headers.get("Host") or "").lower() not in hosts:
        return False
    origin = headers.get("Origin")
    return origin is None or origin.lower() in {f"http://{h}" for h in hosts}


def state_payload(cfg):
    cap = capacity.summary(cfg)
    return {
        "queue": [
            {
                "id": t["id"], "title": t["title"], "size": t["size"],
                "priority": t["priority"], "est": cap["table"].get(t["size"], cap["table"]["M"]),
                "workdir": t["workdir"], "success_check": t["success_check"],
            }
            for t in specs.pending(cfg)
        ],
        "capacity": cap,
        "models": {"router": cfg["router_model"], "night": cfg["night_model"]},
        "executor": cfg["executor"],
        "sleep": cfg["sleep"],
        "auto": {
            "enabled": bool(cfg.get("auto_start")),
            "warm_models": bool(cfg.get("warm_models")),
            "in_window": scheduler.in_window(cfg),
            "next": scheduler.next_transition(cfg),
        },
        "night": night.runner_status(cfg),
    }


def validate_config(body):
    changes, errors = {}, []
    if "sleep" in body:
        sub = {}
        for k in ("start", "end"):
            if k in (body["sleep"] or {}):
                v = str(body["sleep"][k]).strip()
                if not _TIME_RE.match(v):
                    errors.append(f"sleep.{k} must be HH:MM (24h)")
                else:
                    sub[k] = v
        if sub:
            changes["sleep"] = sub
    for k in ("auto_start", "warm_models"):
        if k in body:
            changes[k] = bool(body[k])
    if "executor" in body:
        v = str(body["executor"])
        if v not in ("codex", "loop"):
            errors.append("executor must be codex or loop")
        else:
            changes["executor"] = v
    for k in ("router_model", "night_model"):
        if k in body:
            v = str(body[k]).strip()
            if not v:
                errors.append(f"{k} must not be empty")
            else:
                changes[k] = v
    return changes, errors


def make_handler(cfg):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def _guard(self):
            if request_allowed(self.headers, self.server.server_port):
                return True
            self.close_connection = True
            self._send(403, {"error": "forbidden: open the UI at http://127.0.0.1"})
            return False

        def do_GET(self):
            if not self._guard():
                return
            if self.path in ("/", "/index.html"):
                with open(config.path(cfg, "ui", "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif self.path == "/api/state":
                self._send(200, state_payload(cfg))
            elif self.path == "/api/config":
                self._send(200, {k: cfg[k] for k in config.EDITABLE})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._guard():
                return
            try:
                body = self._body()
            except (ValueError, json.JSONDecodeError):
                self._send(400, {"error": "bad json"})
                return
            if self.path == "/api/chat":
                history = body.get("history") or []
                message = (body.get("message") or "").strip()
                if not message:
                    self._send(400, {"error": "empty message"})
                    return
                try:
                    with _lock:
                        result = router.route(cfg, history[-20:], message)
                except Exception as e:
                    self._send(200, {"action": "reply", "message": f"router error: {e}", "state": state_payload(cfg)})
                    return
                result["state"] = state_payload(cfg)
                self._send(200, result)
            elif self.path == "/api/task":
                tid, op = body.get("id"), body.get("op")
                with _lock:
                    match = [t for t in specs.pending(cfg) if t["id"] == tid]
                    if not match:
                        self._send(404, {"error": f"no pending task {tid}"})
                        return
                    if op == "delete":
                        specs.trash(cfg, match[0])
                    elif op == "top":
                        specs.set_priority(cfg, match[0], specs.min_priority(cfg) - 1)
                    else:
                        self._send(400, {"error": f"unknown op {op}"})
                        return
                self._send(200, {"ok": True, "state": state_payload(cfg)})
            elif self.path == "/api/config":
                changes, errors = validate_config(body)
                if errors:
                    self._send(400, {"errors": errors})
                    return
                with _lock:
                    config.save(cfg, changes)
                self._send(200, {"ok": True, "config": {k: cfg[k] for k in config.EDITABLE}, "state": state_payload(cfg)})
            elif self.path == "/api/night":
                op = body.get("op")
                if op == "start":
                    st = scheduler.start_night_process(cfg)
                elif op == "stop":
                    st = scheduler.stop_night(cfg)
                else:
                    self._send(400, {"error": f"unknown op {op}"})
                    return
                self._send(200, {"ok": True, "night": st, "state": state_payload(cfg)})
            else:
                self._send(404, {"error": "not found"})

    return Handler


def serve(cfg, port=None):
    port = port or cfg["ui_port"]
    threading.Thread(target=scheduler.run_forever, args=(cfg,), daemon=True).start()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(cfg))
    print(f"rwia ui → http://127.0.0.1:{port}  (ctrl-c to stop; auto-switch {'ON' if cfg.get('auto_start') else 'off'})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
