#!/usr/bin/env python3
"""Orange Pi 4 Pro - animated OLED dashboard (v3, 2026-12-14).

SSD1306 128x64 two-colour panel:  rows 0-15 yellow band, rows 16-63 blue area.
    python3 oled_dashboard.py          run the dashboard
    python3 oled_dashboard.py --test   hardware test (all pixels, then text)

v3: 16 services on two pages (Nextcloud, Vaultwarden, SearXNG, dashboard, Scrutiny, Immich ML),
    CLOUD page (public link, Nextcloud, NVMe health from Scrutiny, last backup),
    NPU page (animated neural net + NPU photo tagger stats).

Optional AdGuard stats: create /etc/oled-dashboard.env (chmod 600) with
    ADGUARD_USER=...   ADGUARD_PASS=...   [ADGUARD_URL=http://127.0.0.1:8080]
"""
import base64
import glob
import json
import math
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from collections import deque
from datetime import datetime, timezone

import psutil
from PIL import Image, ImageChops, ImageDraw, ImageFont

# ================================================================= settings
I2C_PORT, OLED_ADDR = 1, 0x3C            # OLED on /dev/i2c-1
RTC_BUS, RTC_ADDR = 0, 0x68              # DS3231 on /dev/i2c-0
PAGE_SECONDS, TRANSITION = 5.0, 0.55
FPS_IDLE, FPS_ANIM = 6, 16
# name, kind ("port" = TCP port on this machine, "unit" = systemd service, "ctr" = docker container), target
SERVICES = [("SMB", "port", 445), ("Nextcloud", "port", 8085), ("Immich", "port", 2283),
            ("Jellyfin", "port", 8096), ("OMV", "port", 80), ("Vault", "port", 8086),
            ("Search", "port", 8087), ("AdGuard", "port", 8080), ("Kuma", "port", 3001),
            ("Joplin", "port", 8085),
            ("Tailscale", "unit", "tailscaled"), ("SSH", "unit", "ssh"), ("TG bot", "unit", "opi-bot"),
            ("Dash", "port", 8088), ("Scrutiny", "port", 8089),
            ("Immich ML", "ctr", "immich_machine_learning")]
SVC_PER_PAGE = 10
# lab apps: own LAB page. Cowrie is checked by container, never by port (a probe would be logged as an attack)
LAB = [("Gitea", "port", 3000), ("Grafana", "port", 3002), ("Prometheus", "ctr", "prometheus"),
       ("Suricata", "ctr", "suricata"), ("Cowrie", "ctr", "cowrie")]
# security / design / study tools: own TOOLS page
TOOLS = [("CyberChef", "port", 8090), ("NetAlertX", "port", 20211), ("BentoPDF", "port", 8091),
         ("ConvertX", "port", 8092), ("Excalidraw", "port", 8093), ("linkding", "port", 8094)]
TEMP_WARN, NVME_TEMP_WARN, DISK_WARN, RAM_WARN = 75, 70, 90, 90
BACKUP_WARN_H = 36
SYSTEM_WARN_D = 8          # the eMMC system backup is weekly
IGNORE_IF = ("lo", "tailscale", "docker", "veth", "br-")
ENV_FILE = "/etc/oled-dashboard.env"
NV = "/srv/dev-disk-by-uuid-<nvme-uuid>"
EXPORT_MARK = NV + "/backup/export/LAST-EXPORT.txt"
SYSTEM_TAR = NV + "/backup/export/system.tar.zst"
NPU_DB = "/var/lib/npu-tagger/tags.db"
SCRUTINY = "http://127.0.0.1:8089/api/summary"

# ==================================================================== fonts
FONT_DIR = "/usr/share/fonts/truetype/dejavu/"


def font(name, size):
    try:
        return ImageFont.truetype(FONT_DIR + name, size)
    except Exception:
        try:
            return ImageFont.load_default(size)
        except TypeError:
            return ImageFont.load_default()


F9 = font("DejaVuSans.ttf", 9)
F10B = font("DejaVuSans-Bold.ttf", 10)
F14B = font("DejaVuSans-Bold.ttf", 14)
F24B = font("DejaVuSans-Bold.ttf", 24)


# ================================================================= animation
def clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def ease_out(p):
    return 1 - (1 - clamp(p)) ** 3


def ease_io(p):
    p = clamp(p)
    return 4 * p ** 3 if p < .5 else 1 - (-2 * p + 2) ** 3 / 2


def ease_back(p):
    p = clamp(p)
    return 1 + 2.70158 * (p - 1) ** 3 + 1.70158 * (p - 1) ** 2


# ============================================================ drawing helpers
_TXT_CACHE = {}


def _txt_entry(s, f):
    """Render a string once into a 1-bit mask (cached): PIL text drawing is the slow part."""
    key = (s, f)
    e = _TXT_CACHE.get(key)
    if e is None:
        if len(_TXT_CACHE) > 800:                # dynamic strings (numbers, clock) -> keep it bounded
            _TXT_CACHE.clear()
        w = f.getlength(s)
        try:
            l, t, r, b = f.getbbox(s, anchor="ls")
            m = Image.new("1", (max(r - l, 1), max(b - t, 1)), 0)
            ImageDraw.Draw(m).text((-l, -t), s, font=f, fill=1, anchor="ls")
            e = (w, m, l, t)
        except Exception:                        # bitmap fallback font etc. -> draw directly
            e = (w, None, 0, 0)
        _TXT_CACHE[key] = e
    return e


def txt(d, x, y, s, f=F9, a="l"):
    """Text with its baseline at y.  a = l / m / r (alignment around x). Returns width."""
    w, m, l, t = _txt_entry(s, f)
    x = x - w if a == "r" else x - w / 2 if a == "m" else x
    if m is not None:
        d.bitmap((round(x) + l, y + t), m, fill=1)
        return w
    try:
        d.text((round(x), y), s, font=f, fill=1, anchor="ls")
    except ValueError:                       # bitmap fallback font has no anchors
        d.text((round(x), y - 8), s, font=f, fill=1)
    return w


def meter(d, x, y, w, frac, label, value):
    """Label + value on one line, a dotted track with a solid rounded fill below."""
    txt(d, x, y + 7, label)
    txt(d, x + w, y + 7, value, F9, "r")
    for px in range(x, x + w + 1, 2):
        d.point((px, y + 11), fill=1)
    n = round(w * clamp(frac))
    if n > 0:
        d.rounded_rectangle((x, y + 10, x + max(n, 2), y + 12), radius=1, fill=1)


