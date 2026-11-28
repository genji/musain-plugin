"""The local page: each installed pack's numbers, on this computer only (http://127.0.0.1:8770).

A pack adds a section with page(con, sub, named). Packs that draw random versions show them as
letters; showing their names is a button, recorded with its time.
"""

import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import engine, packs as packs_mod, store as db, versions

STYLE = """
:root{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#6b6a65;--line:#dedbd3;--card:#fff;--accent:#2f5d8a;--bad:#a33}
@media (prefers-color-scheme:dark){:root{--bg:#1b1b1a;--fg:#ecebe6;--muted:#a3a19a;--line:#3a3935;--card:#242422;
--accent:#8db4dc;--bad:#e08a8a}}
body{background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif;max-width:52rem;margin:2rem auto;padding:0 16px}
h1{font-size:1.5rem}h2{font-size:1.15rem;margin-top:2rem}.muted{color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:1rem;margin:1rem 0}
label{display:block;margin:.5rem 0}input[type=number]{width:7rem;font:inherit;padding:.2rem .4rem}
input[type=text]{width:100%;font:inherit;padding:.2rem .4rem}
button{font:inherit;padding:.4rem .9rem;border-radius:8px;border:1px solid var(--accent);background:var(--accent);color:var(--bg);cursor:pointer}
button.plain{background:transparent;color:var(--accent)}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid var(--line);padding:.4rem;text-align:left;vertical-align:top}
.err{color:var(--bad)}
"""





def frame(title, body):
    return (f"<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>{STYLE}</style>{body}")


def home(con, packs):
    parts = ["<h1>Your skill evidence</h1><p class='muted'>Everything here stays on this computer.</p>"]
    for p in packs:
        fn = p.fn("page")
        if not fn:
            continue
        named = versions.unblinded(con, p)
        parts.append(fn(con, "", named))
        if p.randomise and not named:
            parts.append(f"<form method='post' action='/unblind?pack={html.escape(p.name)}'><p class='muted'>Showing "
                         "which version is which is recorded with its time.</p>"
                         "<input type='hidden' name='predicted' value='1'><button>Show version names</button></form>")
    if len(parts) == 1:
        parts.append("<p>No installed pack has a page yet.</p>")
    return frame("Skill evidence", "".join(parts))


def make_handler(con, packs):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, body, code=200):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = urlparse(self.path).path.strip("/").split("/")
            if path == [""]:
                self._send(home(con, packs))
            elif len(path) >= 2 and path[0] == "p":
                try:
                    p = packs_mod.by_name(packs, path[1])
                except KeyError:
                    return self._send(frame("Not found", "<p>Not found</p>"), 404)
                fn = p.fn("page")
                sub = "/".join(path[2:])
                self._send(frame(p.name, fn(con, sub, versions.unblinded(con, p)) + "<p><a href='/'>Back</a></p>")
                           if fn else frame("Not found", "<p>Not found</p>"))
            else:
                self._send(frame("Not found", "<p>Not found</p>"), 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}
            q = parse_qs(urlparse(self.path).query)
            if urlparse(self.path).path == "/unblind" and form.get("predicted") == "1":
                try:
                    p = packs_mod.by_name(packs, (q.get("pack") or [""])[0])
                    if p.randomise and not versions.unblinded(con, p):
                        db.log(con, "unblind", None, pack=p.name)
                        con.commit()
                except KeyError:
                    pass
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

        def log_message(self, fmt, *args):
            pass

    return Handler


def serve(port, packs):
    con = db.connect()
    engine.ensure_schemas(con, packs)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(con, packs))
    print(f"Open http://127.0.0.1:{port}")
    server.serve_forever()
