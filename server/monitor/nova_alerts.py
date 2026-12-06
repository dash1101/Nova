#!/usr/bin/env python3
"""
nova_alerts.py — Nova monitoring + alerts (part of the nova-server package).

Runs once a minute (nova-alerts.timer). Each run:
  1. reads NEW journal entries and Docker events since the last run (cursor-based)
     -> one-shot EVENTS: logins, failed logins, disk errors, USB/disk plug/unplug,
        OOM kills, failed services, crashed/unhealthy containers
  2. checks CURRENT STATE
     -> CONDITIONS that raise and later resolve: temps, CPU/RAM/swap, disk space,
        missing mounts, SMART health + counter increases, drives appearing/vanishing,
        services/containers down, public sites down, stale backups, reboot needed
  3. pushes changes to Discord (batched, retried if Discord is unreachable)
  4. writes /var/lib/nova-alerts/www/status.json for the Homepage dashboard

Two tiers on purpose: the PHONE only hears about changes (something broke, recovered,
or someone logged in); HOMEPAGE always shows the full current picture.

Other scripts send alerts with:   nova-alert <info|warning|critical> "<title>" ["<details>"]

Config: /etc/nova-alerts/config.json (root-only: holds the Discord webhook URL). Everything has a
sensible default for any Debian machine: mounts come from /etc/fstab, services from what's enabled.

Commands:  nova_alerts.py                  one check pass (the timer runs this every minute)
           nova_alerts.py dismiss <key>    hide an alert you've dealt with (drive:<serial> = removed on purpose)
           nova_alerts.py undismiss <key>  stop ignoring it (it's active again)
           nova_alerts.py forget-drive <serial|name>
           nova_alerts.py test             send a test alert
"""
import json, math, os, re, subprocess, sys, time, socket, glob
# (urllib is imported where it's used — a web check or a Discord post — not on every pass: a pass runs every 15 seconds,
#  and on a small server each import and each program started is time the processor could have slept)
from datetime import datetime, timezone

WINDOWS = os.name == "nt"            # the same monitor runs on Windows and macOS; its checks there are in winmon.py / macmon.py
MAC = sys.platform == "darwin"
if WINDOWS or MAC:
    _here = os.path.dirname(os.path.realpath(__file__))
    sys.path[:0] = [_here] + [d for d in (os.path.dirname(_here), os.path.join(os.path.dirname(_here), "api")) if os.path.exists(os.path.join(d, "plat.py"))]
    import plat
    _p = plat.p
else:
    _p = lambda path: path
if not WINDOWS: import fcntl

CONFIG_FILE = os.environ.get("NOVA_ALERTS_CONFIG", _p("/etc/nova-alerts/config.json"))
APP_NOTIFY_FILE = _p("/var/lib/nova-api/notify.json")   # notification choices made in the Nova app (allowlisted keys only)
APP_NOTIFY_KEYS = {"push_min_level": ("info", "warning", "critical"), "push_logins": bool, "push_usb": bool, "push_usb_drives": bool,
                   "discord_paused": bool, "cpu_temp_warn": tuple(range(50, 111)), "cpu_temp_crit": tuple(range(50, 111))}
_DIR = os.environ.get("NOVA_ALERTS_DIR", _p("/var/lib/nova-alerts"))      # (overridable for testing)
STATE_FILE  = f"{_DIR}/state.json"
STATUS_FILE = f"{_DIR}/www/status.json"
SPOOL_DIR   = f"{_DIR}/spool"
ARCHIVE     = f"{_DIR}/www/archive.jsonl"        # permanent history: archived + aged-out events, one JSON per line          # nova-alert drops messages here
PENDING_FILE = os.environ.get("NOVA_PENDING_FILE", _p("/var/lib/nova-api/pending.json"))   # written by nova-api (what waits for approval)
LOCK_FILE   = os.environ.get("NOVA_ALERTS_LOCK", _p("/run/nova/alerts.lock") if WINDOWS or MAC else "/run/nova-alerts.lock")

API_CONFIG  = _p("/etc/nova-api/config.json")
DOCTOR_FILE = f"{_DIR}/doctor.json"                # the check-up's last findings (run at most every 10 minutes)

def hub_info():
    """For hub apps (Orbit) and dashboards: whether Nova is set up and where it answers — ports and addresses, nothing secret."""
    try: c = json.load(open(API_CONFIG))
    except (OSError, ValueError): c = {}
    host = c.get("lan_host", "") or ""; tls = int(c.get("tls_port", 8495) or 8495); port = int(c.get("port", 8095) or 8095)
    urls = {"local": f"https://127.0.0.1:{tls}", "plain": f"http://127.0.0.1:{port}"}
    if host and host not in ("127.0.0.1", "0.0.0.0", "::"): urls["home"] = f"https://{host}:{tls}"
    if c.get("tailnet_host"): urls["tailnet"] = f"https://{c['tailnet_host']}:{tls}"
    return {"setup": {"done": bool(host)}, "ports": {"https": tls, "http": port}, "urls": urls}

def doctor_findings(max_age=600):
    """`nova doctor`'s findings ([{level ok|warn|stop, title, fix}]), refreshed at most every 10 minutes — for hub apps, which
    can't run it themselves without administrator rights. On failure the last findings stay."""
    try: d = json.load(open(DOCTOR_FILE))
    except (OSError, ValueError): d = {}
    try: changed = os.path.getmtime(API_CONFIG)                        # setup just ran (or ran again): look now, not in 10 minutes
    except OSError: changed = 0
    if time.time() - d.get("t", 0) < max_age and changed < d.get("t", 0): return d.get("checks", []), d.get("t", 0)
    try:
        here = os.path.dirname(os.path.realpath(__file__))           # the doctor lives next to the API: /usr/lib/nova-api (or the source tree)
        for d in (os.path.dirname(here), os.path.join(os.path.dirname(here), "api"), "/usr/lib/nova-api"):
            if os.path.exists(os.path.join(d, "guides.py")) and d not in sys.path: sys.path.append(d)
        import guides
        checks = [{"level": x.get("level", ""), "title": x.get("title", ""), "fix": x.get("fix", "")} for x in guides.doctor()]
        if WINDOWS: checks = [{**x, "fix": x["fix"].replace("sudo nova", "nova")} for x in checks]
        d = {"t": int(time.time()), "checks": checks}
        write_json_atomic(DOCTOR_FILE, d, 0o600)
    except Exception: pass
    return d.get("checks", []), d.get("t", 0)

def waiting_counts():
    """How many requests wait for approval right now: browsers (and other servers, or the app signing in from away) asking to
    pair, and actions a browser is holding for an admin's OK. Counts only, never the codes — a code is read off the browser
    that asked, so a notification can't get anyone approved by accident. (A watch is approved on its phone, so it isn't counted.)"""
    try: p = json.load(open(PENDING_FILE))
    except (OSError, ValueError): return {"browsers": 0, "actions": 0}
    t = time.time()
    return {"browsers": sum(1 for b in p.get("browsers", []) if b.get("expires", 0) > t and b.get("kind", "browser") != "wear"),
            "actions": sum(1 for a in p.get("approvals", []) if a.get("expires", 0) > t)}

def _lock(lf):
    """Take the one-pass-at-a-time lock without waiting (OSError when another pass holds it)."""
    if WINDOWS:
        import msvcrt
        msvcrt.locking(lf.fileno(), msvcrt.LK_NBLCK, 1)
    else: fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)

def _is_root():
    if WINDOWS:
        import winhost
        return winhost.is_admin()
    return os.geteuid() == 0
LEVELS = {"info": 0, "warning": 1, "critical": 2}
COLORS = {"info": 0x3B82F6, "warning": 0xF5A524, "critical": 0xE5484D, "resolved": 0x30A46C}
ICONS  = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨", "resolved": "✅"}
HOST = socket.gethostname()

DEFAULTS = {
    "discord_webhook": "",
    "discord_username": "Nova",
    "discord_mention_on_critical": "",       # e.g. "<@123456789012345678>"
    "push_min_level": "info",               # lowest level that reaches the phone
    "push_logins": True,
    "push_usb": True,
    "push_usb_drives": True,                 # USB drives in the drive inventory (off: boards like a Pico that show up as one)
    "critical_reminder_hours": 12,
    "thresholds": {
        "cpu_temp_warn": 85, "cpu_temp_crit": 95,
        "nvme_temp_warn": 70, "nvme_temp_crit": 80,
        "sata_temp_warn": 55, "sata_temp_crit": 65,
        "load_per_core_warn": 1.5,           # 15-min load average / cores
        "mem_available_warn_pct": 8,
        "swap_used_warn_pct": 85,
        "disk_warn_pct": 90, "disk_crit_pct": 97,
        "backup_stale_hours": 36,
    },
    # "auto": every real filesystem in /etc/fstab must be mounted, and gets a space check — except
    # the branches of a mergerfs pool (filled to 100% by design; the pool's free space is what
    # matters). A list of mount points overrides it.
    "disk_space_mounts": "auto",
    "required_mounts": "auto",
    # "auto": whichever of these are enabled on this machine.
    "required_services": "auto",
    "auto_services": ["ssh", "docker", "cloudflared", "tailscaled", "fail2ban", "cron", "nova-api"],
    "public_urls": [],                       # websites to check every 5 minutes
    "mount_names": {},                       # "/mnt/media": "Media" — names shown in the app
    "db_dumps": [],                          # [{"name": "Photo database", "glob": "/srv/x/*.sql.gz", "metric": "x_db_backup"}]
    "backup_mount": "",                      # where nova-backup writes (only if you use it)
    "maintenance_unit": "",                  # a unit that restarts containers on purpose (alerts are quiet while it runs)
    "known_login_identities": [],            # informational only; every login is reported
    "retired_drives": [],                    # serials removed on purpose: never reported missing
}

