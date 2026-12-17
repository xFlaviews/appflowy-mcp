"""End-to-end test of remote mode: OAuth 2.1 (DCR + PKCE + login page) and tool calls as two users.

usage: AF_URL=https://appflowy.example.com PAGE="Some shared page" USER1_EMAIL=.. USER1_PW=.. USER2_EMAIL=.. USER2_PW=.. uv run python remote_test.py
Passwords come from the environment and are never printed.
"""
import base64, hashlib, json, os, re, secrets, sys, urllib.parse

import httpx

URL = os.environ.get("AF_URL", "http://localhost:8765").rstrip("/")
REDIRECT = "http://localhost:53682/callback"
c = httpx.Client(timeout=60, follow_redirects=False, headers={"User-Agent": "curl/8.7.1"})


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  [{info}]" if info and not ok else ""))
    if not ok:
        sys.exit(1)


def oauth(email, pw):
    reg = c.post(f"{URL}/register", json={"redirect_uris": [REDIRECT], "client_name": "remote_test",
                                          "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
                                          "response_types": ["code"]}).json()
    cid = reg["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = {"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "code_challenge": challenge,
         "code_challenge_method": "S256", "state": "st4te", "scope": "appflowy", "resource": f"{URL}/mcp"}
    r = c.get(f"{URL}/authorize", params=q)
    check("authorize redirects to the login page", r.status_code == 302 and "/mcp/login?req=" in r.headers["location"], r.text[:200])
    login = r.headers["location"]
    rid = urllib.parse.parse_qs(urllib.parse.urlparse(login).query)["req"][0]
    page = c.get(login)
    check("login page shows", page.status_code == 200 and "Sign in" in page.text)
    bad = c.post(f"{URL}/mcp/login", data={"req": rid, "email": email, "password": "wrong-" + secrets.token_hex(4)})
    check("wrong password refused", bad.status_code == 401 and "non corretti" in bad.text)
    ok = c.post(f"{URL}/mcp/login", data={"req": rid, "email": email, "password": pw})
    loc = ok.headers.get("location", "")
    check("login redirects to the client with code+state", ok.status_code == 302 and loc.startswith(REDIRECT) and "state=st4te" in loc, ok.text[:200])
    code = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["code"][0]
    bad_pkce = c.post(f"{URL}/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                              "client_id": cid, "code_verifier": "x" * 50})
    check("wrong PKCE verifier refused", bad_pkce.status_code == 400)
    tok = c.post(f"{URL}/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                         "client_id": cid, "code_verifier": verifier, "resource": f"{URL}/mcp"}).json()
    check("token issued", "access_token" in tok and "refresh_token" in tok, str(tok)[:200])
    return cid, tok


def rpc(token, method, params=None, id_=1):
    h = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
         "Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18"}
    r = c.post(f"{URL}/mcp", headers=h, json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})
    return r.status_code, (r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text)


def call(token, tool, args=None):
    st, body = rpc(token, "tools/call", {"name": tool, "arguments": args or {}})
    assert st == 200, (st, body)
    res = body["result"]
    return res.get("isError"), res["content"][0]["text"]


u1 = (os.environ["USER1_EMAIL"], os.environ["USER1_PW"])
u2 = (os.environ["USER2_EMAIL"], os.environ["USER2_PW"])
st, _ = rpc("forged-" + secrets.token_hex(8), "tools/list")
check("forged bearer refused (401)", st == 401)
cid1, t1 = oauth(*u1)
st, init = rpc(t1["access_token"], "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
check("initialize", st == 200 and "result" in init, str(init)[:200])
st, tl = rpc(t1["access_token"], "tools/list")
check("tools/list", st == 200 and len(tl["result"]["tools"]) >= 25, str(len(tl.get("result", {}).get("tools", []))))
err, txt = call(t1["access_token"], "appflowy_list_databases", {"response_format": "json"})
check("read tool as user 1", not err, txt[:200])
cid2, t2 = oauth(*u2)

# identity: favorites are per user, so a favorite set by user 1 must not appear for user 2 (PAGE: a page both can see)
err, txt = call(t1["access_token"], "appflowy_search_pages", {"query": os.environ["PAGE"], "response_format": "json"})
pid = json.loads(txt)["pages"][0]["id"]
call(t1["access_token"], "appflowy_set_favorite", {"page": pid, "favorite": True})
f1 = [x["id"] for x in json.loads(call(t1["access_token"], "appflowy_list_favorites", {"response_format": "json"})[1])["favorites"]]
f2 = [x["id"] for x in json.loads(call(t2["access_token"], "appflowy_list_favorites", {"response_format": "json"})[1])["favorites"]]
call(t1["access_token"], "appflowy_set_favorite", {"page": pid, "favorite": False})
check("each call runs as its own user (favorites differ)", pid in f1 and pid not in f2, f"{pid in f1} {pid in f2}")

r = c.post(f"{URL}/token", data={"grant_type": "refresh_token", "refresh_token": t1["refresh_token"], "client_id": cid1}).json()
check("refresh token rotates", "access_token" in r and r["refresh_token"] != t1["refresh_token"], str(r)[:200])
st, _ = rpc(t1["access_token"], "tools/list")
check("old access token dead after refresh", st == 401)
again = c.post(f"{URL}/token", data={"grant_type": "refresh_token", "refresh_token": t1["refresh_token"], "client_id": cid1})
check("spent refresh token refused", again.status_code == 400)
err, txt = call(r["access_token"], "appflowy_list_databases", {"response_format": "json"})
check("new access token works", not err and json.loads(txt), txt[:200])
# the SDK (2.3.0) wants a client_secret field even for public clients; an empty one passes
rv = c.post(f"{URL}/revoke", data={"token": r["access_token"], "client_id": cid1, "client_secret": ""})
st, _ = rpc(r["access_token"], "tools/list")
check("revoked token refused", rv.status_code == 200 and st == 401, f"{rv.status_code} {rv.text[:150]} {st}")
c.post(f"{URL}/revoke", data={"token": t2["access_token"], "client_id": cid2, "client_secret": ""})
print("REMOTE ALL OK")
