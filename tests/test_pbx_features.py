"""KPBX-37 / 38 / 39 / 41 / 42 / 44: PIN conference rooms, wait-for-moderator, the ad-hoc 3-way
merge, the blast dial and voicemail, driven by the pure-Python softphones of
tests/onserver/pbxtest.py (REGISTER with digest auth, RFC 2833 DTMF, real audio).

Why not SIPp: SIPp can only send DTMF through a raw socket (root), and the ad-hoc merge needs
one phone that holds two calls at once.

Run from any machine the PBX can reach by SIP.  The tests check the PBX through fs_cli, so set
KNTU_SSH_HOST (e.g. root@192.168.21.52, key authentication) or run where podman can exec into
the container:

    KNTU_PBX_HOST=192.168.21.52 KNTU_SIP_PASSWORD=1234 KNTU_SSH_HOST=root@192.168.21.52 pytest -v tests/
"""
import os
import re
import sys
import time
from pathlib import Path

import pytest

from sipp_helper import SippConfig

ROOM, PIN = "3050", "4321"
PIN_PROMPT_SECONDS = 4.5      # welcome_enter_pin.wav takes ~3.6 s; digits typed while it plays are not collected
HUNT_TIMEOUT = int(os.environ.get("KNTU_HUNT_TIMEOUT", "15"))   # leg_timeout in 01_sequential.xml
_ports = iter(range(21600, 21900))   # every phone needs its own SIP port


def room_name(pbx, room):
    """A PIN room's conference is named "<room>-<domain>"."""
    return room + "-" + pbx.fs("global_getvar domain_name")


def wait(pbx, predicate, timeout, interval=0.25):
    return pbx.wait_until(predicate, timeout, interval)


@pytest.fixture(scope="session")
def pbx():
    """The softphone library, configured for the PBX under test.  Skips when there is no fs_cli."""
    cfg = SippConfig()
    if not cfg.host or not cfg.password:
        pytest.skip("PBX feature tests need KNTU_PBX_HOST and KNTU_SIP_PASSWORD")
    os.environ.setdefault("PBX_SERVER", cfg.host)
    os.environ.setdefault("PBX_SIP_PASSWORD", cfg.password)
    os.environ.setdefault("PBX_LOCAL_IP", cfg.local_ip or cfg.host)
    if os.environ.get("KNTU_SSH_HOST"):
        os.environ.setdefault("PBX_SSH_HOST", os.environ["KNTU_SSH_HOST"])
    sys.path.insert(0, str(Path(__file__).resolve().parent / "onserver"))
    import pbxtest
    if "UP" not in pbxtest.fs("status"):
        pytest.skip("cannot run fs_cli on the PBX: set KNTU_SSH_HOST (e.g. root@<pbx ip>) "
                    "or run the tests where podman can exec into the container")
    return pbxtest


@pytest.fixture
def phones(pbx):
    """make(user, answer=None) -> registered softphone; answer = seconds until it answers a call."""
    made = []

    def make(user, answer=None):
        phone = pbx.Phone(user, next(_ports), pbx.PASSWORD, auto_answer_delay=answer)
        assert phone.wait_registration(15), f"phone {user} did not register"
        made.append(phone)
        return phone

    yield make
    for phone in made:
        phone.stop()
    wait(pbx, lambda: "0 total" in pbx.fs("show channels"), 15)


@pytest.fixture
def rooms(pbx):
    """setup(room, pin, moderators=None) provisions PIN rooms; every provisioned key is removed at the end."""
    provisioned = []

    def setup(room, pin=PIN, moderators=None):
        pbx.fs(f"db insert/kaman_conf_pins/{room}/{pin}")
        if moderators:
            pbx.fs(f"db insert/kaman_conf_moderators/{room}/{moderators}")
        provisioned.append(room)
        return room, pin

    yield setup
    for room in provisioned:
        pbx.fs(f"db delete/kaman_conf_pins/{room}")
        pbx.fs(f"db delete/kaman_conf_moderators/{room}")


