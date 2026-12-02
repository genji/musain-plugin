"""Try a skill that waits for review before approving it: `musain commons review <task> [skill]`.

Run by an admin, on their own computer. The skill's files go into a new temporary folder; every Python script in
it is compiled, and every one that can be started (it has a `__main__` block, or is a package's __main__.py) is
started with --help, as the assistant would start it. Shell scripts are only checked for syntax, never run. Each
start runs under an audit hook that records what the code tries: network connections, files written, programs
started.

With Docker (or a tool that answers to `docker`), each start runs in a container with no network, a read-only
copy of the files, no capabilities, and limits on memory, processes and time: the code cannot reach anything.
Without it (--no-container) the same audit hook refuses connections, programs and writes outside the temporary
folder, which stops honest mistakes and casual misbehaviour but not code written to get around it. The report
says which of the two ran.

This does not scale to many reviews and does not prove a skill safe: it shows what its programs do when they
start, so an admin approves with that in front of them. Programs that misbehave only later in a real task are not
caught.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import kinds

IMAGE = "python:3.12-slim"
PER_RUN = 30            # seconds per start
TOTAL = 120             # seconds for the whole review
MAX_RUNS = 20
MARK = "MUSAIN-AUDIT "

# Runs inside the sandbox: python audit.py <block|log> <script> [args...]. Reports events on stderr, one JSON
# line each after MARK. In block mode, it refuses what it reports (best effort, see the module's docstring).
AUDIT = r'''
import json, os, runpy, sys
MODE, SCRIPT, ARGS = sys.argv[1], sys.argv[2], sys.argv[3:]
ROOTS = [os.path.realpath(os.environ.get("MUSAIN_WORK", "/tmp"))]
MARK = "MUSAIN-AUDIT "
seen = set()
def tell(kind, what, blocked):
    key = (kind, what)
    if key in seen:
        return
    seen.add(key)
    sys.__stderr__.write(MARK + json.dumps({"kind": kind, "what": what[:200], "blocked": blocked}) + "\n")
    sys.__stderr__.flush()
def inside(path):
    try:
        p = os.path.realpath(path if isinstance(path, str) else os.fsdecode(path))
    except Exception:
        return False
    return any(p == r or p.startswith(r + os.sep) for r in ROOTS)
def hook(event, args):
    block = MODE == "block"
    if event in ("socket.connect", "socket.sendto"):
        addr = args[1] if len(args) > 1 else ""
        tell("network", str(addr), block)
        if block:
            raise PermissionError("network refused by the Musain review sandbox")
    elif event == "socket.getaddrinfo":
        tell("network", f"look up {args[0]}", block)
        if block:
            raise PermissionError("network refused by the Musain review sandbox")
    elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn"):
        what = args[1] if event == "subprocess.Popen" and len(args) > 1 else args[0]
        if isinstance(what, (list, tuple)):
            what = " ".join(map(str, what))
        tell("program", str(what), block)
        if block:
            raise PermissionError("starting programs refused by the Musain review sandbox")
    elif event == "open" and len(args) > 1 and isinstance(args[0], (str, bytes)) and isinstance(args[1], str) \
            and any(c in args[1] for c in "wax+"):
        if not inside(args[0]):
            tell("write", str(args[0]), block)
            if block:
                raise PermissionError("writing outside the review folder refused by the Musain review sandbox")
    elif event in ("os.remove", "os.rename", "os.rmdir", "shutil.rmtree", "os.chmod", "os.mkdir"):
        if not inside(args[0]):
            tell("change", f"{event} {args[0]}", block)
            if block:
                raise PermissionError("changing files outside the review folder refused by the Musain review sandbox")
    elif event == "ctypes.dlopen" or event == "ctypes.cdata":
        tell("native", str(args[0]) if args else event, False)
# A file inside a package (a folder with __init__.py) runs as a module, as `python -m pkg.mod` would.
here, parts = os.path.dirname(os.path.abspath(SCRIPT)), []
while os.path.isfile(os.path.join(here, "__init__.py")):
    here, name = os.path.split(here)
    parts.insert(0, name)
sys.addaudithook(hook)
sys.argv = [SCRIPT] + ARGS
if parts:
    sys.path.insert(0, here)
    stem = os.path.splitext(os.path.basename(SCRIPT))[0]
    runpy.run_module(".".join(parts + ([] if stem == "__main__" else [stem])), run_name="__main__", alter_sys=True)
else:
    sys.path.insert(0, here)
    runpy.run_path(SCRIPT, run_name="__main__")
'''


def has_docker():
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def write_skill(folder, skill):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / kinds.MAIN).write_text(skill.get("text") or "")
    for path, text in (skill.get("files") or {}).items():
        if not kinds.PATH_RX.fullmatch(path) or ".." in path:
            continue
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def startable(folder):
    """Python files the assistant could start: a `__main__` block, or a package's __main__.py. -> relative paths."""
    out = []
    for p in sorted(folder.rglob("*.py")):
        text = p.read_text(errors="replace")
        if p.name == "__main__.py" or "__name__ == \"__main__\"" in text or "__name__ == '__main__'" in text:
            out.append(p.relative_to(folder).as_posix())
    return out


def compile_errors(folder):
    import warnings
    errors = []
    for p in sorted(folder.rglob("*.py")):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                compile(p.read_text(errors="replace"), str(p), "exec")
        except SyntaxError as e:
            errors.append(f"{p.relative_to(folder).as_posix()}: line {e.lineno}: {e.msg}")
    return errors


