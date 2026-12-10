#!/usr/bin/python3 -I
"""
nova-api helper — the ONLY privileged code the Nova app can reach.
Runs as root via one sudoers rule; the API itself runs as the unprivileged `nova-api` user.

Every verb is hard-coded below. Arguments are validated against live state (container names
must exist and be compose-managed, store items / programs must be in the server-side catalog,
drives are addressed by serial and protected mounts refuse). No shell, no caller-supplied paths
or commands. Output is one JSON object on stdout.
"""
import base64, glob, json, os, re, secrets, shutil, socket, string, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import safeio  # noqa: E402  (writes into nova-api's folders without following symlinks)
import plat    # noqa: E402  (which OS this is; plat.p() maps these Linux paths on Windows)

STORE = os.path.join(os.path.dirname(os.path.realpath(__file__)), "store")
UNMOUNTED = "/run/nova-unmounted.json"           # intentionally unmounted (monitor stays quiet)
SITE = {}
try: SITE = json.load(open(plat.p("/etc/nova-api/config.json")))
except Exception: pass
# SSH (below, and winhost.py on Windows, which runs before the rest of this file): a Nova device id, and what its key may do
DEV_RE = r"[A-Za-z0-9_-]{8,40}"
SSH_OPTS = "no-port-forwarding,no-agent-forwarding,no-X11-forwarding"
# Site-specific storage layout (config.json); defaults are safe for any machine.
PROTECTED_MOUNTS = set(SITE.get("protected_mounts", ["/", "/boot", "/boot/efi"])) | {"/", "/boot", "/boot/efi"}
PROTECTED_PREFIXES = tuple(SITE.get("protected_prefixes", []))
BACKUP_MOUNT = SITE.get("backup_mount", "")
NAME_RE = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"


def out(obj, code=0):
    print(json.dumps(obj)); sys.exit(code)

def fail(msg, code=1): out({"ok": False, "error": msg}, code)

def run(cmd, timeout=120, **kw):
    try: r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, **kw)
    except FileNotFoundError: return 127, "", f"{cmd[0]} isn't installed"     # e.g. no Docker on this server
    return r.returncode, r.stdout, r.stderr

def _tool(*paths):
    return next((p for p in paths if os.path.exists(p)), None)

def notify(level, title, detail=""):
    """Queue an alert (Inbox, phones, Discord). Never fails the action if alerts aren't set up."""
    t = _tool("/usr/sbin/nova-alert", "/usr/local/bin/nova-alert")
    if t:
        try: run([t, level, title, detail])
        except Exception: pass

def changelog(msg):
    """A line in the server's change log (nova-log if installed, else /var/log/nova-api/changes.log)."""
    t = _tool("/usr/local/bin/nova-log", "/usr/bin/nova-log")
    try:
        if t: run([t, "app", msg]); return
        safeio.append("/var/log/nova-api/changes.log", time.strftime("%Y-%m-%d %H:%M ") + msg + "\n")
    except Exception: pass

def load_json(p, d):
    try: return json.load(open(p))
    except Exception: return d

# ── containers ───────────────────────────────────────────────────────────────
def docker_get(path, timeout=30):
    """Ask Docker over its own socket instead of starting the `docker` program (the same few lines as in the monitor,
    nova_alerts.py: listing containers happens every few seconds while an app is open, and starting two programs for it
    cost more than the answer). → the answer's bytes, or None: no socket here (Windows), no Docker, or an odd answer —
    the caller then starts the program."""
    if not hasattr(socket, "AF_UNIX"): return None
    host = os.environ.get("DOCKER_HOST", "")
    sock = host[len("unix://"):] if host.startswith("unix://") else "/var/run/docker.sock"
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(timeout)
        try:
            s.connect(sock)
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

def inspect_all():
    """Every Compose container, as `docker inspect` describes it."""
    cs = None
    raw = docker_get("/containers/json?all=1")
    if raw is not None:
        try:
            cs = []
            for c in json.loads(raw):
                one = docker_get(f"/containers/{c['Id']}/json")
                if one is None: raise ValueError("gone meanwhile")
                cs.append(json.loads(one))
        except (ValueError, KeyError, TypeError): cs = None
    if cs is None:
        rc, ids, _ = run(["docker", "ps", "-aq"])
        if rc != 0 or not ids.strip(): return []
        rc, js, _ = run(["docker", "inspect"] + ids.split())
        cs = json.loads(js or "[]")
    return [c for c in cs if "com.docker.compose.project" in (c["Config"].get("Labels") or {})]

def stopped_on_purpose(c):
    """Stopped by someone, not broken: Docker never gives up restarting an "always" / "unless-stopped" container, so one
    of those that has exited and isn't restarting was stopped by hand (docker stop, Nova's Stop). Nova's Force stop
    takes the restart policy away and remembers it in force-stopped.json — that's on purpose too."""
    st, pol = c["State"], c["HostConfig"]["RestartPolicy"]["Name"]
    if st["Status"] not in ("exited", "created") or st.get("Restarting") or st.get("OOMKilled"): return False
    if pol in ("always", "unless-stopped"): return True
    return c["Name"].lstrip("/") in load_json(plat.p("/var/lib/nova-api/force-stopped.json"), {})

def _since(ts):
    """Seconds since a Docker timestamp (2026-10-21T04:51:08.52Z), or None."""
    try:
        import datetime
        t = datetime.datetime.fromisoformat(ts[:19]).replace(tzinfo=datetime.timezone.utc)
        return max(0, int(time.time() - t.timestamp())) if t.year > 1 else None
    except (ValueError, TypeError): return None

def _published(c):
    """Published ports, like docker ps: [{"host_ip", "host", "container", "proto"}]."""
    out, seen = [], set()
    for k, v in ((c.get("NetworkSettings") or {}).get("Ports") or {}).items():
        cport, _, proto = k.partition("/")
        for b in v or []:
            key = (b.get("HostPort"), cport, proto)
            if key in seen: continue                      # (IPv4 and IPv6 bindings of the same port)
            seen.add(key); out.append({"host_ip": b.get("HostIp") or "0.0.0.0", "host": b.get("HostPort", ""), "container": cport, "proto": proto or "tcp"})
    return sorted(out, key=lambda p: (int(p["host"]) if str(p["host"]).isdigit() else 0))

def summary(c):
    lab = c["Config"].get("Labels") or {}
    st = c["State"]
    return {"name": c["Name"].lstrip("/"), "stack": lab["com.docker.compose.project"],
            "id": c["Id"][:12], "ports": _published(c), "network": (c.get("HostConfig") or {}).get("NetworkMode", ""),
            "up_s": _since(st.get("StartedAt", "")) if st.get("Status") == "running" else None,
            "exited_s": _since(st.get("FinishedAt", "")) if st.get("Status") in ("exited", "dead") else None,
            "exit_code": st.get("ExitCode") if st.get("Status") in ("exited", "dead") else None,
            "service": lab.get("com.docker.compose.service", ""),
            "image": c["Config"]["Image"].split("@")[0], "state": c["State"]["Status"],
            "health": (c["State"].get("Health") or {}).get("Status", ""), "stopped": stopped_on_purpose(c),
            "started": c["State"].get("StartedAt", "")[:19],
            "store": os.path.exists(os.path.join(plat.p("/opt"), lab['com.docker.compose.project'], ".nova-store")),
            "custom": os.path.exists(os.path.join(plat.p("/opt"), lab['com.docker.compose.project'], ".nova-custom"))}

def find(name):
    if not re.fullmatch(NAME_RE, name or ""): fail("bad name", 2)
    for c in inspect_all():
        if c["Name"].lstrip("/") == name: return c
    fail("unknown container", 2)

SECRETISH = re.compile(r"PASS|SECRET|TOKEN|KEY|PWD|AUTH|CREDENTIAL", re.I)

def info(c):
    s = summary(c)
    hc = c["HostConfig"]
    ports = []
    for k, v in (c["NetworkSettings"].get("Ports") or {}).items():
        for b in v or []: ports.append(f"{b.get('HostIp') or '0.0.0.0'}:{b.get('HostPort')} → {k}")
    env = []
    for e in c["Config"].get("Env") or []:
        k, _, v = e.partition("=")
        if k in ("PATH", "HOME", "HOSTNAME", "LANG", "TERM") or k.startswith(("GPG_", "PYTHON")): continue
        env.append({"key": k, "value": "••••••" if SECRETISH.search(k) else v[:120]})
    mounts = [{"source": m.get("Source", m.get("Name", "")), "target": m["Destination"], "rw": m.get("RW", True)}
              for m in c.get("Mounts", [])]
    rc, st, _ = run(["docker", "stats", "--no-stream", "--format", "{{json .}}", s["name"]], timeout=20)
    try: stats = json.loads(st.strip() or "{}")
    except Exception: stats = {}
    lab = c["Config"].get("Labels") or {}
    # where it listens: with its own network, the published ports; on the server's own network (host mode) nothing is
    # published, so look at what its processes listen on — that's how you reach it (e.g. Home Assistant on 8123)
    listening = []
    if hc.get("NetworkMode") == "host" and c["State"].get("Status") == "running":
        rc, top, _ = run(["docker", "top", s["name"], "-eo", "pid"], timeout=15)
        pids = {l.strip() for l in top.splitlines()[1:] if l.strip().isdigit()}
        rc, ss, _ = run(["ss", "-H", "-ltnp"], timeout=15)
        for line in ss.splitlines():
            m = re.search(r"\s(\S+):(\d+)\s+\S+\s+users:\((.*)\)$", line.rstrip())
            if m and set(re.findall(r"pid=(\d+)", m.group(3))) & pids and not m.group(1).startswith(("127.", "[::1]")):
                listening.append(int(m.group(2)))
    nets = {n: (v or {}).get("IPAddress", "") for n, v in ((c.get("NetworkSettings") or {}).get("Networks") or {}).items()}
    cfg = c.get("Config") or {}
    s.update({"published": s["ports"], "listening": sorted(set(listening))[:20], "networks": nets,
              "command": " ".join([c.get("Path", "")] + list(c.get("Args") or []))[:300],
              "compose_file": (lab.get("com.docker.compose.project.config_files") or "").split(",")[0],
              "compose_files": len([f for f in (lab.get("com.docker.compose.project.config_files") or "").split(",") if f]),
              "image_id": (c.get("Image") or "")[7:19], "user": cfg.get("User", ""), "workdir": cfg.get("WorkingDir", ""),
              "exposed": sorted((cfg.get("ExposedPorts") or {}).keys())[:20]})
    s.update({"created": c["Created"][:19], "restart_policy": hc["RestartPolicy"]["Name"] or "no",
              "privileged": hc.get("Privileged", False), "network": hc.get("NetworkMode", ""),
              "ports": ports, "env": env[:60], "mounts": mounts[:30],
              "compose_dir": lab.get("com.docker.compose.project.working_dir", ""),
              "cpu": stats.get("CPUPerc", ""), "mem": stats.get("MemUsage", ""), "net": stats.get("NetIO", ""),
              "pids": stats.get("PIDs", ""), "restarts": c.get("RestartCount", 0)})
    return s

