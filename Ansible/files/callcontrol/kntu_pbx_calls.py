#!/usr/bin/env python3
"""KNTU PBX call-state tracking and call control (stdlib only, Python 3.9+).

One service (`serve`, unit kntu-pbx-calls.service) follows FreeSWITCH's event socket and keeps
every call - who, whom, both leg UUIDs, state, timestamps, hold time - in SQLite.  The same file is
the command line client; it talks to the service through a root-only unix socket, so all commands
of all clients are serialised in one place:

  kntu-pbx-calls list                        live calls
  kntu-pbx-calls show CALL                   one call with all its fields
  kntu-pbx-calls history [--limit N]         finished calls
  kntu-pbx-calls hold CALL [--by EXT]        put CALL on hold on behalf of EXT (default: the callee)
  kntu-pbx-calls resume CALL [--by EXT]
  kntu-pbx-calls hangup CALL
  kntu-pbx-calls status                      event socket / database health

States:  RINGING -> ANSWERED -> ACTIVE <-> HELD -> ENDED | REJECTED | FAILED
  ANSWERED  the caller is answered but not connected to a phone (voicemail, PIN prompt, conference)
  ACTIVE    both parties are bridged;  HELD  at least one of them has the call on hold

Holding is normally done on the phone (re-INVITE); FreeSWITCH then plays the hold audio to the other
party by itself and the service only records it.  `hold` does the same from the server side.
"""
import argparse
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import uuid

FINAL = ("ENDED", "REJECTED", "FAILED")
LIVE = ("RINGING", "ANSWERED", "ACTIVE", "HELD")
EVENTS = ("CHANNEL_CREATE CHANNEL_ORIGINATE CHANNEL_ANSWER CHANNEL_BRIDGE CHANNEL_UNBRIDGE "
          "CHANNEL_HOLD CHANNEL_UNHOLD CHANNEL_HANGUP_COMPLETE HEARTBEAT")
REJECTED_CAUSES = ("USER_BUSY", "CALL_REJECTED")
# nobody answered or the caller gave up: a normal outcome, not a failure of the PBX
UNANSWERED_CAUSES = ("ORIGINATOR_CANCEL", "NO_ANSWER", "NO_USER_RESPONSE", "NORMAL_CLEARING",
                     "LOSE_RACE", "ALLOTTED_TIMEOUT", "PICKED_OFF")
FIELDS = ("id", "caller", "callee", "a_uuid", "b_uuid", "state", "waiting", "holders", "created_at",
          "answered_at", "held_at", "resumed_at", "ended_at", "hold_seconds", "hold_count", "hangup_cause")
SILENCE_LIMIT = 60        # FreeSWITCH sends a HEARTBEAT every 20 s; longer silence = dead connection
CONFIG_FILE = os.environ.get("KNTU_CALLS_CONFIG", "/etc/kntu-pbx/calls.json")
DEFAULTS = {"esl_host": "127.0.0.1", "esl_port": 8021, "esl_password": "ClueCon",
            "db": "/var/lib/kntu-pbx/calls/calls.db", "socket": "/run/kntu-pbx-calls/control.sock",
            "metrics_file": "/var/lib/kntu-pbx/metrics/kntu_pbx_calls.prom",
            "retention_days": 180, "reconnect_delay": 2}


def log(text):
    print(text, file=sys.stderr, flush=True)


class EslError(Exception):
    """The event socket is unreachable, refused the login or broke off."""


class ControlError(Exception):
    """A call-control request that was refused or failed; the text is shown to the user."""


