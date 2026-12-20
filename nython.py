#!/usr/bin/env python3
"""nython - a native, self-contained Python for servers.

One binary, no Python installation, no container image:

    nython script.py args        like   python script.py args
    nython -c "print(1)"         nython -m http.server 8000
    nython pip install requests  packages come from PyPI wheels, on demand
    nython --info                versions, paths, settings

Compile it with build.py (Nuitka).  Run from source it is just a thin `python`.
This file is pure standard library.
"""
import sys, os, re, shutil, platform, traceback, builtins, types, tempfile, atexit, shlex

VERSION = "1.0.0"

FROZEN = bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def _bundle_hints():
    """Never called.  Compilers only pack what they can see being imported, so this lists the
    standard library for scripts run by the built-in Python.
    Something missing?  Add it here, or build with --include-package=NAME (Nuitka)
    / --hidden-import NAME (PyInstaller)."""
    import abc, argparse, array, ast, asyncio, base64, binascii, bisect, bz2, calendar, cmd, code
    import codeop, collections.abc, colorsys, concurrent.futures, configparser, contextlib
    import contextvars, copy, copyreg, csv, dataclasses, datetime, decimal, difflib, dis, enum
    import errno, fileinput, fnmatch, fractions, ftplib, functools, getopt, getpass, gettext, glob
    import graphlib, gzip, hashlib, heapq, hmac, html.entities, html.parser, http.client
    import http.cookiejar, http.cookies, http.server, imaplib, importlib.metadata
    import importlib.resources, importlib.util, inspect, io, ipaddress, itertools, json, json.tool
    import keyword, linecache, locale, logging.config, logging.handlers, lzma, math, mimetypes
    import multiprocessing, multiprocessing.pool, numbers, operator, optparse, pathlib, pickle
    import pkgutil, platform, poplib, pprint, queue, random, reprlib, runpy, sched, secrets, select
    import selectors, shlex, shutil, signal, smtplib, socket, socketserver, sqlite3, ssl, stat
    import statistics, string, struct, subprocess, sysconfig, tarfile, tempfile, textwrap, threading
    import time, timeit, token, tokenize, traceback, tracemalloc, types, typing, unicodedata
    import unittest, unittest.mock, urllib.error, urllib.parse, urllib.request, urllib.robotparser
    import uuid, warnings, weakref, webbrowser, wsgiref.simple_server, xml.dom.minidom
    import xml.etree.ElementTree, xml.sax, xmlrpc.client, xmlrpc.server, zipfile, zlib, zoneinfo
    import email.header, email.message, email.mime.multipart, email.mime.text, email.parser, email.utils
    try: import tomllib                                          # 3.11+
    except ImportError: pass
    try: import msvcrt, winreg, ctypes.wintypes                  # Windows only
    except ImportError: pass
    try: import fcntl, termios, tty, pty, pwd, grp, resource     # POSIX only
    except ImportError: pass


def _self_exe():
    """What to re-launch: the built binary, or the interpreter that runs the source.
    A Nuitka build reports a made-up sys.executable inside its unpack folder (on macOS that file exists but is not
    executable), while sys._base_executable / sys.orig_argv[0] still name the real file: use those first when frozen."""
    orig = getattr(sys, "orig_argv", None) or [None]
    cands = [getattr(sys, "_base_executable", None), orig[0], sys.executable, sys.argv[0]]
    if not FROZEN:
        cands = [sys.executable] + cands
    for c in cands:
        if not c:
            continue
        if not os.path.dirname(c):                       # a bare name typed in a shell
            c = shutil.which(c) or c
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return os.path.abspath(c)
    return os.path.abspath(sys.argv[0])


def _nython_home():
    return os.environ.get("NYTHON_HOME") or os.path.join(os.path.expanduser("~"), ".nython")


def _py_lib_dirs():
    """Where packages live that the stdlib does not have: <folder of the binary>/pylibs (read-only deployments: put
    packages there) and $NYTHON_HOME/pylibs (default ~/.nython/pylibs, where `pip install` and on-demand installs go)."""
    base = getattr(globals().get("__compiled__"), "containing_dir", None)    # Nuitka (also in onefile)
    if not base:
        base = os.path.dirname(os.path.realpath(_self_exe()))
    return [os.path.join(base, "pylibs"), os.path.join(_nython_home(), "pylibs")]


# ── Packages on demand: a small pip for the built-in Python (pure stdlib) ────────────────────────────────────────
# `python -m pip install X` and, when a script imports something that is missing, the same thing on the fly:
# the wheel comes from PyPI, is checked against PyPI's SHA-256 and unpacked into ~/.nython/pylibs.
AUTOINSTALL_ENV = "NYTHON_AUTOINSTALL"             # ask (default) | yes | no
PYPI_URL = os.environ.get("NYTHON_PYPI", "https://pypi.org").rstrip("/")

_IMPORT_TO_DIST = {                               # import name -> PyPI project, where the two differ
    "cv2": "opencv-python", "PIL": "pillow", "yaml": "pyyaml", "sklearn": "scikit-learn", "skimage": "scikit-image",
    "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "serial": "pyserial", "OpenSSL": "pyopenssl",
    "Crypto": "pycryptodome", "attr": "attrs", "dotenv": "python-dotenv", "jwt": "pyjwt", "magic": "python-magic",
    "docx": "python-docx", "pptx": "python-pptx", "git": "gitpython", "zmq": "pyzmq", "usb": "pyusb",
    "win32api": "pywin32", "win32com": "pywin32", "win32gui": "pywin32", "pythoncom": "pywin32",
    "mpl_toolkits": "matplotlib", "Xlib": "python-xlib", "gi": "pygobject", "fitz": "pymupdf", "lxml": "lxml",
    "pkg_resources": "setuptools", "markdown": "markdown", "slugify": "python-slugify", "socks": "pysocks",
    "psycopg2": "psycopg2-binary", "MySQLdb": "mysqlclient", "ruamel": "ruamel.yaml", "google": None,
}
_NEVER_FETCH = {"tkinter", "readline", "curses", "msvcrt", "winreg", "pwd", "grp", "fcntl", "termios", "resource",
                "posix", "nt", "_winapi", "__main__", "sitecustomize", "usercustomize"}


