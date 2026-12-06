"""
Checks a freshly installed and set-up Nova server on Linux (run by .github/workflows/linux.yml): the API answers, a device
pairs and signs requests, the live numbers, processes and drives come through the helper, keep-awake holds a real systemd
sleep lock, the monitor writes the Inbox, the `nova` command and the Nova Server window work. Exits 1 if anything fails.
"""
import base64, hashlib, json, os, secrets, subprocess, sys, time, urllib.error, urllib.request
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

BASE = "http://127.0.0.1:8095"; fails = []
def check(name, ok, detail=""):
    print(("  ok   " if ok else "  FAIL ") + name + (f"   [{str(detail)[:300]}]" if detail and not ok else ""), flush=True)
    if not ok: fails.append(name)
def raw(method, path, body=b"", headers=None, timeout=60):
    req = urllib.request.Request(BASE + path, data=body if method not in ("GET", "HEAD") else None, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r: return r.status, r.read()
    except urllib.error.HTTPError as e: return e.code, e.read()
    except Exception as e: return -1, str(e).encode()
class Dev:
    def __init__(self, did, k): self.id, self.k = did, k
    def call(self, method, path, body=None, ts=None):
        b = json.dumps(body).encode() if body is not None else b""
        ts = ts or str(int(time.time() * 1000)); nonce = secrets.token_urlsafe(18)
        msg = "\n".join([method, path, ts, nonce, hashlib.sha256(b).hexdigest()]).encode()
        h = {"X-Nova-Device": self.id, "X-Nova-Time": ts, "X-Nova-Nonce": nonce, "Content-Type": "application/json",
             "X-Nova-Signature": base64.b64encode(self.k.sign(msg, ec.ECDSA(hashes.SHA256()))).decode()}
        s, r = raw(method, path, b, h)
        try: return s, json.loads(r)
        except ValueError: return s, {"_raw": r[:200]}
def sh(*cmd, timeout=120):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout); return r.returncode, r.stdout, r.stderr

print("\nInstalled and running")
for u in ("nova-api.service", "nova-helper.socket", "nova-alerts.timer"):
    rc, so, _ = sh("systemctl", "is-active", u); check(f"{u} is active", so.strip() == "active", so)
s, r = raw("GET", "/api/v1/ping"); check("ping answers", s == 200, (s, r))
rc, so, se = sh("sudo", "nova", "doctor"); check("nova doctor finds nothing that stops it", rc == 0, so[-600:] + se[-300:]); print("      " + " | ".join(l.strip() for l in so.splitlines() if l.strip())[:600])

print("\nPairing")
rc, so, se = sh("sudo", "nova", "add", "--json"); inv = json.loads(so.strip().splitlines()[-1]) if rc == 0 else {}
check("nova add makes a code with a QR", len(inv.get("code", "")) == 10 and inv.get("payload"), (rc, so[-200:], se[-200:]))
k = ec.generate_private_key(ec.SECP256R1()); pem = k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
host = os.environ.get("NOVA_HOST", "127.0.0.1")
import ssl
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE      # (phones pin the certificate instead)
req = urllib.request.Request(f"https://{host}:8495/api/v1/pair", data=json.dumps({"code": inv.get("code", ""), "name": "CI test device", "public_key": pem}).encode(), method="POST", headers={"Content-Type": "application/json"})
try:
    with urllib.request.urlopen(req, timeout=30, context=CTX) as r_: pr = json.loads(r_.read()); ps = r_.status
except urllib.error.HTTPError as e: ps, pr = e.code, {"_": e.read()[:200]}
check("the code pairs from the home network (encrypted, like a phone)", ps == 200 and pr.get("device_id") and len(pr.get("lan_pin", "")) == 64, (ps, pr))
d = Dev(pr.get("device_id", "x"), k)

