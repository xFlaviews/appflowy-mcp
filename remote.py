"""Remote (Streamable HTTP) mode: the same tools, served to the whole team with per-user OAuth 2.1.

Flow: an MCP client (Claude.ai connector, Claude Code) registers itself (dynamic client registration),
sends the user to /authorize with PKCE; we show a login page; the e-mail + password are checked once
against AppFlowy's GoTrue and never stored. We keep the user's GoTrue session (access + refresh token)
server-side, encrypted, and hand the client our own opaque tokens. Every tool call then runs with that
user's own AppFlowy token, so permissions are exactly the user's.

Config (env): APPFLOWY_URL, APPFLOWY_WORKSPACE_ID, MCP_PUBLIC_URL (public base URL, e.g. https://appflowy.example.com),
MCP_STORE (path of the encrypted store), MCP_STORE_KEY (Fernet key), MCP_PORT (default 8000).
"""
import asyncio, hashlib, re, html, json, os, secrets, threading, time, urllib.error, urllib.parse, urllib.request
from collections import defaultdict, deque

from cryptography.fernet import Fernet, InvalidToken
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, TokenError, construct_redirect_uri)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

BASE = os.environ["APPFLOWY_URL"].rstrip("/")
W = os.environ["APPFLOWY_WORKSPACE_ID"]
PUBLIC = os.environ["MCP_PUBLIC_URL"].rstrip("/")
TITLE = os.environ.get("MCP_LOGIN_TITLE", "AppFlowy MCP")  # name shown on the login page
RESOURCE = PUBLIC + "/mcp"
STORE = os.environ.get("MCP_STORE", "/data/store.enc")
ACCESS_TTL, REFRESH_TTL, CODE_TTL, LOGIN_TTL = 3600, 30 * 86400, 300, 900
UA = "curl/8.7.1"  # Cloudflare in front of AppFlowy blocks unknown agents


def _h(token):
    """Tokens are stored only as hashes: a leaked store file gives no usable MCP token."""
    return hashlib.sha256(token.encode()).hexdigest()


def _gotrue(grant, body):
    req = urllib.request.Request(f"{BASE}/gotrue/token?grant_type={grant}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


class Store:
    """clients, sessions (GoTrue tokens per login), access / refresh token hashes. One Fernet-encrypted
    JSON file on a volume (chmod 600). ponytail: one file + one lock, a database if it ever needs sharding."""

    def __init__(self, path, key):
        self.path, self.f, self.lock = path, Fernet(key), threading.RLock()
        self.d = {"clients": {}, "sessions": {}, "access": {}, "refresh": {}}
        if os.path.exists(path):
            try:
                self.d.update(json.loads(self.f.decrypt(open(path, "rb").read())))
            except InvalidToken:
                raise SystemExit("MCP_STORE_KEY does not decrypt MCP_STORE") from None

    def save(self):
        now = time.time()
        for k in ("access", "refresh"):
            self.d[k] = {h: t for h, t in self.d[k].items() if t["exp"] > now}
        live = {t["sid"] for k in ("access", "refresh") for t in self.d[k].values()}
        self.d["sessions"] = {s: v for s, v in self.d["sessions"].items() if s in live}
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(self.f.encrypt(json.dumps(self.d).encode()))
        os.replace(tmp, self.path)


class Provider:
    """OAuthAuthorizationServerProvider for the MCP SDK (authorization server and resource server in one)."""

    def __init__(self, store):
        self.s = store
        self.pending = {}  # login request id -> (client_id, AuthorizationParams, expires)
        self.codes = {}    # code -> (AuthorizationCode, sid)

    async def get_client(self, client_id):
        c = self.s.d["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def register_client(self, client_info):
        with self.s.lock:
            self.s.d["clients"][client_info.client_id] = client_info.model_dump(mode="json")
            self.s.save()

    async def authorize(self, client, params):
        rid = secrets.token_urlsafe(24)
        self.pending = {k: v for k, v in self.pending.items() if v[2] > time.time()}
        self.pending[rid] = (client.client_id, params, time.time() + LOGIN_TTL)
        return f"{PUBLIC}/mcp/login?req={rid}"

    def finish_login(self, rid, session):
        """Called by the login page once GoTrue accepted the password: issue the code, return the redirect."""
        client_id, params, _ = self.pending.pop(rid)
        sid = secrets.token_urlsafe(16)
        with self.s.lock:
            self.s.d["sessions"][sid] = session
        code = secrets.token_urlsafe(32)
        self.codes[code] = (AuthorizationCode(code=code, scopes=params.scopes or ["appflowy"], expires_at=time.time() + CODE_TTL,
                                              client_id=client_id, code_challenge=params.code_challenge,
                                              redirect_uri=params.redirect_uri,
                                              redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                                              resource=params.resource or RESOURCE, subject=session["email"]), sid)
        # params.redirect_uri was already checked against the registered client by the SDK: no open redirect
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client, authorization_code):
        hit = self.codes.get(authorization_code)
        if not hit or hit[0].client_id != client.client_id or hit[0].expires_at < time.time():
            return None
        return hit[0]

    def _issue(self, client_id, scopes, resource, sid, email):
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        now = time.time()
        base = {"client_id": client_id, "scopes": scopes, "resource": resource, "sid": sid, "email": email}
        with self.s.lock:
            self.s.d["access"][_h(access)] = {**base, "exp": now + ACCESS_TTL}
            self.s.d["refresh"][_h(refresh)] = {**base, "exp": now + REFRESH_TTL}
            self.s.save()
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          refresh_token=refresh, scope=" ".join(scopes))

    async def exchange_authorization_code(self, client, authorization_code):
        code, sid = self.codes.pop(authorization_code.code)
        return self._issue(client.client_id, code.scopes, code.resource, sid, code.subject)

    async def load_refresh_token(self, client, refresh_token):
        t = self.s.d["refresh"].get(_h(refresh_token))
        if not t or t["client_id"] != client.client_id or t["exp"] < time.time():
            return None
        return RefreshToken(token=refresh_token, client_id=t["client_id"], scopes=t["scopes"], expires_at=int(t["exp"]),
                            resource=t["resource"], subject=t["email"])

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        with self.s.lock:
            t = self.s.d["refresh"].pop(_h(refresh_token.token), None)  # rotate: the old one is spent
            if not t:
                raise TokenError("invalid_grant", "refresh token already used")
            for h in [h for h, a in self.s.d["access"].items() if a["sid"] == t["sid"]]:
                del self.s.d["access"][h]
        if t["sid"] not in self.s.d["sessions"]:
            raise TokenError("invalid_grant", "session ended, log in again")
        return self._issue(client.client_id, scopes or t["scopes"], t["resource"], t["sid"], t["email"])

    async def load_access_token(self, token):
        t = self.s.d["access"].get(_h(token))
        if not t or t["exp"] < time.time() or t["sid"] not in self.s.d["sessions"]:
            return None
        return AccessToken(token=token, client_id=t["client_id"], scopes=t["scopes"], expires_at=int(t["exp"]),
                           resource=t["resource"], subject=t["email"], claims={"sid": t["sid"]})

    async def revoke_token(self, token):
        with self.s.lock:
            for k in ("access", "refresh"):
                t = self.s.d[k].get(_h(token.token))
                if t:
                    self.s.d["sessions"].pop(t["sid"], None)  # ends the login: every token of it stops working
            self.s.save()