def ring(d, cx, cy, r, frac, width=3):
    for a in range(0, 360, 12):                                  # dotted track
        d.point((round(cx + (r - 1) * math.cos(math.radians(a))),
                 round(cy + (r - 1) * math.sin(math.radians(a)))), fill=1)
    if frac > 0.004:
        d.arc((cx - r, cy - r, cx + r, cy + r), -90, -90 + 360 * clamp(frac), fill=1, width=width)


def tick(d, x, y, p=1.0):
    if p > 0:
        e = min(p / .4, 1)
        d.line((x, y + 3, x + round(3 * e), y + 3 + round(3 * e)), fill=1)
    if p > .4:
        e = (p - .4) / .6
        d.line((x + 3, y + 6, x + 3 + round(5 * e), y + 6 - round(6 * e)), fill=1)


def cross(d, x, y):
    d.line((x, y, x + 6, y + 6), fill=1)
    d.line((x, y + 6, x + 6, y), fill=1)


def tri(d, x, y, up):
    d.polygon([(x, y + 4), (x + 4, y + 4), (x + 2, y)] if up
              else [(x, y), (x + 4, y), (x + 2, y + 4)], fill=1)


def warn(d, x, y, fill=False):
    """9x8 warning triangle with a '!' (x, y = top-left)."""
    d.polygon([(x, y + 7), (x + 8, y + 7), (x + 4, y)], outline=1, fill=1 if fill else None)
    ink = 0 if fill else 1
    d.line((x + 4, y + 2, x + 4, y + 4), fill=ink)
    d.point((x + 4, y + 6), fill=ink)


def wifi_icon(d, x, y, dbm):
    lit = 4 if dbm >= -55 else 3 if dbm >= -67 else 2 if dbm >= -75 else 1
    for k in range(4):
        d.rectangle((x + k * 4, y + 6 - k * 2, x + k * 4 + 2, y + 7),
                    outline=1, fill=1 if k < lit else None)


def dotted(d, x0, x1, y, step=2):
    for px in range(x0, x1 + 1, step):
        d.point((px, y), fill=1)


def dotted_line(d, a, b, step=3):
    n = max(1, int(math.hypot(b[0] - a[0], b[1] - a[1]) / step))
    for i in range(n + 1):
        d.point((round(a[0] + (b[0] - a[0]) * i / n), round(a[1] + (b[1] - a[1]) * i / n)), fill=1)


def rate_parts(bps):
    return (f"{bps / 1e6:.1f}", "MB/s") if bps >= 1e6 else (f"{bps / 1e3:.0f}", "KB/s")


def rate_short(bps):
    return f"{bps / 1e6:.1f}M" if bps >= 1e6 else f"{bps / 1e3:.0f}K"


def uptime_short():
    s = int(time.time() - psutil.boot_time())
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m"


def ago(sec):
    if sec is None:
        return "-"
    sec = max(0, int(sec))
    if sec < 3600:
        return f"{sec // 60}m ago"
    if sec < 86400:
        return f"{sec // 3600}h ago"
    return f"{sec // 86400}d ago"


def to_bytes(s):
    m = re.match(r"([\d.]+)\s*([A-Za-z]*)", s.strip())
    if not m:
        return 0
    unit = {"b": 1, "kb": 1e3, "kib": 1024, "mb": 1e6, "mib": 2 ** 20,
            "gb": 1e9, "gib": 2 ** 30}.get(m.group(2).lower(), 1)
    return float(m.group(1)) * unit


def mem_short(b):
    return f"{b / 2 ** 30:.1f}G" if b >= 2 ** 30 else f"{b / 2 ** 20:.0f}M"


# ============================================================ slow data thread
def run(*cmd, timeout=4):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def read(path):
    with open(path) as f:
        return f.read().strip()


def port_up(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def services():
    units = [t for _, k, t in SERVICES if k == "unit"]
    active = dict(zip(units, run("systemctl", "is-active", *units).split()))
    dk = DATA.get("docker")
    running = set(dk["names"]) if dk else None
    out = {}
    for n, k, t in SERVICES + LAB + TOOLS:
        if k == "port":
            out[n] = port_up(t)
        elif k == "unit":
            out[n] = active.get(t) == "active"
        else:
            out[n] = None if running is None else t in running
    return out


def failed_units():
    return [l.split()[0] for l in
            run("systemctl", "--failed", "--no-legend", "--plain").splitlines() if l.strip()]


def error_count():
    return len(run("journalctl", "-p", "err", "--since", "1 hour ago",
                   "-q", "--no-pager", timeout=8).splitlines())


def tailscale():
    st = json.loads(run("tailscale", "status", "--json"))
    peers = st.get("Peer") or {}
    ip = next((i for i in (st.get("Self", {}).get("TailscaleIPs") or []) if "." in i), None)
    return {"ip": ip if st.get("BackendState") == "Running" else None,
            "online": sum(1 for p in peers.values() if p.get("Online")), "total": len(peers)}


def lan_ip():
    for name, addrs in psutil.net_if_addrs().items():
        if name.startswith(("eth", "en", "wl")):
            for a in addrs:
                if a.family == socket.AF_INET:
                    return a.address
    return None


def wifi():
    for line in read("/proc/net/wireless").splitlines()[2:]:
        dbm = float(line.split()[3].rstrip("."))
        return int(dbm - 256 if dbm > 0 else dbm)
    return None


def ssid():
    return run("iwgetid", "-r").strip() or None


def smb_clients():
    n, seen = 0, False
    for line in run("smbstatus", "-b").splitlines():
        if line.startswith("---"):
            seen = True
        elif seen and line.split() and line.split()[0].isdigit():
            n += 1
    return n


def jellyfin_conns():
    return len(run("ss", "-Htn", "state", "established", "( sport = :8096 )").splitlines())


def nvme_temp():
    t = psutil.sensors_temperatures().get("nvme")
    return t[0].current if t else None


def rtc():
    from smbus2 import SMBus
    bcd = lambda v: (v >> 4) * 10 + (v & 15)
    with SMBus(RTC_BUS) as b:
        d = b.read_i2c_block_data(RTC_ADDR, 0, 19)
    t = datetime(2000 + bcd(d[6]), bcd(d[5] & 0x1F), bcd(d[4]), bcd(d[2] & 0x3F),
                 bcd(d[1]), bcd(d[0] & 0x7F), tzinfo=timezone.utc)
    return {"drift": (t - datetime.now(timezone.utc)).total_seconds()}


def internet():
    t0 = time.time()
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=2):
            return {"ms": (time.time() - t0) * 1000}
    except OSError:
        return {"ms": None}


