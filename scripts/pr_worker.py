import concurrent.futures
import fcntl
import json
import math
import os
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from weakref import WeakValueDictionary

import pr_core
import pr_status
import pr_tracker


PANE_CHECK_INTERVAL = 300
GITHUB_REFRESH_INTERVAL = 900
UNREACHABLE_BINDING_TTL = 24 * 60 * 60


def check_herdr_pane_error(error):
    for output in (error.stderr, error.stdout):
        try:
            response = json.loads(output)
        except (TypeError, ValueError):
            continue
        detail = response.get("error") if isinstance(response, dict) else None
        if isinstance(detail, dict) and detail.get("code") == "pane_not_found":
            raise pr_tracker.TargetNotFound(detail.get("message", "Herdr pane not found")) from error


def pane_info(socket, pane):
    env = dict(os.environ, HERDR_ENV="1", HERDR_SOCKET_PATH=socket)
    command = [os.environ.get("HERDR_BIN_PATH") or "herdr", "pane", "get", pane]
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, check=True, timeout=5)
    except subprocess.CalledProcessError as error:
        check_herdr_pane_error(error)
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
        try:
            pr_tracker.report([], pane=binding["pane"], socket=binding["socket"])
        except subprocess.CalledProcessError as error:
            check_herdr_pane_error(error)
            raise


HERDR_TUI_HOST = "herder-tui"
HERDR_CORE_HOST = "herdr-core"
HERDR_TUI = HerdrAdapter()
HERDR_CORE = pr_core.CoreAdapter()
LEGACY_HOSTS = {"herdr": HERDR_TUI_HOST, "core": HERDR_CORE_HOST}
HOST_ADAPTERS = {HERDR_TUI_HOST: HERDR_TUI, HERDR_CORE_HOST: HERDR_CORE}


