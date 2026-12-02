"""The built-in framework "dummy": a seeded random score for every skill, case, model and repeat.

It calls no model: it only lets an admin try the whole path (start a screening, run it, read the fit, apply a
rule) before a real framework exists. Every framework follows the same contract: run in an empty folder with
job.json; write results.jsonl (one row per skill, case, model and repeat) and, optionally, meta.json.
"""

import json
import random
import sys


def main(path="job.json"):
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


if __name__ == "__main__":
    main(*sys.argv[1:])
