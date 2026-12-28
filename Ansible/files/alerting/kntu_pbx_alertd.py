#!/usr/bin/env python3
"""KNTU PBX alert mailer (stdlib only, Python 3.9+).

Grafana evaluates the alert rules and POSTs every notification to this service
(127.0.0.1:9099/kntu-pbx-alerts, bearer token); the service turns them into e-mails:

  deduplication  one mail per alert and cooldown, also across restarts; a flapping alert stays quiet
  retry          failed deliveries are retried (retry_delays), the result of every mail is recorded
  storm guard    at most max_per_hour mails; the rest waits in the queue
  watchdog       polls Grafana itself, because a dead monitoring stack cannot report its own death

  kntu-pbx-alertctl test [--severity S]   send a TEST mail to test_recipient (no alert, no side effects)
  kntu-pbx-alertctl check                 validate the configuration, connect and log in to the SMTP server
  kntu-pbx-alertctl status                known alerts and the latest deliveries
  kntu-pbx-alertctl serve                 run the service (kntu-pbx-alertd.service)

Configuration: /etc/kntu-pbx/alertd.json (mode 0600, written by Ansible).
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import smtplib
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG_FILE = os.environ.get("KNTU_ALERTD_CONFIG", "/etc/kntu-pbx/alertd.json")
SEVERITIES = ("info", "warning", "critical")
ADDRESS = re.compile(r"[^@\s<>,;]+@[^@\s<>,;]+")
MAX_BODY = 256 * 1024
KEEP_DELIVERIES = 90 * 86400
DEFAULTS = {"listen_port": 9099, "min_severity": "warning", "cooldown_seconds": 1800, "send_resolved": True,
            "max_per_hour": 30, "retry_delays": [30, 120, 600, 1800, 3600], "watch": [], "watch_failures": 3,
            "watch_interval": 60, "db": "/var/lib/kntu-pbx/alertd/alerts.db"}
SMTP_DEFAULTS = {"port": 587, "tls": "starttls", "username": "", "password": "", "ca_file": None, "timeout": 15}


class ConfigError(Exception):
    pass


def log(text):
    print(text, file=sys.stderr, flush=True)


def validate(raw):
    """Defaults + checks.  The message names the setting and never contains a secret."""
    config = {**DEFAULTS, **raw}
    smtp = config["smtp"] = {**SMTP_DEFAULTS, **(raw.get("smtp") or {})}
    config["hostname"] = config.get("hostname") or socket.gethostname()

    def need(ok, text):
        if not ok:
            raise ConfigError(text)

    def address(value):
        return isinstance(value, str) and ADDRESS.fullmatch(value) is not None

    need(smtp.get("host"), "smtp.host is not set")
    need(isinstance(smtp["port"], int) and 0 < smtp["port"] < 65536, "smtp.port must be 1-65535")
    need(smtp["tls"] in ("starttls", "ssl", "none"), "smtp.tls must be starttls, ssl or none")
    need(not smtp["username"] or smtp["tls"] != "none" or smtp["host"] in ("127.0.0.1", "::1", "localhost"),
         "smtp.username is set: credentials are not sent without TLS")
    need(address(config.get("sender")), "sender must be an e-mail address")
    need(isinstance(config.get("recipients"), list) and config["recipients"] and all(map(address, config["recipients"])),
         "recipients must be a list of e-mail addresses")
    need(address(config.get("test_recipient")), "test_recipient must be an e-mail address")
    need(config.get("token"), "token is not set")
    need(config["min_severity"] in SEVERITIES, "min_severity must be one of " + ", ".join(SEVERITIES))
    for key in ("cooldown_seconds", "max_per_hour", "watch_failures", "watch_interval"):
        need(isinstance(config[key], int) and config[key] >= (0 if key == "cooldown_seconds" else 1),
             f"{key} must be a positive number")
    return config


def _line(text):
    return " ".join(str(text).split())[:200]


def compose(alert, kind, hostname, now):
    """(subject, body) for an alert as Grafana describes it; kind: firing | resolved | test."""
    labels, notes = alert.get("labels") or {}, alert.get("annotations") or {}
    title, severity = _line(labels.get("alertname", "unnamed alert")), _line(labels.get("severity", "warning")).upper()
    subject = f"{'RESOLVED' if kind == 'resolved' else severity} - {title}"
    if kind == "test":
        subject = "[TEST] " + subject
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(now))
    diagnostics = [f"{key} = {value}" for key, value in sorted((alert.get("values") or {}).items())]
    diagnostics += [f"{key}: {value}" for key, value in sorted(labels.items()) if key not in ("alertname", "severity", "service")]
    body = [f"Alert:     {title}",
            f"Severity:  {severity}",
            f"Status:    {'TEST - no action is required' if kind == 'test' else kind.upper()}",
            f"Service:   {_line(labels.get('service', 'kntu-pbx'))}",
            f"Hostname:  {hostname}",
            f"Timestamp: {alert.get('startsAt') or stamp} (event), {stamp} (this mail)"]
    if kind == "resolved" and alert.get("endsAt"):
        body.append(f"Resolved:  {alert['endsAt']}")
    body += ["", "Description", "  " + str(notes.get("summary") or notes.get("description") or "-"),
             "", "Diagnostic information", *("  " + line for line in diagnostics or ["-"]),
             "", "Recommended investigation", "  " + str(notes.get("runbook") or "Open the Grafana dashboard KNTU PBX Overview."), ""]
    return subject, "\n".join(body)


def connect(smtp):
    """A connected (TLS, logged in) SMTP session.  Certificates are always verified."""
    context = ssl.create_default_context(cafile=smtp["ca_file"])
    if smtp["tls"] == "ssl":
        session = smtplib.SMTP_SSL(smtp["host"], smtp["port"], timeout=smtp["timeout"], context=context)
    else:
        session = smtplib.SMTP(smtp["host"], smtp["port"], timeout=smtp["timeout"])
    try:
        if smtp["tls"] == "starttls":
            session.starttls(context=context)
        if smtp["username"]:
            session.login(smtp["username"], smtp["password"])
    except Exception:
        session.close()
        raise
    return session


class Notifier:
    def __init__(self, config, clock=time.time):
        self.config, self.clock = config, clock
        self.lock = threading.RLock()
        self.failures = {}                              # watchdog: name -> failed polls in a row
        self.db = sqlite3.connect(config["db"], check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("""CREATE TABLE IF NOT EXISTS alerts (
                fingerprint TEXT PRIMARY KEY, title TEXT, severity TEXT, firing INTEGER NOT NULL, alert TEXT NOT NULL,
                updated_at REAL NOT NULL, mailed_at REAL, notified INTEGER NOT NULL DEFAULT 0,
                pending INTEGER NOT NULL DEFAULT 0, suppressed INTEGER NOT NULL DEFAULT 0)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY, fingerprint TEXT, kind TEXT NOT NULL, recipients TEXT NOT NULL,
                subject TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL, next_try REAL NOT NULL, sent_at REAL, error TEXT)""")

    # --- incoming alerts ---
    def receive(self, payload):
        """Grafana's webhook JSON.  Raises ValueError when it is not one."""
        alerts = payload.get("alerts") if isinstance(payload, dict) else None
        if not isinstance(alerts, list) or not all(isinstance(a, dict) and isinstance(a.get("labels"), dict) for a in alerts):
            raise ValueError("not a Grafana notification")
        with self.lock, self.db:
            for alert in alerts:
                self._take(alert)

    def _take(self, alert):
        now, labels = self.clock(), alert["labels"]
        key = str(alert.get("fingerprint") or hashlib.sha256(json.dumps(labels, sort_keys=True).encode()).hexdigest()[:16])
        severity = labels.get("severity") if labels.get("severity") in SEVERITIES else "warning"
        firing = alert.get("status") != "resolved"
        self.db.execute("""INSERT INTO alerts (fingerprint, title, severity, firing, alert, updated_at) VALUES (?,?,?,?,?,?)
            ON CONFLICT (fingerprint) DO UPDATE SET title=excluded.title, severity=excluded.severity,
            firing=excluded.firing, alert=excluded.alert, updated_at=excluded.updated_at""",
                        (key, _line(labels.get("alertname", "")), severity, int(firing), json.dumps(alert), now))
        known = self.db.execute("SELECT * FROM alerts WHERE fingerprint = ?", (key,)).fetchone()
        if SEVERITIES.index(severity) < SEVERITIES.index(self.config["min_severity"]):
            return
        if firing:
            if known["mailed_at"] is None or now >= known["mailed_at"] + self.config["cooldown_seconds"]:
                self._queue_firing(key, alert, now)
            else:
                # within the cooldown: an alert that was reported and is still firing needs no second
                # mail; one that had resolved in between is reported by tick() if it keeps firing
                self.db.execute("UPDATE alerts SET suppressed = suppressed + 1, pending = ? WHERE fingerprint = ?",
                                (int(not known["notified"]), key))
        else:
            if known["notified"] and self.config["send_resolved"]:
                self._queue(key, "resolved", alert, now)
            self.db.execute("UPDATE alerts SET notified = 0, pending = 0 WHERE fingerprint = ?", (key,))

    def _queue_firing(self, key, alert, now):
        self._queue(key, "firing", alert, now)
        self.db.execute("UPDATE alerts SET mailed_at = ?, notified = 1, pending = 0 WHERE fingerprint = ?", (now, key))

    def _queue(self, key, kind, alert, now, recipients=None):
        subject, body = compose(alert, kind, self.config["hostname"], now)
        cursor = self.db.execute(
            "INSERT INTO deliveries (fingerprint, kind, recipients, subject, body, status, created_at, next_try) "
            "VALUES (?,?,?,?,?,'queued',?,?)",
            (key, kind, json.dumps(recipients or self.config["recipients"]), subject, body, now, now))
        return cursor.lastrowid

    # --- delivery ---
    def _send(self, delivery):
        """Send one mail; returns None or the error text."""
        mail = EmailMessage()
        mail["Subject"], mail["From"] = delivery["subject"], self.config["sender"]
        mail["To"] = ", ".join(json.loads(delivery["recipients"]))
        mail["Date"], mail["Message-ID"] = formatdate(localtime=True), make_msgid(domain=self.config["sender"].split("@")[1])
        mail["Auto-Submitted"] = "auto-generated"
        mail.set_content(delivery["body"])
        try:
            session = connect(self.config["smtp"])
            try:
                refused = session.send_message(mail)
            finally:
                session.close()
        except (OSError, smtplib.SMTPException) as error:
            return _line(f"{type(error).__name__}: {error}")
        return _line(f"refused: {refused}") if refused else None

    def _attempt(self, delivery, retry):
        error, now = self._send(delivery), self.clock()
        attempts, delays = delivery["attempts"] + 1, self.config["retry_delays"] if retry else []
        if error is None:
            status, next_try = "sent", now
            log(f"mail {delivery['id']} sent: {delivery['subject']}")
        elif attempts <= len(delays):
            status, next_try = "queued", now + delays[attempts - 1]
            log(f"mail {delivery['id']} failed (attempt {attempts}), next try in {delays[attempts - 1]} s: {error}")
        else:
            status, next_try = "failed", now
            log(f"mail {delivery['id']} given up after {attempts} attempts: {error}")
        with self.lock, self.db:
            self.db.execute("UPDATE deliveries SET status=?, attempts=?, next_try=?, error=?, sent_at=? WHERE id=?",
                            (status, attempts, next_try, error, now if error is None else None, delivery["id"]))

    def tick(self):
        """Called every few seconds: queue what the cooldown held back, send what is due."""
        now = self.clock()
        with self.lock, self.db:
            for row in self.db.execute("SELECT * FROM alerts WHERE firing = 1 AND pending = 1 AND mailed_at <= ?",
                                       (now - self.config["cooldown_seconds"],)).fetchall():
                self._queue_firing(row["fingerprint"], json.loads(row["alert"]), now)
            self.db.execute("DELETE FROM deliveries WHERE status != 'queued' AND created_at < ?", (now - KEEP_DELIVERIES,))
            sent = self.db.execute("SELECT count(*) FROM deliveries WHERE kind != 'test' AND sent_at > ?", (now - 3600,)).fetchone()[0]
            due = self.db.execute("SELECT * FROM deliveries WHERE status = 'queued' AND next_try <= ? ORDER BY id LIMIT ?",
                                  (now, max(0, self.config["max_per_hour"] - sent))).fetchall()
        for delivery in due:                            # without the lock: SMTP may take a while
            self._attempt(delivery, retry=True)

    def send_test(self, severity="critical"):
        """A TEST mail to test_recipient: same composer, SMTP path and tracking, but no alert is raised."""
        now = self.clock()
        alert = {"labels": {"alertname": "KNTU PBX test notification", "severity": severity, "service": "alerting"},
                 "annotations": {"summary": "This is a TEST of the KNTU PBX e-mail notifications. No action is required.",
                                 "runbook": "None. If you received this mail, SMTP delivery works."}}
        with self.lock, self.db:
            number = self._queue(None, "test", alert, now, [self.config["test_recipient"]])
            self.db.execute("UPDATE deliveries SET status = 'sending' WHERE id = ?", (number,))
            delivery = self.db.execute("SELECT * FROM deliveries WHERE id = ?", (number,)).fetchone()
        self._attempt(delivery, retry=False)
        with self.lock:
            return dict(self.db.execute("SELECT * FROM deliveries WHERE id = ?", (number,)).fetchone())

    # --- watchdog ---
    def watch(self):
        for target in self.config["watch"]:
            name = target["name"]
            try:
                with urllib.request.urlopen(target["url"], timeout=5):
                    ok, error = True, ""
            except (OSError, ValueError) as problem:
                ok, error = False, _line(problem)
            failures = self.failures[name] = 0 if ok else self.failures.get(name, 0) + 1
            if failures and failures < self.config["watch_failures"]:
                continue
            alert = {"status": "resolved" if ok else "firing", "fingerprint": "watchdog-" + name, "values": {},
                     "labels": {"alertname": f"{name} is not reachable", "severity": "critical", "service": "monitoring"},
                     "annotations": {"summary": f"{target['url']} failed {failures} times in a row: {error}. "
                                                "Other alerts are not evaluated while the monitoring is down.",
                                     "runbook": "systemctl status kntu-pbx-monitoring; podman ps -a --filter name=kntu_mon_"}}
            if not ok or any(a["fingerprint"] == alert["fingerprint"] and a["firing"] for a in self.alerts()):
                self.receive({"alerts": [alert]})

    # --- queries ---
    def alerts(self):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM alerts ORDER BY updated_at DESC").fetchall()]

    def deliveries(self, limit=20):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM deliveries ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