class EslClient:
    def __init__(self, host, port, password, timeout=10):
        self._buffer = b""
        try:
            self.sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as error:
            raise EslError(f"event socket {host}:{port} is not reachable: {error}") from None
        try:
            greeting, _ = self.read()
            if greeting.get("Content-Type") != "auth/request":
                raise EslError("event socket refused the connection (ACL)")
            if not self.command(f"auth {password}").startswith("+OK"):
                raise EslError("event socket rejected the password")
        except EslError:
            self.close()
            raise

    def _fill(self):
        try:
            chunk = self.sock.recv(65536)
        except OSError as error:
            raise EslError(f"event socket failed: {error}") from None
        if not chunk:
            raise EslError("event socket was closed")
        self._buffer += chunk

    def read(self):
        """The next message as (headers, body)."""
        while b"\n\n" not in self._buffer:
            self._fill()
        head, _, self._buffer = self._buffer.partition(b"\n\n")
        headers = dict(line.split(": ", 1) for line in head.decode("utf-8", "replace").split("\n") if ": " in line)
        length = int(headers.get("Content-Length", 0))
        while len(self._buffer) < length:
            self._fill()
        body, self._buffer = self._buffer[:length], self._buffer[length:]
        return headers, body.decode("utf-8", "replace")

    def _send(self, line):
        if "\n" in line or "\r" in line:
            raise EslError("line breaks are not allowed in a command")
        try:
            self.sock.sendall(line.encode() + b"\n\n")
        except OSError as error:
            raise EslError(f"event socket failed: {error}") from None

    def command(self, line):
        self._send(line)
        while True:
            headers, _ = self.read()
            if headers.get("Content-Type") == "command/reply":
                return headers.get("Reply-Text", "")
            if headers.get("Content-Type") in ("text/disconnect-notice", "text/rude-rejection"):
                raise EslError("event socket refused the connection")

    def api(self, line):
        self._send("api " + line)
        while True:
            headers, body = self.read()
            if headers.get("Content-Type") == "api/response":
                return body

    def events(self):
        self.sock.settimeout(SILENCE_LIMIT)
        while True:
            headers, body = self.read()
            if headers.get("Content-Type") == "text/event-json":
                yield json.loads(body)
            elif headers.get("Content-Type") == "text/disconnect-notice":
                raise EslError("event socket was closed by FreeSWITCH")

    def close(self):
        self.sock.close()


class Store:
    """SQLite persistence.  A database error must not stop the tracking: it is logged once,
    shown in the metrics (kntu_pbx_calldb_up 0) and the live state stays in memory."""

    def __init__(self, path):
        self.healthy = True
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("""CREATE TABLE IF NOT EXISTS calls (
                id TEXT PRIMARY KEY, caller TEXT, callee TEXT, a_uuid TEXT NOT NULL, b_uuid TEXT,
                state TEXT NOT NULL, waiting INTEGER NOT NULL, holders TEXT NOT NULL, created_at REAL NOT NULL,
                answered_at REAL, held_at REAL, resumed_at REAL, ended_at REAL, hold_seconds REAL NOT NULL,
                hold_count INTEGER NOT NULL, hangup_cause TEXT)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS transitions (
                id INTEGER PRIMARY KEY, call_id TEXT NOT NULL, at REAL NOT NULL, state TEXT NOT NULL)""")
            self.db.execute("CREATE INDEX IF NOT EXISTS calls_ended ON calls (ended_at)")
            self.db.execute("CREATE INDEX IF NOT EXISTS transitions_call ON transitions (call_id)")

    def _run(self, work):
        try:
            with self.db:
                result = work(self.db)
            self.healthy = True
            return result
        except sqlite3.Error as error:
            if self.healthy:
                log(f"call database failed, state is kept in memory only: {error}")
            self.healthy = False
            return None

    def save(self, call, at=None):
        """Write a call; with `at` its state changed and the transition is recorded in the same transaction."""
        row = dict(call, holders=",".join(sorted(call["holders"])))

        def work(db):
            db.execute(f"INSERT OR REPLACE INTO calls ({','.join(FIELDS)}) VALUES ({','.join('?' * len(FIELDS))})",
                       [row[field] for field in FIELDS])
            if at is not None:
                db.execute("INSERT INTO transitions (call_id, at, state) VALUES (?, ?, ?)", (row["id"], at, row["state"]))
        self._run(work)

    def _query(self, where, *args):
        rows = self._run(lambda db: db.execute(f"SELECT * FROM calls {where}", args).fetchall()) or []
        return [dict(row, holders=set(filter(None, row["holders"].split(",")))) for row in rows]

    def live(self):
        return self._query("WHERE ended_at IS NULL")

    def find(self, call_id):
        return next(iter(self._query("WHERE id = ?", call_id)), None)

    def history(self, limit):
        return self._query("WHERE ended_at IS NOT NULL ORDER BY ended_at DESC LIMIT ?", limit)

    def purge(self, older_than):
        def work(db):
            db.execute("DELETE FROM transitions WHERE call_id IN (SELECT id FROM calls WHERE ended_at < ?)", (older_than,))
            db.execute("DELETE FROM calls WHERE ended_at < ?", (older_than,))
        self._run(work)


