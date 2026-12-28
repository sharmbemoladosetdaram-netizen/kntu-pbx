"""Call-state tracking and call control (Ansible/files/callcontrol/kntu_pbx_calls.py)."""
import itertools
import json
import sqlite3
import threading
import time

import pytest

import kntu_pbx_calls as kc
from fake_esl import FakeEsl

_clock = itertools.count(1_800_000_000)


def ev(name, uuid, at=None, **headers):
    event = {"Event-Name": name, "Unique-ID": uuid,
             "Event-Date-Timestamp": str(int((at if at is not None else next(_clock)) * 1_000_000))}
    event.update({key.replace("_", "-"): value for key, value in headers.items()})
    return event


@pytest.fixture
def tracker(tmp_path):
    return kc.CallTracker(kc.Store(str(tmp_path / "calls.db")))


def ring(tracker, caller, callee, a, b):
    tracker.handle_event(ev("CHANNEL_CREATE", a, Call_Direction="inbound",
                            Caller_Caller_ID_Number=caller, Caller_Destination_Number=callee))
    tracker.handle_event(ev("CHANNEL_ORIGINATE", b, Call_Direction="outbound", Other_Leg_Unique_ID=a))
    return tracker.by_leg(a)["id"]


def answer(tracker, a, b, at=None):
    tracker.handle_event(ev("CHANNEL_ANSWER", b, at))
    tracker.handle_event(ev("CHANNEL_ANSWER", a, at))
    tracker.handle_event(ev("CHANNEL_BRIDGE", a, at, Other_Leg_Unique_ID=b))


def connect(tracker, caller, callee, a, b):
    call_id = ring(tracker, caller, callee, a, b)
    answer(tracker, a, b)
    return call_id


def hangup(tracker, uuid, cause="NORMAL_CLEARING", at=None):
    tracker.handle_event(ev("CHANNEL_HANGUP_COMPLETE", uuid, at, Hangup_Cause=cause))


# --- identification and life cycle ------------------------------------------------------

def test_a_call_is_identified_by_its_own_id_and_both_leg_uuids(tracker):
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    call = tracker.get(call_id)
    assert (call["caller"], call["callee"], call["a_uuid"], call["b_uuid"]) == ("1001", "1002", "a1", "b1")
    assert call_id not in ("a1", "b1")
    assert tracker.by_leg("a1")["id"] == tracker.by_leg("b1")["id"] == call_id


def test_life_cycle_timestamps_and_hangup_cause(tracker):
    call_id = ring(tracker, "1001", "1002", "a1", "b1")
    assert tracker.get(call_id)["state"] == "RINGING"
    answer(tracker, "a1", "b1", at=2_000_000_000)
    assert tracker.get(call_id)["state"] == "ACTIVE"
    hangup(tracker, "a1", at=2_000_000_042)
    call = tracker.get(call_id)
    assert (call["state"], call["hangup_cause"]) == ("ENDED", "NORMAL_CLEARING")
    assert (call["answered_at"], call["ended_at"]) == (2_000_000_000, 2_000_000_042)


@pytest.mark.parametrize("cause,state", [
    ("USER_BUSY", "REJECTED"), ("CALL_REJECTED", "REJECTED"),
    ("ORIGINATOR_CANCEL", "ENDED"), ("NO_ANSWER", "ENDED"),
    ("NORMAL_TEMPORARY_FAILURE", "FAILED"), ("USER_NOT_REGISTERED", "FAILED")])
def test_outcome_of_a_call_that_was_never_answered(tracker, cause, state):
    call_id = ring(tracker, "1001", "1002", "a1", "b1")
    hangup(tracker, "a1", cause)
    assert tracker.get(call_id)["state"] == state


def test_hunting_ends_with_the_device_that_answered(tracker):
    call_id = ring(tracker, "1001", "1002", "a1", "b1")
    hangup(tracker, "b1", "NO_ANSWER")
    assert tracker.get(call_id)["state"] == "RINGING"
    tracker.handle_event(ev("CHANNEL_ORIGINATE", "b2", Call_Direction="outbound", Other_Leg_Unique_ID="a1"))
    answer(tracker, "a1", "b2")
    assert tracker.get(call_id)["b_uuid"] == "b2"


def test_answered_without_a_partner_is_answered_not_active(tracker):
    """Voicemail and conference rooms: the caller is answered, but not bridged to a phone."""
    call_id = ring(tracker, "1001", "1002", "a1", "b1")
    tracker.handle_event(ev("CHANNEL_ANSWER", "a1"))
    assert tracker.get(call_id)["state"] == "ANSWERED"


# --- hold / resume ------------------------------------------------------------------------

