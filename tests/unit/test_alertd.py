"""E-mail notifications (Ansible/files/alerting/kntu_pbx_alertd.py)."""
import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import kntu_pbx_alertd as ka
from fake_smtp import FakeSmtp


class Clock:
    now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def smtp():
    server = FakeSmtp()
    yield server
    server.close()


@pytest.fixture
def config(smtp, tmp_path):
    return {"smtp": {"host": "127.0.0.1", "port": smtp.port, "tls": "none"}, "sender": "pbx@example.org",
            "recipients": ["ops@example.org", "lead@example.org"], "test_recipient": "qa@example.org",
            "db": str(tmp_path / "alerts.db"), "hostname": "freeswitch-node-01", "token": "t0ken",
            "listen_port": 0, "cooldown_seconds": 600, "retry_delays": [10, 20], "max_per_hour": 5}


@pytest.fixture
def notifier(config):
    clock = Clock()
    service = ka.Notifier(ka.validate(config), clock)
    service.clock = clock
    return service


def grafana(status="firing", title="KNTU PBX service is down", severity="critical", fingerprint="f1", **annotations):
    return {"status": status, "alerts": [{
        "status": status, "fingerprint": fingerprint, "startsAt": "2026-12-28T10:00:00Z",
        "labels": {"alertname": title, "severity": severity, "service": "freeswitch"},
        "annotations": {"summary": "FreeSWITCH does not answer.", "runbook": "systemctl status kntu-pbx-core", **annotations},
        "values": {"A": 0, "C": 1}}]}


def subjects(smtp):
    return [m["Subject"] for m in smtp.messages]


# --- content -----------------------------------------------------------------------------

def test_the_mail_contains_everything_an_operator_needs(notifier, smtp):
    notifier.receive(grafana())
    notifier.tick()
    (mail,) = smtp.messages
    assert mail["Subject"] == "CRITICAL - KNTU PBX service is down"
    assert smtp.recipients == [["ops@example.org", "lead@example.org"]]
    body = mail.get_content()
    for expected in ("Alert:     KNTU PBX service is down", "Severity:  CRITICAL", "Service:   freeswitch",
                     "Hostname:  freeswitch-node-01", "2026-12-28T10:00:00Z", "FreeSWITCH does not answer.",
                     "A = 0", "systemctl status kntu-pbx-core"):
        assert expected in body


def test_line_breaks_in_an_alert_name_cannot_inject_headers(notifier, smtp):
    notifier.receive(grafana(title="x\r\nBcc: victim@example.org"))
    notifier.tick()
    assert smtp.messages[0]["Bcc"] is None and smtp.recipients[0] == ["ops@example.org", "lead@example.org"]


# --- deduplication, cooldown, severity -------------------------------------------------------

def test_repeated_notifications_send_one_mail_per_cooldown(notifier, smtp):
    for _ in range(5):
        notifier.receive(grafana())
        notifier.tick()
    assert len(smtp.messages) == 1
    notifier.clock.now += 601
    notifier.receive(grafana())
    notifier.tick()
    assert len(smtp.messages) == 2


def test_a_different_alert_is_not_deduplicated(notifier, smtp):
    notifier.receive(grafana()), notifier.receive(grafana(title="Disk almost full", fingerprint="f2"))
    notifier.tick()
    assert len(smtp.messages) == 2


def test_resolved_is_sent_once_after_a_firing_mail(notifier, smtp):
    notifier.receive(grafana("resolved"))                 # never reported: nothing to resolve
    notifier.receive(grafana())
    notifier.receive(grafana("resolved")), notifier.receive(grafana("resolved"))
    notifier.tick()
    assert subjects(smtp) == ["CRITICAL - KNTU PBX service is down", "RESOLVED - KNTU PBX service is down"]


def test_a_flapping_alert_is_quiet_within_the_cooldown(notifier, smtp):
    for _ in range(4):
        notifier.receive(grafana()), notifier.receive(grafana("resolved"))
        notifier.tick()
    assert len(smtp.messages) == 2                        # one firing, one resolved