class CallTracker:
    """The state machine.  Every change happens under one lock and is written in one transaction."""

    def __init__(self, store):
        self.store = store
        self.changed = threading.Condition(threading.RLock())
        self.calls = {call["id"]: call for call in store.live()}
        self.legs = {leg: call["id"] for call in self.calls.values() for leg in (call["a_uuid"], call["b_uuid"]) if leg}
        self.finished = dict.fromkeys(FINAL, 0)
        self.commanded = set()            # legs that are held by a command of ours, not by the phone

    # --- queries ---
    def get(self, call_id):
        with self.changed:
            call = self.calls.get(call_id) or self.store.find(call_id)
            return dict(call, holders=set(call["holders"])) if call else None

    def by_leg(self, leg):
        with self.changed:
            return self.get(self.legs[leg]) if leg in self.legs else None

    def live(self):
        with self.changed:
            return [self.get(call_id) for call_id in self.calls]

    # --- changes ---
    def _set_state(self, call, state, at):
        if call["state"] != state:
            call["state"] = state
            self.store.save(call, at)
        else:
            self.store.save(call)
        self.changed.notify_all()

    def _create(self, caller, callee, leg, at):
        busy = any(callee in (c["caller"], c["callee"]) and c["state"] in ("ACTIVE", "HELD") for c in self.calls.values())
        call = dict.fromkeys(FIELDS)
        call.update(id=uuid.uuid4().hex[:12], caller=caller, callee=callee, a_uuid=leg, waiting=int(busy),
                    holders=set(), created_at=at, hold_seconds=0, hold_count=0)
        self.calls[call["id"]] = call
        self.legs[leg] = call["id"]
        self._set_state(call, "RINGING", at)
        return call

    def _attach(self, call, leg):
        if call["b_uuid"] != leg:
            self.legs.pop(call["b_uuid"], None)
            call["b_uuid"] = leg
            self.legs[leg] = call["id"]

    def _refresh(self, call, bridged, at):
        self._set_state(call, "HELD" if call["holders"] else "ACTIVE" if bridged else "ANSWERED", at)

    def _hold(self, call, leg, at):
        if leg in call["holders"]:
            return
        if not call["holders"]:
            call["held_at"] = at
            call["hold_count"] += 1
        call["holders"].add(leg)
        self._refresh(call, True, at)

    def _unhold(self, call, leg, at):
        self.commanded.discard(leg)
        if leg not in call["holders"]:
            return
        call["holders"].discard(leg)
        if not call["holders"]:
            call["resumed_at"] = at
            call["hold_seconds"] += max(0, at - call["held_at"])
        self._refresh(call, bool(call["b_uuid"]), at)

    def _finish(self, call, cause, at):
        if call["holders"]:
            call["hold_seconds"] += max(0, at - call["held_at"])
        for leg in (call["a_uuid"], call["b_uuid"]):
            self.legs.pop(leg, None)
            self.commanded.discard(leg)
        call.update(holders=set(), ended_at=at, hangup_cause=cause)
        if call["answered_at"] or cause in UNANSWERED_CAUSES or cause == "LOST_TRACK":
            outcome = "ENDED"
        else:
            outcome = "REJECTED" if cause in REJECTED_CAUSES else "FAILED"
        self._set_state(call, outcome, at)
        self.finished[outcome] += 1
        if self.store.healthy:
            del self.calls[call["id"]]    # from now on read from the database

    def handle_event(self, event):
        name, leg = event.get("Event-Name"), event.get("Unique-ID")
        at = int(event.get("Event-Date-Timestamp") or time.time() * 1e6) / 1e6
        other = event.get("Other-Leg-Unique-ID")
        with self.changed:
            if name == "CHANNEL_CREATE" and event.get("Call-Direction") == "inbound" and leg not in self.legs:
                self._create(event.get("Caller-Caller-ID-Number", ""), event.get("Caller-Destination-Number", ""), leg, at)
                return
            call = self.calls.get(self.legs.get(leg))
            if call is None and name in ("CHANNEL_CREATE", "CHANNEL_ORIGINATE"):
                call = self.calls.get(self.legs.get(other))
                # a new outgoing leg of a known caller: the device that rings now
                if call and call["a_uuid"] == other and call["state"] == "RINGING":
                    self._attach(call, leg)
                    self.store.save(call)
                return
            if call is None or call["state"] in FINAL:
                return
            if name == "CHANNEL_ANSWER" and leg == call["a_uuid"] and call["state"] == "RINGING":
                call["answered_at"] = at
                self._set_state(call, "ANSWERED", at)
            elif name == "CHANNEL_BRIDGE" and leg == call["a_uuid"] and other:
                self._attach(call, other)
                call["answered_at"] = call["answered_at"] or at
                self._refresh(call, True, at)
            elif name == "CHANNEL_UNBRIDGE" and leg == call["a_uuid"]:
                self._leave_bridge(call, at)
            elif name == "CHANNEL_HOLD":
                self._hold(call, leg, at)
            elif name == "CHANNEL_UNHOLD":
                self._unhold(call, leg, at)
            elif name == "CHANNEL_HANGUP_COMPLETE":
                if leg == call["a_uuid"]:
                    self._finish(call, event.get("Hangup-Cause", "UNKNOWN"), at)
                elif call["state"] == "RINGING":           # hunting goes on with the next device
                    self.legs.pop(leg, None)
                    call["b_uuid"] = None
                    self.store.save(call)
                else:
                    self._leave_bridge(call, at)

    def _leave_bridge(self, call, at):
        """The caller goes on alone (transfer into a conference, voicemail) or is about to hang up."""
        for leg in list(call["holders"]):
            self._unhold(call, leg, at)
        self._refresh(call, False, at)

    def reconcile(self, rows):
        """Compare with FreeSWITCH's channel list after a (re)connect: events may have been missed."""
        now = time.time()
        channels = {row["uuid"]: row for row in rows}
        with self.changed:
            for call in list(self.calls.values()):
                if call["state"] not in FINAL and call["a_uuid"] not in channels:
                    self._finish(call, "LOST_TRACK", now)
            for row in rows:
                if row["direction"] == "inbound" and row["uuid"] not in self.legs:
                    self._create(row["cid_num"], row["dest"], row["uuid"], float(row.get("created_epoch") or now))
            for row in rows:
                call = self.calls.get(self.legs.get(row.get("call_uuid")))
                if row["direction"] == "outbound" and call and call["a_uuid"] == row["call_uuid"] \
                        and row["callstate"] in ("ACTIVE", "HELD"):
                    self._attach(call, row["uuid"])
                    call["answered_at"] = call["answered_at"] or now
            for call in list(self.calls.values()):
                if call["state"] in FINAL:
                    continue
                legs = [leg for leg in (call["a_uuid"], call["b_uuid"]) if leg in channels]
                for leg in legs:
                    held = channels[leg]["callstate"] == "HELD"
                    (self._hold if held else self._unhold)(call, leg, now)
                if channels[call["a_uuid"]]["callstate"] in ("ACTIVE", "HELD"):
                    call["answered_at"] = call["answered_at"] or now
                    self._refresh(call, len(legs) == 2, now)