def make_server(notifier):
    expected = ("Bearer " + notifier.config["token"]).encode()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def reply(self, code, text):
            body = text.encode() + b"\n"
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(200, "ok") if self.path == "/health" else self.reply(404, "not found")

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self.reply(411, "length required")
            if length > MAX_BODY:
                self.close_connection = True
                return self.reply(413, "too large")
            body = self.rfile.read(max(0, length))
            if self.path != "/kntu-pbx-alerts":
                return self.reply(404, "not found")
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected):
                return self.reply(401, "unauthorized")
            try:
                notifier.receive(json.loads(body))
            except ValueError:
                return self.reply(400, "not a Grafana notification")
            except sqlite3.Error as error:              # Grafana retries after a 5xx answer
                log(f"alert database: {error}")
                return self.reply(500, "database error")
            return self.reply(200, "accepted")

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", notifier.config["listen_port"]), Handler)


def serve(notifier):
    server = make_server(notifier)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"listening on 127.0.0.1:{notifier.config['listen_port']}, mail from severity {notifier.config['min_severity']}")
    next_watch = time.time() + notifier.config["watch_interval"]
    while True:
        try:
            notifier.tick()
            if time.time() >= next_watch:
                next_watch = time.time() + notifier.config["watch_interval"]
                notifier.watch()
        except sqlite3.Error as error:
            log(f"alert database: {error}")
        time.sleep(5)