def test_hold_duration_is_accumulated_over_several_holds(tracker):
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    base = 2_000_000_000
    for name, at in (("CHANNEL_HOLD", 0), ("CHANNEL_UNHOLD", 10), ("CHANNEL_HOLD", 20), ("CHANNEL_UNHOLD", 25)):
        tracker.handle_event(ev(name, "b1", base + at))
    call = tracker.get(call_id)
    assert (call["state"], call["hold_seconds"], call["hold_count"]) == ("ACTIVE", 15, 2)
    assert (call["held_at"], call["resumed_at"]) == (base + 20, base + 25)


def test_hangup_while_held_counts_the_open_hold(tracker):
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    tracker.handle_event(ev("CHANNEL_HOLD", "b1", 2_000_000_000))
    hangup(tracker, "a1", at=2_000_000_007)
    assert (tracker.get(call_id)["state"], tracker.get(call_id)["hold_seconds"]) == ("ENDED", 7)


def test_call_stays_held_until_both_parties_have_resumed(tracker):
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    tracker.handle_event(ev("CHANNEL_HOLD", "b1"))
    tracker.handle_event(ev("CHANNEL_HOLD", "a1"))
    tracker.handle_event(ev("CHANNEL_UNHOLD", "b1"))
    assert tracker.get(call_id)["state"] == "HELD"
    tracker.handle_event(ev("CHANNEL_UNHOLD", "a1"))
    assert tracker.get(call_id)["state"] == "ACTIVE"


def test_events_after_the_end_do_not_revive_a_call(tracker):
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    hangup(tracker, "a1")
    for name in ("CHANNEL_HOLD", "CHANNEL_UNHOLD", "CHANNEL_ANSWER", "CHANNEL_BRIDGE"):
        tracker.handle_event(ev(name, "a1"))
    assert tracker.get(call_id)["state"] == "ENDED"


def test_second_call_to_a_busy_extension_is_marked_waiting(tracker):
    first = connect(tracker, "1001", "1002", "a1", "b1")
    second = ring(tracker, "1003", "1002", "a2", "b2")
    assert (tracker.get(first)["waiting"], tracker.get(second)["waiting"]) == (0, 1)


def test_three_callers_scenario_keeps_every_call_in_its_own_state(tracker):
    """Section 2.7: A, C and D call B; B holds, answers and resumes them one after the other."""
    states = lambda: [tracker.get(i)["state"] for i in ids]
    ids = [connect(tracker, "1001", "1002", "a1", "b1")]
    tracker.handle_event(ev("CHANNEL_HOLD", "b1"))
    ids.append(connect(tracker, "1003", "1002", "a2", "b2"))
    assert states() == ["HELD", "ACTIVE"]
    tracker.handle_event(ev("CHANNEL_HOLD", "b2"))
    ids.append(connect(tracker, "1004", "1002", "a3", "b3"))
    assert states() == ["HELD", "HELD", "ACTIVE"]
    hangup(tracker, "b3"), hangup(tracker, "a3")
    tracker.handle_event(ev("CHANNEL_UNHOLD", "b2"))
    assert states() == ["HELD", "ACTIVE", "ENDED"]
    hangup(tracker, "b2"), hangup(tracker, "a2")
    tracker.handle_event(ev("CHANNEL_UNHOLD", "b1"))
    assert states() == ["ACTIVE", "ENDED", "ENDED"]


# --- persistence and reconciliation -----------------------------------------------------------

def test_state_survives_a_restart(tmp_path):
    path = str(tmp_path / "calls.db")
    first = kc.CallTracker(kc.Store(path))
    call_id = connect(first, "1001", "1002", "a1", "b1")
    first.handle_event(ev("CHANNEL_HOLD", "b1", 2_000_000_000))
    second = kc.CallTracker(kc.Store(path))
    assert second.get(call_id)["state"] == "HELD"
    second.handle_event(ev("CHANNEL_UNHOLD", "b1", 2_000_000_009))
    assert (second.get(call_id)["state"], second.get(call_id)["hold_seconds"]) == ("ACTIVE", 9)


def row(uuid, direction, call_uuid, state="ACTIVE", cid="1001", dest="1002"):
    return {"uuid": uuid, "direction": direction, "call_uuid": call_uuid, "callstate": state,
            "cid_num": cid, "dest": dest, "created_epoch": "1800000000"}


def test_reconcile_ends_calls_that_vanished_while_disconnected(tracker):
    gone, alive = connect(tracker, "1001", "1002", "a1", "b1"), connect(tracker, "1003", "1002", "a2", "b2")
    tracker.reconcile([row("a2", "inbound", "a2"), row("b2", "outbound", "a2", "HELD")])
    assert (tracker.get(gone)["state"], tracker.get(gone)["hangup_cause"]) == ("ENDED", "LOST_TRACK")
    assert tracker.get(alive)["state"] == "HELD"


