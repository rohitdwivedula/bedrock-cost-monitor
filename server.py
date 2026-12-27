#!/usr/bin/env python3
"""Dashboard origin server.

Endpoints:
  GET  /api/data?from=&to=&grain=            aggregated rows for one window
  POST /api/refresh                           rebuild from S3, throttled
  everything else                             static files from this directory

Aggregation happens here, in SQL, at the interval the client asked for. The
browser only draws. Everything here is UTC: bounds in, UTC bucket keys out. The
client does all local-calendar bucketing, because the browser knows its own
timezone for any instant and a single numeric offset does not survive a
daylight-saving transition.
"""
import http.server, socketserver, subprocess, sqlite3, json, os, re, threading, time, sys
import datetime as dt
import base64, hashlib, hmac
from urllib.parse import urlparse, parse_qs, urlencode

PORT     = int(os.environ.get("DASH_PORT", "8080"))
BIND     = os.environ.get("DASH_BIND", "127.0.0.1")
# Auth is enforced only when DASH_PASSWORD is set, so local development needs
# no credentials while the deployed origin does. Browsers do not attach basic
# auth to subresource fetches, so a successful basic auth also issues a cookie,
# which they do send, and the API accepts either.
USERNAME = os.environ.get("DASH_USERNAME", "bedrock")
PASSWORD = os.environ.get("DASH_PASSWORD")
COOKIE   = "dash_auth"
HERE     = os.path.dirname(os.path.abspath(__file__))
DB       = os.path.join(HERE, "spend.db")
RATES    = os.path.join(HERE, "rates.json")
MIN_GAP  = 60       # seconds between accepted refreshes
MAXBUCKS = 400      # coarsen rather than return an undrawable number of points

FMT = {"minute": "%Y-%m-%d %H:%M", "hour": "%Y-%m-%d %H:00", "day": "%Y-%m-%d"}
COARSER = {"minute": "hour", "hour": "day", "day": "day"}

_lock = threading.Lock()
_last_refresh = 0.0

def rates():
    try:
        with open(RATES) as f: return json.load(f)
    except Exception: return {}

def default_interval(hours):
    """Granularity that suits the window: minutes only for short ranges."""
    if hours is None: return "hour"          # nothing to go on; hour is the safe middle
    if hours > 24 * 45: return "day"
    if hours > 6:  return "hour"
    return "minute"

_UTC = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$')
GRAINS = {"minute": "%Y-%m-%dT%H:%M", "hour": "%Y-%m-%dT%H:00"}
MAXROWS = 20000          # safety valve, not calendar logic

def query(frm, to, grain):
    """(rows, grain_used, span, unpriced, list_priced, pricing_updated).

    Everything here is UTC. The client sends UTC bounds and a grain, gets UTC
    bucket keys back, and does all local-calendar bucketing itself -- the
    browser knows its own zone for any instant, so the server never needs one.
    """
    if grain not in GRAINS:
        grain = "minute"
    for v in (frm, to):
        if v and not _UTC.match(v):
            raise ValueError("from/to must be UTC YYYY-MM-DDTHH:MM")

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rt = rates()
    where, args = ["ts!=''"], []
    if frm: where.append("ts >= ?"); args.append(frm + ":00Z")
    if to:  where.append("ts <= ?"); args.append(to + ":59Z")
    wsql = " AND ".join(where)

    span = con.execute(f"SELECT MIN(ts) a, MAX(ts) b FROM calls WHERE {wsql}", args).fetchone()

    def fetch(g):
        return con.execute(
            f"SELECT strftime(?, replace(ts,'Z','')) AS t, user, model_id,"
            f" COUNT(*) calls, SUM(in_tok) i, SUM(out_tok) o,"
            f" SUM(cache_read) cr, SUM(cache_write) cw"
            f" FROM calls WHERE {wsql} GROUP BY t, user, model_id ORDER BY t",
            [GRAINS[g]] + args).fetchall()

    raw = fetch(grain)
    if len(raw) > MAXROWS and grain == "minute":
        grain = "hour"
        raw = fetch(grain)
    con.close()

    cat, keys = catalogue(), set(rt)
    out, unpriced, listed = [], {}, set()
    for r in raw:
        key, disp = resolve(r["model_id"], cat, keys)
        cost, missing, sources = 0., 0, set()
        for tier, field in zip(TIERS, ('i', 'o', 'cr', 'cw')):
            count = r[field]
            if not count:
                continue
            price, source = price_for(rt.get(key, {}), tier, r['t'][:10])
            if price is None:
                missing += count
            else:
                cost += count * price / 1e6
                sources.add(source)
        if missing:
            unpriced[disp] = unpriced.get(disp, 0) + missing
        if 'list' in sources:
            listed.add(disp)
        out.append({"t": r["t"], "user": r["user"], "model": disp, "calls": r["calls"],
                    "cost": cost, "in": r["i"], "out": r["o"],
                    "cache_read": r["cr"], "cache_write": r["cw"], "priced": not missing,
                    "missing": missing, "sources": sorted(sources)})
    unp = [{"model": k, "tokens": v} for k, v in sorted(unpriced.items(), key=lambda kv: -kv[1])]
    return out, grain, {"min": span["a"], "max": span["b"]}, unp, sorted(listed), rt.get("_updated")

