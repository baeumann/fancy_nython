#!/usr/bin/env python3
"""Smoke test for a built nython binary (also works on nython.py with `python`).

    python tests/smoke.py dist/nython-linux-x86_64/nython
    python tests/smoke.py dist/nython-linux-x86_64/nython --import requests --import yaml --network

Runs the binary with a private HOME, so nothing of the machine's Python or earlier installs is involved.
"""
import argparse, os, subprocess, sys, tempfile, textwrap, time, urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("exe", nargs="+", help="the binary (or: python nython.py)")
ap.add_argument("--import", dest="imports", action="append", default=[], help="a module that must be bundled")
ap.add_argument("--network", action="store_true", help="also test `pip install` and on-demand installs (needs PyPI)")
args = ap.parse_args()
# `exe` may be a command line: tests/smoke.py python nython.py  /  tests/smoke.py ./nython
def _resolve(x):                                       # the tests run in another folder, so paths must be absolute
    for cand in (x, x + ".exe"):
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return x


EXE = [_resolve(x) for x in args.exe]
home = tempfile.mkdtemp(prefix="nython-smoke-")
env = dict(os.environ, HOME=home, NYTHON_HOME=os.path.join(home, ".nython"),
           NYTHON_AUTOINSTALL="no", PYTHONPATH="")
failed = []
POOL_TIMEOUT = 90


