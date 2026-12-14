import concurrent.futures
import fcntl
import json
import os
import socketserver
import subprocess
import sys
import threading
import time
import uuid

import pr_core
import pr_rex
import pr_status
import pr_tracker


EVENT_RETRY_DELAY = 5
MAX_EVENT_ATTEMPTS = 3


def pane_info(socket, pane):
    env = dict(os.environ, HERDR_ENV="1", HERDR_SOCKET_PATH=socket)
    command = [os.environ.get("HERDR_BIN_PATH") or "herdr", "pane", "get", pane]
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, check=True, timeout=5)
    except subprocess.CalledProcessError as error:
        try:
            response = json.loads(error.stdout)
        except (TypeError, ValueError):
            raise
        detail = response.get("error")
        if isinstance(detail, dict) and detail.get("code") == "pane_not_found":
            raise pr_tracker.TargetNotFound(detail.get("message", "Herdr pane not found")) from error
        raise
    return json.loads(result.stdout)["result"]["pane"]


class HerdrAdapter:
    def inspect(self, binding):
        return pane_info(binding["socket"], binding["pane"])

    def publish(self, binding, prs):
        pane = self.inspect(binding)
        if pane.get("terminal_id") != binding["terminal"] or pane.get("agent") != "copilot":
            return False
        pr_tracker.report(prs, pane=binding["pane"], socket=binding["socket"])
        return True

    def clear(self, binding):
        pr_tracker.report([], pane=binding["pane"], socket=binding["socket"])


HERDR = HerdrAdapter()
REX = pr_rex.RexAdapter()
CORE = pr_core.CoreAdapter()


