"""Call waiting, hold / resume and several held calls (FreeSWITCH side), with real SIP and audio.

Every phone sends a tone of its own, so each test proves who hears whom - not only that a call
state says so. Needs a reachable PBX and fs_cli like test_pbx_features.py; the tests of the call
tracking service also need KNTU_CALLS_CLI, the command that runs `kntu-pbx-calls` on the PBX
(e.g. "ssh root@192.168.21.52 kntu-pbx-calls").
"""
import json
import os
import shlex
import subprocess
import time
from pathlib import Path

import pytest

# the file on the PBX; set KNTU_HOLD_ANNOUNCEMENT when hold_announcement_file replaces it
ANNOUNCEMENT = os.environ.get("KNTU_HOLD_ANNOUNCEMENT",
                              Path(__file__).resolve().parent.parent / "config/freeswitch/kntu_hold/announcement.wav")
A, B, C, D = "1011", "1012", "1013", "1014"
TONES = {A: 500, B: 700, C: 900, D: 1100}
NOBODY = None


def talk(pbx, caller, callee, number):
    """caller dials number, callee answers; returns both ends of the call."""
    known = set(callee.calls)
    out = caller.invite(number)
    assert pbx.wait_until(lambda: [c for i, c in callee.calls.items() if i not in known and c.state == "ringing"], 10), \
        f"{number} does not ring: {out.events}"
    (incoming,) = [c for i, c in callee.calls.items() if i not in known]
    incoming.answer()
    assert pbx.wait_until(lambda: out.state == "up", 10), out.events
    return out, incoming


def heard(pbx, call, seconds=1.0):
    """Which phone this end hears: its extension, "hold" for announcement / music, None for silence."""
    audio = call.listen(seconds)
    for user, frequency in TONES.items():
        if pbx.tone_share(audio, frequency) > 0.8:
            return user
    return "hold" if pbx.loudness(audio) > 50 else NOBODY


def hears(pbx, call, who, timeout=8):
    """Poll until this end hears `who` (switching takes a moment, music has quiet passages)."""
    last = []

    def check():
        last.append(heard(pbx, call))
        return last[-1] == who
    assert pbx.wait_until(check, timeout, 0), f"expected to hear {who}, heard {last}"


@pytest.fixture
def abcd(phones):
    """Four registered phones that answer by hand."""
    return {user: phones(user, frequency=TONES[user]) for user in (A, B, C, D)}


@pytest.fixture
def cli():
    command = os.environ.get("KNTU_CALLS_CLI")
    if not command:
        pytest.skip("KNTU_CALLS_CLI is not set (the command that runs kntu-pbx-calls on the PBX)")

    def run(*args, ok=True):
        result = subprocess.run(shlex.split(command) + list(args), capture_output=True, text=True, timeout=30)
        assert (result.returncode == 0) == ok, result.stdout + result.stderr
        return json.loads(result.stdout)["calls"] if "--json" in args else result.stdout + result.stderr
    return run


def record(cli, pbx, caller, state, callee=B):
    """The tracked call of this caller, once it has this state."""
    def find():
        # in this order: a call that ends in between is then seen twice, and not missed
        rows = [r for r in cli("--json", "list") + cli("--json", "history")
                if r["caller"] == caller and r["callee"] == callee]
        rows.sort(key=lambda r: r["created_at"])
        return rows[-1] if rows and rows[-1]["state"] == state else None
    found = pbx.wait_until(find, 10, 0.3)
    assert found, f"no call from {caller} in state {state}: {cli('list')} {cli('history')}"
    return found


# --- hold and resume ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["sendonly", "inactive"])
def test_the_held_party_hears_the_hold_audio_until_the_call_is_resumed(pbx, abcd, mode):
    a_end, b_end = talk(pbx, abcd[A], abcd[B], B)
    hears(pbx, a_end, B), hears(pbx, b_end, A)
    b_end.hold(True, mode)
    hears(pbx, a_end, "hold")
    assert heard(pbx, b_end) is NOBODY, "the phone that holds must not hear the announcement"
    assert a_end.state == b_end.state == "up"
    b_end.hold(False)
    hears(pbx, a_end, B), hears(pbx, b_end, A)


