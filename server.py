"""MCP server for a self-hosted AppFlowy Cloud workspace (stdio).

Reads and writes pages and databases of one workspace with a bot account.
Config: ~/.config/appflowy-mcp/env (or env vars) with APPFLOWY_URL, APPFLOWY_WORKSPACE_ID,
APPFLOWY_EMAIL, APPFLOWY_PASSWORD.

How it talks to AppFlowy (see README for the pitfalls):
- Reads: the raw Yjs state of a collab (GET /api/workspace/v1/{W}/collab/{id}), decoded with pycrdt.
- Page writes: create uses the server endpoint (page_data), which builds the blocks itself. Append,
  replace, row bodies and cell edits are Yjs updates sent to /collab/{id}/web-update, the same call the web app makes, from a 32-bit Yjs client id
  (53-bit ids made the JS web clients drop our inserts).
"""
import contextvars, functools, json, mimetypes, os, random, re, threading, time, urllib.error, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Annotated, Literal

import pycrdt
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError  # message reaches the model; other exceptions are hidden
from mcp.types import ToolAnnotations
from pydantic import Field

DOC, DATABASE, ROW = 0, 1, 4  # collab types
DEVICE = "appflowy-mcp"
UA = "curl/8.7.1"  # Cloudflare in front of the server 403s Python's default User-Agent
T_TEXT, T_NUM, T_DATE, T_SEL, T_MULTI, T_CHECK, T_URL, T_CHECKLIST = 0, 1, 2, 3, 4, 5, 6, 7
T_EDITED, T_CREATED, T_REL = 8, 9, 10
TYPE_NAME = {0: "text", 1: "number", 2: "date", 3: "select", 4: "multi_select", 5: "checkbox",
             6: "url", 7: "checklist", 8: "last_edited_time", 9: "created_time", 10: "relation",
             11: "summary", 12: "translate", 13: "time", 14: "media", 15: "person", 16: "rollup"}
LAYOUT_NAME = {0: "document", 1: "grid", 2: "board", 3: "calendar", 4: "chat"}


# ------------------------------------------------------------------ config + HTTP

# Remote mode (Streamable HTTP + per-user OAuth, see remote.py): every call uses the caller's own
# AppFlowy session; there is no shared account. Local mode (stdio): one account from the env file.
REMOTE = os.environ.get("APPFLOWY_MCP_TRANSPORT") == "http"


def _config():
    cfg = {}
    p = os.path.expanduser(os.environ.get("APPFLOWY_ENV_FILE", "~/.config/appflowy-mcp/env"))
    if os.path.exists(p):
        for line in open(p):
            line = line.strip().removeprefix("export ")
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip("'\"")
    cfg.update({k: v for k, v in os.environ.items() if k.startswith("APPFLOWY_")})
    need = ("APPFLOWY_URL", "APPFLOWY_WORKSPACE_ID") + (() if REMOTE else ("APPFLOWY_EMAIL", "APPFLOWY_PASSWORD"))
    missing = [k for k in need if not cfg.get(k)]
    if missing:
        raise ToolError(f"missing config {missing} (set them in {p} or the environment)")
    return cfg


CFG = _config()
BASE, W = CFG["APPFLOWY_URL"].rstrip("/"), CFG["APPFLOWY_WORKSPACE_ID"]
_auth = {"access": None, "refresh": None, "exp": 0.0}
_auth_lock = threading.Lock()


def _raw(method, path, body=None, headers=None, auth=True):
    h = {"User-Agent": UA, "Content-Type": "application/json", **(headers or {})}
    if auth:
        h["Authorization"] = "Bearer " + _token()
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    r = urllib.request.urlopen(urllib.request.Request(BASE + path, data=data, method=method, headers=h), timeout=60)
    raw = r.read()
    return json.loads(raw) if raw else {}


def _token(force=False):
    if REMOTE:
        import remote
        return remote.user_token(force)
    with _auth_lock:
        if not force and _auth["access"] and time.time() < _auth["exp"] - 300:
            return _auth["access"]
        r = None
        if _auth["refresh"]:
            try:
                r = _raw("POST", "/gotrue/token?grant_type=refresh_token",
                         {"refresh_token": _auth["refresh"]}, auth=False)
            except urllib.error.HTTPError:
                r = None  # refresh token used/expired: log in again
        if r is None:
            try:
                r = _raw("POST", "/gotrue/token?grant_type=password",
                         {"email": CFG["APPFLOWY_EMAIL"], "password": CFG["APPFLOWY_PASSWORD"]}, auth=False)
            except urllib.error.HTTPError as e:
                raise ToolError(f"AppFlowy login failed: HTTP {e.code} {e.read()[:200]!r}") from None
        _auth.update(access=r["access_token"], refresh=r.get("refresh_token"),
                     exp=time.time() + float(r.get("expires_in", 3600)))
        return _auth["access"]