class CallControl:
    """hold / resume / hangup.  Requests for the same call are serialised, so two clients that press
    the button at the same time cause one command; the result is the state FreeSWITCH confirmed."""

    def __init__(self, tracker, api, confirm_timeout=5):
        self.tracker, self.api, self.confirm_timeout = tracker, api, confirm_timeout
        self.failures = 0
        self._locks, self._guard = {}, threading.Lock()

    def _lock(self, call_id):
        with self._guard:
            live = {call["id"] for call in self.tracker.live()}
            self._locks = {key: lock for key, lock in self._locks.items() if key in live or lock.locked()}
            return self._locks.setdefault(call_id, threading.Lock())

    def _call(self, call_id, states):
        call = self.tracker.get(call_id)
        if call is None:
            raise ControlError(f"unknown call {call_id}")
        if call["state"] not in states:
            raise ControlError(f"call {call_id} is {call['state']}")
        return call

    @staticmethod
    def _leg(call, by):
        if by in (None, call["callee"]):
            return call["b_uuid"]
        if by == call["caller"]:
            return call["a_uuid"]
        raise ControlError(f"{by} is not a party of call {call['id']}")

    def _execute(self, call, leg, command, done):
        try:
            if self.api(f"uuid_exists {leg}").strip() != "true":
                raise ControlError(f"channel {leg} no longer exists")
            answer = self.api(command).strip()
        except EslError as error:
            self.failures += 1
            raise ControlError(str(error)) from None
        if not answer.startswith("+OK"):
            self.failures += 1
            raise ControlError(f"FreeSWITCH refused '{command.split()[0]}': {answer or 'no answer'}")
        with self.tracker.changed:
            if not self.tracker.changed.wait_for(lambda: done(self.tracker.get(call["id"])), self.confirm_timeout):
                self.failures += 1
                raise ControlError(f"'{command.split()[0]}' was not confirmed by FreeSWITCH")
        return self.tracker.get(call["id"])

    def hold(self, call_id, by=None):
        self._call(call_id, LIVE + FINAL)
        with self._lock(call_id):
            call = self._call(call_id, ("ACTIVE", "HELD"))
            leg = self._leg(call, by)
            if leg in call["holders"]:
                return call
            with self.tracker.changed:
                self.tracker.commanded.add(leg)
            try:
                return self._execute(call, leg, f"uuid_hold {leg}", lambda c: leg in c["holders"] or c["state"] in FINAL)
            except ControlError:
                with self.tracker.changed:
                    self.tracker.commanded.discard(leg)
                raise

    def resume(self, call_id, by=None):
        self._call(call_id, LIVE + FINAL)
        with self._lock(call_id):
            call = self._call(call_id, ("ACTIVE", "HELD"))
            leg = self._leg(call, by)
            if leg not in call["holders"]:
                return call
            if leg not in self.tracker.commanded:
                # the phone asked for the hold; only its own re-INVITE can end it (RFC 3264)
                raise ControlError(f"call {call_id} was put on hold on the phone: resume it there")
            return self._execute(call, leg, f"uuid_hold off {leg}", lambda c: leg not in c["holders"])

    def hangup(self, call_id):
        self._call(call_id, LIVE + FINAL)
        with self._lock(call_id):
            call = self._call(call_id, LIVE)
            return self._execute(call, call["a_uuid"], f"uuid_kill {call['a_uuid']}", lambda c: c["state"] in FINAL)