# ── helpers ───────────────────────────────────────────────────────────────────
def now():   return time.time()
def iso(t=None): return datetime.fromtimestamp(t or now(), timezone.utc).isoformat(timespec="seconds")
def local_hm(t=None): return datetime.fromtimestamp(t or now()).strftime("%b %d %H:%M")

def sh(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except Exception as e:
        return 1, ""

DOCKER_SOCK = os.environ.get("NOVA_DOCKER_SOCK", "/var/run/docker.sock")

def docker_get(path, timeout=20):
    """Ask Docker over its own socket instead of starting the `docker` program: three of those a pass were most of what a
    pass cost, and on a small server each start costs far more than the question. → the answer's bytes, or None when
    Docker isn't there or doesn't answer this way (the caller then starts the program, as before)."""
    if not hasattr(socket, "AF_UNIX"): return None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(timeout)
        try:
            s.connect(DOCKER_SOCK)
            s.sendall(f"GET {path} HTTP/1.0\r\nHost: docker\r\n\r\n".encode())      # (1.0: one answer, not chunked, then it hangs up)
            buf = b""
            while True:
                b = s.recv(65536)
                if not b: break
                buf += b
                if len(buf) > 64 << 20: return None
        finally: s.close()
    except OSError: return None
    head, _, body = buf.partition(b"\r\n\r\n")
    if head.split(b" ", 2)[1:2] != [b"200"] or b"transfer-encoding: chunked" in head.lower(): return None
    return body

def docker_inspect_all():
    """Every container, as `docker inspect` describes it."""
    raw = docker_get("/containers/json?all=1")
    if raw is not None:
        try:
            out = []
            for c in json.loads(raw):
                one = docker_get(f"/containers/{c['Id']}/json")
                if one is None: raise ValueError("gone meanwhile")
                out.append(json.loads(one))
            return out
        except (ValueError, KeyError, TypeError): pass
    rc, ids = sh(["docker", "ps", "-aq"])
    rc, out = sh(["docker", "inspect"] + ids.split()) if ids.strip() else (0, "[]")
    try: return json.loads(out)
    except Exception: return []

def docker_events(since, until):
    """What happened to containers between two moments: one JSON line each (as `docker events --format '{{json .}}'`)."""
    raw = docker_get(f"/events?since={since}&until={until}&filters=%7B%22type%22%3A%5B%22container%22%5D%7D", timeout=30)
    if raw is not None: return raw.decode("utf-8", "replace").splitlines()
    return sh(["docker", "events", "--since", str(since), "--until", str(until), "--filter", "type=container", "--format", "{{json .}}"], timeout=30)[1].splitlines()

def load_json(path, default):
    try:
        with open(path) as f: return json.load(f)
    except Exception: return default

def write_json_atomic(path, data, mode=0o644):
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as f: f.write(json.dumps(data, default=str))      # (compact, in one go: ten times quicker than indented)
    os.chmod(tmp, mode); os.replace(tmp, path)

def archive_append(events, archived=False):
    """Keep events forever (well — the newest 50 000): ones archived from the Inbox and ones that age
    out of its 200-entry window. Any device can read them (Inbox → Archive)."""
    if not events: return
    try:
        os.makedirs(os.path.dirname(ARCHIVE), exist_ok=True)
        with open(ARCHIVE, "a") as f:
            for e in events:
                f.write(json.dumps({"t": e["t"], "time": e.get("time", ""), "level": e.get("level"), "title": e.get("title", ""),
                                    "detail": e.get("detail", ""), "category": e.get("category", ""), **({"archived": True} if archived else {})}) + "\n")
        os.chmod(ARCHIVE, 0o644)
        if os.path.getsize(ARCHIVE) > 25_000_000:                  # trim the oldest
            lines = open(ARCHIVE).readlines()[-50_000:]
            tmp = ARCHIVE + ".tmp"; open(tmp, "w").writelines(lines); os.chmod(tmp, 0o644); os.replace(tmp, ARCHIVE)
    except Exception: pass

def human_age(seconds):
    s = int(max(0, seconds))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n: return f"{s // n}{unit} ago" if unit != "d" else f"{s // 86400}d {s % 86400 // 3600}h ago"
    return "just now"

def read_int(p):
    try: return int(open(p).read().strip())
    except Exception: return None

REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "vfat", "exfat", "ntfs", "ntfs3", "zfs", "fuse.mergerfs", "jfs", "reiserfs"}

def fstab_mounts():
    """(mount point, fstype, source, options) of every real filesystem in /etc/fstab."""
    out = []
    try:
        for line in open("/etc/fstab"):
            f = line.split()
            if len(f) < 3 or f[0].startswith("#"): continue
            opts = f[3].split(",") if len(f) > 3 else []
            if f[2] in REAL_FS and f[1].startswith("/") and "noauto" not in opts and not f[1].startswith("/boot"):
                out.append((f[1], f[2], f[0], opts))
    except Exception: pass
    return out

def mergerfs_branches():
    br = set()
    for mp, fs, src, _ in fstab_mounts():
        if fs == "fuse.mergerfs":
            for part in src.split(":"):
                br.update(glob.glob(part) if any(c in part for c in "*?[") else [part])
    return br

def unit_states(verb, units):
    """`systemctl is-active` / `is-enabled` for several units in one call → {unit: answer}."""
    units = list(units)
    if not units: return {}
    lines = sh(["systemctl", verb] + units)[1].split()
    if len(lines) == len(units): return dict(zip(units, lines))
    return {u: sh(["systemctl", verb, u])[1].strip() for u in units}      # (an answer that doesn't line up: ask one by one)

def unit_installed(name):
    """The service's unit file exists (is-enabled alone can claim "enabled" for units that aren't there)."""
    u = name if "." in name else name + ".service"
    return any(os.path.exists(f"{d}/{u}") for d in ("/etc/systemd/system", "/lib/systemd/system", "/usr/lib/systemd/system", "/run/systemd/system"))

def mount_name(mp, names):
    if mp in names: return names[mp]
    if mp == "/": return "System drive"
    return os.path.basename(mp.rstrip("/")).replace("_", " ").replace("-", " ").capitalize() or mp

# Metric names older app versions read (they're simply extra keys for everyone else).
LEGACY_METRIC = {"/": "root"}            # older apps read root_used; everything else is in metrics["storage"]

# ── state ─────────────────────────────────────────────────────────────────────
def worn(sm):
    """Same rule as storage.is_worn: a few unreadable sectors after a power cut aren't wear."""
    lg = lambda k, w, cap: min(cap, w * math.log2(1 + max(0, sm.get(k) or 0)))
    return lg("realloc", 6, 50) + lg("pending", 3, 30) + lg("uncorrect", 5, 30) + lg("media_errors", 6, 40) >= 20 or (sm.get("life") is not None and sm["life"] <= 10)

def disk_of(mp):
    """The disk behind a mount point and its port, like "sdc (ata3)" — so an alert says which drive to check."""
    try:
        src = next((l.split()[0] for l in open("/proc/mounts") if l.split()[1] == mp), "")
        name = os.path.basename(os.path.realpath(src)) if src.startswith("/dev/") else ""
        if not name: return ""
        part = f"/sys/class/block/{name}"
        disk = os.path.basename(os.path.dirname(os.path.realpath(part))) if os.path.exists(f"{part}/partition") else name
        port = re.search(r"/(ata\d+|nvme\d+|usb\d+)/", os.path.realpath(f"/sys/block/{disk}/device"))
        return disk + (f" ({port.group(1)})" if port else "")
    except (OSError, StopIteration):
        return ""

def drive_life(nv, norm, rpm):
    """How much of an SSD's rated life is left, as the drive itself reports it (None for spinning drives)."""
    if nv.get("percentage_used") is not None: return max(0, 100 - int(nv["percentage_used"]))
    for a in (231, 202, 233, 177, 169):          # SSD_Life_Left · Percent_Lifetime_Remain · Media_Wearout · Wear_Leveling · Remaining_Life
        v = norm.get(a)
        if isinstance(v, int) and 0 < v <= 100 and not rpm: return v
    return None

def readable(path, timeout=8):
    """True if the folder can be listed, False on an I/O error, None if it didn't answer in time (a stuck drive)."""
    import threading
    res = {}
    def go():
        try: os.listdir(path); res["ok"] = True
        except OSError as e: res["ok"] = False if e.errno in (5, 117, 19, 6) else True    # EIO, EUCLEAN, ENODEV, ENXIO
    t = threading.Thread(target=go, daemon=True); t.start(); t.join(timeout)
    return res.get("ok")              # (still waiting after the timeout: None — a sleeping or busy drive isn't a dead one)

# ── why the last boot ended ────────────────────────────────────────────────────
CLEAN_END = re.compile(r"Journal stopped|Reached target .*(Reboot|Power.?Off|Shutdown|Halt)|System is (rebooting|powering down|halting)"
                       r"|^Shutting down\.?$|systemd-shutdown|reboot: (Restarting system|Power down)", re.I)
