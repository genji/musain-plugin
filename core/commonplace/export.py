"""What may leave the machine: counts only, in the format the pilot website accepts.

Each pack declares in its manifest the metrics it exports, the yes/no setup facts it adds and any
histogram fields ("export": {"metrics": [...], "setup": {key: label}, "histograms": {field: max}}).
Skill names never leave: a marketplace skill is sent as a hash, a personal one as "personal".
"""

import hashlib
import html
import json
import secrets
import sys

from . import stats, store as db

FORMAT = 4
MIN_PEOPLE = 5


def skill_id(skill):
    """What leaves the machine instead of a skill's name.

    A marketplace skill (called as plugin:name) is sent as a hash of that full name: the website
    turns it back into a name only by hashing the skills of a public catalogue. A personal or
    project skill is sent as "personal" and nothing else; its version hash still tells versions apart.
    """
    if skill == "none":
        return "none"
    if ":" in skill:
        return "skill-" + hashlib.sha256(skill.encode()).hexdigest()[:16]
    return "personal"


def rules(packs):
    """The format the website accepts, from the packs it knows: metrics, setup facts, histograms."""
    metrics, setup, hists = set(), {}, {}
    for p in packs:
        e = p.export
        metrics |= set(e.get("metrics", []))
        setup.update(e.get("setup", {}))
        hists.update(e.get("histograms", {}))
    return {"metrics": metrics, "setup": setup, "histograms": hists}


def setup_profile(con, packs):
    facts = {}
    for p in packs:
        fn = p.fn("setup")
        if fn and p.export.get("setup"):
            got = fn(con)
            facts.update({k: bool(got.get(k)) for k in p.export["setup"]})
    return facts


def export_payload(con, packs):
    rows = []
    for p in packs:
        fn = p.fn("export_rows")
        if not fn or not p.export.get("metrics"):
            continue
        for row in fn(con):
            if row["metric"] not in p.export["metrics"]:
                raise ValueError(f"pack {p.name} exports undeclared metric {row['metric']}")
            rows.append({**row, "skill": skill_id(row["skill"])})
    return {"format": FORMAT, "install": db.pseudonym(con), "setup": setup_profile(con, packs), "rows": rows}


def delete_key(con):
    """A secret kept on this machine only; the website stores its hash and needs the key to delete."""
    row = con.execute("SELECT value FROM meta WHERE key = 'delete_key'").fetchone()
    if row:
        return row["value"]
    key = secrets.token_hex(32)
    con.execute("INSERT INTO meta (key, value) VALUES ('delete_key', ?)", (key,))
    return key


def server_url(url=None):
    import os
    url = url or os.environ.get("COMMONPLACE_URL")
    if not url:
        raise SystemExit("No website address: pass --url or set COMMONPLACE_URL.")
    return url.rstrip("/")


def post(url, body, timeout=15):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": json.loads(exc.read() or b"{}").get("error", str(exc))}


def upload(con, packs, url=None, yes=False, out=None, ask=input):
    out = out or sys.stdout
    payload = export_payload(con, packs)
    print("This is everything that would be sent:\n" + json.dumps(payload, indent=1), file=out)
    if db.needs_approval(con) and not yes:
        try:
            answer = ask("Send it? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing sent.", file=out)
            return False
    payload["delete_hash"] = hashlib.sha256(delete_key(con).encode()).hexdigest()
    con.commit()
    result = post(server_url(url) + "/api/upload", payload)
    if result.get("ok"):
        db.log(con, "uploaded", None, rows=len(payload["rows"]))
        con.commit()
        print(f"Sent. The website now holds data from {result.get('people')} people.", file=out)
        return True
    print(f"Not sent: {result.get('error')}", file=out)
    return False


def auto_send(con, packs, url=None, hours=24):
    """Only when the person turned on auto-approval: send the counts at most once a day."""
    import os
    url = url or os.environ.get("COMMONPLACE_URL")
    if db.needs_approval(con) or not url:
        return False
    last = [e["ts"] for e in db.events(con, "uploaded")]
    if last and db.now() - max(last) < hours * 3600:
        return False
    import io
    return upload(con, packs, url=url, out=io.StringIO())


# ---------- the pooled page (website) ----------