class Service:
    def __init__(self, config):
        self.config = {**DEFAULTS, **config}
        self.tracker = CallTracker(Store(self.config["db"]))
        self.control = CallControl(self.tracker, self.api)
        self.esl_up = False
        self._stop = threading.Event()
        self._listener = None

    def _connect(self):
        return EslClient(self.config["esl_host"], int(self.config["esl_port"]), self.config["esl_password"])

    def api(self, command):
        """Commands use their own short connection: they neither wait for nor disturb the event stream."""
        client = self._connect()
        try:
            return client.api(command)
        finally:
            client.close()

    def follow_events(self):
        delay = self.config["reconnect_delay"]
        while not self._stop.is_set():
            client = None
            try:
                client = self._connect()
                # subscribe first, then compare: nothing that happens in between is lost
                if not client.command(f"event json {EVENTS}").startswith("+OK"):
                    raise EslError("event socket refused the subscription")
                self.tracker.reconcile(json.loads(self.api("show channels as json") or "{}").get("rows", []))
                self.esl_up, delay = True, self.config["reconnect_delay"]
                log("event socket connected")
                for event in client.events():
                    self.tracker.handle_event(event)
            except (EslError, ValueError, KeyError) as error:
                log(f"event socket: {error}; next attempt in {delay:g} s")
            finally:
                self.esl_up = False
                if client:
                    client.close()
            self._stop.wait(delay)
            delay = min(delay * 2, 30)

    def write_metrics(self):
        live = self.tracker.live()
        lines = []

        def metric(name, kind, help_text, samples):
            lines.append(f"# HELP {name} {help_text}\n# TYPE {name} {kind}\n")
            lines.extend(f"{name}{labels} {value}\n" for labels, value in samples)

        metric("kntu_pbx_esl_up", "gauge", "The call service is connected to the event socket.", [("", int(self.esl_up))])
        metric("kntu_pbx_calldb_up", "gauge", "The call database is writable.", [("", int(self.tracker.store.healthy))])
        metric("kntu_pbx_calls", "gauge", "Live calls by state.",
               [(f'{{state="{s}"}}', sum(c["state"] == s for c in live)) for s in LIVE])
        metric("kntu_pbx_calls_finished_total", "counter", "Finished calls by outcome.",
               [(f'{{outcome="{s}"}}', self.tracker.finished[s]) for s in FINAL])
        metric("kntu_pbx_callcontrol_failures_total", "counter", "Failed hold/resume/hangup commands.",
               [("", self.control.failures)])
        path = self.config["metrics_file"]
        fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".calls.")
        with os.fdopen(fd, "w") as handle:
            handle.write("".join(lines))
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)

    def answer(self, request):
        command, call_id = request.get("command"), str(request.get("call", ""))
        if command == "list":
            return {"calls": self.tracker.live()}
        if command == "history":
            return {"calls": self.tracker.store.history(min(int(request.get("limit", 20)), 1000))}
        if command == "status":
            return {"esl_up": self.esl_up, "database_ok": self.tracker.store.healthy,
                    "live_calls": len(self.tracker.live()), "control_failures": self.control.failures}
        if command == "show":
            call = self.tracker.get(call_id)
            return {"calls": [call]} if call else {"error": f"unknown call {call_id}"}
        if command in ("hold", "resume"):
            return {"calls": [getattr(self.control, command)(call_id, request.get("by"))]}
        if command == "hangup":
            return {"calls": [self.control.hangup(call_id)]}
        return {"error": "unknown command"}

    def _serve_client(self, conn):
        with conn:
            conn.settimeout(10)
            try:
                line = conn.makefile("rb").readline(4096)
                try:
                    reply = self.answer(json.loads(line))
                except ControlError as error:
                    reply = {"error": str(error)}
                except (ValueError, TypeError, AttributeError):
                    reply = {"error": "malformed request"}
                conn.sendall(json.dumps(reply, default=sorted).encode() + b"\n")
            except OSError:
                pass

    def serve_control(self):
        path = self.config["socket"]
        if os.path.exists(path):
            os.unlink(path)
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        previous = os.umask(0o177)                # the socket is created with mode 0600
        try:
            self._listener.bind(path)
        finally:
            os.umask(previous)
        self._listener.listen(16)

        def accept():
            while True:
                try:
                    conn, _ = self._listener.accept()
                except OSError:
                    return
                threading.Thread(target=self._serve_client, args=(conn,), daemon=True).start()
        threading.Thread(target=accept, daemon=True).start()

    def stop(self):
        self._stop.set()
        if self._listener:
            self._listener.close()

    def run(self):
        self.serve_control()
        threading.Thread(target=self.follow_events, daemon=True).start()
        next_purge = 0
        while not self._stop.wait(5):
            try:
                self.write_metrics()
            except OSError as error:
                log(f"metrics: {error}")
            if time.time() >= next_purge:
                self.tracker.store.purge(time.time() - self.config["retention_days"] * 86400)
                next_purge = time.time() + 86400