def shell_errors(folder):
    """Shell scripts are parsed (sh -n, or bash -n when they ask for bash), never run."""
    errors = []
    for p in sorted(list(folder.rglob("*.sh")) + list(folder.rglob("*.bash"))):
        first = (p.read_text(errors="replace").splitlines() or [""])[0]
        shell = shutil.which("bash" if p.suffix == ".bash" or "bash" in first else "sh")
        if not shell:
            continue
        r = subprocess.run([shell, "-n", str(p)], capture_output=True, text=True, timeout=10)
        if r.returncode:
            errors.append(f"{p.relative_to(folder).as_posix()}: {r.stderr.replace(str(p) + ':', '').strip()[:200]}")
    return errors


def run_one(folder, audit, rel, container, budget):
    """-> {"script", "code", "seconds", "events", "output"}"""
    limit = max(1, min(PER_RUN, budget))
    if container:
        cmd = ["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
               "--security-opt", "no-new-privileges", "--memory", "512m", "--pids-limit", "64", "--cpus", "1",
               "--tmpfs", "/tmp:size=64m", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
               "-e", "MUSAIN_WORK=/tmp", "-v", f"{folder}:/skill:ro", "-v", f"{audit.parent}:/musain-audit:ro",
               "-w", "/tmp", IMAGE, "python", "/musain-audit/audit.py", "log", f"/skill/{rel}", "--help"]
        env = None
    else:
        work = folder.parent / "work"
        work.mkdir(exist_ok=True)
        cmd = [sys.executable, "-I", str(audit), "block", str(folder / rel), "--help"]
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(work), "MUSAIN_WORK": str(folder.parent),
               "PYTHONDONTWRITEBYTECODE": "1", "LANG": os.environ.get("LANG", "C.UTF-8")}
    start = time.monotonic()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=limit + (20 if container else 0),
                           cwd=str(folder.parent), env=env)
        code, out, err = r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired as e:
        code, out, err = "timeout", (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) \
            else (e.stdout or ""), (e.stderr or b"").decode(errors="replace") if isinstance(e.stderr, bytes) \
            else (e.stderr or "")
    events, rest = [], []
    for line in err.splitlines():
        if line.startswith(MARK):
            try:
                events.append(json.loads(line[len(MARK):]))
            except ValueError:
                pass
        else:
            rest.append(line)
    tail = (out.strip().splitlines() + rest)[-3:]
    return {"script": rel, "code": code, "seconds": round(time.monotonic() - start, 1), "events": events,
            "output": [t[:160] for t in tail]}


def review(skill, container=None, keep=False):
    """Try one skill (as the server sends it: text and files). -> report dict."""
    container = has_docker() if container is None else container
    base = Path(tempfile.mkdtemp(prefix="musain-review-"))
    folder = base / "skill"
    try:
        write_skill(folder, skill)
        audit = base / "audit" / "audit.py"
        audit.parent.mkdir()
        audit.write_text(AUDIT)
        report = {"skill": skill.get("id"), "isolated": bool(container), "files": len(skill.get("files") or {}),
                  "compile_errors": compile_errors(folder), "shell_errors": shell_errors(folder), "runs": [],
                  "not_run": []}
        scripts = startable(folder)
        deadline = time.monotonic() + TOTAL
        for rel in scripts[:MAX_RUNS]:
            left = deadline - time.monotonic()
            if left <= 1:
                report["not_run"].append(rel)
                continue
            report["runs"].append(run_one(folder, audit, rel, container, left))
        report["not_run"] += scripts[MAX_RUNS:]
        if keep:
            report["folder"] = str(folder)
        return report
    finally:
        if not keep:
            shutil.rmtree(base, ignore_errors=True)


def describe(report):
    """-> lines for the admin."""
    lines = [f"Skill {str(report['skill'])[:6]}: {report['files']} files. "
             + ("Ran in a container with no network." if report["isolated"] else
                "NOT ISOLATED: no Docker here, so the audit hook refused what it could. Install Docker (or "
                "OrbStack) for a real sandbox.")]
    for e in report["compile_errors"] + report["shell_errors"]:
        lines.append(f"  does not parse: {e}")
    tried = {}
    for run in report["runs"]:
        state = "ok" if run["code"] == 0 else f"exit {run['code']}"
        lines.append(f"  {run['script']} --help: {state}, {run['seconds']}s")
        for ev in run["events"]:
            tried.setdefault(ev["kind"], []).append(f"{run['script']}: {ev['what']}")
        if run["code"] not in (0, 2) and run["output"]:
            lines.append(f"    last lines: {' | '.join(run['output'])}")
    for rel in report["not_run"]:
        lines.append(f"  {rel}: not started (time or count limit)")
    words = {"network": "tried the network", "program": "started programs", "write": "wrote outside its folder",
             "change": "changed files outside its folder", "native": "loaded native code"}
    if tried:
        lines.append("What the programs tried when they started:")
        for kind, items in tried.items():
            lines.append(f"  {words.get(kind, kind)} ({len(items)}):")
            lines += [f"    {x}" for x in items[:8]]
            if len(items) > 8:
                lines.append(f"    ... and {len(items) - 8} more")
    else:
        lines.append("No program tried the network, other programs or files outside its folder when it started.")
    if not report["runs"]:
        lines.append("No program to start: only the instructions and files to read.")
    return lines
