import contextlib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sipp_helper import Sipp, SippConfig, describe  # noqa: E402

_ports = iter(range(12600, 12900))   # one SIP port per phone, below the RTP range of FreeSWITCH (16384-32768)


@pytest.fixture(scope="session")
def cfg():
    config = SippConfig()
    problems = config.missing()
    if problems:
        pytest.skip("SIP tests need a reachable PBX: " + "; ".join(problems))
    return config


@pytest.fixture(scope="session")
def sipp(cfg):
    return Sipp(cfg)


@pytest.fixture
def callee(sipp, cfg):
    """Register SIPp callees for the callee extension and run them as UAS.

    Usage: procs = callee([("uas_noanswer.xml", port), ("uas_answer.xml", port)])
    Each callee REGISTERs from its own port (= its Contact) and then listens there.
    All bindings are removed (Expires: 0) at teardown.
    """
    started = []

    def _start(specs, timeout=60):
        procs = []
        for scenario, port in specs:
            reg = sipp.register(cfg.callee, port)
            assert reg.returncode == 0, f"REGISTER of {cfg.callee} from port {port} failed:\n{describe(reg)}"
            proc = sipp.start_uas(scenario, port, timeout=timeout)
            started.append((proc, port))
            procs.append(proc)
        return procs

    yield _start

    for proc, port in started:
        if proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(Exception):
                proc.wait(timeout=5)
        sipp.register(cfg.callee, port, expires=0)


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
    """make(user, answer=None) -> registered softphone; answer = seconds until it answers a call;
    frequency = the tone it sends."""
    made = []

    def make(user, answer=None, frequency=440):
        phone = pbx.Phone(user, next(_ports), pbx.PASSWORD, auto_answer_delay=answer, frequency=frequency)
        assert phone.wait_registration(15), f"phone {user} did not register"
        made.append(phone)
        return phone

    yield make
    for phone in made:
        phone.stop()
    pbx.wait_until(lambda: "0 total" in pbx.fs("show channels"), 15)