def docker_mem(cid, total):
    """(used, limit) in bytes from the kernel's cgroup files. Same numbers as `docker stats`, almost no CPU."""
    d = f"/sys/fs/cgroup/system.slice/docker-{cid}.scope/"
    with open(d + "memory.current") as f:
        used = int(f.read())
    with open(d + "memory.stat") as f:
        cache = next((int(l.split()[1]) for l in f if l.startswith("inactive_file ")), 0)
    with open(d + "memory.max") as f:
        lim = f.read().strip()
    return max(0, used - cache), total if lim == "max" else int(lim)


def docker():
    if not shutil.which("docker"):
        return None
    full = [l.split("|", 2) for l in
            run("docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}}|{{.Names}}|{{.Status}}", timeout=8).splitlines()
            if l.count("|") >= 2]
    rows = [(n, s) for _, n, s in full]
    running = [n for n, s in rows if s.startswith("Up")]
    bad = [n for n, s in rows if "unhealthy" in s or s.startswith(("Restarting", "Dead"))
           or re.match(r"Exited \((?!0\))", s)]
    mem = []
    total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    for cid, name, status in full:
        if status.startswith("Up"):
            try:
                mem.append((name, *docker_mem(cid, total)))
            except (OSError, ValueError):
                pass                                     # stopped between the two reads
    mem.sort(key=lambda m: -m[1])
    return {"running": len(running), "total": len(set(running) | set(bad)), "names": running,
            "bad": bad, "mem": mem, "mem_total": sum(m[1] for m in mem)}


def firewall():
    out = run("ufw", "status")
    return None if not out else out.lower().startswith("status: active")


def ssh_mode():
    cfg = {}
    for l in run("sshd", "-T").splitlines():
        p = l.split()
        if len(p) >= 2:
            cfg[p[0]] = p[1]
    if not cfg:
        return None
    safe = cfg.get("passwordauthentication") == "no" and \
        cfg.get("permitrootlogin") in ("no", "prohibit-password", "without-password")
    return "KEY ONLY" if safe else "PASSWORD"


def ssh_failed():
    out = run("journalctl", "-u", "ssh", "-u", "sshd", "--since", "24 hours ago",
              "-q", "--no-pager", "-o", "cat", timeout=10)
    return sum(1 for l in out.splitlines()
               if re.search(r"Failed |Invalid user|authentication failure", l))


def adguard():
    env = {}
    for l in read(ENV_FILE).splitlines():
        k, _, v = l.partition("=")
        env[k.strip()] = v.strip()
    if not env.get("ADGUARD_USER"):
        return None
    cred = base64.b64encode(f"{env['ADGUARD_USER']}:{env.get('ADGUARD_PASS', '')}".encode())
    req = urllib.request.Request(env.get("ADGUARD_URL", "http://127.0.0.1:8080") + "/control/stats",
                                 headers={"Authorization": "Basic " + cred.decode()})
    with urllib.request.urlopen(req, timeout=3) as r:
        j = json.load(r)
    return {"q": j.get("num_dns_queries", 0), "b": j.get("num_blocked_filtering", 0)}


def funnel():
    out = run("tailscale", "funnel", "status", timeout=6)
    return None if not out.strip() else "Funnel on" in out


def nvme_health():
    with urllib.request.urlopen(SCRUTINY, timeout=3) as r:
        j = json.load(r)
    devs = list(((j.get("data") or {}).get("summary") or {}).values())
    if not devs:
        return None
    d = devs[0]
    return {"ok": (d.get("device") or {}).get("device_status", 0) == 0,
            "temp": (d.get("smart") or {}).get("temp")}


def backup_age():
    return time.time() - os.path.getmtime(EXPORT_MARK)


def system_age():
    return time.time() - os.path.getmtime(SYSTEM_TAR)


def npu():
    loaded = os.path.isdir("/sys/module/vipcore")
    res = {"loaded": loaded, "n": 0, "tags": 0, "top": None, "last": None}
    if not os.path.exists(NPU_DB):
        return res
    c = sqlite3.connect(f"file:{NPU_DB}?mode=ro", uri=True, timeout=2)
    try:
        n, last = c.execute("SELECT COUNT(*), MAX(scanned) FROM files").fetchone()
        top = c.execute("SELECT label, COUNT(*) FROM tags GROUP BY label "
                        "ORDER BY 2 DESC LIMIT 1").fetchone()
        tags = c.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
    finally:
        c.close()
    res.update(n=n or 0, tags=tags or 0, top=top, last=(time.time() - last) if last else None)
    return res


def lab_stats():
    """IDS alerts and honeypot sessions of the last 24 h, from the lab's own Prometheus exporter."""
    ip = run("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", "seclab-exporter").split()
    if not ip:
        return None
    with urllib.request.urlopen(f"http://{ip[0]}:9101/metrics", timeout=15) as r:
        text = r.read().decode()

    def total(metric):
        return sum(int(float(l.rsplit(" ", 1)[1])) for l in text.splitlines()
                   if l.startswith(metric + "{") and 'window="24h"' in l)
    return {"ids": total("seclab_ids_alerts"), "pot": total("seclab_honeypot_sessions")}


# key, refresh seconds, function, value if it fails  (docker before svc: svc uses container names)
TASKS = [("docker", 30, docker, None), ("svc", 5, services, None), ("failed", 15, failed_units, []),
         ("errs", 60, error_count, 0), ("ts", 15, tailscale, None),
         ("lan", 10, lan_ip, None), ("wifi", 10, wifi, None), ("ssid", 60, ssid, None),
         ("smb", 10, smb_clients, None), ("jf", 10, jellyfin_conns, None),
         ("nvt", 15, nvme_temp, None), ("rtc", 20, rtc, None), ("inet", 10, internet, None),
         ("fw", 60, firewall, None), ("sshmode", 120, ssh_mode, None),
         ("sshfail", 120, ssh_failed, None), ("adg", 60, adguard, None),
         ("funnel", 60, funnel, None), ("health", 300, nvme_health, None),
         ("bkp", 300, backup_age, None), ("sysbkp", 300, system_age, None), ("npu", 60, npu, None),
         ("lab", 300, lab_stats, None)]