def show_status(notifier):
    stamp = lambda value: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))
    print("ALERTS")
    for a in notifier.alerts():
        print(f"  {'FIRING ' if a['firing'] else 'normal '} {a['severity']:<8} {a['title']}  (updated {stamp(a['updated_at'])}, "
              f"suppressed {a['suppressed']})")
    print("DELIVERIES")
    for d in notifier.deliveries():
        print(f"  {d['id']:>4} {stamp(d['created_at'])} {d['status']:<7} attempts={d['attempts']} {d['subject']}"
              + (f"  [{d['error']}]" if d["error"] else ""))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kntu-pbx-alertctl", description="KNTU PBX e-mail notifications")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("test", help="send a TEST mail to test_recipient").add_argument(
        "--severity", choices=SEVERITIES, default="critical")
    commands.add_parser("check", help="validate the configuration and log in to the SMTP server (sends nothing)")
    commands.add_parser("status", help="known alerts and latest deliveries")
    commands.add_parser("serve", help="run the service (systemd)")
    args = parser.parse_args(argv)
    try:
        with open(CONFIG_FILE) as handle:
            config = validate(json.load(handle))
    except (OSError, ValueError, ConfigError) as error:
        print(f"{CONFIG_FILE}: {error}", file=sys.stderr)
        return 2
    if args.command == "check":
        try:
            connect(config["smtp"]).quit()
        except (OSError, smtplib.SMTPException) as error:
            print(f"SMTP {config['smtp']['host']}:{config['smtp']['port']}: {type(error).__name__}: {error}", file=sys.stderr)
            return 1
        print(f"configuration valid, SMTP {config['smtp']['host']}:{config['smtp']['port']} accepts the login")
        return 0
    notifier = Notifier(config)
    if args.command == "serve":
        serve(notifier)
    if args.command == "status":
        show_status(notifier)
        return 0
    result = notifier.send_test(args.severity)
    print(f"TEST mail to {config['test_recipient']}: {result['status']}" + (f" ({result['error']})" if result["error"] else ""))
    return 0 if result["status"] == "sent" else 1


if __name__ == "__main__":
    sys.exit(main())