def request(path, message):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(20)
        conn.connect(path)
        conn.sendall(json.dumps(message).encode() + b"\n")
        return json.loads(conn.makefile("rb").readline())


def load_config():
    try:
        with open(CONFIG_FILE) as handle:
            return {**DEFAULTS, **json.load(handle)}
    except FileNotFoundError:
        return dict(DEFAULTS)


def _table(calls):
    if not calls:
        return "no calls"
    rows = [("CALL", "CALLER", "CALLEE", "STATE", "SINCE", "HOLD", "CAUSE")]
    for call in calls:
        state = call["state"] + (" (waiting)" if call["waiting"] and call["state"] == "RINGING" else "")
        held = call["hold_seconds"] + (time.time() - call["held_at"] if call["state"] == "HELD" else 0)
        rows.append((call["id"], call["caller"], call["callee"], state,
                     time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(call["created_at"])),
                     f"{held:.0f}s", call["hangup_cause"] or ""))
    widths = [max(len(str(row[i])) for row in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(str(cell).ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kntu-pbx-calls", description="KNTU PBX call state and call control")
    parser.add_argument("--json", action="store_true", help="print the raw answer")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the service (systemd)")
    commands.add_parser("list", help="live calls")
    commands.add_parser("status", help="event socket and database health")
    commands.add_parser("history", help="finished calls").add_argument("--limit", type=int, default=20)
    for name in ("show", "hold", "resume", "hangup"):
        sub = commands.add_parser(name)
        sub.add_argument("call")
        if name in ("hold", "resume"):
            sub.add_argument("--by", help="extension that holds the call (default: the callee)")
    args = parser.parse_args(argv)
    config = load_config()
    if args.command == "serve":
        Service(config).run()
        return 0
    message = {key: value for key, value in vars(args).items() if value is not None and key != "json"}
    try:
        reply = request(config["socket"], message)
    except (OSError, ValueError) as error:
        print(f"kntu-pbx-calls: service not reachable ({error}); systemctl status kntu-pbx-calls", file=sys.stderr)
        return 2
    if "error" in reply:
        print(f"kntu-pbx-calls: {reply['error']}", file=sys.stderr)
        return 1
    if args.json or args.command in ("status", "show"):
        print(json.dumps(reply if args.command != "show" else reply["calls"][0], indent=2))
    else:
        print(_table(reply["calls"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