GRAPHICS = {"amdgpu": "AMD", "radeon": "AMD", "i915": "Intel", "xe": "Intel", "nouveau": "Nvidia", "nvidia": "Nvidia", "nvidia_drm": "Nvidia"}
VIDEO_PROGRAMS = ("ffmpeg", "ffprobe", "vainfo", "HandBrake", "jellyfin", "Plex", "tdarr", "frigate", "go2rtc", "gst-")

def boot_end(entries):
    """How the boot these journal entries come from ended. [entries]: its last few hundred, oldest first, as dicts with
    MESSAGE and (for kernel lines) _TRANSPORT == "kernel". Returns None when it shut down or rebooted normally, else
    {"kind": crash|hardware|heat|freeze|storage|memory|unknown, "why": one sentence, "tip": what to do or ""}."""
    msgs = [(e.get("MESSAGE") if isinstance(e.get("MESSAGE"), str) else "", e.get("_TRANSPORT") == "kernel") for e in entries]
    kern = [m for m, k in msgs if k]
    text = "\n".join(kern)
    def first(rx, flags=0):
        m = re.search(rx, text, flags); return m
    # (overheating switches the machine off in an orderly way, so it's looked for before "did it shut down normally")
    if first(r"critical temperature reached|thermal.*shutting down|Critical temperature", re.I):
        return {"kind": "heat", "why": "it got too hot and switched itself off", "tip": "Check the fans, dust and airflow."}
    if not msgs or any(CLEAN_END.search(m) for m, _ in msgs):
        return None
    # a crash inside the kernel: which driver, and which program was running
    if first(r"kernel BUG at|Oops: |general protection fault|BUG: unable to handle|BUG: kernel NULL pointer|Kernel panic|list_(add|del) corruption"):
        at = min(i for i, m in enumerate(kern) if re.search(r"kernel BUG at|Oops: |general protection fault|BUG: unable to handle|BUG: kernel NULL pointer|Kernel panic|list_(add|del) corruption", m))
        trace = "\n".join(kern[at:at + 80])
        mods = re.findall(r"\+0x[0-9a-f]+/0x[0-9a-f]+ \[([\w-]+)\]", trace)
        mod = mods[0] if mods else ""
        comm = re.search(r"\bComm: (\S+)", trace); prog = comm.group(1).split(":")[0] if comm else ""
        if mod in GRAPHICS:
            why = f"the {GRAPHICS[mod]} graphics driver ({mod}) crashed inside the system" + (f" while {prog} was using it" if prog else "")
            tip = ("Hardware video acceleration set this off: in the app that converts video (Immich, Jellyfin, Plex…), switch hardware "
                   "acceleration or transcoding to off / software." if any(prog.startswith(v) for v in VIDEO_PROGRAMS)
                   else "If it keeps happening, update the system (a newer kernel often fixes graphics drivers) or stop using the graphics chip for that program.")
        else:
            why = "the system's core (the kernel) crashed" + (f" in the {mod} driver" if mod else "") + (f" while {prog} was running" if prog else "")
            tip = "If it keeps happening: update the system, then check memory and the drive named in the alert, if any."
        return {"kind": "crash", "why": why, "tip": tip}
    if first(r"mce: \[Hardware Error\]|Machine check|Hardware Error.*(CPU|Memory|DIMM)", re.I):
        return {"kind": "hardware", "why": "the processor reported a hardware error (machine check)",
                "tip": "This points at hardware: memory, the processor, its cooling or the power supply. A memory test is the usual first step."}
    if first(r"soft lockup|hard LOCKUP|rcu.*(self-detected stall|detected stalls)|blocked for more than \d+ seconds"):
        return {"kind": "freeze", "why": "the system froze (it logged a lockup just before)",
                "tip": "If it keeps happening: update the system, and look at what was busiest at the time (Status → graphs)."}
    if first(r"(nvme\S*: (controller is down|I/O timeout)|EXT4-fs error|XFS .*(Corruption|shutdown)|BTRFS (critical|error)|Buffer I/O error|ata\S+: (failed command|COMRESET failed))", re.I):
        return {"kind": "storage", "why": "the system drive stopped answering or reported errors just before",
                "tip": "Check the drives (Storage & hardware); a failing drive or a loose cable does this."}
    if first(r"Out of memory: Killed process|oom-kill"):
        return {"kind": "memory", "why": "it was out of memory just before (programs were being stopped to make room)",
                "tip": "Something used all the memory: check Status → graphs for what, and consider adding swap."}
    return {"kind": "unknown", "why": "nothing was logged about why",
            "tip": "That is typical of a power cut, a hard freeze (graphics drivers do this) or the power button being held. "
                   "If it happens again without a power cut, suspect the power supply, memory or a graphics driver."}


