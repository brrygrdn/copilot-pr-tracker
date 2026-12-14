import json
import os
import re
import socket


LABEL = "copilot-pr-tracker.prs"
MAX_LABEL_BYTES = 32 * 1024
TERMINAL_ID = re.compile(r"t[0-9a-f]+")


def location():
    terminal = os.environ.get("HC_TERMINAL_ID", "")
    endpoint = os.environ.get("HC_TERMINAL_SOCKET", "")
    if TERMINAL_ID.fullmatch(terminal) and os.path.isabs(endpoint):
        return {"host": "core", "socket": endpoint, "pane": terminal}
    return None


def snapshot(binding, prs):
    def encode(value):
        return json.dumps(value, separators=(",", ":"))

    rows = []
    payload = {"generation": binding["generation"], "total": len(prs), "prs": rows}
    size = len(encode(payload))
    for pr in prs:
        row = {"repo": pr["repo"], "number": pr["number"],
               "title": pr.get("title", "")[:256], "status": pr.get("status", "unknown")}
        size += len(encode(row)) + bool(rows)
        if size > MAX_LABEL_BYTES:
            break
        rows.append(row)
    return encode(payload)


class CoreAdapter:
    def call(self, binding, method, **params):
        request = {"jsonrpc": "2.0", "id": 1, "method": method,
                   "params": {"terminal": binding["pane"], **params}}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(binding["socket"])
            client.sendall((json.dumps(request) + "\n").encode())
            with client.makefile("rb") as response:
                reply = json.loads(response.readline())
        if "error" in reply:
            error = reply["error"]
            if error.get("data", {}).get("kind") == "not_found":
                return None
            raise ValueError(error["message"])
        return reply["result"]

    def inspect(self, binding):
        terminal = self.call(binding, "terminal.get")
        if not terminal or terminal["state"] != "live" or terminal["address"] != binding["pane"]:
            return {}
        app = (terminal.get("status") or {}).get("app") or (terminal.get("foreground") or {}).get("name")
        return {"terminal_id": terminal["address"], "created_ms": terminal["created_ms"],
                "agent": "copilot" if app == "copilot" else None}

    def publish(self, binding, prs):
        terminal = self.inspect(binding)
        if terminal.get("terminal_id") != binding["terminal"] or terminal.get("agent") != "copilot":
            return False
        return self.call(binding, "terminal.label", labels={LABEL: snapshot(binding, prs)}) is not None

    def clear(self, binding):
        terminal = self.inspect(binding)
        if terminal.get("terminal_id") == binding["terminal"] and not terminal.get("agent"):
            self.call(binding, "terminal.label", labels={LABEL: ""})
