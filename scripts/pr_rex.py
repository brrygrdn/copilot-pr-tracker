import json
import os
import re
import subprocess
from urllib.parse import quote, unquote, urlsplit


BLOCK_ID = re.compile(r"block:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def location(server, block):
    endpoint = urlsplit(server)
    if (endpoint.scheme != "unix" or endpoint.netloc or not endpoint.path.startswith("/")
            or endpoint.query or endpoint.fragment or not BLOCK_ID.fullmatch(block)):
        raise ValueError("expected a local Rex Unix socket and a full block ID")
    path = os.path.realpath(unquote(endpoint.path, errors="strict"))
    return {"host": "rex", "socket": "unix://" + quote(path), "pane": block}


def process_identity(pid):
    result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True,
                            timeout=2, env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    started = result.stdout.strip()
    return f"{pid}:{started}" if result.returncode == 0 and started else None


class RexAdapter:
    def inspect(self, binding):
        target = location(binding["socket"], binding["pane"])
        block = target["pane"]
        command = [os.environ.get("REX_BIN_PATH") or "rex", "--autostart=false", "-S", target["socket"],
                   "block", "call", "-s", block, "-b", block, "process"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=3)
        if result.returncode == 3:
            return {}
        result.check_returncode()
        processes = json.loads(result.stdout)
        for process in [processes.get("foreground"), *(processes.get("ancestors") or [])]:
            if process and process.get("name") == "copilot":
                pid = process.get("pid")
                if type(pid) is not int or pid < 1:
                    raise ValueError("invalid Rex Copilot process")
                terminal = process_identity(pid)
                if terminal:
                    return {"terminal_id": terminal, "agent": "copilot"}
                break
        return {}

    def publish(self, binding, prs):
        return True

    def clear(self, binding):
        pass