def comparisons(totals):
    """For each metric and skill with two or more versions, the difference to its first version."""
    groups = {}
    for (metric, skill, variant), t in totals.items():
        groups.setdefault((metric, skill), {})[variant] = t
    out = []
    for (metric, skill), vs in sorted(groups.items()):
        names = sorted(v for v in vs if v != "-")
        if len(names) < 2:
            continue
        base = vs[names[0]]
        n0 = base["success"] + base["failure"]
        for other in names[1:]:
            t = vs[other]
            n1 = t["success"] + t["failure"]
            d, lo, hi = stats.newcombe_diff(base["success"], n0, t["success"], n1)
            out.append({"metric": metric, "skill": skill, "base": names[0], "other": other, "diff": d, "lo": lo,
                        "hi": hi, "settled": not (lo <= 0 <= hi) if n0 and n1 else False})
    return out


def fmt_rate(t, min_people=MIN_PEOPLE):
    if t.get("users", min_people) < min_people:
        return f"hidden until {min_people} people contribute"
    n = t["success"] + t["failure"]
    if n == 0:
        return "no outcome yet"
    lo, hi = stats.wilson(t["success"], n)
    return f"{t['success']}/{n} = {t['success'] / n:.0%} (95%: {lo:.0%} to {hi:.0%})"


def setup_text(t, labels):
    n = t["users"]
    return ", ".join(f"{round(100 * t.get('setup', {}).get(k, 0) / n)}% {label}" for k, label in labels.items()) if n else ""


def extra_text(metric, t, packs):
    for p in packs:
        fn = p.fn("pooled_text")
        if fn and metric in p.export.get("metrics", []):
            return fn(metric, t) or ""
    return ""


def visible(totals, min_people):
    return {k: t for k, t in totals.items() if t["users"] >= min_people}


def print_table(totals, min_people, packs, out=None):
    out = out or sys.stdout
    labels = rules(packs)["setup"]
    if not totals:
        print("Nothing to show yet.", file=out)
        return
    for (metric, skill, variant), t in sorted(totals.items()):
        line = f"{metric} {skill} [{variant}]: {fmt_rate(t, min_people)}; {t['users']} people"
        if t["users"] >= min_people:
            line += f" ({setup_text(t, labels)})"
            if extra_text(metric, t, packs):
                line += f"; {extra_text(metric, t, packs)}"
        print(line + f"; {t['unknown']} without an outcome", file=out)
    for c in comparisons(visible(totals, min_people)):
        print(f"{c['metric']} {c['skill']}: {c['other']} minus {c['base']} = {c['diff']:+.0%} "
              f"(95%: {c['lo']:+.0%} to {c['hi']:+.0%}), {'settled' if c['settled'] else 'not settled yet'}",
              file=out)


def html_page(totals, min_people, packs):
    labels = rules(packs)["setup"]
    meanings = " ".join(f"{m} = {html.escape(d)}." for p in packs
                        for m, d in (p.export.get("meanings") or {}).items())
    rows = "".join(
        f"<tr><td>{html.escape(m)}</td><td>{html.escape(s)}</td><td>{html.escape(v)}</td>"
        f"<td>{html.escape(fmt_rate(t, min_people))}"
        f"{'<br>' + html.escape(extra_text(m, t, packs)) if t['users'] >= min_people and extra_text(m, t, packs) else ''}"
        f"</td><td>{t['users']}</td>"
        f"<td>{html.escape(setup_text(t, labels)) if t['users'] >= min_people else ''}</td><td>{t['unknown']}</td></tr>"
        for (m, s, v), t in sorted(totals.items()))
    comps = "".join(
        f"<li>{html.escape(c['metric'])}, {html.escape(c['skill'])}: {html.escape(c['other'])} minus "
        f"{html.escape(c['base'])} = {c['diff']:+.0%} (95%: {c['lo']:+.0%} to {c['hi']:+.0%}), "
        f"{'settled' if c['settled'] else 'not settled yet'}</li>" for c in comparisons(visible(totals, min_people)))
    return ("<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Skill evidence</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:56rem;margin:2rem auto;padding:0 1rem}"
            "table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ccc;padding:.4rem;"
            "text-align:left}</style><h1>Skill evidence</h1>"
            "<p><strong>Observed, not tested.</strong> Nobody's prompts were changed and there is no control group: "
            f"people who load a skill may differ from people who don't. {meanings} Each person counts "
            f"for at most a capped number of episodes, and a row shows only once {min_people} people contribute. "
            "'Their setup' describes the people behind a row, so you can see whether you look like them; "
            "it is not a result per setup.</p>"
            "<table><tr><th>Metric</th><th>Skill</th><th>Version</th><th>Rate</th><th>People</th>"
            "<th>Their setup</th><th>No outcome yet</th></tr>" + rows + "</table><h2>Version comparisons</h2><ul>"
            + (comps or "<li>None yet</li>") + "</ul>")