PROVIDER: Provider | None = None
_session_locks = defaultdict(threading.Lock)


def user_token(force=False):
    """The calling user's GoTrue access token (refreshed when near expiry). Never falls back to a shared account."""
    at = get_access_token()
    sid = (at.claims or {}).get("sid") if at else None
    sess = PROVIDER.s.d["sessions"].get(sid) if sid else None
    if not sess:
        raise ToolError("not signed in: reconnect the AppFlowy connector")
    with _session_locks[sid]:
        if force or time.time() > sess["exp"] - 300:
            try:
                r = _gotrue("refresh_token", {"refresh_token": sess["refresh"]})
            except urllib.error.HTTPError:
                with PROVIDER.s.lock:
                    PROVIDER.s.d["sessions"].pop(sid, None); PROVIDER.s.save()
                raise ToolError("your AppFlowy session expired: reconnect the AppFlowy connector") from None
            with PROVIDER.s.lock:
                sess.update(access=r["access_token"], refresh=r["refresh_token"], exp=time.time() + float(r.get("expires_in", 3600)))
                PROVIDER.s.save()
        return sess["access"]


# ------------------------------------------------------------------ login page

_attempts = defaultdict(deque)  # ip or e-mail -> failure times


def _limited(*keys, n=8, window=900):
    now = time.time()
    for k in keys:
        q = _attempts[k]
        while q and q[0] < now - window:
            q.popleft()
        if len(q) >= n:
            return True
    return False


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · Sign in</title><style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#f6f7fb;font:15px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;color:#1f2330}}
form{{background:#fff;padding:32px;border-radius:14px;box-shadow:0 8px 30px rgba(20,30,60,.08);width:min(360px,90vw)}}
h1{{font-size:18px;margin:0 0 6px}} p{{color:#5b6070;margin:0 0 20px}}
label{{display:block;font-size:13px;margin:12px 0 4px;color:#3a3f4d}}
input{{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #d7dae3;border-radius:8px;font:inherit}}
button{{margin-top:20px;width:100%;padding:11px;border:0;border-radius:8px;background:#00b5ff;color:#fff;font-weight:600;font:inherit;cursor:pointer}}
.err{{background:#fdecec;color:#b42318;padding:8px 12px;border-radius:8px;margin-bottom:8px}}</style></head><body>
<form method="post" action="/mcp/login"><h1>{title}</h1>
<p>Sign in with your AppFlowy account to connect <b>{client}</b>.</p>{error}
<input type="hidden" name="req" value="{rid}">
<label for="e">Email</label><input id="e" name="email" type="email" autocomplete="username" required value="{email}">
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Sign in and connect</button></form></body></html>"""


def _page(rid, client, error="", email="", status=200):
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return HTMLResponse(PAGE.format(title=html.escape(TITLE), rid=html.escape(rid), client=html.escape(client), error=err, email=html.escape(email)),
                        status_code=status, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                                     # no form-action: Chrome applies it to the redirect after the POST too, so 'self'
                                                     # blocks the way back to the client (chatgpt.com, claude.ai, localhost)
                                                     "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})


def _client_name(rid):
    c = PROVIDER.s.d["clients"].get(PROVIDER.pending[rid][0], {})
    return c.get("client_name") or "an MCP client"


async def login(request: Request) -> Response:
    if request.method == "GET":
        rid = request.query_params.get("req", "")
        if rid not in PROVIDER.pending:
            return HTMLResponse("Request expired: connect again from your MCP client.", status_code=400)
        return _page(rid, _client_name(rid))
    form = await request.form()
    rid, email, pw = form.get("req", ""), (form.get("email") or "").strip().lower(), form.get("password") or ""
    if rid not in PROVIDER.pending or PROVIDER.pending[rid][2] < time.time():
        return HTMLResponse("Request expired: connect again from your MCP client.", status_code=400)
    ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
    if _limited("ip:" + ip, "mail:" + email):
        return _page(rid, _client_name(rid), "Too many attempts. Try again in 15 minutes.", email, 429)
    try:
        r = await asyncio.to_thread(_gotrue, "password", {"email": email, "password": pw})
    except urllib.error.HTTPError:
        _attempts["ip:" + ip].append(time.time()); _attempts["mail:" + email].append(time.time())
        return _page(rid, _client_name(rid), "Wrong email or password.", email, 401)
    # only members of the workspace may connect
    req = urllib.request.Request(f"{BASE}/api/workspace/{W}/folder?depth=1",
                                 headers={"Authorization": "Bearer " + r["access_token"], "User-Agent": UA})
    try:
        ok = json.loads(await asyncio.to_thread(lambda: urllib.request.urlopen(req, timeout=30).read())).get("code") in (0, None)
    except urllib.error.HTTPError:
        ok = False
    if not ok:
        return _page(rid, _client_name(rid), "This account is not a member of the workspace.", email, 403)
    url = PROVIDER.finish_login(rid, {"email": email, "access": r["access_token"], "refresh": r["refresh_token"],
                                      "exp": time.time() + float(r.get("expires_in", 3600))})
    return RedirectResponse(url, status_code=302)


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


async def collab_exists(request: Request) -> Response:
    """Stand-in for the web's GET /api/workspace/{w}/collab/{id}/collab-exists, which this OSS server lacks.
    Its /row-document-collab-exists takes a ROW id, so mapping the web's DOCUMENT id onto it always said
    "no" and the web then recreated row bodies empty. Here: the collab exists iff the server returns it
    to the caller (their own token, so no access is widened)."""
    w, oid = request.path_params["w"], request.path_params["oid"]
    if not (_UUID.match(w) and _UUID.match(oid)):
        return JSONResponse({"code": 1001, "message": "invalid id"}, status_code=400)
    auth = request.headers.get("authorization", "")
    def probe():
        req = urllib.request.Request(f"{BASE}/api/workspace/v1/{w}/collab/{oid}?collab_type=0",
                                     headers={"Authorization": auth, "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}
    st, body = await asyncio.to_thread(probe)
    if st in (401, 403):
        return JSONResponse({"code": 1004 if st == 403 else 1002, "message": "not allowed"}, status_code=st)
    if st == 200 and body.get("code", 0) == 0 and body.get("data"):
        exists = True
    elif st in (200, 404) and body.get("code") == -2:  # RecordNotFound
        exists = False
    else:  # anything else must not read as "missing": the web would then recreate the doc empty
        return JSONResponse({"code": -1, "message": "upstream error, retry"}, status_code=503)
    return JSONResponse({"data": {"exists": exists}, "code": 0, "message": "Operation completed successfully."})


def auth_kwargs():
    """MCPServer keyword arguments for remote mode."""
    global PROVIDER
    PROVIDER = Provider(Store(STORE, os.environ["MCP_STORE_KEY"].encode()))
    return {"auth_server_provider": PROVIDER,
            "auth": AuthSettings(issuer_url=PUBLIC, resource_server_url=RESOURCE, validate_token_resource=True,
                                 client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=["appflowy"], default_scopes=["appflowy"]),
                                 revocation_options=RevocationOptions(enabled=True), required_scopes=["appflowy"])}


def serve(mcp):
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings
    mcp.custom_route("/mcp/login", methods=["GET", "POST"])(login)
    mcp.custom_route("/api/workspace/{w}/collab/{oid}/collab-exists", methods=["GET"])(collab_exists)
    host = urllib.parse.urlparse(PUBLIC).netloc
    app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True, host="0.0.0.0",
                                  transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                                               allowed_hosts=[host, "appflowy_mcp:8000", "localhost:8000"],
                                                                               allowed_origins=[PUBLIC, "https://claude.ai"]))
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("MCP_PORT", "8000")), proxy_headers=True,
                forwarded_allow_ips="*", access_log=False)  # access log off: query strings carry codes