def test_reconcile_adopts_calls_that_started_while_disconnected(tracker):
    tracker.reconcile([row("a9", "inbound", "a9"), row("b9", "outbound", "a9")])
    call = tracker.by_leg("a9")
    assert (call["state"], call["b_uuid"], call["callee"]) == ("ACTIVE", "b9", "1002")


def test_database_failure_does_not_stop_the_tracking(tracker):
    tracker.store.db.close()
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    assert tracker.get(call_id)["state"] == "ACTIVE"
    assert tracker.store.healthy is False


def test_purge_removes_only_finished_calls_older_than_the_retention(tracker):
    old, live = connect(tracker, "1001", "1002", "a1", "b1"), connect(tracker, "1001", "1003", "a2", "b2")
    hangup(tracker, "a1", at=1_000)
    tracker.store.purge(older_than=2_000)
    remaining = {call["id"] for call in tracker.store.history(10)}
    assert old not in remaining and live in {call["id"] for call in tracker.live()}


# --- call control -------------------------------------------------------------------------------

class Switch:
    """Stands in for FreeSWITCH behind the ESL api: hold commands raise the matching event."""

    def __init__(self, tracker):
        self.tracker, self.commands, self.dead, self.error, self.silent = tracker, [], set(), None, False

    def api(self, command):
        self.commands.append(command)
        words = command.split()
        if words[0] == "uuid_exists":
            return "false" if words[1] in self.dead else "true"
        if self.error:
            return self.error
        if words[0] == "uuid_hold" and not self.silent:
            name = "CHANNEL_UNHOLD" if words[1] == "off" else "CHANNEL_HOLD"
            threading.Timer(0.02, self.tracker.handle_event, [ev(name, words[-1])]).start()
        return "+OK Success\n"

    def sent(self, verb):
        return [c for c in self.commands if c.startswith(verb)]


@pytest.fixture
def control(tracker):
    switch = Switch(tracker)
    return kc.CallControl(tracker, switch.api, confirm_timeout=0.5), switch


def test_hold_and_resume_address_the_leg_of_the_holding_party_only(tracker, control):
    ctl, switch = control
    call_id, other = connect(tracker, "1001", "1002", "a1", "b1"), connect(tracker, "1003", "1002", "a2", "b2")
    assert ctl.hold(call_id)["state"] == "HELD"
    assert tracker.get(other)["state"] == "ACTIVE"
    assert ctl.resume(call_id)["state"] == "ACTIVE"
    assert switch.sent("uuid_hold") == ["uuid_hold b1", "uuid_hold off b1"]


def test_hold_by_the_caller_uses_the_a_leg(tracker, control):
    ctl, switch = control
    ctl.hold(connect(tracker, "1001", "1002", "a1", "b1"), by="1001")
    assert switch.sent("uuid_hold") == ["uuid_hold a1"]