# ── store ────────────────────────────────────────────────────────────────────
def catalog():
    items = {}
    for p in sorted(glob.glob(f"{STORE}/docker/*.json")):
        t = json.load(open(p)); items[t["id"]] = t
    return items

def port_free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try: s.bind(("0.0.0.0", port)); return True
        except OSError: return False

def programs():
    return {p["pkg"]: p for p in load_json(f"{STORE}/{'programs-windows' if plat.WINDOWS else 'programs'}.json", [])}

# ── drives ───────────────────────────────────────────────────────────────────
ROLES = {"/": "Boot drive", **SITE.get("drive_roles", {})}

def disks():
    rc, js, _ = run(["lsblk", "-J", "-b", "-o", "NAME,SIZE,MODEL,SERIAL,TRAN,TYPE,MOUNTPOINTS,FSTYPE,LABEL,UUID,ROTA"])
    smart = load_json("/var/lib/nova-alerts/state.json", {}).get("counters", {}).get("smart", {})
    res = []
    for d in json.loads(js).get("blockdevices", []):
        if d.get("type") != "disk" or d["name"].startswith(("loop", "zram")): continue
        mps = []
        for part in [d] + d.get("children", []):
            mps += [m for m in (part.get("mountpoints") or []) if m]
        usage = []
        for m in mps:
            if m == "[SWAP]": continue
            try:
                st = os.statvfs(m); tot = st.f_blocks * st.f_frsize; free = st.f_bavail * st.f_frsize
                usage.append({"mount": m, "total": tot, "used": tot - free, "free": free})
            except Exception: pass
        sm = smart.get(d.get("serial") or d["name"], {})
        role = next((ROLES[m] for m in mps if m in ROLES), "Not in use" if not mps else "Other")
        protected = any(m in PROTECTED_MOUNTS or (PROTECTED_PREFIXES and m.startswith(PROTECTED_PREFIXES)) or m == "[SWAP]" for m in mps)
        res.append({"name": d["name"], "serial": d.get("serial") or d["name"], "model": (d.get("model") or "").strip(),
                    "size": d["size"], "bus": d.get("tran") or "", "ssd": not d.get("rota"),
                    "role": role, "mounts": [m for m in mps if m != "[SWAP]"],
                    # the drive's main filesystem first ("/", else the biggest) — not a small /boot/efi partition
                    "usage": sorted(usage, key=lambda u: (u["mount"] != "/", -u["total"])),
                    "protected": protected, "temp": sm.get("temp"), "smart_passed": sm.get("passed"),
                    "realloc": sm.get("realloc"), "pending": sm.get("pending"), "uncorrect": sm.get("uncorrect"),
                    "life": sm.get("life"), "hours": sm.get("hours"), "health": _health(sm, not d.get("rota")), "worn": _health(sm, False, True),
                    "crc": sm.get("crc"), "sector": _sector_size(d["name"])})
    return res

def disk_by_serial(serial):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", serial or ""): fail("bad serial", 2)
    for d in disks():
        if d["serial"] == serial: return d
    fail("no such drive", 2)

def set_unmounted(mounts, add):
    cur = set(load_json(UNMOUNTED, []))
    cur = cur | set(mounts) if add else cur - set(mounts)
    with open(UNMOUNTED, "w") as f: json.dump(sorted(cur), f)

# ── dispatch ─────────────────────────────────────────────────────────────────
argv = sys.argv[1:]
if not argv: fail("no verb", 2)
verb, args = argv[0], argv[1:]

if not plat.LINUX:                  # Windows and macOS do drives, processes, power… their own way (winhost.py, machost.py); what's the same everywhere carries on below
    plat.host().verb(verb, args, sys.modules[__name__])

if verb == "containers-stats" and not args:
    # CPU and memory of every running container, for the Containers list (one docker call for all of them)
    rc, st, _ = run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=30)
    stats_by_name = {}
    for line in (st or "").splitlines():
        try: d = json.loads(line)
        except ValueError: continue
        name = d.get("Name", "")
        if not re.fullmatch(NAME_RE, name or ""): continue
        try: cpu = float(str(d.get("CPUPerc", "0")).rstrip("%") or 0)
        except ValueError: cpu = 0.0
        try: memp = float(str(d.get("MemPerc", "0")).rstrip("%") or 0)
        except ValueError: memp = 0.0
        stats_by_name[name] = {"cpu": round(cpu, 1), "mem": str(d.get("MemUsage", "")).split("/")[0].strip()[:20], "mem_pct": round(memp, 1)}
    out({"stats": stats_by_name, "t": int(time.time())})

if verb == "containers" and not args:
    out({"containers": sorted([summary(c) for c in inspect_all()], key=lambda x: (x["stack"], x["name"]))})

if verb == "container" and len(args) == 2:
    action, name = args
    if action not in ("start", "stop", "restart"): fail("bad action", 2)
    find(name)
    rc, so, se = run(["docker", action, name], timeout=180)
    if rc == 0 and action in ("start", "restart"):            # force-stopped earlier: give it its automatic restarts back
        held = load_json(plat.p("/var/lib/nova-api/force-stopped.json"), {})
        if name in held:
            if held[name] in ("always", "unless-stopped", "on-failure"): run(["docker", "update", "--restart", held[name], name], timeout=30)
            held.pop(name)
            safeio.write_json(plat.p("/var/lib/nova-api/force-stopped.json"), held, 0o644)
    if rc == 0:
        notify("info", f"App: {action} {name}", "Done from the Nova app.")
        changelog(f"{action} container {name} (from the Nova app)")
    out({"ok": rc == 0, "error": se.strip()[:200] if rc else ""}, 0 if rc == 0 else 1)

def rollback_tag(name): return f"nova-rollback/{re.sub(r'[^a-z0-9_.-]', '-', name.lower())}:previous"

if verb == "container-fix" and len(args) == 2:
    # Troubleshooting a container that won't stay up: force stop, recreate, or go back to the previous image.
    action, name = args
    c = find(name); lab = c["Config"]["Labels"] or {}; wd = lab.get("com.docker.compose.project.working_dir", ""); svc = lab.get("com.docker.compose.service", "")
    compose = wd.startswith("/") and os.path.isdir(wd) and re.fullmatch(NAME_RE, svc or "")
    if action == "kill":
        # stop it for good: no more automatic restarts until you start it again
        pol = (c["HostConfig"].get("RestartPolicy") or {}).get("Name") or "no"
        held = load_json(plat.p("/var/lib/nova-api/force-stopped.json"), {}); held[name] = pol
        safeio.write_json(plat.p("/var/lib/nova-api/force-stopped.json"), held, 0o644)
        run(["docker", "update", "--restart", "no", name], timeout=30)
        rc, so, se = run(["docker", "kill", name], timeout=60)
        if rc != 0 and "is not running" not in se: rc, so, se = run(["docker", "stop", "-t", "2", name], timeout=60)
        changelog(f"Force-stopped {name} and turned off its automatic restarts (from the Nova app)")
        out({"ok": True, "note": "Stopped. Automatic restarts are off until you start it again."})
    if not compose: fail("this container wasn't started from a Compose file, so Nova can't rebuild it")
    if action == "recreate":
        rc, so, se = run(["docker", "compose", "up", "-d", "--force-recreate", "--pull", "never", svc], timeout=600, cwd=wd)
        if rc != 0: fail("couldn't recreate it: " + se.strip()[-300:])
        changelog(f"Recreated {name} (from the Nova app)"); out({"ok": True})
    if action == "rollback":
        import labs
        keep = rollback_tag(name); prev = labs.previous_image(c)
        if not prev: fail("there's no earlier version of it on this server")
        run(["docker", "tag", prev, keep], timeout=30)
        run(["docker", "tag", c["Image"], keep + "-undo"], timeout=30)        # so this can be undone too
        rc, _, se = run(["docker", "tag", keep, c["Config"]["Image"]], timeout=30)
        if rc != 0: fail("couldn't switch the image: " + se.strip()[-200:])
        rc, so, se = run(["docker", "compose", "up", "-d", "--pull", "never", svc], timeout=600, cwd=wd)
        if rc != 0: fail("couldn't restart it on the previous version: " + se.strip()[-300:])
        changelog(f"Rolled {name} back to its previous image (from the Nova app)"); notify("info", f"{name} rolled back", "Back on the version from before its last update.")
        out({"ok": True})
    fail("bad action", 2)

if verb == "container-diagnose" and len(args) == 1:
    c = find(args[0]); st = c["State"]; name = c["Name"].lstrip("/")
    rc, so, se = run(["docker", "logs", "--tail", "60", name], timeout=30)
    lines = [l for l in re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", so + se).splitlines() if l.strip()]
    errs = [l for l in lines if re.search(r"error|fatal|panic|exception|denied|refused|not found|failed|cannot|can't|unable|invalid|missing", l, re.I)]
    import labs; prev = labs.previous_image(c)
    lab = c["Config"]["Labels"] or {}
    out({"name": name, "status": st.get("Status"), "restarting": st.get("Restarting", False), "restart_count": c.get("RestartCount", 0),
         "exit_code": st.get("ExitCode"), "error": st.get("Error", ""), "oom": st.get("OOMKilled", False), "started": st.get("StartedAt", "")[:19], "finished": st.get("FinishedAt", "")[:19],
         "last_error": (errs or lines)[-1][:400] if (errs or lines) else "", "log_tail": lines[-15:],
         "can_rollback": bool(prev), "compose": bool(lab.get("com.docker.compose.project.working_dir")),
         "store": os.path.exists(os.path.join(plat.p("/opt"), lab.get('com.docker.compose.project', ''), ".nova-store"))})

if verb == "container-info" and len(args) == 1:
    out(info(find(args[0])))

if verb == "container-logs" and len(args) == 2:
    c = find(args[0]); n = max(10, min(2000, int(args[1]) if args[1].isdigit() else 200))
    rc, so, se = run(["docker", "logs", "--tail", str(n), "--timestamps", c["Name"].lstrip("/")], timeout=30)
    text = (so + se)[-200_000:]
    out({"ok": True, "lines": [l for l in re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).splitlines()][-n:]})

if verb == "container-update" and len(args) == 1:
    c = find(args[0]); lab = c["Config"]["Labels"]; wd = lab.get("com.docker.compose.project.working_dir", "")
    svc = lab.get("com.docker.compose.service", "")
    if not (wd.startswith("/opt/") and os.path.isdir(wd) and re.fullmatch(NAME_RE, svc)): fail("can't find its compose stack")
    rc, so, se = run(["docker", "compose", "pull", svc], timeout=1800, cwd=wd)
    if rc != 0: fail("pull failed: " + se.strip()[-300:])
    rc, so, se = run(["docker", "compose", "up", "-d", svc], timeout=600, cwd=wd)
    if rc == 0:
        changelog(f"Updated container {args[0]} to the newest image (from the Nova app)")
        notify("info", f"App: updated {args[0]}", "Pulled the newest image and recreated it.")
    out({"ok": rc == 0, "error": se.strip()[-300:] if rc else ""}, 0 if rc == 0 else 1)

