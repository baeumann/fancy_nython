# nython

**A native, self-contained Python for servers.** One file, no Python installation, no container image:

```console
$ scp nython server:/usr/local/bin/
$ ssh server
server$ nython job.py --verbose        # like  python job.py --verbose
server$ nython -m http.server 8000
server$ nython pip install requests    # wheels straight from PyPI, no pip needed
```

nython is a console program (no UI). It contains a Python interpreter and the standard library, compiled into one
native executable with [Nuitka](https://nuitka.net). It speaks the `python` command line, so scripts, `subprocess`,
`multiprocessing` and cron/systemd units work the way they do with a normal Python.

It came out of the "run other `.py` files from the compiled binary" feature of the *Fancy Terminal* project.

## Why not Docker?

If all you wanted from the container was *"my script runs, on a machine without Python"*, nython gives you that with
one `scp` and no daemon. It is **not** a container, so be clear about what you keep and what you lose:

| | nython | Docker |
|---|---|---|
| Python + stdlib without installing anything | yes | yes |
| Third-party packages | built in (`--bundle`) or from PyPI on demand | baked into the image |
| Start-up | about 65 ms after the first run (measured on Linux) | container start |
| Footprint | one file, about 25 MB with the default packages | image + daemon |
| Process / filesystem / network isolation | **no** (use systemd sandboxing, below) | yes |
| Resource limits (cgroups) | **no** (use systemd `MemoryMax=`, `CPUQuota=`) | yes |
| Pinned OS libraries | no, uses the host's glibc and libssl | yes |
| Source-only packages (need a compiler) | **no**, wheels only | yes |

Use it for scripts, cron jobs, small services and CLIs on machines you already trust. If you need isolation between
tenants, keep the container.

## Install

Download the archive for your platform from the [Releases](../../releases) page, check it against `SHA256SUMS`, and
put `nython` somewhere on `PATH`:

```console
$ tar xzf nython-linux-x86_64.tar.gz
$ sudo install -m 0755 nython /usr/local/bin/nython
$ nython --self-test
self-test: ok (138 modules, 8 system-library checks)
```

Optional: make `python`, `python3`, `pip` and `pip3` work through nython (they are tiny launcher scripts):

```console
$ nython --shims /opt/nython/bin          # then put /opt/nython/bin first on PATH
```

Linux binaries are built on Ubuntu 22.04 (glibc 2.35) and run on any Linux with that glibc or newer, x86-64 and
arm64. Older distributions (CentOS 7, Debian 10 …) or Alpine (musl): build on that distribution, see
[Building](#building).

## Usage

```
nython SCRIPT [ARGS...]          run a file (or a folder / .zip that has __main__.py)
nython -c "CODE" [ARGS...]       run a string
nython -m MODULE [ARGS...]       run a module: http.server, unittest, json.tool, timeit, ... or one from pylibs
nython -                         read the program from stdin
nython                           interactive prompt
nython -u ...                    unbuffered output (also PYTHONUNBUFFERED=1)

nython pip install NAME[==VER] ...   install wheels from PyPI into pylibs   (= nython -m pip ...)
nython pip list | uninstall NAME
nython --info                    versions, paths, settings
nython --self-test               imports the bundled standard library, exercises zlib/ssl/sqlite/... (exit 1 on a problem)
nython --shims DIR               python / python3 / pip / pip3 launchers
nython --version                 "Python 3.x.y" (what tools expect);  --nython-version for nython's own
```

Shebangs work through the launchers: `#!/usr/bin/env python3` with the shim directory on `PATH`.

## Packages

The binary contains the standard library. For everything else:

1. **Built in:** `python build.py --bundle light` (default: requests, PyYAML, dateutil, click, jinja2, tqdm, …),
   `--bundle common` (+ Pillow, numpy), `--bundle none`, or names (`--bundle light,pandas`).
2. **Installed once:** `nython pip install flask` fetches the wheel from PyPI, verifies PyPI's SHA-256, resolves the
   dependencies and unpacks into `$NYTHON_HOME/pylibs` (default `~/.nython/pylibs`). Pure-Python and **compiled**
   wheels both work (numpy, Pillow, PyYAML, … were tried) as long as PyPI has a wheel for this Python version and
   platform (manylinux / musllinux / macOS / Windows tags are checked).
3. **On demand:** with `NYTHON_AUTOINSTALL=yes`, an `import foo` that nothing provides installs `foo` and carries
   on. Imports made *by libraries* (optional extras) and standard-library names are never fetched. Default is `ask`,
   which only asks when there is a terminal; in a service or cron job it never prompts and never hangs, it just
   fails with a message. **Careful with `yes`:** a mistyped import can be somebody else's package on PyPI.
4. **Offline / locked down:** put packages into a `pylibs` folder next to the binary (`pip install --target pylibs x`
   on any machine with the same platform and Python version) and set `NYTHON_AUTOINSTALL=no`.

`PYTHONPATH` is honoured. There is no `venv`, no `ensurepip`, no `tkinter`, and no building from source
distributions. `python -m pip` is nython's own small installer, not pip: it supports `install`, `uninstall`,
`list`, `-U`, `-r requirements.txt`, `--target DIR`. It ignores version-resolution subtleties (it takes the newest
release that fits all constraints it has seen so far, one requirement at a time).

## Running as a service (systemd)

Because nython has no isolation of its own, let systemd supply it:

```ini
# /etc/systemd/system/myjob.service
[Unit]
Description=My Python job

[Service]
ExecStart=/usr/local/bin/nython /srv/myjob/main.py
WorkingDirectory=/srv/myjob
Environment=NYTHON_HOME=/var/lib/myjob/.nython
Environment=NYTHON_AUTOINSTALL=no
DynamicUser=yes
StateDirectory=myjob
MemoryMax=512M
CPUQuota=100%
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
NoNewPrivileges=yes
# ReadWritePaths= / IPAddressAllow= / RestrictAddressFamilies= as needed

[Install]
WantedBy=multi-user.target
```

The onefile binary unpacks itself once into `~/.cache/nython/<build>` (or `$XDG_CACHE_HOME`). A service without a
usable `HOME` should use the **folder** build (`python build.py --mode folder`): the same program as a directory
with nothing to unpack, which also starts fastest.

## Building

```console
$ python build.py                    # Nuitka onefile for the machine you are on, bundle "light"
$ python build.py --bundle none      # smallest
$ python build.py --mode folder      # a folder instead of one file
$ python tests/smoke.py dist/nython-linux-x86_64/nython --network
```

`build.py` installs what it needs (Nuitka, patchelf, the bundled packages) with pip; `--no-install` only reports
them. A C compiler is required (gcc/clang; on Windows Nuitka downloads one). Nuitka cannot cross-compile, so every
platform is built on that platform: the workflow in `.github/workflows/build.yml` builds Linux x86-64 and arm64,
macOS (Apple silicon) and Windows on GitHub's runners when you push a tag like `v1.0.0`.

For an old or unusual Linux, build inside a container of that distribution, for example:

```console
$ docker run --rm -v "$PWD":/src -w /src almalinux:8 bash -c \
    'dnf install -y python3.12 python3.12-pip gcc patchelf && python3.12 build.py'
```

(Docker is then only the *build* environment; the result runs without it.)

## How it works

`nython.py` is one pure-standard-library file. When compiled, Nuitka packs the interpreter's runtime, the standard
library (listed in `_bundle_hints`, so the compiler sees it) and the bundled packages into the executable. The
program then does what the `python` command does: parse the command line, put the script's folder and the `pylibs`
folders on `sys.path`, `exec` the code in a fresh `__main__`, and pass the exit code on.

Programs that start Python again (`subprocess` with `sys.executable`, `multiprocessing` spawn) start nython again,
which understands both. `-m` on a standard-library module is special: a compiled-in module has no source to
re-run, so nython calls the module's `main()`; `http.server` and `unittest` are covered explicitly. If a module
can't be run that way you get a clear message instead of a crash.

## Environment

| Variable | Meaning |
|---|---|
| `NYTHON_HOME` | data folder, default `~/.nython` (installed packages go to `$NYTHON_HOME/pylibs`) |
| `NYTHON_AUTOINSTALL` | `ask` (default), `yes`, `no` – what to do with an import that nothing provides |
| `NYTHON_PYPI` | package index, default `https://pypi.org` (a mirror works if it serves PyPI's JSON API) |
| `PYTHONPATH`, `PYTHONUNBUFFERED` | as usual |
| `HTTPS_PROXY`, `SSL_CERT_FILE` | used for installs |

## Limitations

- Not a sandbox, not a container (see above).
- Wheels only; packages that need a compiler at install time can't be installed. Build the binary with them
  `--bundle`d on a machine that has them, or pre-install them into `pylibs`.
- Compiled wheels must match the binary's Python version (see `nython --version`) and your platform.
- Startup of a *onefile* build after an update unpacks once (a second or two); use `--mode folder` to avoid that.
- Windows and macOS builds come from CI; the Linux build is the one tested most.
- No `tkinter`, `venv`, `ensurepip`; `-m` works for standard-library modules that have a `main()`, plus
  `http.server` and `unittest`.

## License

MIT, see [LICENSE](LICENSE).