class Tracker:
    def __init__(self):
        self.lock = threading.RLock()
        self.pane_locks = WeakValueDictionary()
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self.status_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self.refresh_locks = {}
        self.jobs = {}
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
        self.bindings = {}
        for index, item in enumerate(bindings):
            if not isinstance(item, dict):
                print(f"copilot-pr-tracker: ignoring invalid pane binding at index {index}", file=sys.stderr)
                continue
            host = item.get("host", HERDR_TUI_HOST)
            host = LEGACY_HOSTS.get(host, host) if isinstance(host, str) else host
            if not isinstance(host, str) or host not in HOST_ADAPTERS:
                continue
            socket, pane = item.get("socket"), item.get("pane")
            session, timestamp = item.get("session"), item.get("timestamp")
            terminal, generation = item.get("terminal"), item.get("generation")
            unreachable = item.get("unreachable_since")
            invalid_unreachable = "unreachable_since" in item and type(unreachable) not in (int, float)
            if not invalid_unreachable and "unreachable_since" in item:
                try:
                    invalid_unreachable = not math.isfinite(unreachable)
                except OverflowError:
                    invalid_unreachable = True
            if (not isinstance(socket, str) or not socket or not isinstance(pane, str) or not pane
                    or not isinstance(session, str) or not pr_tracker.SESSION_ID.fullmatch(session)
                    or type(timestamp) is not int or timestamp < 0
                    or not isinstance(terminal, str) or not terminal
                    or not isinstance(generation, str) or not generation
                    or invalid_unreachable):
                print(f"copilot-pr-tracker: ignoring invalid pane binding at index {index}", file=sys.stderr)
                continue
            item["host"] = host
            self.bindings[socket, pane] = item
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
            if not binding:
                return None
            return {name: value for name, value in binding.items() if name != "unreachable_since"}

    def pane_lock(self, key):
        with self.lock:
            return self.pane_locks.setdefault(key, threading.Lock())

    def replace_binding(self, key, binding):
        with self.lock:
            previous = self.bindings.get(key)
            if binding is None:
                del self.bindings[key]
            else:
                self.bindings[key] = binding
            try:
                self.persist()
            except OSError:
                if previous is None:
                    del self.bindings[key]
                else:
                    self.bindings[key] = previous
                raise
            self.unavailable.discard(key)

    def session_bindings(self, session):
        with self.lock:
            return [binding for binding in self.bindings.values() if binding["session"] == session]

    def set_unreachable_since(self, binding, since):
        with self.lock:
            previous = binding.pop("unreachable_since", None)
            if since is not None:
                binding["unreachable_since"] = since
            try:
                self.persist()
            except OSError:
                binding.pop("unreachable_since", None)
                if previous is not None:
                    binding["unreachable_since"] = previous
                raise

    def note_unreachable(self, key, binding):
        since = binding.get("unreachable_since")
        now = time.time()
        if since is not None and now - since >= UNREACHABLE_BINDING_TTL:
            self.replace_binding(key, None)
        else:
            if since is None:
                self.set_unreachable_since(binding, now)
            with self.lock:
                self.unavailable.add(key)

    def adapter(self, binding):
        host = binding.get("host", HERDR_TUI_HOST)
        if not isinstance(host, str) or host not in HOST_ADAPTERS:
            raise ValueError(f"unsupported binding host: {host}")
        return HOST_ADAPTERS[host]

    def publish(self, binding, prs):
        return self.adapter(binding).publish(binding, prs)

    def try_publish(self, binding, prs):
        try:
            published = self.publish(dict(binding), prs)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
            print(f"copilot-pr-tracker: could not report pane: {pr_status.error_detail(error)}", file=sys.stderr)
            published = False
        if not published:
            with self.lock:
                self.unavailable.add((binding["socket"], binding["pane"]))
        return published

    def publish_current(self, binding):
        key = (binding["socket"], binding["pane"])
        with self.pane_lock(key):
            with self.lock:
                if self.bindings.get(key) is not binding:
                    return None
                if "unreachable_since" in binding:
                    return False
            process_id = binding.get("process_id")
            if (binding["host"] == HERDR_CORE_HOST
                    and (type(process_id) is not int or process_id < 1)):
                return None
            # A capture or refresh may have saved a newer list while this pane was busy.
            with pr_tracker.locked_store(binding["session"]) as path:
                prs = pr_tracker.load_prs(path)
            return self.try_publish(binding, prs)

    def start(self, event, schedule_refresh=True, if_missing=False, if_process_changed=False):
        session, socket, pane, timestamp = (event.get(k) for k in ("session", "socket", "pane", "timestamp"))
        host = event.get("host", HERDR_TUI_HOST)
        if (not isinstance(session, str) or not pr_tracker.SESSION_ID.fullmatch(session)
                or not isinstance(socket, str) or not socket or not isinstance(pane, str) or not pane
                or type(timestamp) is not int or timestamp < 0):
            raise ValueError("invalid session start")
        key = (socket, pane)
        with self.pane_lock(key):
            old = self.lookup(socket, pane)
            if if_missing and old:
                return
            if if_process_changed and (
                    host != HERDR_CORE_HOST
                    or old and (old["host"] != host or old["session"] == session)):
                return
            target = {"host": host, "socket": socket, "pane": pane}
            current = None
            process_changed = False
            if if_process_changed or (if_missing and host == HERDR_CORE_HOST):
                current = self.adapter(target).inspect(target)
            if current is None:
                if old and timestamp <= old["timestamp"]:
                    return
                current = self.adapter(target).inspect(target)
            terminal = current.get("terminal_id")
            if host == HERDR_CORE_HOST:
                if not terminal or timestamp < current["created_ms"]:
                    return
            if not isinstance(terminal, str) or not terminal or current.get("agent") != "copilot":
                raise ValueError("pane is not yet a Copilot terminal")
            if host == HERDR_CORE_HOST:
                process_id = current.get("process_id")
                if type(process_id) is not int or process_id < 1:
                    return
                if (if_process_changed or if_missing) and current.get("session_id") != session:
                    return
                if if_process_changed and old:
                    if process_id == old.get("process_id"):
                        return
                    process_changed = True
            if old and timestamp <= old["timestamp"] and not process_changed:
                return
            if process_changed:
                timestamp = max(timestamp, old["timestamp"] + 1)
            binding = {**target, "session": session, "timestamp": timestamp,
                       "terminal": terminal, "generation": uuid.uuid4().hex}
            if host == HERDR_CORE_HOST:
                binding["process_id"] = current["process_id"]
            with pr_tracker.locked_store(session) as path:
                prs = pr_tracker.load_prs(path)
                self.replace_binding(key, binding)
            self.try_publish(binding, prs)
            if schedule_refresh:
                self.schedule(session)

    def end(self, event):
        session, socket, pane, timestamp = (event.get(k) for k in ("session", "socket", "pane", "timestamp"))
        if (not isinstance(session, str) or not pr_tracker.SESSION_ID.fullmatch(session)
                or not isinstance(socket, str) or not socket or not isinstance(pane, str) or not pane
                or type(timestamp) is not int or timestamp < 0):
            raise ValueError("invalid session end")
        key = (socket, pane)
        with self.pane_lock(key):
            binding = self.lookup(socket, pane)
            if not binding or binding["session"] != session or timestamp < binding["timestamp"]:
                return
            try:
                self.adapter(binding).clear(binding)
            except pr_tracker.TargetNotFound:
                pass
            self.replace_binding(key, None)

    def event(self, event):
        operation = event.get("event")
        if operation == "session-start":
            self.start(event)
        elif operation == "session-end":
            self.end(event)
        elif operation == "post-tool":
            self.capture(event)
        else:
            raise ValueError("invalid event")
        return {"accepted": True}

    def capture(self, event):
        session, refs = event.get("session"), event.get("refs")
        if not isinstance(session, str) or not pr_tracker.SESSION_ID.fullmatch(session) or not isinstance(refs, list):
            raise ValueError("invalid capture")
        with pr_tracker.locked_store(session) as path:
            prs = pr_tracker.load_prs(path)
            removed_path = pr_tracker.removed_path(path)
            removed = pr_tracker.load_removed(removed_path)
            known = {(p["repo"].lower(), p["number"]) for p in prs}
            captured = set()
            for ref in refs:
                if (not isinstance(ref, (list, tuple)) or len(ref) != 2 or not isinstance(ref[0], str)
                        or not pr_tracker.REPOSITORY.fullmatch(ref[0]) or type(ref[1]) is not int or ref[1] < 1):
                    raise ValueError("invalid PR reference")
                key = (ref[0].lower(), ref[1])
                captured.add(key)
                if key not in known:
                    prs.append({"repo": ref[0], "number": ref[1], "title": "", "base": "", "head": ""})
                    known.add(key)
            pr_tracker.save_prs(path, prs)
            if removed & captured:
                pr_tracker.save_removed(removed_path, removed - captured)
        bindings = self.session_bindings(session)
        for binding in bindings:
            self.publish_current(binding)
        if bindings:
            self.schedule(session)

    def schedule(self, session):
        key = session
        with self.lock:
            if key in self.jobs:
                self.jobs[key] = True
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
        with pr_tracker.locked_store(session) as path:
            snapshot = pr_tracker.load_prs(path)
            removed_path = pr_tracker.removed_path(path)
            removed = pr_tracker.load_removed(removed_path)
        refreshed = status_refreshed = True
        errors = []
        candidate = snapshot
        confirmed_closed = set()
        if snapshot:
            for attempt in range(2):
                reconciled = False
                try:
                    candidate, problems = pr_tracker.reconcile(candidate, time.monotonic() + pr_tracker.NETWORK_BUDGET)
                    reconciled = True
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as error:
                    problems = [pr_status.error_detail(error)]
                for problem in problems:
                    message = f"reconciliation failed: {problem}"
                    if message not in errors:
                        errors.append(message)
                        print(f"copilot-pr-tracker: {message}", file=sys.stderr)
                    refreshed = False
                candidate = [pr for pr in candidate
                             if (pr["repo"].lower(), pr["number"]) not in removed]
                if attempt and not reconciled:
                    break
                statuses, status_errors = self.fetch_statuses(candidate[:pr_tracker.SLOTS])
                confirmed_closed.update(key for key, status in statuses.items() if status == "closed")
                if "closed" not in statuses.values():
                    break
            errors.extend(status_errors)
            status_refreshed = not status_errors
            candidate = [dict(pr) for pr in candidate]
            for pr in candidate:
                status = statuses.get((pr["repo"].lower(), pr["number"]), "unknown")
                pr["status"] = status if status in pr_tracker.STATUSES else "unknown"
            candidate = [pr for pr in candidate
                         if (pr["repo"].lower(), pr["number"]) not in confirmed_closed]
        with pr_tracker.locked_store(session) as path:
            if (pr_tracker.load_prs(path) != snapshot
                    or pr_tracker.load_removed(pr_tracker.removed_path(path)) != removed):
                return False, False, ["PR list changed during refresh"]
            if candidate != snapshot:
                pr_tracker.save_prs(path, candidate)
        requester_updated = requesting_binding is None
        for binding in self.session_bindings(session):
            published = self.publish_current(binding)
            if requesting_binding and binding["generation"] == requesting_binding["generation"]:
                requester_updated = published
            if published is False:
                errors.append(f"could not report PRs to Herdr pane {binding['pane']}")
                refreshed = status_refreshed = False
        if not requester_updated:
            errors.append("the requesting pane was not updated")
            refreshed = status_refreshed = False
        return refreshed, status_refreshed, errors

    def remove_pr(self, session, ref, requesting_binding):
        key = (ref[0].lower(), ref[1])
        with pr_tracker.locked_store(session) as path:
            prs = pr_tracker.load_prs(path)
            removed_prs = [pr for pr in prs if (pr["repo"].lower(), pr["number"]) == key]
            remaining = [pr for pr in prs if (pr["repo"].lower(), pr["number"]) != key]
            if removed_prs:
                removed_path = pr_tracker.removed_path(path)
                removed = pr_tracker.load_removed(removed_path)
                removed.add(key)
                pr_tracker.save_removed(removed_path, removed)
                pr_tracker.save_prs(path, remaining)
        errors, requester_updated = [], False
        for binding in self.session_bindings(session):
            published = self.publish_current(binding)
            if binding["generation"] == requesting_binding["generation"]:
                requester_updated = published is True
            if published is False:
                errors.append(f"could not report PRs to Herdr pane {binding['pane']}")
        if not requester_updated:
            errors.append("the requesting pane was not updated")
        return {"sessionId": session, "removed": bool(removed_prs), "published": requester_updated,
                "errors": errors, "prs": remaining}

    def sweep(self):
        with self.lock:
            bindings = list(self.bindings.items())
        for key, binding in bindings:
            try:
                pane = self.adapter(binding).inspect(binding)
            except pr_tracker.TargetNotFound:
                pane = {}
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                pane = None
            with self.pane_lock(key):
                with self.lock:
                    if self.bindings.get(key) is not binding:
                        continue
                    recovering = key in self.unavailable
                if pane is None:
                    self.note_unreachable(key, binding)
                    continue
                process_id = binding.get("process_id")
                process_changed = (binding["host"] == HERDR_CORE_HOST
                                   and (type(process_id) is not int or process_id < 1
                                        or pane.get("process_id") != process_id))
                if (pane.get("terminal_id") != binding["terminal"] or pane.get("agent") != "copilot"
                        or process_changed):
                    if (pane.get("terminal_id") == binding["terminal"]
                            and (not pane.get("agent") or process_changed)):
                        if not self.try_publish_empty(binding):
                            self.note_unreachable(key, binding)
                            continue
                    self.replace_binding(key, None)
                elif recovering:
                    try:
                        with pr_tracker.locked_store(binding["session"]) as path:
                            prs = pr_tracker.load_prs(path)
                    except FileNotFoundError:
                        if self.try_publish_empty(binding):
                            self.replace_binding(key, None)
                        else:
                            self.note_unreachable(key, binding)
                        continue
                    except (OSError, ValueError) as error:
                        print(f"copilot-pr-tracker: could not recover session {binding['session']}: "
                              f"{pr_status.error_detail(error)}", file=sys.stderr)
                        continue
                    if "unreachable_since" in binding:
                        self.set_unreachable_since(binding, None)
                    with self.lock:
                        self.unavailable.discard(key)
                    self.try_publish(binding, prs)
                    self.schedule(binding["session"])

    def try_publish_empty(self, binding):
        try:
            self.adapter(binding).clear(binding)
            return True
        except pr_tracker.TargetNotFound:
            return True
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            print(f"copilot-pr-tracker: could not clear pane: {pr_status.error_detail(error)}", file=sys.stderr)
            return False

    def check_binding(self, binding):
        current = self.adapter(binding).inspect(binding)
        if current.get("terminal_id") != binding["terminal"] or current.get("agent") != "copilot":
            raise ValueError("the active pane has changed")
        if binding["host"] == HERDR_CORE_HOST:
            process_id = binding.get("process_id")
            if (type(process_id) is not int or process_id < 1
                    or current.get("process_id") != process_id):
                raise ValueError("the active terminal process has changed")

    def request(self, request):
        action = request.get("action")
        if action == "hook-event":
            return self.event(request)
        socket, pane = request.get("socket"), request.get("pane")
        binding = self.lookup(socket, pane)
        host = request.get("host", HERDR_TUI_HOST)
        session = request.get("session")
        if (action in {"refresh", "remove"} and binding and binding["host"] == host == HERDR_CORE_HOST
                and binding["session"] != session):
            self.start({"session": session, "socket": socket, "pane": pane, "host": host,
                        "timestamp": time.time_ns() // 1_000_000}, schedule_refresh=False,
                       if_process_changed=True)
            binding = self.lookup(socket, pane)
        elif action in {"refresh", "remove"} and not binding:
            self.start({"session": session, "socket": socket, "pane": pane, "host": host,
                        "timestamp": time.time_ns() // 1_000_000}, schedule_refresh=False, if_missing=True)
            binding = self.lookup(socket, pane)
        if not binding or binding["host"] != host:
            raise ValueError("the active pane is not tracked yet; wait for its start event or resume Copilot")
        if action == "lookup":
            self.check_binding(binding)
            return binding
        if binding["session"] != session:
            raise ValueError("the pane belongs to a different Copilot session")
        if action == "remove":
            ref = request.get("ref")
            if (not isinstance(ref, (list, tuple)) or len(ref) != 2 or not isinstance(ref[0], str)
                    or not pr_tracker.REPOSITORY.fullmatch(ref[0])
                    or type(ref[1]) is not int or ref[1] < 1):
                raise ValueError("invalid PR reference")
            if binding["host"] != HERDR_TUI_HOST:
                self.check_binding(binding)
            return self.remove_pr(session, ref, binding)
        if action != "refresh":
            raise ValueError("invalid command")
        if binding["host"] != HERDR_TUI_HOST:
            self.check_binding(binding)
        refreshed, status_refreshed, errors = self.refresh(session, requesting_binding=binding)
        with pr_tracker.locked_store(session) as path:
            prs = pr_tracker.load_prs(path)
        return {"sessionId": session, "refreshed": refreshed, "statusRefreshed": status_refreshed,
                "errors": errors, "prs": prs}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(25)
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
            now = time.monotonic()
            next_sweep, next_poll = now, now + GITHUB_REFRESH_INTERVAL
            while True:
                delay = max(0, min(next_sweep, next_poll) - time.monotonic())
                if stop.wait(delay):
                    return
                try:
                    now = time.monotonic()
                    if now >= next_sweep:
                        next_sweep = now + PANE_CHECK_INTERVAL
                        tracker.sweep()
                    if now >= next_poll:
                        with tracker.lock:
                            for session in {binding["session"] for binding in tracker.bindings.values()}:
                                tracker.schedule(session)
                        next_poll = now + GITHUB_REFRESH_INTERVAL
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