def _compose_of(name):
    c = find(name); lab = c["Config"].get("Labels") or {}
    files = [f for f in (lab.get("com.docker.compose.project.config_files") or "").split(",") if f]
    wd = lab.get("com.docker.compose.project.working_dir", "")
    if len(files) != 1 or not os.path.isfile(files[0]) or not wd.startswith("/"):
        fail("this container isn't from a single Compose file Nova can find, so it can't be edited here")
    f = os.path.realpath(files[0])
    if not f.startswith(("/opt/", "/srv/", "/home/", "/root/", "/var/lib/", "/etc/")) or not f.endswith((".yml", ".yaml")):
        fail("Nova only edits Compose files in the usual places")
    return c, f, wd, lab.get("com.docker.compose.project", "")

if verb == "compose-get" and len(args) == 1:
    c, f, wd, proj = _compose_of(args[0])
    st_ = os.stat(f)
    backups = sorted(glob.glob(f + ".nova-backup-*"))
    out({"file": f, "text": open(f, encoding="utf-8", errors="replace").read()[:256 * 1024], "mtime": int(st_.st_mtime),
         "backup": os.path.basename(backups[-1]) if backups else "", "project": proj})

if verb == "compose-set" and len(args) == 1:
    c, f, wd, proj = _compose_of(args[0])
    try: d = json.loads(sys.stdin.buffer.read(300 * 1024) or b"{}")
    except ValueError: fail("bad request", 2)
    text, mt = str(d.get("text", "")), d.get("mtime")
    if not text.strip() or len(text) > 256 * 1024 or "\x00" in text: fail("that isn't a Compose file", 2)
    if mt is not None and int(os.stat(f).st_mtime) != int(mt): fail("the file changed since you opened it — open it again")
    # docker compose checks the new file first (with the project's own folder, so its .env and relative paths count)
    chk = os.path.join(os.path.dirname(f), f".nova-check-{os.getpid()}.yml")
    with open(chk, "w", encoding="utf-8") as fh: fh.write(text)
    try:
        rc, so, se = run(["docker", "compose", "-p", proj, "--project-directory", wd, "-f", chk, "config", "-q"], timeout=60, cwd=wd)
    finally: os.remove(chk)
    if rc != 0: fail("Docker Compose says: " + (se or so).strip()[-500:])
    bak = f"{f}.nova-backup-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(f, bak)
    with open(f + ".nova-tmp", "w", encoding="utf-8") as fh: fh.write(text)
    st_ = os.stat(f); os.chown(f + ".nova-tmp", st_.st_uid, st_.st_gid); os.chmod(f + ".nova-tmp", st_.st_mode & 0o777)
    os.replace(f + ".nova-tmp", f)
    rc, so, se = run(["docker", "compose", "-p", proj, "-f", f, "up", "-d", "--remove-orphans"], timeout=600, cwd=wd)
    changelog(f"Edited the Compose file of {proj} ({f}) from the Nova app; backup {os.path.basename(bak)}")
    if rc != 0: out({"ok": False, "applied": False, "backup": os.path.basename(bak), "error": "saved, but starting it failed: " + (se or so).strip()[-400:]}, 1)
    out({"ok": True, "backup": os.path.basename(bak), "output": (se or so).strip()[-600:]})

if verb == "compose-undo" and len(args) == 1:
    c, f, wd, proj = _compose_of(args[0])
    backups = sorted(glob.glob(f + ".nova-backup-*"))
    if not backups: fail("there's no earlier version to go back to")
    shutil.copy2(f, f"{f}.nova-undone-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(backups[-1], f); os.remove(backups[-1])
    rc, so, se = run(["docker", "compose", "-p", proj, "-f", f, "up", "-d", "--remove-orphans"], timeout=600, cwd=wd)
    changelog(f"Put back the previous Compose file of {proj} ({os.path.basename(backups[-1])}) from the Nova app")
    out({"ok": rc == 0, "restored": os.path.basename(backups[-1]), "error": "" if rc == 0 else (se or so).strip()[-400:]}, 0 if rc == 0 else 1)

if verb == "container-policy" and len(args) == 2:
    c = find(args[0]); pol = args[1]
    if pol not in ("no", "always", "unless-stopped", "on-failure"): fail("bad policy", 2)
    rc, so, se = run(["docker", "update", "--restart", pol, args[0]])
    if rc == 0: changelog(f"Restart policy of {args[0]} → {pol} (from the Nova app)")
    out({"ok": rc == 0, "error": se.strip()[:200]}, 0 if rc == 0 else 1)

if verb == "shell" and len(args) == 1:
    # Long-lived: stdin/stdout are wired to the API, which streams them to the app.
    c = find(args[0]); name = c["Name"].lstrip("/")
    if c["State"]["Status"] != "running": fail("container isn't running")
    os.execvp("docker", ["docker", "exec", "-i", "-e", "TERM=dumb", "-e", "PS1=\\u@\\h:\\w\\$ ", name, "sh", "-c",
                         "if command -v bash >/dev/null 2>&1; then exec bash -i 2>&1; else exec sh -i 2>&1; fi"])

PEOPLE_FROM = 501 if plat.MAC else 1000          # the first user id that is a person's account, not the system's

def shell_user():
    """Whose account the server terminal, file manager and command apps use: config "shell_user",
    else the only person account on the machine (uid 1000+ with a login shell). Never root."""
    import pwd
    want = SITE.get("shell_user", "") or SITE.get("ssh_user", "")      # (setup asks for the latter: "Account the app's Terminal signs in as")
    if want:
        try: u = pwd.getpwnam(want)
        except KeyError: return None
        return u if u.pw_uid >= PEOPLE_FROM else None
    ok = set(l.strip() for l in open("/etc/shells") if l.startswith("/")) if os.path.exists("/etc/shells") else {"/bin/bash", "/bin/sh"}
    people = [u for u in pwd.getpwall() if PEOPLE_FROM <= u.pw_uid < 60000 and u.pw_shell in ok]
    return people[0] if len(people) == 1 else None

# ── the file manager: as your normal account (files.py) ──
def _win_files_account():
    """Windows: whose files (winhost.ssh_account: ssh_user, else whoever is signed in). PowerShell takes a second or two,
    so the answer is kept 10 minutes — every click in the file manager is a new helper process."""
    cache = plat.p("/var/lib/nova-api/files-account.json"); want = str(SITE.get("ssh_user") or "")
    c = load_json(cache, {})
    if c.get("want") == want and time.time() - c.get("t", 0) < 600 and c.get("home"): return c
    import winhost
    a = winhost.ssh_account(SITE)
    if not a or not a.get("home"): return None
    c = {"want": want, "t": time.time(), "user": a["user"], "home": a["home"]}
    try:
        with open(cache, "w") as f: json.dump(c, f)
    except OSError: pass
    return c

def _files_user():
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import files
    if SITE.get("file_manager", True) is False: fail("the file manager is turned off (file_manager in /etc/nova-api/config.json)")
    if plat.WINDOWS:                    # no dropping to the account there: files.py keeps to what it may touch (allowed())
        import types
        a = _win_files_account()
        if not a: fail("Nova couldn't tell which Windows account to use — sign in to the PC, or set ssh_user in Nova's config")
        return files, types.SimpleNamespace(pw_name=a["user"], pw_dir=files.to_ui(a["home"]))
    u = shell_user()
    if not u: fail("this server has several accounts — pick yours in sudo nova setup (“Account the app's Terminal signs in as”)")
    files.drop(u); return files, u

if verb in ("files", "files-data") and len(args) == 1:
    try: a = json.loads(args[0])
    except ValueError: fail("bad request", 2)
    files, u = _files_user()
    try:
        if verb == "files": fn = files.OPS.get(str(a.get("op"))) or fail("unknown operation", 2); out(fn(a, u.pw_dir))
        else:
            fn = files.DATA_OPS.get(str(a.get("op"))) or fail("unknown operation", 2)
            out(fn(a, u.pw_dir, sys.stdin.buffer.read(6 * 1024 * 1024)))
    except (ValueError, OSError) as e:
        msg = str(e)
        if isinstance(e, PermissionError): msg = "you don't have permission to do that there"
        elif isinstance(e, FileNotFoundError): msg = "it isn't there any more"
        elif isinstance(e, IsADirectoryError): msg = "that's a folder"
        elif isinstance(e, OSError) and not isinstance(e, ValueError): msg = (e.strerror or msg)
        fail(msg)

if verb == "files-get" and len(args) == 1:
    # Streaming: a JSON header line, then the file's bytes.
    files, u = _files_user()
    try:
        p = files.norm(args[0], u.pw_dir)
        f = open(p, "rb"); size = os.fstat(f.fileno()).st_size
        if os.path.isdir(p): raise IsADirectoryError
    except Exception as e:
        os.write(1, (json.dumps({"error": "you don't have permission to read that" if isinstance(e, PermissionError) else "can't open that file"}) + "\n").encode()); sys.exit(1)
    import mimetypes
    os.write(1, (json.dumps({"size": size, "name": os.path.basename(p), "mime": mimetypes.guess_type(p)[0] or "application/octet-stream"}) + "\n").encode())
    while True:
        b = f.read(1 << 20)
        if not b: break
        os.write(1, b)
    sys.exit(0)

if verb == "host-shell" and len(args) == 1:
    # Long-lived: a login shell on the server in a real terminal, as a normal user — never root
    # (sudo asks for that user's password as usual). stdin/stdout are wired to the API.
    # Window size arrives in-band as ESC ] 7799 ; COLS ; ROWS BEL and is applied, not passed on.
    import pty, select, fcntl, termios, struct
    if SITE.get("host_shell", True) is False: fail("the server terminal is turned off (host_shell in /etc/nova-api/config.json)")
    u = shell_user()
    if not u: fail("this server has several accounts — pick yours in sudo nova setup (“Account the app's Terminal signs in as”)")
    who = "".join(c for c in args[0] if c.isalnum() or c in " -_.'")[:60] or "a device"
    notify("warning", f"Server terminal opened by {who}", f"A shell as {u.pw_name}. If this wasn't you, remove that device in Users & devices.")
    changelog(f"Server terminal opened as {u.pw_name} from {who}")
    pid, fd = pty.fork()
    if pid == 0:
        if plat.MAC: os.execve("/usr/bin/su", ["su", "-l", u.pw_name], {"TERM": "xterm-256color", "LANG": "en_US.UTF-8", "PATH": "/usr/local/bin:/usr/bin:/bin"})
        os.execve("/usr/sbin/runuser", ["runuser", "-l", u.pw_name],
                  {"TERM": "xterm-256color", "LANG": "C.UTF-8", "PATH": "/usr/local/bin:/usr/bin:/bin"})
    RESIZE = re.compile(rb"\x1b\]7799;(\d{1,4});(\d{1,4})\x07")
    def winsize(cols, rows):
        try: fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(2, min(rows, 500)), max(2, min(cols, 1000)), 0, 0))
        except OSError: pass
    winsize(100, 30)
    try:
        while True:
            r, _, _ = select.select([0, fd], [], [], 60)
            if fd in r:
                try: data = os.read(fd, 65536)
                except OSError: break
                if not data: break
                os.write(1, data)
            if 0 in r:
                data = os.read(0, 65536)
                if not data: break
                for m in RESIZE.finditer(data): winsize(int(m.group(1)), int(m.group(2)))
                data = RESIZE.sub(b"", data)
                if data: os.write(fd, data)
    finally:
        try: os.kill(pid, 1); os.waitpid(pid, 0)
        except OSError: pass
    sys.exit(0)