@pytest.mark.parametrize("holder", ["callee", "caller"])
def test_the_configured_hold_audio_is_played(pbx, abcd, holder):
    """hold_audio_mode, whichever is deployed: the announcement is recognised sample by sample."""
    configured = pbx.fs("global_getvar kntu_hold_audio")
    pause = int(configured.rpartition("silence_stream://")[2]) if "silence_stream" in configured else None
    if pause and pause > 5000:
        pytest.skip("deploy a hold_announcement_pause_ms of at most 5000 to test the repetition")
    a_end, b_end = talk(pbx, abcd[A], abcd[B], B)
    holding, held = (b_end, a_end) if holder == "callee" else (a_end, b_end)
    announcement = pbx.ulaw_file(ANNOUNCEMENT)
    middle = len(announcement) // 2
    extract = announcement[middle:middle + 1600]
    holding.hold()
    time.sleep(0.5)
    if "announcement.wav" not in configured:                       # moh
        audio = held.listen(8)
        assert extract not in audio and pbx.loudness(audio) > 50
        return
    audio = held.listen(len(announcement) / 8000 * (2 if pause and pause > 0 else 1) + (pause or 0) / 1000 + 3)
    assert extract in audio, "the announcement was not received"
    after = audio[audio.index(extract) + len(announcement) - middle + 800:]
    if pause is None:                                              # announcement_then_moh
        assert extract not in after and pbx.loudness(after) > 50, "no music after the announcement"
    elif pause > 0:                                                # announcement_repeat
        assert extract in after, "the announcement was not repeated"
    else:                                                          # announcement_once
        assert after and pbx.loudness(after) < 5, "the line must stay silent after the announcement"


def test_the_caller_can_hold_too(pbx, abcd):
    a_end, b_end = talk(pbx, abcd[A], abcd[B], B)
    a_end.hold()
    hears(pbx, b_end, "hold")
    assert heard(pbx, a_end) is NOBODY
    a_end.hold(False)
    hears(pbx, b_end, A)


def test_hold_and_resume_can_be_repeated(pbx, abcd):
    a_end, b_end = talk(pbx, abcd[A], abcd[B], B)
    for _ in range(3):
        b_end.hold()
        hears(pbx, a_end, "hold")
        b_end.hold(False)
        hears(pbx, a_end, B)


# --- call waiting --------------------------------------------------------------------------------

def test_a_busy_phone_still_rings_for_a_second_caller(pbx, abcd):
    a_end, b_end = talk(pbx, abcd[A], abcd[B], B)
    c_end = abcd[C].invite(B)
    assert pbx.wait_until(lambda: abcd[B].last_offer.number == C, 10), c_end.events
    assert abcd[B].last_offer.state == "ringing" and c_end.state in ("new", "ringing")
    hears(pbx, a_end, B)                                   # the first call is not disturbed
    abcd[B].last_offer.hangup()                            # B declines C
    hears(pbx, a_end, B)
    assert a_end.state == "up"


def test_four_parties_hold_answer_end_and_resume_in_any_order(pbx, abcd):
    """The scenario of the requirement: B talks to A, takes C, takes D, then resumes C and A."""
    a, b_a = talk(pbx, abcd[A], abcd[B], B)
    hears(pbx, a, B)

    b_a.hold()
    c, b_c = talk(pbx, abcd[C], abcd[B], B)
    hears(pbx, c, B), hears(pbx, b_c, C), hears(pbx, a, "hold")

    b_c.hold()
    d, b_d = talk(pbx, abcd[D], abcd[B], B)
    hears(pbx, d, B), hears(pbx, b_d, D), hears(pbx, a, "hold"), hears(pbx, c, "hold")

    b_d.hangup()
    assert pbx.wait_until(lambda: d.state == "ended", 5), d.events
    assert a.state == c.state == "up"
    b_c.hold(False)
    hears(pbx, c, B), hears(pbx, b_c, C), hears(pbx, a, "hold")

    b_c.hangup()
    assert pbx.wait_until(lambda: c.state == "ended", 5), c.events
    b_a.hold(False)
    hears(pbx, a, B), hears(pbx, b_a, A)


def test_a_held_caller_who_hangs_up_does_not_disturb_the_active_call(pbx, abcd):
    a, b_a = talk(pbx, abcd[A], abcd[B], B)
    b_a.hold()
    c, b_c = talk(pbx, abcd[C], abcd[B], B)
    a.hangup()
    assert pbx.wait_until(lambda: b_a.state == "ended", 5), b_a.events
    hears(pbx, c, B), hears(pbx, b_c, C)


# --- call tracking service -------------------------------------------------------------------------