class Monitor:
    def __init__(self):
        cfg = load_json(CONFIG_FILE, {})
        for k, v in load_json(APP_NOTIFY_FILE, {}).items():      # app settings win; anything else is ignored
            ok = APP_NOTIFY_KEYS.get(k)
            if (ok is bool and isinstance(v, bool)) or (isinstance(ok, tuple) and not isinstance(v, bool) and v in ok): cfg[k] = v
        self.cfg = {**DEFAULTS, **cfg, "thresholds": {**DEFAULTS["thresholds"], **cfg.get("thresholds", {})}}
        for k in ("cpu_temp_warn", "cpu_temp_crit"):                # CPU temperature, as chosen in the app
            if k in cfg: self.cfg["thresholds"][k] = cfg[k]
        self.st = load_json(STATE_FILE, {})
        self.st.setdefault("conditions", {})   # key -> {level,title,detail,since,last_push}
        self.st.setdefault("recent", [])       # newest first
        self.st.setdefault("outbox", [])       # unsent pushes
        self.st.setdefault("counters", {})     # misc (consecutive failures, SMART baselines…)
        self.st.setdefault("dismissed", {})    # key -> time: dismissed in the app, re-armed once it clears
        self.st.setdefault("ignored", {})      # key -> {level,title,detail,since}: what a dismissed alert still says (Inbox → Ignored)
        self.seen = set()                      # condition keys observed this run
        self.seen_dismissed = set()
        self.pushes = []
        self.metrics = {}
        self.first_run = "journal_cursor" not in self.st

    # A one-shot event (login, USB plug, I/O error burst…)
    def event(self, level, title, detail="", category="event", push=True):
        self._record(level, title, detail, category)
        if push: self._push(level, title, detail)

    # A condition: raised while true, resolved when it stops being true.
    def condition(self, key, active, level="warning", title="", detail=""):
        conds = self.st["conditions"]
        if not active:
            return
        if key in self.st["dismissed"]:          # you said you'd dealt with it: quiet until it clears
            self.seen_dismissed.add(key)
            ig = self.st["ignored"].setdefault(key, {"since": self.st["dismissed"][key]})
            ig.update(level=level, title=title, detail=detail)
            return
        self.seen.add(key)
        c = conds.get(key)
        if c is None:
            conds[key] = {"level": level, "title": title, "detail": detail, "since": now(), "last_push": now()}
            self._record(level, title, detail, "condition")
            self._push(level, title, detail)
        else:
            escalated = LEVELS[level] > LEVELS[c["level"]]
            c.update(title=title, detail=detail)
            if escalated:
                c["level"] = level; c["last_push"] = now()
                self._record(level, title, detail, "condition"); self._push(level, title, detail)
            elif level == "critical" and now() - c["last_push"] > self.cfg["critical_reminder_hours"] * 3600:
                c["last_push"] = now()
                self._push(level, f"Still ongoing: {title}", f"Since {local_hm(c['since'])}. {detail}")
            elif LEVELS[level] < LEVELS[c["level"]]:
                c["level"] = level

    def resolve_unseen(self, prefix_owned):
        """Resolve conditions this run was responsible for checking but didn't see."""
        for key in list(self.st["conditions"]):
            if key in self.seen or not any(key.startswith(p) for p in prefix_owned):
                continue
            c = self.st["conditions"].pop(key)
            dur = human_age(now() - c["since"]).replace(" ago", "")
            self._record("resolved", f"Resolved: {c['title']}", f"Lasted {dur}.", "condition")
            self._push("resolved", f"Resolved: {c['title']}", f"Lasted {dur}.")

    def _record(self, level, title, detail, category):
        self.st["recent"].insert(0, {"t": now(), "time": local_hm(), "level": level,
                                     "title": title, "detail": detail, "category": category})
        archive_append(self.st["recent"][200:])          # aged out of the Inbox: into the permanent history
        del self.st["recent"][200:]

    def _push(self, level, title, detail):
        lvl = "info" if level == "resolved" else level
        if LEVELS[lvl] < LEVELS.get(self.cfg["push_min_level"], 0) and level != "resolved":
            return
        self.pushes.append({"level": level, "title": title, "detail": detail, "t": now()})

    # ── 0. did the last boot end badly? (once per boot) ──────────────────────
    def check_last_boot(self):
        try: boot = open("/proc/sys/kernel/random/boot_id").read().strip()
        except OSError: return
        c = self.st["counters"]
        if c.get("boot_seen") == boot: return
        fresh = self.first_run                  # just installed: what happened before Nova isn't news
        c["boot_seen"] = boot
        if fresh: return
        rc, out = sh(["journalctl", "-b", "-1", "-o", "json", "--no-pager", "-n", "1500"], timeout=60)
        if rc != 0 or not out.strip(): return   # no earlier boot in the journal
        entries = []
        for line in out.splitlines():
            try: entries.append(json.loads(line))
            except Exception: pass
        end = boot_end(entries)
        if end is None: return
        try: last = int(entries[-1].get("__REALTIME_TIMESTAMP")) / 1e6
        except Exception: last = None
        try: up = now() - float(open("/proc/uptime").read().split()[0])
        except Exception: up = now()
        when = f"It stopped around {local_hm(last)} and came back {local_hm(up)}" + (
            f" ({human_age(up - last).replace(' ago', '')} later)" if last and up - last > 300 else "") + ". " if last else ""
        crashes = [t for t in c.get("bad_ends", []) if now() - t < 7 * 86400] + [last or now()]
        c["bad_ends"] = crashes[-20:]
        again = f" That's {len(crashes)} times in the last 7 days." if len(crashes) > 1 else ""
        title = {"crash": "The server crashed and restarted", "hardware": "The server stopped on a hardware error",
                 "heat": "The server overheated and switched off", "freeze": "The server froze and was restarted",
                 "storage": "The server went down with drive errors", "memory": "The server went down while out of memory",
                 }.get(end["kind"], "The server went off without shutting down")
        self.event("critical" if end["kind"] in ("hardware", "heat", "storage") or len(crashes) > 1 else "warning", title,
                   f"{when}Why: {end['why']}.{again} {end['tip']}".strip(), "system")

    # ── 1. journal events ────────────────────────────────────────────────────
    def check_journal(self):
        cursor = self.st.get("journal_cursor")
        cmd = ["journalctl", "-o", "json", "--no-pager"]
        cmd += ["--after-cursor", cursor] if cursor else ["--since", "-2min"]
        rc, out = sh(cmd, timeout=60)
        lines = out.splitlines()
        disk_errs, usb_new, last = {}, {}, None
        t = self.cfg
        pending_ts_ip = {}
        for line in lines:
            try: e = json.loads(line)
            except Exception: continue
            last = e.get("__CURSOR", last)
            msg = e.get("MESSAGE") or ""
            if not isinstance(msg, str): continue
            ident = e.get("SYSLOG_IDENTIFIER", "")

            # Logins ---------------------------------------------------------
            m = re.search(r'handling new SSH connection from (\S+) \(([\d.:a-f]+)\) to ssh-user "(\S+)"', msg)
            if m: pending_ts_ip[m.group(1)] = m.group(2)
            m = re.search(r'access granted to (\S+) as ssh-user "(\S+)"', msg)
            if m and t["push_logins"]:
                ip = pending_ts_ip.get(m.group(1), "?")
                self.event("info", f"Login: {m.group(2)} via Tailscale SSH",
                           f"From {m.group(1)} ({ip}).", "login")
            m = re.search(r'access denied for (\S+)', msg) if ident == "tailscaled" else None
            if m: self.event("warning", "Tailscale SSH access denied", f"Identity: {m.group(1)}", "login")
            m = re.search(r'^Accepted (\w+) for (\S+) from (\S+)', msg) if ident in ("sshd", "sshd-session") else None
            if m and t["push_logins"]:
                via = "SSH from a container (e.g. a browser terminal)" if m.group(3).startswith("172.17.") else f"SSH from {m.group(3)}"
                self.event("info", f"Login: {m.group(2)} via {via}", f"Method: {m.group(1)}.", "login")
            if ident in ("sshd", "sshd-session") and re.search(r'Failed password|Invalid user|authentication failure', msg):
                self.event("warning", "Failed SSH login", msg[:180], "login")
            if ident == "login" and "session opened for user" in msg and "remote:session" not in msg:
                self.event("info", "Login: local console", msg[:160], "login")
            if ident == "sudo" and re.search(r'incorrect password attempts|authentication failure', msg):
                self.event("warning", "Failed sudo attempt", msg[:180], "login")
            if ident.startswith("fail2ban") and " Ban " in msg:
                self.event("warning", "fail2ban banned an address", msg[:180], "security")

            # Kernel: disks / USB / memory ----------------------------------
            if ident == "kernel" or e.get("_TRANSPORT") == "kernel":
                m = re.search(r'I/O error, dev (\w+)|(ata\d+)[.\d]*: (?:hard resetting link|failed to IDENTIFY|exception .* frozen|SError)|EXT4-fs error \(device (\w+)\)|device offline error, dev (\w+)', msg)
                if m:
                    dev = next(g for g in m.groups() if g)
                    disk_errs[dev] = disk_errs.get(dev, 0) + 1
                m = re.search(r'usb (\S+): New USB device found, idVendor=(\w+), idProduct=(\w+)', msg)
                if m: usb_new[m.group(1)] = {"id": f"{m.group(2)}:{m.group(3)}", "name": ""}
                m = re.search(r'usb (\S+): Product: (.+)', msg)
                if m and m.group(1) in usb_new: usb_new[m.group(1)]["name"] = m.group(2).strip()
                m = re.search(r'usb (\S+): USB disconnect, device number', msg)
                if m and t["push_usb"] and not re.match(r"^usb\d+$", m.group(1)):
                    self.event("info", "USB device unplugged", f"Port {m.group(1)}.", "device")
                m = re.search(r'Out of memory: Killed process \d+ \(([^)]+)\)', msg)
                if m: self.event("critical", f"Out of memory: killed {m.group(1)}", msg[:200], "memory")

            # systemd: failed units ------------------------------------------
            m = re.search(r'^(\S+\.(?:service|mount)): Failed with result', msg) if ident == "systemd" else None
            if m and not m.group(1).startswith(("user@", "nova-alerts", "nova-helper@", "nova-task-")):     # (a refused helper call or a failed task is reported on its own)
                self.event("warning", f"Service failed: {m.group(1)}", msg[:200], "service")

        # Map ataN ports to their disk so one problem isn't reported twice (sdb + ata1).
        port_dev = {}
        for blk in glob.glob("/sys/block/sd*"):
            m2 = re.search(r"/(ata\d+)/", os.path.realpath(f"{blk}/device"))
            if m2: port_dev[m2.group(1)] = os.path.basename(blk)
        merged = {}
        for dev, n in disk_errs.items():
            key = port_dev.get(dev, dev)
            merged[key] = merged.get(key, 0) + n
        io_at = self.st["counters"].setdefault("io_err_at", {})
        for dev, n in merged.items():
            io_at[dev] = now()                                   # the drive light pulses red for a while after errors
            port = next((p for p, d in port_dev.items() if d == dev), "")
            self.event("critical", f"Disk errors on {dev}" + (f" ({port})" if port else ""),
                       f"{n} error line(s) in the kernel log this minute — check cables/power.", "disk")
        # Devices enumerated during boot (built-in controllers, Bluetooth, RGB…) are not
        # "plugged in" — skip the first 3 minutes of uptime, and USB root hubs always.
        booting = float(open("/proc/uptime").read().split()[0]) < 180
        for port, u in usb_new.items():
            if t["push_usb"] and not booting and not re.match(r"^usb\d+$", port) and "Host Controller" not in u["name"]:
                self.event("info", f"USB device connected: {u['name'] or u['id']}", f"Port {port}, id {u['id']}.", "device")
        if last: self.st["journal_cursor"] = last
        elif not cursor:
            rc, out = sh(["journalctl", "-n", "0", "--show-cursor", "--no-pager"])
            m = re.search(r'-- cursor: (\S+)', out)
            if m: self.st["journal_cursor"] = m.group(1)

    # ── 1b. docker events ────────────────────────────────────────────────────
    def check_docker_events(self):
        since = int(self.st.get("docker_since", now() - 120)); until = int(now())
        lines = docker_events(since, until)
        self.st["docker_since"] = until
        maint = self.maintenance_running() if lines else False
        for line in lines:
            try: ev = json.loads(line)
            except Exception: continue
            act = ev.get("Action", ""); attrs = ev.get("Actor", {}).get("Attributes", {})
            name = attrs.get("name", "?")
            if act == "oom":
                self.event("critical", f"Container ran out of memory: {name}", "", "container")
            elif act == "die" and attrs.get("exitCode") not in ("0", "143", "137") and not maint:
                self.event("warning", f"Container crashed: {name}", f"Exit code {attrs.get('exitCode')}.", "container")
            elif act.startswith("health_status: unhealthy"):
                self.event("warning", f"Container unhealthy: {name}", "", "container")

    def maintenance_running(self):
        u = self.cfg.get("maintenance_unit")
        if not u: return False
        if getattr(self, "_maint", None) is None:             # asked once a pass
            self._maint = sh(["systemctl", "is-active", "--quiet", u])[0] == 0
        return self._maint

    # ── 2. current state ─────────────────────────────────────────────────────
    def check_temps(self):
        t = self.cfg["thresholds"]
        cpu = nvme = None
        for h in glob.glob("/sys/class/hwmon/hwmon*"):
            name = open(f"{h}/name").read().strip()
            v = read_int(f"{h}/temp1_input")
            if v is None: continue
            if name in ("k10temp", "zenpower", "coretemp", "cpu_thermal") and cpu is None: cpu = v / 1000
            if name == "nvme": nvme = v / 1000
        if cpu is not None:
            self.metrics["cpu_temp"] = f"{cpu:.0f}°C"
            lvl = "critical" if cpu >= t["cpu_temp_crit"] else "warning"
            # (once hot, it stays an alert until it's 5° under the warning: a CPU that hovers at the line doesn't send
            # "hot" and "resolved" every minute)
            hot = cpu >= t["cpu_temp_warn"] or ("temp:cpu" in self.st["conditions"] and cpu >= t["cpu_temp_warn"] - 5)
            self.condition("temp:cpu", hot, lvl, f"CPU is hot: {cpu:.0f}°C",
                           f"Threshold {t['cpu_temp_warn']}°C. To run it cooler: Quick panel → CPU power (a plan, or a temperature or power limit).")
        if nvme is not None:
            self.metrics["nvme_temp"] = f"{nvme:.0f}°C"
            lvl = "critical" if nvme >= t["nvme_temp_crit"] else "warning"
            self.condition("temp:nvme", nvme >= t["nvme_temp_warn"], lvl, f"Boot NVMe is hot: {nvme:.0f}°C", "")

    def check_load_mem(self):
        t = self.cfg["thresholds"]
        cores = os.cpu_count() or 1
        l1, l5, l15 = os.getloadavg()
        self.metrics["load"] = f"{l1:.2f} / {cores} cores"
        self.condition("load:cpu", l15 / cores >= t["load_per_core_warn"], "warning",
                       f"Sustained high CPU load: {l15:.1f}", f"15-min load average on {cores} cores.")
        mi = {}
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1); mi[k] = int(v.split()[0])
        avail = 100 * mi["MemAvailable"] / mi["MemTotal"]
        self.metrics["memory"] = f"{100 - avail:.0f}% used"
        self.condition("mem:low", avail < t["mem_available_warn_pct"], "warning",
                       f"Memory nearly full: {avail:.0f}% available", "")
        if mi.get("SwapTotal"):
            sw = 100 * (mi["SwapTotal"] - mi["SwapFree"]) / mi["SwapTotal"]
            self.metrics["swap"] = f"{sw:.0f}% used"
            self.condition("mem:swap", sw >= t["swap_used_warn_pct"], "warning", f"Swap {sw:.0f}% used", "")
        up = float(open("/proc/uptime").read().split()[0])
        self.metrics["uptime"] = f"{int(up // 86400)}d {int(up % 86400 // 3600)}h"

    def check_disks(self):
        t = self.cfg["thresholds"]
        mounted = {l.split()[1] for l in open("/proc/mounts")}
        quiet = set(load_json("/run/nova-unmounted.json", []))   # safely unmounted from the app
        auto = fstab_mounts()
        req = self.cfg["required_mounts"]; req = [m for m, *_ in auto] if req == "auto" else req
        spc = self.cfg["disk_space_mounts"]
        if spc == "auto":
            br = mergerfs_branches(); spc = ["/"] + [m for m, *_ in auto if m != "/" and m not in br]
        names, storage = self.cfg.get("mount_names") or {}, []
        srcs = {m: src for m, _, src, _ in auto}
        def present(src):                    # is the drive behind this fstab line connected right now?
            m = re.match(r"(UUID|LABEL|PARTUUID|PARTLABEL)=(.+)", src or "")
            if m: return os.path.exists(f"/dev/disk/by-{m.group(1).lower()}/{m.group(2)}")
            return os.path.exists(src) if (src or "").startswith("/dev/") else None
        for mp in req:
            if mp in quiet: continue
            here = present(srcs.get(mp)) if mp not in mounted else None
            # connected but not mounted: almost always on purpose (unmounted in a terminal, a clone or repair running)
            self.condition(f"mount:{mp}", mp not in mounted, "info" if here else "critical",
                           f"Not mounted: {mp}" if here else f"Drive missing: {mount_name(mp, names)}",
                           f"{mount_name(mp, names)} is connected but not mounted — if you unmounted it (or are copying or repairing it), that's fine. Mount it again from Storage when you're done."
                           if here else f"{mount_name(mp, names)} isn't connected — a drive dropped out (cable, power) or wasn't there at boot.")
        # Mounted isn't the same as working: a drive that died stays "mounted" but can't be read.
        dead = set()
        for mp in req:
            if mp in quiet or mp not in mounted: continue
            ok = readable(mp)
            fc = self.st["counters"].setdefault("dead_fails", {})
            if ok is None:                     # no answer yet: keep whatever we said last time
                ok = False if f"dead:{mp}" in self.st["conditions"] else True
            else: fc[mp] = fc.get(mp, 0) + 1 if ok is False else 0
            bad = ok is False and fc.get(mp, 0) >= 2          # two failed checks in a row, not one hiccup
            if bad: dead.add(mp)
            dk = disk_of(mp) if bad else ""
            self.condition(f"dead:{mp}", bad, "critical", f"Drive not responding: {mount_name(mp, names)}" + (f" — {dk}" if dk else ""),
                           f"{mp}{f' on {dk}' if dk else ''} is mounted but can't be read (I/O errors) — the drive has likely failed or come loose. "
                           "Don't write to it; check its cable and power, and copy off anything you still need.")
        for mp in spc:
            if mp not in mounted or mp in dead: continue
            s = os.statvfs(mp)
            pct = 100 * (1 - s.f_bavail / s.f_blocks) if s.f_blocks else 0
            free_gb = s.f_bavail * s.f_frsize / 1e9
            storage.append({"name": mount_name(mp, names), "mount": mp, "pct": round(pct, 1),
                            "free": s.f_bavail * s.f_frsize, "total": s.f_blocks * s.f_frsize})
            if mp in LEGACY_METRIC: self.metrics[f"{LEGACY_METRIC[mp]}_used"] = f"{pct:.0f}% ({free_gb:.0f} GB free)"
            lvl = "critical" if pct >= t["disk_crit_pct"] else "warning"
            self.condition(f"space:{mp}", pct >= t["disk_warn_pct"], lvl, f"{mp} is {pct:.0f}% full", f"{free_gb:.0f} GB free.")
            # Inodes (file-count limit) run out independently of space.
            ipct = 100 * (1 - s.f_favail / s.f_files) if s.f_files else 0
            self.condition(f"inodes:{mp}", ipct >= 85, "critical" if ipct >= 95 else "warning",
                           f"{mp} is running out of inodes ({ipct:.0f}%)",
                           "The filesystem's file-count limit, separate from free space. Can't add files once full.")
        self.metrics["storage"] = storage

    def check_drives(self, smart_due):
        """Drive inventory by serial (catches plug/unplug of any disk, incl. USB) + SMART."""
        rc, out = sh(["lsblk", "-J", "-d", "-o", "NAME,SERIAL,MODEL,SIZE,TRAN,TYPE"])
        try: devs = [d for d in json.loads(out)["blockdevices"] if d.get("type") == "disk" and not d["name"].startswith(("loop", "zram"))]
        except Exception: return
        now_set = {(d.get("serial") or d["name"]): d for d in devs}
        known = self.st["counters"].setdefault("drives", {})
        for serial in self.cfg.get("retired_drives", []):     # unplugged on purpose
            known.pop(serial, None); self.st["conditions"].pop(f"drive:{serial}", None)
            self.st["counters"].get("smart", {}).pop(serial, None)
            self.st["counters"].get("smart_baseline", {}).pop(serial, None)
        # Not watched: drives with nothing in them (0 bytes: a card reader without a card, a board's placeholder drive), and
        # USB drives at all when "USB drives" is off in the app's Notifications (a Raspberry Pi Pico or an ESP32 shows up as
        # a drive each time it's flashed or reset, so it would be "found" and "missing" over and over).
        usb_too = self.cfg.get("push_usb_drives", True)
        watched = lambda d: str(d.get("size") or "").strip() not in ("0B", "0", "") and (usb_too or d.get("tran") != "usb")
        for serial in [s for s, d in known.items() if not watched(d)]:
            known.pop(serial, None); self.st["conditions"].pop(f"drive:{serial}", None)
            for c in ("smart", "smart_baseline"): self.st["counters"].get(c, {}).pop(serial, None)
        now_set = {k: v for k, v in now_set.items() if k not in self.cfg.get("retired_drives", []) and watched(v)}
        if known:
            for serial, d in now_set.items():
                if serial not in known:
                    self.event("warning", f"New drive detected: {d.get('model') or d['name']} ({d['size']})",
                               f"/dev/{d['name']}, serial {serial}, via {d.get('tran') or '?'}.", "device")
        quiet = set(load_json("/run/nova-unmounted.json", []))
        for serial, d in known.items():
            if serial in quiet: continue
            self.condition(f"drive:{serial}", serial not in now_set, "critical",
                           f"Drive missing: {d.get('model') or d['name']} ({d.get('size')})",
                           f"Was /dev/{d['name']}, serial {serial}. Check its cable and power.")
        for serial, d in now_set.items():
            known[serial] = {k: d.get(k) for k in ("name", "model", "size", "tran")}
        self.metrics["drives"] = f"{len(now_set)} detected"

        # SMART: every 30 min (cached in between so Homepage always has temps)
        cache = self.st["counters"].setdefault("smart", {})
        if smart_due:
            for serial, d in now_set.items():
                rc, out = sh(["smartctl", "-H", "-A", "-j", f"/dev/{d['name']}"], timeout=60)
                try: j = json.loads(out)
                except Exception: j = {}
                recent_io = now() - self.st["counters"].get("io_err_at", {}).get(d["name"], 0) < 3600   # struggling: don't poke it more (a rescue copy may be running)
                if not j.get("ata_smart_attributes") and not j.get("nvme_smart_health_information_log") and d.get("tran") == "usb" and not recent_io:
                    rc, out = sh(["smartctl", "-d", "sat", "-H", "-A", "-j", f"/dev/{d['name']}"], timeout=60)   # USB adapters: talk ATA through them
                    try: j = json.loads(out)
                    except Exception: j = {}
                if not j: continue
                table = j.get("ata_smart_attributes", {}).get("table", [])
                attrs = {a["id"]: a["raw"]["value"] for a in table}
                norm = {a["id"]: a.get("value") for a in table}
                nv = j.get("nvme_smart_health_information_log", {})
                cache[serial] = {
                    "name": d["name"], "model": d.get("model"),
                    "passed": j.get("smart_status", {}).get("passed"),
                    "temp": j.get("temperature", {}).get("current"),
                    "realloc": attrs.get(5), "pending": attrs.get(197), "uncorrect": attrs.get(187),
                    "crc": attrs.get(199), "media_errors": nv.get("media_errors"), "t": now(),
                    "life": drive_life(nv, norm, j.get("rotation_rate")), "hours": (j.get("power_on_time") or {}).get("hours"),
                }
        t = self.cfg["thresholds"]
        base = self.st["counters"].setdefault("smart_baseline", {})
        temps = []
        for serial, s in cache.items():
            if serial not in now_set: continue
            label = f"{s.get('model') or s['name']} (/dev/{s['name']})"
            self.condition(f"smart:fail:{serial}", s.get("passed") is False, "critical",
                           f"SMART health FAILED: {label}", "Replace this drive; restore from backup.")
            if s.get("temp") is not None and s["name"].startswith("sd"):
                temps.append(s["temp"])
                lvl = "critical" if s["temp"] >= t["sata_temp_crit"] else "warning"
                self.condition(f"temp:{serial}", s["temp"] >= t["sata_temp_warn"], lvl,
                               f"Drive hot: {label} {s['temp']}°C", "")
            b = base.setdefault(serial, {})
            for k, nice in (("realloc", "reallocated sectors"), ("pending", "pending sectors"),
                            ("uncorrect", "uncorrectable errors"), ("crc", "cable (CRC) errors"),
                            ("media_errors", "media errors")):
                v = s.get(k)
                if v is None: continue
                if k in b and v > b[k]:
                    # CRC = cable. "pending" on SSDs (esp. Crucial MX500) flickers 0→1→0 during the
                    # drive's own housekeeping — a warning, not an emergency. Reallocated /
                    # uncorrectable / media errors mean real degradation → critical.
                    lvl = "warning" if k in ("crc", "pending") else "critical"
                    self.event(lvl, f"{label}: {nice} increased {b[k]} → {v}",
                               "CRC = cable/connection; the others mean the drive itself is degrading.", "disk")
                b[k] = v
        if temps: self.metrics["drive_temps"] = f"{min(temps)}–{max(temps)}°C"
        # One light per drive on the app's server picture: green, amber (warning), red (missing/failing).
        conds, states = self.st["conditions"], []
        for serial, d in known.items():
            sm = cache.get(serial, {}); lvl, why = "ok", ""
            io_at = self.st["counters"].get("io_err_at", {}).get(d.get("name") or "", 0)
            dead_here = any(k.startswith("dead:") and d.get("name") and disk_of(k[5:]).split(" ")[0] == d.get("name") for k in conds)
            if f"drive:{serial}" in conds: lvl, why = "critical", "missing"
            elif sm.get("passed") is False: lvl, why = "critical", "SMART failed"
            elif dead_here: lvl, why = "critical", "not responding"
            elif now() - io_at < 600: lvl, why = "critical", "read/write errors"
            elif f"temp:{serial}" in conds: lvl, why = conds[f"temp:{serial}"]["level"], "hot"
            elif worn(sm): lvl, why = "warning", "worn"
            states.append({"name": d.get("name"), "model": d.get("model"), "serial": serial, "level": lvl, "why": why,
                           "boot": (d.get("name") or "").startswith("nvme") or (d.get("tran") or "") == "nvme"})
        states.sort(key=lambda x: (not x["boot"], x["name"] or ""))
        self.metrics["drive_states"] = states

    def check_services(self):
        down = []
        svcs = self.cfg["required_services"]
        if svcs == "auto":
            have = [x for x in self.cfg["auto_services"] if unit_installed(x)]
            enabled = unit_states("is-enabled", have)
            svcs = [x for x in have if enabled.get(x) in ("enabled", "static", "indirect", "alias")]
        state = unit_states("is-active", svcs)
        for svc in svcs:
            out = state.get(svc, "")
            active = out == "active"
            if not active: down.append(svc)
            self.condition(f"svc:{svc}", not active, "critical", f"Service down: {svc}", f"systemctl is-active → {out or 'unknown'}")
        ctrs = docker_inspect_all()
        total = running = stopped = 0
        maint = self.maintenance_running()
        fails = self.st["counters"].setdefault("container_down_runs", {})
        for c in ctrs:
            name = c["Name"].lstrip("/")
            if c["HostConfig"]["RestartPolicy"]["Name"] in ("", "no"):
                continue                                    # one-off containers don't count
            state = c["State"]["Status"]
            st_ = c["State"]
            # stopped on purpose (docker stop / Nova's Stop): Docker would have restarted a crashed "always" or
            # "unless-stopped" container, so an exited one that isn't restarting was stopped by someone — not an alert
            if state in ("exited", "created") and not st_.get("Restarting") and not st_.get("OOMKilled") \
                    and c["HostConfig"]["RestartPolicy"]["Name"] in ("always", "unless-stopped"):
                stopped += 1; fails[name] = 0
                continue
            total += 1
            health = (c["State"].get("Health") or {}).get("Status", "")
            up = state == "running" and health != "unhealthy"
            running += state == "running"
            fails[name] = 0 if up else fails.get(name, 0) + 1
            # 3 consecutive minutes down, and never during a maintenance update window
            bad = fails[name] >= 3 and not maint
            self.condition(f"ctr:{name}", bad, "critical" if state != "running" else "warning",
                           f"Container {'unhealthy' if state == 'running' else 'down'}: {name}",
                           f"State: {state}{', ' + health if health else ''}.")
        if total: self.metrics["containers"] = f"{running}/{total} running" + (f" · {stopped} stopped" if stopped else "")

    def check_public(self, due):
        if not due:
            for k, c in self.st["conditions"].items():
                if k.startswith("web:"): self.seen.add(k)
            self.seen_dismissed.update(k for k in self.st["dismissed"] if k.startswith("web:"))
            return
        fails = self.st["counters"].setdefault("web_fails", {})
        ok = 0
        import urllib.request, urllib.error
        for url in self.cfg["public_urls"]:
            code = 0
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "nova-alerts"})
                code = urllib.request.urlopen(req, timeout=15).status
            except urllib.error.HTTPError as e: code = e.code
            except Exception: code = 0
            good = 200 <= code < 400
            ok += good
            fails[url] = 0 if good else fails.get(url, 0) + 1
            host = re.sub(r"^https?://([^/]+).*", r"\1", url)
            self.condition(f"web:{url}", fails[url] >= 2, "critical", f"Website down: {host}",
                           f"HTTP {code or 'no response'} twice in a row (checked every 5 min).")
        self.metrics["websites"] = f"{ok}/{len(self.cfg['public_urls'])} up"

    def check_backups(self):
        t = self.cfg["thresholds"]["backup_stale_hours"]
        f = "/var/lib/nova-backup/last_success"
        if not os.path.isdir("/var/lib/nova-backup"):    # not using nova-backup: only the reboot check below
            f = None
        age = now() - os.path.getmtime(f) if f and os.path.exists(f) else None
        if f:
            self.metrics["config_backup"] = human_age(age) if age is not None else "never"
            self.condition("backup:config", age is None or age > t * 3600, "warning",
                           "Server config backup is stale", f"Last success: {self.metrics['config_backup']}.")
        for d in self.cfg.get("db_dumps") or []:       # database dumps you want watched
            dumps = sorted(glob.glob(d.get("glob", "")), key=os.path.getmtime)
            if d.get("mount") and not os.path.ismount(d["mount"]): continue
            dage = now() - os.path.getmtime(dumps[-1]) if dumps else None
            metric = d.get("metric") or re.sub(r"\W+", "_", d.get("name", "db").lower()) + "_backup"
            self.metrics[metric] = human_age(dage) if dage is not None else "none found"
            self.condition(f"backup:db:{metric}", dage is None or dage > t * 3600, "warning",
                           f"{d.get('name', 'Database')} backup is stale", f"Newest dump: {self.metrics[metric]}.")
        # Data backups from a nova-backup script, if this server has one
        pf = "/var/lib/nova-backup/data_last_success"
        bm = self.cfg.get("backup_mount") or ""
        if os.path.exists(pf) or (bm and os.path.ismount(bm)):
            page = now() - os.path.getmtime(pf) if os.path.exists(pf) else None
            self.metrics["data_backup"] = human_age(page) if page is not None else "not yet run"
            first_run_pending = page is None and bm and os.path.exists(bm) and now() - os.path.getmtime(bm) < 2 * 86400
            running = sh(["systemctl", "is-active", "nova-backup.service"])[1].strip() in ("active", "activating")
            if running: self.metrics["data_backup"] = "running now"
            failed = sh(["systemctl", "is-failed", "nova-backup.service"])[1].strip() == "failed"
            last = ""
            if failed:                          # the last run failed: say that (and why), not just "stale"
                try: last = next((l.strip() for l in reversed(open("/var/log/nova-backup.log", errors="replace").read().splitlines()[-200:])
                                  if re.search(r"CRASHED|ERROR|error|failed", l)), "")
                except OSError: pass
            stale = not running and not first_run_pending and (page is None or page > t * 3600)
            self.condition("backup:data", stale, "warning",
                           "Data backup failed" if failed else "Data backup is stale",
                           (f"The last run failed{': ' + last[-160:] if last else ''}. Last success: {self.metrics['data_backup']}." if failed
                            else f"Last success: {self.metrics['data_backup']}.") + " See /var/log/nova-backup.log")
            st = load_json("/var/lib/nova-backup/backup_status.json", {})
            sets = st.get("sets", {})
            if sets:
                okn = sum(1 for v in sets.values() if v == "ok")
                self.metrics["backup_sets"] = f"{okn}/{len(sets)} ok · {st.get('snapshots', 0)} snapshots"
            v = load_json("/var/lib/nova-backup/photos_last_verify.json", {})
            if v:
                self.metrics["backup_verify"] = ("✓ " if v.get("mismatched", 0) + v.get("missing", 0) == 0 else "✗ ") + \
                    f"{v.get('ok', 0)} files checked {v.get('time', '')[:10]}"
        self.condition("sys:reboot", os.path.exists("/var/run/reboot-required"), "info",
                       "Reboot needed to finish updates",
                       open("/var/run/reboot-required.pkgs").read().strip().replace("\n", ", ")
                       if os.path.exists("/var/run/reboot-required.pkgs") else "")

    # ── spool from nova-alert (other scripts) ────────────────────────────────
    def drain_spool(self):
        for p in sorted(glob.glob(f"{SPOOL_DIR}/*.json")):
            m = load_json(p, None)
            try: os.remove(p)
            except Exception: pass
            if m and m.get("level") in LEVELS:
                cat = m.get("category", "script")
                # a finished background task is Inbox news (the phone shows it too), not a Discord ping; failures still go out
                self.event(m["level"], m.get("title", "(no title)"), m.get("detail", ""), cat, push=not (cat == "task" and m["level"] == "info"))

    # ── 3. delivery ──────────────────────────────────────────────────────────
    def deliver(self):
        out = self.st["outbox"] + self.pushes
        if self.first_run:                     # don't blast the backlog on first install
            out = [p for p in out if p["level"] in ("critical",)]
        hook = self.cfg.get("discord_webhook")
        if self.cfg.get("discord_paused"):      # muted from the Nova app: still recorded, just not pushed
            hook = ""
        if not hook:
            # No channel configured yet: everything is still on Homepage, and queueing would
            # mean a burst of stale pings the moment a webhook is added. Drop instead.
            self.st["outbox"] = []
            return
        if not out:
            return
        import urllib.request
        remaining = []
        for i in range(0, len(out), 10):       # Discord: max 10 embeds per message
            chunk = out[i:i + 10]
            embeds = [{
                "title": f"{ICONS[p['level']]} {p['title']}"[:256],
                "description": (p.get("detail") or "")[:1000],
                "color": COLORS[p["level"]],
                "timestamp": iso(p["t"]),
                "footer": {"text": f"{HOST} · {p['level']}"},
            } for p in chunk]
            body = {"username": self.cfg["discord_username"], "embeds": embeds}
            if any(p["level"] == "critical" for p in chunk) and self.cfg.get("discord_mention_on_critical"):
                body["content"] = self.cfg["discord_mention_on_critical"]
                body["allowed_mentions"] = {"parse": ["users", "roles"]}
            req = urllib.request.Request(hook, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "nova-alerts"})
            try:
                urllib.request.urlopen(req, timeout=15)
                time.sleep(1)                  # stay well under Discord's rate limit
            except Exception as e:
                remaining.extend(chunk)
        self.st["outbox"] = remaining[-100:]   # retried next minute

    # ── 4. Homepage status ───────────────────────────────────────────────────
    def write_status(self):
        """status.json: for the app, Homepage-style dashboards and hub apps such as Orbit (world-readable, so nothing secret in it)."""
        conds = sorted(self.st["conditions"].values(), key=lambda c: (-LEVELS[c["level"]], c["since"]))
        worst = max((LEVELS[c["level"]] for c in conds), default=-1)
        level = {-1: "ok", 0: "ok", 1: "warning", 2: "critical"}[worst]
        n_problems = sum(1 for c in conds if c["level"] != "info")
        if not conds: headline = "All systems normal"
        elif n_problems == 0: headline = conds[0]["title"]
        else: headline = f"{n_problems} issue{'s' * (n_problems > 1)}: {conds[0]['title']}"
        badge = {"ok": "🟢", "warning": "🟡", "critical": "🔴"}[level]
        status = {
            "updated": iso(), "updated_local": local_hm(), "host": HOST,
            "level": level, "status": f"{badge} {headline}", "headline": headline,
            "active_count": n_problems,
            "active": [{"level": c["level"], "title": f"{ICONS[c['level']]} {c['title']}", "key": k,
                        "since": human_age(now() - c["since"]), "detail": c.get("detail", "")}
                       for k, c in sorted(self.st["conditions"].items(), key=lambda kc: (-LEVELS[kc[1]["level"]], kc[1]["since"]))]
                      or [{"level": "ok", "title": "🟢 Nothing active", "since": "", "detail": ""}],
            # still going on, but you said to ignore it until it clears (the Inbox shows these folded away)
            "ignored": [{"level": c.get("level", "warning"), "title": f"{ICONS.get(c.get('level'), '•')} {c.get('title', k)}", "key": k,
                         "since": human_age(now() - c.get("since", now())), "detail": c.get("detail", ""),
                         "ignored": human_age(now() - self.st["dismissed"].get(k, now()))}
                        for k, c in sorted(self.st["ignored"].items(), key=lambda kc: -LEVELS.get(kc[1].get("level"), 0)) if k in self.st["dismissed"]],
            "recent": [{"title": f"{ICONS.get(r['level'], '•')} {r['title']}", "time": r["time"],
                        "level": r["level"], "detail": r.get("detail", "")} for r in self.st["recent"][:30]],
            "metrics": self.metrics,
            "delivery": {"discord": bool(self.cfg.get("discord_webhook")), "queued": len(self.st["outbox"])},
            "waiting": waiting_counts(),
        }
        status.update(hub_info())                                     # setup, ports, urls
        checks, at = doctor_findings()
        status["doctor"] = checks; status["doctor_updated"] = datetime.fromtimestamp(at, timezone.utc).isoformat() if at else ""
        os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
        write_json_atomic(STATUS_FILE, status, 0o644)
        # Inbox for the Nova app: same events Discord gets, with exact timestamps.
        write_json_atomic(os.path.join(os.path.dirname(STATUS_FILE), "events.json"),
                          {"updated": iso(), "events": [{"t": r["t"], "time": r["time"], "level": r["level"],
                                                         "title": r["title"], "detail": r.get("detail", ""),
                                                         "category": r.get("category", "")}
                                                        for r in self.st["recent"][:200]]}, 0o644)

    def run(self):
        minute = int(now() // 60)
        smart_due = not self.st["counters"].get("smart") or minute % 30 == 0
        web_due = minute % 5 == 0 or "websites" not in self.st.get("last_metrics", {})
        steps = [] if WINDOWS or MAC else [
            (self.check_last_boot, ()), (self.check_journal, ()), (self.check_docker_events, ()), (self.drain_spool, ()),
            (self.check_temps, ()), (self.check_load_mem, ()), (self.check_disks, ()),
            (self.check_drives, (smart_due,)), (self.check_services, ()),
            (self.check_public, (web_due,)), (self.check_backups, ()),
        ]
        if WINDOWS or MAC:
            if WINDOWS: import winmon as osmon
            else: import macmon as osmon
            steps = []
            for fn, name in osmon.steps(self, smart_due, web_due):
                try: fn.__name__ = name
                except (AttributeError, TypeError): pass
                steps.append((fn, ()))
        for fn, args in steps:
            try: fn(*args)
            except Exception as e:   # one broken check must never stop the others
                self._record("warning", f"Monitor check failed: {getattr(fn, '__name__', 'check')}", repr(e)[:200], "monitor")
        # conditions checked this run that are no longer true → resolved
        self.resolve_unseen(["temp:", "load:", "mem:", "mount:", "dead:", "space:", "inodes:", "drive:", "smart:",
                             "svc:", "ctr:", "web:", "backup:", "sys:"])
        for k in list(self.st["dismissed"]):       # cleared since you dismissed it → alert again next time
            if k not in self.seen_dismissed: self.st["dismissed"].pop(k, None)
        for k in list(self.st["ignored"]):
            if k not in self.st["dismissed"]: self.st["ignored"].pop(k, None)
        # keep metrics that are only refreshed occasionally (e.g. websites every 5 min)
        self.metrics = {**self.st.get("last_metrics", {}), **self.metrics}
        for retired in ("photo_backup",):        # metrics that no longer exist
            self.metrics.pop(retired, None)
        self.st["last_metrics"] = self.metrics
        # Sending must never cost the pass: what happened still goes to the Inbox and is remembered, and what couldn't be
        # sent waits in the outbox. (0.10.0–0.10.2 stopped here on any Discord post, losing that pass's alerts.)
        try: self.deliver()
        except Exception as e:
            self.st["outbox"] = (self.st.get("outbox", []) + self.pushes)[-100:]
            print("couldn't send alerts:", repr(e)[:300], file=sys.stderr, flush=True)
        self.write_status()
        self.st["last_run"] = now()
        write_json_atomic(STATE_FILE, self.st, 0o600)


def cli_notify(argv):
    """nova-alert <level> <title> [detail] — queue an alert from any script."""
    if len(argv) < 2 or argv[0] not in LEVELS:
        print("usage: nova-alert <info|warning|critical> <title> [details]", file=sys.stderr); return 2
    os.makedirs(SPOOL_DIR, exist_ok=True)
    p = f"{SPOOL_DIR}/{time.time_ns()}-{os.getpid()}.json"
    write_json_atomic(p, {"level": argv[0], "title": argv[1], "detail": " ".join(argv[2:]),
                          "category": os.environ.get("NOVA_ALERT_CATEGORY", "script")}, 0o600)
    return 0


def main():
    if os.path.basename(sys.argv[0]) == "nova-alert" or (len(sys.argv) > 1 and sys.argv[1] == "notify"):
        args = sys.argv[1:] if os.path.basename(sys.argv[0]) == "nova-alert" else sys.argv[2:]
        sys.exit(cli_notify(args))
    if not _is_root():
        print("run as administrator" if WINDOWS else "run as root", file=sys.stderr); sys.exit(1)
    if len(sys.argv) > 1 and sys.argv[1] == "loop":       # Windows and macOS: one long-running service instead of a timer — a pass every 20 s
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True); os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
        while True:
            t0 = time.time()
            try:
                with open(LOCK_FILE, "w") as lf:
                    try: _lock(lf)
                    except OSError: pass                  # a command (dismiss, delete…) is running: next time
                    else: Monitor().run()
            except Exception as e: print("pass failed:", repr(e)[:300], flush=True)
            time.sleep(max(3, 20 - (time.time() - t0)))
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True); os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    command = len(sys.argv) > 1 and sys.argv[1] in ("forget-drive", "dismiss", "undismiss", "delete-event", "restore-event", "test")
    with open(LOCK_FILE, "w") as lf:
        if command:                      # a command must not silently do nothing: wait for a running pass
            end = time.time() + 120
            while True:
                try: _lock(lf); break
                except OSError:
                    if time.time() > end: print("busy: a check pass is still running", file=sys.stderr); sys.exit(3)
                    time.sleep(.5)
        else:
            try: _lock(lf)
            except OSError: return       # previous run still going
        if len(sys.argv) > 2 and sys.argv[1] == "delete-event":
            # Swiped away in the Inbox. "all" clears the history; otherwise the event's timestamp(s).
            m = Monitor(); before = len(m.st["recent"])
            if sys.argv[2] == "all": gone, m.st["recent"] = m.st["recent"], []
            else:
                ts = [float(x) for x in sys.argv[2].split(",")[:200]]
                hit = lambda r: any(abs(r["t"] - t) < 0.000005 for t in ts)
                gone = [r for r in m.st["recent"] if hit(r)]; m.st["recent"] = [r for r in m.st["recent"] if not hit(r)]
            archive_append(gone, archived=True)              # archived, not destroyed: Inbox → Archive
            m.first_run = False; m.metrics = m.st.get("last_metrics", {}); m.write_status()
            write_json_atomic(STATE_FILE, m.st, 0o600)
            print(json.dumps({"ok": True, "deleted": before - len(m.st["recent"])}))
            return
        if len(sys.argv) > 2 and sys.argv[1] == "restore-event":
            # Back from the Archive into the Inbox (the newest 200 stay in the Inbox, as always).
            ts = [float(x) for x in sys.argv[2].split(",")[:200]]
            hit = lambda r: any(abs(r.get("t", 0) - t) < 0.000005 for t in ts)
            keep, back = [], []
            try:
                for line in open(ARCHIVE):
                    try: r = json.loads(line)
                    except ValueError: keep.append(line); continue
                    (back if hit(r) and not any(abs(b["t"] - r["t"]) < 0.000005 for b in back) else keep).append(r if hit(r) else line)
            except FileNotFoundError: pass
            m = Monitor()
            have = {round(r["t"], 6) for r in m.st["recent"]}
            for r in back:
                r.pop("archived", None)
                if round(r["t"], 6) not in have: m.st["recent"].append({k: r.get(k, "") for k in ("t", "time", "level", "title", "detail", "category")})
            m.st["recent"].sort(key=lambda r: -r["t"])
            archive_append(m.st["recent"][200:]); del m.st["recent"][200:]
            tmp = ARCHIVE + ".tmp"
            with open(tmp, "w") as f: f.writelines(x if isinstance(x, str) else json.dumps(x) + "\n" for x in keep)
            os.chmod(tmp, 0o644); os.replace(tmp, ARCHIVE)
            m.first_run = False; m.metrics = m.st.get("last_metrics", {}); m.write_status()
            write_json_atomic(STATE_FILE, m.st, 0o600)
            print(json.dumps({"ok": True, "restored": len(back)}))
            return
        if len(sys.argv) > 2 and sys.argv[1] == "dismiss":
            key = sys.argv[2]
            if not re.fullmatch(r"[a-z]+:[\w./:@+-]{1,200}", key): print("bad key", file=sys.stderr); sys.exit(2)
            m = Monitor(); c = m.st["conditions"].pop(key, None)
            if key.startswith("drive:"):       # a drive removed on purpose: forget it completely
                serial = key[6:]
                for d in ("drives", "smart", "smart_baseline"): m.st["counters"].get(d, {}).pop(serial, None)
                # …and its light comes off the server picture right away (not at the next check)
                lm = m.st.get("last_metrics") or {}
                if isinstance(lm.get("drive_states"), list): lm["drive_states"] = [x for x in lm["drive_states"] if x.get("serial") != serial]
                m.st.setdefault("forgotten_drives", {})[serial] = now()
            else:
                m.st["dismissed"][key] = now()
                if c: m.st["ignored"][key] = {k: c.get(k) for k in ("level", "title", "detail", "since")}
            if c: m._record("info", f"Dismissed: {c['title']}", "From the Nova app. It will alert again if it comes back after clearing." if not key.startswith("drive:") else "From the Nova app: removed on purpose.", "condition")
            m.first_run = False; m.metrics = m.st.get("last_metrics", {}); m.write_status()
            write_json_atomic(STATE_FILE, m.st, 0o600)
            print(json.dumps({"ok": True, "dismissed": key, "found": bool(c)}))
            return
        if len(sys.argv) > 2 and sys.argv[1] == "undismiss":
            # Stop ignoring: it's an active alert again right away (no second notification for it)
            key = sys.argv[2]
            if not re.fullmatch(r"[a-z]+:[\w./:@+-]{1,200}", key): print("bad key", file=sys.stderr); sys.exit(2)
            m = Monitor(); was = m.st["dismissed"].pop(key, None); ig = m.st["ignored"].pop(key, None)
            if ig and ig.get("title"):
                m.st["conditions"][key] = {"level": ig.get("level") or "warning", "title": ig["title"], "detail": ig.get("detail", ""),
                                           "since": ig.get("since") or now(), "last_push": now()}
                m._record("info", f"Not ignored anymore: {ig['title']}", "From the Nova app.", "condition")
            m.first_run = False; m.metrics = m.st.get("last_metrics", {}); m.write_status()
            write_json_atomic(STATE_FILE, m.st, 0o600)
            print(json.dumps({"ok": True, "undismissed": key, "found": was is not None}))
            return
        if len(sys.argv) > 2 and sys.argv[1] == "forget-drive":
            # A drive you removed on purpose: stop reporting it as missing.
            st = load_json(STATE_FILE, {})
            gone = [k for k in list(st.get("counters", {}).get("drives", {})) if sys.argv[2] in (k, st["counters"]["drives"][k].get("name"))]
            for k in gone:
                st["counters"]["drives"].pop(k, None); st["counters"].get("smart", {}).pop(k, None)
                st["counters"].get("smart_baseline", {}).pop(k, None); st.get("conditions", {}).pop(f"drive:{k}", None)
            write_json_atomic(STATE_FILE, st, 0o600)
            print("forgot:", gone or "nothing matched (give a serial or a name like sdc)")
            return
        if len(sys.argv) > 1 and sys.argv[1] == "test":
            m = Monitor()
            m.event("info", "Test alert from Nova", "If you can read this, alerts reach your phone. 🎉", "test")
            m.first_run = False
            m.deliver(); m.write_status()
            write_json_atomic(STATE_FILE, m.st, 0o600)
            print("queued/sent:", "discord" if m.cfg.get("discord_webhook") else "no webhook configured — shown on Homepage only")
            return
        Monitor().run()


if __name__ == "__main__":
    main()