def conf_info(pbx, name):
    """{'count', 'flags', 'members'} of a live conference (None when it does not exist).

    `conference list` answers e.g.
        +OK Conference 3050-192.168.21.52 (2 members rate: 8000 flags: running|...|wait_mod)
        36;sofia/internal/1017@192.168.21.52;<uuid>;1017;1017;hear|speak|talking|moderator;0;0;100
    One line per member: id;channel;uuid;caller id name;caller id number;flags;volume in;volume out;energy
    """
    lines = pbx.fs("conference list").splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(?:\+OK\s+)?Conference\s+(\S+)\s+\((\d+) members?\s+rate: \d+\s+flags: ([^\s)]*)\)?\s*$", line)
        if not m or m.group(1) != name:
            continue
        members = []
        for row in lines[i + 1:]:
            if not re.match(r"^\d+;", row):
                break
            fields = row.split(";")
            members.append({"id": fields[0], "name": fields[3], "number": fields[4],
                            "flags": fields[5].split("|")})
        return {"count": int(m.group(2)), "flags": m.group(3).split("|"), "members": members}
    return None


def channels(pbx):
    """The rows of `show channels as xml` (named fields, so commas in a field cannot shift columns)."""
    xml = pbx.fs("show channels as xml")
    return [{k: v for k, v in re.findall(r"<([\w_]+)>([^<]*)</[\w_]+>", block)}
            for block in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S)]


def events(call):
    return [e[1] for e in call.events]


# --- KPBX-37 / 44 / 56: PIN-protected rooms ---------------------------------------------

def test_pin_room_joins_with_the_right_pin(pbx, phones, rooms):
    """A member enters the PIN after the prompt and is put into the room at once."""
    room, pin = rooms(ROOM)
    member = phones("1018")
    call = member.invite(room)
    assert wait(pbx, lambda: call.state == "up", 20), events(call)          # answered: PIN prompt
    assert conf_info(pbx, room_name(pbx, room)) is None

    time.sleep(PIN_PROMPT_SECONDS)
    call.send_dtmf(f"{pin}#")
    live = wait(pbx, lambda: (c := conf_info(pbx, room_name(pbx, room)))
                and c["count"] == 1 and "1018" in [m["number"] for m in c["members"]], 15)
    assert live, f"member not in the room after the correct PIN: {events(call)} {conf_info(pbx, room)}"
    assert call.state == "up"


def test_pin_room_rejects_a_wrong_pin(pbx, phones, rooms):
    """KPBX-44: a wrong PIN is not accepted; the caller is played the error prompt and hung up."""
    room, _ = rooms(ROOM)
    caller = phones("1016")
    call = caller.invite(room)
    assert wait(pbx, lambda: call.state == "up", 20), events(call)
    time.sleep(PIN_PROMPT_SECONDS)
    call.send_dtmf("1111#")
    assert wait(pbx, lambda: call.state == "ended", 25), f"caller with a wrong PIN was kept: {events(call)}"
    assert "bye received" in events(call)
    assert conf_info(pbx, room_name(pbx, room)) is None


def test_unprovisioned_room_is_refused(pbx, phones):
    """A 30XX number that is not a room answers with "not active" and hangs up."""
    pbx.fs("db delete/kaman_conf_pins/3099")
    caller = phones("1016")
    call = caller.invite("3099")
    assert wait(pbx, lambda: call.state == "up", 20), events(call)
    assert wait(pbx, lambda: call.state == "ended", 20), f"call to an unprovisioned room stayed up: {events(call)}"
    assert "bye received" in events(call)