print("\nSigned requests")
s, ov = d.call("GET", "/api/v1/overview"); sv = ov.get("server", {})
check("overview", s == 200 and sv.get("os") == "linux" and sv.get("ram_gb", 0) >= 1, (s, str(ov)[:300]))
check("…says which picture Home shows (the firmware's chassis, until someone picks)", sv.get("look") in ("tower", "mini", "nas", "rack", "laptop", "sbc"), sv.get("look"))
check("…and the case's color (dark until someone picks)", sv.get("finish") == "dark", sv.get("finish"))
check("…and that nobody picked a look yet (Home offers to)", sv.get("look_set") is False, sv.get("look_set"))
s, r = d.call("POST", "/api/v1/settings", {"finish": "light"}); check("the case's color can be set", s == 200 and r.get("finish") == "light", (s, r))
s, r = d.call("POST", "/api/v1/settings", {"finish": "purple"}); check("…only to dark or light", s == 400, (s, r))
s, r = d.call("POST", "/api/v1/settings", {"finish": ""}); check("…and back to the default", s == 200 and r.get("finish") == "dark", (s, r))
check("…no lighting on a machine that never set it up", ov.get("features", {}).get("lighting") is False, ov.get("features"))
time.sleep(3); s, st = d.call("GET", "/api/v1/stats"); n = st.get("now", {})
check("live numbers", s == 200 and 0 <= n.get("cpu", -1) <= 100 and len(n.get("cpus", [])) == os.cpu_count(), str(n)[:300])
s, r = d.call("GET", "/api/v1/processes"); check("every process, through the helper", s == 200 and r.get("count", 0) > 50, (s, str(r)[:200]))
s, r = d.call("GET", "/api/v1/hardware"); check("drives", s == 200 and len(r.get("drives", [])) >= 1, (s, str(r)[:300]))
s, r = d.call("GET", "/api/v1/server/update"); check("updates point at the official releases by default", s == 200 and r.get("source") == "github:dash1101/Nova", (s, r))
s, t = d.call("POST", "/api/v1/updates/check", {}); tid = t.get("id", "x"); end = time.time() + 240; tj = {}
while time.time() < end:
    time.sleep(3); _, tj = d.call("GET", f"/api/v1/tasks/{tid}")
    if tj.get("state") in ("done", "failed"): break
s, u = d.call("GET", "/api/v1/updates"); nv = u.get("nova", {}); ver = open("/usr/lib/nova-api/VERSION").read().strip().replace("~", "-")
check("the update check sees which Nova is installed (the Updates page's Nova row)", tj.get("state") == "done" and nv.get("installed") == ver and "error" not in nv, (tj.get("state"), nv, ver))
s, r = d.call("GET", "/api/v1/whoami", ts=str(int(time.time() * 1000) - 300_000)); check("a late request says 'clock' with the server's time", s == 401 and r.get("reason") == "clock", (s, r))
try:
    with urllib.request.urlopen("https://127.0.0.1:8495/api/v1/ping", timeout=15, context=CTX) as r_: lp = json.loads(r_.read())
except Exception as e: lp = {"error": str(e)}
check("Nova answers on this computer too: https://localhost:8495", lp.get("ok") is True, lp)

print("\nKeep awake")
s, r = d.call("POST", "/api/v1/power/keep-awake", {"hours": 1}); check("keep awake for an hour (no fingerprint needed)", s == 200 and r.get("on") and r.get("until", 0) > time.time() + 3000, (s, r))
time.sleep(2); rc, so, _ = sh("systemd-inhibit", "--list", "--no-legend"); check("…a real systemd sleep lock is held", "Nova" in so and "sleep" in so, so)
s, r = d.call("POST", "/api/v1/power/keep-awake", {"off": True}); time.sleep(2); rc, so, _ = sh("systemd-inhibit", "--list", "--no-legend")
check("…and let go when turned off", s == 200 and r.get("on") is False and "Kept awake" not in so, (r, so))
s, r = d.call("POST", "/api/v1/power/keep-awake", {"hours": 500}); check("…a silly length is refused", s == 400, (s, r))

print("\nCPU power")
s, r = d.call("GET", "/api/v1/power/cpu"); check("its settings and what this machine supports", s == 200 and r.get("plan") == "full" and "supported" in r, (s, r))
rc, so, _ = sh("systemctl", "is-active", "nova-cpupower"); check("…the service that holds them runs", so.strip() == "active", so)
s, r = d.call("POST", "/api/v1/power/cpu", {"plan": "balanced", "watts": 45, "temp": 85}); check("…a plan and both limits are saved (no fingerprint needed)", s == 200 and (r.get("plan"), r.get("watts"), r.get("temp")) == ("balanced", 45, 85), (s, r))
s, r = d.call("POST", "/api/v1/power/cpu", {"plan": "turbo", "watts": 5, "temp": 200}); check("…nonsense is refused", s == 400, (s, r))
s, r = d.call("POST", "/api/v1/power/cpu", {"plan": "full", "watts": 0, "temp": 0}); check("…and back to full speed with no limits", s == 200 and (r.get("plan"), r.get("watts"), r.get("temp")) == ("full", 0, 0), (s, r))