def _pip_norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _pip_http(url, want_json=True):
    import urllib.request, urllib.error
    req = urllib.request.Request(url, headers={"User-Agent": "nython-pip", "Accept": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if not want_json:
        return r
    import json
    with r:
        return json.loads(r.read().decode("utf-8"))


# versions -------------------------------------------------------------------------------------------------------
def _pip_rel(v):
    m = re.match(r"^\s*v?(?:\d+!)?(\d+(?:\.\d+)*)", str(v))
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def _pip_is_pre(v):
    return bool(re.search(r"(a|b|rc|alpha|beta|c|pre|preview|dev)[-_.]?\d*", re.sub(r"^\s*v?[\d.]+", "", str(v).lower())
                          .replace("post", "")))


def _pip_cmp(a, b):
    n = max(len(a), len(b)); a = a + (0,) * (n - len(a)); b = b + (0,) * (n - len(b))
    return (a > b) - (a < b)


def _pip_spec_ok(ver, spec):
    """Does version `ver` satisfy a specifier text such as '>=1.2,<3' or '~=2.1'?  (simplified PEP 440)"""
    cur = _pip_rel(ver)
    if cur is None:
        return True
    for op, v in re.findall(r"(===|==|!=|~=|>=|<=|>|<)\s*([^,\s;]+)", spec or ""):
        if v.endswith(".*"):
            pre = _pip_rel(v[:-2])
            same = pre is not None and cur[:len(pre)] == pre
            ok = same if op == "==" else (not same) if op == "!=" else True
        else:
            want = _pip_rel(v)
            if want is None:
                continue
            c = _pip_cmp(cur, want)
            if op in ("==", "==="): ok = c == 0
            elif op == "!=": ok = c != 0
            elif op == ">=": ok = c >= 0
            elif op == "<=": ok = c <= 0
            elif op == ">": ok = c > 0
            elif op == "<": ok = c < 0
            else:                                              # ~=
                ok = c >= 0 and cur[:max(len(want) - 1, 1)] == want[:max(len(want) - 1, 1)]
        if not ok:
            return False
    return True


# environment markers ("; python_version < '3.8' and sys_platform == 'win32'") ---------------------------------------
def _pip_marker_ok(marker, extra=""):
    if not marker or not marker.strip():
        return True
    env = {"python_version": "%d.%d" % sys.version_info[:2], "python_full_version": platform.python_version(),
           "sys_platform": sys.platform, "platform_system": platform.system(), "platform_machine": platform.machine(),
           "os_name": os.name, "implementation_name": sys.implementation.name, "extra": extra,
           "platform_python_implementation": platform.python_implementation(),
           "platform_release": platform.release(), "platform_version": platform.version(),
           "implementation_version": platform.python_version()}
    toks = re.findall(r"\(|\)|[A-Za-z_][A-Za-z_.0-9]*|===|==|!=|~=|>=|<=|>|<|'[^']*'|\"[^\"]*\"", marker)
    pos = [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def take():
        pos[0] += 1; return toks[pos[0] - 1]

    def atom():
        t = take()
        if t[0] in "'\"": return t[1:-1], False
        return env.get(t, ""), t in ("python_version", "python_full_version", "implementation_version")

    def factor():
        if peek() == "(":
            take(); r = expr(); take(); return r
        l, lv = atom()
        op = take()
        if op == "not": take(); op = "not in"
        r, rv = atom()
        if op in ("in", "not in"):
            res = l in r
            return res if op == "in" else not res
        if lv or rv:
            return _pip_spec_ok(l, op + r)
        if op in ("==", "==="): return _pip_norm(l) == _pip_norm(r) if "extra" in marker else l == r
        if op == "!=": return l != r
        return False

    def term():
        r = factor()
        while peek() == "and":
            take(); r = factor() and r
        return r

    def expr():
        r = term()
        while peek() == "or":
            take(); r = term() or r
        return r
    try:
        return bool(expr())
    except Exception:
        return True


def _pip_parse_req(text):
    """'requests[socks]>=2.0 ; python_version>"3"' -> (name, specifier, extras, marker)"""
    body, _, marker = text.partition(";")
    m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?\s*\(?\s*([^)]*?)\s*\)?\s*$", body)
    if not m:
        return None
    return m.group(1), m.group(3) or "", [e.strip() for e in (m.group(2) or "").split(",") if e.strip()], marker.strip()


# which wheels fit this interpreter -------------------------------------------------------------------------------
def _pip_machine():
    m = platform.machine().lower()
    return {"amd64": "x86_64", "x86_64": "x86_64", "x64": "x86_64", "arm64": "arm64", "aarch64": "aarch64"}.get(m, m)


def _pip_plat_ok(tag):
    if tag == "any":
        return True
    arch = _pip_machine()
    if sys.platform == "win32":
        if sys.maxsize < 2 ** 32: return tag == "win32"
        return tag == {"x86_64": "win_amd64", "arm64": "win_arm64", "aarch64": "win_arm64"}.get(arch)
    if sys.platform == "darwin":
        m = re.match(r"macosx_(\d+)_(\d+)_(\w+)$", tag)
        if not m: return False
        major, minor, a = int(m.group(1)), int(m.group(2)), m.group(3)
        if a not in (arch, "universal2") or (a == "universal2" and arch not in ("x86_64", "arm64")): return False
        try:
            cur = tuple(int(x) for x in platform.mac_ver()[0].split(".")[:2])
        except Exception:
            cur = (11, 0)
        if major >= 11: return major <= cur[0]
        return cur[0] >= 11 or minor <= (cur[1] if len(cur) > 1 else 0)
    if sys.platform.startswith("linux"):
        a = "aarch64" if arch in ("arm64", "aarch64") else arch
        m = re.match(r"(manylinux|musllinux)_(\d+)_(\d+)_(\w+)$", tag)
        legacy = {"manylinux1": (2, 5), "manylinux2010": (2, 12), "manylinux2014": (2, 17)}
        if not m:
            m2 = re.match(r"(manylinux\w+?)_(\w+)$", tag)
            if not m2 or m2.group(1) not in legacy: return False
            need, wa, kind = legacy[m2.group(1)], m2.group(2), "manylinux"
        else:
            kind, need, wa = m.group(1), (int(m.group(2)), int(m.group(3))), m.group(4)
        if wa != a: return False
        try:
            libc = os.confstr("CS_GNU_LIBC_VERSION") or ""
        except (ValueError, OSError, AttributeError):
            libc = ""
        if kind == "manylinux":
            mm = re.search(r"glibc\s+(\d+)\.(\d+)", libc)
            return bool(mm) and need <= (int(mm.group(1)), int(mm.group(2)))
        return not libc                                         # musllinux: only on a musl system
    return False


def _pip_wheel_rank(filename):
    """None if the wheel does not fit this interpreter, else a number (higher = more specific = better)."""
    m = re.match(r"^(.+?)-(.+?)(?:-(\d[^-]*))?-([^-]+)-([^-]+)-([^-]+)\.whl$", filename)
    if not m:
        return None
    py_tags, abi_tags, plat_tags = m.group(4).split("."), m.group(5).split("."), m.group(6).split(".")
    minor = sys.version_info[1]
    cp = "cp3%d" % minor
    best = None
    for py in py_tags:
        for abi in abi_tags:
            if py == cp and abi == cp: a = 3
            elif abi == "abi3" and re.fullmatch(r"cp3(\d+)", py) and int(py[3:]) <= minor: a = 2
            elif abi == "none" and (py in ("py3", "py2.py3") or re.fullmatch(r"py3(\d*)", py) and
                                    (py == "py3" or int(py[3:]) <= minor)): a = 1
            else: continue
            for pl in plat_tags:
                if _pip_plat_ok(pl):
                    r = a * 2 + (0 if pl == "any" else 1)
                    best = r if best is None or r > best else best
    return best


def _pip_installed(norm):
    """Version of a distribution that is importable right now (pylibs, site-packages, bundled), or None."""
    try:
        import importlib.metadata as md
        for d in md.distributions():
            if _pip_norm(d.metadata["Name"] or "") == norm:
                return d.version
    except Exception:
        pass
    return None


# resolving, downloading, unpacking ---------------------------------------------------------------------------------
def _pip_project(name):
    from urllib.parse import quote
    return _pip_http("%s/pypi/%s/json" % (PYPI_URL, quote(name)))


def _pip_pick(data, spec):
    """Newest release of the project that satisfies `spec` and has a wheel for this interpreter -> (version, file)."""
    rels = data.get("releases") or {}
    if not rels:
        rels = {data["info"]["version"]: data.get("urls") or []}
    cands = []
    for v, files in rels.items():
        r = _pip_rel(v)
        if r is not None and files:
            cands.append((r, v, files))
    cands.sort(key=lambda t: t[0] + (0,) * (8 - len(t[0])), reverse=True)
    stable = [c for c in cands if not _pip_is_pre(c[1])]
    for pool in (stable, cands):
        for _, v, files in pool[:80]:
            if not _pip_spec_ok(v, spec):
                continue
            best = None
            for f in files:
                if f.get("yanked") or f.get("packagetype") != "bdist_wheel":
                    continue
                if not _pip_spec_ok(".".join(map(str, sys.version_info[:3])), f.get("requires_python") or ""):
                    continue
                rk = _pip_wheel_rank(f["filename"])
                if rk is not None and (best is None or rk > best[0]):
                    best = (rk, f)
            if best:
                return v, best[1]
    return None, None


def _pip_requires(name, version, data):
    if data["info"].get("version") == version:
        return data["info"].get("requires_dist") or []
    d = _pip_http("%s/pypi/%s/%s/json" % (PYPI_URL, name, version))
    return (d or {}).get("info", {}).get("requires_dist") or []


def _pip_unpack(whl, target):
    import zipfile
    root = os.path.abspath(target) + os.sep
    with zipfile.ZipFile(whl) as z:
        for zi in z.infolist():
            n = zi.filename
            if n.endswith("/"):
                continue
            parts = n.split("/")
            if len(parts) > 2 and parts[0].endswith(".data"):
                if parts[1] not in ("purelib", "platlib"):      # scripts, headers, data: not needed here
                    continue
                parts = parts[2:]
            dest = os.path.abspath(os.path.join(target, *parts))
            if not dest.startswith(root):
                raise RuntimeError("unsafe path in wheel: %s" % n)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(zi) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            if (zi.external_attr >> 16) & 0o111:
                os.chmod(dest, 0o755)


def _pip_uninstall_dist(norm, target):
    """Remove a distribution from `target` using its RECORD. Returns True if something was removed."""
    removed = False
    if not os.path.isdir(target):
        return False
    for d in os.listdir(target):
        if d.endswith(".dist-info") and _pip_norm(d[:-10].rsplit("-", 1)[0]) == norm:
            rec = os.path.join(target, d, "RECORD")
            dirs = {os.path.join(target, d)}
            try:
                with open(rec, encoding="utf-8") as fh:
                    for line in fh:
                        rel = line.split(",")[0].strip()
                        if not rel: continue
                        p = os.path.abspath(os.path.join(target, rel))
                        if p.startswith(os.path.abspath(target) + os.sep) and os.path.isfile(p):
                            os.remove(p); dirs.add(os.path.dirname(p))
            except OSError:
                pass
            shutil.rmtree(os.path.join(target, d), True)
            for p in sorted(dirs, key=len, reverse=True):
                while p and os.path.abspath(p) != os.path.abspath(target):
                    try: os.rmdir(p)
                    except OSError: break
                    p = os.path.dirname(p)
            removed = True
    return removed


def _pip_install(reqs, target, say, upgrade=False):
    """Install requirement strings (and their dependencies) into `target`.  Raises RuntimeError with a readable text."""
    import hashlib
    os.makedirs(target, exist_ok=True)
    queue, done, count = [(r, False) for r in reqs], set(), 0
    while queue:
        text, is_dep = queue.pop(0)
        pr = _pip_parse_req(text)
        if not pr:
            raise RuntimeError("can't read requirement %r" % text)
        name, spec, _extras, marker = pr
        norm = _pip_norm(name)
        if norm in done or not _pip_marker_ok(marker):
            continue
        done.add(norm)
        have = _pip_installed(norm)
        if have and _pip_spec_ok(have, spec) and not (upgrade and not is_dep):
            if not is_dep: say("  %s %s is already installed\n" % (name, have))
            continue
        data = _pip_project(name)
        if data is None:
            raise RuntimeError("'%s' does not exist on PyPI" % name)
        ver, f = _pip_pick(data, spec)
        if not f:
            raise RuntimeError("no compiled/pure wheel of '%s'%s fits this Python (%s, %s %s). Source-only packages "
                               "can't be built here; install such a package with a normal Python that has a compiler,"
                               " or put it into the pylibs folder."
                               % (name, " " + spec if spec else "", platform.python_version(), sys.platform,
                                  platform.machine()))
        say("  %s %s  (%.1f MB) " % (data["info"]["name"], ver, f.get("size", 0) / 1048576))
        tmp = os.path.join(target, ".dl-%s" % f["filename"])
        h = hashlib.sha256()
        with _pip_http(f["url"], want_json=False) as r, open(tmp, "wb") as out:
            while True:
                chunk = r.read(1 << 17)
                if not chunk: break
                h.update(chunk); out.write(chunk)
        try:
            want = (f.get("digests") or {}).get("sha256")
            if want and h.hexdigest() != want:
                raise RuntimeError("checksum mismatch for %s" % f["filename"])
            _pip_uninstall_dist(norm, target)
            _pip_unpack(tmp, target)
        finally:
            try: os.remove(tmp)
            except OSError: pass
        say("ok\n"); count += 1
        for dep in _pip_requires(name, ver, data):
            queue.append((dep, True))
    if target not in sys.path:
        sys.path.insert(0, target)
    import importlib
    importlib.invalidate_caches()
    return count


def _pip_cli(args):
    """`python -m pip ...`: install / uninstall / list, into ~/.nython/pylibs."""
    err = lambda s: sys.stderr.write(s)
    out = lambda s: (sys.stderr.write(s), sys.stderr.flush())
    target = _py_lib_dirs()[1]
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write("nython's built-in pip (pure-Python installer from PyPI wheels)\n"
                         "  python -m pip install [-U] [--target DIR] [-r FILE] NAME[==VER] ...\n"
                         "  python -m pip uninstall [-y] NAME ...      python -m pip list      python -m pip --version\n"
                         "Installs into %s\n" % target)
        return 0
    cmd, rest = args[0], list(args[1:])
    if cmd in ("--version", "-V"):
        sys.stdout.write("pip (nython) for Python %s\n" % platform.python_version()); return 0
    if cmd == "list":
        found = []
        for d in (os.listdir(target) if os.path.isdir(target) else []):
            if d.endswith(".dist-info"):
                n, _, v = d[:-10].rpartition("-"); found.append((n, v))
        w = max([len(n) for n, _ in found] + [7])
        sys.stdout.write("%-*s Version\n%s %s\n" % (w, "Package", "-" * w, "-------"))
        for n, v in sorted(found, key=lambda t: t[0].lower()):
            sys.stdout.write("%-*s %s\n" % (w, n, v))
        return 0
    if cmd == "uninstall":
        names = [a for a in rest if not a.startswith("-")]
        rc = 0
        for n in names:
            if _pip_uninstall_dist(_pip_norm(n), target): sys.stdout.write("Uninstalled %s\n" % n)
            else: err("WARNING: %s is not installed in %s\n" % (n, target)); rc = 1
        return rc
    if cmd != "install":
        err("pip: unknown command %r (install, uninstall, list)\n" % cmd); return 1
    upgrade, reqs, i = False, [], 0
    while i < len(rest):
        a = rest[i]
        if a in ("-U", "--upgrade"): upgrade = True
        elif a in ("--target", "-t") and i + 1 < len(rest): i += 1; target = os.path.abspath(rest[i])
        elif a in ("-r", "--requirement") and i + 1 < len(rest):
            i += 1
            try:
                with open(rest[i], encoding="utf-8") as fh:
                    reqs += [l.split("#")[0].strip() for l in fh if l.split("#")[0].strip() and not l.startswith("-")]
            except OSError as e:
                err("pip: can't read %s: %s\n" % (rest[i], e.strerror)); return 1
        elif a.startswith("-"): pass                           # --user, --quiet, --no-cache-dir, ... are accepted and ignored
        else: reqs.append(a)
        i += 1
    if not reqs:
        err("pip: nothing to install\n"); return 1
    try:
        n = _pip_install(reqs, target, out, upgrade)
    except RuntimeError as e:
        err("ERROR: %s\n" % e); return 1
    except OSError as e:
        err("ERROR: network or disk problem: %s\n" % e); return 1
    out("Installed %d package%s into %s\n" % (n, "" if n == 1 else "s", target))
    return 0


class _AutoInstall:
    """Last entry of sys.meta_path: a top-level import nothing else could find is offered on PyPI."""
    def __init__(self):
        self.tried = set()

    @staticmethod
    def _from_user_code():
        """True when the import statement is in the script itself (or a module next to it), not in a library
        (`import requests` tries brotli, chardet, ... inside try/except: those must not trigger a download)."""
        f = sys._getframe(2)
        while f is not None and ("importlib" in f.f_code.co_filename or f.f_code.co_filename.startswith("<frozen")):
            f = f.f_back
        if f is None:
            return False
        if f.f_globals.get("__name__") in ("__main__", "__parents_main__"):
            return True
        fn = os.path.abspath(f.f_code.co_filename)
        libs = [os.path.abspath(d) for d in _py_lib_dirs()]
        if any(fn.startswith(d + os.sep) for d in libs) or "site-packages" in fn or "dist-packages" in fn:
            return False
        here = os.path.abspath(sys.path[0] or os.getcwd()) if sys.path else os.getcwd()
        return fn.startswith(here + os.sep)

    def find_spec(self, fullname, path=None, target=None):
        mode = os.environ.get(AUTOINSTALL_ENV, "ask").strip().lower()
        if mode in ("no", "0", "off", "false", "never") or "." in fullname or fullname.startswith("_") \
                or fullname in self.tried or fullname in _NEVER_FETCH or fullname in getattr(sys, "stdlib_module_names", ()):
            return None
        if not self._from_user_code():
            return None                                          # a library probing for an optional module: leave it
        self.tried.add(fullname)
        dist = _IMPORT_TO_DIST.get(fullname, fullname)
        if not dist:
            return None
        try:
            data = _pip_project(dist)
        except Exception:
            return None                                         # offline or PyPI unreachable: behave like before
        if not data:
            return None
        info = data["info"]
        dest = _py_lib_dirs()[1]
        if mode not in ("yes", "1", "on", "true", "always"):
            if not (sys.stdin and sys.stdin.isatty()):            # a service / cron job / pipe: nobody to ask
                sys.stderr.write("\nnython: '%s' is not installed; it is on PyPI as '%s %s'. Not asking (no terminal): "
                                 "set %s=yes to install on demand, or run `nython pip install %s` once.\n"
                                 % (fullname, info["name"], info["version"], AUTOINSTALL_ENV, dist))
                return None
            files = [f for fs in (data.get("releases") or {}).values() for f in fs]
            first = min((f.get("upload_time", "9") for f in files), default="?")[:7]
            sys.stderr.write("\nnython: this script imports '%s', which is not installed.\n"
                             "       PyPI project: %s %s · %d releases · first upload %s\n       %s\n"
                             "       Install it into %s ?  [y]es / [N]o / [a]lways  " % (
                                 fullname, info["name"], info["version"], len(data.get("releases") or {}), first,
                                 (info.get("summary") or "")[:100], dest))
            sys.stderr.flush()
            try:
                ans = (sys.stdin.readline() or "").strip().lower()
            except Exception:
                ans = ""
            if ans in ("a", "always"):
                os.environ[AUTOINSTALL_ENV] = "yes"
            elif ans not in ("y", "yes"):
                sys.stderr.write("       skipped.\n"); return None
        else:
            sys.stderr.write("\nnython: installing '%s' from PyPI (%s=yes)\n" % (info["name"], AUTOINSTALL_ENV))
        try:
            _pip_install([dist], dest, lambda s: (sys.stderr.write(s), sys.stderr.flush()))
        except (RuntimeError, OSError) as e:
            sys.stderr.write("nython: could not install '%s': %s\n" % (dist, e)); return None
        import importlib.machinery
        return importlib.machinery.PathFinder.find_spec(fullname, [dest])


class _Exiter:                          # `exit()` / `quit()` normally come from the site module, which builds lack
    def __init__(self, name): self.name = name
    def __repr__(self): return "Use %s() or Ctrl+D (EOF) to exit" % self.name
    def __call__(self, code=None): raise SystemExit(code)


_PY_USAGE = (
    "usage: nython [-u] [-B] [-c CMD | -m MODULE | SCRIPT | -] [ARGS...]\n"
    "       nython pip install NAME ...        (same as: nython -m pip install NAME ...)\n"
    "       nython --info | --self-test | --shims DIR | --nython-version\n"
    "nython %s runs Python %s programs without Python being installed.\n"
    "  SCRIPT      run a .py file (or a folder / .zip with __main__.py)\n"
    "  -c CMD      run a program from a string\n"
    "  -m MODULE   run a module (stdlib, pylibs, current folder)\n"
    "  -           read the program from stdin until EOF\n"
    "  (nothing)   interactive prompt\n"
    "  --info      versions, paths and settings        --self-test   check the bundled standard library\n"
    "  --shims DIR write python / python3 / pip launchers into DIR (so `python x.py` works)\n"
    "Environment: NYTHON_HOME (default ~/.nython), NYTHON_AUTOINSTALL=ask|yes|no, NYTHON_PYPI, PYTHONPATH\n"
    % (VERSION, platform.python_version()))


_UNBUFFERED = [bool(os.environ.get("PYTHONUNBUFFERED"))]


def _py_fix_stdio():
    """Always UTF-8 (a service started by systemd/cron has no locale); -u / PYTHONUNBUFFERED = write-through."""
    for name, fd, mode in (("stdin", 0, "r"), ("stdout", 1, "w"), ("stderr", 2, "w")):
        s = getattr(sys, name, None)
        if s is None:
            try:
                os.fstat(fd)                                       # a closed / invalid handle: use the null device
                s = open(fd, mode, encoding="utf-8", errors="replace", closefd=False,
                         buffering=-1 if mode == "r" else 1)
            except (OSError, ValueError):
                s = open(os.devnull, mode, encoding="utf-8")
            setattr(sys, name, s); setattr(sys, "__%s__" % name, s)
        try:
            if name == "stdin": s.reconfigure(encoding="utf-8", errors="replace")
            else:               s.reconfigure(encoding="utf-8", errors="backslashreplace" if name == "stderr" else "replace",
                                              write_through=_UNBUFFERED[0] or name == "stderr")
        except Exception:
            pass


def _py_parse(argv):
    """-> (mode, target, rest) with mode in file|cmd|module|stdin|repl, or an int (exit code, already reported)."""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            return ("file", argv[i], argv[i + 1:]) if i < len(argv) else ("repl", None, [])
        if a == "-":
            return "stdin", "-", argv[i + 1:]
        if not a.startswith("-"):
            return "file", a, argv[i + 1:]
        if a in ("-V", "-VV", "--version"):
            sys.stdout.write("Python %s\n" % platform.python_version()); return 0
        if a in ("-h", "-?", "--help"):
            sys.stdout.write(_PY_USAGE); return 0
        if a.startswith("--"):
            sys.stderr.write("Unknown option: %s\n%s" % (a, _PY_USAGE)); return 2
        j = 1
        while j < len(a):                                  # clusters like -uB, -Wignore, -cCODE
            ch = a[j]
            if ch in "cm":
                val = a[j + 1:]
                if not val:
                    i += 1
                    if i >= len(argv):
                        sys.stderr.write("Argument expected for the -%s option\n" % ch); return 2
                    val = argv[i]
                return ("cmd" if ch == "c" else "module"), val, argv[i + 1:]
            if ch in "WXQ":                                # takes a value; accepted and ignored
                if j + 1 >= len(a): i += 1
                break
            if ch == "u":
                _UNBUFFERED[0] = True
            elif ch not in "BEsSIOqRvbdi":                 # harmless flags are accepted and ignored
                sys.stderr.write("Unknown option: -%s\n%s" % (ch, _PY_USAGE)); return 2
            j += 1
        i += 1
    return "repl", None, []


def _py_guard(fn, skip):
    """Run fn() like the interpreter would: SystemExit -> exit code, traceback without our own frames."""
    try:
        fn()
        return 0
    except SystemExit as e:
        c = e.code
        if c is None: return 0
        if isinstance(c, int): return c
        sys.stderr.write("%s\n" % (c,)); return 1
    except KeyboardInterrupt:
        sys.stderr.write("\nKeyboardInterrupt\n"); return 130
    except BaseException as e:
        tb = e.__traceback__
        for _ in range(skip):
            if tb is not None and tb.tb_next is not None:
                tb = tb.tb_next
        traceback.print_exception(type(e), e, tb)
        if isinstance(e, ModuleNotFoundError) and e.name and "." not in e.name:
            sys.stderr.write("hint: '%s' is not part of the built-in Python. `python -m pip install NAME` fetches it "
                             "from PyPI (%s=yes does that automatically), or drop packages into %s\n"
                             % (e.name.split(".")[0], AUTOINSTALL_ENV, _py_lib_dirs()[1]))
        return 1


def _http_server_main():
    """python -m http.server [--bind ADDR] [--directory DIR] [--protocol HTTP/1.1] [PORT]  (the stdlib's own
    `if __name__ == "__main__"` block, which a compiled-in module can't run)."""
    import argparse, http.server, functools, socket
    p = argparse.ArgumentParser(prog="python -m http.server")
    p.add_argument("--bind", "-b", metavar="ADDRESS", help="bind to this address (default: all interfaces)")
    p.add_argument("--directory", "-d", default=os.getcwd(), help="serve this directory (default: current directory)")
    p.add_argument("--protocol", "-p", default="HTTP/1.0", help="conform to this HTTP version (default: %(default)s)")
    p.add_argument("port", default=8000, type=int, nargs="?", help="bind to this port (default: %(default)s)")
    a = p.parse_args(sys.argv[1:])

    class Server(http.server.ThreadingHTTPServer):
        address_family, _ = http.server._get_best_family(a.bind, a.port)

        def server_bind(self):
            with __import__("contextlib").suppress(Exception):
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            return super().server_bind()
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=a.directory)
    http.server.test(HandlerClass=handler, ServerClass=Server, port=a.port, bind=a.bind, protocol=a.protocol)
    return 0


def _unittest_main():
    import unittest
    unittest.main(module=None)
    return 0


_STD_MAINS = {"http.server": _http_server_main, "unittest": _unittest_main}


def _py_run_module(target):
    """python -m target.  A module that a compiler turned into machine code has no code to run again."""
    import runpy, importlib, importlib.util
    if FROZEN and target in _STD_MAINS:                  # their __main__ code isn't in the binary; ours stands in
        raise SystemExit(_STD_MAINS[target]())
    name = target
    try:
        spec = importlib.util.find_spec(name)
        if spec is not None and spec.submodule_search_locations is not None:     # a package runs its __main__
            name = target + ".__main__"
            spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        spec = None
    if spec is not None and spec.loader is not None and not hasattr(spec.loader, "get_code"):
        mod = importlib.import_module(name)              # (importing a compiled __main__ may already run it)
        main = getattr(mod, "main", None)
        if callable(main):
            sys.argv[0] = getattr(mod, "__file__", None) or target
            r = main()
            raise SystemExit(r if isinstance(r, int) and not isinstance(r, bool) else 0)
        if name != target:
            return
        raise SystemExit("python: can't run '%s' with -m: this build has it compiled in, so it can't be started "
                         "like a script. Import it from a script or `python -c` instead." % target)
    runpy._run_module_as_main(target, alter_argv=True)


def _mp_windows_fix():
    """On Windows multiprocessing.spawn leaves the main script out of what it sends to a child when sys.frozen is set
    (it assumes a py2exe-style program).  nython is frozen but does run a script, and without it the child cannot find
    the functions of `__main__` ("Can't get attribute 'f' on <module '__main__'>"), so Pool workers die at once."""
    if FROZEN and os.name == "nt":
        try:
            import multiprocessing.spawn as sp
            sp.WINEXE = False
            sp.WINSERVICE = False
        except Exception:
            pass


def _py_main_module(path=None):
    if path:
        _mp_windows_fix()
    m = types.ModuleType("__main__")
    m.__builtins__, m.__spec__, m.__cached__ = builtins, None, None
    if path: m.__file__ = os.path.abspath(path)
    sys.modules["__main__"] = m
    return m


def _py_cli(argv):
    """The `python` command line.  Returns the exit code."""
    sys.executable = _self_exe()           # so scripts can start Python again with sys.executable
    _py_fix_stdio()
    for n in ("exit", "quit"):
        if not hasattr(builtins, n): setattr(builtins, n, _Exiter(n))
    argv = list(argv)
    if argv and argv[0] == "--launcher":               # started as `py`: drop its -3 / -3.12 version selector
        argv.pop(0)
        while argv and re.fullmatch(r"-(\d(\.\d+)?(-\d+)?|V:\S+)", argv[0]):
            argv.pop(0)
    if argv and argv[0] in _NYTHON_OPTS:
        return _NYTHON_OPTS[argv[0]](argv[1:])
    if argv and argv[0] == "pip" and not os.path.exists("pip"):
        argv = ["-m", "pip"] + argv[1:]
    parsed = _py_parse(argv)
    if isinstance(parsed, int):
        return parsed
    mode, target, rest = parsed

    launcher_main = sys.modules.get("__main__")        # stays referenced while the script owns __main__
    extra = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    extra += [d for d in _py_lib_dirs() if os.path.isdir(d)]

    def set_path(first):
        sys.path[:0] = [first] + extra
        if not any(isinstance(f, _AutoInstall) for f in sys.meta_path):
            sys.meta_path.append(_AutoInstall())               # last resort for imports nothing else could find

    if mode == "module":
        if target == "pip":
            return _pip_cli(rest)
        if target.split(".")[0] in ("ensurepip", "venv"):
            sys.stderr.write("python: the built-in Python has no %s. `python -m pip install PKG` fetches wheels "
                             "from PyPI into %s\n" % (target.split(".")[0], _py_lib_dirs()[1]))
            return 1
        set_path(os.getcwd()); sys.argv = [target] + rest
        return _py_guard(lambda: _py_run_module(target), 2)

    if mode == "repl":
        import code
        set_path(""); sys.argv = [""]
        m = _py_main_module()
        banner = "Python %s (nython) on %s\nCtrl+D exits." % (platform.python_version(), sys.platform)
        return _py_guard(lambda: code.interact(banner=banner, local=m.__dict__, exitmsg=""), 2)

    if mode == "cmd":
        set_path(""); sys.argv = ["-c"] + rest
        path, src = "<string>", target
    elif mode == "stdin":
        set_path(""); sys.argv = ["-"] + rest
        path, src = "<stdin>", sys.stdin.read()
    else:
        path = target
        if os.path.isdir(path) or path.lower().endswith((".zip", ".pyz")):
            import runpy
            sys.argv = [path] + rest
            return _py_guard(lambda: runpy.run_path(path, run_name="__main__"), 2)
        try:
            with open(path, "rb") as fh:
                src = fh.read()
        except OSError as e:
            sys.stderr.write("python: can't open file %r: [Errno %s] %s\n"
                             % (os.path.abspath(path), e.errno, e.strerror)); return 2
        set_path(os.path.dirname(os.path.realpath(path))); sys.argv = [path] + rest
    try:
        code_obj = compile(src, path, "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as e:
        traceback.print_exception(type(e), e, None); return 1
    m = _py_main_module(path if mode == "file" else None)
    return _py_guard(lambda: exec(code_obj, m.__dict__), 2)


def _mp_fixup_main_from_path(main_path):
    """What multiprocessing.spawn does in a child to make `__main__.func` importable: run the parent's script as
    __mp_main__ and install the result as __main__ (same steps as the standard library, without its shortcuts)."""
    import runpy
    if os.path.splitext(os.path.basename(main_path))[0] == "ipython":
        return
    cur = sys.modules.get("__main__")
    if getattr(cur, "__file__", None) == main_path:
        return
    mod = types.ModuleType("__mp_main__")
    mod.__dict__.update(runpy.run_path(main_path, run_name="__mp_main__"))
    sys.modules["__main__"] = sys.modules["__mp_main__"] = mod


def _mp_child(argv):
    """Entry of a multiprocessing 'spawn' child:  <binary> --multiprocessing-fork key=value ..."""
    import multiprocessing.spawn as sp
    log = os.environ.get("NYTHON_MP_LOG")          # debugging: on Windows a spawn child has no stderr of its own
    if log:
        try:
            sys.stderr = open(log, "a", buffering=1, encoding="utf-8")
            sys.stderr.write("[child %d] start\n" % os.getpid())
        except OSError:
            pass
    sys.argv = list(argv)                 # spawn_main checks it (Nuitka had scrubbed it)
    kwds = {}
    for a in argv[2:]:
        k, _, v = a.partition("=")
        kwds[k] = None if v == "None" else int(v)
    sp._fixup_main_from_path = _mp_fixup_main_from_path     # Nuitka points __main__ at this program: use the script
    try:
        sp.spawn_main(**kwds)
    except BaseException:
        if log:
            traceback.print_exc(file=sys.stderr)
        raise
    sys.exit()


def _early_dispatch():
    """Called first: a multiprocessing 'spawn' child is not a normal start."""
    hidden = getattr(builtins, "__nuitka_original_args", None)        # Nuitka moves multiprocessing's arguments here
    if FROZEN and (hidden or sys.argv)[1:2] == ["--multiprocessing-fork"]:
        _mp_child(list(hidden or sys.argv))


# ── nython's own options ────────────────────────────────────────────────────────────────────────────────────────
_STDLIB_NAMES = ('abc', 'argparse', 'array', 'ast', 'asyncio', 'base64', 'binascii', 'bisect', 'bz2', 'calendar', 'cmd', 'code', 'codeop', 'collections.abc', 'colorsys', 'concurrent.futures', 'configparser', 'contextlib', 'contextvars', 'copy', 'copyreg', 'csv', 'dataclasses', 'datetime', 'decimal', 'difflib', 'dis', 'email.header', 'email.message', 'email.mime.multipart', 'email.mime.text', 'email.parser', 'email.utils', 'enum', 'errno', 'fileinput', 'fnmatch', 'fractions', 'ftplib', 'functools', 'getopt', 'getpass', 'gettext', 'glob', 'graphlib', 'gzip', 'hashlib', 'heapq', 'hmac', 'html.entities', 'html.parser', 'http.client', 'http.cookiejar', 'http.cookies', 'http.server', 'imaplib', 'importlib.metadata', 'importlib.resources', 'importlib.util', 'inspect', 'io', 'ipaddress', 'itertools', 'json', 'json.tool', 'keyword', 'linecache', 'locale', 'logging.config', 'logging.handlers', 'lzma', 'math', 'mimetypes', 'multiprocessing', 'multiprocessing.pool', 'numbers', 'operator', 'optparse', 'pathlib', 'pickle', 'pkgutil', 'platform', 'poplib', 'pprint', 'queue', 'random', 'reprlib', 'runpy', 'sched', 'secrets', 'select', 'selectors', 'shlex', 'shutil', 'signal', 'smtplib', 'socket', 'socketserver', 'sqlite3', 'ssl', 'stat', 'statistics', 'string', 'struct', 'subprocess', 'sysconfig', 'tarfile', 'tempfile', 'textwrap', 'threading', 'time', 'timeit', 'token', 'tokenize', 'traceback', 'tracemalloc', 'types', 'typing', 'unicodedata', 'unittest', 'unittest.mock', 'urllib.error', 'urllib.parse', 'urllib.request', 'urllib.robotparser', 'uuid', 'warnings', 'weakref', 'webbrowser', 'wsgiref.simple_server', 'xml.dom.minidom', 'xml.etree.ElementTree', 'xml.sax', 'xmlrpc.client', 'xmlrpc.server', 'zipfile', 'zlib', 'zoneinfo')


def _opt_version(args):
    sys.stdout.write("nython %s (Python %s, %s-%s, %s)\n" % (VERSION, platform.python_version(), sys.platform,
                     platform.machine().lower(), "compiled" if FROZEN else "from source"))
    return 0


def _opt_info(args):
    out = sys.stdout.write
    out("nython        %s\n" % VERSION)
    out("python        %s (%s)\n" % (platform.python_version(), platform.python_implementation()))
    out("platform      %s %s\n" % (platform.platform(), platform.machine()))
    out("binary        %s%s\n" % (_self_exe(), "" if FROZEN else "  (running from source)"))
    out("home          %s\n" % _nython_home())
    for d in _py_lib_dirs():
        n = len([x for x in os.listdir(d) if x.endswith(".dist-info")]) if os.path.isdir(d) else 0
        out("pylibs        %s  (%s)\n" % (d, "%d packages" % n if os.path.isdir(d) else "not created yet"))
    out("autoinstall   %s   (NYTHON_AUTOINSTALL)\n" % os.environ.get(AUTOINSTALL_ENV, "ask"))
    out("index         %s   (NYTHON_PYPI)\n" % PYPI_URL)
    try:
        import ssl
        out("openssl       %s\n" % ssl.OPENSSL_VERSION)
    except ImportError:
        out("openssl       not available: installing from PyPI will not work\n")
    return 0


def _opt_self_test(args):
    """Imports the whole bundled standard library and exercises the parts that need system libraries."""
    import importlib
    bad = []
    for n in _STDLIB_NAMES:
        try:
            importlib.import_module(n)
        except Exception as e:
            bad.append("%s (%s: %s)" % (n, type(e).__name__, e))
    checks = {
        "zlib":   lambda: __import__("zlib").decompress(__import__("zlib").compress(b"x" * 100)) == b"x" * 100,
        "bz2":    lambda: __import__("bz2").decompress(__import__("bz2").compress(b"x")) == b"x",
        "lzma":   lambda: __import__("lzma").decompress(__import__("lzma").compress(b"x")) == b"x",
        "sqlite": lambda: __import__("sqlite3").connect(":memory:").execute("select 1").fetchone() == (1,),
        "ssl":    lambda: __import__("ssl").create_default_context() is not None,
        "hashlib": lambda: len(__import__("hashlib").sha256(b"x").hexdigest()) == 64,
        "ctypes": lambda: __import__("ctypes").sizeof(__import__("ctypes").c_void_p) in (4, 8),
        "subprocess": lambda: __import__("subprocess").run([sys.executable, "-c", "print(40+2)"],
                                                           capture_output=True, text=True).stdout.strip() == "42",
    }
    for name, fn in checks.items():
        try:
            ok = fn()
        except Exception as e:
            ok = False; bad.append("%s check (%s: %s)" % (name, type(e).__name__, e))
        if not ok and not any(b.startswith(name) for b in bad):
            bad.append("%s check failed" % name)
    if bad:
        sys.stdout.write("self-test: %d problem(s)\n" % len(bad))
        for b in bad: sys.stdout.write("  - %s\n" % b)
        return 1
    sys.stdout.write("self-test: ok (%d modules, %d system-library checks)\n" % (len(_STDLIB_NAMES), len(checks)))
    return 0


def _opt_shims(args):
    """nython --shims DIR: python, python3, pip, pip3 launchers that call this binary."""
    if not args:
        sys.stderr.write("usage: nython --shims DIR\n"); return 2
    d = os.path.abspath(args[0])
    os.makedirs(d, exist_ok=True)
    exe = _self_exe()
    for name, extra in (("python", []), ("python3", []), ("pip", ["-m", "pip"]), ("pip3", ["-m", "pip"])):
        if os.name == "nt":
            p = os.path.join(d, name + ".cmd")
            with open(p, "w", newline="") as fh:
                fh.write('@echo off\r\n"%s"%s %%*\r\nexit /b %%errorlevel%%\r\n' % (exe, "".join(" " + a for a in extra)))
        else:
            p = os.path.join(d, name)
            with open(p, "w") as fh:
                fh.write('#!/bin/sh\nexec %s "$@"\n' % " ".join(shlex.quote(a) for a in [exe] + extra))
            os.chmod(p, 0o755)
        sys.stdout.write("  %s\n" % p)
    sys.stdout.write("Put %s first on PATH and `python x.py` / `pip install y` run through nython.\n" % d)
    return 0


_NYTHON_OPTS = {"--nython-version": _opt_version, "--info": _opt_info, "--self-test": _opt_self_test,
                "--shims": _opt_shims}


if __name__ in ("__main__", "__parents_main__"):      # Nuitka starts multiprocessing children as __parents_main__
    _early_dispatch()
    if __name__ == "__main__":
        sys.exit(_py_cli(sys.argv[1:]))