def test_an_alert_that_fires_again_and_stays_is_reported_after_the_cooldown(notifier, smtp):
    notifier.receive(grafana()), notifier.receive(grafana("resolved")), notifier.receive(grafana())
    notifier.tick()
    assert len(smtp.messages) == 2
    notifier.clock.now += 601                             # Grafana itself repeats only every 4 hours
    notifier.tick()
    assert subjects(smtp)[-1].startswith("CRITICAL") and len(smtp.messages) == 3


def test_alerts_below_the_configured_severity_are_not_mailed(config, smtp):
    notifier = ka.Notifier(ka.validate({**config, "min_severity": "critical"}), Clock())
    notifier.receive(grafana(severity="warning"))
    notifier.tick()
    assert smtp.messages == []


def test_deduplication_survives_a_restart(config, smtp):
    clock = Clock()
    for _ in range(2):
        notifier = ka.Notifier(ka.validate(config), clock)
        notifier.receive(grafana())
        notifier.tick()
    assert len(smtp.messages) == 1


def test_a_storm_is_limited_per_hour_and_nothing_is_lost(notifier, smtp):
    for number in range(8):
        notifier.receive(grafana(title=f"alert {number}", fingerprint=str(number)))
    notifier.tick()
    assert len(smtp.messages) == 5
    notifier.clock.now += 3601
    notifier.tick()
    assert len(smtp.messages) == 8


# --- delivery --------------------------------------------------------------------------------

def test_failed_delivery_is_retried_and_tracked(notifier, smtp):
    smtp.refuse = "451 try later"
    notifier.receive(grafana())
    notifier.tick()
    (entry,) = notifier.deliveries()
    assert (entry["status"], entry["attempts"]) == ("queued", 1) and "451" in entry["error"]
    notifier.tick()                                        # not due yet
    assert notifier.deliveries()[0]["attempts"] == 1
    smtp.refuse = None
    notifier.clock.now += 11
    notifier.tick()
    assert notifier.deliveries()[0]["status"] == "sent" and len(smtp.messages) == 1


def test_delivery_gives_up_after_the_last_retry(notifier, smtp):
    smtp.refuse = "554 no"
    notifier.receive(grafana())
    for _ in range(5):
        notifier.tick()
        notifier.clock.now += 100
    (entry,) = notifier.deliveries()
    assert (entry["status"], entry["attempts"]) == ("failed", 3)


def test_unreachable_smtp_server_does_not_raise(config):
    config["smtp"]["port"] = 1
    notifier = ka.Notifier(ka.validate(config), Clock())
    notifier.receive(grafana())
    notifier.tick()
    assert notifier.deliveries()[0]["status"] == "queued"


@pytest.fixture(scope="session")
def certificate(tmp_path_factory):
    path = tmp_path_factory.mktemp("tls")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost", "-keyout", path / "key.pem", "-out", path / "cert.pem"],
                   check=True, capture_output=True)
    (path / "both.pem").write_text((path / "key.pem").read_text() + (path / "cert.pem").read_text())
    return path


def test_login_happens_only_after_starttls(config, certificate):
    server = FakeSmtp(certificate / "both.pem", {"pbx": "s3cret"})
    config["smtp"] = {"host": "localhost", "port": server.port, "tls": "starttls", "username": "pbx",
                      "password": "s3cret", "ca_file": str(certificate / "cert.pem")}
    notifier = ka.Notifier(ka.validate(config), Clock())
    notifier.receive(grafana())
    notifier.tick()
    assert server.logins == [("pbx", True)] and len(server.messages) == 1
    server.close()


def test_an_untrusted_certificate_is_refused_and_the_password_stays_secret(config, certificate):
    server = FakeSmtp(certificate / "both.pem", {"pbx": "s3cret"})
    config["smtp"] = {"host": "localhost", "port": server.port, "tls": "starttls", "username": "pbx", "password": "s3cret"}
    notifier = ka.Notifier(ka.validate(config), Clock())
    notifier.receive(grafana())
    notifier.tick()
    assert server.logins == [] and "CERTIFICATE" in notifier.deliveries()[0]["error"].upper()
    assert "s3cret" not in json.dumps(notifier.deliveries())
    server.close()


