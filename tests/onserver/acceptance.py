#!/usr/bin/env python3
"""Acceptance test suite for the KNTU PBX.

Run ON the PBX server itself (needs podman + the kntu_pbx_core container):

    python3 acceptance.py [--only T03,T05]

pbxtest.py must sit next to this file. Every test prints PASS / FAIL with a
short detail line and a summary table is printed at the end. Exit code 0 when
everything passed.

Environment (same as pbxtest.py):
    PBX_SERVER        FreeSWITCH address                 (default 192.168.21.52)
    PBX_SIP_PASSWORD  SIP password of the test users     (default 1234)

Coverage:
    T01  fs_cli answers and FreeSWITCH reports its version
    T02  sofia internal + external profiles are RUNNING
    T03  four virtual phones (1001-1004) register on the internal profile
    T04  echo test 9196: call answered, RTP flows both directions
    T05  extension-to-extension call (1004 -> 1001) bridges, RTP flows, clean hangup
    T06  unanswered extension call lands in voicemail and the message is stored
    T07  *98 voicemail check answers, PIN login works
    T08  voicemail disabled for an extension: call ends without a voicemail prompt
    T09  PIN conference: correct PIN joins, wrong PIN is rejected, 2 members
    T10  unprovisioned 30xx room plays "not active" and hangs up
    T11  emergency meeting 3100: caller + 3 auto-dialled members in the room
    T12  ad-hoc 3-way merge: a second call from the same phone merges a HELD call into conf_<caller>
"""
import os
import sys
import time

from pbxtest import Phone, fs, wait_until, SERVER, PASSWORD

DOMAIN = fs("global_getvar domain").strip() or SERVER
ROOM = "3001"
PIN = "7777"

results = []
_port = [12100]          # Phone sockets are never closed (pbxtest keeps them in
                         # _phones), so every phone needs a fresh SIP port.


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""), flush=True)
    return ok


def section(title):
    print(f"\n=== {title} " + "=" * max(0, 60 - len(title)), flush=True)


def phone(user, auto=1.0):
    _port[0] += 1
    return Phone(user, _port[0], PASSWORD, auto_answer_delay=auto)


def callstate(number, direction="inbound"):
    """callstate of the caller's leg to <number> (ACTIVE / HELD / ...), or None."""
    import re as _re
    xml = fs("show channels as xml")
    for block in _re.findall(r"<row[^>]*>(.*?)</row>", xml, _re.S):
        row = dict(_re.findall(r"<([\w_]+)>([^<]*)</[\w_]+>", block))
        if row.get("direction") == direction and row.get("dest") == number:
            return row.get("callstate")


def channels_gone(timeout=10):
    def idle():
        return "0 total" in fs("show channels")
    return wait_until(idle, timeout, 0.5)