def test_members_wait_for_the_moderator(pbx, phones, rooms):
    """KPBX-37: with a designated moderator who has not arrived, a member with the PIN waits on
    hold (conference flag wait_mod); when the moderator joins - without PIN - the meeting starts."""
    room, pin = rooms(ROOM, moderators="1017")
    name = room_name(pbx, room)
    member, moderator = phones("1018"), phones("1017")

    call = member.invite(room)
    assert wait(pbx, lambda: call.state == "up", 20), events(call)
    time.sleep(PIN_PROMPT_SECONDS)
    call.send_dtmf(f"{pin}#")
    waiting = wait(pbx, lambda: (c := conf_info(pbx, name)) and c["count"] == 1, 20)
    assert waiting, f"member did not join: {events(call)}"
    assert "wait_mod" in conf_info(pbx, name)["flags"], conf_info(pbx, name)

    mod_call = moderator.invite(room)                    # moderator: no PIN prompt
    assert wait(pbx, lambda: mod_call.state == "up", 20), events(mod_call)
    started = wait(pbx, lambda: (c := conf_info(pbx, name)) and c["count"] == 2
                   and "wait_mod" not in c["flags"], 20)
    assert started, conf_info(pbx, name)
    by_number = {m["number"]: m["flags"] for m in conf_info(pbx, name)["members"]}
    assert "moderator" in by_number["1017"], by_number
    assert "moderator" not in by_number["1018"], by_number
    assert call.state == "up" and mod_call.state == "up"


def test_pin_room_cannot_shadow_an_extension(pbx, phones):
    """A PIN stored for an extension number does not turn the extension into a conference room:
    the phone rings normally (the room lookup only covers 30XX)."""
    pbx.fs("db insert/kaman_conf_pins/1009/1234")
    try:
        callee, caller = phones("1009", 1.0), phones("1018")
        call = caller.invite("1009")
        offered = wait(pbx, lambda: callee.last_offer and callee.last_offer.state in ("ringing", "up"), 15)
        assert offered, "the call was answered by a PIN prompt instead of ringing extension 1009"
        assert wait(pbx, lambda: call.state == "up" and callee.last_offer.state == "up", 15)
    finally:
        pbx.fs("db delete/kaman_conf_pins/1009")


# --- KPBX-38 / 39 / 44: ad-hoc 3-way merge ---------------------------------------------

def test_second_call_from_the_same_phone_is_merged_into_a_conference(pbx, phones):
    """1001 talks to 1002, puts the call on hold and calls 1003 from the same phone: when 1003
    answers, all three are in conf_1001 and the held line is released.  One of the three may
    leave, the other two stay."""
    a, b, c = phones("1001"), phones("1002", 1.0), phones("1003", 1.0)
    first = a.invite("1002")
    assert wait(pbx, lambda: first.state == "up" and b.last_offer and b.last_offer.state == "up", 25)
    time.sleep(1.5)                                  # let the call settle; FreeSWITCH ignores a re-INVITE that arrives while the call is still being set up
    first.hold()                                     # "new call" on a phone: the first call goes on hold
    assert wait(pbx, lambda: any(r["dest"] == "1002" and r["direction"] == "inbound" and r["callstate"] == "HELD"
                                 for r in channels(pbx)), 10), "the first call was not put on hold"

    second = a.invite("1003")
    assert wait(pbx, lambda: second.state == "up" and c.last_offer and c.last_offer.state == "up", 25)
    merged = wait(pbx, lambda: (i := conf_info(pbx, "conf_1001")) and i["count"] == 3, 25)
    assert merged, f"calls were not merged: {conf_info(pbx, 'conf_1001')}"
    assert {m["number"] for m in conf_info(pbx, "conf_1001")["members"]} == {"1001", "1002", "1003"}
    assert first.state == "ended" and "bye received" in events(first)      # the held line

    b.last_offer.hangup()                                                   # 1002 leaves
    assert wait(pbx, lambda: (i := conf_info(pbx, "conf_1001")) and i["count"] == 2, 15)
    time.sleep(1)
    assert second.state == "up" and c.last_offer.state == "up"               # 1001 and 1003 stay connected