if verb == "backup-now" and not args and not os.path.exists("/usr/local/bin/nova-backup"):
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import backups, tasks
    started = []
    for j in backups.load_jobs():
        if j.get("enabled", True):
            try: tasks.start("backup-run", {"job": j["id"]}); started.append(j["name"])
            except ValueError: pass
    out({"ok": bool(started), "note": f"Started: {', '.join(started)}" if started else "No backups set up yet — add one in Storage → Backups"})

if verb == "backup-now" and not args:
    rc, so, _ = run(["systemctl", "is-active", "nova-backup.service"])
    if so.strip() in ("active", "activating"): out({"ok": True, "note": "A backup is already running"})
    rc, _, se = run(["systemctl", "start", "--no-block", "nova-backup.service"])
    out({"ok": rc == 0, "error": se.strip()[:200]}, 0 if rc == 0 else 1)

def jobs_status():
    """Home's backup line on servers without a hand-written nova-backup script: from Nova's own jobs."""
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import backups, tasks
    jobs = backups.overview()
    if not jobs: return {"none": True}
    lasts = [j["last"] for j in jobs if j.get("last")]
    st = {"jobs": len(jobs), "sets": {j["name"]: ("ok" if (j.get("last") or {}).get("ok") else "partial" if (j.get("last") or {}).get("partial")
                                       else "failed" if j.get("last") else "never") for j in jobs}}
    if lasts: st["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(max(l["t"] for l in lasts)))
    run_t = next((t for t in tasks.all_tasks() if t["state"] == "running" and t["kind"] == "backup-run"), None)
    st["running"] = bool(run_t)
    if run_t: st["progress"] = {"phase": "copying", "pct": run_t.get("pct", 0), "set": run_t["title"].replace("Backup: ", ""), "rate": run_t.get("note", "")}
    return st

if verb == "backup-status" and not args and not os.path.exists("/usr/local/bin/nova-backup"):
    out(jobs_status())

if verb == "backup-status" and not args:
    st = load_json("/var/lib/nova-backup/backup_status.json", {})
    rc, so, _ = run(["systemctl", "is-active", "nova-backup.service"])
    st["running"] = so.strip() in ("active", "activating")
    st["verify"] = load_json("/var/lib/nova-backup/photos_last_verify.json", {})
    if st["running"]:
        pr = load_json("/var/lib/nova-backup/progress.json", None)
        if pr and time.time() - pr.get("t", 0) < 900: st["progress"] = pr
        else:                     # older script / between steps: say which sets are done, from the log
            done = []
            try:
                lines = open("/var/log/nova-backup.log", errors="replace").read().splitlines()[-400:]
                start = max(i for i, l in enumerate(lines) if "backup start" in l)
                done = [re.search(r"\[(\w+)\]", l)[1] for l in lines[start:] if re.search(r"^\S+ \S+ \[\w+\] ", l)]
                st["started_at"] = lines[start][:16]
            except Exception: pass
            st["progress"] = {"phase": "running", "done": done}
        try:                      # bytes on the backup drive: grows steadily during a full copy
            u = shutil.disk_usage(BACKUP_MOUNT or "/nonexistent"); st["progress"]["drive_used"] = u.used; st["progress"]["drive_total"] = u.total
        except OSError: pass
    out(st)

if verb == "freeup-scan" and not args:                     # what Free up could remove, measured (freeup.py)
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import freeup
    out(freeup.scan())

if verb == "free-ram" and not args:
    def mem(k):
        for l in open("/proc/meminfo"):
            if l.startswith(k + ":"): return int(l.split()[1])
    before = mem("MemFree")      # no sync first: it can block for minutes behind a backup; only clean pages are dropped anyway
    try:
        with open("/proc/sys/vm/drop_caches", "w") as f: f.write("1\n")
    except OSError as e: fail(f"this system doesn't allow dropping the cache ({e.strerror})")
    out({"ok": True, "freed_mb": max(0, (mem("MemFree") - before) // 1024), "available_mb": mem("MemAvailable") // 1024})

if verb == "notify-paired" and len(args) == 1:
    name = "".join(ch for ch in args[0] if ch.isalnum() or ch in " -_")[:40] or "device"
    notify("warning", f"New device paired with the Nova app: {name}",
           f"If this wasn't you, run: sudo nova remove '{name}'")
    changelog(f"New device paired: {name}")
    out({"ok": True})

if verb == "notify-ssh-key" and len(args) == 1:
    name = "".join(c for c in args[0] if c.isprintable())[:60]
    notify("warning", f"SSH access added for {name}", "Its key was installed from the Nova app with fingerprint confirmation. Removing the device in Nova removes the key too.")
    out({"ok": True})

if verb == "notify-revoked" and len(args) == 1 and args[0].isdigit():
    notify("warning", f"Nova app: {args[0]} paired device(s) removed", "Done from the app with fingerprint confirmation.")
    changelog(f"{args[0]} paired device(s) removed from the Nova app")
    out({"ok": True})

NOTIFY_KEYS = {"push_min_level": ("info", "warning", "critical"), "push_logins": bool, "push_usb": bool, "push_usb_drives": bool,
               "discord_paused": bool}
if verb == "get-notify" and not args:
    c = load_json(plat.p("/etc/nova-alerts/config.json"), {}); th = c.get("thresholds") or {}
    out({**{k: c.get(k, {"push_min_level": "info", "push_logins": True, "push_usb": True, "push_usb_drives": True, "discord_paused": False}[k])
            for k in NOTIFY_KEYS},
         "cpu_temp_warn": th.get("cpu_temp_warn", 85), "cpu_temp_crit": th.get("cpu_temp_crit", 95)})
if verb == "set-notify" and len(args) == 2:
    k, v = args
    if k not in NOTIFY_KEYS: fail("unknown setting", 2)
    if NOTIFY_KEYS[k] is bool:
        if v not in ("true", "false"): fail("bad value", 2)
        val = v == "true"
    else:
        if v not in NOTIFY_KEYS[k]: fail("bad value", 2)
        val = v
    p = plat.p("/etc/nova-alerts/config.json"); c = load_json(p, {}); c[k] = val
    tmp = p + ".tmp"; json.dump(c, open(tmp, "w"), indent=2); os.chmod(tmp, 0o600); os.replace(tmp, p)
    out({"ok": True, k: val})

DISCORD_RE = r"https://(discord|discordapp)\.com/api/webhooks/\d{5,25}/[A-Za-z0-9_-]{20,100}"
if verb == "discord-status" and not args:
    w = load_json(plat.p("/etc/nova-alerts/config.json"), {}).get("discord_webhook", "")
    m = re.match(r"https://[^/]+/api/webhooks/(\d+)/", w or "")
    out({"configured": bool(re.fullmatch(DISCORD_RE, w or "")), "hint": f"webhook …{m.group(1)[-4:]}" if m else ""})       # never the secret part

if verb == "discord-set" and len(args) == 1:
    w = args[0].strip()
    if w and not re.fullmatch(DISCORD_RE, w): fail("that isn't a Discord webhook link (Channel → Edit → Integrations → Webhooks → Copy URL)")
    p = plat.p("/etc/nova-alerts/config.json"); c = load_json(p, {}); c["discord_webhook"] = w
    tmp = p + ".tmp"; json.dump(c, open(tmp, "w"), indent=2); os.chmod(tmp, 0o600); os.replace(tmp, p)
    changelog("Discord alerts " + ("set up" if w else "turned off") + " (from the Nova app)")
    out({"ok": True, "configured": bool(w)})

if verb == "discord-test" and not args:
    import urllib.request
    w = load_json(plat.p("/etc/nova-alerts/config.json"), {}).get("discord_webhook", "")
    if not re.fullmatch(DISCORD_RE, w or ""): fail("Discord isn't set up")
    req = urllib.request.Request(w, data=json.dumps({"content": f"✅ Nova on **{socket.gethostname()}** can send alerts to this channel."}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "nova"})
    try: urllib.request.urlopen(req, timeout=15).read(); out({"ok": True})
    except Exception as e: fail(f"Discord said no: {e}")

if verb == "store-list" and not args:
    res = []
    for t in catalog().values():
        if t.get("companion"): continue                                 # set up from the app it belongs to (Who can open it → Share links)
        inst = os.path.exists(f"/opt/{t['id']}/.nova-store")
        state = ""
        if inst:
            rc, so, _ = run(["docker", "compose", "ps", "--format", "{{.State}}"], cwd=f"/opt/{t['id']}", timeout=20)
            state = "running" if "running" in so else "stopped"
        res.append({k: t.get(k) for k in ("id", "name", "description", "category", "icon", "port", "path", "notes", "image", "featured")}
                   | {"installed": inst, "state": state, "port_free": inst or port_free(t["port"])})
    out({"items": res})

if verb == "custom-check" and len(args) == 1:
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import installs
    try: name, d, compose, _ = installs.custom_spec(json.loads(args[0]))
    except ValueError as e: fail(str(e))
    if os.path.exists(d): fail(f"{d} already exists — pick another name")
    out({"ok": True, "compose": compose})

if verb in ("app-fix-check", "app-fix-apply") and len(args) == 1:
    # An app that needs one setting before it works at its public address (appfix.py): Home Assistant, Homepage
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import appfix
    try:
        a = json.loads(args[0])
        if verb == "app-fix-check": out(appfix.check(a.get("app", ""), a.get("host", "")))
        r = appfix.apply(a.get("app", ""), a.get("host", ""))
        if r.get("changed"): changelog(f"{r['app']}: changed one setting so it works at {a.get('host', '')[:253]} (backup kept next to the file; from the Nova app)")
        out(r)
    except (ValueError, OSError) as e: fail(str(e)[:300])

if verb in ("plugin-install", "plugin-remove"):
    # Store → Plugins: write a plugin.json the API downloaded (checked again here), or delete one
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import plugins
    try:
        if verb == "plugin-install" and not args:
            c = plugins.install_root(sys.stdin.buffer.read(64 * 1024 + 1)[:64 * 1024 + 1])
            changelog(f"Plugin installed from the Nova app: {c['name']} {c['version']} ({len(c['apps'])} apps, {len(c['commands'])} tools)"); out({"ok": True, "id": c["id"]})
        if verb == "plugin-remove" and len(args) == 1:
            plugins.remove_root(args[0]); changelog(f"Plugin removed from the Nova app: {args[0][:40]}"); out({"ok": True})
    except (ValueError, OSError, UnicodeDecodeError) as e: fail(str(e)[:300])
    fail("bad plugin request")

if verb.startswith("cf-") and len(args) <= 1:
    # Labs · Cloudflare auto-setup (cfsync.py)
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import cfsync
    try:
        if verb == "cf-status": out(cfsync.status())
        if verb == "cf-token" and args: cfsync.save_token(args[0]); out({"ok": True, **cfsync.status()})
        if verb == "cf-token-show" and not args:                         # Settings → Cloudflare → Show the token (fingerprint first)
            changelog("Cloudflare: the API token was shown in the Nova app"); out({"token": cfsync.token()})
        if verb in ("cf-plan", "cf-apply") and args:
            a = json.loads(args[0]); fn = cfsync.plan if verb == "cf-plan" else cfsync.apply
            r = fn(a.get("host", ""), a.get("service", ""), bool(a.get("no_tls_verify"))) if verb == "cf-plan" else \
                fn(a.get("host", ""), a.get("service", ""), bool(a.get("no_tls_verify")), a.get("mode") or "me", a.get("guests"), a.get("session") or "24h", bool(a.get("allow_public")))
            if verb == "cf-apply": changelog(f"Cloudflare: published {r['host']} → {a.get('service')} behind Access (from the Nova app)")
            out(r)
        if verb == "cf-remove" and args:
            a = json.loads(args[0]) if args[0].startswith("{") else {"host": args[0]}
            r = cfsync.remove(a.get("host", ""), bool(a.get("allow_public"))); changelog(f"Cloudflare: took {a.get('host')} off (from the Nova app)"); out(r)
        if verb == "cf-protect" and args:
            a = json.loads(args[0]) if args[0].startswith("{") else {"host": args[0]}
            r = cfsync.protect(a.get("host", ""), a.get("mode", "me"), a.get("guests"), a.get("session")); changelog(f"Cloudflare: put the existing {r['host']} behind a login ({r['mode']}) (from the Nova app)"); out(r)
        if verb == "cf-access" and args:
            a = json.loads(args[0])
            r = cfsync.set_access(a.get("host", ""), a.get("mode", ""), a.get("guests"), a.get("session") or None, bool(a.get("allow_public")), str(a.get("name") or "")[:60])
            changelog(f"Cloudflare: {r['host']} — who can open it: {r['mode']}" + (f" ({len(r['guests'])} guests)" if r["mode"] == "guests" else "") + " (from the Nova app)"); out(r)
        if verb == "cf-codes" and args:                                  # an address set to "anyone with a code": its codes (never the secrets)
            out(cfsync.codes(json.loads(args[0]).get("host", "")))
        if verb == "cf-code-new" and not args:                           # the request comes on stdin: a password you choose never goes on a command line
            a = json.loads(sys.stdin.read(8192) or "{}")
            r = cfsync.new_code(a.get("host", ""), a.get("kind", "random"), a.get("password"), a.get("label", ""), a.get("expires", "1d"), a.get("by", ""))
            changelog(f"Cloudflare: made an access code ({r['kind']}, {a.get('expires', '1d')}{', ' + r['label'] if r['label'] else ''}) for {a.get('host', '')[:253]} (from the Nova app)"); out(r)
        if verb == "cf-code-revoke" and args:
            a = json.loads(args[0]); r = cfsync.revoke_code(a.get("host", ""), a.get("id", ""))
            changelog(f"Cloudflare: ended {'every access code' if a.get('id') == 'all' else 'an access code'} for {a.get('host', '')[:253]} (from the Nova app)"); out(r)
        if verb == "cf-app-key" and args:                                # a key for the app's own phone app (the secret is shown once, never logged)
            a = json.loads(args[0])
            r = cfsync.app_key(a.get("host", ""))
            changelog(f"Cloudflare: made an app key (service token) for {r['host']} (from the Nova app)"); out(r)
        if verb == "cf-app-key-remove" and args:
            a = json.loads(args[0]); r = cfsync.app_key_remove(a.get("host", ""))
            changelog(f"Cloudflare: removed the app key for {a.get('host', '')[:253]} (from the Nova app)"); out(r)
        if verb == "cf-share-info":                                      # just the record (no Cloudflare calls): what's set up for share links
            out({"hosts": {h: {**{k: r.get(k) for k in ("kind", "for_host", "service", "mode", "existing")}, "app_key": bool(r.get("app_token")),
                               "app_key_made": (r.get("app_token") or {}).get("made")} for h, r in cfsync.ledger().items()}})
        if verb == "cf-undo-all": r = cfsync.undo_all(bool(args and args[0] == "public")); changelog(f"Cloudflare: undid Nova's changes: {r}"); out({"done": r})
        fail("bad request", 2)
    except ValueError as e: fail(str(e))

if verb == "program-search" and len(args) == 1:
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import installs
    out({"items": installs.search_programs(args[0])})

if verb == "programs" and not args:
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import pkg                                            # apt, dnf, pacman or zypper
    ps = programs(); inst = pkg.installed([p["pkg"] for p in ps.values()])
    out({"items": [p | {"installed": inst.get(p["pkg"], False)} for p in ps.values() if pkg.name(p["pkg"])]})

def _sector_size(name):
    """The drive's physical sector size in bytes (bad-sector counts × this = the space they cover)."""
    try: return int(open(f"/sys/block/{name}/queue/physical_block_size").read().strip()) or 512
    except Exception: return 512

def _health(sm, ssd, worn=False):
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    try:
        import storage
        return storage.is_worn(sm) if worn else storage.health_pct(sm, ssd)
    except Exception: return None

if verb == "drives" and not args:
    out({"drives": disks(), "unmounted": load_json(UNMOUNTED, []),
         "fans": {"supported": False,
                  "note": "This board's fan chip isn't supported by the built-in Linux driver yet."}})

if verb == "drive-unmount" and len(args) in (1, 2) and (len(args) == 1 or args[1] == "force"):
    force = len(args) == 2
    d = disk_by_serial(args[0])
    if d["protected"]: fail(f"{d['role']} can't be unmounted while the server is running")
    if not d["mounts"]: fail("it isn't mounted")
    if BACKUP_MOUNT and BACKUP_MOUNT in d["mounts"]:
        rc, so, _ = run(["systemctl", "is-active", "nova-backup.service"])
        if so.strip() in ("active", "activating"): fail("a backup is writing to it right now")
    import storage
    ctrs = sorted({c for src, cs in storage.docker_users().items() for m in d["mounts"] if src == m or src.startswith(m.rstrip("/") + "/") for c in cs})
    progs = []
    for m in d["mounts"]:
        rc, so, se = run(["fuser", "-vm", m])
        progs += [l.split()[-1] for l in se.splitlines()[1:] if l.strip() and "kernel" not in l]
    progs = sorted(set(progs))
    if (ctrs or progs) and not force:
        # say what's using it, so the app can offer Force unmount (it stops those containers, then detaches the rest)
        out({"ok": False, "busy": True, "containers": ctrs, "programs": progs,
             "error": f"In use by {', '.join((['containers: ' + ', '.join(ctrs)] if ctrs else []) + (['programs: ' + ', '.join(progs[:6])] if progs else []))}"}, 1)
    for c in ctrs: run(["docker", "stop", "-t", "20", c], timeout=90)
    lazy = []
    for m in sorted(d["mounts"], key=len, reverse=True):
        rc, so, se = run(["umount", m])
        if rc != 0 and force: rc, so, se = run(["umount", "-l", m]); lazy.append(m)
        if rc != 0: fail(f"umount {m}: {se.strip()[:150]}")
    set_unmounted(d["mounts"] + [d["serial"]], True)
    unplug = False
    if d["bus"] == "usb":
        run(["sync"])
        try:
            open(f"/sys/block/{d['name']}/device/delete", "w").write("1\n"); unplug = True
        except Exception: pass
    changelog(f"Unmounted {d['model']} ({', '.join(d['mounts'])}) from the Nova app")
    out({"ok": True, "safe_to_unplug": (unplug or d["bus"] == "usb") and not lazy, "stopped": ctrs,
         "note": ("Stopped " + ", ".join(ctrs) + ". " if ctrs else "") + ("Detached — programs that had it open (a terminal, say) let go once they're closed; wait for that before unplugging." if lazy
                  else "Safe to unplug." if unplug else "Unmounted. It stays connected until you power off or unplug it.")})

if verb == "drive-mount" and len(args) == 1:
    d = disk_by_serial(args[0])
    rc, js, _ = run(["lsblk", "-J", "-o", "NAME,SERIAL,UUID"])
    uuids = set()
    for b in json.loads(js)["blockdevices"]:
        if (b.get("serial") or b["name"]) == d["serial"]:
            uuids |= {c.get("uuid") for c in [b] + b.get("children", []) if c.get("uuid")}
    targets = []
    for l in open("/etc/fstab"):
        f = l.split()
        if len(f) > 2 and not l.lstrip().startswith("#") and f[0].startswith("UUID=") and f[0][5:] in uuids:
            targets.append(f[1])
    if not targets: fail("no /etc/fstab entry for this drive")
    for m in targets:
        rc, so, se = run(["mount", m])
        if rc != 0 and "already mounted" not in se: fail(f"mount {m}: {se.strip()[:150]}")
    set_unmounted(targets + [d["serial"]], False)
    changelog(f"Mounted {d['model']} ({', '.join(targets)}) from the Nova app")
    out({"ok": True, "mounted": targets})

if verb == "power" and args in (["nova-restart"], ["nova-stop"]):
    # Nova itself (the API and its tunnel), not the server. Delayed a moment so this answer gets back to the app first.
    # Stopped, it starts again at the next boot, or with: sudo systemctl start nova-api
    stop = args[0] == "nova-stop"
    changelog(f"Nova {'stopped' if stop else 'restarted'} from the Nova app")
    if stop: notify("warning", "Nova was stopped (from the Nova app)", "The server keeps running. Start Nova again with: sudo systemctl start nova-api (or restart the server)")
    rc, so, se = run(["systemd-run", "--on-active=2", "--timer-property=AccuracySec=100ms", f"--unit=nova-app-self-{int(time.time())}",
                      "systemctl", "stop" if stop else "restart", "nova-api.service"])
    out({"ok": rc == 0, "in_seconds": 2, "error": "" if rc == 0 else se.strip()[:200]}, 0 if rc == 0 else 1)

# ── scheduled restarts / shutdowns: a timer + service in /etc/systemd/system (so they survive a restart before then),
#    removed by the service itself when it runs. Only nova-sched-<8 hex> units are ever made or removed here.
SCHED_DIR = "/etc/systemd/system"
def _scheds():
    out = []
    for f in sorted(glob.glob(f"{SCHED_DIR}/nova-sched-*.timer")):
        m = re.fullmatch(r"nova-sched-([0-9a-f]{8})\.timer", os.path.basename(f))
        if not m: continue
        txt = open(f).read()
        at = re.search(r"^# at=(\d+) action=(reboot|poweroff)$", txt, re.M)
        if at: out.append({"id": m.group(1), "at": int(at.group(1)), "action": at.group(2)})
    return out
if verb == "brain-remove" and not args:
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import brain
    brain.remove(); changelog("Assistant's brain removed from the Nova app"); out({"ok": True})
if verb == "brain-remove-model" and len(args) == 1 and args[0] in ("smart", "light"):
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import brain
    try: brain.remove_model(args[0])
    except ValueError as e: fail(str(e))
    changelog(f"Assistant's {args[0]} model removed (to free space) from the Nova app"); out({"ok": True})

if verb == "voice-remove" and not args:
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import brain
    brain.remove_voice(); changelog("Assistant voice removed from the Nova app"); out({"ok": True})

# ── CPU power: the plan, a power limit in watts and a temperature limit, held by nova-cpupower.service (cpupower.py) ──
if verb == "cpu-power-status" and not args:
    import cpupower; out(cpupower.status())
if verb == "cpu-power-set" and len(args) == 3:
    import cpupower
    plan, w, t = args
    if plan not in cpupower.PLANS: fail("plan: full, balanced or cool", 2)
    if not (w.isdigit() and (int(w) == 0 or 10 <= int(w) <= 250)): fail("power limit: 10 to 250 W, or 0 for none", 2)
    if not (t.isdigit() and (int(t) == 0 or 60 <= int(t) <= 95)): fail("temperature limit: 60 to 95 °C, or 0 for none", 2)
    before = cpupower.settings(); new = {"plan": plan, "watts": int(w), "temp": int(t)}
    os.makedirs(os.path.dirname(cpupower.SETTINGS), mode=0o750, exist_ok=True)
    tmp = cpupower.SETTINGS + ".tmp"
    with open(tmp, "w") as f: json.dump(new, f)
    os.chmod(tmp, 0o644); os.replace(tmp, cpupower.SETTINGS)
    run(["systemctl", "enable", "--now", "nova-cpupower.service"], timeout=30)
    if new != before:
        names = {"full": "Full speed", "balanced": "Balanced", "cool": "Cool and quiet"}
        changelog(f"CPU power set to {names[plan]}, power limit {w + ' W' if int(w) else 'none'}, temperature limit {t + ' °C' if int(t) else 'none'} (from the Nova app)")
    out({"ok": True, **cpupower.status()})

# ── keep awake: a sleep inhibitor in its own transient unit, ending by itself (or "forever": until turned off or a restart) ──
KEEP_UNIT, KEEP_STATE = "nova-keep-awake", "/run/nova-keep-awake.json"
def keep_awake_status():
    rc, so, _ = run(["systemctl", "show", f"{KEEP_UNIT}.service", "-p", "ActiveState", "--value"])
    on = so.strip() in ("active", "activating"); st = load_json(KEEP_STATE, {}) if on else {}
    return {"on": on, "until": st.get("until"), "forever": bool(on and not st.get("until")), "supported": bool(_tool("/usr/bin/systemd-inhibit", "/bin/systemd-inhibit"))}
if verb == "keep-awake-status" and not args: out(keep_awake_status())
if verb == "keep-awake" and len(args) == 1 and (args[0].isdigit() or args[0] == "forever"):
    run(["systemctl", "stop", f"{KEEP_UNIT}.service"]); run(["systemctl", "reset-failed", f"{KEEP_UNIT}.service"])
    if args[0] == "0":
        try: os.remove(KEEP_STATE)
        except OSError: pass
        changelog("Keep awake turned off (from the Nova app)"); out({"ok": True, **keep_awake_status()})
    secs = None if args[0] == "forever" else min(int(args[0]), 7 * 86400)
    until = int(time.time() + secs) if secs else None
    why = "Kept awake from the Nova app" + (f" until {time.strftime('%a %H:%M', time.localtime(until))}" if until else "")
    rc, so, se = run(["systemd-run", f"--unit={KEEP_UNIT}", "--quiet", "--description=Nova: keep this computer awake", "systemd-inhibit",
                      "--what=sleep:idle:handle-lid-switch:handle-suspend-key:handle-hibernate-key", "--who=Nova", f"--why={why}", "--mode=block",
                      "sleep", "infinity" if secs is None else str(secs)])
    if rc != 0: fail("couldn't keep it awake: " + (se or so).strip()[:200])
    with open(KEEP_STATE, "w") as f: json.dump({"until": until}, f)
    changelog(why); out({"ok": True, **keep_awake_status()})

if verb == "power-schedule-list" and not args:
    out({"schedules": [s for s in _scheds() if s["at"] > time.time() - 120]})
if verb == "power-schedule" and len(args) == 2 and args[0] in ("reboot", "poweroff") and args[1].isdigit():
    at = int(args[1])
    if not time.time() + 30 <= at <= time.time() + 367 * 86400: fail("pick a time from a minute from now to a year from now")
    if len(_scheds()) >= 10: fail("there are already 10 scheduled — cancel one first")
    sid = os.urandom(4).hex(); unit = f"nova-sched-{sid}"
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))
    with open(f"{SCHED_DIR}/{unit}.service", "w") as f:
        f.write(f"[Unit]\nDescription=Nova: scheduled {args[0]}\n[Service]\nType=oneshot\n"
                f"ExecStartPre=-/bin/rm -f {SCHED_DIR}/{unit}.timer {SCHED_DIR}/{unit}.service\nExecStart={os.path.realpath(__file__)} power {args[0]}\n")
    with open(f"{SCHED_DIR}/{unit}.timer", "w") as f:
        f.write(f"# at={at} action={args[0]}\n[Unit]\nDescription=Nova: scheduled {args[0]} at {when}\n[Timer]\nOnCalendar={when}\nAccuracySec=1s\nPersistent=false\n[Install]\nWantedBy=timers.target\n")
    run(["systemctl", "daemon-reload"])
    rc, so, se = run(["systemctl", "enable", "--now", f"{unit}.timer"])
    if rc != 0:
        for e in ("timer", "service"):
            try: os.remove(f"{SCHED_DIR}/{unit}.{e}")
            except OSError: pass
        run(["systemctl", "daemon-reload"]); fail("couldn't set the timer: " + se.strip()[:200])
    changelog(f"Server {'restart' if args[0] == 'reboot' else 'shutdown'} scheduled for {when} from the Nova app")
    out({"ok": True, "id": sid, "at": at, "action": args[0]})
if verb == "proc-list" and not args:
    # Task manager and the assistant: every process with its CPU right now (two looks, half a second apart — ps only
    # knows each one's average since it started). Nova's own service is sandboxed and only sees itself, hence here.
    import pwd as _pwd
    tck = os.sysconf("SC_CLK_TCK"); pg = os.sysconf("SC_PAGE_SIZE"); me = {os.getpid(), os.getppid()}
    def ticks():
        t = {}
        for d in os.listdir("/proc"):
            if not d.isdigit(): continue
            try: st = open(f"/proc/{d}/stat").read()
            except OSError: continue
            r = st.rfind(")"); f = st[r + 2:].split()
            t[int(d)] = (st[st.find("(") + 1:r], f, int(f[11]) + int(f[12]))
        return t
    a = ticks(); t0 = time.time(); time.sleep(.5); b = ticks(); dt = time.time() - t0
    up = float(open("/proc/uptime").read().split()[0]); users = {}
    procs = []
    for pid, (comm, f, tk) in b.items():
        if pid in me: continue
        try: uid = int(next(l.split()[1] for l in open(f"/proc/{pid}/status") if l.startswith("Uid:")))
        except (OSError, StopIteration, ValueError): uid = -1
        if uid not in users:
            try: users[uid] = _pwd.getpwuid(uid).pw_name
            except KeyError: users[uid] = str(uid)
        try: cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError: cmd = ""
        prev = a.get(pid, (0, 0, tk))[2]
        procs.append({"pid": pid, "ppid": int(f[1]), "user": users[uid], "cpu": round(max(0, tk - prev) / tck / dt * 100, 1), "mem": int(f[21]) * pg,
                      "threads": int(f[17]), "up_s": int(max(0, up - int(f[19]) / tck)), "state": f[0], "name": comm[:60], "cmd": cmd[:400], "kernel": not cmd})
    out({"processes": procs})
if verb == "proc-signal" and len(args) == 2 and args[0].isdigit() and args[1] in ("term", "kill"):
    # Task manager: end (SIGTERM) or force stop (SIGKILL) one process — never the system's own core, Nova, or SSH
    import signal as _sig
    pid = int(args[0])
    try:
        comm = open(f"/proc/{pid}/comm").read().strip(); cmd = open(f"/proc/{pid}/cmdline", "rb").read()
        st = os.stat(f"/proc/{pid}")
    except OSError: fail("that process isn't running anymore")
    me = {os.getpid(), os.getppid()}
    if pid <= 2 or pid in me: fail("that one keeps the system running — it can't be stopped from here")
    if not cmd: fail("that's part of the Linux kernel — it can't be stopped")
    if comm in ("systemd", "init", "sshd", "nova-api", "dbus-daemon", "systemd-journal", "systemd-logind", "systemd-udevd", "dockerd", "containerd", "agetty", "login"):
        fail(f"{comm} keeps the server (or your way in) working — stop it from the terminal if you're sure")
    try:
        if any(b"/usr/lib/nova-api/" in x for x in cmd.split(b"\0")): fail("that's part of Nova — use Power → Restart Nova instead")
    except Exception: pass
    try: os.kill(pid, _sig.SIGKILL if args[1] == "kill" else _sig.SIGTERM)
    except ProcessLookupError: fail("that process isn't running anymore")
    except PermissionError: fail("not allowed to stop that process")
    changelog(f"Process {pid} ({comm}) {'force-stopped' if args[1] == 'kill' else 'ended'} from the Nova app (Task manager)")
    out({"ok": True, "pid": pid, "name": comm})
if verb == "power-unschedule" and len(args) == 1 and re.fullmatch(r"[0-9a-f]{8}", args[0]):
    unit = f"nova-sched-{args[0]}"
    if not os.path.exists(f"{SCHED_DIR}/{unit}.timer"): fail("no such schedule")
    run(["systemctl", "disable", "--now", f"{unit}.timer"])
    for e in ("timer", "service"):
        try: os.remove(f"{SCHED_DIR}/{unit}.{e}")
        except OSError: pass
    run(["systemctl", "daemon-reload"]); changelog(f"Scheduled {unit} cancelled from the Nova app")
    out({"ok": True})

if verb == "power" and len(args) == 1 and args[0] in ("reboot", "poweroff"):
    changelog(f"Server {args[0]} requested from the Nova app")
    notify("warning", f"Server {'restarting' if args[0] == 'reboot' else 'shutting down'} (from the Nova app)", "")
    # nova-alert only queues the message (the monitor sends once a minute), so push it out now —
    # otherwise phones and Discord hear about the shutdown after the next boot.
    unit = SITE.get("alerts_unit", "nova-alerts.service")
    if run(["systemctl", "cat", unit])[0] == 0:
        for _ in range(2):            # a pass already running when we queued may have missed it
            try: run(["systemctl", "start", unit], timeout=40)
            except Exception: break
            if not glob.glob("/var/lib/nova-alerts/spool/*.json"): break
    rc, so, se = run(["systemd-run", "--on-active=8", "--timer-property=AccuracySec=100ms", f"--unit=nova-app-power-{int(time.time())}", "systemctl", args[0]])
    out({"ok": rc == 0, "in_seconds": 8, "error": se.strip()[:200]}, 0 if rc == 0 else 1)

# ── alerts: dismiss / delete (the monitor keeps the state) ─────────────────────────
MONITOR = _tool("/usr/lib/nova-api/monitor/nova_alerts.py", "/usr/local/lib/nova-alerts/nova_alerts.py",
                os.path.join(os.path.dirname(os.path.realpath(__file__)), "monitor", "nova_alerts.py"))
ALERT_KEY_RE = r"[a-z]+:[\w./:@+-]{1,200}"
if verb == "alerts-dismiss" and len(args) == 1 and re.fullmatch(ALERT_KEY_RE, args[0]):
    if not MONITOR: fail("monitoring isn't installed")
    rc, so, se = run(["python3" if plat.LINUX else sys.executable, MONITOR, "dismiss", args[0]], timeout=150)
    if rc != 0: fail((se or so).strip()[-200:] or "couldn't dismiss")
    changelog(f"Alert dismissed from the Nova app: {args[0]}")
    out(json.loads(so.strip().splitlines()[-1]))
if verb == "alerts-undismiss" and len(args) == 1 and re.fullmatch(ALERT_KEY_RE, args[0]):
    if not MONITOR: fail("monitoring isn't installed")
    rc, so, se = run(["python3" if plat.LINUX else sys.executable, MONITOR, "undismiss", args[0]], timeout=150)
    if rc != 0: fail((se or so).strip()[-200:] or "couldn't do that")
    changelog(f"Alert no longer ignored (Nova app): {args[0]}")
    out(json.loads(so.strip().splitlines()[-1]))
if verb == "events-delete" and len(args) == 1 and re.fullmatch(r"all|[\d.]+(,[\d.]+){0,199}", args[0]):
    if not MONITOR: fail("monitoring isn't installed")
    rc, so, se = run(["python3" if plat.LINUX else sys.executable, MONITOR, "delete-event", args[0]], timeout=150)
    if rc != 0: fail((se or so).strip()[-200:] or "couldn't delete")
    out(json.loads(so.strip().splitlines()[-1]))

if verb == "events-restore" and len(args) == 1 and re.fullmatch(r"[\d.]+(,[\d.]+){0,199}", args[0]):
    if not MONITOR: fail("monitoring isn't installed")
    rc, so, se = run(["python3" if plat.LINUX else sys.executable, MONITOR, "restore-event", args[0]], timeout=150)
    if rc != 0: fail((se or so).strip()[-200:] or "couldn't restore")
    out(json.loads(so.strip().splitlines()[-1]))

# ── mount a drive that's in /etc/fstab (e.g. plugged in after boot) ─────────────────
def fstab_points():
    pts = []
    for line in open("/etc/fstab"):
        f = line.split()
        if len(f) >= 3 and not f[0].startswith("#") and f[1].startswith("/") and f[2] not in ("swap", "none"): pts.append(f[1])
    return pts
if verb == "mount-fstab" and len(args) == 1:
    mp = args[0]
    if mp not in fstab_points(): fail("that isn't a mount point in /etc/fstab")
    if os.path.ismount(mp): out({"ok": True, "already": True})
    rc, so, se = run(["mount", mp], timeout=60)
    if rc != 0: fail(f"mount {mp}: {(se or so).strip()[:200]}")
    set_unmounted([mp], False)
    changelog(f"Mounted {mp} from the Nova app"); notify("info", f"Mounted {mp}", "From the Nova app.")
    out({"ok": True})

# ── drive health tests (SMART self-tests: read-only, safe while the drive is in use) ──
def smart_dev(serial):
    d = disk_by_serial(serial)
    if not d: fail("no such drive")
    return f"/dev/{d['name']}", d
if verb == "smart-test" and len(args) == 2 and args[1] in ("short", "long", "abort"):
    dev, d = smart_dev(args[0])
    rc, so, se = run(["smartctl", "-X" if args[1] == "abort" else "-t", *([] if args[1] == "abort" else [args[1]]), dev], timeout=60)
    if rc & 0b11: fail((so + se).strip().splitlines()[-1][:200] if (so + se).strip() else "smartctl failed")
    m = re.search(r"Please wait (\d+) minutes", so)
    if args[1] != "abort": changelog(f"Started a {args[1]} SMART test on {d.get('model')} ({args[0]}) from the Nova app")
    out({"ok": True, "minutes": int(m.group(1)) if m else None})
if verb == "smart-tests" and len(args) == 1:
    dev, d = smart_dev(args[0])
    rc, so, _ = run(["smartctl", "-j", "-c", "-A", "-H", "-l", "selftest", dev], timeout=60)
    try: j = json.loads(so)
    except Exception: j = {}
    if not j.get("ata_smart_attributes") and not j.get("nvme_smart_health_information_log") and d.get("bus") == "usb":
        rc, so, _ = run(["smartctl", "-d", "sat", "-j", "-c", "-A", "-H", "-l", "selftest", dev], timeout=60)   # through a USB adapter
        try: j = json.loads(so)
        except Exception: j = {}
    if not j: fail("smartctl gave no answer")
    _at = {a["id"]: a["raw"]["value"] for a in (j.get("ata_smart_attributes") or {}).get("table", [])}
    _nv = j.get("nvme_smart_health_information_log") or {}
    attrs = {"passed": (j.get("smart_status") or {}).get("passed"), "temp": (j.get("temperature") or {}).get("current"),
             "realloc": _at.get(5), "pending": _at.get(197), "uncorrect": _at.get(187), "crc": _at.get(199), "media_errors": _nv.get("media_errors")}
    st = (j.get("ata_smart_data") or {}).get("self_test", {}).get("status", {})
    nv = j.get("nvme_self_test_log") or {}
    running = st.get("remaining_percent") is not None and "in progress" in (st.get("string") or "").lower() \
        or bool(nv.get("current_self_test_operation", {}).get("value"))
    log = []
    for t in ((j.get("ata_smart_self_test_log") or {}).get("standard") or {}).get("table", [])[:10]:
        log.append({"type": t.get("type", {}).get("string", ""), "result": t.get("status", {}).get("string", ""),
                    "passed": t.get("status", {}).get("passed"), "hours": t.get("lifetime_hours")})
    for t in (nv.get("table") or [])[:10]:
        log.append({"type": t.get("self_test_code", {}).get("string", ""), "result": t.get("self_test_result", {}).get("string", ""),
                    "passed": t.get("self_test_result", {}).get("value") == 0, "hours": t.get("power_on_hours")})
    caps = (j.get("ata_smart_data") or {}).get("self_test", {}).get("polling_minutes", {})
    out({"running": running, "remaining_pct": st.get("remaining_percent") if running else None,
         "progress_pct": nv.get("current_self_test_completion_percent") if running and nv else None,
         "status": st.get("string") or "", "log": log, "power_on_hours": (j.get("power_on_time") or {}).get("hours"),
         "short_minutes": caps.get("short"), "long_minutes": caps.get("extended"), "supported": bool(caps) or bool(nv),
         "attrs": attrs})                    # read fresh now (the monitor only refreshes every 30 minutes)

# ── SSH: a phone's own key in the terminal user's authorized_keys ─────────────────
# The key comes from the phone's hardware keystore over the signed, fingerprint-confirmed API,
# so nobody has to copy and paste it. Each line is tagged with the device id, so removing the
# device in Nova also removes its SSH access. Forwarding is disabled: the terminal needs a shell only.

def _ak_path():
    import pwd
    user = SITE.get("ssh_user", "")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user or ""): fail("no terminal user set (sudo nova setup)")
    try: pw = pwd.getpwnam(user)
    except KeyError: fail(f"user {user} doesn't exist")
    return pw, os.path.join(pw.pw_dir, ".ssh"), os.path.join(pw.pw_dir, ".ssh", "authorized_keys")

def _ak_write(pw, d, f, lines):
    if os.path.islink(d) or os.path.islink(f): fail("~/.ssh is a symlink — refusing")
    os.makedirs(d, mode=0o700, exist_ok=True); os.chown(d, pw.pw_uid, pw.pw_gid); os.chmod(d, 0o700)
    tmp = f + ".nova-tmp"
    with open(tmp, "w") as fh: fh.write("".join(l if l.endswith("\n") else l + "\n" for l in lines))
    os.chown(tmp, pw.pw_uid, pw.pw_gid); os.chmod(tmp, 0o600); os.replace(tmp, f)

def _ak_lines(f):
    try: return open(f).read().splitlines(True)
    except FileNotFoundError: return []

if verb == "ssh-authorize" and len(args) == 2 and re.fullmatch(DEV_RE, args[0]):
    import base64
    parts = args[1].split()
    if len(parts) < 2 or parts[0] != "ecdsa-sha2-nistp256" or not re.fullmatch(r"[A-Za-z0-9+/]{100,200}={0,2}", parts[1]): fail("not a Nova phone key")
    blob = base64.b64decode(parts[1])
    if blob[4:4 + 19] != b"ecdsa-sha2-nistp256": fail("not a Nova phone key")
    pw, d, f = _ak_path(); tag = f"nova-{args[0]}"
    keep = [l for l in _ak_lines(f) if not l.rstrip().endswith(" " + tag)]       # replaces this phone's old key
    _ak_write(pw, d, f, keep + [f"{SSH_OPTS} {parts[0]} {parts[1]} {tag}"])
    changelog(f"SSH key of Nova device {args[0]} added to {pw.pw_name}'s authorized_keys (from the Nova app)")
    out({"ok": True, "user": pw.pw_name})

if verb == "ssh-unauthorize" and len(args) == 1 and re.fullmatch(DEV_RE, args[0]):
    pw, d, f = _ak_path(); tag = f"nova-{args[0]}"
    lines = _ak_lines(f); keep = [l for l in lines if not l.rstrip().endswith(" " + tag)]
    if len(keep) != len(lines):
        _ak_write(pw, d, f, keep); changelog(f"SSH key of removed Nova device {args[0]} taken out of authorized_keys")
    out({"ok": True, "removed": len(lines) - len(keep)})

if verb == "ssh-key-status" and len(args) == 1 and re.fullmatch(DEV_RE, args[0]):
    pw, d, f = _ak_path()
    out({"installed": any(l.rstrip().endswith(f" nova-{args[0]}") for l in _ak_lines(f)), "user": pw.pw_name})

# ── self-update (signed releases only; see nova-update) ─────────────────────────
if verb == "update-status" and not args:
    st = load_json("/var/lib/nova-api/update.json", {})
    rc, v, _ = run(["dpkg-query", "-W", "-f=${Version}", "nova-server"])
    if rc != 0:                                           # installed from the tarball (any Linux): its VERSION file
        try: v, rc = open(os.path.join(os.path.dirname(os.path.realpath(__file__)), "VERSION")).read().strip(), 0
        except OSError: v = ""
    st["installed"] = v.strip().replace("~", "-") if rc == 0 else ""
    for k in ("available", "current"):                    # as people write versions: 0.9.22-alpha, not the package's 0.9.22~alpha
        if isinstance(st.get(k), str): st[k] = st[k].replace("~", "-")
    # a failure from before this version was installed (say, "no update source" on 0.9.16) isn't news any more
    stamps = [os.path.getmtime(p) for p in ("/var/lib/dpkg/info/nova-server.list", "/usr/lib/nova-api/INSTALLED_FROM_TARBALL") if os.path.exists(p)]
    if st.get("state") in ("failed", "installing") and stamps and st.get("t", 0) < max(stamps): st.pop("state", None); st.pop("error", None)
    st["source"] = SITE.get("update_source") or "github:dash1101/Nova"      # blank: Nova's own signed releases ("manual": none)
    rc, so, _ = run(["systemctl", "is-active", "nova-self-update.service"])
    st["running"] = so.strip() in ("active", "activating")
    out(st)
if verb == "update-check" and not args:
    rc, so, se = run(["/usr/sbin/nova-update", "--check"], timeout=180)
    out({"ok": rc == 0, "message": (so or se).strip()[-300:]}, 0 if rc == 0 else 1)
if verb == "update-start" and not args:
    # In its own transient unit so it survives nova-api restarting during the upgrade.
    run(["systemctl", "reset-failed", "nova-self-update.service"])
    rc, so, se = run(["systemd-run", "--unit=nova-self-update", "--collect", "--quiet", "/usr/sbin/nova-update"])
    changelog("Server update started from the Nova app")
    out({"ok": rc == 0, "error": se.strip()[:200]}, 0 if rc == 0 else 1)

# ── storage, backups, diagnostics (modules next to this file) ───────────────────────
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
JOB_RE = r"[a-z0-9]{1,12}"
def _guard(fn):
    try: out(fn())
    except ValueError as e: fail(str(e))
    except RuntimeError as e: fail(str(e))

if verb == "list-dirs" and len(args) == 1:
    # Folder names under a path, for the backup folder picker (no files, no system folders).
    def go():
        p = os.path.realpath("/" + args[0].strip("/")) if args[0] != "/" else "/"
        if any(p == x or p.startswith(x + "/") for x in ("/proc", "/sys", "/dev", "/run")): raise ValueError("not a folder you can back up")
        if not os.path.isdir(p): raise ValueError("no such folder")
        out = []
        with os.scandir(p) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False) and not (p == "/" and e.name in ("proc", "sys", "dev", "run", "lost+found")):
                    out.append(e.name)
                if len(out) >= 500: break
        return {"path": p, "dirs": sorted(out, key=str.lower)}
    _guard(go)

