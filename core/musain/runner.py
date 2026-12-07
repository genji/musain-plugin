"""`musain commons runner`: run the offline screenings a community's admins start (server screening.py).

Run on a machine an admin controls, with the model keys the frameworks need; the server never holds them. The
runner pulls the oldest waiting screening of its community (its token belongs to one community and can do
nothing else), runs the framework's program in an empty folder, and posts the rows it wrote. Transcripts and any
other file the program writes stay on this machine.

A framework the server knows by name is found here as <frameworks folder>/<name>/framework.json:
    {"name": "feedback-tests", "command": ["python3", "-m", "fbtests.run"], "timeout": 21600}
The command runs in the job's folder with job.json as its last argument. Built in: dummy.
"""

import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import kinds

HERE = Path(__file__).resolve().parent
BUILTIN = {"dummy": {"command": [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(HERE.parent)!r}); "
                                 "from musain import runner; runner.dummy(sys.argv[1])"], "timeout": 600}}
DEFAULT_TIMEOUT = 6 * 3600


class RunnerError(Exception):
    pass


def post(url, path, body, timeout=60):
    req = urllib.request.Request(url.rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            reason = json.loads(e.read().decode()).get("error")
        except Exception:
            reason = None
        raise RunnerError(reason or f"the server answered {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RunnerError(f"the server could not be reached ({e})")


def manifest(name, frameworks_dir=None):
    if name in BUILTIN:
        return BUILTIN[name]
    for base in [frameworks_dir, os.environ.get("MUSAIN_FRAMEWORKS")]:
        if base and (Path(base).expanduser() / name / "framework.json").is_file():
            m = json.loads((Path(base).expanduser() / name / "framework.json").read_text())
            if not isinstance(m.get("command"), list) or not m["command"]:
                raise RunnerError(f"{name}/framework.json needs a command, as a list")
            return {"command": [str(x) for x in m["command"]], "timeout": int(m.get("timeout", DEFAULT_TIMEOUT)),
                    "cwd": str(Path(base).expanduser() / name)}
    raise RunnerError(f"no framework named {name} on this machine (put {name}/framework.json in the frameworks "
                      f"folder, --frameworks DIR)")


def run_job(job, frameworks_dir=None, keep=False):
    """-> (rows, meta, error or None, folder kept or None)"""
    try:
        fw = manifest(job["framework"], frameworks_dir)
    except RunnerError as e:
        return [], {}, str(e), None
    work = Path(tempfile.mkdtemp(prefix=f"musain-screening-{job['screening']}-"))
    try:
        (work / "cases.jsonl").write_text(job["cases"])
        skills = []
        for s in job["skills"]:
            folder = work / "skills" / s["id"]
            folder.mkdir(parents=True)
            (folder / kinds.MAIN).write_text(s["text"])
            for path, text in (s.get("files") or {}).items():
                if kinds.PATH_RX.fullmatch(path) and ".." not in path:
                    (folder / path).parent.mkdir(parents=True, exist_ok=True)
                    (folder / path).write_text(text)
            skills.append({"id": s["id"], "text": s["text"], "folder": str(folder)})
        spec = {k: v for k, v in job.items() if k not in ("cases", "skills")}
        spec.update(skills=skills, cases_file=str(work / "cases.jsonl"))
        (work / "job.json").write_text(json.dumps(spec, indent=1))
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [fw.get("cwd"), os.environ.get("PYTHONPATH")])))
        start = time.monotonic()
        try:
            r = subprocess.run(fw["command"] + [str(work / "job.json")], cwd=work, env=env, capture_output=True,
                               text=True, timeout=fw["timeout"])
        except subprocess.TimeoutExpired:
            return [], {"seconds": round(time.monotonic() - start)}, f"the framework ran past {fw['timeout']}s", None
        meta = {}
        if (work / "meta.json").is_file():
            try:
                meta = json.loads((work / "meta.json").read_text())
            except ValueError:
                meta = {"note": "meta.json was not JSON"}
        meta["seconds"] = round(time.monotonic() - start, 1)
        if r.returncode != 0:
            return [], meta, f"the framework exited with {r.returncode}: {r.stderr.strip()[-300:]}", None
        if not (work / "results.jsonl").is_file():
            return [], meta, "the framework wrote no results.jsonl", None
        rows = []
        for line in (work / "results.jsonl").read_text().splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    return [], meta, "results.jsonl holds a line that is not JSON", None
        return rows, meta, None, str(work) if keep else None
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


def once(url, token, frameworks_dir=None, out=sys.stdout, keep=False):
    """Pull and run one screening. -> True if there was one."""
    got = post(url, "/api/runner/next", {"runner": token})
    job = got.get("job")
    if not job:
        return False
    print(f"Screening {job['screening']}: {job['framework']} on {job['task']['name']}, {len(job['skills'])} skills.",
          file=out)
    rows, meta, error, kept = run_job(job, frameworks_dir, keep)
    answer = post(url, "/api/runner/results", {"runner": token, "screening": job["screening"], "rows": rows,
                                                "meta": meta, "error": error}, timeout=300)
    print(f"  {answer['status']}" + (f": {error}" if error else f", {len(rows)} rows")
          + (f" ({answer['fit']['why']})" if answer.get("fit") and not answer["fit"].get("ok") else ""), file=out)
    if kept:
        print(f"  files kept in {kept}", file=out)
    return True


def loop(url, token, frameworks_dir=None, wait=60, out=sys.stdout, keep=False):
    print("Waiting for screenings (Ctrl-C stops).", file=out)
    while True:
        try:
            if not once(url, token, frameworks_dir, out, keep):
                time.sleep(wait)
        except RunnerError as e:
            print(f"  {e}; trying again in {wait}s", file=out)
            time.sleep(wait)


def dummy(path="job.json"):
    """The built-in framework "dummy": a seeded random score for every skill, case, model and repeat. It calls no
    model: it lets an admin try the whole path (start a screening, run it, read the fit, apply a rule) before a
    real framework exists. Every framework follows the same contract: run in an empty folder with job.json;
    write results.jsonl (one row per skill, case, model and repeat) and, optionally, meta.json."""
    job = json.load(open(path))
    rng = random.Random(job.get("seed", 0))
    cases = [json.loads(line) for line in open(job["cases_file"]) if line.strip()]
    lift = {s["id"]: rng.uniform(-0.1, 0.1) for s in job["skills"]}      # some skills a little better than others
    with open("results.jsonl", "w") as out:
        for i, case in enumerate(cases, 1):
            cid = str(case.get("id", i)) if isinstance(case, dict) else str(i)
            for s in job["skills"]:
                for m in job["models"]:
                    for rep in range(job.get("repeats", 1)):
                        score = min(1.0, max(0.0, rng.random() * 0.8 + 0.1 + lift[s["id"]]))
                        out.write(json.dumps({"skill": s["id"], "case": cid, "model": m["name"], "rep": rep,
                                              "score": round(score, 4)}) + "\n")
    json.dump({"framework": "dummy", "version": 1, "calls": 0, "cost": 0}, open("meta.json", "w"))
