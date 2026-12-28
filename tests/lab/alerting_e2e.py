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
state = {"pbx_up": 1, "calls_written_at": None}      # calls_written_at: the call tracker died at this time


class Exporter(BaseHTTPRequestHandler):
    def do_GET(self):
        now = time.time()
        text = f"""kntu_pbx_up {state['pbx_up']}
kntu_pbx_active_calls 2
kntu_pbx_registrations 8
kntu_pbx_esl_up 1
kntu_pbx_calldb_up 1
kntu_pbx_callcontrol_failures_total 0
kntu_pbx_calls_finished_total{{outcome="ENDED"}} 40
kntu_pbx_calls_finished_total{{outcome="FAILED"}} 1
kntu_pbx_calls_finished_total{{outcome="REJECTED"}} 0
node_textfile_mtime_seconds{{file="/host/var/lib/kntu-pbx/metrics/kntu_pbx.prom"}} {now}
node_textfile_mtime_seconds{{file="/host/var/lib/kntu-pbx/metrics/kntu_pbx_calls.prom"}} {state['calls_written_at'] or now}
node_cpu_seconds_total{{cpu="0",mode="idle"}} {now}
node_memory_MemAvailable_bytes 8e9
node_memory_MemTotal_bytes 16e9
node_filesystem_avail_bytes{{fstype="xfs",mountpoint="/",device="/dev/sda1"}} 5e10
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


def subjects(recipient="ops@example.org"):
    return sorted(m["Subject"] for m, to in zip(smtp.messages, smtp.recipients) if recipient in to)


def rule_states():
    groups = grafana("/api/prometheus/grafana/api/v1/rules")["data"]["groups"]
    return {rule["name"]: (rule["state"], rule["health"]) for group in groups for rule in group["rules"]}


threading.Thread(target=HTTPServer(("127.0.0.1", 9100), Exporter).serve_forever, daemon=True).start()
smtp = FakeSmtp(port=2525)
subprocess.run(["mkdir", "-p", "/var/lib/kntu-pbx/alertd"], check=True)
daemon = subprocess.Popen(ALERTCTL + ["serve"])
PBX, ESL = "KNTU PBX service is down", "KNTU PBX event socket unavailable"

until("Grafana answers", lambda: grafana("/api/health"), 90)
until("all 11 rules are provisioned, evaluated without errors and normal",
      lambda: len(rule_states()) == 11 and all(s == ("inactive", "ok") for s in rule_states().values()) or print(rule_states()), 240)
assert not smtp.messages, subjects()
print("PASS  a healthy PBX sends no mail")

print(subprocess.run(ALERTCTL + ["test"], capture_output=True, text=True, check=True).stdout.strip())
assert subjects("qa@example.org") == ["[TEST] CRITICAL - KNTU PBX test notification"] and not subjects()
print("PASS  the test mail reaches only the test recipient")

state.update(pbx_up=0, calls_written_at=time.time())
until("mails for the dead PBX and for the call tracker that stopped writing metrics",
      lambda: subjects() == sorted([f"CRITICAL - {PBX}", f"CRITICAL - {ESL}"]), 420)
state.update(pbx_up=1, calls_written_at=None)
until("both alerts are reported as resolved",
      lambda: subjects() == sorted([f"CRITICAL - {PBX}", f"CRITICAL - {ESL}", f"RESOLVED - {PBX}", f"RESOLVED - {ESL}"]), 420)
print("\n" + next(m for m in smtp.messages if m["Subject"].startswith("CRITICAL")).get_content())
print(subprocess.run(ALERTCTL + ["status"], capture_output=True, text=True, check=True).stdout)
daemon.terminate()