if verb == "apps-detect" and not args:
    import apps; _guard(lambda: {"apps": apps.detect()})

if verb == "storage-map" and not args:
    import storage; _guard(storage.storage_map)

if verb == "partitions" and len(args) == 1:                     # a drive's partition table, gaps and whether it can be edited
    import partitions
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", args[0]): fail("bad drive", 2)
    _guard(lambda: partitions.layout(args[0]))

if verb == "partitions-plan" and len(args) == 2:                # check a list of changes and show the result (changes nothing)
    import partitions
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", args[0]): fail("bad drive", 2)
    def go():
        try: ops = json.loads(args[1])
        except ValueError: raise ValueError("bad request")
        lay = partitions.layout(args[0]); res, steps = partitions.plan(partitions.with_min_sizes(lay, ops), ops)
        return {"result": res, "steps": steps, "fingerprint": lay["fingerprint"], "busy": lay["busy"]}
    _guard(go)

if verb == "recommendations" and not args:              # what's worth doing on the server now (reads only)
    import recommend; _guard(recommend.recommendations)

if verb == "recommendations-snooze" and len(args) == 1:  # "not now": hidden for a month
    import recommend; _guard(lambda: recommend.snooze(args[0]))

if verb == "labs-images" and not args:
    import labs; _guard(labs.images)