def api(method, path, body=None, headers=None):
    """Call the AppFlowy API; JSON in/out. Retries a 401 once with a fresh token, and
    429/5xx (GETs also on network errors). AppFlowy reports some errors with HTTP 200 + code."""
    for attempt in range(4):
        try:
            out = _raw(method, path, body, headers)
            if isinstance(out, dict) and out.get("code"):
                raise ToolError(f"AppFlowy error on {method} {path}: {out.get('message') or out}")
            return out
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                _token(force=True); continue
            if e.code in (429, 502, 503, 504) and attempt < 3:
                time.sleep(2 * (attempt + 1)); continue
            raise ToolError(f"AppFlowy HTTP {e.code} on {method} {path}: {e.read()[:300].decode(errors='replace')}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if method == "GET" and attempt < 3:  # never blindly retry a write
                time.sleep(2 * (attempt + 1)); continue
            raise ToolError(f"AppFlowy unreachable ({method} {path}): {e}") from None


def load(object_id, ctype):
    """Fetch a collab and return (pycrdt.Doc, state vector before any edit)."""
    d = api("GET", f"/api/workspace/v1/{W}/collab/{object_id}?collab_type={ctype}")["data"]
    doc = pycrdt.Doc(client_id=random.getrandbits(32))  # 32-bit like the JS clients
    doc.apply_update(bytes(d["doc_state"]))
    return doc, doc.get_state()


def push(object_id, ctype, doc, sv):
    upd = doc.get_update(sv)
    if len(upd) <= 2:
        return False  # nothing changed
    api("POST", f"/api/workspace/v1/{W}/collab/{object_id}/web-update",
        {"doc_state": list(upd), "collab_type": ctype}, {"client-version": "web", "device-id": DEVICE})
    return True


def pmap(fn, items):
    ctx = contextvars.copy_context()  # worker threads keep the caller's identity (remote mode)
    with ThreadPoolExecutor(8) as ex:
        return list(ex.map(lambda x: ctx.copy().run(fn, x), items))


# ------------------------------------------------------------------ folder / page lookup

def folder():
    """Flat list of views: {id, name, layout, parent, path, is_space}."""
    out = []

    def walk(n, path):
        for c in n.get("children") or []:
            p = path + [c["name"]]
            out.append({"id": c["view_id"], "name": c["name"], "layout": c.get("layout"),
                        "parent": n["view_id"], "path": " / ".join(p), "is_space": bool(c.get("is_space")),
                        "edited": c.get("last_edited_time"), "icon": (c.get("icon") or {}).get("value")})
            walk(c, p)
    walk(api("GET", f"/api/workspace/{W}/folder?depth=10")["data"], [])
    return out


def resolve(page, views=None, layout=None):
    """A view by id, exact title (case-insensitive), or unique title substring."""
    views = views or folder()
    if layout is not None:
        views = [v for v in views if v["layout"] == layout]
    page = page.strip()
    for v in views:
        if v["id"] == page:
            return v
    for match in (lambda v: v["name"].casefold() == page.casefold(),
                  lambda v: page.casefold() in v["name"].casefold()):
        hits = [v for v in views if match(v)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise ToolError(f"'{page}' is ambiguous, pass a view id: " +
                             "; ".join(f"{v['id']} ({v['path']})" for v in hits))
    raise ToolError(f"no page matches '{page}'. Use appflowy_search_pages to find it.")


# Text colours: Markdown has none, so <font color="name">..</font> and <mark>..</mark> carry them.
COLORS = {"gray": "0xFF787774", "brown": "0xFF9F6B53", "orange": "0xFFD9730D", "yellow": "0xFFCB912F",
          "green": "0xFF448361", "blue": "0xFF337EA9", "purple": "0xFF9065B0", "pink": "0xFFC14C8A", "red": "0xFFD44C47"}
COLOR_NAMES = {v.lower(): k for k, v in COLORS.items()}
MARK_BG = "0x4DFFEB3B"  # translucent yellow highlight
CALLOUTS = {"note": "📝", "tip": "💡", "info": "ℹ️", "warning": "⚠️", "important": "❗", "caution": "🛑", "success": "✅"}
CALLOUT_KIND = {v: k for k, v in CALLOUTS.items()}

# ------------------------------------------------------------------ document -> markdown

def _delta_of(tm, b):
    ext = b.get("external_id")
    if ext and ext in tm:
        return [(s, a or {}) for s, a in tm[ext].diff() if isinstance(s, str)]
    data = json.loads(b.get("data") or "{}")
    return [(op.get("insert", ""), op.get("attributes") or {}) for op in data.get("delta") or []]


def _inline(delta, names):
    out = []
    for s, a in delta:
        m = a.get("mention")
        if isinstance(m, str):
            m = json.loads(m)
        if m:
            if m.get("type") == "person":
                out.append(f"@[{m.get('person_name') or m.get('person_id')}]")
            elif m.get("page_id"):
                out.append(f"[[{names.get(m['page_id'], m['page_id'])}]]")
            elif m.get("date"):
                out.append(f"@{m['date'][:16]}")
            else:
                out.append(s)
            continue
        if not s.strip():
            out.append(s); continue
        lead, core, trail = re.match(r"^(\s*)(.*?)(\s*)$", s, re.S).groups()
        if a.get("code"): core = f"`{core}`"
        if a.get("bold"): core = f"**{core}**"
        if a.get("italic"): core = f"*{core}*"
        if a.get("strikethrough"): core = f"~~{core}~~"
        if a.get("href", "").startswith("mailto:") and core.startswith("@"):
            core = f"@[{core[1:]}]"  # a person, as written by @[Name]
        elif a.get("href"): core = f"[{core}]({a['href']})"
        if a.get("font_color"):
            c = str(a["font_color"]); core = f'<font color="{COLOR_NAMES.get(c.lower(), c)}">{core}</font>'
        if a.get("bg_color"): core = f"<mark>{core}</mark>"
        out.append(lead + core + trail)
    return "".join(out)


def doc_to_md(doc, names):
    root = doc.get("data", type=pycrdt.Map)
    if "document" not in root:
        return ""
    d = root["document"]
    bl, cm, tm = d["blocks"], d["meta"]["children_map"], d["meta"]["text_map"]
    kids = lambda b: [bl[i] for i in (cm[b["children"]] if b.get("children") and b["children"] in cm else []) if i in bl]
    text = lambda b: _inline(_delta_of(tm, b), names)
    lines = []

    def table(b):
        rows = [[" ".join(text(p) for p in kids(cell)).replace("|", "\\|").replace("\n", " ") for cell in kids(r)]
                for r in kids(b)]
        if not rows:
            return
        w = max(len(r) for r in rows)
        rows = [r + [""] * (w - len(r)) for r in rows]
        lines.append("| " + " | ".join(rows[0]) + " |")
        lines.append("|" + "---|" * w)
        lines.extend("| " + " | ".join(r) + " |" for r in rows[1:])

    def walk(children, ind):
        n, prev = 0, None
        lists = ("bulleted_list", "numbered_list", "todo_list", "toggle_list")
        for b in children:
            ty, data = b["ty"], json.loads(b.get("data") or "{}")
            pad = "  " * ind
            if ind == 0 and prev and not (ty in lists and prev in lists):
                lines.append("")  # blank line between top-level blocks, lists stay tight
            prev = ty
            n = n + 1 if ty == "numbered_list" else 0
            sub = ind + 1
            if ty == "heading":
                lines.append(f"{'#' * int(data.get('level', 1))} {text(b)}"); sub = ind
            elif ty == "bulleted_list":
                lines.append(f"{pad}- {text(b)}")
            elif ty == "numbered_list":
                if n == 1 and data.get("number"): n = int(data["number"])
                lines.append(f"{pad}{n}. {text(b)}")
            elif ty == "todo_list":
                lines.append(f"{pad}- [{'x' if data.get('checked') else ' '}] {text(b)}")
            elif ty == "toggle_list":
                lvl = data.get("level")
                lines.append(f"{pad}<details><summary>{'#' * int(lvl) + ' ' if lvl else ''}{text(b)}</summary>")
                walk(kids(b), ind)
                lines.append(f"{pad}</details>")
                continue
            elif ty == "quote":
                lines.append(f"{pad}> {text(b)}")
            elif ty == "callout":
                icon = data.get("icon") or "💡"
                lines.append(f"{pad}> [!{CALLOUT_KIND.get(icon, icon)}] {text(b)}")
            elif ty == "code":
                lines.extend([f"{pad}```{data.get('language', '')}", *[pad + l for l in text(b).split("\n")], f"{pad}```"])
            elif ty == "divider":
                lines.append("---")
            elif ty in ("simple_table", "table"):
                if ty == "table":  # older format: cells carry rowPosition/colPosition
                    cells = kids(b)
                    grid = {}
                    for c in cells:
                        cd = json.loads(c.get("data") or "{}")
                        grid[(int(cd.get("rowPosition", 0)), int(cd.get("colPosition", 0)))] = c
                    rmax = max((r for r, _ in grid), default=-1) + 1
                    cmax = max((c for _, c in grid), default=-1) + 1
                    rows = [["" if (r, c) not in grid else " ".join(text(p) for p in kids(grid[(r, c)]))
                             for c in range(cmax)] for r in range(rmax)]
                    if rows:
                        lines.append("| " + " | ".join(rows[0]) + " |"); lines.append("|" + "---|" * cmax)
                        lines.extend("| " + " | ".join(r) + " |" for r in rows[1:])
                else:
                    table(b)
                continue
            elif ty == "image":
                lines.append(f"{pad}![]({data.get('url', '')})")
            elif ty == "file":
                lines.append(f"{pad}[📎 {data.get('name') or 'file'}]({data.get('url', '')})")
            elif ty in ("link_preview", "bookmark"):
                lines.append(f"{pad}<{data.get('url', '')}>")
            elif ty == "math_equation":
                lines.append(f"{pad}$${data.get('formula', '')}$$")
            elif ty in ("grid", "board", "calendar"):
                vid = data.get("view_id", "")
                lines.append(f"{pad}[database: {names.get(vid, vid)}]")
            elif ty == "paragraph":
                lines.append(pad + text(b))
            else:
                t = text(b)
                lines.append(f"{pad}[{ty}] {t}".rstrip())
            walk(kids(b), sub)

    page = bl[d["page_id"]]
    walk(kids(page), 0)
    return "\n".join(lines).strip() + "\n"


# ------------------------------------------------------------------ markdown -> blocks

_INLINE = re.compile(r"@\[(?P<pp>[^\]]+)\]|<font color=[\"']?(?P<fc>[#\w]+)[\"']?>(?P<ft>.+?)</font>|<mark>(?P<mk>.+?)</mark>|\*\*(?P<b>.+?)\*\*|~~(?P<s>.+?)~~|`(?P<c>[^`]+)`|\[\[(?P<m>[^\]]+)\]\]"
                     r"|\[(?P<lt>[^\]]+)\]\((?P<lu>[^)\s]+)\)|(?<![\w*])\*(?P<i>[^*\s][^*]*?)\*(?!\*)"
                     r"|(?<!\w)_(?P<i2>[^_\s][^_]*?)_(?!\w)")


_people_cache = {"t": 0.0, "map": {}}


def people():
    """Workspace people that can be mentioned, keyed by casefolded name and e-mail (cached 5 min)."""
    if time.time() - _people_cache["t"] > 300:
        mp = {}
        for p in api("GET", f"/api/workspace/{W}/mentionable-person")["data"]["persons"]:
            for k in (p["name"], p["email"], p["email"].split("@")[0]):
                mp.setdefault(k.casefold(), p)
        _people_cache.update(t=time.time(), map=mp)
    return _people_cache["map"]


def md_inline(s, name_to_id):
    """Markdown inline -> AppFlowy delta ops. [[Page]] becomes a page mention if the page exists."""
    ops, pos = [], 0
    for m in _INLINE.finditer(s):
        if m.start() > pos:
            ops.append({"insert": s[pos:m.start()]})
        g = m.groupdict()
        if g["pp"] is not None:
            who = people().get(g["pp"].strip().casefold())
            # ponytail: a mailto link, not a person mention. The deployed web app has no people in its
            # @-menu and renders API-made person mentions as "@deleted"; switch when it supports them.
            ops.append({"insert": "@" + who["name"], "attributes": {"href": "mailto:" + who["email"]}}
                       if who else {"insert": m.group(0)})
        elif g["fc"] is not None:
            c = COLORS.get(g["fc"].lower()) or ("0xFF" + g["fc"].lstrip("#").upper() if g["fc"].startswith("#") else g["fc"])
            ops += [dict(o, attributes={**o.get("attributes", {}), "font_color": c}) for o in md_inline(g["ft"], name_to_id)]
        elif g["mk"] is not None:
            ops += [dict(o, attributes={**o.get("attributes", {}), "bg_color": MARK_BG}) for o in md_inline(g["mk"], name_to_id)]
        elif g["b"] is not None:
            ops += [dict(o, attributes={**o.get("attributes", {}), "bold": True}) for o in md_inline(g["b"], name_to_id)]
        elif g["s"] is not None:
            ops.append({"insert": g["s"], "attributes": {"strikethrough": True}})
        elif g["c"] is not None:
            ops.append({"insert": g["c"], "attributes": {"code": True}})
        elif g["m"] is not None:
            pid = name_to_id.get(g["m"].strip().casefold())
            ops.append({"insert": "$", "attributes": {"mention": {"type": "page", "page_id": pid}}}
                       if pid else {"insert": m.group(0)})
        elif g["lt"] is not None:
            ops.append({"insert": g["lt"], "attributes": {"href": g["lu"]}})
        else:
            ops.append({"insert": g["i"] or g["i2"], "attributes": {"italic": True}})
        pos = m.end()
    if pos < len(s):
        ops.append({"insert": s[pos:]})
    return [o for o in ops if o["insert"]]


def md_to_blocks(md, name_to_id=None):
    """Markdown -> list of AppFlowy SerdeBlock dicts {type, data, children}. Supports headings,
    paragraphs, - / 1. / - [ ] lists (nested by indentation), toggles (<details><summary>Title</summary>
    ...</details>, a '## ' title makes a toggle heading; or - ▸ item), > [!note] callouts, > quotes,
    ``` code, --- dividers, pipe tables, ![](url) images."""
    name_to_id = name_to_id or {}
    blk = lambda ty, txt=None, **data: {"type": ty, "data": {**data, **({"delta": md_inline(txt, name_to_id)} if txt is not None else {})}, "children": []}
    out, stack = [], []  # stack: (indent, block) of list items that can take children
    lines = md.replace("\t", "    ").split("\n")
    i = 0
    while i < len(lines):
        raw = lines[i]; line = raw.strip(); ind = len(raw) - len(raw.lstrip(" "))
        i += 1
        if not line:
            continue
        b, nestable = None, False
        if line.startswith("```"):
            code = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i][ind:] if lines[i][:ind].strip() == "" else lines[i]); i += 1
            i += 1
            b = {"type": "code", "data": {"language": line[3:].strip(), "delta": [{"insert": "\n".join(code)}] if code else []}, "children": []}
        elif m := re.match(r"^<details>\s*<summary>(.*?)</summary>(.*)$", line):
            depth, inner = 1, [m.group(2)] if m.group(2).strip() else []
            while i < len(lines) and depth:
                s_ = lines[i].strip()
                depth += s_.count("<details>") - s_.count("</details>")
                if depth:
                    inner.append(lines[i][ind:] if lines[i][:ind].strip() == "" else lines[i])
                i += 1
            title = m.group(1).strip()
            hm = re.match(r"^(#{1,6})\s+(.*)$", title)
            b = blk("toggle_list", hm.group(2) if hm else title, collapsed=False, **({"level": len(hm.group(1))} if hm else {}))
            b["children"] = md_to_blocks("\n".join(inner), name_to_id)
        elif m := re.match(r"^(#{1,6})\s+(.*)$", line):
            b = blk("heading", m.group(2), level=len(m.group(1)))
        elif re.match(r"^(-{3,}|\*{3,}|_{3,})$", line):
            b = blk("divider")
        elif line.startswith("|") and i < len(lines) and re.match(r"^\|?\s*:?-{2,}", lines[i].strip()):
            rows = [line]
            i += 1  # skip the separator
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip()); i += 1
            cells = [[c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", r.strip("|"))] for r in rows]
            w = max(len(r) for r in cells)
            b = {"type": "simple_table", "data": {}, "children": [
                {"type": "simple_table_row", "data": {}, "children": [
                    {"type": "simple_table_cell", "data": {}, "children": [blk("paragraph", (r + [""] * w)[c])]}
                    for c in range(w)]} for r in cells]}
        elif m := re.match(r"^!\[[^\]]*\]\(([^)\s]+)\)$", line):
            b = {"type": "image", "data": {"url": m.group(1), "image_type": 2}, "children": []}
        elif m := re.match(r"^[-*+]\s+\[([ xX])\]\s*(.*)$", line):
            b, nestable = blk("todo_list", m.group(2), checked=m.group(1) != " "), True
        elif m := re.match(r"^[-*+]\s+▸\s*(.*)$", line):
            b, nestable = blk("toggle_list", m.group(1), collapsed=False), True
        elif m := re.match(r"^[-*+]\s+(.*)$", line):
            b, nestable = blk("bulleted_list", m.group(1)), True
        elif m := re.match(r"^(\d+)[.)]\s+(.*)$", line):
            b, nestable = blk("numbered_list", m.group(2)), True
        elif m := re.match(r"^>\s*\[!([^\]]+)\]\s*(.*)$", line):
            kind = m.group(1).strip()
            b = blk("callout", m.group(2), icon=CALLOUTS.get(kind.lower(), kind))
        elif line.startswith(">"):
            b = blk("quote", line.lstrip(">").strip())
        else:
            b = blk("paragraph", line)
        while stack and stack[-1][0] >= ind:
            stack.pop()
        (stack[-1][1]["children"] if stack and ind > 0 else out).append(b)
        if nestable:
            stack.append((ind, b))
    return out


def _bid():
    return "".join(random.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-") for _ in range(10))


def insert_blocks(d, blocks, parent_id):
    """Write SerdeBlock dicts into a document collab (the shape AppFlowy uses: one Map per block,
    children ids in meta.children_map[block id], text in meta.text_map[block id] as Y.Text).
    Used where no server endpoint exists (row documents)."""
    bl, cm, tm = d["blocks"], d["meta"]["children_map"], d["meta"]["text_map"]
    for b in blocks:
        bid = _bid()
        data = dict(b.get("data") or {})
        delta = data.pop("delta", None)
        has_text = delta is not None
        bl[bid] = pycrdt.Map({"id": bid, "ty": b["type"], "parent": parent_id, "children": bid,
                              "data": json.dumps(data, ensure_ascii=False),
                              "external_id": bid if has_text else None, "external_type": "text" if has_text else None})
        cm[bid] = pycrdt.Array()
        if has_text:
            tm[bid] = pycrdt.Text()
            txt = tm[bid]
            for op in delta:
                # {} not None: with None, Y.Text inherits the formatting of the text before (bold runs on)
                txt.insert(len(txt), op["insert"], op.get("attributes") or {})
        cm[bl[parent_id]["children"]].append(bid)
        insert_blocks(d, b.get("children") or [], bid)


def clear_doc(d):
    """Remove every block under the page block; returns how many top-level blocks were removed."""
    bl, cm, tm = d["blocks"], d["meta"]["children_map"], d["meta"]["text_map"]
    top = cm[bl[d["page_id"]]["children"]]

    def drop(bid):
        b = bl.get(bid)
        if b is None:
            return
        ch = b.get("children")
        if ch and ch in cm:
            for c in list(cm[ch]):
                drop(c)
            del cm[ch]
        if b.get("external_id") and b["external_id"] in tm:
            del tm[b["external_id"]]
        del bl[bid]
    removed = list(top)
    del top[0:len(top)]
    for bid in removed:
        drop(bid)
    return len(removed)


def new_doc_state(page_id):
    """An empty AppFlowy document collab (page block only)."""
    doc = pycrdt.Doc(client_id=random.getrandbits(32))
    root = doc.get("data", type=pycrdt.Map)
    with doc.transaction():
        root["document"] = pycrdt.Map({"page_id": page_id, "blocks": pycrdt.Map(),
                                       "meta": pycrdt.Map({"children_map": pycrdt.Map(), "text_map": pycrdt.Map()})})
        d = root["document"]
        d["blocks"][page_id] = pycrdt.Map({"id": page_id, "ty": "page", "parent": "", "children": page_id,
                                           "data": "{}", "external_id": page_id, "external_type": "text"})
        d["meta"]["children_map"][page_id] = pycrdt.Array()
        d["meta"]["text_map"][page_id] = pycrdt.Text()
    return doc


def page_names():
    views = folder()
    return views, {v["id"]: v["name"] for v in views}, {v["name"].casefold(): v["id"] for v in views}


# ------------------------------------------------------------------ databases

def databases(views=None):
    """[{id, name, views:[{id,name,layout}]}]; a database is named after its first view."""
    live = {v["id"] for v in (views or folder())}
    out = []
    for d in api("GET", f"/api/workspace/{W}/database")["data"]:
        vs = [v for v in d.get("views") or [] if v["view_id"] in live]
        if not vs:
            continue  # trashed or deleted: AppFlowy keeps it in the database list
        out.append({"id": d["id"], "name": vs[0]["name"] if vs else d["id"],
                    "views": [{"id": v["view_id"], "name": v["name"], "layout": LAYOUT_NAME.get(v["layout"], v["layout"])} for v in vs]})
    return out


def find_db(database):
    dbs = databases()
    key = database.strip().casefold()
    for test in (lambda d: d["id"] == database.strip() or any(v["id"] == database.strip() for v in d["views"]),
                 lambda d: d["name"].casefold() == key,
                 lambda d: any(v["name"].casefold() == key for v in d["views"]),
                 lambda d: key in d["name"].casefold()):
        hits = [d for d in dbs if test(d)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise ToolError(f"'{database}' is ambiguous: " + ", ".join(f"{d['name']} ({d['id']})" for d in hits))
    raise ToolError(f"no database '{database}'. Databases: " + ", ".join(d["name"] for d in dbs))


class Db:
    """A database collab plus its rows, decoded."""

    def __init__(self, db_id, load_rows=True):
        self.id = db_id
        self.doc, self.sv = load(db_id, DATABASE)
        self.root = self.doc.get("data", type=pycrdt.Map)["database"]
        self.fields = self.root["fields"]
        self.primary = next(k for k in self.fields.keys() if self.fields[k].get("is_primary"))
        self.row_ids = []
        for vid in self.root["views"].keys():
            for ro in self.root["views"][vid]["row_orders"]:
                if ro["id"] not in self.row_ids:
                    self.row_ids.append(ro["id"])
        self.rows = {}
        if load_rows:
            self.rows = dict(zip(self.row_ids, pmap(lambda r: load(r, ROW), self.row_ids)))

    def ty(self, fid):
        return int(self.fields[fid].get("ty") or 0)

    def options(self, fid, ty=None):
        """Select options of a field; `ty` reads the options kept for another type (retyped fields)."""
        to = self.fields[fid].get("type_option")
        to = to.get(str(self.ty(fid) if ty is None else ty)) if to is not None else None
        if to is None or "content" not in to:
            return []
        return json.loads(to["content"]).get("options", [])

    def field(self, name):
        key = name.strip().casefold()
        for k in self.fields.keys():
            if self.fields[k]["name"].casefold() == key or k == name:
                return k
        raise ToolError(f"no field '{name}'. Fields: " + ", ".join(self.fields[k]["name"] for k in self.fields.keys()))

    def schema(self):
        out = []
        for k in self.fields.keys():
            f = {"name": self.fields[k]["name"], "type": TYPE_NAME.get(self.ty(k), self.ty(k))}
            if self.ty(k) in (T_SEL, T_MULTI):
                f["options"] = [o["name"] for o in self.options(k)]
            if self.ty(k) == T_REL:
                to = self.fields[k]["type_option"].get("10")
                f["related_database_id"] = to.get("database_id") if to is not None else None
            if k == self.primary:
                f["primary"] = True
            out.append(f)
        return out

    def row_data(self, rid):
        return self.rows[rid][0].get("data", type=pycrdt.Map)["data"]

    def title(self, rid):
        c = self.row_data(rid)["cells"].get(self.primary) if "cells" in self.row_data(rid) else None
        return str(c.get("data") or "") if c is not None else ""

    def value(self, rid, fid, rel_titles):
        """Readable value of one cell."""
        data, ty = self.row_data(rid), self.ty(fid)
        if ty in (T_EDITED, T_CREATED):
            t = data.get("last_modified" if ty == T_EDITED else "created_at")
            return _iso(t, True) if t else None
        cells = data.get("cells")
        c = cells.get(fid) if cells is not None else None
        if c is None:
            return None
        c = c.to_py()
        v = c.get("data")
        if v in (None, "", []):
            return None
        # A field retyped after import keeps cells of the old type (e.g. a Date field
        # whose cells are still multi-select option ids). Decode by the cell's own
        # type, then coerce to the field's type.
        ct = int(c.get("field_type", ty))
        got = self._decode(fid, ct, v, c, rel_titles)
        if ct != ty:
            text = ", ".join(map(str, got)) if isinstance(got, list) else str(got)
            if ty == T_DATE:
                return _parse_human_date(text) or text
            if ty in (T_TEXT, T_URL, T_NUM):
                return text
        return got

    def _decode(self, fid, ty, v, c, rel_titles):
        if ty in (T_SEL, T_MULTI):
            names = {o["id"]: o["name"] for o in self.options(fid, ty)}
            got = [names.get(x, x) for x in str(v).split(",") if x]
            return got[0] if ty == T_SEL and len(got) == 1 else got
        if ty == T_CHECK:
            return str(v).lower() in ("yes", "true", "1")
        if ty == T_DATE:
            inc = bool(c.get("include_time"))
            s = _iso(v, inc)
            if c.get("is_range") and c.get("end_timestamp"):
                s += " → " + _iso(c["end_timestamp"], inc)
            return s
        if ty == T_REL:
            return [rel_titles(fid).get(x, x) for x in (v if isinstance(v, list) else [v])]
        if ty == T_CHECKLIST:
            j = json.loads(v) if isinstance(v, str) else v
            sel = set(j.get("selected_option_ids") or [])
            return [f"[{'x' if o['id'] in sel else ' '}] {o['name']}" for o in j.get("options") or []]
        if ty == 14:  # media: list of JSON file entries
            items = v if isinstance(v, list) else [v]
            out = []
            for it in items:
                try:
                    j = json.loads(it) if isinstance(it, str) else it
                    out.append(j.get("name") or j.get("url") or str(j))
                except (ValueError, AttributeError):
                    out.append(str(it))
            return out
        if ty == 15:  # person: AppFlowy user ids, not resolvable by a Member bot
            return v
        return v

    def record(self, rid, rel_titles, fields=None):
        out = {"row_id": rid}
        for k in self.fields.keys():
            name = self.fields[k]["name"]
            if fields and name not in fields and k != self.primary:
                continue
            v = self.value(rid, k, rel_titles)
            if v not in (None, [], "") or k == self.primary:  # title always present
                out[name] = v
        return out

    def rel_lookup(self):
        """field id -> {row id: title} of the related database, loaded lazily and once."""
        cache = {}

        def get(fid):
            if fid not in cache:
                to = self.fields[fid]["type_option"].get("10")
                tid = to.get("database_id") if to is not None else None
                if not tid:
                    cache[fid] = {}
                else:
                    t = self if tid == self.id else Db(tid)
                    cache[fid] = {r: t.title(r) for r in t.row_ids if r in t.rows}
            return cache[fid]
        return get

    def find_row(self, row):
        row = row.strip()
        if row in self.rows:
            return row
        key = row.casefold()
        for test in (lambda r: self.title(r).strip().casefold() == key, lambda r: key in self.title(r).casefold()):
            hits = [r for r in self.row_ids if r in self.rows and test(r)]
            if len(hits) == 1:
                return hits[0]
            if hits:
                raise ToolError(f"row '{row}' is ambiguous: " + "; ".join(f"{r} ({self.title(r)[:50]})" for r in hits))
        raise ToolError(f"no row '{row}' in this database; list titles with appflowy_query_database(fields=[])")

    def encode(self, fid, value):
        """Readable value -> cell Map for field `fid`. Adds missing select options."""
        ty = self.ty(fid)
        cell = {"field_type": float(ty)}
        if value is None or value == "" or value == []:
            cell["data"] = ""
            return cell
        if ty in (T_TEXT, T_NUM, T_URL, 11, 12):
            cell["data"] = str(value)
        elif ty == T_CHECK:
            truthy = value if isinstance(value, bool) else str(value).strip().lower() in ("yes", "true", "1", "x", "si", "sì")
            cell["data"] = "Yes" if truthy else "No"
        elif ty in (T_SEL, T_MULTI):
            names = value if isinstance(value, list) else [x.strip() for x in str(value).split(",") if x.strip()]
            if ty == T_SEL and len(names) > 1:
                raise ToolError(f"'{self.fields[fid]['name']}' is single-select, got {names}")
            opts = self.options(fid)
            ids = []
            for n in names:
                o = next((o for o in opts if o["name"].casefold() == str(n).casefold()), None)
                if o is None:  # new option, like typing a new value in the web app
                    o = {"id": uuid.uuid4().hex[:4], "name": str(n), "color": "Pearl"}
                    opts.append(o)
                    tos = self.fields[fid]["type_option"]
                    cur = tos.get(str(ty))
                    content = json.loads(cur["content"]) if cur is not None and "content" in cur else {"disable_color": False}
                    content["options"] = opts
                    tos[str(ty)] = pycrdt.Map({"content": json.dumps(content, ensure_ascii=False)})
                ids.append(o["id"])
            cell["data"] = ",".join(ids)
        elif ty == T_DATE:
            start, _, end = str(value).partition("→") if "→" in str(value) else (str(value), "", "")
            s, inc = _parse_date(start)
            cell.update(data=s, include_time=inc, is_range=bool(end.strip()), reminder_id="",
                        end_timestamp=_parse_date(end)[0] if end.strip() else "")
        elif ty == T_REL:
            to = self.fields[fid]["type_option"].get("10")
            target = self if to.get("database_id") == self.id and self.rows else Db(to["database_id"])
            items = value if isinstance(value, list) else [x.strip() for x in str(value).split(",") if x.strip()]
            cell["data"] = pycrdt.Array([target.find_row(str(x)) for x in items])
        else:
            raise ToolError(f"field '{self.fields[fid]['name']}' ({TYPE_NAME.get(ty, ty)}) is not writable here")
        return cell

    def set_cells(self, rid, values):
        doc, sv = self.rows[rid]
        data = doc.get("data", type=pycrdt.Map)["data"]
        if "cells" not in data:
            data["cells"] = pycrdt.Map()
        for name, v in values.items():
            fid = self.field(name)
            data["cells"][fid] = pycrdt.Map(self.encode(fid, v))
        # no row last_modified: pycrdt writes numbers as f64 and the Rust side expects an integer there;
        # with a float the server silently dropped the row from its row APIs (seen 2026-12-17).
        push(self.id, DATABASE, self.doc, self.sv)  # new select options, if any
        self.sv = self.doc.get_state()
        push(rid, ROW, doc, sv)


def _iso(ts, with_time):
    try:
        dt = datetime.fromtimestamp(int(float(ts)), tz=timezone.utc)
    except (TypeError, ValueError):
        return str(ts)
    return dt.strftime("%Y-%m-%dT%H:%MZ" if with_time else "%Y-%m-%d")


def _parse_human_date(s):
    """'November 7, 2026 1:39 AM' / 'November 7, 2026' / ISO -> ISO string, else None."""
    s = s.strip()
    for f, with_time in (("%B %d, %Y %I:%M %p", True), ("%B %d, %Y", False), ("%Y-%m-%d", False),
                         ("%d/%m/%Y", False), ("%Y-%m-%dT%H:%M", True)):
        try:
            return datetime.strptime(s, f).strftime("%Y-%m-%dT%H:%M" if with_time else "%Y-%m-%d")
        except ValueError:
            pass
    return None


def _parse_date(s):
    s = s.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ToolError(f"bad date '{s}', use YYYY-MM-DD or YYYY-MM-DDTHH:MM (UTC), range 'A → B'") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return str(int(dt.timestamp())), ("T" in s or " " in s.strip())


def _row_doc_id(rid):
    return str(uuid.uuid5(uuid.UUID(rid), "document_id"))



# ------------------------------------------------------------------ tools
# Shaped after Anthropic's mcp-builder guide: service-prefixed names, Field-described inputs with
# constraints, annotations, limit/offset pagination with has_more/next_offset, markdown|json
# responses, a character cap, and errors that say what to do next.

CHARACTER_LIMIT = 25_000
Fmt = Annotated[Literal["markdown", "json"], Field(description="'markdown' (default, compact, readable) or 'json' (full structured data)")]
PageRef = Annotated[str, Field(min_length=1, max_length=300, description="Page view id (UUID) or title, e.g. 'Meeting notes'. Ambiguous titles return the candidate ids.")]
DbRef = Annotated[str, Field(min_length=1, max_length=200, description="Database name (e.g. 'Projects', 'Tasks'), database id, or one of its view ids")]
MarkdownIn = Annotated[str, Field(max_length=200_000, description="Markdown: # headings, paragraphs, **bold** *italic* `code` ~~strike~~ [links](url), - / 1. lists (nest by 2-space indent), - [ ] todos, - ▸ toggles, > quotes, ``` code, ---, | tables |, ![](url) images. [[Page title]] becomes a page mention, @[Name or e-mail] a person (written as an @Name mailto link; see appflowy_list_members).")]

if REMOTE:
    import remote
mcp = MCPServer("appflowy_mcp", **(remote.auth_kwargs() if REMOTE else {}), instructions=(
    "Tools for a self-hosted AppFlowy workspace (pages = documents, databases = tables "
    "with rows). Find things with appflowy_search_pages or appflowy_list_databases first; read pages with "
    "appflowy_get_page and rows with appflowy_query_database. Page content is Markdown; [[Page title]] is a page mention."))


def tool(title, read_only=False, destructive=False, idempotent=False):
    """Register a tool with its annotations. Unexpected exceptions become a short actionable error
    (ToolError reaches the model; anything else would be hidden behind a generic message)."""
    def deco(fn):
        @functools.wraps(fn)
        def run(*a, **k):
            try:
                return fn(*a, **k)
            except ToolError:
                raise
            except Exception as e:
                raise ToolError(f"unexpected {type(e).__name__}: {e}. Retry once; if it persists the page or "
                                f"database may have a structure this server does not handle.") from e
        return mcp.tool(name=fn.__name__, title=title, annotations=ToolAnnotations(
            title=title, read_only_hint=read_only, destructive_hint=destructive,
            idempotent_hint=idempotent, open_world_hint=False))(run)
    return deco


def cap(text, hint):
    """Keep a response under CHARACTER_LIMIT, saying how to get the rest."""
    if len(text) <= CHARACTER_LIMIT:
        return text
    return text[:CHARACTER_LIMIT] + f"\n\n[truncated at {CHARACTER_LIMIT} characters: {hint}]"


def page_meta(items, total, offset):
    return {"total": total, "count": len(items), "offset": offset, "has_more": offset + len(items) < total,
            "next_offset": offset + len(items) if offset + len(items) < total else None}


def fmt_value(v):
    return ", ".join(map(str, v)) if isinstance(v, list) else str(v)


@tool("Search AppFlowy pages", read_only=True, idempotent=True)
def appflowy_search_pages(
    query: Annotated[str, Field(max_length=200, description="Text to find in titles, case-insensitive (e.g. 'ICP', 'objection'). Empty string lists every page.")],
    in_text: Annotated[bool, Field(description="Also search inside the text of every document page (slower, ~1s per 10 pages)")] = False,
    limit: Annotated[int, Field(ge=1, le=200, description="Max results")] = 50,
    offset: Annotated[int, Field(ge=0, description="Results to skip, for paging")] = 0,
    response_format: Fmt = "markdown",
) -> str:
    """Find pages, databases and database views in the workspace by title (and optionally by text).

    Returns each hit's id, title, type (document | grid | board | calendar | space) and sidebar path,
    plus total/has_more/next_offset. JSON: {"total","count","offset","has_more","next_offset","pages":[{"id","title","type","path"}]}.
    Use when: locating a page before appflowy_get_page / appflowy_append_to_page, or browsing the sidebar (query="").
    Don't use for database rows: use appflowy_query_database (its `search` scans every cell)."""
    views, names, _ = page_names()
    q = query.strip().casefold()
    hits = [v for v in views if q in v["name"].casefold()]
    if in_text and q:
        docs = [v for v in views if v["layout"] == 0 and v not in hits and not v["is_space"]]

        def has(v):
            try:
                return q in doc_to_md(load(v["id"], DOC)[0], names).casefold()
            except Exception:
                return False
        hits += [v for v, ok in zip(docs, pmap(has, docs)) if ok]
    items = [{"id": v["id"], "title": v["name"], "type": "space" if v["is_space"] else LAYOUT_NAME.get(v["layout"], v["layout"]),
              "path": v["path"]} for v in hits[offset:offset + limit]]
    meta = page_meta(items, len(hits), offset)
    if response_format == "json":
        return cap(json.dumps({**meta, "pages": items}, ensure_ascii=False), "use limit/offset")
    if not items:
        return f"No pages match '{query}'." + ("" if in_text else " Try in_text=true to search page text.")
    lines = [f"{meta['total']} match(es), showing {offset + 1}-{offset + len(items)}:"]
    lines += [f"- {i['title']} ({i['type']}, id {i['id']}) — {i['path']}" for i in items]
    if meta["has_more"]:
        lines.append(f"More: offset={meta['next_offset']}")
    return cap("\n".join(lines), "use limit/offset")


@tool("Read an AppFlowy page", read_only=True, idempotent=True)
def appflowy_get_page(
    page: PageRef,
    start_char: Annotated[int, Field(ge=0, description="Return the page from this character on, to read past a truncation")] = 0,
) -> str:
    """Read one document page as Markdown (headings, lists, todos, quotes, callouts, code, tables, toggles,
    links; page mentions as [[Title]]). Starts with an HTML comment holding the id, path and subpages.
    Use when: you need a page's content. Don't use for databases (error points to appflowy_query_database).
    Long pages are cut at 25,000 characters; call again with start_char to continue."""
    views, names, _ = page_names()
    v = resolve(page, views)
    if v["layout"] != 0:
        raise ToolError(f"'{v['name']}' is a {LAYOUT_NAME.get(v['layout'])} database view, not a document: "
                        f"use appflowy_query_database(database='{v['name']}')")
    sub = [x["name"] for x in views if x["parent"] == v["id"]]
    md = doc_to_md(load(v["id"], DOC)[0], names)
    head = f"# {v['name']}\n<!-- id: {v['id']} | path: {v['path']}" + (f" | subpages: {', '.join(sub)}" if sub else "") + " -->\n\n"
    text = (head + md)[start_char:]
    return cap(text, f"call again with start_char={start_char + CHARACTER_LIMIT}")


@tool("Create an AppFlowy page")
def appflowy_create_page(
    parent: Annotated[str, Field(min_length=1, max_length=300, description="Parent page or space: view id or title. Use appflowy_search_pages to find it.")],
    title: Annotated[str, Field(min_length=1, max_length=255, description="Title of the new page")],
    markdown: MarkdownIn = "",
) -> str:
    """Create a new document page under `parent`, with optional Markdown content.
    Returns JSON {"id","title","parent"}. Not idempotent: each call makes a new page.
    Use appflowy_append_to_page to add to an existing page instead."""
    views, _, n2i = page_names()
    p = resolve(parent, views)
    body = {"parent_view_id": p["id"], "layout": 0, "name": title}
    if markdown.strip():
        body["page_data"] = {"type": "page", "data": {}, "children": md_to_blocks(markdown, n2i)}
    r = api("POST", f"/api/workspace/{W}/page-view", body)["data"]
    return json.dumps({"id": r.get("view_id"), "title": title, "parent": p["path"]}, ensure_ascii=False)


@tool("Append to an AppFlowy page")
def appflowy_append_to_page(page: PageRef, markdown: MarkdownIn) -> str:
    """Add Markdown content at the end of an existing document page; existing content is untouched.
    Returns JSON {"id","appended_blocks"}. Not idempotent: calling twice appends twice."""
    views, _, n2i = page_names()
    v = resolve(page, views, layout=0)
    blocks = md_to_blocks(markdown, n2i)
    if not blocks:
        raise ToolError("markdown is empty: nothing to append")
    # Written as Yjs blocks, not via the server's append-block: that endpoint inserts each block after the
    # previously inserted one, which after a nested block (sub-list, table cell) is not a sibling, so the
    # rest lands at the top of the page and table rows come out reversed.
    doc, sv = load(v["id"], DOC)
    d = doc.get("data", type=pycrdt.Map)["document"]
    with doc.transaction():
        insert_blocks(d, blocks, d["page_id"])
    push(v["id"], DOC, doc, sv)
    return json.dumps({"id": v["id"], "appended_blocks": len(blocks)})


@tool("Replace an AppFlowy page's content", destructive=True, idempotent=True)
def appflowy_replace_page_content(page: PageRef, markdown: MarkdownIn) -> str:
    """Delete all content of a document page and write `markdown` instead (title and subpages stay).
    Destructive: read the page first with appflowy_get_page and keep what should survive.
    Returns JSON {"id","removed_blocks","new_blocks"}."""
    views, _, n2i = page_names()
    v = resolve(page, views, layout=0)
    blocks = md_to_blocks(markdown, n2i)
    doc, sv = load(v["id"], DOC)
    d = doc.get("data", type=pycrdt.Map)["document"]
    with doc.transaction():  # one update: no moment where the page is empty for other clients
        removed = clear_doc(d)
        insert_blocks(d, blocks, d["page_id"])  # not append-block: see appflowy_append_to_page
    push(v["id"], DOC, doc, sv)
    return json.dumps({"id": v["id"], "removed_blocks": removed, "new_blocks": len(blocks)})


@tool("Move an AppFlowy page to the trash", destructive=True, idempotent=True)
def appflowy_trash_page(page: PageRef) -> str:
    """Move a page (with its subpages) to the AppFlowy trash; it can be restored from the trash in the app.
    The only removal tool here: nothing is permanently deleted. Refuses spaces and the workspace root.
    Returns JSON {"trashed","title","path"}."""
    v = resolve(page)
    if v["is_space"] or v["id"] == W:
        raise ToolError("refusing to trash a space or the workspace root; pass a page inside it")
    api("POST", f"/api/workspace/{W}/page-view/{v['id']}/move-to-trash", {})
    return json.dumps({"trashed": v["id"], "title": v["name"], "path": v["path"]}, ensure_ascii=False)


@tool("List AppFlowy databases", read_only=True, idempotent=True)
def appflowy_list_databases(response_format: Fmt = "markdown") -> str:
    """List every database with its id, row count, views and fields (field type; options for selects;
    related database for relations). Use this before appflowy_query_database / appflowy_create_row to get
    exact field names and allowed select values.
    JSON: [{"id","name","rows","views":[{"id","name","layout"}],"fields":[{"name","type","options"?,"related_database_id"?,"primary"?}]}]"""
    dbs = databases()
    schemas = pmap(lambda d: Db(d["id"], load_rows=False), dbs)
    out = [{**d, "rows": len(s.row_ids), "fields": s.schema()} for d, s in zip(dbs, schemas)]
    if response_format == "json":
        return cap(json.dumps(out, ensure_ascii=False), "use response_format='markdown'")
    names = {d["id"]: d["name"] for d in dbs}
    lines = []
    for d in out:
        lines.append(f"## {d['name']} ({d['rows']} rows, id {d['id']})")
        lines.append("Views: " + ", ".join(f"{v['name']} [{v['layout']}]" for v in d["views"]))
        for f in d["fields"]:
            extra = (" — options: " + ", ".join(f["options"])) if f.get("options") else ""
            if f.get("related_database_id"):
                extra = f" → {names.get(f['related_database_id'], f['related_database_id'])}"
            lines.append(f"- {f['name']}: {f['type']}{' (title)' if f.get('primary') else ''}{extra}")
        lines.append("")
    return cap("\n".join(lines), "use response_format='json' and filter")


@tool("Query an AppFlowy database", read_only=True, idempotent=True)
def appflowy_query_database(
    database: DbRef,
    where: Annotated[dict[str, str | int | float | bool] | None, Field(description="All must match. Exact, case-insensitive: {'Status': 'In Progress'}; contains: {'Note': '~gdpr'}; for multi-select/relation fields the value must be one of the items; '' matches empty cells. Field names as in appflowy_list_databases.")] = None,
    search: Annotated[str, Field(max_length=200, description="Case-insensitive substring searched across all values of each row")] = "",
    fields: Annotated[list[str] | None, Field(description="Only return these fields (the title field and row_id are always returned)")] = None,
    limit: Annotated[int, Field(ge=1, le=200, description="Max rows to return")] = 50,
    offset: Annotated[int, Field(ge=0, description="Matched rows to skip, for paging")] = 0,
    response_format: Fmt = "markdown",
) -> str:
    """Read rows of a database with readable values: select option names, dates as YYYY-MM-DD (or
    YYYY-MM-DDTHH:MMZ, ranges 'A → B', UTC), checkboxes true/false, relations as titles of the related rows.
    Empty cells are omitted. Rows come in the database's own order.
    JSON: {"database","database_id","total_rows","total","count","offset","has_more","next_offset","rows":[{"row_id", <field>: value}]}.
    Use when: listing, filtering or counting rows. For one row's page body use appflowy_get_row."""
    d = find_db(database)
    db = Db(d["id"])
    rel = db.rel_lookup()
    where = {db.fields[db.field(k)]["name"]: v for k, v in (where or {}).items()}

    def match(rec):
        for k, want in where.items():
            got = rec.get(k)
            vals = got if isinstance(got, list) else ([] if got is None else [got])
            vals = [str(x).casefold() for x in vals]
            w = str(want).casefold()
            if w.startswith("~"):
                if not any(w[1:] in x for x in vals):
                    return False
            elif w not in vals and not (w in ("", "none", "null") and not vals):
                return False
        return not search or search.casefold() in json.dumps(rec, ensure_ascii=False).casefold()

    title_name = db.fields[db.primary]["name"]
    rows = []
    for rid in db.row_ids:
        if rid not in db.rows:
            continue
        rec = db.record(rid, rel)
        if match(rec):
            if fields:
                keep = {title_name, "row_id", *(db.fields[db.field(f)]["name"] for f in fields)}
                rec = {k: v for k, v in rec.items() if k in keep}
            rows.append(rec)
    page = rows[offset:offset + limit]
    meta = page_meta(page, len(rows), offset)
    if response_format == "json":
        return cap(json.dumps({"database": d["name"], "database_id": d["id"], "total_rows": len(db.row_ids),
                               **meta, "rows": page}, ensure_ascii=False), "lower limit or pass fields")
    if not page:
        return f"No rows in '{d['name']}' match (database has {len(db.row_ids)} rows)." + (
            " Check values with appflowy_list_databases." if where else "")
    lines = [f"# {d['name']}: {meta['total']} matching of {len(db.row_ids)} rows, showing {offset + 1}-{offset + len(page)}", ""]
    for r in page:
        lines.append(f"## {r.get(title_name) or '(untitled)'}")
        lines.append(f"- row_id: {r['row_id']}")
        lines += [f"- {k}: {fmt_value(v)}" for k, v in r.items() if k not in ("row_id", title_name)]
        lines.append("")
    if meta["has_more"]:
        lines.append(f"More rows: offset={meta['next_offset']}")
    return cap("\n".join(lines), "lower limit, pass fields, or use offset")


@tool("Read an AppFlowy database row", read_only=True, idempotent=True)
def appflowy_get_row(
    database: DbRef,
    row: Annotated[str, Field(min_length=1, max_length=300, description="Row id, exact title, or a unique part of the title")],
    response_format: Fmt = "markdown",
) -> str:
    """One row with every value plus its page body (the document opened when expanding the row) as Markdown.
    JSON: {"row_id", <field>: value, ..., "document": "<markdown>"}."""
    db = Db(find_db(database)["id"])
    rid = db.find_row(row)
    rec = db.record(rid, db.rel_lookup())
    _, names, _ = page_names()
    try:
        rec["document"] = doc_to_md(load(_row_doc_id(rid), DOC)[0], names)
    except ToolError:
        rec["document"] = ""  # row has no document yet
    if response_format == "json":
        return cap(json.dumps(rec, ensure_ascii=False), "use response_format='markdown'")
    title_name = db.fields[db.primary]["name"]
    lines = [f"# {rec.get(title_name) or '(untitled)'}", f"- row_id: {rid}"]
    lines += [f"- {k}: {fmt_value(v)}" for k, v in rec.items() if k not in ("row_id", title_name, "document")]
    lines += ["", "## Page body", rec["document"].strip() or "(empty)"]
    return cap("\n".join(lines), "page body truncated")


Values = Annotated[dict[str, str | int | float | bool | list[str] | None], Field(description=(
    "{field name: readable value}. text/number/url: string or number; date: 'YYYY-MM-DD', 'YYYY-MM-DDTHH:MM' (UTC) "
    "or range 'A → B'; select: option name (a new name becomes a new option); multi-select: list of names; "
    "checkbox: true/false; relation: list of row titles (or ids) of the related database. "
    "Example: {'Task': 'Fix login', 'Status': 'Todo', 'Area': ['Enrichment'], 'Due': '2026-12-24'}"))]


@tool("Create an AppFlowy database row")
def appflowy_create_row(
    database: DbRef,
    values: Values,
    document: Annotated[str, Field(max_length=200_000, description="Optional Markdown page body for the row")] = "",
) -> str:
    """Add a row to a database, setting cells from readable values (see appflowy_list_databases for field
    names and options). Not idempotent: each call adds a row. Returns JSON {"row_id","database"}."""
    d = find_db(database)
    db = Db(d["id"])  # all rows: relations may point at them
    for name in values:
        db.field(name)  # fail before creating anything if a field name is wrong
    rid = api("POST", f"/api/workspace/{W}/database/{d['id']}/row", {"cells": {}, "document": document or None})["data"]
    if values:
        if rid not in db.rows:
            db.rows[rid] = load(rid, ROW)
        db.set_cells(rid, values)
    return json.dumps({"row_id": rid, "database": d["name"]}, ensure_ascii=False)


@tool("Update an AppFlowy database row", destructive=True, idempotent=True)
def appflowy_update_row(
    database: DbRef,
    row: Annotated[str, Field(min_length=1, max_length=300, description="Row id, exact title, or a unique part of the title")],
    values: Values,
) -> str:
    """Overwrite the given cells of one row (other cells untouched). "" or null clears a cell.
    Returns JSON {"row_id","updated":[field names]}."""
    db = Db(find_db(database)["id"])
    rid = db.find_row(row)
    db.set_cells(rid, values)
    return json.dumps({"row_id": rid, "updated": list(values)}, ensure_ascii=False)


@tool("Rename an AppFlowy page", idempotent=True)
def appflowy_rename_page(
    page: PageRef,
    new_title: Annotated[str, Field(min_length=1, max_length=255, description="New title")],
) -> str:
    """Rename a page, database view or space in the sidebar. Returns JSON {"id","old_title","new_title"}."""
    v = resolve(page)
    api("POST", f"/api/workspace/{W}/page-view/{v['id']}/update-name", {"name": new_title})
    return json.dumps({"id": v["id"], "old_title": v["name"], "new_title": new_title}, ensure_ascii=False)


@tool("Move an AppFlowy page", idempotent=True)
def appflowy_move_page(
    page: PageRef,
    new_parent: Annotated[str, Field(min_length=1, max_length=300, description="Destination parent page or space: view id or title")],
    after: Annotated[str, Field(max_length=300, description="Optional sibling (id or title) under new_parent to place the page after; empty = first position")] = "",
) -> str:
    """Move a page (with its subpages) under another parent, optionally right after a given sibling.
    Refuses spaces and moving a page into itself or its own subpages. Returns JSON {"id","new_path"}."""
    views = folder()
    v, parent = resolve(page, views), resolve(new_parent, views)
    if v["is_space"]:
        raise ToolError("spaces cannot be moved")
    anc, by_id = parent, {x["id"]: x for x in views}
    while anc:
        if anc["id"] == v["id"]:
            raise ToolError("cannot move a page into itself or one of its subpages")
        anc = by_id.get(anc["parent"])
    prev = None
    if after.strip():
        sib = resolve(after, [x for x in views if x["parent"] == parent["id"]])
        prev = sib["id"]
    api("POST", f"/api/workspace/{W}/page-view/{v['id']}/move", {"new_parent_view_id": parent["id"], "prev_view_id": prev})
    return json.dumps({"id": v["id"], "new_path": f"{parent['path']} / {v['name']}"}, ensure_ascii=False)


@tool("Edit an AppFlowy row's page body", destructive=True)
def appflowy_edit_row_document(
    database: DbRef,
    row: Annotated[str, Field(min_length=1, max_length=300, description="Row id, exact title, or a unique part of the title")],
    markdown: MarkdownIn,
    mode: Annotated[Literal["append", "replace"], Field(description="'append' adds at the end (default); 'replace' deletes the current body first")] = "append",
) -> str:
    """Write the page body of a database row (the document shown when a row is expanded), creating it if
    the row has none. Destructive with mode='replace': read it first with appflowy_get_row.
    Returns JSON {"row_id","mode","removed_blocks","new_blocks"}."""
    db = Db(find_db(database)["id"])
    rid = db.find_row(row)
    doc_id = _row_doc_id(rid)
    blocks = md_to_blocks(markdown, page_names()[2])
    try:
        doc, sv = load(doc_id, DOC)
        fresh = "document" not in doc.get("data", type=pycrdt.Map)
    except ToolError:
        fresh = True
    if fresh:  # no row document yet: create it, then flag the row as having one
        doc, sv = new_doc_state(doc_id), b"\x00"
    d = doc.get("data", type=pycrdt.Map)["document"]
    with doc.transaction():
        removed = clear_doc(d) if mode == "replace" and not fresh else 0
        insert_blocks(d, blocks, d["page_id"])
    if fresh:
        api("POST", f"/api/workspace/v1/{W}/collab/{doc_id}/web-update",
            {"doc_state": list(doc.get_update()), "collab_type": DOC}, {"client-version": "web", "device-id": DEVICE})
    else:
        push(doc_id, DOC, doc, sv)
    rdoc, rsv = db.rows[rid]
    meta = rdoc.get("data", type=pycrdt.Map)["meta"]
    key = str(uuid.uuid5(uuid.UUID(rid), "is_document_empty"))
    if meta.get(key) is not False and blocks:
        meta[key] = False
        push(rid, ROW, rdoc, rsv)
    return json.dumps({"row_id": rid, "mode": mode, "removed_blocks": removed, "new_blocks": len(blocks)})


FIELD_TYPES = {"text": T_TEXT, "number": T_NUM, "date": T_DATE, "select": T_SEL, "multi_select": T_MULTI,
               "checkbox": T_CHECK, "url": T_URL, "checklist": T_CHECKLIST, "relation": T_REL}
OPTION_COLORS = ["Purple", "Pink", "LightPink", "Orange", "Yellow", "Lime", "Green", "Aqua", "Blue"]


def _options_content(names, existing=()):
    opts = list(existing)
    have = {o["name"].casefold() for o in opts}
    for n in names:
        if n.strip() and n.strip().casefold() not in have:
            opts.append({"id": uuid.uuid4().hex[:4], "name": n.strip(), "color": OPTION_COLORS[len(opts) % len(OPTION_COLORS)]})
            have.add(n.strip().casefold())
    return json.dumps({"options": opts, "disable_color": False}, ensure_ascii=False)


@tool("Add a field to an AppFlowy database")
def appflowy_add_field(
    database: DbRef,
    name: Annotated[str, Field(min_length=1, max_length=100, description="New field (column) name; must not exist yet")],
    type: Annotated[Literal["text", "number", "date", "select", "multi_select", "checkbox", "url", "checklist", "relation"], Field(description="Field type")],
    options: Annotated[list[str] | None, Field(description="Option names for select / multi_select, e.g. ['P0','P1','P2']")] = None,
    related_database: Annotated[str, Field(max_length=200, description="For type='relation': the database the field links to (name or id)")] = "",
) -> str:
    """Add a field to a database (shown in every view). No field deletion exists here.
    Not idempotent: refuses an existing name. Returns JSON {"field_id","name","type"}."""
    d = find_db(database)
    fid = _add_field(d["id"], name, type, options, related_database)
    return json.dumps({"field_id": fid, "name": name.strip(), "type": type}, ensure_ascii=False)


def _add_field(db_id, name, type, options=None, related_database=""):
    db = Db(db_id, load_rows=False)
    if any(db.fields[k]["name"].casefold() == name.strip().casefold() for k in db.fields.keys()):
        raise ToolError(f"field '{name}' already exists; use appflowy_update_field to change it")
    if type not in FIELD_TYPES:
        raise ToolError(f"unknown field type '{type}'; one of {', '.join(FIELD_TYPES)}")
    ty = FIELD_TYPES[type]
    to = None
    if ty in (T_SEL, T_MULTI):
        to = {"content": _options_content(options or [])}
    elif ty == T_REL:
        if not related_database.strip():
            raise ToolError("type='relation' needs related_database")
        to = {"database_id": find_db(related_database)["id"], "is_two_way": False, "source_limit": 0, "target_limit": 0}
    elif options:
        raise ToolError("options are only for select / multi_select fields")
    return api("POST", f"/api/workspace/{W}/database/{db_id}/fields",
               {"name": name.strip(), "field_type": ty, "type_option_data": to})["data"]


@tool("Update an AppFlowy database field", idempotent=True)
def appflowy_update_field(
    database: DbRef,
    field: Annotated[str, Field(min_length=1, max_length=100, description="Current field name (or id)")],
    new_name: Annotated[str, Field(max_length=100, description="Rename the field to this; empty = keep")] = "",
    add_options: Annotated[list[str] | None, Field(description="Option names to add to a select / multi_select field (existing names are skipped)")] = None,
) -> str:
    """Rename a field and/or add options to a select field. Existing cells keep their values.
    No deleting or retyping. Returns JSON {"field_id","name","options"?}."""
    db = Db(find_db(database)["id"], load_rows=False)
    fid = db.field(field)
    f, ty = db.fields[fid], db.ty(fid)
    if new_name.strip():
        if any(db.fields[k]["name"].casefold() == new_name.strip().casefold() for k in db.fields.keys() if k != fid):
            raise ToolError(f"another field is already named '{new_name}'")
        f["name"] = new_name.strip()
    if add_options:
        if ty not in (T_SEL, T_MULTI):
            raise ToolError(f"'{f['name']}' is {TYPE_NAME.get(ty, ty)}; options only exist on select / multi_select")
        f["type_option"][str(ty)] = pycrdt.Map({"content": _options_content(add_options, db.options(fid))})
    if not (new_name.strip() or add_options):
        raise ToolError("nothing to change: pass new_name and/or add_options")
    push(db.id, DATABASE, db.doc, db.sv)
    out = {"field_id": fid, "name": f["name"]}
    if ty in (T_SEL, T_MULTI):
        out["options"] = [o["name"] for o in db.options(fid)]
    return json.dumps(out, ensure_ascii=False)


# ------------------------------------------------------------------ trash, copies, icons

@tool("List the AppFlowy trash", read_only=True, idempotent=True)
def appflowy_list_trash(response_format: Fmt = "markdown") -> str:
    """List pages in the workspace trash (restorable with appflowy_restore_page).
    Returns rows of id, title, original parent id."""
    items = [{"id": v["view_id"], "title": v["name"], "parent": v.get("parent_view_id")}
             for v in api("GET", f"/api/workspace/{W}/trash")["data"]["views"]]
    if response_format == "json":
        return json.dumps({"count": len(items), "items": items}, ensure_ascii=False)
    if not items:
        return "The trash is empty."
    return f"# Trash: {len(items)} page(s)\n" + "\n".join(f"- {i['title']} (id {i['id']})" for i in items)


@tool("Restore an AppFlowy page from the trash", idempotent=True)
def appflowy_restore_page(
    page: Annotated[str, Field(min_length=1, max_length=300, description="Trashed page: id or exact title (see appflowy_list_trash)")],
) -> str:
    """Put a trashed page back where it was. Returns JSON {"restored","title"}."""
    items = api("GET", f"/api/workspace/{W}/trash")["data"]["views"]
    hits = [i for i in items if i["view_id"] == page.strip()] or [i for i in items if i["name"].casefold() == page.strip().casefold()]
    if not hits:
        raise ToolError(f"'{page}' is not in the trash. Trash: " + (", ".join(i["name"] for i in items) or "empty"))
    if len(hits) > 1:
        raise ToolError(f"'{page}' is ambiguous in the trash; pass one id: " + ", ".join(i["view_id"] for i in hits))
    api("POST", f"/api/workspace/{W}/page-view/{hits[0]['view_id']}/restore-from-trash", {})
    return json.dumps({"restored": hits[0]["view_id"], "title": hits[0]["name"]}, ensure_ascii=False)


@tool("Duplicate an AppFlowy page")
def appflowy_duplicate_page(
    page: PageRef,
    suffix: Annotated[str, Field(max_length=50, description="Appended to the copy's title")] = " (copy)",
) -> str:
    """Copy a page (with its subpages) next to the original. Not idempotent: each call makes a copy.
    Returns JSON {"id","title"} of the copy (id null if it could not be identified)."""
    views = folder()
    v = resolve(page, views)
    before = {x["id"] for x in views}
    api("POST", f"/api/workspace/{W}/page-view/{v['id']}/duplicate", {"suffix": suffix})
    new = [x for x in folder() if x["id"] not in before and x["parent"] == v["parent"]]
    return json.dumps({"id": new[0]["id"] if len(new) == 1 else None, "title": v["name"] + suffix}, ensure_ascii=False)


@tool("Set an AppFlowy page's icon", idempotent=True)
def appflowy_set_page_icon(
    page: PageRef,
    emoji: Annotated[str, Field(max_length=16, description="One emoji, e.g. '📌'; empty removes the icon")],
) -> str:
    """Set or remove the emoji icon shown next to a page title. Returns JSON {"id","icon"}."""
    v = resolve(page)
    if emoji.strip():
        api("POST", f"/api/workspace/{W}/page-view/{v['id']}/update-icon", {"icon": {"ty": 0, "value": emoji.strip()}})
    else:
        api("POST", f"/api/workspace/{W}/page-view/{v['id']}/remove-icon", {})
    return json.dumps({"id": v["id"], "icon": emoji.strip() or None}, ensure_ascii=False)


# ------------------------------------------------------------------ databases: create, rows, views

FieldSpec = Annotated[list[dict] | None, Field(description=(
    "Fields to add, in order: [{'name':'Stato','type':'select','options':['Aperto','Chiuso']}, "
    "{'name':'Scadenza','type':'date'}, {'name':'Azienda','type':'relation','related_database':'Companies'}]. "
    "Types: text, number, date, select, multi_select, checkbox, url, checklist, relation."))]


def _drop_rows(db, rids):
    """Take rows out of every view, as AppFlowy clients do when a row is deleted
    (the row collab itself is left orphaned on the server)."""
    gone = set(rids)
    for vid in db.root["views"].keys():
        ro = db.root["views"][vid]["row_orders"]
        for i in reversed(range(len(ro))):
            if ro[i]["id"] in gone:
                del ro[i]


@tool("Create an AppFlowy database")
def appflowy_create_database(
    parent: Annotated[str, Field(min_length=1, max_length=300, description="Parent page or space: view id or title")],
    title: Annotated[str, Field(min_length=1, max_length=255, description="Database title")],
    fields: FieldSpec = None,
    primary_field: Annotated[str, Field(max_length=100, description="Name of the title column")] = "Name",
) -> str:
    """Create a new grid database page under `parent` with the given fields and no rows.
    (AppFlowy's default 'Type'/'Done' fields and blank rows are removed unless you ask for those names.)
    Not idempotent. Returns JSON {"database_id","view_id","fields"}."""
    p = resolve(parent)
    names = [str(f.get("name", "")).strip() for f in fields or []]
    if any(not n for n in names) or len({n.casefold() for n in names}) != len(names):
        raise ToolError("every field needs a unique non-empty 'name'")
    vid = api("POST", f"/api/workspace/{W}/page-view", {"parent_view_id": p["id"], "layout": 1, "name": title})["data"]["view_id"]
    for _ in range(10):
        try:
            d = find_db(vid); break
        except ToolError:
            time.sleep(1)
    else:
        raise ToolError(f"grid {vid} created but its database did not appear; check it in AppFlowy")
    db = Db(d["id"], load_rows=False)
    keep = {n.casefold() for n in names}
    db.fields[db.primary]["name"] = primary_field.strip() or "Name"
    for fid in [k for k in db.fields.keys() if k != db.primary and db.fields[k]["name"].casefold() not in keep]:
        del db.fields[fid]  # the defaults of a database created a second ago, not user data
        for v in db.root["views"].keys():
            fo = db.root["views"][v]["field_orders"]
            for i in reversed(range(len(fo))):
                if fo[i]["id"] == fid:
                    del fo[i]
    _drop_rows(db, db.row_ids)
    push(db.id, DATABASE, db.doc, db.sv)
    have = {db.fields[k]["name"].casefold() for k in db.fields.keys()}
    for f in fields or []:
        if f["name"].strip().casefold() not in have:
            _add_field(db.id, f["name"], f.get("type", "text"), f.get("options"), f.get("related_database", ""))
    return json.dumps({"database_id": db.id, "view_id": vid, "fields": [primary_field] + names}, ensure_ascii=False)


@tool("Delete an AppFlowy database row", destructive=True, idempotent=True)
def appflowy_delete_row(
    database: DbRef,
    row: Annotated[str, Field(min_length=1, max_length=300, description="Row id, exact title, or a unique part of the title")],
) -> str:
    """Remove a row from a database (from every view), as deleting it in the app does. There is no
    trash for rows: read it first with appflowy_get_row if it may be needed again.
    Returns JSON {"deleted","title"}."""
    db = Db(find_db(database)["id"])
    rid = db.find_row(row)
    title = db.title(rid)
    _drop_rows(db, [rid])
    push(db.id, DATABASE, db.doc, db.sv)
    return json.dumps({"deleted": rid, "title": title}, ensure_ascii=False)


VIEW_LAYOUT = {"grid": (1, 0), "board": (2, 1), "calendar": (3, 2)}  # name -> (REST layout, collab layout)


def _view_filter(db, fid, value):
    ty = db.ty(fid)
    s = "" if value is None else str(value)
    if ty in (T_SEL, T_MULTI):
        if s == "":
            cond, content = 4, ""
        else:
            o = next((o for o in db.options(fid) if o["name"].casefold() == s.casefold()), None)
            if not o:
                raise ToolError(f"'{s}' is not an option of {db.fields[fid]['name']}: " + ", ".join(x["name"] for x in db.options(fid)))
            cond, content = (2 if ty == T_MULTI else 0), o["id"]
    elif ty in (T_TEXT, T_URL):
        cond, content = (6, "") if s == "" else (2, s[1:]) if s.startswith("~") else (0, s)
    elif ty == T_CHECK:
        cond, content = (0 if s.lower() in ("true", "1", "yes", "sì", "si") else 1), ""
    else:
        raise ToolError(f"view filters here support text, url, select, multi-select and checkbox fields, not {TYPE_NAME.get(ty, ty)}")
    return pycrdt.Map({"id": _bid(), "field_id": fid, "filter_type": 2.0, "ty": float(ty),
                       "condition": float(cond), "content": content})


@tool("Create or configure an AppFlowy database view", destructive=True, idempotent=True)
def appflowy_set_database_view(
    database: DbRef,
    view: Annotated[str, Field(min_length=1, max_length=100, description="View name; created if the database has no view with this name")],
    layout: Annotated[Literal["grid", "board", "calendar"], Field(description="Layout of a new view (an existing view keeps its own). For a timeline use a calendar, e.g. named 'Timeline'")] = "grid",
    filter: Annotated[dict[str, str | bool | None] | None, Field(description="Show only rows where every condition holds: {field: value}; select = option name, text '~x' = contains, '' = empty, checkbox true/false. Replaces the view's filters; {} clears them")] = None,
    sort: Annotated[list[str] | None, Field(description="Sort fields in order, '-' prefix = descending, e.g. ['-Priorità','Nome']. Replaces the view's sorts; [] clears them")] = None,
    group_by: Annotated[str, Field(max_length=100, description="Board: the select field whose options become columns")] = "",
    date_field: Annotated[str, Field(max_length=100, description="Calendar: the date field rows are placed by")] = "",
) -> str:
    """Add a view (grid, board or calendar) to a database, or change an existing view's filter, sort,
    board grouping or calendar date field. Settings left out stay as they are.
    Destructive: passing filter/sort replaces the view's current ones. Returns JSON {"view_id","view","created"}."""
    d = find_db(database)
    db = Db(d["id"], load_rows=False)
    target = next((v for v in d["views"] if v["name"].casefold() == view.strip().casefold()), None)
    # check every field before creating anything
    checks = [db.field(f) for f in (filter or {})] + [db.field(s.lstrip("-")) for s in sort or []]
    gfid = db.field(group_by) if group_by.strip() else None
    dfid = db.field(date_field) if date_field.strip() else None
    if gfid and db.ty(gfid) not in (T_SEL, T_MULTI, T_CHECK):
        raise ToolError("group_by needs a select, multi-select or checkbox field")
    if dfid and db.ty(dfid) not in (T_DATE, T_EDITED, T_CREATED):
        raise ToolError("date_field needs a date field")
    created = target is None
    if created:
        container = d["views"][0]["id"]  # database views live under the database's first view
        r = api("POST", f"/api/workspace/{W}/page-view/{container}/database-view",
                {"parent_view_id": container, "database_id": d["id"], "layout": VIEW_LAYOUT[layout][0],
                 "name": view.strip(), "embedded": False})
        vid = (r.get("data") or {}).get("view_id")
        for _ in range(10):
            db = Db(d["id"], load_rows=False)
            if vid in db.root["views"].keys() if vid else False:
                break
            if not vid:
                vid = next((v["id"] for v in find_db(d["id"])["views"] if v["name"] == view.strip()), None)
            time.sleep(1)
        else:
            raise ToolError(f"view '{view}' created but not found in the database yet; retry the settings later")
    else:
        vid = target["id"]
    v = db.root["views"][vid]
    want = VIEW_LAYOUT[layout][1] if created else None
    if want is not None and int(v["layout"]) != want:  # collab layout must be folder layout - 1
        v["layout"] = float(want)
    if filter is not None:
        kids = [_view_filter(db, db.field(f), val) for f, val in filter.items()]
        v["filters"] = pycrdt.Array([pycrdt.Map({"id": _bid(), "filter_type": 0.0, "children": pycrdt.Array(kids)})] if kids else [])
    if sort is not None:
        v["sorts"] = pycrdt.Array([pycrdt.Map({"id": _bid(), "field_id": db.field(s.lstrip("-")),
                                               "condition": 1.0 if s.startswith("-") else 0.0}) for s in sort])
    if gfid:
        # columns must be plain JSON objects inside the Y.Array: with Y.Maps the web board shows no columns
        cols = [{"id": gfid, "visible": True}] + [{"id": o["id"], "visible": True} for o in db.options(gfid)]
        v["groups"] = pycrdt.Array([pycrdt.Map({"id": "g:" + _bid(), "field_id": gfid, "ty": float(db.ty(gfid)), "content": "",
                                                "collapsed_group_ids": pycrdt.Array(), "groups": pycrdt.Array(cols)})])
    if dfid:
        v["layout_settings"]["2"] = pycrdt.Map({"field_id": dfid, "show_weekends": True, "show_week_numbers": True})
    push(db.id, DATABASE, db.doc, db.sv)
    return json.dumps({"view_id": vid, "view": view.strip(), "created": created}, ensure_ascii=False)


# ------------------------------------------------------------------ what changed

def _since(s):
    s = s.strip().lower()
    if m := re.fullmatch(r"(\d+)\s*([dh])", s):
        sec = int(m.group(1)) * (86400 if m.group(2) == "d" else 3600)
        return datetime.fromtimestamp(time.time() - sec, timezone.utc)
    try:
        dt = datetime.fromisoformat(s.upper() if "t" in s else s)
    except ValueError:
        raise ToolError(f"since: use '7d', '24h' or an ISO date like 2026-12-10, not '{s}'") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@tool("What changed in AppFlowy", read_only=True, idempotent=True)
def appflowy_recent_changes(
    since: Annotated[str, Field(max_length=40, description="'7d', '24h' or an ISO date/time (UTC)")] = "7d",
    database: Annotated[str, Field(max_length=200, description="Limit row changes to this database; empty = all")] = "",
    limit: Annotated[int, Field(ge=1, le=200, description="Max rows listed per database")] = 30,
    response_format: Fmt = "markdown",
) -> str:
    """'What changed this week': rows created or edited since `since` (per database, with titles), and pages
    whose sidebar entry changed (created, renamed, moved, icon) since then. AppFlowy exposes no edit time
    for page *content*, so edits inside a document page are not listed."""
    t0 = _since(since)
    views = folder()
    pages = sorted((v for v in views if v.get("edited") and datetime.fromisoformat(v["edited"].replace("Z", "+00:00")) >= t0),
                   key=lambda v: v["edited"], reverse=True)
    dbs = [find_db(database)] if database.strip() else databases(views)

    def rows(d):
        after = t0.strftime("%Y-%m-%dT%H:%M:%SZ")
        upd = api("GET", f"/api/workspace/{W}/database/{d['id']}/row/updated?after={after}")["data"]
        if not upd:
            return d, []
        db = Db(d["id"], load_rows=False)
        live = set(db.row_ids)  # deleted rows still report updates
        upd = sorted((u for u in upd if u["row_id"] in live), key=lambda u: u["updated_at"], reverse=True)
        db.rows = dict(zip([u["row_id"] for u in upd[:limit]], pmap(lambda r: load(r, ROW), [u["row_id"] for u in upd[:limit]])))
        return d, [{"row_id": u["row_id"], "title": db.title(u["row_id"]), "updated_at": u["updated_at"][:16]} for u in upd[:limit]] + (
            [{"more": len(upd) - limit}] if len(upd) > limit else [])

    changed = [(d, r) for d, r in pmap(rows, dbs) if r]
    if response_format == "json":
        return cap(json.dumps({"since": t0.isoformat(), "pages": [{"id": p["id"], "path": p["path"], "edited": p["edited"]} for p in pages],
                               "rows": {d["name"]: r for d, r in changed}}, ensure_ascii=False), "pass a later since or a database")
    out = [f"# Changes since {t0:%Y-%m-%d %H:%M} UTC", "", f"## Pages ({len(pages)}, sidebar changes)"]
    out += [f"- {p['path']} ({p['edited'][:16]})" for p in pages] or ["- none"]
    for d, r in changed:
        out += ["", f"## {d['name']}"]
        out += [f"- {x['title'] or '(untitled)'} ({x['updated_at']})" if "row_id" in x else f"- … {x['more']} more" for x in r]
    if not changed:
        out += ["", "No database rows changed."]
    return cap("\n".join(out), "pass a later since or a database")


# ------------------------------------------------------------------ files

@tool("Upload a file to an AppFlowy page")
def appflowy_upload_file(
    page: PageRef,
    path: Annotated[str, Field(min_length=1, max_length=1000, description="Absolute path of a local file")],
    as_image: Annotated[bool | None, Field(description="Insert as an image block; default: yes for image files, else a file block")] = None,
) -> str:
    """Upload a local file to the workspace storage and append it at the end of a document page,
    as an image block or a file (attachment) block. Not idempotent. Returns JSON {"url","block"}.
    The URL needs the workspace login to open (it is not public)."""
    v = resolve(page, layout=0)
    fp = os.path.expanduser(path)
    if not os.path.isfile(fp):
        raise ToolError(f"no file at {fp}")
    size = os.path.getsize(fp)
    if size > 50 * 1024 * 1024:
        raise ToolError(f"{size // 1024 // 1024} MB is over the 50 MB limit of this tool")
    mime = mimetypes.guess_type(fp)[0] or "application/octet-stream"
    with open(fp, "rb") as f:
        data = f.read()
    fid = api("PUT", f"/api/file_storage/{W}/v1/blob/{v['id']}", data, {"Content-Type": mime})["data"]["file_id"]
    url = f"{BASE}/api/file_storage/{W}/v1/blob/{v['id']}/{fid}"
    image = mime.startswith("image/") if as_image is None else as_image
    block = ({"type": "image", "data": {"url": url, "image_type": 1, "align": "center"}, "children": []} if image else
             {"type": "file", "data": {"name": os.path.basename(fp), "url": url, "url_type": 2,
                                       "uploaded_at": int(time.time() * 1000)}, "children": []})
    api("POST", f"/api/workspace/{W}/page-view/{v['id']}/append-block", {"blocks": [block]})
    return json.dumps({"url": url, "block": block["type"]})


# ------------------------------------------------------------------ people, backlinks, favorites

@tool("List AppFlowy workspace members", read_only=True, idempotent=True)
def appflowy_list_members(response_format: Fmt = "markdown") -> str:
    """List workspace members (name, e-mail, role, id). Mention one in Markdown as @[Name] or @[e-mail]."""
    ids = {p["email"]: p["uuid"] for p in api("GET", f"/api/workspace/{W}/mentionable-person")["data"]["persons"]}
    roles = {1: "owner", 2: "member", 3: "guest"}
    ms = [{"name": m["name"], "email": m["email"], "role": roles.get(m["role"], m["role"]), "id": ids.get(m["email"])}
          for m in api("GET", f"/api/workspace/{W}/member")["data"]]
    if response_format == "json":
        return json.dumps({"count": len(ms), "members": ms}, ensure_ascii=False)
    return f"# Members ({len(ms)})\n" + "\n".join(f"- {m['name']} <{m['email']}> ({m['role']})" for m in ms)


_mentions_cache = {}  # doc id -> (fetched at, set of page ids it mentions or links)


def _mentions(v):
    hit = _mentions_cache.get(v["id"])
    if hit and time.time() - hit[0] < 120:
        return hit[1]
    found = set()
    try:
        doc, _ = load(v["id"], DOC)
        tm = doc.get("data", type=pycrdt.Map)["document"]["meta"]["text_map"]
        for k in tm.keys():
            for _, a in tm[k].diff():
                m = (a or {}).get("mention")
                m = json.loads(m) if isinstance(m, str) else m
                if m and m.get("page_id") and m.get("type") != "person":
                    found.add(m["page_id"])
                href = (a or {}).get("href") or ""
                found.update(re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", href))
    except ToolError:
        pass  # a page whose document cannot be read just has no outgoing links
    _mentions_cache[v["id"]] = (time.time(), found)
    return found


@tool("Find AppFlowy backlinks", read_only=True, idempotent=True)
def appflowy_get_backlinks(page: PageRef, response_format: Fmt = "markdown") -> str:
    """List the document pages that mention ([[Title]]) or link to a page. Scans every document page
    (cached 2 min), so the first call takes a few seconds."""
    views = folder()
    target = resolve(page, views)
    docs = [v for v in views if v["layout"] == 0 and v["id"] != target["id"]]
    hits = [v for v, m in zip(docs, pmap(_mentions, docs)) if target["id"] in m]
    if response_format == "json":
        return json.dumps({"page": target["id"], "count": len(hits), "backlinks": [{"id": v["id"], "path": v["path"]} for v in hits]}, ensure_ascii=False)
    return f"# Backlinks to {target['path']}: {len(hits)}\n" + "\n".join(f"- {v['path']} (id {v['id']})" for v in hits)


@tool("List AppFlowy favorites", read_only=True, idempotent=True)
def appflowy_list_favorites(response_format: Fmt = "markdown") -> str:
    """List the pages this account marked as favorites, in sidebar order."""
    fav = [{"id": x["view_id"], "title": x["name"]} for x in api("GET", f"/api/workspace/{W}/favorite")["data"]["views"]]
    if response_format == "json":
        return json.dumps({"count": len(fav), "favorites": fav}, ensure_ascii=False)
    return f"# Favorites ({len(fav)})\n" + ("\n".join(f"- {f['title']} (id {f['id']})" for f in fav) or "none")


@tool("Add or remove an AppFlowy favorite", idempotent=True)
def appflowy_set_favorite(
    page: PageRef,
    favorite: Annotated[bool, Field(description="true adds the page to favorites, false removes it")] = True,
    after: Annotated[str, Field(max_length=300, description="Optional favorite (id or title) to place this one after; empty = keep the default position")] = "",
) -> str:
    """Add a page to this account's favorites (optionally at a position) or remove it.
    Favorites are per user. Returns JSON {"id","favorite"}."""
    v = resolve(page)
    api("POST", f"/api/workspace/{W}/page-view/{v['id']}/favorite", {"is_favorite": favorite, "is_pinned": False})
    if favorite and after.strip():
        favs = [{"id": x["view_id"], "name": x["name"], "path": x["name"], "is_space": False, "parent": None}
                for x in api("GET", f"/api/workspace/{W}/favorite")["data"]["views"]]
        prev = resolve(after, favs)
        api("POST", f"/api/workspace/{W}/page-view/{v['id']}/reorder-favorite", {"prev_view_id": prev["id"]})
    return json.dumps({"id": v["id"], "favorite": favorite})


if __name__ == "__main__":
    if REMOTE:
        remote.serve(mcp)
    else:
        mcp.run("stdio")
