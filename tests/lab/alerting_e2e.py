"""Runs inside the lab of alerting.sh: plays node-exporter and the mail server, breaks the "PBX" and
checks which mails arrive."""
import base64
import json
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path[:0] = ["/repo/tests/unit"]
from fake_smtp import FakeSmtp  # noqa: E402

ALERTCTL = [sys.executable, "/repo/Ansible/files/alerting/kntu_pbx_alertd.py"]
RULES = {"KNTU PBX service is down": "CRITICAL", "KNTU PBX event socket unavailable": "CRITICAL",
         "KNTU PBX call database failure": "CRITICAL", "KNTU PBX call control failing": "WARNING",
         "KNTU PBX SIP errors increasing": "WARNING", "KNTU PBX call failure rate abnormal": "WARNING",
         "KNTU PBX concurrent calls excessive": "WARNING", "KNTU PBX registrations lost": "CRITICAL",
         "KNTU PBX CPU usage high": "WARNING", "KNTU PBX memory usage high": "WARNING",
         "KNTU PBX disk almost full": "CRITICAL"}
started = time.time()
broken_at = repaired_at = None


class Exporter(BaseHTTPRequestHandler):
    def do_GET(self):
        now = time.time()
        bad = broken_at and not repaired_at
        broken_for = ((repaired_at or now) - broken_at) if broken_at else 0
        idle = now - started - broken_for                       # the CPU has no idle time while broken
        text = f"""kntu_pbx_up {0 if bad else 1}
kntu_pbx_active_calls {99 if bad else 2}
kntu_pbx_registrations {1 if bad else 8}
kntu_pbx_esl_up 1
kntu_pbx_calldb_up {0 if bad else 1}
kntu_pbx_callcontrol_failures_total {broken_for // 10}
kntu_pbx_calls_finished_total{{outcome="ENDED"}} 40
kntu_pbx_calls_finished_total{{outcome="FAILED"}} {1 + broken_for // 5}
kntu_pbx_calls_finished_total{{outcome="REJECTED"}} 0
node_textfile_mtime_seconds{{file="/host/var/lib/kntu-pbx/metrics/kntu_pbx.prom"}} {now}
node_textfile_mtime_seconds{{file="/host/var/lib/kntu-pbx/metrics/kntu_pbx_calls.prom"}} {broken_at if bad else now}
node_cpu_seconds_total{{cpu="0",mode="idle"}} {idle}
node_memory_MemAvailable_bytes {5e8 if bad else 8e9}
node_memory_MemTotal_bytes 16e9
node_filesystem_avail_bytes{{fstype="xfs",mountpoint="/",device="/dev/sda1"}} {5e9 if bad else 5e10}
node_filesystem_size_bytes{{fstype="xfs",mountpoint="/",device="/dev/sda1"}} 1e11
"""
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *args):
        pass


def grafana(path):
    request = urllib.request.Request("http://127.0.0.1:3000" + path,
                                     headers={"Authorization": "Basic " + base64.b64encode(b"admin:lab").decode()})
    with urllib.request.urlopen(request, timeout=5) as answer:
        return json.load(answer)


def log_sip_errors(count):
    line = "[WARNING] sofia_reg.c:1842 SIP auth failure (REGISTER) on sofia profile 'internal' for [1001@pbx] from ip 192.0.2.1"
    values = [[str(time.time_ns() + i), line] for i in range(count)]
    request = urllib.request.Request("http://127.0.0.1:3100/loki/api/v1/push", method="POST",
                                     data=json.dumps({"streams": [{"stream": {"job": "freeswitch"}, "values": values}]}).encode(),
                                     headers={"Content-Type": "application/json"})
    urllib.request.urlopen(request, timeout=5).close()


def until(what, check, timeout):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if check():
                print(f"PASS  {what}  ({timeout - (end - time.time()):.0f} s)", flush=True)
                return
        except OSError:
            pass
        time.sleep(2)
    print(f"FAIL  {what}: mails {subjects()}", flush=True)
    sys.exit(1)


def prometheus(query):
    with urllib.request.urlopen("http://127.0.0.1:9090/api/v1/query?query=" + query, timeout=5) as answer:
        result = json.load(answer)["data"]["result"]
    return float(result[0]["value"][1]) if result else None


def subjects(recipient="ops@example.org"):
    return sorted(m["Subject"] for m, to in zip(smtp.messages, smtp.recipients) if recipient in to)


def rule_states():
    groups = grafana("/api/prometheus/grafana/api/v1/rules")["data"]["groups"]
    return {rule["name"]: (rule["state"], rule["health"]) for group in groups for rule in group["rules"]}


threading.Thread(target=HTTPServer(("127.0.0.1", 9100), Exporter).serve_forever, daemon=True).start()
smtp = FakeSmtp(port=2525)
subprocess.run(["mkdir", "-p", "/var/lib/kntu-pbx/alertd"], check=True)
daemon = subprocess.Popen(ALERTCTL + ["serve"])

until("Grafana answers", lambda: grafana("/api/health"), 90)
until("all 11 rules are provisioned, evaluated without errors and normal",
      lambda: len(rule_states()) == 11 and all(s == ("inactive", "ok") for s in rule_states().values()) or print(rule_states()), 240)
log_sip_errors(5)                       # below the threshold of 20
until("Prometheus knows the healthy state", lambda: prometheus("kntu_pbx_registrations") == 8, 60)
time.sleep(130)                         # two evaluations and the hold time of the SIP error rule
assert not smtp.messages and set(rule_states().values()) == {("inactive", "ok")}, (subjects(), rule_states())
print("PASS  a healthy PBX with a few SIP errors sends no mail")

print(subprocess.run(ALERTCTL + ["test"], capture_output=True, text=True, check=True).stdout.strip())
assert subjects("qa@example.org") == ["[TEST] CRITICAL - KNTU PBX test notification"] and not subjects()
print("PASS  the test mail reaches only the test recipient")

firing = sorted(f"{severity} - {name}" for name, severity in RULES.items())
broken_at = time.time()


def keep_logging_errors():
    while not repaired_at:
        log_sip_errors(30)
        time.sleep(60)


threading.Thread(target=keep_logging_errors, daemon=True).start()
until("everything breaks: one mail for each of the 11 rules", lambda: subjects() == firing, 960)
assert set(rule_states().values()) == {("firing", "ok")}, rule_states()      # and not because of an error
repaired_at = time.time()
# the failed calls stay in the 15 minute window of their rule, so that one is not waited for
resolved = [f"RESOLVED - {name}" for name in RULES if name != "KNTU PBX call failure rate abnormal"]
until("everything works again: resolved mails", lambda: set(resolved) <= set(subjects()), 660)
assert [m for m in subjects() if not m.startswith("RESOLVED")] == firing, subjects()
print("PASS  no alert was mailed twice")
print("\n" + next(m for m in smtp.messages if m["Subject"].startswith("CRITICAL")).get_content())
print(subprocess.run(ALERTCTL + ["status"], capture_output=True, text=True, check=True).stdout)
daemon.terminate()