if verb == "task-start" and len(args) == 2:
    import tasks
    def go():
        try: spec = json.loads(args[1])
        except ValueError: raise ValueError("bad request")
        return tasks.start(args[0], spec)
    _guard(go)

if verb == "task-list" and not args:
    import tasks
    def go(): tasks.reap(); return {"tasks": [{**{k: v for k, v in t.items() if k not in ("samples", "log")}, "log": t.get("log", [])[-3:]} for t in tasks.all_tasks()[:30]]}
    _guard(go)

if verb == "task-status" and len(args) == 1 and re.fullmatch(r"[0-9a-f]{12}", args[0]):
    import tasks
    def go():
        tasks.reap(); t = tasks.load(args[0])
        if not t: raise ValueError("no such task")
        return t
    _guard(go)

if verb == "task-stop" and len(args) == 1 and re.fullmatch(r"[0-9a-f]{12}", args[0]):
    import tasks; _guard(lambda: tasks.stop(args[0]))

if verb == "backups-list" and not args:
    import backups, storage
    _guard(lambda: {"jobs": backups.overview(), "legacy": storage.legacy_backup()})

LEGACY_SCRIPT = "/usr/local/bin/nova-backup"
if verb == "legacy-script-read" and not args:
    def go():
        if not os.path.isfile(LEGACY_SCRIPT): raise ValueError("there's no backup script on this server")
        raw = open(LEGACY_SCRIPT, "rb").read()
        if len(raw) > 60000: raise ValueError("that script is too long to edit here")
        return {"path": LEGACY_SCRIPT, "text": raw.decode("utf-8", "replace"), "mtime": int(os.path.getmtime(LEGACY_SCRIPT)),
                "previous": os.path.exists(LEGACY_SCRIPT + ".nova-prev")}
    _guard(go)

