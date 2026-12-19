"""Automated SIP tests for KNTU PBX (KPBX-48, KPBX-49).

Every test drives real SIP traffic with SIPp against the deployed PBX and
uses SIPp's exit code as the verdict (0 = every expected message was seen).

Run:  KNTU_PBX_HOST=<ip> KNTU_SIP_PASSWORD=<pw> pytest -v tests/
"""
import os
import shutil
import subprocess
import time

import pytest

from sipp_helper import describe

HUNT_LEG_TIMEOUT = int(os.environ.get("KNTU_HUNT_TIMEOUT", "15"))  # leg_timeout in 01_sequential.xml
CONF_ROOM = os.environ.get("KNTU_CONF_ROOM", "3050")               # 3000-3099, see 02_conference.xml
CONTAINER = os.environ.get("KNTU_PBX_CONTAINER")                   # optional: verify via fs_cli


def port(cfg, offset):
    return cfg.base_port + offset


def wait(proc, timeout):
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    return proc


# --- KPBX-48: registration and basic call ----------------------------------

def test_register_with_test_credentials(sipp, cfg):
    """REGISTER -> 401 challenge -> REGISTER with digest -> 200 OK."""
    p = port(cfg, 0)
    res = sipp.register(cfg.caller, p)
    try:
        assert res.returncode == 0, f"registration of {cfg.caller} failed:\n{describe(res)}"
    finally:
        sipp.register(cfg.caller, p, expires=0)


def test_register_with_wrong_password_is_rejected(sipp, cfg):
    """A wrong password must not produce 200 OK (SIPp exits non-zero)."""
    cmd = sipp._cmd("register.xml", port(cfg, 1), keys={"user": cfg.caller, "expires": 60},
                    auth_user=cfg.caller, timeout=10)
    cmd[cmd.index("-ap") + 1] = cfg.password + "-wrong"
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert res.returncode != 0, "PBX accepted a REGISTER with a wrong password"


def test_basic_call_invite_to_bye(sipp, cfg, callee):
    """INVITE -> 407 -> INVITE(auth) -> 180/200 -> ACK -> BYE -> 200, callee answers."""
    (uas,) = callee([("uas_answer.xml", port(cfg, 10))])
    res = sipp.call(cfg.callee, port(cfg, 2), hold_ms=2000, timeout=40)
    assert res.returncode == 0, f"caller side failed:\n{describe(res)}"
    wait(uas, 20)
    assert uas.returncode == 0, f"callee side failed:\n{describe(uas)}"


# --- KPBX-49: sequential hunting ----------------------------------------------

@pytest.mark.hunting
def test_hunting_timeout_moves_to_next_contact(sipp, cfg, callee):
    """First contact rings but never answers; after leg_timeout the PBX CANCELs it
    and the second contact answers. Contacts are rung in registration order."""
    noanswer, answer = callee([("uas_noanswer.xml", port(cfg, 20)),
                               ("uas_answer.xml", port(cfg, 21))], timeout=HUNT_LEG_TIMEOUT + 60)
    started = time.monotonic()
    res = sipp.call(cfg.callee, port(cfg, 3), hold_ms=2000, timeout=HUNT_LEG_TIMEOUT + 45)
    elapsed = time.monotonic() - started

    assert res.returncode == 0, f"caller was not connected after the timeout:\n{describe(res)}"
    wait(noanswer, 20)
    assert noanswer.returncode == 0, f"first contact was not rung + cancelled:\n{describe(noanswer)}"
    wait(answer, 20)
    assert answer.returncode == 0, f"second contact did not get the call:\n{describe(answer)}"
    assert elapsed >= HUNT_LEG_TIMEOUT - 1, f"call was answered after {elapsed:.1f}s, before the {HUNT_LEG_TIMEOUT}s leg timeout"


@pytest.mark.hunting
def test_hunting_reject_moves_to_next_contact(sipp, cfg, callee):
    """First contact rejects with 486 Busy Here; the PBX moves on at once to the next contact."""
    reject, answer = callee([("uas_reject.xml", port(cfg, 30)),
                             ("uas_answer.xml", port(cfg, 31))])
    started = time.monotonic()
    res = sipp.call(cfg.callee, port(cfg, 4), hold_ms=2000, timeout=40)
    elapsed = time.monotonic() - started

    assert res.returncode == 0, f"caller was not connected after the reject:\n{describe(res)}"
    wait(reject, 20)
    assert reject.returncode == 0, f"first contact did not get the call:\n{describe(reject)}"
    wait(answer, 20)
    assert answer.returncode == 0, f"second contact did not get the call:\n{describe(answer)}"
    assert elapsed < HUNT_LEG_TIMEOUT + 2 + 5, "reject should not wait for the leg timeout"


# --- KPBX-49: conference -------------------------------------------------------

@pytest.mark.conference
def test_conference_join(sipp, cfg):
    """Dialling a permanent room is answered and the caller joins the conference."""
    proc = sipp.start_call(CONF_ROOM, port(cfg, 5), hold_ms=6000, timeout=30)
    members = None
    if CONTAINER and shutil.which("podman"):
        time.sleep(3)
        out = subprocess.run(["podman", "exec", CONTAINER, "fs_cli", "-x", f"conference {CONF_ROOM} list"],
                             capture_output=True, text=True, timeout=15)
        members = out.stdout
    wait(proc, 40)
    assert proc.returncode == 0, f"conference call failed:\n{describe(proc)}"
    if members is not None:
        assert cfg.caller in members, f"caller {cfg.caller} not listed in conference {CONF_ROOM}:\n{members}"
