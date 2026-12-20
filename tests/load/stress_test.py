#!/usr/bin/env python3
"""KPBX-51: stepped load / stability test for the kntu_pbx_core container.

Concurrent calls are raised step by step (e.g. 5, 10, 20, 40). In every step SIPp
places N calls that each stay up for --hold seconds, while this script samples
the container's CPU / RAM (podman stats) and FreeSWITCH's active call count.
The result is a capacity report (Markdown + CSV) under tests/load/reports/.

Run ON THE PBX SERVER (needs podman + sipp), e.g.:
  KNTU_PBX_HOST=<server IP> KNTU_TEST_LOCAL_IP=<server IP> KNTU_SIP_PASSWORD=<pw> \
      python3 tests/load/stress_test.py --steps 5,10,20,40 --hold 20
(FreeSWITCH binds the server's IP address only, so 127.0.0.1 does not work on the server.)
"""
import argparse
import csv
import datetime as dt
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sipp_helper import Sipp, SippConfig, describe  # noqa: E402

REPORT_DIR = Path(__file__).resolve().parent / "reports"
UNITS = {"b": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3}


def podman_stats(container):
    try:
        out = subprocess.run(["podman", "stats", "--no-stream", "--format", "json", container],
                             capture_output=True, text=True, timeout=10).stdout
        data = json.loads(out)
        data = data[0] if isinstance(data, list) else data
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None, None
    cpu = re.match(r"\s*([\d.]+)", str(data.get("cpu_percent", "")))
    mem = re.match(r"\s*([\d.]+)\s*([a-zA-Z]*)", str(data.get("mem_usage", "")).split("/")[0])
    cpu = float(cpu.group(1)) if cpu else None
    mem_mb = float(mem.group(1)) * UNITS.get((mem.group(2) or "b").lower(), 1) / 1e6 if mem else None
    return cpu, mem_mb


def active_calls(container):
    try:
        out = subprocess.run(["podman", "exec", container, "fs_cli", "-x", "show calls count"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+)\s+total", out)
    return int(m.group(1)) if m else None


def sipp_counts(output):
    def grab(label):
        m = re.search(label + r"\s*\|\s*\d+\s*\|\s*(\d+)", output)
        return int(m.group(1)) if m else None
    return grab("Successful call"), grab("Failed call")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--steps", default="5,10,20,40", help="concurrent calls per step")
    ap.add_argument("--hold", type=int, default=20, help="seconds each call stays up")
    ap.add_argument("--pause", type=int, default=10, help="seconds of rest between steps")
    ap.add_argument("--container", default="kntu_pbx_core")
    ap.add_argument("--sample", type=float, default=2.0, help="sampling interval in seconds")
    ap.add_argument("--max-rate", type=int, default=10,
                    help="calls per second SIPp starts a step with (default 10). FreeSWITCH creates at most "
                         "30 sessions per second (sessions-per-second in switch.conf.xml) and counts every call "
                         "leg as a session, so more than 15 calls per second exceed it and FreeSWITCH refuses "
                         "calls (\"Over Session Rate\", \"Error Creating Session\") - that would measure "
                         "the throttle, not the capacity")
    args = ap.parse_args()

    cfg = SippConfig()
    problems = cfg.missing()
    if problems:
        sys.exit("cannot run load test: " + "; ".join(problems))
    sipp = Sipp(cfg)
    steps = [int(s) for s in args.steps.split(",") if s.strip()]
    uas_port, uac_port = cfg.base_port + 50, cfg.base_port + 51

    reg = sipp.register(cfg.callee, uas_port, expires=3600)
    if reg.returncode != 0:
        sys.exit("REGISTER of callee failed:\n" + describe(reg))
    uas = sipp.start_uas("uas_answer.xml", uas_port, timeout=24 * 3600, calls=None)

    idle_cpu, idle_mem = podman_stats(args.container)
    rows = []
    try:
        for n in steps:
            print(f"[step] {n} concurrent calls, hold {args.hold}s ...", flush=True)
            samples, stop = [], threading.Event()

            def sampler():
                while not stop.is_set():
                    cpu, mem = podman_stats(args.container)
                    samples.append((cpu, mem, active_calls(args.container)))
                    stop.wait(args.sample)

            t = threading.Thread(target=sampler, daemon=True)
            t.start()
            # start the calls at max --max-rate per second so the step measures concurrent calls and not
            # FreeSWITCH's sessions-per-second throttle (default 30, see the help text)
            rate = min(n, args.max_rate)
            res = sipp.run("uac_call.xml", uac_port,
                           keys={"caller": cfg.caller, "dest": cfg.callee},
                           auth_user=cfg.caller, calls=n, timeout=args.hold + 120 + n // max(rate, 1),
                           hold_ms=args.hold * 1000,
                           extra=["-l", str(n), "-r", str(rate), "-rp", "1000"])
            stop.set()
            t.join()

            ok, failed = sipp_counts((res.stdout or "") + (res.stderr or ""))
            cpus = [s[0] for s in samples if s[0] is not None]
            mems = [s[1] for s in samples if s[1] is not None]
            calls = [s[2] for s in samples if s[2] is not None]
            row = {
                "step_calls": n,
                "successful": ok if ok is not None else (n if res.returncode == 0 else ""),
                "failed": failed if failed is not None else (0 if res.returncode == 0 else ""),
                "sipp_exit": res.returncode,
                "peak_active_calls": max(calls) if calls else "",
                "cpu_avg_pct": round(sum(cpus) / len(cpus), 2) if cpus else "",
                "cpu_peak_pct": round(max(cpus), 2) if cpus else "",
                "mem_peak_mb": round(max(mems), 1) if mems else "",
            }
            rows.append(row)
            print("       ", row, flush=True)
            time.sleep(args.pause)
    finally:
        uas.terminate()
        try:
            uas.wait(timeout=5)
        except subprocess.TimeoutExpired:
            uas.kill()
        sipp.register(cfg.callee, uas_port, expires=0)

    REPORT_DIR.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    csv_path = REPORT_DIR / f"capacity-{stamp}.csv"
    md_path = REPORT_DIR / f"capacity-{stamp}.md"
    with csv_path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    stable = [r["step_calls"] for r in rows if r["sipp_exit"] == 0]
    lines = [
        f"# KNTU PBX capacity report — container `{args.container}`",
        "",
        f"- Date: {dt.datetime.now().isoformat(timespec='seconds')}",
        f"- PBX: {cfg.host}:{cfg.port}, caller {cfg.caller} → callee {cfg.callee}, hold {args.hold}s per call, "
        f"calls started at up to {args.max_rate}/s",
        f"- Idle container: CPU {idle_cpu}% , memory {idle_mem} MB",
        f"- Highest step with all calls successful: **{max(stable) if stable else 'none'}** concurrent calls",
        "",
        "| Concurrent calls | Successful | Failed | Peak active calls | CPU avg % | CPU peak % | Memory peak MB |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(f"| {r['step_calls']} | {r['successful']} | {r['failed']} | {r['peak_active_calls']} | "
                     f"{r['cpu_avg_pct']} | {r['cpu_peak_pct']} | {r['mem_peak_mb']} |")
    lines += ["", "Signalling-only load (SIPp sends SDP but no RTP); media load would add CPU."]
    md_path.write_text("\n".join(lines) + "\n")
    print(f"\nReport: {md_path}\nCSV:    {csv_path}")


if __name__ == "__main__":
    main()