DATA = {k: default for k, _, _, default in TASKS}
READY = threading.Event()


def run_tasks(due):
    for key, ttl, fn, default in TASKS:
        if time.time() >= due.get(key, 0):
            try:
                DATA[key] = fn()
            except Exception:
                DATA[key] = default
            due[key] = time.time() + ttl


def worker():
    due = {}
    while True:
        run_tasks(due)
        READY.set()
        time.sleep(1)


# ============================================================ fast data (1 Hz)
def cpu_temp():
    vals = []
    for p in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            vals.append(int(read(p)) / 1000)
        except Exception:
            pass
    vals = [v for v in vals if 0 < v < 120]
    return max(vals) if vals else 0.0


def cpu_mhz():
    best = 0
    for p in glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq"):
        try:
            best = max(best, int(read(p)) // 1000)
        except Exception:
            pass
    return best or None


def nvme_mount():
    for p in psutil.disk_partitions():
        if "nvme" in p.device:
            return p.mountpoint
    return None


def disk(path):
    if not path:
        return None
    try:
        u = psutil.disk_usage(path)
    except Exception:
        return None
    return u.used / u.total * 100, u.used, u.total


def net_counters():
    rx = tx = 0
    for n, c in psutil.net_io_counters(pernic=True).items():
        if not n.startswith(IGNORE_IF):
            rx, tx = rx + c.bytes_recv, tx + c.bytes_sent
    return rx, tx


def io_counters():
    r = w = 0
    for n, c in (psutil.disk_io_counters(perdisk=True) or {}).items():
        if re.fullmatch(r"nvme\d+n\d+", n):
            r, w = r + c.read_bytes, w + c.write_bytes
    return r, w


class Rate:
    """Turns a pair of byte counters into bytes/second between calls."""

    def __init__(self, fn):
        self.fn, self.t, self.v = fn, time.time(), fn()

    def __call__(self):
        now, v = time.time(), self.fn()
        dt = max(now - self.t, 0.1)
        out = tuple(max(0, (a - b) / dt) for a, b in zip(v, self.v))
        self.t, self.v = now, v
        return out


NET, IO = Rate(net_counters), Rate(io_counters)
HIST = deque(maxlen=90)            # (monotonic time, download bytes/s)


def collect():
    vm = psutil.virtual_memory()
    x = dict(DATA)
    x.update(cpu=psutil.cpu_percent(None), ram=vm.percent, ram_used=vm.used, ram_tot=vm.total,
             temp=cpu_temp(), mhz=cpu_mhz(), root=disk("/"), nvme=disk(nvme_mount()),
             net=NET(), io=IO(), ssh=len(psutil.users()))
    HIST.append((time.monotonic(), x["net"][0]))
    x["hist"] = list(HIST)
    return x


def find_issues(x):
    out = [f"{n} down" for n, ok in (x["svc"] or {}).items() if ok is False]
    if x["failed"]:
        out.append(f"{len(x['failed'])} failed units")
    dk = x["docker"]
    if dk and dk["bad"]:
        out.append(f"Container {dk['bad'][0][:11]}")
    if x["temp"] >= TEMP_WARN:
        out.append(f"CPU {x['temp']:.0f}C hot")
    if x["nvt"] and x["nvt"] >= NVME_TEMP_WARN:
        out.append(f"NVMe {x['nvt']:.0f}C hot")
    if x["ram"] >= RAM_WARN:
        out.append("RAM almost full")
    if x["nvme"] and x["nvme"][0] >= DISK_WARN:
        out.append("NVMe almost full")
    if x["root"] and x["root"][0] >= DISK_WARN:
        out.append("Root disk full")
    if x["fw"] is False:
        out.append("Firewall is OFF")
    if x["sshmode"] == "PASSWORD":
        out.append("SSH password login")
    if x["inet"] and x["inet"]["ms"] is None:
        out.append("No internet")
    if x["health"] and not x["health"]["ok"]:
        out.append("NVMe health FAIL")
    if x["bkp"] is not None and x["bkp"] > BACKUP_WARN_H * 3600:
        out.append("Backup is old")
    if x["sysbkp"] is not None and x["sysbkp"] > SYSTEM_WARN_D * 86400:
        out.append("System backup is old")
    if x["funnel"] is False:
        out.append("Public link OFF")
    return out


# ================================================================== pages
# A page is draw(c) -> paints a 128x48 content image (blue area).  c.tp = seconds since the
# page appeared, c.x = data, c.d = ImageDraw, c.sm() = smoothed value, c.grow() = enter ease.
class Ctx:
    def __init__(self, scene, img, x, tp, t):
        self.sc, self.img, self.x, self.tp, self.t = scene, img, x, tp, t
        self.d = ImageDraw.Draw(img)
        self.now = scene.now

    def grow(self, delay=0.0, dur=0.8):
        return ease_out((self.tp - delay) / dur)

    def sm(self, key, target, tau=0.35):
        return self.sc.smooth(key, target, tau)


def page_boot(c):
    d = c.d
    g = ease_back(c.tp / 0.6)
    txt(d, 64, 27 + round((1 - g) * 26), "4 PRO", F24B, "m")
    prog = clamp(c.tp / 2.2) * (1.0 if c.sc.ready else 0.85)
    dotted(d, 14, 114, 35)
    if prog > 0:
        d.rounded_rectangle((14, 34, 14 + round(100 * prog), 36), radius=1, fill=1)
    txt(d, 64, 45, "starting" + "." * (int(c.tp * 3) % 4), F9, "m")


def page_home(c):
    d, x, now = c.d, c.x, c.now
    hh, mm = now.strftime("%H"), now.strftime("%M")
    wh = d.textlength(hh, font=F24B)
    wc = d.textlength(":", font=F24B)
    txt(d, 4, 25, hh, F24B)
    if now.microsecond < 650000:
        txt(d, 6 + wh, 25, ":", F24B)
    txt(d, 8 + wh + wc, 25, mm, F24B)
    txt(d, 124, 13, now.strftime("%a").upper(), F10B, "r")
    txt(d, 124, 24, now.strftime("%d %b").upper(), F9, "r")
    sec = (now.second + now.microsecond / 1e6) / 60
    dotted(d, 4, 124, 31)
    n = round(120 * sec)
    d.line((4, 31, 4 + n, 31), fill=1)
    d.rectangle((3 + n, 30, 5 + n, 32), fill=1)
    iss = c.sc.issues
    if not iss:
        r = 3 if (c.t % 1.6) < 0.25 else 2
        d.ellipse((6 - r, 39 - r, 6 + r, 39 + r), fill=1)
        txt(d, 14, 43, "ALL OK", F9)
    else:
        if int(c.t * 2) % 2 == 0:
            warn(d, 3, 35)
        txt(d, 16, 43, f"{len(iss)} issue{'s' if len(iss) > 1 else ''}", F9)
    r = x["rtc"]
    if r and abs(r["drift"]) < 5:
        w = txt(d, 124, 43, "RTC", F9, "r")
        tick(d, round(124 - w - 12), 36, c.grow(0.4, 0.5))
    elif r:
        txt(d, 124, 43, f"RTC {r['drift']:+.0f}s", F9, "r")


def page_system(c):
    d, x = c.d, c.x
    g = c.grow()
    cpu = c.sm("cpu", x["cpu"])
    ring(d, 21, 19, 15, cpu / 100 * g)
    txt(d, 21, 24, str(round(cpu * g)), F10B, "m")
    txt(d, 21, 43, "CPU", F9, "m")
    ram = c.sm("ram", x["ram"] / 100)
    meter(d, 46, 2, 78, ram * g, "RAM", f"{x['ram_used'] / 1e9:.1f}/{x['ram_tot'] / 1e9:.1f}G")
    tmp = c.sm("temp", clamp((x["temp"] - 30) / 55))
    meter(d, 46, 17, 78, tmp * g, "TEMP", f"{x['temp']:.0f}°C")
    txt(d, 46, 43, uptime_short(), F9)
    txt(d, 124, 43, f"{x['errs']} err/h", F9, "r")


def page_storage(c):
    d, x = c.d, c.x
    g = c.grow()
    for i, (label, key) in enumerate((("NVMe", "nvme"), ("ROOT", "root"))):
        v = x[key]
        if v:
            pct, used, tot = v
            meter(d, 4, 2 + i * 15, 120, c.sm(key, pct / 100) * g, label,
                  f"{used / 1e9:.0f} / {tot / 1e9:.0f}G")
        else:
            meter(d, 4, 2 + i * 15, 120, 0, label, "n/a")
    r, w = x["io"]
    xx = 4 + txt(d, 4, 43, "IO") + 5
    tri(d, xx, 38, False)
    xx += 7 + txt(d, xx + 7, 43, rate_short(c.sm("ior", r, .6))) + 6
    tri(d, xx, 38, True)
    txt(d, xx + 7, 43, rate_short(c.sm("iow", w, .6)))
    if x["nvt"]:
        txt(d, 124, 43, f"{x['nvt']:.0f}°C", F9, "r")


def make_services_page(part, source=SERVICES):
    items = source[part * SVC_PER_PAGE:(part + 1) * SVC_PER_PAGE]

    def page(c):
        d = c.d
        svc = c.x["svc"]
        for i, (name, _, _) in enumerate(items):
            col, row = divmod(i, 5)
            cx, y = 4 + col * 62, (7, 16, 24, 33, 41)[row]
            age = c.tp - 0.07 * i
            if age < 0:
                continue
            up = None if svc is None else svc.get(name)
            r = 2.4 * ease_back(age / 0.3)
            cy = y - 3
            if up is None:
                d.point((cx + 2, cy), fill=1)
            elif up or int(c.t * 2) % 2:
                d.ellipse((cx + 2 - r, cy - r, cx + 2 + r, cy + r), fill=1)
            else:
                d.ellipse((cx + 2 - r, cy - r, cx + 2 + r, cy + r), outline=1)
            txt(d, cx + 9, y, name)

    def right(x):
        svc = x["svc"]
        if not svc:
            return None
        names = [n for n, _, _ in items]
        return f"{sum(1 for n in names if svc.get(n))}/{len(names)}"

    return page, right


page_tools, right_tools = make_services_page(0, TOOLS)


def page_network(c):
    d, x = c.d, c.x
    ms = (x["inet"] or {}).get("ms")
    lines = [("LAN", x["lan"] or "none"), ("TS", (x["ts"] or {}).get("ip") or "down")]
    if x["wifi"] is not None:
        lines.insert(0, ("WIFI", x["ssid"] or f"{x['wifi']} dBm"))
    k, frac = divmod(c.tp, 1.7)
    k, p = int(k), ease_io(frac / 0.3)
    sub = Image.new("1", (120, 12), 0)
    sd = ImageDraw.Draw(sub)
    for idx, off in ((k, round((1 - p) * 11)), (k - 1, -round(p * 11))):
        if idx < 0:
            continue
        lab, val = lines[idx % len(lines)]
        if lab == "WIFI":
            wifi_icon(sd, 0, 2 + off, x["wifi"])
            txt(sd, 18, 9 + off, val[:14])
        else:
            txt(sd, 0, 9 + off, lab)
            txt(sd, 22 if lab == "TS" else 24, 9 + off, val)
        if lab == lines[0][0] and x["inet"] is not None:      # internet latency on the first line
            if ms is not None:
                txt(sd, 119, 9 + off, f"{ms:.0f}ms", F9, "r")
            elif int(c.t * 2) % 2 == 0:
                txt(sd, 119, 9 + off, "OFFLINE", F9, "r")
    c.img.paste(sub, (4, 0))
    for i, (key, up) in enumerate((("down", False), ("up", True))):
        bx = 4 + i * 64
        val = c.sm("n" + key, x["net"][i], .6)
        tri(d, bx, 17, up)
        num, unit = rate_parts(val)
        w = txt(d, bx + 8, 28, num, F14B)
        txt(d, bx + 10 + w, 28, unit, F9)
    peak = c.sm("peak", max([v for _, v in x["hist"]] + [60e3]), 1.0)
    for ts, v in x["hist"]:
        age = c.t - ts
        if 0 <= age < 60:
            px = 124 - int(age * 2)
            h = max(1, round(clamp(v / peak) * 9))
            d.line((px - 1, 42, px - 1, 42 - h + 1), fill=1)
            d.line((px, 42, px, 42 - h + 1), fill=1)


def check_rows(c, rows):
    """Rows of (label, value or None, good) with animated ticks/crosses (security-style)."""
    d = c.d
    for i, (label, val, good) in enumerate(rows):
        y = 9 + i * 11
        p = ease_out((c.tp - 0.15 * i) / 0.4)
        if val is None:
            d.point((7, y - 3), fill=1)
        elif good:
            tick(d, 4, y - 7, p)
        elif int(c.t * 2) % 2 == 0:
            cross(d, 4, y - 7)
        txt(d, 17, y, label)
        txt(d, 124, y, val or "-", F9, "r")


def page_cloud(c):
    x = c.x
    svc = x["svc"] or {}
    nc, h, b, fn = svc.get("Nextcloud"), x["health"], x["bkp"], x["funnel"]
    w = x["sysbkp"]
    hv = None
    if h:
        hv = ("OK" if h["ok"] else "FAIL") + (f" {h['temp']:.0f}°C" if h.get("temp") else "")
    check_rows(c, [
        ("PUBLIC LINK", None if fn is None else ("ON" if fn else "OFF"), bool(fn)),
        ("NEXTCLOUD", None if nc is None else ("UP" if nc else "DOWN"), bool(nc)),
        ("NVMe HEALTH", hv, bool(h and h["ok"])),
        ("BACKUP", None if b is None else f"{ago(b)[:-4]} SYS {ago(w)[:-4] if w is not None else '-'}",
         b is not None and b < BACKUP_WARN_H * 3600 and w is not None and w < SYSTEM_WARN_D * 86400),
    ])


NN_LAYERS = [(6, (10, 24, 38)), (21, (5, 17, 29, 41)), (36, (10, 24, 38)), (49, (17, 31))]
NN_NODES = [(x, y) for x, ys in NN_LAYERS for y in ys]
NN_EDGES = []
_start = 0
for _li in range(len(NN_LAYERS) - 1):
    _a, _b = len(NN_LAYERS[_li][1]), len(NN_LAYERS[_li + 1][1])
    for _i in range(_a):
        for _j in range(_b):
            NN_EDGES.append((_start + _i, _start + _a + _j))
    _start += _a


def page_npu(c):
    d, x = c.d, c.x
    n = x["npu"] or {"loaded": False, "n": 0, "tags": 0, "top": None, "last": None}
    g = c.grow(0, 0.6)
    for a, b in NN_EDGES:                                       # faint wiring
        dotted_line(d, NN_NODES[a], NN_NODES[b], 4)
    lit = set()
    if n["loaded"]:
        for k in range(3):                                      # three signals racing through
            ph = (c.t * 1.3 + k / 3) % 1.0
            seg = int(c.t * 1.3 + k / 3)
            e = NN_EDGES[(seg * 7 + k * 11) % len(NN_EDGES)]
            (ax, ay), (bx, by) = NN_NODES[e[0]], NN_NODES[e[1]]
            px, py = ax + (bx - ax) * ph, ay + (by - ay) * ph
            d.ellipse((px - 1.5, py - 1.5, px + 1.5, py + 1.5), fill=1)
            if ph > 0.8:
                lit.add(e[1])
    for i, (nx, ny) in enumerate(NN_NODES):
        r = 2.6 * ease_back((c.tp - i * 0.03) / 0.35)
        if r <= 0:
            continue
        d.ellipse((nx - r, ny - r, nx + r, ny + r), fill=1 if i in lit else 0, outline=1)
    x0 = 58
    txt(d, x0, 9, "IMG")
    txt(d, 124, 9, f"{round(n['n'] * g):,}", F10B, "r")
    txt(d, x0, 20, "TOP")
    top = n["top"]
    txt(d, 124, 20, (top[0][:10] if top else "-"), F9, "r")
    txt(d, x0, 31, "OBJ")
    txt(d, 124, 31, f"{round(n['tags'] * g):,}", F9, "r")
    if not n["loaded"]:
        if int(c.t * 2) % 2 == 0:
            txt(d, x0, 42, "NPU OFF")
    else:
        txt(d, x0, 42, "SCAN")
        txt(d, 124, 42, ago(n["last"]) if n["last"] is not None else "waiting", F9, "r")


def page_activity(c):
    d, x = c.d, c.x
    ts = x["ts"] or {}
    tiles = [("SMB", x["smb"]), ("STREAMS", x["jf"]), ("SSH", x["ssh"]),
             ("PEERS", ts.get("online") if ts else None)]
    dotted(d, 4, 124, 22)
    for yy in range(2, 44, 2):
        d.point((64, yy), fill=1)
    for i, (label, val) in enumerate(tiles):
        bx, by = 4 + (i % 2) * 64, 7 + (i // 2) * 24
        txt(d, bx, by, label)
        if val is None:
            s = "-"
        else:
            s = str(round(val * c.grow(0.08 * i, 0.7)))
            if label == "PEERS":
                s += f"/{ts.get('total', 0)}"
        txt(d, bx, by + 12, s, F14B)


def page_security(c):
    x = c.x
    adg = x["adg"]
    check_rows(c, [
        ("FIREWALL", None if x["fw"] is None else ("ON" if x["fw"] else "OFF"), bool(x["fw"])),
        ("SSH LOGIN", x["sshmode"], x["sshmode"] == "KEY ONLY"),
        ("FAILED LOGIN", None if x["sshfail"] is None else f"{x['sshfail']} / 24h",
         x["sshfail"] == 0),
        ("AD BLOCK", None if not adg else
         f"{adg['b'] / 1000:.1f}k · {100 * adg['b'] / max(adg['q'], 1):.0f}%", True),
    ])


def page_apps(c):
    d = c.d
    dk = c.x["docker"]
    if not dk:
        txt(d, 64, 27, "Docker not found", F9, "m")
        return
    g = c.grow()
    meter(d, 4, 2, 120, dk["running"] / max(dk["total"], 1) * g, "CONTAINERS",
          f"{dk['running']}/{dk['total']} up")
    for i, (name, used, lim) in enumerate(dk["mem"][:2]):
        short = re.sub(r"-\d+$", "", name)
        parts = short.split("-")
        if len(parts) > 1 and parts[0] == parts[1]:
            short = "-".join(parts[1:])
        meter(d, 4, 17 + i * 14, 120, c.sm(f"c{i}", used / max(lim, 1)) * g,
              short[:12], f"{mem_short(used)}/{mem_short(lim)}")


def page_lab(c):
    d, svc = c.d, c.x["svc"]
    for i, (name, _, _) in enumerate(LAB):
        y, age = (7, 16, 24, 33, 41)[i], c.tp - 0.07 * i
        if age < 0:
            continue
        up = None if svc is None else svc.get(name)
        r, cy = 2.4 * ease_back(age / 0.3), y - 3
        if up is None:
            d.point((6, cy), fill=1)
        else:
            solid = up or int(c.t * 2) % 2
            d.ellipse((6 - r, cy - r, 6 + r, cy + r), fill=1 if solid else None, outline=1)
        txt(d, 13, y, name)
    for yy in range(2, 44, 2):
        d.point((74, yy), fill=1)
    lab, g = c.x["lab"], c.grow(0.2, 0.7)
    for i, (label, key) in enumerate((("ALERTS", "ids"), ("TRAPPED", "pot"))):
        txt(d, 79, 7 + i * 23, label)
        n = None if lab is None else round(lab[key] * g)
        txt(d, 79, 20 + i * 23, "-" if n is None else str(n) if n < 10000 else f"{n / 1000:.0f}k", F14B)


def right_lab(x):
    return None if not x["svc"] else f"{sum(1 for n, _, _ in LAB if x['svc'].get(n))}/{len(LAB)}"


def page_alert(c):
    d, iss = c.d, c.sc.issues
    if not iss:
        txt(d, 64, 28, "ALL CLEAR", F10B, "m")
        return
    shown = iss if len(iss) <= 3 else iss[:2] + [f"+{len(iss) - 2} more"]
    for i, s in enumerate(shown):
        g = ease_back((c.tp - 0.12 * i) / 0.45)
        y = 14 + i * 13 + round((1 - g) * 14)
        warn(d, 4, y - 7)
        txt(d, 18, y, s[:19], F9)


page_services, right_services = make_services_page(0)
page_services2, right_services2 = make_services_page(1)

# key: (band title, draw, band-right text function)
PAGES = {
    "boot": ("ORANGE PI", page_boot, None),
    "home": ("HOME", page_home, None),
    "system": ("SYSTEM", page_system, None),
    "storage": ("STORAGE", page_storage, None),
    "services": ("SERVICES", page_services, right_services),
    "services2": ("SERVICES", page_services2, right_services2),
    "network": ("NETWORK", page_network, None),
    "cloud": ("CLOUD", page_cloud, None),
    "npu": ("NPU AI", page_npu, None),
    "activity": ("ACTIVITY", page_activity, None),
    "security": ("SECURITY", page_security, None),
    "apps": ("DOCKER", page_apps, None),
    "lab": ("LAB 24H", page_lab, right_lab),
    "tools": ("TOOLS", page_tools, right_tools),
    "alert": ("ALERT", page_alert, None),
}
ROTATION = ["home", "system", "storage", "services", "services2", "network", "cloud", "npu",
            "activity", "security", "lab", "tools", "apps"]


# ================================================================== scene
class Scene:
    def __init__(self, t0):
        self.cur, self.cur_t0 = "boot", t0
        self.prev, self.prev_t0, self.trans_t0 = None, 0.0, None
        self.pos, self.prev_pos = 0, 0
        self.sm_state, self.last_t = {}, t0
        self.issues, self.issue_set = [], set()
        self.ready, self.now, self.dt = False, datetime.now(), 0.1

    # smoothing -------------------------------------------------------------
    def smooth(self, key, target, tau=0.35):
        v = self.sm_state.get(key, target)
        v += (target - v) * (1 - math.exp(-self.dt / tau))
        self.sm_state[key] = v
        return v

    # navigation ------------------------------------------------------------
    def sequence(self):
        if not self.issues:
            return ROTATION
        seq = []
        for i, k in enumerate(ROTATION):
            seq.append(k)
            if i % 2:
                seq.append("alert")
        return seq

    def goto(self, key, t):
        if key == self.cur:
            return
        self.prev, self.prev_t0, self.prev_pos = self.cur, self.cur_t0, self.pos
        self.cur, self.cur_t0, self.trans_t0 = key, t, t

    def animating(self, t):
        return (self.cur in ("boot", "npu") or self.trans_t0 is not None
                or t - self.cur_t0 < 1.2)

    def advance(self, t):
        if self.trans_t0 is not None and t - self.trans_t0 >= TRANSITION:
            self.trans_t0, self.prev = None, None
        if self.trans_t0 is not None:
            return
        tp = t - self.cur_t0
        if self.cur == "boot":
            if tp >= 2.2 and (self.ready or tp >= 9):
                self.goto("home", t)
            return
        new = set(self.issues) - self.issue_set
        self.issue_set = set(self.issues)
        if new and self.cur != "alert":
            self.goto("alert", t)                      # new problem -> show it right away
        elif self.cur == "alert" and not self.issues:
            self.pos = 0
            self.goto("home", t)
        elif tp - TRANSITION >= PAGE_SECONDS:
            seq = self.sequence()
            self.pos = (self.pos + 1) % len(seq)
            self.goto(seq[self.pos], t)

    # drawing ---------------------------------------------------------------
    def render_page(self, key, t, t0, x):
        title, draw, _ = PAGES[key]
        tp = t - t0
        strip = Image.new("1", (128, 16), 0)
        n = len(title) if key != "boot" else int(tp * 14) + 1
        txt(ImageDraw.Draw(strip), 14, 11, title[:n], F10B)
        img = Image.new("1", (128, 48), 0)
        c = Ctx(self, img, x, tp, t)
        try:
            draw(c)
        except Exception as e:                          # one bad page never blanks the screen
            traceback.print_exc()
            txt(c.d, 4, 12, "page error", F9)
            txt(c.d, 4, 22, str(e)[:24], F9)
        return strip, img

    def render(self, t, x):
        self.dt = clamp(t - self.last_t, 0.01, 0.5)
        self.last_t = t
        self.now = x.get("now") or datetime.now()
        self.ready = READY.is_set() if "now" not in x else True
        self.issues = find_issues(x)
        self.advance(t)

        shown = [(self.cur, 0, self.cur_t0)]
        p = 1.0
        if self.trans_t0 is not None:
            p = ease_io((t - self.trans_t0) / TRANSITION)
            shown = [(self.prev, -round(p * 128), self.prev_t0),
                     (self.cur, 128 - round(p * 128), self.cur_t0)]
        frame = Image.new("1", (128, 64), 0)
        band = Image.new("1", (128, 16), 0)
        for key, off, t0 in shown:
            strip, content = self.render_page(key, t, t0, x)
            band.paste(strip, (off, 0))
            frame.paste(content, (off, 16))

        bd = ImageDraw.Draw(band)
        bd.rectangle((0, 0, 12, 15), fill=0)               # masks: title slides inside a window
        bd.rectangle((84, 0, 127, 15), fill=0)
        alert_band = self.cur == "alert" and p > .5 and (t % 1.2) < 0.8
        ink = 1
        if alert_band:
            band = ImageChops.invert(band.convert("L")).convert("1", dither=Image.Dither.NONE)
            bd = ImageDraw.Draw(band)
            ink = 0
        # heartbeat dot
        cx, cy, ph = 6, 8, (t % 1.6) / 1.6
        if self.issues:
            if int(t * 3) % 2 == 0:
                bd.ellipse((cx - 2, cy - 2, cx + 2, cy + 2), fill=ink)
        else:
            bd.ellipse((cx - 2, cy - 2, cx + 2, cy + 2), fill=ink)
            if ph < .5:
                r = 2 + int(ph * 8)
                bd.ellipse((cx - r, cy - r, cx + r, cy + r), outline=ink)
        # right side: page info or clock
        target = self.cur if p > .5 else (self.prev or self.cur)
        right = PAGES[target][2](x) if PAGES[target][2] else None
        right = right or self.now.strftime("%H:%M")
        w = bd.textlength(right, font=F10B)
        try:
            bd.text((125 - w, 11), right, font=F10B, fill=ink, anchor="ls")
        except ValueError:
            bd.text((125 - w, 3), right, font=F10B, fill=ink)
        # page timer line
        frac = clamp((t - self.cur_t0 - TRANSITION) / PAGE_SECONDS) if self.cur != "boot" else 0
        dotted(bd, 0, 127, 15, 4)
        if frac > 0:
            bd.line((0, 15, round(127 * frac), 15), fill=ink)
        frame.paste(band, (0, 0))
        if self.cur != "boot":
            self.draw_pager(frame, p)
        return frame

    def draw_pager(self, frame, p):
        n = len(self.sequence())
        step = 6 if n <= 16 else 4
        d = ImageDraw.Draw(frame)
        x0 = (128 - n * step) // 2 + 2
        pos = self.prev_pos + (self.pos - self.prev_pos) * p if self.trans_t0 is not None else self.pos
        for i in range(n):
            d.rectangle((x0 + i * step, 61, x0 + i * step + 1, 62), fill=1)
        px = round(x0 + pos * step)
        d.rectangle((px - 3, 61, px + 4, 62), fill=1)


# ==================================================================== main
def fast_display(dev):
    """luma's display() loops over all 8192 pixels in Python (~9 ms/frame). Same bytes via PIL transpose."""
    if getattr(dev, "rotate", 0) != 0 or dev.size != (128, 64) or dev._pages != 8:
        return dev                                       # unusual setup: keep luma's own method
    cmd = (dev._const.COLUMNADDR, dev._colstart, dev._colend - 1,
           dev._const.PAGEADDR, 0x00, dev._pages - 1)
    flip, trans = Image.Transpose.FLIP_TOP_BOTTOM, Image.Transpose.TRANSPOSE

    def display(image):
        assert image.mode == dev.mode and image.size == dev.size
        dev.command(*cmd)
        raw = image.transpose(flip).transpose(trans).tobytes()   # 8 bytes per column, bottom page first
        buf = bytearray(1024)
        for pg in range(8):
            buf[pg * 128:(pg + 1) * 128] = raw[7 - pg::8]
        dev.data(list(buf))

    dev.display = display
    return dev


def connect():
    from luma.core.interface.serial import i2c
    from luma.oled.device import ssd1306
    return fast_display(ssd1306(i2c(port=I2C_PORT, address=OLED_ADDR)))


def selftest():
    """python3 oled_dashboard.py --test  ->  lights the whole panel, then shows text."""
    dev = connect()
    dev.contrast(255)
    img = Image.new("1", (128, 64), 1)
    dev.display(img)
    print("all pixels ON for 4 s ...", flush=True)
    time.sleep(4)
    img = Image.new("1", (128, 64), 0)
    d = ImageDraw.Draw(img)
    txt(d, 4, 12, "OLED TEST", F10B)
    txt(d, 4, 30, "yellow band above")
    txt(d, 4, 41, "blue area here")
    txt(d, 4, 55, "screen works")
    dev.display(img)
    print("text shown for 6 s", flush=True)
    time.sleep(6)
    dev.cleanup()


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    threading.Thread(target=worker, daemon=True).start()
    scene, dev, x, last_collect = Scene(time.monotonic()), None, None, 0.0
    next_t = time.monotonic()
    last_fb, last_disp = None, 0.0
    try:
        while True:
            try:
                if dev is None:
                    dev = connect()
                    print("oled dashboard: display connected", flush=True)
                t = time.monotonic()
                if x is None or t - last_collect >= 1.0:
                    x, last_collect = collect(), t
                img = scene.render(t, x)
                fb = img.tobytes()
                if fb != last_fb or t - last_disp >= 5.0:     # skip identical frames (I2C + luma cost)
                    dev.display(img)
                    last_fb, last_disp = fb, t
            except (SystemExit, KeyboardInterrupt):
                raise
            except Exception as e:                      # OLED glitch -> reconnect
                print("oled error:", e, flush=True)
                traceback.print_exc()
                dev, last_fb = None, None
                time.sleep(3)
                next_t = time.monotonic()
                continue
            next_t += 1.0 / (FPS_ANIM if scene.animating(t) else FPS_IDLE)
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_t = time.monotonic()
    finally:
        try:
            if dev:
                dev.cleanup()                            # screen off on stop / reboot
        except Exception:
            pass


if __name__ == "__main__":
    selftest() if "--test" in sys.argv else main()