print("\nThe monitor and the nova command")
end = time.time() + 120
while time.time() < end and not os.path.exists("/var/lib/nova-alerts/www/status.json"): time.sleep(2)
s, r = d.call("GET", "/api/v1/status"); check("the monitor writes the status", s == 200 and r.get("level") in ("ok", "warning", "critical") and "storage" in r.get("metrics", {}), (s, str(r)[:300]))
try: wt = json.load(open("/var/lib/nova-alerts/www/status.json")).get("waiting")
except (OSError, ValueError) as e: wt = str(e)
check("…with how many approvals wait (counts only, for hub apps)", isinstance(wt, dict) and set(wt) == {"browsers", "actions"}, wt)
try: hs = json.load(open("/var/lib/nova-alerts/www/status.json"))
except (OSError, ValueError) as e: hs = {"error": str(e)}
check("…whether setup is done and where Nova answers (for hub apps)", hs.get("setup", {}).get("done") is True and hs.get("ports", {}).get("https") == 8495
      and hs.get("urls", {}).get("local") == "https://127.0.0.1:8495" and hs.get("urls", {}).get("home", "").startswith("https://"), {k: hs.get(k) for k in ("setup", "ports", "urls")})
check("…and the check-up's findings", isinstance(hs.get("doctor"), list) and any(c.get("title") == "Nova is running" for c in hs.get("doctor", [])), str(hs.get("doctor"))[:300])
rc, so, se = sh("sudo", "nova", "status", "--json")
try: sj = json.loads(so)
except ValueError: sj = {}
check("nova status --json", rc == 0 and sj.get("running") is True and sj.get("home", "").startswith("https://") and isinstance(sj.get("devices"), int), so[-300:])
rc, so, se = sh("sudo", "nova", "doctor", "--json")
try: dj = json.loads(so)
except ValueError: dj = {}
check("nova doctor --json", rc in (0, 1) and isinstance(dj.get("checks"), list) and "ok" in dj, so[-300:])
rc, so, se = sh("sudo", "nova", "status"); check("nova status", rc == 0 and "nova-api" in so and "~" not in so.splitlines()[0], so[-400:])
rc, so, se = sh("sudo", "nova", "devices"); check("nova devices", rc == 0 and "CI test device" in so, so[-300:])
rc, so, se = sh("sudo", "nova", "log", "5"); check("nova log reads like sentences", rc == 0 and "/api/v1/" in so and '{"' not in so, so[-300:])
rc, so, se = sh("sudo", "nova", "approve", "ZZZZZZ"); check("a wrong approval code answers at once", rc == 1 and "Nothing is waiting" in so, (rc, so[-200:]))


