"""Command line: commonplace <command> (or python3 cp.py <command>).

report          my numbers, from every installed pack
packs           list the installed packs and what each one records
settings        show or change settings, such as auto-approving the details sent
upload          send my counts to the pilot website (asks first unless auto-approve is on)
delete          remove everything I sent from the pilot website
export          write my counts (no text, no commands, no file names) to a file I can read before sharing
aggregate       pool several exports into one table or an HTML page, each person capped
page            the local page: numbers per pack, on this computer only
arm             draw or reuse a skill version for a study (used by skills of packs that randomise)
commons ...     skills served by a commons server: login, install, status, preview, send (see `commonplace commons`)
setup <tool>    add the hooks to codex, cursor, copilot or gemini (Claude Code uses the plugin)
<pack> ...      a pack's own commands, used by its skills (for example: commonplace citations extract main.tex)
"""

import argparse
import json
import sys
from pathlib import Path

from . import engine, export, packs as packs_mod, stats, store as db, versions

CORE_COMMANDS = ("report", "packs", "settings", "upload", "delete", "export", "aggregate", "page", "arm",
                 "commons", "setup")


def report(con, packs, out=None):
    out = out or sys.stdout
    engine.ensure_schemas(con, packs)
    engine.maintain(con, None, packs)
    for p in packs:
        fn = p.fn("report")
        if fn:
            fn(con, out)
            print("", file=out)
    print("Skills loaded", file=out)
    seen = {}
    for e in db.events(con, "skill_loaded"):
        key = (e["skill"], e.get("version") or "?")
        seen[key] = seen.get(key, 0) + 1
    for (skill, version), n in sorted(seen.items()):
        print(f"  {skill} version {version}: {n} times", file=out)
    if not seen:
        print("  none yet", file=out)
    labels = export.rules(packs)["setup"]
    if labels:
        prof = export.setup_profile(con, packs)
        print("\nYour setup (compare with each skill's users on the website)", file=out)
        print("  " + "; ".join(f"{label}: {'yes' if prof.get(k) else 'no'}" for k, label in labels.items()), file=out)


def list_packs(packs, out=None):
    out = out or sys.stdout
    if not packs:
        print("No packs installed.", file=out)
    for p in packs:
        m = p.manifest
        print(f"{p.name}: {m.get('description', '')}", file=out)
        print(f"  skills: {', '.join(m.get('skills', [])) or 'none'}; reads: {', '.join(sorted(p.records)) or 'nothing'}"
              f"; stores what you type: {'yes' if p.wants_prompts else 'no'}"
              f"; random versions: {'yes' if p.randomise else 'no'}"
              f"; sends: {', '.join(p.export.get('metrics', [])) or 'nothing'}", file=out)
        print(f"  from {p.root}", file=out)


def arm(con, packs, argv, out=None):
    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog="commonplace arm")
    ap.add_argument("pack")
    ap.add_argument("kind")
    ap.add_argument("--study")
    ap.add_argument("--alias", action="append", default=[])
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args(argv)
    pack = packs_mod.by_name(packs, a.pack)
    if a.list or not a.study:
        known = versions.studies(con, pack, a.kind)
        print("Studies already named (reuse the name when it is the same study):" if known else "No studies named yet.",
              file=out)
        for name, al in known:
            print(f"  {name}" + (f"   aliases: {', '.join(al)}" if al else ""), file=out)
        return 0
    import os
    draw_id, chosen, _ = versions.assign(con, pack, a.kind, a.study, a.alias, cwd=os.getcwd())
    print(versions.arm_text(pack, a.kind, chosen), file=out)
    print("\n" + versions.MARK.format(draw_id), file=out)
    return 0


def main(argv=None, packs=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    packs = packs_mod.active() if packs is None else packs
    if argv and argv[0] not in CORE_COMMANDS and not argv[0].startswith("-"):
        pack = packs_mod.by_name(packs, argv[0])
        fn = pack.fn("cli")
        if not fn:
            raise SystemExit(f"pack {pack.name} has no commands")
        con = db.connect()
        try:
            engine.ensure_schemas(con, [pack])
            result = fn(con, argv[1:])
            con.commit()
            return result or 0
        finally:
            con.close()

    ap = argparse.ArgumentParser(prog="commonplace", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("report")
    sub.add_parser("packs")
    st = sub.add_parser("settings")
    st.add_argument("key", nargs="?", choices=sorted(db.SETTINGS))
    st.add_argument("value", nargs="?", choices=["on", "off"])
    u = sub.add_parser("upload")
    u.add_argument("--url")
    u.add_argument("--yes", action="store_true", help="the person has read the preview and agreed")
    d = sub.add_parser("delete")
    d.add_argument("--url")
    e = sub.add_parser("export")
    e.add_argument("--out", required=True)
    a = sub.add_parser("aggregate")
    a.add_argument("exports", nargs="+")
    a.add_argument("--cap", type=int, default=20)
    a.add_argument("--min-people", type=int, default=export.MIN_PEOPLE)
    a.add_argument("--html")
    pg = sub.add_parser("page")
    pg.add_argument("--port", type=int, default=8770)
    sub.add_parser("arm", add_help=False)
    if argv and argv[0] == "commons":
        from . import commons
        con = db.connect()
        try:
            return commons.cli(con, argv[1:])
        finally:
            con.close()
    if argv and argv[0] == "setup":
        from . import setup
        return setup.cli(argv[1:])
    if argv and argv[0] == "arm":
        con = db.connect()
        try:
            return arm(con, packs, argv[1:])
        finally:
            con.close()
    args = ap.parse_args(argv)

    if args.cmd == "packs":
        list_packs(packs)
        return 0
    if args.cmd == "aggregate":
        exports, seen = [], set()
        for p in args.exports:
            x = json.loads(Path(p).read_text())
            if x.get("install") in seen:
                print(f"Warning: {p} repeats a person already counted; skipped.", file=sys.stderr)
                continue
            seen.add(x.get("install"))
            exports.append(x)
        totals = stats.pool(exports, cap=args.cap)
        if args.html:
            Path(args.html).write_text(export.html_page(totals, args.min_people, packs))
            print(f"Wrote {args.html}")
        else:
            export.print_table(totals, args.min_people, packs)
        return 0
    if args.cmd == "page":
        from . import page
        return page.serve(args.port, packs)

    con = db.connect()
    try:
        engine.ensure_schemas(con, packs)
        if args.cmd == "report":
            report(con, packs)
        elif args.cmd == "upload":
            export.upload(con, packs, url=args.url, yes=args.yes)
        elif args.cmd == "delete":
            result = export.post(export.server_url(args.url) + "/api/delete",
                                 {"install": db.pseudonym(con), "key": export.delete_key(con)})
            print("Deleted everything you sent." if result.get("deleted") else
                  "Nothing to delete." if result.get("ok") else f"Not deleted: {result.get('error')}")
        elif args.cmd == "settings":
            if args.key and args.value:
                db.set_setting(con, args.key, args.value == "on")
            for key, (default, meaning) in sorted(db.SETTINGS.items()):
                print(f"{key}: {'on' if db.setting(con, key) else 'off'} ({meaning}; default {'on' if default else 'off'})")
        elif args.cmd == "export":
            payload = export.export_payload(con, packs)
            Path(args.out).write_text(json.dumps(payload, indent=2))
            print(f"Wrote {len(payload['rows'])} rows of counts to {args.out}. Read it before sharing.")
        con.commit()
    finally:
        con.close()
    return 0