def test_concurrent_calls_without_hold_are_not_merged(pbx, phones):
    """Several calls at the same time from one endpoint (console, call-centre softphone, load
    generator) stay separate calls: only a call that is on hold is merged."""
    a, b = phones("1001"), phones("1002", 1.0)
    calls = [a.invite("1002") for _ in range(3)]
    assert wait(pbx, lambda: all(c.state == "up" for c in calls)
                and sum(1 for c in b.calls.values() if c.state == "up") >= 3, 25), [events(c) for c in calls]
    time.sleep(5)                                    # the merge hook waits for the bridge and runs here
    assert conf_info(pbx, "conf_1001") is None, f"calls without a held call were merged: {conf_info(pbx, 'conf_1001')}"
    assert all(c.state == "up" and "bye received" not in events(c) for c in calls), [events(c) for c in calls]


def test_no_merge_from_another_phone_of_the_same_extension(pbx, phones):
    """An extension may be registered on several phones.  A call made from a second phone of the
    same extension must not be merged with the first phone's call."""
    first_phone, second_phone = phones("1001"), phones("1001")
    b, c = phones("1002", 1.0), phones("1003", 1.0)
    call1 = first_phone.invite("1002")
    assert wait(pbx, lambda: call1.state == "up" and b.last_offer and b.last_offer.state == "up", 25)
    call2 = second_phone.invite("1003")
    assert wait(pbx, lambda: call2.state == "up" and c.last_offer and c.last_offer.state == "up", 25)
    time.sleep(5)                                    # the merge hook waits for the bridge and runs here
    assert conf_info(pbx, "conf_1001") is None, f"two unrelated calls were merged: {conf_info(pbx, 'conf_1001')}"
    assert call1.state == "up" and b.last_offer.state == "up"
    assert call2.state == "up" and c.last_offer.state == "up"


# --- KPBX-41 / 53: blast dial ------------------------------------------------------------

def test_blast_dial_calls_every_member_into_the_room(pbx, phones):
    """Dialling 3100 puts the caller in the meeting and calls the configured members (1001-1003);
    everybody who answers is in the same conference."""
    members = [phones(user, 1.0) for user in ("1001", "1002", "1003")]
    caller = phones("1004")
    call = caller.invite("3100")
    assert wait(pbx, lambda: call.state == "up", 20), events(call)
    called = [wait(pbx, lambda m=m: m.last_offer and m.last_offer.state == "up", 25) for m in members]
    assert all(called), "not every member was called into the meeting"
    assert {m.last_offer.number for m in members} == {"3100"}        # presented caller id
    assert wait(pbx, lambda: (i := conf_info(pbx, "3100")) and i["count"] == 4, 15), conf_info(pbx, "3100")


# --- KPBX-42: voicemail ------------------------------------------------------------------

def test_unanswered_call_goes_to_voicemail(pbx, phones):
    """Nobody answers the (ringing) extension: after the leg timeout the caller reaches voicemail."""
    callee, caller = phones("1019"), phones("1018")
    call = caller.invite("1019")
    offered = wait(pbx, lambda: callee.last_offer and callee.last_offer.state == "ringing", 15)
    assert offered, "the extension was not ringed"
    assert wait(pbx, lambda: call.state == "up", HUNT_TIMEOUT + 20), events(call)   # voicemail answers


def test_voicemail_disabled_hangs_up_instead(pbx, phones):
    """With voicemail disabled for the extension the unanswered call simply ends."""
    pbx.fs("db insert/kaman_vm_enabled/1019/off")
    try:
        callee, caller = phones("1019"), phones("1018")
        call = caller.invite("1019")
        assert wait(pbx, lambda: call.state == "ended", HUNT_TIMEOUT + 20), events(call)
        assert "answered" not in events(call)
    finally:
        pbx.fs("db delete/kaman_vm_enabled/1019")


def test_voicemail_box_is_reachable_with_98(pbx, phones):
    """*98 opens the caller's own mailbox; the voicemail PIN is accepted and the caller stays in the menu."""
    caller = phones("1018")
    call = caller.invite("*98")
    assert wait(pbx, lambda: call.state == "up", 20), events(call)
    time.sleep(5)                                     # "enter your password" prompt
    call.send_dtmf("1018#")                           # voicemail PIN = extension number
    time.sleep(3)
    assert call.state == "up", f"mailbox login failed: {events(call)}"
    assert "bye received" not in events(call)

