import contextlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sipp_helper import Sipp, SippConfig, describe  # noqa: E402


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