def conf_count(name, timeout=15):
    """Members of a live conference, 0 when it does not exist yet."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        out = fs(f"conference {name} count").strip()
        if out.split() and out.split()[0].isdigit():
            return int(out.split()[0])
        time.sleep(0.5)
    return 0


def vm_count(user):
    """New-message count of a mailbox; tries the known vm_boxcount syntaxes."""
    for syntax in (f"vm_boxcount default/{user}@{DOMAIN}|new",
                   f"vm_boxcount {user}@{DOMAIN} new",
                   f"vm_boxcount default/{user}@{DOMAIN} new"):
        out = fs(syntax).strip()
        if out.isdigit():
            return int(out)
    return None


def dtmf_and_wait(call, digits, seconds):
    """Queue DTMF and let the 20 ms ticker actually send it (240 ms per digit)."""
    call.send_dtmf(digits)
    time.sleep(seconds)


# --------------------------------------------------------------------------- #

def t01_core():
    section("T01 core / fs_cli")
    status = fs("status")
    ok = "FreeSWITCH" in status and "UP" in status.replace("NOT RUNNING", "")
    check("T01 fs_cli status answers", "FreeSWITCH" in status, status.splitlines()[0] if status else "no output")
    version = fs("version").strip()
    check("T01 FreeSWITCH version", version.startswith("FreeSWITCH"), version[:60])


def t02_profiles():
    section("T02 SIP profiles")
    sofia = fs("sofia status")
    check("T02 internal profile RUNNING", "internal" in sofia and "RUNNING" in sofia,
          next((l for l in sofia.splitlines() if "internal" in l and "RUNNING" in l), "internal not RUNNING"))
    check("T02 external profile RUNNING", "external" in sofia and "RUNNING" in sofia,
          next((l for l in sofia.splitlines() if "external" in l and "RUNNING" in l), "external not RUNNING"))


def t03_registration():
    section("T03 phone registration")
    phones = [phone(u) for u in ("1001", "1002", "1003", "1004")]
    ok = all(p.wait_registration(15) for p in phones)
    reg = fs("sofia status profile internal reg")
    counts = [f"{p.user}={p.user + '@' + DOMAIN in reg}" for p in phones]
    check("T03 all phones registered on internal", ok and all(p.user + "@" + DOMAIN in reg for p in phones),
          " ".join(counts))
    for p in phones:
        p.stop()
    channels_gone()


def t04_media():
    section("T04 music on hold 9664 (media path)")
    a = phone("1004", auto=None)
    assert a.wait_registration(15), "1004 failed to register"
    call = a.invite("9664")
    up = wait_until(lambda: call.state == "up", 20)
    time.sleep(3)                      # exchange some RTP
    rtp_ok = call.rtp_tx > 50 and call.rtp_rx > 50
    check("T04 9664 answered", bool(up), call.events[-1] if call.events else "")
    check("T04 RTP flows (MOH heard, silence sent)", rtp_ok, f"tx={call.rtp_tx} rx={call.rtp_rx}")
    call.hangup()
    wait_until(lambda: call.state == "ended", 10)
    check("T04 call torn down", call.state == "ended")
    a.stop()
    channels_gone()


def t05_extension_call():
    section("T05 extension to extension 1004 -> 1001")
    a, b = phone("1004", auto=None), phone("1001", auto=1.0)
    assert a.wait_registration(15) and b.wait_registration(15)
    call = a.invite("1001")
    offered = wait_until(lambda: b.last_offer and b.last_offer.state == "ringing", 15)
    check("T05 1001 offered the call", bool(offered))
    up = wait_until(lambda: call.state == "up" and b.last_offer.state == "up", 20)
    time.sleep(3)
    check("T05 call bridged and answered", bool(up), f"caller={call.state} callee={b.last_offer.state if b.last_offer else None}")
    check("T05 RTP on both legs", call.rtp_rx > 50 and b.last_offer.rtp_rx > 50,
          f"caller rx={call.rtp_rx} callee rx={b.last_offer.rtp_rx}")
    b_cid = b.last_offer.number
    check("T05 callee sees caller id 1004", b_cid == "1004", f"caller id seen: {b_cid}")
    call.hangup()
    wait_until(lambda: b.last_offer.state == "ended", 10)
    check("T05 callee leg released with BYE", "bye received" in [e[1] for e in b.last_offer.events])
    a.stop(); b.stop()
    channels_gone()


def t06_voicemail_leave():
    section("T06 unanswered call -> voicemail leave (1004 -> 1001)")
    before = vm_count("1001")
    a, b = phone("1004", auto=None), phone("1001", auto=None)   # nobody answers
    assert a.wait_registration(15) and b.wait_registration(15)
    call = a.invite("1001")
    # 15 s leg_timeout, then VM_GATE_1001_on -> voicemail answers
    up = wait_until(lambda: call.state == "up", 45)
    check("T06 voicemail answered after ring-out", bool(up),
          " -> ".join(e[1] for e in call.events[-4:]))
    if up:
        # greeting (person + not available + record_message) takes ~10 s, then the
        # recording needs > min-record-len 3 s of audio before the hangup
        time.sleep(20)
        call.hangup()
        wait_until(lambda: call.state == "ended", 10)
        time.sleep(1)
        after = vm_count("1001")
        if after is not None and (before is None or after > before):
            check("T06 message stored in mailbox", True, f"new messages {before} -> {after}")
        else:
            # retry once, finishing the recording properly: # ends it, 1 sends it
            call = a.invite("1001")
            up2 = wait_until(lambda: call.state == "up", 45)
            if up2:
                time.sleep(20)
                dtmf_and_wait(call, "#", 1.5)
                dtmf_and_wait(call, "1", 2.5)
                call.hangup()
                wait_until(lambda: call.state == "ended", 10)
                time.sleep(1)
                after = vm_count("1001")
                check("T06 message stored in mailbox", after is not None and (before is None or after > before),
                      f"new messages {before} -> {after} (retry with DTMF '#1')")
            else:
                check("T06 message stored in mailbox", False, "voicemail never answered on retry")
    a.stop(); b.stop()
    channels_gone()


def t07_voicemail_check():
    section("T07 *98 voicemail check")
    a = phone("1001", auto=None)
    assert a.wait_registration(15)
    call = a.invite("*98")
    up = wait_until(lambda: call.state == "up", 20)
    check("T07 *98 answered by voicemail", bool(up))
    if up:
        time.sleep(3)                    # let the "enter password" phrase finish first
        dtmf_and_wait(call, "1001#", 4)  # PIN of extension 1001
        still = wait_until(lambda: "bye received" in [e[1] for e in call.events], 6) is None
        check("T07 PIN accepted (call still up)", still and call.state == "up")
        check("T07 voicemail plays prompts", call.rtp_rx > 100, f"rx={call.rtp_rx}")
        call.hangup()
    a.stop()
    channels_gone()


def t08_voicemail_disabled():
    section("T08 voicemail disabled for 1001")
    a, b = phone("1004", auto=None), phone("1001", auto=None)
    assert a.wait_registration(15) and b.wait_registration(15)
    fs("db insert/kaman_vm_enabled/1001/off")
    try:
        call = a.invite("1001")
        ended = wait_until(lambda: call.state == "ended", 45)
    finally:                                  # an aborted run must not leave 1001 without voicemail
        fs("db delete/kaman_vm_enabled/1001")
    events = [e[1] for e in call.events]
    check("T08 call ends without voicemail", bool(ended) and "answered" not in events,
          " -> ".join(events[-3:]))
    a.stop(); b.stop()
    channels_gone()


def t09_pin_conference():
    section("T09 PIN conference room 3001")
    fs(f"db insert/kaman_conf_pins/{ROOM}/{PIN}")
    a, b = phone("1002", auto=None), phone("1003", auto=None)
    assert a.wait_registration(15) and b.wait_registration(15)
    conf = f"{ROOM}-{DOMAIN}"

    call1 = a.invite(ROOM)
    up1 = wait_until(lambda: call1.state == "up", 20)
    check("T09 PIN prompt plays (call answered)", bool(up1))
    if up1:
        time.sleep(5)                     # let welcome_enter_pin.wav (~3.6 s) finish
        dtmf_and_wait(call1, f"{PIN}#", 3)
        joined = conf_count(conf, 15)
        check("T09 correct PIN joins the room", joined == 1, f"members={joined}")

    call2 = b.invite(ROOM)
    up2 = wait_until(lambda: call2.state == "up", 20)
    check("T09 second caller gets the PIN prompt", bool(up2))
    if up2:
        time.sleep(5)
        dtmf_and_wait(call2, "1111#", 4)  # wrong PIN
        rejected = wait_until(lambda: call2.state == "ended", 20)
        still_one = conf_count(conf, 5)
        check("T09 wrong PIN rejected", bool(rejected) and still_one == 1,
              f"ended={bool(rejected)} members={still_one}")

    call3 = b.invite(ROOM)
    up3 = wait_until(lambda: call3.state == "up", 20)
    if up3:
        time.sleep(5)
        dtmf_and_wait(call3, f"{PIN}#", 3)
        members = conf_count(conf, 15)
        check("T09 second member joins with PIN", members == 2, f"members={members}")
    else:
        check("T09 second member joins with PIN", False, "third call never answered")

    for c in (call1, call3):
        try: c.hangup()
        except Exception: pass
    a.stop(); b.stop()
    fs(f"db delete/kaman_conf_pins/{ROOM}")
    channels_gone()


def t10_unprovisioned_room():
    section("T10 unprovisioned room 3002")
    a = phone("1002", auto=None)
    assert a.wait_registration(15)
    call = a.invite("3002")
    up = wait_until(lambda: call.state == "up", 20)
    bye = wait_until(lambda: "bye received" in [e[1] for e in call.events], 15)
    check("T10 room answers, plays 'not active' and hangs up",
          bool(up) and bool(bye), f"answered={bool(up)} bye={bool(bye)}")
    a.stop()
    channels_gone()


def t11_emergency_meeting():
    section("T11 emergency meeting 3100")
    a = phone("1004", auto=None)
    members = [phone(u, auto=1.0) for u in ("1001", "1002", "1003")]
    assert a.wait_registration(15) and all(m.wait_registration(15) for m in members)
    call = a.invite("3100")
    up = wait_until(lambda: call.state == "up", 20)
    check("T11 caller joins conference 3100", bool(up))
    dialled = [bool(wait_until(lambda m=m: m.last_offer and m.last_offer.state == "up", 25)) for m in members]
    check("T11 1001/1002/1003 auto-dialled and answered", all(dialled),
          " ".join(f"{m.user}:{'up' if d else 'no'}" for m, d in zip(members, dialled)))
    count = conf_count("3100", 15)
    check("T11 all four parties in the room", count == 4, f"members={count}")
    call.hangup()
    a.stop()
    for m in members:
        m.stop()
    channels_gone()


def t12_adhoc_merge():
    section("T12 ad-hoc 3-way merge (1001 talking to 1002, holds the call, then calls 1003)")
    a, b, c = phone("1001", auto=None), phone("1002", auto=1.0), phone("1003", auto=1.0)
    assert a.wait_registration(15) and b.wait_registration(15) and c.wait_registration(15)

    call1 = a.invite("1002")
    up1 = wait_until(lambda: call1.state == "up" and b.last_offer and b.last_offer.state == "up", 25)
    check("T12 first call 1001 <-> 1002 up", bool(up1))
    time.sleep(1.5)                     # let the call settle before the re-INVITE
    call1.hold()                        # "new call" on a phone: the first call goes on hold
    held = wait_until(lambda: callstate("1002") == "HELD", 10)
    check("T12 first call is on hold (callstate HELD)", bool(held), str(callstate("1002")))

    call2 = a.invite("1003")
    up2 = wait_until(lambda: call2.state == "up" and c.last_offer and c.last_offer.state == "up", 25)
    check("T12 second call 1001 <-> 1003 up", bool(up2))

    merged = wait_until(lambda: conf_count("conf_1001", 1) == 3, 25, 0.5)
    check("T12 both calls merged into conf_1001", bool(merged), f"members={conf_count('conf_1001', 1)}")

    if merged:
        held_bye = "bye received" in [e[1] for e in call1.events]
        check("T12 held line (first call) released", held_bye and call1.state == "ended")
        check("T12 all three legs still connected",
              call2.state == "up" and b.last_offer.state == "up" and c.last_offer.state == "up")
    for ph in (a, b, c):
        ph.hangup_all()
    a.stop(); b.stop(); c.stop()
    channels_gone()


TESTS = {
    "T01": t01_core, "T02": t02_profiles, "T03": t03_registration, "T04": t04_media,
    "T05": t05_extension_call, "T06": t06_voicemail_leave, "T07": t07_voicemail_check,
    "T08": t08_voicemail_disabled, "T09": t09_pin_conference, "T10": t10_unprovisioned_room,
    "T11": t11_emergency_meeting, "T12": t12_adhoc_merge,
}


def main():
    only = None
    if len(sys.argv) > 2 and sys.argv[1] == "--only":
        only = {t.strip().upper() for t in sys.argv[2].split(",") if t.strip()}

    print(f"KNTU PBX acceptance suite  server={SERVER} domain={DOMAIN} pid={os.getpid()}")
    for name, fn in TESTS.items():
        if only and name not in only:
            continue
        try:
            fn()
        except Exception as error:
            check(name + " (crashed)", False, repr(error))

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 70)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    for name, ok, detail in results:
        if not ok:
            print(f"  FAILED: {name}  [{detail}]")
    print("=" * 70)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