def test_simultaneous_hold_requests_issue_one_command(tracker, control):
    ctl, switch = control
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    results = []
    threads = [threading.Thread(target=lambda: results.append(ctl.hold(call_id)["state"])) for _ in range(8)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert results == ["HELD"] * 8 and switch.sent("uuid_hold") == ["uuid_hold b1"]


def test_a_finished_call_cannot_be_held(tracker, control):
    ctl, switch = control
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    hangup(tracker, "a1")
    with pytest.raises(kc.ControlError, match="ENDED"):
        ctl.hold(call_id)
    assert switch.commands == []


def test_a_channel_that_vanished_is_not_held(tracker, control):
    ctl, switch = control
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    switch.dead.add("b1")
    with pytest.raises(kc.ControlError, match="no longer exists"):
        ctl.hold(call_id)
    assert switch.sent("uuid_hold") == []


def test_ringing_and_unknown_calls_are_refused(tracker, control):
    ctl, _ = control
    with pytest.raises(kc.ControlError, match="RINGING"):
        ctl.hold(ring(tracker, "1001", "1002", "a1", "b1"))
    with pytest.raises(kc.ControlError, match="unknown call"):
        ctl.hold("nope")


def test_command_failures_are_reported_and_counted(tracker, control):
    ctl, switch = control
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    switch.error = "-ERR Operation Failed\n"
    with pytest.raises(kc.ControlError, match="Operation Failed"):
        ctl.hold(call_id)
    switch.error, switch.silent = None, True
    with pytest.raises(kc.ControlError, match="not confirmed"):
        ctl.hold(call_id)
    assert ctl.failures == 2 and tracker.get(call_id)["state"] == "ACTIVE"


def test_a_hold_made_on_the_phone_must_be_resumed_on_the_phone(tracker, control):
    ctl, switch = control
    call_id = connect(tracker, "1001", "1002", "a1", "b1")
    tracker.handle_event(ev("CHANNEL_HOLD", "b1"))
    with pytest.raises(kc.ControlError, match="on the phone"):
        ctl.resume(call_id)
    assert switch.sent("uuid_hold") == []


def test_resuming_an_active_call_changes_nothing(tracker, control):
    ctl, switch = control
    assert ctl.resume(connect(tracker, "1001", "1002", "a1", "b1"))["state"] == "ACTIVE"
    assert switch.commands == []


# --- event socket client and service ---------------------------------------------------------------

def test_esl_client_authenticates_and_runs_api_commands():
    server = FakeEsl(api=lambda cmd: "true" if cmd == "uuid_exists a1" else "-ERR no")
    client = kc.EslClient("127.0.0.1", server.port, "secret")
    assert client.api("uuid_exists a1") == "true"
    client.close(), server.close()


def test_esl_client_reports_a_wrong_password_without_printing_it():
    server = FakeEsl()
    with pytest.raises(kc.EslError) as error:
        kc.EslClient("127.0.0.1", server.port, "wr0ng-pass")
    assert "wr0ng-pass" not in str(error.value)
    server.close()


@pytest.mark.parametrize("bad", ["uuid_kill a1\n\napi shutdown", "uuid_kill a1\rx"])
def test_esl_client_refuses_command_injection(bad):
    server = FakeEsl()
    client = kc.EslClient("127.0.0.1", server.port, "secret")
    with pytest.raises(kc.EslError):
        client.api(bad)
    assert server.commands == []
    client.close(), server.close()


def wait(predicate, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_service_reconnects_and_resynchronises_after_an_esl_disconnect(tmp_path):
    channels = {"rows": []}
    server = FakeEsl(api=lambda cmd: json.dumps(channels) if cmd.startswith("show channels") else "+OK\n")
    service = kc.Service({"esl_port": server.port, "esl_password": "secret", "db": str(tmp_path / "c.db"),
                          "metrics_file": str(tmp_path / "m.prom"), "reconnect_delay": 0.05})
    threading.Thread(target=service.follow_events, daemon=True).start()
    assert wait(lambda: service.esl_up)
    server.event(ev("CHANNEL_CREATE", "a1", Call_Direction="inbound", Caller_Caller_ID_Number="1001",
                    Caller_Destination_Number="1002"))
    assert wait(lambda: service.tracker.by_leg("a1"))
    call_id = service.tracker.by_leg("a1")["id"]
    server.drop()                                     # the call ends while the socket is down
    assert wait(lambda: service.tracker.get(call_id)["state"] == "ENDED")
    assert wait(lambda: service.esl_up)
    service.stop(), server.close()


def test_metrics_show_esl_state_calls_and_failures(tmp_path):
    service = kc.Service({"esl_port": 1, "esl_password": "x", "db": str(tmp_path / "c.db"),
                          "metrics_file": str(tmp_path / "m.prom")})
    connect(service.tracker, "1001", "1002", "a1", "b1")
    ring(service.tracker, "1001", "1003", "a2", "b2")
    hangup(service.tracker, "a2", "NORMAL_TEMPORARY_FAILURE")
    service.write_metrics()
    text = (tmp_path / "m.prom").read_text()
    assert "kntu_pbx_esl_up 0\n" in text and "kntu_pbx_calldb_up 1\n" in text
    assert 'kntu_pbx_calls{state="ACTIVE"} 1\n' in text
    assert 'kntu_pbx_calls_finished_total{outcome="FAILED"} 1\n' in text
    assert "kntu_pbx_callcontrol_failures_total 0\n" in text


def test_control_socket_answers_requests_and_reports_errors(tmp_path):
    import tempfile
    path = tempfile.mkdtemp(prefix="kc") + "/s"           # AF_UNIX paths are limited to ~100 characters
    service = kc.Service({"esl_port": 1, "esl_password": "x", "db": str(tmp_path / "c.db"),
                          "metrics_file": str(tmp_path / "m.prom"), "socket": path})
    service.serve_control()
    call_id = connect(service.tracker, "1001", "1002", "a1", "b1")
    listing = kc.request(path, {"command": "list"})
    assert [c["id"] for c in listing["calls"]] == [call_id]
    assert "unknown call" in kc.request(path, {"command": "hold", "call": "nope"})["error"]
    assert "event socket" in kc.request(path, {"command": "hold", "call": call_id})["error"]
    assert "unknown command" in kc.request(path, {"command": "rm -rf"})["error"]
    service.stop()


def test_history_is_queryable_with_plain_sql(tmp_path):
    path = str(tmp_path / "calls.db")
    tracker = kc.CallTracker(kc.Store(path))
    connect(tracker, "1001", "1002", "a1", "b1")
    hangup(tracker, "a1")
    states = [s for (s,) in sqlite3.connect(path).execute("SELECT state FROM transitions ORDER BY id")]
    assert states == ["RINGING", "ANSWERED", "ACTIVE", "ENDED"]
