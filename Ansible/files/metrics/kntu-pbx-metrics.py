#!/usr/bin/env python3
"""Write KNTU PBX metrics in Prometheus textfile format.

Run by kntu-pbx-metrics.timer every 15 s; node-exporter's textfile collector
serves the output file to Prometheus.

Metrics:
  kntu_pbx_up                        1 if the container answers fs_cli, else 0
  kntu_pbx_active_calls              bridged calls     (fs_cli: show calls count)
  kntu_pbx_active_channels           channels / legs   (fs_cli: show channels count)
  kntu_pbx_registrations             SIP registrations (fs_cli: sofia status profile internal reg)
  kntu_pbx_container_cpu_percent     podman stats CPU %
  kntu_pbx_container_memory_bytes    podman stats memory usage
  kntu_pbx_container_memory_percent  podman stats memory %
"""
import json
import os
import re
import subprocess
import sys
import tempfile

CONTAINER = os.environ.get("KNTU_PBX_CONTAINER", "kntu_pbx_core")
OUT_FILE = os.environ.get("KNTU_PBX_METRICS_FILE", "/var/lib/kntu-pbx/metrics/kntu_pbx.prom")
SIP_PROFILE = os.environ.get("KNTU_SIP_PROFILE", "internal")
TIMEOUT = 10

UNITS = {
    "b": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12,
    "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4,
}


def run(cmd):
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
        return res.returncode, res.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def fs_cli(command):
    return run(["podman", "exec", CONTAINER, "fs_cli", "-x", command])


def total(output):
    """fs_cli 'show ...' output ends with '<N> total.'"""
    m = re.search(r"(\d+)\s+total\.", output)
    return int(m.group(1)) if m else None


def registrations():
    """Number of devices registered on the SIP profile.

    `show registrations` reads FreeSWITCH's sip_registrations table, which keeps ONE row per extension:
    a second device of the same extension overwrites the row, and unregistering that device deletes it,
    so the extension disappears although its other device is still registered (0 while phones are up).
    The profile's own registration list shows every binding.
    """
    code, out = fs_cli(f"sofia status profile {SIP_PROFILE} reg")
    if code == 0:
        m = re.search(r"Total items returned:\s*(\d+)", out)
        if m:
            return int(m.group(1))
        return len(re.findall(r"^User:", out, re.M))
    return total(fs_cli("show registrations")[1])


def parse_size(text):
    m = re.match(r"\s*([\d.]+)\s*([a-zA-Z]*)", text or "")
    if not m:
        return None
    return float(m.group(1)) * UNITS.get(m.group(2).lower() or "b", 1)


def parse_percent(text):
    m = re.match(r"\s*([\d.]+)", str(text or ""))
    return float(m.group(1)) if m else None


def container_stats():
    code, out = run(["podman", "stats", "--no-stream", "--format", "json", CONTAINER])
    if code != 0:
        return {}
    try:
        data = json.loads(out)
    except ValueError:
        return {}
    if isinstance(data, list):
        data = data[0] if data else {}
    return {
        "cpu": parse_percent(data.get("cpu_percent") or data.get("CPU")),
        "mem": parse_size(str(data.get("mem_usage") or data.get("MemUsage") or "").split("/")[0]),
        "mem_pct": parse_percent(data.get("mem_percent") or data.get("MemPerc")),
    }


def main():
    metrics = []

    def add(name, help_text, value):
        if value is None:
            return
        metrics.append(f"# HELP {name} {help_text}\n# TYPE {name} gauge\n{name} {value}\n")

    code, status = fs_cli("status")
    up = 1 if code == 0 and "UP" in status else 0
    add("kntu_pbx_up", "FreeSWITCH in kntu_pbx_core answers fs_cli (1 = up).", up)

    if up:
        add("kntu_pbx_active_calls", "Active bridged calls.", total(fs_cli("show calls count")[1]))
        add("kntu_pbx_active_channels", "Active channels (call legs).", total(fs_cli("show channels count")[1]))
        add("kntu_pbx_registrations", "Active SIP registrations.", registrations())

    stats = container_stats()
    add("kntu_pbx_container_cpu_percent", "CPU usage of the PBX container in percent.", stats.get("cpu"))
    add("kntu_pbx_container_memory_bytes", "Memory usage of the PBX container in bytes.", stats.get("mem"))
    add("kntu_pbx_container_memory_percent", "Memory usage of the PBX container in percent.", stats.get("mem_pct"))

    out_dir = os.path.dirname(OUT_FILE)
    os.makedirs(out_dir, exist_ok=True)
    # atomic replace so node-exporter never reads a half-written file
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".kntu_pbx.", suffix=".tmp")
    with os.fdopen(fd, "w") as fh:
        fh.write("".join(metrics))
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT_FILE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