class Tracker:
    def __init__(self):
        self.lock = threading.RLock()
        self.queue_lock = threading.Lock()
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self.status_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self.refresh_locks = {}
        self.jobs = {}
        self.event_retry = {}
        self.directory = pr_tracker.store_dir() / "worker"
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.parent.chmod(0o700)
        self.directory.chmod(0o700)
        self.bindings_path = self.directory / "bindings.json"
        try:
            bindings = json.loads(self.bindings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            bindings = []
        if not isinstance(bindings, list):
            raise ValueError("invalid pane bindings")
        for item in bindings:
            item.setdefault("host", "herdr")
        self.bindings = {(item["socket"], item["pane"]): item for item in bindings}
        self.unavailable = set(self.bindings)
        for legacy in self.directory.parent.glob("*.json"):
            if not pr_tracker.SESSION_ID.fullmatch(legacy.stem):
                continue
            try:
                with pr_tracker.locked_store(legacy.stem):
                    pass
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as error:
                print(f"copilot-pr-tracker: could not migrate session {legacy.stem}: "
                      f"{pr_status.error_detail(error)}", file=sys.stderr)

    def close(self):
        self.executor.shutdown(wait=True)
        self.status_executor.shutdown(wait=True)

    def persist(self):
        pr_tracker.save_prs(self.bindings_path, list(self.bindings.values()))

    def lookup(self, socket, pane):
        with self.lock:
            binding = self.bindings.get((socket, pane))
            return dict(binding) if binding else None

    def adapter(self, binding):
        if binding.get("host", "herdr") == "herdr":
            return HERDR
        if binding["host"] == "rex":
            return REX
        if binding["host"] == "core":
            return CORE
        raise ValueError(f"unsupported binding host: {binding['host']}")

    def publish(self, binding, prs):
        return self.adapter(binding).publish(binding, prs)

    def try_publish(self, binding, prs):
        try:
            published = self.publish(binding, prs)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
            print(f"copilot-pr-tracker: could not report pane: {pr_status.error_detail(error)}", file=sys.stderr)
            published = False
        if not published:
            self.unavailable.add((binding["socket"], binding["pane"]))
        return published

    def start(self, event):
        session, socket, pane, timestamp = (event.get(k) for k in ("session", "socket", "pane", "timestamp"))
        host = event.get("host", "herdr")
        if (not isinstance(session, str) or not pr_tracker.SESSION_ID.fullmatch(session)
                or not isinstance(socket, str) or not socket or not isinstance(pane, str) or not pane
                or type(timestamp) is not int or timestamp < 0):
            raise ValueError("invalid session start")
        with self.lock:
            old = self.bindings.get((socket, pane))
            if old and timestamp <= old["timestamp"]:
                return
            target = {"host": host, "socket": socket, "pane": pane}
            current = self.adapter(target).inspect(target)
            terminal = current.get("terminal_id")
            if host == "rex" and terminal != event.get("owner"):
                return
            if host == "core" and (not terminal or timestamp < current["created_ms"]):
                return
            if not isinstance(terminal, str) or not terminal or current.get("agent") != "copilot":
                raise ValueError("pane is not yet a Copilot terminal")
            binding = {**target, "session": session, "timestamp": timestamp,
                       "terminal": terminal, "generation": uuid.uuid4().hex}
            with pr_tracker.locked_store(session) as path:
                prs = pr_tracker.load_prs(path)
            self.bindings[(socket, pane)] = binding
            if host == "rex":
                self.try_publish(binding, prs)
            try:
                self.persist()
            except OSError:
                if old:
                    self.bindings[(socket, pane)] = old
                else:
                    del self.bindings[(socket, pane)]
                raise
            if host != "rex":
                self.try_publish(binding, prs)
            self.schedule(session)

    def end(self, event):
        # shortcut: ends lack activation IDs, use them when Copilot provides one.
        return

    def capture(self, event):
        session, refs = event.get("session"), event.get("refs")
        if not isinstance(session, str) or not pr_tracker.SESSION_ID.fullmatch(session) or not isinstance(refs, list):
            raise ValueError("invalid capture")
        with self.lock:
            with pr_tracker.locked_store(session) as path:
                prs = pr_tracker.load_prs(path)
                known = {(p["repo"].lower(), p["number"]) for p in prs}
                for ref in refs:
                    if (not isinstance(ref, (list, tuple)) or len(ref) != 2 or not isinstance(ref[0], str)
                            or not pr_tracker.REPOSITORY.fullmatch(ref[0]) or type(ref[1]) is not int or ref[1] < 1):
                        raise ValueError("invalid PR reference")
                    if (ref[0].lower(), ref[1]) not in known:
                        prs.append({"repo": ref[0], "number": ref[1], "title": "", "base": "", "head": ""})
                        known.add((ref[0].lower(), ref[1]))
                pr_tracker.save_prs(path, prs)
            bindings = [dict(b) for b in self.bindings.values() if b["session"] == session]
            for binding in bindings:
                self.try_publish(binding, prs)
            if bindings:
                self.schedule(session)

    def schedule(self, session, *, join=False):
        key = session
        with self.lock:
            if key in self.jobs:
                if not join:
                    self.jobs[key] = True
                return
            active = self.refresh_locks.get(session)
            if join and active is not None and active.locked():
                return
            self.jobs[key] = False

        def run():
            try:
                while True:
                    with self.lock:
                        self.jobs[key] = False
                    self.refresh(session)
                    with self.lock:
                        if not self.jobs[key]:
                            del self.jobs[key]
                            return
            except Exception as error:
                with self.lock:
                    self.jobs.pop(key, None)
                print(f"copilot-pr-tracker: worker refresh failed: {pr_status.error_detail(error)}", file=sys.stderr)

        self.executor.submit(run)

    def refresh(self, session, requesting_binding=None):
        with self.lock:
            session_lock = self.refresh_locks.setdefault(session, threading.Lock())
        with session_lock:
            try:
                return self.refresh_once(session, requesting_binding)
            except FileNotFoundError:
                return False, False, ["Copilot session files are unavailable"]

    def fetch_statuses(self, prs):
        def fetch(pr):
            return pr_status.fetch_statuses([pr], time.monotonic() + 10)

        futures = [(pr, self.status_executor.submit(fetch, pr)) for pr in prs]
        statuses, errors = {}, []
        for pr, future in futures:
            key = (pr["repo"].lower(), pr["number"])
            try:
                status = future.result()[key]
                if status not in pr_tracker.STATUSES and status != "closed":
                    raise ValueError("invalid PR status")
                statuses[key] = status
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as error:
                if isinstance(error, pr_status.CheckStateUnavailable):
                    statuses[key] = "checks-unknown"
                message = f"status refresh failed for {pr['repo']}#{pr['number']}: {pr_status.error_detail(error)}"
                errors.append(message)
                print(f"copilot-pr-tracker: {message}", file=sys.stderr)
        return statuses, errors

    def refresh_once(self, session, requesting_binding=None):
        with self.lock:
            with pr_tracker.locked_store(session) as path:
                snapshot = pr_tracker.load_prs(path)
        refreshed = status_refreshed = True
        errors = []
        candidate = snapshot
        if snapshot:
            try:
                candidate = pr_tracker.reconcile(snapshot, time.monotonic() + pr_tracker.NETWORK_BUDGET)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as error:
                errors.append(f"reconciliation failed: {pr_status.error_detail(error)}")
                print(f"copilot-pr-tracker: {errors[-1]}", file=sys.stderr)
                refreshed = False
            statuses, status_errors = self.fetch_statuses(candidate[:pr_tracker.SLOTS])
            if "closed" in statuses.values():
                try:
                    candidate = pr_tracker.reconcile(candidate, time.monotonic() + pr_tracker.NETWORK_BUDGET)
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as error:
                    errors.append(f"reconciliation failed: {pr_status.error_detail(error)}")
                    print(f"copilot-pr-tracker: {errors[-1]}", file=sys.stderr)
                    refreshed = False
                else:
                    statuses, status_errors = self.fetch_statuses(candidate[:pr_tracker.SLOTS])
            errors.extend(status_errors)
            status_refreshed = not status_errors
            candidate = [dict(pr) for pr in candidate]
            for pr in candidate[:pr_tracker.SLOTS]:
                status = statuses.get((pr["repo"].lower(), pr["number"]), "unknown")
                pr["status"] = status if status in pr_tracker.STATUSES else "unknown"
        with self.lock:
            with pr_tracker.locked_store(session) as path:
                if pr_tracker.load_prs(path) != snapshot:
                    return False, False, ["PR list changed during refresh"]
                if candidate != snapshot:
                    pr_tracker.save_prs(path, candidate)
            requester_updated = requesting_binding is None
            for binding in [dict(b) for b in self.bindings.values() if b["session"] == session]:
                published = self.try_publish(binding, candidate)
                if binding == requesting_binding:
                    requester_updated = published
                if not published:
                    errors.append(f"could not report PRs to Herdr pane {binding['pane']}")
                    refreshed = status_refreshed = False
            if not requester_updated:
                errors.append("the requesting pane was not updated")
                refreshed = status_refreshed = False
        return refreshed, status_refreshed, errors

    def drain(self):
        queue = self.directory / "events"
        with self.queue_lock:
            for path in sorted(queue.glob("*.json")):
                retry_at, attempts = self.event_retry.get(path, (0, 0))
                if retry_at > time.monotonic():
                    continue
                event = {}
                try:
                    event = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(event, dict):
                        raise ValueError("invalid event")
                    operation = event.pop("event")
                    if operation == "session-start":
                        self.start(event)
                    elif operation == "session-end":
                        self.end(event)
                    elif operation == "post-tool":
                        self.capture(event)
                    else:
                        raise ValueError("invalid event")
                    path.unlink()
                    self.event_retry.pop(path, None)
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
                    if not path.exists():
                        self.event_retry.pop(path, None)
                        continue
                    if isinstance(error, FileNotFoundError):
                        try:
                            session_path = pr_tracker.session_dir(event.get("session"))
                        except (AttributeError, ValueError):
                            pass
                        else:
                            if not session_path.is_dir():
                                path.unlink(missing_ok=True)
                                self.event_retry.pop(path, None)
                                print("copilot-pr-tracker: dropping event for deleted session",
                                      file=sys.stderr)
                                continue
                    attempts += 1
                    if attempts >= MAX_EVENT_ATTEMPTS:
                        path.unlink(missing_ok=True)
                        self.event_retry.pop(path, None)
                        print(f"copilot-pr-tracker: dropping event after {attempts} failed attempts: "
                              f"{pr_status.error_detail(error)}", file=sys.stderr)
                    else:
                        self.event_retry[path] = (
                            time.monotonic() + EVENT_RETRY_DELAY, attempts)
                        print(f"copilot-pr-tracker: event attempt {attempts}/{MAX_EVENT_ATTEMPTS} failed; "
                              f"retrying: {pr_status.error_detail(error)}", file=sys.stderr)

    def sweep(self):
        with self.lock:
            for key, binding in list(self.bindings.items()):
                try:
                    pane = self.adapter(binding).inspect(binding)
                except pr_tracker.TargetNotFound:
                    pane = {}
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                    self.unavailable.add(key)
                    continue
                if pane.get("terminal_id") != binding["terminal"] or pane.get("agent") != "copilot":
                    if (binding.get("host") == "rex"
                            or pane.get("terminal_id") == binding["terminal"] and not pane.get("agent")):
                        if not self.try_publish_empty(binding):
                            continue
                    del self.bindings[key]
                    self.unavailable.discard(key)
                    try:
                        self.persist()
                    except OSError:
                        self.bindings[key] = binding
                        raise
                elif key in self.unavailable:
                    self.unavailable.remove(key)
                    with pr_tracker.locked_store(binding["session"]) as path:
                        self.try_publish(binding, pr_tracker.load_prs(path))
                    self.schedule(binding["session"])

    def discover(self):
        # Copilot defers its sessionStart hook to the first prompt, so find new Copilot blocks directly.
        server = pr_rex.local_server()
        if not server:
            return
        for target in REX.terminals(server):
            if self.lookup(target["socket"], target["pane"]):
                continue
            try:
                terminal = REX.inspect(target).get("terminal_id")
                if not terminal:
                    continue
                pid = int(terminal.split(":", 1)[0])
                # The Copilot launcher runs the session in a child process, which holds the lock.
                session, timestamp = pr_tracker.process_session([pid, *pr_rex.child_pids(pid)])
                if session:
                    self.start({**target, "session": session, "timestamp": timestamp, "owner": terminal})
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
                print(f"copilot-pr-tracker: could not discover Rex block {target['pane']}: "
                      f"{pr_status.error_detail(error)}", file=sys.stderr)

    def try_publish_empty(self, binding):
        try:
            self.adapter(binding).clear(binding)
            return True
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            print(f"copilot-pr-tracker: could not clear pane: {pr_status.error_detail(error)}", file=sys.stderr)
            return False

    def check_binding(self, binding):
        current = self.adapter(binding).inspect(binding)
        if current.get("terminal_id") != binding["terminal"] or current.get("agent") != "copilot":
            raise ValueError("the active pane has changed")

    def rex_request(self, action, binding, request):
        session = binding["session"]
        with self.lock:
            if self.lookup(binding["socket"], binding["pane"]) != binding:
                raise ValueError("the active pane has changed; reopen the picker")
            self.check_binding(binding)
            with pr_tracker.locked_store(session, migrate=False) as path:
                if action != "rex-refresh":
                    prs = pr_tracker.load_prs(path)
            if action == "rex-refresh":
                self.schedule(session, join=True)
                return {"message": "Refresh requested"}
            if action == "rex-list":
                return {"generation": binding["generation"], "prs": prs}
            ref = pr_tracker.parse_pr_url(request.get("url") or "")
            if (request.get("generation") != binding["generation"] or not ref
                    or not any(p["repo"].lower() == ref[0].lower() and p["number"] == ref[1] for p in prs)):
                raise ValueError("the pane or PR list changed; reopen the picker")
            return {"url": f"https://github.com/{ref[0]}/pull/{ref[1]}"}

    def request(self, request):
        self.drain()
        action = request.get("action")
        socket, pane = request.get("socket"), request.get("pane")
        binding = self.lookup(socket, pane)
        if not binding or binding["host"] != request.get("host", "herdr"):
            raise ValueError("the active pane is not tracked yet; wait for its start event or resume Copilot")
        if binding["host"] == "rex" and action in {"rex-list", "rex-refresh", "rex-validate"}:
            return self.rex_request(action, binding, request)
        if action == "lookup":
            self.check_binding(binding)
            return binding
        session = request.get("session")
        if binding["session"] != session:
            raise ValueError("the pane belongs to a different Copilot session")
        if action != "refresh":
            raise ValueError("invalid command")
        if binding["host"] != "herdr":
            self.check_binding(binding)
        refreshed, status_refreshed, errors = self.refresh(
            session, requesting_binding=None if binding["host"] == "rex" else binding)
        with pr_tracker.locked_store(session) as path:
            prs = pr_tracker.load_prs(path)
        return {"sessionId": session, "refreshed": refreshed, "statusRefreshed": status_refreshed,
                "errors": errors, "prs": prs}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        try:
            request = json.loads(self.rfile.readline(262145))
            if not isinstance(request, dict):
                raise ValueError("invalid request")
            result = {"result": self.server.tracker.request(request)}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
            result = {"error": str(error)}
        self.wfile.write((json.dumps(result) + "\n").encode())


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def main():
    directory = pr_tracker.store_dir() / "worker"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.parent.chmod(0o700)
    directory.chmod(0o700)
    fd = os.open(directory / "worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        os.fchmod(lock.fileno(), 0o600)
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        tracker = Tracker()
        socket_path = directory / "worker.sock"
        socket_path.unlink(missing_ok=True)
        server = Server(str(socket_path), Handler)
        os.chmod(socket_path, 0o600)
        server.tracker = tracker
        stop = threading.Event()

        def watch():
            next_sweep, next_poll = 0, time.monotonic() + 900
            while not stop.wait(0.5):
                try:
                    tracker.drain()
                    now = time.monotonic()
                    if now >= next_sweep:
                        tracker.sweep()
                        try:
                            tracker.discover()
                        except Exception as error:
                            print(f"copilot-pr-tracker: Rex discovery failed: "
                                  f"{pr_status.error_detail(error)}", file=sys.stderr)
                        next_sweep = now + 5
                    if now >= next_poll:
                        with tracker.lock:
                            for session in {binding["session"] for binding in tracker.bindings.values()}:
                                tracker.schedule(session)
                        next_poll = now + 900
                except Exception as error:
                    print(f"copilot-pr-tracker: worker loop failed: {pr_status.error_detail(error)}", file=sys.stderr)

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            server.serve_forever()
        finally:
            stop.set()
            watcher.join()
            server.server_close()
            tracker.close()
            socket_path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
