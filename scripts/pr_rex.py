import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import pr_tracker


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


def child_pids(pid):
    result = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True, timeout=2)
    return [int(child) for child in result.stdout.split()]


def local_server():
    if os.environ.get("REX_SERVER"):
        return os.environ["REX_SERVER"]
    # shortcut: only Rex's macOS socket is known, add other platforms' paths when Rex runs there.
    path = Path.home() / "Library" / "Application Support" / "rex" / "server.sock"
    return "unix://" + quote(str(path)) if path.exists() else None


class RexAdapter:
    def __init__(self):
        self.panel_lock = threading.Lock()

    def api(self, binding, method, args, session=None):
        command = [os.environ.get("REX_BIN_PATH") or "rex", "--autostart=false", "-S", binding["socket"],
                   "api", "call"]
        if session:
            command.extend(["--session", session])
        command.extend([method, json.dumps(args)])
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
        result.check_returncode()
        return json.loads(result.stdout)

    def panel_path(self, binding):
        key = hashlib.sha256(f"{binding['socket']}\0{binding['pane']}".encode()).hexdigest()[:16]
        state = os.environ.get("XDG_STATE_HOME")
        root = Path(state) if state else Path.home() / ".local" / "state"
        directory = root / "herdr-copilot-prs" / "worker" / "panels"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        return directory / f"{key}.json", f"Copilot PRs [{key[:8]}]"

    def session(self, binding):
        result = self.api(binding, "target.resolve", {
            "kinds": ["session"],
            "queries": [binding["pane"]],
        })
        for item in result.get("results", []):
            target = item.get("target", {})
            if item.get("status") == "resolved" and target.get("kind") == "session":
                return target["session_id"]
        raise pr_tracker.TargetNotFound("Rex pane or session not found")

    def panel_block(self, binding, session, label):
        view = self.api(binding, "session.view", {}, session=session)
        for window in view.get("windows", []):
            for layer in window.get("layers", []):
                for block in layer.get("blocks", []):
                    if block.get("label") == label:
                        return block["block_id"]
        return None

    def ensure_panel(self, binding, state_path, label):
        try:
            session = binding.get("rex_session") or self.session(binding)
        except pr_tracker.TargetNotFound:
            return
        panel = self.panel_block(binding, session, label)
        if panel:
            return session, panel
        command = [sys.executable, str(Path(__file__).with_name("pr_panel.py")), str(state_path)]
        try:
            ratio = 1 - float(os.environ.get("COPILOT_PRS_PANEL_SIZE", "0.15"))
        except ValueError:
            ratio = 0.85
        if not 0 < ratio < 1:
            ratio = 0.85
        direction = os.environ.get("COPILOT_PRS_PANEL_ORIENTATION", "vertical")
        if direction not in {"vertical", "horizontal"}:
            direction = "vertical"
        self.api(binding, "session.new_split", {
            "anchor_id": binding["pane"],
            "direction": direction,
            "side": "after",
            "ratio": ratio,
            "focus": False,
            "layout": {"block": {
                "flavor": "com.superlogical.terminal.shell",
                "label": label,
                "options": {"shell": "none", "command": command},
            }},
        }, session=session)
        panel = self.panel_block(binding, session, label)
        if not panel:
            raise ValueError("could not find the new Rex PR panel block")
        # Rex can open the split at 50/50 despite the requested ratio.
        self.api(binding, "session.resize_pane", {
            "direction": direction,
            "before_block_id": binding["pane"],
            "after_block_id": panel,
            "ratio": ratio,
        }, session=session)
        return session, panel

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

    def terminals(self, server):
        binding = {"socket": server}
        for session in self.api(binding, "session.list", {}).get("sessions", []):
            for block in self.api(binding, "session.list_blocks", {}, session=session["session_id"]).get("blocks", []):
                if (block.get("creator_name") == "com.superlogical.terminal"
                        and not block.get("label", "").startswith("Copilot PRs")):
                    yield location(server, block["block_id"])

    def publish(self, binding, prs):
        with self.panel_lock:
            state_path, label = self.panel_path(binding)
            name = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=state_path.parent,
                                                 delete=False) as output:
                    name = output.name
                    json.dump({"session": binding["session"], "prs": prs}, output)
                    output.write("\n")
                os.replace(name, state_path)
            finally:
                if name and os.path.exists(name):
                    os.unlink(name)
            session, panel = self.ensure_panel(binding, state_path, label)
            binding["rex_session"] = session
            binding["panel"] = panel
        return True

    def clear(self, binding):
        with self.panel_lock:
            state_path, label = self.panel_path(binding)
            try:
                state_path.unlink()
            except FileNotFoundError:
                pass
            try:
                session = binding.get("rex_session") or self.session(binding)
            except pr_tracker.TargetNotFound:
                return
            panel = self.panel_block(binding, session, label)
            if panel:
                self.api(binding, "block.close", {"block_id": panel}, session=session)
