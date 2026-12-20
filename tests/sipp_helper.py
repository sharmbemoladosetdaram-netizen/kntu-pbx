"""Small wrapper around the SIPp binary used by the KNTU PBX tests.

Configuration (environment variables):
  KNTU_PBX_HOST        PBX IP / hostname (required, tests are skipped without it)
  KNTU_PBX_PORT        SIP port of the internal profile            (default 5060)
  KNTU_SIP_PASSWORD    SIP password of the test extensions          (required)
  KNTU_TEST_CALLER     extension used as caller                     (default 1018)
  KNTU_TEST_CALLEE     extension used as callee / hunt group        (default 1019)
  KNTU_TEST_LOCAL_IP   local IP the PBX can reach                   (auto-detected)
  KNTU_TEST_BASE_PORT  first local SIP port used by the tests       (default 5090)
  KNTU_SIPP            SIPp binary                                  (default "sipp")
  KNTU_SSH_HOST        [user@]host of the PBX: run fs_cli over ssh (key authentication) to
                       check things inside the container; without it a local podman is used

Needs SIPp 3.7 or newer: the scenarios rely on -oocsf, -d and [$variable] references.
"""
import os
import shlex
import shutil
import socket
import subprocess
import time
from pathlib import Path

CONTAINER = os.environ.get("KNTU_PBX_CONTAINER", "kntu_pbx_core")
SSH_HOST = os.environ.get("KNTU_SSH_HOST")
SCENARIO_DIR = Path(__file__).resolve().parent / "sipp"


def env(name, default=None):
    value = os.environ.get(name, default)
    return value if value not in ("", None) else default


class SippConfig:
    def __init__(self):
        self.host = env("KNTU_PBX_HOST")
        self.port = int(env("KNTU_PBX_PORT", "5060"))
        self.password = env("KNTU_SIP_PASSWORD")
        self.caller = env("KNTU_TEST_CALLER", "1018")
        self.callee = env("KNTU_TEST_CALLEE", "1019")
        self.base_port = int(env("KNTU_TEST_BASE_PORT", "5090"))
        self.sipp = env("KNTU_SIPP", "sipp")
        self.local_ip = env("KNTU_TEST_LOCAL_IP") or (self._detect_local_ip() if self.host else None)

    def _detect_local_ip(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((self.host, self.port))
            return s.getsockname()[0]

    def missing(self):
        problems = []
        if not self.host:
            problems.append("KNTU_PBX_HOST is not set")
        if not self.password:
            problems.append("KNTU_SIP_PASSWORD is not set")
        if not shutil.which(self.sipp):
            problems.append(f"SIPp binary '{self.sipp}' not found")
        return problems


def fs_cli(command, timeout=20):
    """Output of an fs_cli command in the PBX container, or None when there is no way to run it.

    Over ssh when KNTU_SSH_HOST is set (key authentication, batch mode), otherwise through a
    local podman.  The command is quoted for the remote shell, so '|' and ';' are safe.
    """
    if SSH_HOST:
        remote = "podman exec %s fs_cli -x %s" % (CONTAINER, shlex.quote(command))
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", SSH_HOST, remote]
        stderr = subprocess.DEVNULL          # ssh's own warnings must not end up in the answer
    elif shutil.which("podman"):
        argv = ["podman", "exec", CONTAINER, "fs_cli", "-x", command]
        stderr = subprocess.STDOUT
    else:
        return None
    try:
        res = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return res.stdout


def _with_hold(kw):
    """hold_ms=<n> (how long a UAC keeps the call up) becomes SIPp's -d <n>, the duration of every
    <pause/> in the scenario. SIPp 3.7 rejects a -key inside the pause attribute."""
    kw = dict(kw)
    hold = kw.pop("hold_ms", None)
    if hold is None:
        return kw
    return {**kw, "extra": ["-d", str(hold), *kw.get("extra", [])]}


class Sipp:
    """Build and run SIPp commands. Every instance gets its own SIP and media port."""

    def __init__(self, cfg: SippConfig):
        self.cfg = cfg

    def _cmd(self, scenario, port, keys=None, auth_user=None, client=True,
             calls=1, timeout=30, extra=None):
        cmd = [self.cfg.sipp]
        if client:
            cmd.append(f"{self.cfg.host}:{self.cfg.port}")
        cmd += [
            "-sf", str(SCENARIO_DIR / scenario),
            "-i", self.cfg.local_ip,
            "-p", str(port),
            "-mp", str(port + 2000),   # unique media port per instance
            "-timeout", f"{timeout}s", "-timeout_error",
            "-nostdin",
        ]
        if calls:  # None/0 = unlimited (UAS serving a load test)
            cmd += ["-m", str(calls)]
        if client:
            # FreeSWITCH sends an unsolicited MWI NOTIFY to every new contact; the out-of-call
            # scenario answers it, so it is neither dropped nor taken for an unexpected message
            cmd += ["-oocsf", str(SCENARIO_DIR / "ooc_notify.xml")]
        if auth_user:
            cmd += ["-au", auth_user, "-ap", self.cfg.password]
        for k, v in (keys or {}).items():
            cmd += ["-key", k, str(v)]
        cmd += extra or []
        return cmd

    def run(self, scenario, port, **kw):
        timeout = kw.get("timeout", 30)
        cmd = self._cmd(scenario, port, **_with_hold(kw))
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 15)

    def start(self, scenario, port, **kw):
        cmd = self._cmd(scenario, port, **_with_hold(kw))
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    # --- convenience -------------------------------------------------------
    def register(self, user, port, expires=120):
        return self.run("register.xml", port, keys={"user": user, "expires": expires},
                        auth_user=user, timeout=15)

    def call(self, dest, port, hold_ms=2000, timeout=60, **kw):
        return self.run("uac_call.xml", port,
                        keys={"caller": self.cfg.caller, "dest": dest},
                        auth_user=self.cfg.caller, timeout=timeout, hold_ms=hold_ms, **kw)

    def start_call(self, dest, port, hold_ms=2000, timeout=60):
        return self.start("uac_call.xml", port,
                          keys={"caller": self.cfg.caller, "dest": dest},
                          auth_user=self.cfg.caller, timeout=timeout, hold_ms=hold_ms)

    def start_uas(self, scenario, port, timeout=60, calls=1):
        proc = self.start(scenario, port, client=False, timeout=timeout, calls=calls)
        time.sleep(0.5)  # let SIPp bind its port before the PBX sends anything
        return proc


def describe(result):
    """Readable failure output for a CompletedProcess or finished Popen."""
    if isinstance(result, subprocess.CompletedProcess):
        out = (result.stdout or "") + (result.stderr or "")
        code = result.returncode
    else:
        out = result.stdout.read() if result.stdout else ""
        code = result.returncode
    tail = "\n".join(out.strip().splitlines()[-25:])
    return f"exit code {code}\n{tail}"