if verb == "legacy-script-write" and len(args) == 2 and args[1].isdigit():
    # Safeguards: only this one file, only if it didn't change since it was opened, only if bash can parse it;
    # the old version is kept next to it (nova-backup.nova-prev) so a bad edit is one copy away from undone.
    def go():
        if not os.path.isfile(LEGACY_SCRIPT) or os.path.islink(LEGACY_SCRIPT): raise ValueError("there's no backup script on this server")
        try: text = base64.b64decode(args[0], validate=True)
        except ValueError: raise ValueError("bad request")
        if len(text) > 60000: raise ValueError("that script is too long to edit here")
        if b"\0" in text: raise ValueError("that isn't a text file")
        if int(args[1]) and int(os.path.getmtime(LEGACY_SCRIPT)) != int(args[1]): raise ValueError("the script changed on the server since you opened it — reopen it to see the new version")
        if not text.startswith(b"#!"): raise ValueError("keep the first line (#!/bin/bash) — it says how to run the script")
        tmp = LEGACY_SCRIPT + ".nova-tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
        with os.fdopen(fd, "wb") as f: f.write(text.replace(b"\r\n", b"\n"))
        r = subprocess.run(["bash", "-n", tmp], capture_output=True, text=True, errors="replace", timeout=10)
        if r.returncode != 0:
            os.remove(tmp); raise ValueError("bash can't read it, so nothing was saved: " + (r.stderr.strip().replace(tmp + ": ", "").splitlines() or ["syntax error"])[0][:200])
        st = os.stat(LEGACY_SCRIPT); os.chmod(tmp, st.st_mode & 0o7777); os.chown(tmp, st.st_uid, st.st_gid)
        shutil.copy2(LEGACY_SCRIPT, LEGACY_SCRIPT + ".nova-prev")
        os.replace(tmp, LEGACY_SCRIPT)
        changelog("Backup script /usr/local/bin/nova-backup edited (from the Nova app; old version kept as nova-backup.nova-prev)")
        return {"ok": True, "mtime": int(os.path.getmtime(LEGACY_SCRIPT))}
    _guard(go)