print("\nAlerts reach Discord (a stand-in for it on this machine)")
import http.server, threading
posts = []
class Hook(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        posts.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")); self.send_response(204); self.end_headers()
    def log_message(self, *a): pass
hook = http.server.HTTPServer(("127.0.0.1", 0), Hook); threading.Thread(target=hook.serve_forever, daemon=True).start()
sh("sudo", "python3", "-c", "import json; p='/etc/nova-alerts/config.json'; c=json.load(open(p)); c['discord_webhook']='http://127.0.0.1:%d/hook'; json.dump(c, open(p,'w'))" % hook.server_address[1])
rc, so, se = sh("sudo", "nova", "alert", "warning", "Hello Discord from the test", "A test alert.")
end = time.time() + 90
while time.time() < end and not any("Hello Discord from the test" in json.dumps(p) for p in posts): time.sleep(2)
check("an alert is posted to the webhook", any("Hello Discord from the test" in json.dumps(p) for p in posts), (rc, se[-200:], posts[-2:]))
rc, so, se = sh("systemctl", "is-failed", "nova-alerts.service"); check("…and the monitor's pass finished properly", so.strip() != "failed", so)
s, r = d.call("GET", "/api/v1/events"); check("…and it's in the Inbox too", s == 200 and "Hello Discord from the test" in json.dumps(r), str(r)[:300])
sh("sudo", "python3", "-c", "import json; p='/etc/nova-alerts/config.json'; c=json.load(open(p)); c['discord_webhook']=''; json.dump(c, open(p,'w'))")

print("\nInstant alerts on one open answer (events/stream)")
import queue
def stream(dev, path, timeout=60):
    """A signed GET read line by line on a thread: ("status", code), then ("line", text)…, then ("end", why)."""
    ts = str(int(time.time() * 1000)); nonce = secrets.token_urlsafe(18)
    msg = "\n".join(["GET", path, ts, nonce, hashlib.sha256(b"").hexdigest()]).encode()
    h = {"X-Nova-Device": dev.id, "X-Nova-Time": ts, "X-Nova-Nonce": nonce,
         "X-Nova-Signature": base64.b64encode(dev.k.sign(msg, ec.ECDSA(hashes.SHA256()))).decode()} if dev else {}
    out = queue.Queue()
    def run():
        try:
            with urllib.request.urlopen(urllib.request.Request(BASE + path, headers=h), timeout=timeout) as r:
                out.put(("status", r.status))
                while True:
                    line = r.readline()
                    if not line: break
                    out.put(("line", line.decode().rstrip("\n")))
            out.put(("end", "closed"))
        except urllib.error.HTTPError as e: out.put(("status", e.code)); out.put(("end", "refused"))
        except Exception as e: out.put(("end", str(e)))
    threading.Thread(target=run, daemon=True).start()
    return out
def until(q, pred, secs):
    """Lines from the stream until pred(line) is true (returns that line) or time runs out / it ends (None)."""
    end = time.time() + secs
    while time.time() < end:
        try: kind, v = q.get(timeout=max(0.1, end - time.time()))
        except queue.Empty: return None
        if kind == "line" and pred(v): return v
        if kind == "end": return None
    return None
q1 = stream(d, f"/api/v1/events/stream?since={time.time()}&beat=3")
st = q1.get(timeout=10)
hello = until(q1, lambda l: l.startswith("data:"), 5)
check("it opens at once and says how often it checks in", st == ("status", 200) and hello and json.loads(hello[5:]).get("beat") == 3, (st, hello))
check("…a heartbeat comes when nothing happens", until(q1, lambda l: l == ":", 8) is not None)
sh("sudo", "nova", "alert", "warning", "Stream test alert", "From the CI stream test.")
got = until(q1, lambda l: l.startswith("data:") and "Stream test alert" in l, 45)
check("…an alert arrives on it as it happens", got is not None and json.loads(got[5:])["events"][0]["title"] == "Stream test alert", got)
q2 = stream(d, f"/api/v1/events/stream?since={time.time()}&beat=3")
bye = until(q1, lambda l: l.startswith("data:") and "reason" in l, 8)
check("…the same device opening another one ends the first", bye is not None and json.loads(bye[5:]).get("reason") == "replaced", bye)
q3 = stream(None, "/api/v1/events/stream")
check("…and it isn't open to anyone unsigned", q3.get(timeout=10) == ("status", 401))

print("\nNotification settings")
s, r = d.call("GET", "/api/v1/notify"); check("USB drives can be switched off (boards that show up as drives)", s == 200 and r.get("push_usb_drives") is True, (s, r))
s, r = d.call("POST", "/api/v1/notify", {"push_usb_drives": False}); s2, r2 = d.call("GET", "/api/v1/notify")
check("…and the choice is kept", s == 200 and r2.get("push_usb_drives") is False, (s, r, r2))
rc, so, _ = sh("sudo", "python3", "-c", "import json; print(json.load(open('/var/lib/nova-api/notify.json')).get('push_usb_drives'))")
check("…where the monitor reads it", so.strip() == "False", so)
d.call("POST", "/api/v1/notify", {"push_usb_drives": True})

print("\nApp store: FileBrowser Quantum installs and stays up")
def task(kind, spec, secs=300):
    rc, so, se = sh("sudo", "/usr/lib/nova-api/helper", "task-start", kind, json.dumps(spec))
    try: tid = json.loads(so)["id"]
    except (ValueError, KeyError): return {"state": "not started", "error": (so + se)[-300:]}
    end = time.time() + secs
    while time.time() < end:
        rc, so, _ = sh("sudo", "/usr/lib/nova-api/helper", "task-status", tid)
        try: t = json.loads(so)
        except ValueError: t = {}
        if t.get("state") not in (None, "running"): return t
        time.sleep(3)
    return {"state": "timed out"}
t = task("store-install", {"id": "filebrowser"})
check("it installs from the store", t.get("state") == "done", (t.get("state"), t.get("error"), (t.get("log") or [])[-3:]))
rc, so, _ = sh("docker", "inspect", "-f", "{{.State.Status}} {{.RestartCount}}", "filebrowser")
check("…and keeps running (its data folder belongs to the user it runs as)", so.split()[:2] == ["running", "0"], so)
rc, logs, _ = sh("sudo", "docker", "logs", "filebrowser")
pw = next((l.split()[-1].split("\x1b")[0] for l in logs.splitlines() if "initial admin password" in l), "")
try:
    with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:8180/api/auth/login?username=admin", method="POST", headers={"X-Password": pw}), timeout=10) as r: st, body = r.status, r.read()
except urllib.error.HTTPError as e: st, body = e.code, e.read()
except Exception as e: st, body = -1, str(e).encode()
check("…its first login asks you to choose your own password", pw and st == 403 and b"password change" in body, (bool(pw), st, body[:120]))
t = task("store-uninstall", {"id": "filebrowser"})
check("…and uninstalls cleanly", t.get("state") == "done" and sh("docker", "inspect", "filebrowser")[0] != 0, (t.get("state"), t.get("error")))

print("\nThe Nova Server window")
p = subprocess.Popen(["sudo", "/usr/sbin/nova-gui", "--serve", "--print-url"], stdout=subprocess.PIPE, text=True)
url = (p.stdout.readline() or "").strip(); check("starts and gives its address", url.startswith("http://localhost:") and "?k=" in url, url[:40])
base, key = url.split("/?k=")[0], url.split("?k=")[-1].split("&")[0]
def g(path, body=None):
    rq = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, method="POST" if body is not None else "GET", headers={"X-Nova-Key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(rq, timeout=60) as r_: return r_.status, json.loads(r_.read())
    except urllib.error.HTTPError as e: return e.code, {}
s, r = g("/api/state"); check("shows the state", s == 200 and r.get("running") and any(x["name"] == "CI test device" for x in r.get("devices", [])), (s, str(r)[:300]))
s, r = g("/api/pair", {}); check("pairs with a QR", r.get("ok") and r.get("svg", "").startswith("<svg"), str(r)[:200]); g("/api/pair/cancel", {})
s, r = g("/api/doctor"); check("runs the check-up", s == 200 and any(c["title"] == "Nova is running" for c in r.get("checks", [])), str(r)[:300])
g("/api/quit", {})

print("\nFingerprint confirmation and the Terminal")
s, r = d.call("GET", "/api/v1/ssh-hostkeys")
check("the Terminal gets the server's SSH addresses", s == 200 and r.get("hosts") and all(h.get("host") for h in r["hosts"]), (s, str(r)[:300]))
suk = ec.generate_private_key(ec.SECP256R1()); supem = suk.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
s, r = d.call("POST", "/api/v1/device/stepup-key", {"public_key": supem}); check("from home, a phone turns on fingerprint confirmation at once", s == 200, (s, r))
s, r = d.call("GET", "/api/v1/whoami"); check("whoami says it's on", r.get("stepup") is True, r)
s, r = d.call("POST", "/api/v1/device/stepup-key", {"public_key": supem}); check("a second key is refused (re-pair to replace it)", s == 409, (s, r))

rc, so, se = sh("sudo", "nova", "remove", "CI test device"); s, r = d.call("GET", "/api/v1/whoami")
check("a removed device is locked out", rc == 0 and s == 401, (rc, s))
print(f"\n{'ALL PASSED' if not fails else str(len(fails)) + ' FAILED: ' + '; '.join(fails)}")
sys.exit(1 if fails else 0)
