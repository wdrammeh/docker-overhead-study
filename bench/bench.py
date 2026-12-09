#!/usr/bin/env python3
"""Benchmark harness: native vs Docker (bridge) vs Docker (host) for the Go API.

Subcommands (run as root, global options go BEFORE the subcommand):
    sudo python3 bench/bench.py env
    sudo python3 bench/bench.py load    [--reps 10] [--duration 30] [--warmup 5] [--connections 64]
    sudo python3 bench/bench.py startup [--reps 30]

Output: results/load.csv, results/startup.csv, results/environment.txt
Python standard library only.
"""
import argparse
import csv
import os
import random
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"
BIN = ROOT / "bin" / "api"
DATA_DIR = ROOT / "data"
IMAGE = "dockerbench-api:latest"
CONTAINER = "bench-api"
PORT = 8080
MODES = ["native", "docker-bridge", "docker-host"]
ENDPOINTS = ["/health", "/items"]
CLK_TCK = os.sysconf("SC_CLK_TCK")
DEVNULL = subprocess.DEVNULL

LOAD_FIELDS = [
    "ts_utc", "rep", "mode", "endpoint", "conn", "connections", "threads", "duration_s",
    "rps", "requests", "p50_ms", "p75_ms", "p90_ms", "p99_ms", "non2xx", "socket_errors",
    "srv_proc_cpu_pct", "srv_rss_kb", "srv_hwm_kb",
    "srv_core_busy_pct", "srv_core_steal_pct", "srv_core_softirq_pct",
    "cli_core_busy_pct", "cli_core_steal_pct", "cli_core_softirq_pct",
]
STARTUP_FIELDS = ["ts_utc", "rep", "mode", "state", "ready_ms"]