if verb == "backup-put" and len(args) == 1:
    import backups
    def go():
        try: job = json.loads(args[0])
        except ValueError: raise ValueError("bad request")
        j = backups.put_job(job); changelog(f"Backup '{j['name']}' saved (from the Nova app)"); return {"ok": True, "job": j}
    _guard(go)

if verb == "backup-delete" and len(args) == 1 and re.fullmatch(JOB_RE, args[0]):
    import backups
    def go(): backups.delete_job(args[0]); changelog(f"Backup job {args[0]} removed (its copies stay on the drive)"); return {"ok": True}
    _guard(go)

if verb in ("backup-snapshots", "backup-browse") and 1 <= len(args) <= 3 and re.fullmatch(JOB_RE, args[0]):
    import backups
    def go():
        j = next((x for x in backups.load_jobs() if x["id"] == args[0]), None)
        if not j: raise ValueError("no such backup")
        if verb == "backup-snapshots": return {"snapshots": backups.list_snapshots(j, log=lambda m: None)}
        return backups.browse(j, args[1], args[2] if len(args) > 2 else "/", log=lambda m: None)
    _guard(go)

if verb == "backup-test" and len(args) == 1:
    import backups
    def go():
        try: job = json.loads(args[0])
        except ValueError: raise ValueError("bad request")
        tid = "tst" + secrets.token_hex(4)
        j = backups.validate({**job, "id": tid}); pw = j.pop("_password", None)
        cred = f"{backups.SECRETS}/{tid}.cred"
        try:
            if j["dest"]["type"] == "smb":
                old = f"{backups.SECRETS}/{job.get('id')}.cred" if re.fullmatch(JOB_RE, str(job.get("id", ""))) else ""
                os.makedirs(backups.SECRETS, exist_ok=True); os.chmod(backups.SECRETS, 0o700)
                if pw is None and old and os.path.exists(old): shutil.copy(old, cred)
                else:
                    fd = os.open(cred, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w") as f: f.write(f"username={j['dest'].get('user') or 'guest'}\npassword={pw or ''}\n")
            return backups.test_dest(j, log=lambda m: None)
        finally:
            try: os.remove(cred)
            except OSError: pass
    _guard(go)

if verb == "backup-suggest" and not args:
    import backups; _guard(backups.suggest_sources)

if verb == "diag-quick" and 2 <= len(args) <= 3 and args[0] in ("ping", "trace", "dns", "port"):
    import diag
    _guard(lambda: getattr(diag, args[0])(*args[1:]))

if verb == "diag-top" and not args:
    import diag; _guard(diag.top)

if verb == "tools-status" and not args:
    import storage
    _guard(lambda: {"tools": {t: storage.have(t) for t in storage.TOOLS}, "missing": storage.missing_packages(list(storage.TOOLS))})

fail("unknown verb", 2)
