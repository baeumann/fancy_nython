#!/usr/bin/env python3
"""Build the nython binary (Nuitka) for the machine you are on.

    python build.py                       # dist/nython-<os>-<arch>/nython   (one file, bundles `light` packages)
    python build.py --bundle none         # smallest binary; packages come from PyPI on demand
    python build.py --bundle common       # light + Pillow + numpy
    python build.py --mode folder         # a folder instead of one file: no unpacking at start-up, nothing
                                          # written to a cache dir (read-only / HOME-less services)
    python build.py --dry-run             # only print the Nuitka command

Nuitka cannot cross-compile: build on Linux for Linux, on a Mac for macOS, on Windows for Windows (the GitHub
workflow in .github/workflows does all of them).  On Linux the binary needs the glibc of the machine it was built
on or newer - build on the OLDEST distribution you deploy to (the workflow uses Ubuntu 22.04).
"""
import argparse, datetime, importlib, importlib.util, os, platform, re, shlex, shutil, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ARCH = {"amd64": "x86_64", "x86_64": "x86_64", "x64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}
STEM = "nython"


def die(msg):
    print("\nbuild.py: " + msg, file=sys.stderr)
    sys.exit(1)


def say(msg):
    print("» " + msg, flush=True)


def have(module):
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def cmd_str(cmd):
    return subprocess.list2cmdline(cmd) if os.name == "nt" else " ".join(shlex.quote(c) for c in cmd)


def host_os():
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


BUNDLE_PRESETS = {
    # Built into the binary so they work offline.  Anything else is fetched on demand:
    # `nython pip install NAME`, or NYTHON_AUTOINSTALL=yes for missing imports.
    "light": ["requests", "pyyaml", "python-dateutil", "six", "packaging", "attrs", "click", "jinja2", "pytz",
              "tqdm", "typing-extensions", "colorama"],
    "common": ["light", "pillow", "numpy"],
}
IMPORT_NAME = {"pyyaml": "yaml", "python-dateutil": "dateutil", "attrs": "attr", "pillow": "PIL",
               "typing-extensions": "typing_extensions", "beautifulsoup4": "bs4", "scikit-learn": "sklearn",
               "opencv-python": "cv2", "python-dotenv": "dotenv", "pyserial": "serial", "pycryptodome": "Crypto"}


def bundle_dists(a):
    """--bundle 'light,numpy' -> ['requests', ..., 'numpy'] (presets expanded, order kept, no duplicates)."""
    out = []

    def add(n):
        n = n.strip().lower().replace("_", "-")
        if not n or n in ("none", "-"):
            return
        if n in BUNDLE_PRESETS:
            for m in BUNDLE_PRESETS[n]:
                add(m)
        elif n not in out:
            out.append(n)
    for raw in a.bundle.replace(";", ",").split(","):
        add(raw)
    return out


def bundle_imports(dists):
    """Import names to bundle: the requested packages and everything they really depend on on THIS machine.
    Dependencies whose environment marker is false here (e.g. importlib-metadata; python_version < "3.8"),
    extras, and anything not installed or not importable are left out - the compiler aborts on a missing package."""
    import importlib.util
    norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()
    requested = {norm(d) for d in dists}
    names, seen, todo = [], set(), list(dists)
    try:
        import importlib.metadata as md
        tops = md.packages_distributions()                       # import name -> [dist names]
    except Exception:
        md, tops = None, {}
    by_dist = {}
    for imp, ds in tops.items():
        for d in ds:
            by_dist.setdefault(norm(d), []).append(imp)
    try:
        from packaging.requirements import Requirement
    except Exception:
        Requirement = None

    def wanted(req):                                             # -> dependency name, or None if it doesn't apply here
        try:
            if Requirement:
                r = Requirement(req)
                return r.name if r.marker is None or r.marker.evaluate({"extra": ""}) else None
        except Exception:
            pass
        m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", req)
        return m.group(1) if m and ";" not in req else None

    def importable(i):
        try:
            return importlib.util.find_spec(i) is not None
        except Exception:
            return False
    while todo:
        d = norm(todo.pop(0))
        if d in seen:
            continue
        seen.add(d)
        installed = False
        if md:
            try:
                md.distribution(d); installed = True
            except Exception:
                pass
        if not installed and d not in requested:
            continue                                             # an optional/unneeded dependency that isn't here
        imps = by_dist.get(d) or [IMPORT_NAME.get(d, d.replace("-", "_"))]
        for i in imps:
            if i.startswith("_") or i in names:
                continue
            if installed and not importable(i):
                continue
            names.append(i)
        if installed:
            try:
                for r in md.requires(d) or []:
                    dep = wanted(r)
                    if dep:
                        todo.append(dep)
            except Exception:
                pass
    return names


# Big optional libraries that small packages merely *probe* for (tqdm -> numpy, urllib3 -> cryptography, ...).
# A compiler follows such imports and drags tens of MB in; they are left out unless asked for with --bundle.
HEAVY_OPTIONAL = ("numpy", "scipy", "pandas", "matplotlib", "cryptography", "OpenSSL", "IPython", "PIL", "pytest")




def heavy_excluded(a):
    return [m for m in HEAVY_OPTIONAL if m not in set(bundle_imports(bundle_dists(a)))]


def nuitka_help():
    try:
        return subprocess.run([sys.executable, "-m", "nuitka", "--help"], capture_output=True, text=True,
                              timeout=120).stdout
    except Exception:
        return ""


def check_requirements(a, target):
    reqs = [("Nuitka", lambda: have("nuitka"), "nuitka", True, "the compiler")]
    if a.mode == "onefile":
        reqs.append(("zstandard", lambda: have("zstandard"), "zstandard", False, "compresses the onefile payload"))
    if target == "linux":
        reqs.append(("patchelf", lambda: shutil.which("patchelf") is not None, "patchelf", True, "needed by Nuitka"))
    for d in bundle_dists(a):
        reqs.append((d, lambda d=d: have(IMPORT_NAME.get(d, d.replace("-", "_"))), d, True, "bundled (--bundle)"))
    missing = [r for r in reqs if not r[1]()]
    if not missing:
        return
    names = [r[2] for r in missing]
    if a.install:
        say("installing: " + " ".join(names))
        if subprocess.run([sys.executable, "-m", "pip", "install", *names]).returncode != 0:
            die("pip could not install the build requirements (a virtual environment helps: "
                "python -m venv .venv && .venv/bin/python build.py)")
        importlib.invalidate_caches()
        missing = [r for r in reqs if not r[1]()]
    hard = [r for r in missing if r[3]]
    if hard:
        die("missing: " + ", ".join(r[0] for r in hard) + "\n    pip install " + " ".join(r[2] for r in hard)
            + "\n(or run without --no-install)")


def nuitka_command(a, target, stamp, outdir):
    text = nuitka_help() or "--mode=COMPILATION_MODE {CACHE_DIR}"           # dry run without Nuitka: newest syntax
    folder = a.mode == "folder"
    cmd = [sys.executable, "-m", "nuitka"]
    if "--mode=COMPILATION_MODE" in text:
        cmd.append("--mode=standalone" if folder else "--mode=onefile")
    else:
        cmd += ["--standalone"] + ([] if folder else ["--onefile"])
    cmd += ["--assume-yes-for-downloads", "--output-dir=" + str(outdir), "--output-filename=" + STEM]
    cmd += ["--include-package=" + n for n in bundle_imports(bundle_dists(a))]
    cmd += ["--nofollow-import-to=" + m for m in heavy_excluded(a)]
    for m in bundle_imports(bundle_dists(a)):                               # test suites of big packages
        if m in ("numpy", "PIL", "pandas", "scipy", "matplotlib"):
            cmd += ["--nofollow-import-to=%s.tests" % m, "--nofollow-import-to=%s.*.tests" % m]
    # the standard library is bundled by the imports listed in nython.py (_bundle_hints), unittest included
    cmd += ["--no-deployment-flag=self-execution",           # nython starts itself (sys.executable, multiprocessing)
            "--noinclude-unittest-mode=allow", "--include-module=unittest.mock",
            "--product-name=nython", "--file-version=" + stamp, "--product-version=" + stamp,
            "--file-description=nython - native Python"]
    if target == "windows":
        # "force" opens a new console window when the parent has none (CI, services, subprocess pipes) and then writes
        # there instead of into the caller's pipes; "attach" uses the caller's console or handles like python.exe does.
        cmd.append("--windows-console-mode=" + a.console_mode)
    if not folder and not a.no_cache:
        # Unpack once into a cache folder instead of a fresh temp folder per start: later starts take ~50 ms.
        if "{CACHE_DIR}" in text:
            cmd.append("--onefile-tempdir-spec={CACHE_DIR}/nython/" + stamp)
        elif "%CACHE_DIR%" in text:
            cmd.append("--onefile-tempdir-spec=%CACHE_DIR%/nython/" + stamp)
    cmd.append(str(HERE / "nython.py"))
    return cmd


def main():
    ap = argparse.ArgumentParser(description="Build the nython binary with Nuitka.",
                                 formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--mode", choices=("onefile", "folder"), default="onefile",
                    help="one self-extracting file, or a folder (no unpacking at start-up)")
    ap.add_argument("--bundle", default="light", metavar="LIST",
                    help="packages built into the binary: presets light, common (light + Pillow + numpy), and/or "
                         "names (e.g. light,pandas); 'none' for no packages. Others install on demand at run time.")
    ap.add_argument("--out", default="dist", help="output folder (dist/nython-<os>-<arch>/)")
    ap.add_argument("--install", action=argparse.BooleanOptionalAction, default=True,
                    help="pip-install missing build requirements (default; --no-install to only report them)")
    ap.add_argument("--console-mode", choices=("attach", "force", "disable"), default="attach",
                    help="Windows only: how the console is handled (attach = use the caller's console/pipes)")
    ap.add_argument("--no-cache", action="store_true", help="onefile: unpack into a fresh temp folder on every start")
    ap.add_argument("--clean", action="store_true", help="delete build/ first")
    ap.add_argument("--jobs", type=int, default=0, help="parallel C compiler jobs (0 = Nuitka's default)")
    ap.add_argument("--dry-run", action="store_true", help="print the Nuitka command, don't run it")
    a = ap.parse_args()

    target = host_os()
    arch = ARCH.get(platform.machine().lower(), platform.machine().lower())
    builddir = HERE / "build"
    if a.clean and builddir.exists():
        shutil.rmtree(builddir)
    stamp = datetime.datetime.now().strftime("%y.%m%d.%H.%M")          # 4 numeric parts, valid as a Windows file version
    stamp = ".".join(str(int(x)) for x in stamp.split("."))
    say("target: %s-%s   mode: %s   bundle: %s" % (target, arch, a.mode, ",".join(bundle_dists(a)) or "none"))
    if not a.dry_run:
        check_requirements(a, target)
    cmd = nuitka_command(a, target, stamp, builddir / "nuitka")
    if a.jobs:
        cmd.append("--jobs=%d" % a.jobs)
    print("\n$ " + cmd_str(cmd) + "\n", flush=True)
    if a.dry_run:
        return
    if subprocess.run(cmd, cwd=str(HERE)).returncode != 0:
        die("Nuitka reported an error (see above).")

    out = Path(a.out) if os.path.isabs(a.out) else HERE / a.out
    dest = out / ("nython-%s-%s" % (target, arch))
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    exe = STEM + (".exe" if target == "windows" else "")
    if a.mode == "folder":
        src = builddir / "nuitka" / (STEM + ".dist")
        shutil.copytree(src, dest / STEM)
        result = dest / STEM / exe
    else:
        src = next((builddir / "nuitka" / n for n in (exe, STEM + ".bin", STEM) if (builddir / "nuitka" / n).exists()), None)
        if not src:
            die("can't find the Nuitka result in %s" % (builddir / "nuitka"))
        shutil.copy2(src, dest / exe)
        result = dest / exe
    if a.mode == "onefile":
        # The same compile also leaves the unpacked program as a folder.  For services this is the better form:
        # nothing to unpack at start, no cache folder, and signals (systemd's SIGTERM) reach the program directly -
        # the onefile launcher turns SIGTERM into KeyboardInterrupt in the program it starts.
        dist = builddir / "nuitka" / (STEM + ".dist")
        if dist.is_dir():
            shutil.copytree(dist, dest / (STEM + "-folder"))
    (builddir / "result.txt").write_text(result.resolve().as_posix() + "\n", encoding="utf-8")   # for CI scripts
    mb = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file()) / 1048576
    say("done: %s  (%.0f MB)" % (result, mb))
    if a.mode == "onefile" and (dest / (STEM + "-folder")).is_dir():
        print("also:  %s   (the same program as a folder, recommended for services)" % (dest / (STEM + "-folder")))
    print('\nTry it:   %s -c "print(\'it works\')"      and      %s --self-test' % (result, result))


if __name__ == "__main__":
    main()