sys.path.insert(0, HERE)
from models import catalogue, resolve
from rates import price_for, TIERS

def run_pipeline():
    """(ok, message, seconds). Never raises."""
    t0 = time.time()
    env = dict(os.environ)
    try:
        # start_new_session so a timeout kills the whole pipeline, not just the
        # shell, leaving collect.py orphaned and writing to spend.db
        p = subprocess.Popen(["./refresh.sh", "--fast"], cwd=HERE, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, start_new_session=True)
        try:
            o, e = p.communicate(timeout=180)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(p.pid), 15)
            o, e = p.communicate(timeout=10)
            return False, "pipeline timed out after 180s", round(time.time()-t0, 1)
        return p.returncode == 0, (e or o)[-400:], round(time.time()-t0, 1)
    except Exception as ex:
        return False, f"{type(ex).__name__}: {ex}", round(time.time()-t0, 1)

def last_built():
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(os.path.getmtime(DB)))
    except OSError:
        return None

def _token():
    return hmac.new(PASSWORD.encode(), b"bedrock-dash", hashlib.sha256).hexdigest()

class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw): super().__init__(*a, directory=HERE, **kw)

    def _authed(self):
        if not PASSWORD:
            return True
        cookies = self.headers.get("Cookie") or ""
        for part in cookies.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and hmac.compare_digest(v, _token()):
                return True
        hdr = self.headers.get("Authorization") or ""
        if hdr.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(hdr[6:]).decode().partition(":")
            except Exception:
                return False
            if hmac.compare_digest(user, USERNAME) and hmac.compare_digest(pw, PASSWORD):
                self._set_cookie = True
                return True
        return False

    def _challenge(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="bedrock-spend"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()
    def log_message(self, fmt, *args):
        if "/api/" in self.path:
            sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        # a successful basic auth issues a cookie, because browsers do not
        # attach basic credentials to subresource fetches like /api/data
        if getattr(self, "_set_cookie", False):
            self._set_cookie = False
            self.send_header("Set-Cookie",
                f"{COOKIE}={_token()}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000")
        if self.path.endswith((".json", ".html")) or self.path.rstrip("/") in ("", "/api/data"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        # One-shot link login: ?key=<password> sets the cookie and redirects to
        # the same path without the key. Credentials embedded in the URL itself
        # (https://user:pass@host/) cannot be used, because browsers refuse to
        # build a fetch Request from a page URL that carries credentials, so the
        # page would load but every API call would fail.
        #
        # Accepted on ANY path, not just "/", because CloudFront's
        # DefaultRootObject rewrites "/" to "/index.html" before forwarding.
        if PASSWORD:
            q = parse_qs(u.query)
            key = (q.get("key") or [None])[0]
            if key is not None and hmac.compare_digest(key, PASSWORD):
                self._set_cookie = True
                rest = {k: v for k, v in q.items() if k != "key"}
                loc = (u.path or "/") + (("?" + urlencode(rest, doseq=True)) if rest else "")
                self.send_response(302)
                self.send_header("Location", loc)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if not self._authed():
            return self._challenge()
        if u.path.rstrip("/") != "/api/data":
            return super().do_GET()
        q = parse_qs(u.query)
        one = lambda k, d=None: (q.get(k) or [d])[0]
        try:
            rows, grain, span, unpriced, listed, updated = query(one("from"), one("to"), one("grain"))
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": str(e)})
        return self._json(200, {
            "pricing_updated": updated, "generated": last_built(), "grain": grain, "rows": rows, "span": span,
            "users": sorted({r["user"] for r in rows}),
            "models": sorted({r["model"] for r in rows}),
            "unpriced_models": unpriced,
            "list_priced_models": listed,
        })

    def do_POST(self):
        if not self._authed():
            return self._challenge()
        global _last_refresh
        if urlparse(self.path).path.rstrip("/") != "/api/refresh":
            return self._json(404, {"error": "not found"})
        with _lock:
            age = time.time() - _last_refresh
            if age < MIN_GAP:
                return self._json(429, {"error": "too soon", "retry_after": int(MIN_GAP-age)+1})
            # arm the gate on the ATTEMPT, not on success: otherwise a failing
            # pipeline is retriable every 60s by every client forever
            _last_refresh = time.time()
            ok, msg, secs = run_pipeline()
        if not ok: return self._json(500, {"error": "pipeline failed", "detail": msg})
        return self._json(200, {"took": secs, "generated": last_built()})

class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

if __name__ == "__main__":
    with Server((BIND, PORT), Handler) as httpd:
        print(f"dashboard on http://{BIND}:{PORT}/"
              + ("" if PASSWORD else "  (no DASH_PASSWORD set: auth disabled)"),
              file=sys.stderr, flush=True)
        httpd.serve_forever()