def test_every_state_is_recorded_with_its_times(pbx, abcd, cli):
    a, b_a = talk(pbx, abcd[A], abcd[B], B)
    active = record(cli, pbx, A, "ACTIVE")
    assert active["a_uuid"] and active["b_uuid"] and active["answered_at"] >= active["created_at"]
    b_a.hold()
    assert record(cli, pbx, A, "HELD")["holders"] == [active["b_uuid"]]
    time.sleep(1.5)
    c, b_c = talk(pbx, abcd[C], abcd[B], B)
    assert record(cli, pbx, C, "ACTIVE")["id"] != active["id"]
    b_a.hold(False)
    assert record(cli, pbx, A, "ACTIVE")["hold_seconds"] >= 1.5
    a.hangup()
    ended = record(cli, pbx, A, "ENDED")
    assert ended["id"] == active["id"] and ended["ended_at"] and ended["hangup_cause"] == "NORMAL_CLEARING"
    assert record(cli, pbx, C, "ACTIVE")


def test_calls_that_are_not_answered_are_recorded(pbx, abcd, cli):
    caller = abcd[A].invite(B)
    assert pbx.wait_until(lambda: abcd[B].last_offer and abcd[B].last_offer.state == "ringing", 10)
    record(cli, pbx, A, "RINGING")
    caller.hangup()
    assert record(cli, pbx, A, "ENDED")["answered_at"] is None


def test_a_declined_call_and_an_unknown_number_are_told_apart(pbx, abcd, cli):
    """Without voicemail the caller, the CDR and the tracker get the real reason."""
    pbx.fs(f"db insert/kaman_vm_enabled/{B}/off")
    try:
        call = abcd[A].invite(B)
        assert pbx.wait_until(lambda: abcd[B].last_offer and abcd[B].last_offer.state == "ringing", 10)
        abcd[B].last_offer.hangup()
        assert pbx.wait_until(lambda: call.state == "ended", 10), call.events
        assert record(cli, pbx, A, "REJECTED")["hangup_cause"] == "CALL_REJECTED"
    finally:
        pbx.fs(f"db delete/kaman_vm_enabled/{B}")
    abcd[A].invite("7777777")
    assert record(cli, pbx, A, "FAILED", "7777777")["hangup_cause"] == "NO_ROUTE_DESTINATION"


def test_hold_resume_and_hangup_from_the_command_line(pbx, abcd, cli):
    a, b_a = talk(pbx, abcd[A], abcd[B], B)
    call = record(cli, pbx, A, "ACTIVE")["id"]
    cli("hold", call)
    hears(pbx, a, "hold")
    assert heard(pbx, b_a) is NOBODY
    record(cli, pbx, A, "HELD")
    cli("resume", call)
    hears(pbx, a, B), hears(pbx, b_a, A)
    cli("hangup", call)
    assert pbx.wait_until(lambda: a.state == b_a.state == "ended", 5)
    assert "ended" in cli("hold", call, ok=False).lower()       # no command reaches a finished call


def test_commands_for_several_calls_at_once(pbx, phones, cli):
    """Four calls are held, resumed and hung up in parallel; every call ends up in the right state."""
    from concurrent.futures import ThreadPoolExecutor
    pairs = [("1001", "1005"), ("1002", "1006"), ("1003", "1007"), ("1004", "1008")]
    ends = [talk(pbx, phones(x), phones(y), y) for x, y in pairs]
    ids = [record(cli, pbx, x, "ACTIVE", y)["id"] for x, y in pairs]
    with ThreadPoolExecutor(4) as pool:
        for command, state in (("hold", "HELD"), ("resume", "ACTIVE"), ("hold", "HELD"), ("hangup", "ENDED")):
            list(pool.map(lambda call: cli(command, call), ids))
            assert [record(cli, pbx, x, state, y)["id"] for x, y in pairs] == ids
    assert pbx.wait_until(lambda: all(call.state == "ended" for pair in ends for call in pair), 5)


def test_two_operators_hold_the_same_call(pbx, abcd, cli):
    """Simultaneous hold commands for one call do not toggle or break it."""
    from concurrent.futures import ThreadPoolExecutor
    a, b_a = talk(pbx, abcd[A], abcd[B], B)
    call = record(cli, pbx, A, "ACTIVE")["id"]

    def hold(_):
        try:
            cli("hold", call)
            return True
        except AssertionError:                          # refused: already on hold
            return False
    with ThreadPoolExecutor(5) as pool:
        assert list(pool.map(hold, range(5))).count(True) >= 1
    held = record(cli, pbx, A, "HELD")
    assert held["hold_count"] == 1
    hears(pbx, a, "hold")
    cli("resume", call)
    hears(pbx, a, B)