# --------------------------------------------------------------------------- helpers
def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def detect_host():
    """Primary local IPv4 address (UDP connect sends no packet)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    finally:
        s.close()


def port_open(host):
    try:
        socket.create_connection((host, PORT), timeout=0.5).close()
        return True
    except OSError:
        return False


def wait_ready(host, t0, timeout=30.0):
    """Poll GET /health until HTTP 200. Returns seconds elapsed since t0."""
    req = b"GET /health HTTP/1.1\r\nHost: bench\r\nConnection: close\r\n\r\n"
    while True:
        try:
            s = socket.create_connection((host, PORT), timeout=1.0)
            try:
                s.sendall(req)
                data = s.recv(64)
            finally:
                s.close()
            if data.startswith(b"HTTP/1.1 200"):
                return time.perf_counter() - t0
        except OSError:
            pass
        if time.perf_counter() - t0 > timeout:
            raise TimeoutError("server did not become ready within %.0fs" % timeout)
        time.sleep(0.001)


def wait_port_closed(host, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if not port_open(host):
            time.sleep(0.2)
            return
        time.sleep(0.05)
    raise RuntimeError("port %d still open after %.0fs" % (PORT, timeout))


def read_stat():
    out = {}
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("cpu"):
                parts = line.split()
                vals = [int(x) for x in parts[1:]]
                vals += [0] * (10 - len(vals))
                out[parts[0]] = vals
    return out


def cpu_delta(a, b, name):
    """(busy%, steal%, softirq%) for one cpu line between two /proc/stat snapshots.
    Fields: user nice system idle iowait irq softirq steal guest guest_nice."""
    d = [y - x for x, y in zip(a[name], b[name])]
    total = sum(d[:8]) or 1
    busy = d[0] + d[1] + d[2] + d[5] + d[6]
    return 100.0 * busy / total, 100.0 * d[7] / total, 100.0 * d[6] / total


def proc_cpu_seconds(pid):
    with open("/proc/%d/stat" % pid) as f:
        rest = f.read().rsplit(")", 1)[1].split()
    return (int(rest[11]) + int(rest[12])) / CLK_TCK  # utime + stime


def proc_mem_kb(pid):
    rss = hwm = None
    with open("/proc/%d/status" % pid) as f:
        for line in f:
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1])
            elif line.startswith("VmHWM:"):
                hwm = int(line.split()[1])
    return rss, hwm


def sh(cmd):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return (r.stdout + r.stderr).strip()


# --------------------------------------------------------------------------- server
class Server:
    """Starts/stops the API in one of the three modes."""

    def __init__(self, mode, cpu):
        self.mode, self.cpu, self.proc = mode, cpu, None

    def start(self):
        if self.mode == "native":
            cmd = [str(BIN), "-addr", ":%d" % PORT, "-db", str(DATA_DIR / "items.db")]
            if self.cpu is not None:
                cmd = ["taskset", "-c", str(self.cpu)] + cmd  # taskset execs: same PID
            self.proc = subprocess.Popen(cmd, stdout=DEVNULL, stderr=DEVNULL)
        else:
            cmd = ["docker", "run", "-d", "--name", CONTAINER]
            if self.cpu is not None:
                cmd += ["--cpuset-cpus", str(self.cpu)]
            cmd += ["-v", "%s:/data:ro" % DATA_DIR]
            if self.mode == "docker-bridge":
                cmd += ["-p", "%d:%d" % (PORT, PORT)]
            else:
                cmd += ["--network", "host"]
            cmd.append(IMAGE)
            subprocess.run(cmd, check=True, stdout=DEVNULL)

    def pid(self):
        if self.mode == "native":
            return self.proc.pid
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Pid}}", CONTAINER],
            capture_output=True, text=True, check=True).stdout
        return int(out.strip())

    def stop(self, host):
        if self.mode == "native":
            if self.proc is not None and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
        else:
            subprocess.run(["docker", "rm", "-f", CONTAINER], stdout=DEVNULL, stderr=DEVNULL)
        wait_port_closed(host)


# --------------------------------------------------------------------------- wrk
UNIT_MS = {"us": 1e-3, "ms": 1.0, "s": 1e3, "m": 6e4}


def run_wrk(cfg, endpoint, keepalive, duration):
    cmd = ["wrk", "-t%d" % cfg.threads, "-c%d" % cfg.connections, "-d%ds" % duration, "--latency"]
    if not keepalive:
        cmd += ["-H", "Connection: close"]
    cmd.append("http://%s:%d%s" % (cfg.host, PORT, endpoint))
    if cfg.client_cpu is not None:
        cmd = ["taskset", "-c", str(cfg.client_cpu)] + cmd
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def parse_wrk(text):
    d = {}
    for pct in (50, 75, 90, 99):
        m = re.search(r"^\s+%d%%\s+([\d.]+)(us|ms|s|m)\s*$" % pct, text, re.M)
        d["p%d_ms" % pct] = float(m.group(1)) * UNIT_MS[m.group(2)] if m else None
    m = re.search(r"^Requests/sec:\s+([\d.]+)", text, re.M)
    if not m:
        raise RuntimeError("could not parse wrk output:\n" + text)
    d["rps"] = float(m.group(1))
    m = re.search(r"(\d+) requests in", text)
    d["requests"] = int(m.group(1)) if m else None
    m = re.search(r"Non-2xx or 3xx responses:\s+(\d+)", text)
    d["non2xx"] = int(m.group(1)) if m else 0
    m = re.search(r"Socket errors: connect (\d+), read (\d+), write (\d+), timeout (\d+)", text)
    d["socket_errors"] = sum(int(x) for x in m.groups()) if m else 0
    return d


# --------------------------------------------------------------------------- experiments
def one_load_run(cfg, rep, mode, endpoint, keepalive, writer, fh):
    srv = Server(mode, cfg.server_cpu)
    srv_name = "cpu%d" % cfg.server_cpu if cfg.server_cpu is not None else "cpu"
    cli_name = "cpu%d" % cfg.client_cpu if cfg.client_cpu is not None else "cpu"
    try:
        t0 = time.perf_counter()
        srv.start()
        wait_ready(cfg.host, t0)
        pid = srv.pid()
        run_wrk(cfg, endpoint, keepalive, cfg.warmup)  # warm-up, discarded
        s0, c0, t = read_stat(), proc_cpu_seconds(pid), time.perf_counter()
        out = run_wrk(cfg, endpoint, keepalive, cfg.duration)
        elapsed = time.perf_counter() - t
        s1, c1 = read_stat(), proc_cpu_seconds(pid)
        rss, hwm = proc_mem_kb(pid)
    finally:
        srv.stop(cfg.host)

    r = parse_wrk(out)
    sb, ss, sq = cpu_delta(s0, s1, srv_name)
    cb, cs, cq = cpu_delta(s0, s1, cli_name)
    row = {
        "ts_utc": now_utc(), "rep": rep, "mode": mode, "endpoint": endpoint,
        "conn": "keepalive" if keepalive else "close",
        "connections": cfg.connections, "threads": cfg.threads, "duration_s": cfg.duration,
        "rps": r["rps"], "requests": r["requests"],
        "p50_ms": r["p50_ms"], "p75_ms": r["p75_ms"], "p90_ms": r["p90_ms"], "p99_ms": r["p99_ms"],
        "non2xx": r["non2xx"], "socket_errors": r["socket_errors"],
        "srv_proc_cpu_pct": round(100.0 * (c1 - c0) / elapsed, 2),
        "srv_rss_kb": rss, "srv_hwm_kb": hwm,
        "srv_core_busy_pct": round(sb, 2), "srv_core_steal_pct": round(ss, 2),
        "srv_core_softirq_pct": round(sq, 2),
        "cli_core_busy_pct": round(cb, 2), "cli_core_steal_pct": round(cs, 2),
        "cli_core_softirq_pct": round(cq, 2),
    }
    writer.writerow(row)
    fh.flush()
    return row


def open_csv(path, fields, append):
    exists = path.exists()
    if exists and not append:
        sys.exit("%s already exists. Move it aside or pass --append." % path)
    fh = open(path, "a", newline="")
    w = csv.DictWriter(fh, fieldnames=fields)
    if not exists:
        w.writeheader()
    return fh, w


def cmd_load(cfg, a):
    conds = [(m, ep, ka) for m in MODES for ep in ENDPOINTS for ka in (True, False)]
    per_run = a.duration + a.warmup + 3
    total = a.reps * len(conds)
    print("Load experiment: %d conditions x %d reps = %d runs, ~%.0f min"
          % (len(conds), a.reps, total, total * per_run / 60))
    rng = random.Random(a.seed)
    fh, w = open_csv(RESULTS / "load.csv", LOAD_FIELDS, a.append)
    done, start = 0, time.time()
    try:
        for rep in range(1, a.reps + 1):
            order = conds[:]
            rng.shuffle(order)  # interleave conditions to spread drift/noisy-neighbour effects
            for mode, ep, ka in order:
                row = one_load_run(cfg, rep, mode, ep, ka, w, fh)
                done += 1
                eta = (time.time() - start) / done * (total - done) / 60
                print("[%3d/%d] rep %2d %-13s %-7s %-9s %9.1f req/s  p99 %7.2f ms  err=%d  (ETA %.0f min)"
                      % (done, total, rep, mode, ep, row["conn"], row["rps"], row["p99_ms"] or -1,
                         row["non2xx"] + row["socket_errors"], eta))
                time.sleep(1)
    finally:
        fh.close()


def startup_once(cfg, mode, cold):
    srv = Server(mode, cfg.server_cpu)
    if cold:
        os.sync()
        with open("/proc/sys/vm/drop_caches", "w") as f:
            f.write("3\n")
        time.sleep(0.5)
    try:
        t0 = time.perf_counter()  # clock starts right before the start command is issued
        srv.start()
        ready = wait_ready(cfg.host, t0)
    finally:
        srv.stop(cfg.host)
    return ready * 1000.0


def cmd_startup(cfg, a):
    conds = [(m, s) for m in MODES for s in ("cold", "warm")]
    total = a.reps * len(conds)
    print("Startup experiment: %d conditions x %d reps = %d runs" % (len(conds), a.reps, total))
    rng = random.Random(a.seed)
    fh, w = open_csv(RESULTS / "startup.csv", STARTUP_FIELDS, a.append)
    done = 0
    try:
        for rep in range(1, a.reps + 1):
            order = conds[:]
            rng.shuffle(order)
            for mode, state in order:
                if state == "warm":
                    startup_once(cfg, mode, cold=False)  # unmeasured prime: page cache now holds this mode's files
                ms = startup_once(cfg, mode, cold=(state == "cold"))
                w.writerow({"ts_utc": now_utc(), "rep": rep, "mode": mode, "state": state,
                            "ready_ms": round(ms, 3)})
                fh.flush()
                done += 1
                print("[%3d/%d] rep %2d %-13s %-4s %8.1f ms" % (done, total, rep, mode, state, ms))
                time.sleep(0.5)
    finally:
        fh.close()


ENV_CMDS = [
    ("date -u", "date -u"),
    ("uname -a", "uname -a"),
    ("os-release", "lsb_release -ds"),
    ("lscpu", "lscpu"),
    ("nproc", "nproc"),
    ("memory", "free -m"),
    ("virtualization", "systemd-detect-virt"),
    ("clocksource", "cat /sys/devices/system/clocksource/clocksource0/current_clocksource"),
    ("docker version", "docker version"),
    ("docker info (selected)", "docker info --format 'storage driver: {{.Driver}} | cgroup: {{.CgroupVersion}} | runtime: {{.DefaultRuntime}}'"),
    ("docker daemon.json", "cat /etc/docker/daemon.json 2>/dev/null || echo 'none (defaults)'"),
    ("go version", "PATH=$PATH:/snap/bin go version"),
    ("wrk version", "wrk --version"),
    ("python", "python3 --version"),
    ("sysctl", "sysctl net.ipv4.ip_local_port_range net.ipv4.tcp_tw_reuse net.ipv4.ip_forward net.core.somaxconn"),
    ("addresses", "ip -4 addr"),
    ("binary sha256", "sha256sum %s" % BIN),
    ("image id", "docker image inspect %s --format '{{.Id}}'" % IMAGE),
    ("docker nat rules", "iptables -t nat -S 2>/dev/null | head -n 40"),
    ("load average", "cat /proc/loadavg"),
    ("top cpu processes", "ps aux --sort=-%cpu | head -n 15"),
]


def cmd_env(cfg, a=None):
    RESULTS.mkdir(exist_ok=True)
    lines = ["# target host: %s | server cpu: %s | client cpu: %s" % (cfg.host, cfg.server_cpu, cfg.client_cpu)]
    for title, cmd in ENV_CMDS:
        lines.append("\n## %s\n$ %s\n%s" % (title, cmd, sh(cmd)))
    (RESULTS / "environment.txt").write_text("\n".join(lines) + "\n")
    print("wrote", RESULTS / "environment.txt")


# --------------------------------------------------------------------------- main
def preflight(cfg, need_wrk):
    if os.geteuid() != 0:
        sys.exit("Run as root (sudo).")
    if not BIN.exists() or not (DATA_DIR / "items.db").exists():
        sys.exit("Missing bin/api or data/items.db. Run scripts/build.sh first.")
    if subprocess.run(["docker", "image", "inspect", IMAGE], stdout=DEVNULL, stderr=DEVNULL).returncode != 0:
        sys.exit("Docker image %s not found. Run scripts/build.sh first." % IMAGE)
    if need_wrk and subprocess.run(["which", "wrk"], stdout=DEVNULL).returncode != 0:
        sys.exit("wrk not installed. Run scripts/setup.sh.")
    subprocess.run(["docker", "rm", "-f", CONTAINER], stdout=DEVNULL, stderr=DEVNULL)
    if port_open(cfg.host):
        sys.exit("Port %d is already in use on %s. Stop whatever is listening." % (PORT, cfg.host))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", help="IPv4 to benchmark against (default: auto-detected primary IP; NOT 127.0.0.1)")
    p.add_argument("--server-cpu", type=int, help="core for the server (default 0 if >=2 cores)")
    p.add_argument("--client-cpu", type=int, help="core for wrk (default 1 if >=2 cores)")
    p.add_argument("--no-pin", action="store_true", help="disable CPU pinning (use on 1-vCPU machines)")
    p.add_argument("--seed", type=int, default=42, help="seed for the randomized run order")
    p.add_argument("--append", action="store_true", help="append to existing CSV instead of refusing")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("env", help="record the environment to results/environment.txt")
    pl = sub.add_parser("load", help="throughput/latency/CPU experiment")
    pl.add_argument("--reps", type=int, default=10)
    pl.add_argument("--duration", type=int, default=30, help="measured seconds per run")
    pl.add_argument("--warmup", type=int, default=5, help="discarded warm-up seconds per run")
    pl.add_argument("--connections", type=int, default=64)
    pl.add_argument("--threads", type=int, default=1)
    ps = sub.add_parser("startup", help="startup-time experiment")
    ps.add_argument("--reps", type=int, default=30)

    a = p.parse_args()
    ncpu = os.cpu_count() or 1
    cfg = argparse.Namespace()
    cfg.host = a.host or detect_host()
    if a.no_pin or ncpu < 2:
        if not a.no_pin:
            print("WARNING: only 1 CPU visible; server and load generator share it (no pinning).")
        cfg.server_cpu = cfg.client_cpu = None
    else:
        cfg.server_cpu = 0 if a.server_cpu is None else a.server_cpu
        cfg.client_cpu = 1 if a.client_cpu is None else a.client_cpu
        if cfg.server_cpu == cfg.client_cpu:
            sys.exit("server and client CPU must differ")
    if cfg.host.startswith("127."):
        sys.exit("Use the machine's non-loopback IP: 127.0.0.1 bypasses Docker's iptables NAT path.")
    for attr in ("connections", "threads", "duration", "warmup"):
        setattr(cfg, attr, getattr(a, attr, None))

    RESULTS.mkdir(exist_ok=True)
    preflight(cfg, need_wrk=(a.cmd == "load"))
    print("host=%s server_cpu=%s client_cpu=%s" % (cfg.host, cfg.server_cpu, cfg.client_cpu))
    if a.cmd == "env":
        cmd_env(cfg)
        return
    if not (RESULTS / "environment.txt").exists():
        cmd_env(cfg)
    {"load": cmd_load, "startup": cmd_startup}[a.cmd](cfg, a)


if __name__ == "__main__":
    main()
