#!/usr/bin/env python3
"""Which environment change makes the binary crash?  python tests/diag_env.py PATH-TO-BINARY
Starts `--nython-version` with one change at a time (used by CI when the smoke test fails)."""
import os, subprocess, sys, tempfile

exe = os.path.abspath(sys.argv[1])
home = tempfile.mkdtemp(prefix="nython-diag-")


def go(label, env=None, cwd=None, stdin=subprocess.DEVNULL, capture=True):
    kw = dict(env=env, cwd=cwd, stdin=stdin)
    if capture:
        kw.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        r = subprocess.run([exe, "--nython-version"], timeout=120, **kw)
        out = (r.stdout or b"").decode(errors="replace").strip()[:60] if capture else ""
        print("%-34s exit %-11s %s" % (label, r.returncode, out), flush=True)
    except Exception as e:
        print("%-34s %r" % (label, e), flush=True)


def env_with(**kw):
    e = dict(os.environ)
    e.update(kw)
    return e


go("plain, inherited streams", capture=False, stdin=None)
go("captured output")
go("stdin=None", stdin=None)
go("+ HOME", env_with(HOME=home))
go("+ USERPROFILE", env_with(USERPROFILE=home))
go("+ NYTHON_HOME", env_with(NYTHON_HOME=os.path.join(home, ".nython")))
go("+ NYTHON_AUTOINSTALL=no", env_with(NYTHON_AUTOINSTALL="no"))
go("+ PYTHONPATH empty", env_with(PYTHONPATH=""))
go("cwd = private temp folder", cwd=home)