# --- test mode -------------------------------------------------------------------------------

def test_test_mode_mails_only_the_test_recipient_and_raises_no_alert(notifier, smtp):
    notifier.receive(grafana())
    result = notifier.send_test("warning")
    assert result["status"] == "sent"
    assert smtp.recipients == [["qa@example.org"]]
    assert smtp.messages[0]["Subject"] == "[TEST] WARNING - KNTU PBX test notification"
    assert "TEST" in smtp.messages[0].get_content() and "No action is required" in smtp.messages[0].get_content()
    assert [a["title"] for a in notifier.alerts()] == ["KNTU PBX service is down"]


def test_test_mode_reports_a_delivery_failure(notifier, smtp):
    smtp.refuse = "550 no such user"
    result = notifier.send_test("critical")
    assert result["status"] == "failed" and "550" in result["error"]


# --- configuration -------------------------------------------------------------------------------

@pytest.mark.parametrize("change,message", [
    ({"sender": ""}, "sender"), ({"recipients": []}, "recipients"), ({"recipients": ["nobody"]}, "recipients"),
    ({"test_recipient": "a@b\nc"}, "test_recipient"), ({"token": ""}, "token"),
    ({"min_severity": "loud"}, "min_severity"), ({"cooldown_seconds": -1}, "cooldown_seconds"),
    ({"smtp": {"host": ""}}, "smtp.host"), ({"smtp": {"host": "m", "port": 0}}, "smtp.port"),
    ({"smtp": {"host": "m", "tls": "maybe"}}, "smtp.tls"),
    ({"smtp": {"host": "mail.example.org", "tls": "none", "username": "u", "password": "p"}}, "without TLS")])
def test_invalid_configuration_is_refused_with_the_name_of_the_setting(config, change, message):
    with pytest.raises(ka.ConfigError, match=message):
        ka.validate({**config, **change})


# --- webhook ---------------------------------------------------------------------------------------

@pytest.fixture
def web(notifier):
    server = ka.make_server(notifier)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def post(url, body, token="t0ken", path="/kntu-pbx-alerts"):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    request = urllib.request.Request(url + path, data, {"Authorization": f"Bearer {token}"})
    try:
        return urllib.request.urlopen(request, timeout=5).status
    except urllib.error.HTTPError as error:
        return error.code


def test_webhook_accepts_grafana_and_refuses_everything_else(web, notifier):
    assert post(web, grafana(), token="wrong") == 401
    assert post(web, b"not json") == 400
    assert post(web, {"alerts": "x"}) == 400
    assert post(web, b"x" * 300_000) == 413
    assert post(web, grafana(), path="/other") == 404
    assert notifier.alerts() == []
    assert post(web, grafana()) == 200
    assert len(notifier.alerts()) == 1


def test_watchdog_reports_a_dead_monitoring_stack_once_and_its_recovery(notifier, smtp):
    healthy = HTTPServer(("127.0.0.1", 0), type("H", (BaseHTTPRequestHandler,), {
        "do_GET": lambda self: (self.send_response(200), self.end_headers()), "log_message": lambda *a: None}))
    threading.Thread(target=healthy.serve_forever, daemon=True).start()
    target = {"name": "Grafana", "url": "http://127.0.0.1:1/"}
    notifier.config["watch"], notifier.config["watch_failures"] = [target], 3
    for _ in range(2):
        notifier.watch()
    assert notifier.alerts() == []
    notifier.watch(), notifier.watch(), notifier.tick()
    target["url"] = f"http://127.0.0.1:{healthy.server_address[1]}/"
    notifier.watch(), notifier.tick()
    assert subjects(smtp) == ["CRITICAL - Grafana is not reachable", "RESOLVED - Grafana is not reachable"]
    healthy.shutdown()
