"""
Every server module the code imports must be in every platform's package (CI, ci.yml). A module left out only shows up
as a crash on that platform: cpupower.py missing from the .deb (1.0.0-beta.3) and files.py from the Windows zip
(1.0.0-beta.8) were both found late. When a module is meant for some platforms only, list it below with why.
"""
import glob, os, re, sys

API = "server/api"
LINUX_ONLY = {   # what imports them is refused on Windows/macOS (plat.WITHOUT, winhost/machost SHARED)
    "storage", "partitions", "diag", "apps", "appfix", "backups", "labs", "freeup", "cpupower", "cfsync", "preflight"}
NOT_LINUX = {"autosetup", "selfupdate"}          # the Windows/macOS setup and updater (Linux: postinst and nova-update)
PACKAGES = {"packaging/build-deb.sh": NOT_LINUX | {"winhost", "machost"},
            "packaging/build-win.sh": LINUX_ONLY | {"machost"},
            "packaging/build-mac.sh": LINUX_ONLY | {"winhost"}}

mods = {os.path.basename(p)[:-3] for p in glob.glob(f"{API}/*.py")}
imported = set()
for p in glob.glob(f"{API}/*.py") + [f"{API}/nova", f"{API}/nova-gui", "server/monitor/nova_alerts.py"]:
    for m in re.findall(r"^\s*(?:import|from)\s+([a-zA-Z_][a-zA-Z0-9_]*)", open(p, encoding="utf-8").read(), re.M):
        if m in mods: imported.add(m)
bad = 0
for script, skip in PACKAGES.items():
    text = open(script, encoding="utf-8").read()
    missing = sorted(m for m in imported - skip if f"{m}.py" not in text)
    if missing: bad += 1; print(f"{script}: not packaged, but imported: {', '.join(m + '.py' for m in missing)}")
    stale = sorted(m for m in skip & mods if f"{m}.py" in text and script != "packaging/build-deb.sh" and m in LINUX_ONLY)
    if stale: print(f"{script}: packaged although listed as Linux-only (remove it from LINUX_ONLY?): {', '.join(stale)}")
print("packages: every imported module is packaged" if not bad else "")
sys.exit(1 if bad else 0)