def kill_tree(p):
    """Kill the process AND its children.  The onefile launcher is only the parent of the real program, so a plain
    kill() would leave the child alive holding our pipes (and subprocess.run(timeout=...) would then wait forever)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, stdin=subprocess.DEVNULL)
        else:
            import signal
            os.killpg(p.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        p.kill()
    except Exception:
        pass


class Result:
    def __init__(self, returncode, stdout, stderr):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def run(*a, input=None, timeout=120, extra_env=None):
    p = subprocess.Popen(EXE + list(a), stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         env=dict(env, **(extra_env or {})), cwd=home, start_new_session=(os.name != "nt"))
    try:
        out, err = p.communicate(input, timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        kill_tree(p)
        try:
            out, err = p.communicate(timeout=15)
        except Exception:
            out, err = "", ""
        rc, err = "TIMEOUT after %ss" % timeout, (err or "") + "\n(killed after %s s)" % timeout
    return Result(rc, out or "", "[exit code %s] %s" % (rc, err or ""))


def _clip(t, head=2500, tail=1200):
    return t if len(t) <= head + tail else t[:head] + "\n   [... cut ...]\n" + t[-tail:]


def check(name, ok, detail=""):
    print(("  ok    " if ok else "  FAIL  ") + name + ("" if ok else "   -> " + _clip(detail.strip())), flush=True)
    if not ok:
        failed.append(name)


def write(name, text):
    p = os.path.join(home, name)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(text))
    return p


r = run("--version"); check("--version looks like python's", r.stdout.startswith("Python "), r.stdout + r.stderr)
r = run("--nython-version"); check("--nython-version", r.stdout.startswith("nython "), r.stdout + r.stderr)
r = run("-c", "import sys; print(sys.argv[1:], 6*7)", "x", "y"); check("-c with arguments", "['x', 'y'] 42" in r.stdout, r.stdout + r.stderr)
r = run("-", input="print('stdin program')"); check("program from stdin", "stdin program" in r.stdout, r.stderr)
r = run("-c", "raise SystemExit(3)"); check("exit code is passed on", r.returncode == 3, str(r.returncode))
r = run("-c", "raise ValueError('boom')"); check("exception -> exit 1 + traceback", r.returncode == 1 and "ValueError: boom" in r.stderr, r.stderr)

p = write("job.py", """
    import sys, os, subprocess, multiprocessing as mp
    def sq(x): return x * x
    if __name__ == "__main__":
        print("args", sys.argv[1:])
        out = subprocess.run([sys.executable, "-c", "print('child', 1+1)"], capture_output=True, text=True).stdout.strip()
        print(out)
        with mp.get_context("spawn").Pool(2) as pool: print("pool", pool.map(sq, range(5)))
        q = mp.get_context("spawn").Queue(); pr = mp.get_context("spawn").Process(target=q.put, args=("via process",)); pr.start(); print(q.get(timeout=30)); pr.join()
    """)
r = run("-c", "import sys, os; print('sys.executable', sys.executable); print('base', getattr(sys, '_base_executable', None)); "
        "print('orig_argv', getattr(sys, 'orig_argv', None)); print('onefile env', [k for k in os.environ if 'NUITKA' in k])")
print("  info  " + r.stdout.replace("\n", "\n        ").strip(), flush=True)

write("t_args.py", "import sys\nprint('args', sys.argv[1:])\n")
r = run("t_args.py", "a", "b", timeout=60); check("script + args", "args ['a', 'b']" in r.stdout, r.stdout + r.stderr)
write("t_child.py", "import sys, subprocess\n"
      "r = subprocess.run([sys.executable, '-c', \"print('child', 1+1)\"], capture_output=True, text=True, timeout=45)\n"
      "print(r.stdout.strip(), r.stderr[-300:])\n")
r = run("t_child.py", timeout=60); check("sys.executable starts nython again", "child 2" in r.stdout, r.stdout + r.stderr)
write("t_pool.py", "import faulthandler, logging, multiprocessing as mp, os, sys\n"
      "faulthandler.dump_traceback_later(%d, exit=True)      # a hang prints every thread's stack to stderr\n"
      "def say(*a):\n    print(*a, file=sys.stderr, flush=True)\n    open('pool.log', 'a').write(' '.join(map(str, a)) + '\\n')\n"
      "def sq(x):\n    say('worker', os.getpid(), 'got', x)\n    return x * x\n"
      "def up():\n    say('worker', os.getpid(), 'up')\n    faulthandler.dump_traceback_later(%d, exit=True)\n"
      "if __name__ == '__main__':\n"
      "    mp.log_to_stderr(logging.INFO)\n"
      "    say('parent', os.getpid(), 'creating the pool')\n"
      "    pool = mp.get_context('spawn').Pool(2, initializer=up)\n"
      "    say('pool created')\n"
      "    print('pool', pool.map(sq, range(5)), flush=True)\n"
      "    pool.close(); pool.join(); say('pool closed')\n" % (POOL_TIMEOUT - 35, POOL_TIMEOUT - 25))
r = run("t_pool.py", timeout=POOL_TIMEOUT, extra_env={"NYTHON_MP_LOG": os.path.join(home, "mp_child.log")})
extra = ""
for name in ("pool.log", "mp_child.log"):                      # spawn children on Windows have no stderr: they log to files
    if os.path.exists(os.path.join(home, name)):
        extra += "\n--- %s ---\n%s" % (name, open(os.path.join(home, name), errors="replace").read()[-1500:])
check("multiprocessing (spawn) Pool", "pool [0, 1, 4, 9, 16]" in r.stdout, extra + "\n" + r.stdout + r.stderr)
write("t_proc.py", "import multiprocessing as mp\n"
      "if __name__ == '__main__':\n"
      "    ctx = mp.get_context('spawn'); q = ctx.Queue(); pr = ctx.Process(target=q.put, args=('via process',)); pr.start()\n"
      "    print(q.get(timeout=30)); pr.join()\n")
r = run("t_proc.py", timeout=90); check("multiprocessing (spawn) Process", "via process" in r.stdout, r.stdout + r.stderr)

r = run("-m", "json.tool", input='{"b": 1, "a": [1, 2]}'); check("-m json.tool", '"a": [' in r.stdout, r.stdout + r.stderr)
write("test_one.py", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): self.assertTrue(True)\n")
r = run("-m", "unittest", "test_one"); check("-m unittest", r.returncode == 0 and "OK" in r.stderr, r.stderr)

r = run("--self-test", timeout=180); check("--self-test (stdlib + zlib/ssl/sqlite checks)", r.returncode == 0, r.stdout + r.stderr)
r = run("--info"); check("--info", "nython" in r.stdout and "pylibs" in r.stdout, r.stdout + r.stderr)
r = run("--shims", os.path.join(home, "bin")); check("--shims", r.returncode == 0 and os.listdir(os.path.join(home, "bin")), r.stdout + r.stderr)

port = 18000 + os.getpid() % 1000
srv = subprocess.Popen(EXE + ["-m", "http.server", str(port), "--bind", "127.0.0.1"], cwd=home, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                       start_new_session=(os.name != "nt"))
try:
    code = None
    for _ in range(40):
        try:
            code = urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=2).status; break
        except Exception:
            time.sleep(0.5)
    check("-m http.server answers", code == 200, str(code))
finally:
    kill_tree(srv)
    try: srv.wait(timeout=10)
    except Exception: pass

for m in args.imports:
    r = run("-c", "import %s; print('ok')" % m); check("bundled module: " + m, "ok" in r.stdout, r.stderr)

if args.network:
    r = run("pip", "install", "six", timeout=300); check("pip install six", r.returncode == 0, r.stdout + r.stderr)
    r = run("-c", "import six; print(six.__version__)"); check("installed package imports", r.returncode == 0, r.stderr)
    write("auto.py", "import tzdata\nprint('tzdata', tzdata.IANA_VERSION)\n")
    r = run("auto.py", extra_env={"NYTHON_AUTOINSTALL": "yes"}, timeout=300)
    check("NYTHON_AUTOINSTALL=yes installs a missing import and carries on", "tzdata 20" in r.stdout, r.stdout + r.stderr)
    r = run("-c", "import tomli_w", extra_env={"NYTHON_AUTOINSTALL": "ask"}, timeout=120)
    check("no terminal -> never prompts (does not hang)", r.returncode == 1, r.stdout + r.stderr)

print("\n%s: %d check(s) failed" % ("FAILED" if failed else "all passed", len(failed)) if failed else "\nall checks passed")
sys.exit(1 if failed else 0)
