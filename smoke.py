"""Smoke test against a live AppFlowy server (config from the environment, see README).
Reads whatever the workspace holds; writes only inside a scratch page "_MCP test" that it creates in the
first space, and deletes it (and its subpages) permanently at the end. --read-only stops after the reads."""
import os, json, sys, time
import server as s

J = lambda x: json.loads(x)


def purge(root):
    """Trash and permanently delete our scratch tree, children first (deleting a parent from the trash
    leaves its children behind as orphans that still show up in the database list)."""
    vs = s.folder()
    kids = [v["id"] for v in vs if v["parent"] == root]
    for k in kids:
        purge(k)
    s.api("POST", f"/api/workspace/{s.W}/page-view/{root}/move-to-trash", {})
    s.api("DELETE", f"/api/workspace/{s.W}/trash/{root}")


def show(label, x, n=600):
    print(f"== {label}: {(x if isinstance(x, str) else json.dumps(x, ensure_ascii=False))[:n]}\n")


for old in [v for v in s.folder() if v["name"] == "_MCP test"]:
    purge(old["id"])  # leftovers of a failed run

# reads (workspace-agnostic: whatever the workspace holds)
show("databases (markdown)", s.appflowy_list_databases(), 800)
dbs = J(s.appflowy_list_databases(response_format="json"))
assert all("_MCP" not in d["name"] for d in dbs), "trashed scratch dbs listed"
if dbs:
    q = J(s.appflowy_query_database(dbs[0]["id"], limit=5, response_format="json"))
    print(f"{dbs[0]['name']}: {q['total']} rows, page {q['count']}, has_more {q['has_more']}")
    try:
        s.appflowy_get_page(dbs[0]["views"][0]["id"])
    except s.ToolError as e:
        print("database as page rejected:", str(e)[:80])
if "--read-only" in sys.argv:
    sys.exit()

# writes: only inside a scratch page, trashed at the end
space = next(v for v in s.folder() if v["is_space"])
p = J(s.appflowy_create_page(space["id"], "_MCP test"))
pid = p["id"]
s.appflowy_create_page(pid, "_MCP target")  # what the [[mention]] below points to
s.appflowy_replace_page_content(pid, """## Titolo prova
Testo con **grassetto**, *corsivo*, `code`, [link](https://example.com) e menzione [[_MCP target]].
- punto uno
  - sotto punto
- [ ] da fare
- [x] fatto
1. primo
2. secondo
> citazione
```python
print("ciao")
```
---
| A | B |
|---|---|
| 1 | 2 |
""")
md = s.appflowy_get_page(pid); show("read back", md, 1200)
for needle in ["## Titolo prova", "**grassetto**", "*corsivo*", "`code`", "[link](https://example.com)",
               "[[_MCP target]]", "  - sotto punto", "- [ ] da fare", "- [x] fatto", "2. secondo",
               "> citazione", 'print("ciao")', "| 1 | 2 |"]:
    assert needle in md, f"missing {needle!r}"
s.appflowy_append_to_page(pid, "Riga aggiunta APPEND-OK")
time.sleep(1)
assert "APPEND-OK" in s.appflowy_get_page(pid); print("append visible: OK")
show("replace", s.appflowy_replace_page_content(pid, "# Nuovo\nSolo REPLACE-OK"))
time.sleep(1)
md = s.appflowy_get_page(pid)
assert "REPLACE-OK" in md and "grassetto" not in md and "APPEND-OK" not in md
assert any(r["id"] == pid for r in J(s.appflowy_search_pages("REPLACE-OK", in_text=True, response_format="json"))["pages"])
print("replace + search in_text: OK")

# scratch database under the scratch page
g = s.api("POST", f"/api/workspace/{s.W}/page-view", {"parent_view_id": pid, "layout": 1, "name": "_MCP test db"})["data"]
time.sleep(1)
dbid = s.find_db(g["view_id"])["id"]
for name, ty, to in [("Stato", 3, None), ("Tags", 4, None), ("Quando", 2, None), ("Fatto", 5, None),
                     ("Collegato", 10, {"database_id": dbid, "is_two_way": False, "source_limit": 0, "target_limit": 0})]:
    s.api("POST", f"/api/workspace/{s.W}/database/{dbid}/fields", {"name": name, "field_type": ty, "type_option_data": to})
prim = next(f["name"] for f in s.Db(dbid, load_rows=False).schema() if f.get("primary"))
s.appflowy_create_row(dbid, {prim: "Riga A", "Stato": "Aperto", "Tags": ["x", "y"], "Quando": "2026-12-24", "Fatto": True},
                      document="Corpo della riga **A**")
s.appflowy_create_row(dbid, {prim: "Riga B", "Collegato": ["Riga A"], "Quando": "2026-12-01T09:30 → 2026-12-02T10:00"})
try:
    s.appflowy_create_row(dbid, {"Nonexistent": 1}); raise AssertionError("bad field accepted")
except s.ToolError as e:
    print("bad field rejected before write:", str(e)[:80])
time.sleep(1)
q = J(s.appflowy_query_database(dbid, response_format="json"))
assert q["total_rows"] == 5, q  # 3 default empty rows + 2
rows = {r[prim]: r for r in q["rows"] if r[prim]}
a, b = rows["Riga A"], rows["Riga B"]
assert a["Stato"] == "Aperto" and a["Tags"] == ["x", "y"] and a["Quando"] == "2026-12-24" and a["Fatto"] is True
assert b["Collegato"] == ["Riga A"] and b["Quando"] == "2026-12-01T09:30Z → 2026-12-02T10:00Z"
ga = J(s.appflowy_get_row(dbid, "Riga A", response_format="json"))
assert "Corpo della riga **A**" in ga["document"]
print("create_row + get_row: OK")
s.appflowy_update_row(dbid, "Riga A", {"Stato": "Chiuso", "Fatto": False, "Tags": "y"})
time.sleep(1)
a = J(s.appflowy_query_database(dbid, where={"Stato": "chiuso"}, response_format="json"))
assert a["total"] == 1 and a["rows"][0]["Tags"] == ["y"] and a["rows"][0]["Fatto"] is False, a
assert J(s.appflowy_query_database(dbid, where={"Tags": "~x"}, response_format="json"))["total"] == 0
print("update visible: OK")

# row documents: create on a row without one, then replace
s.appflowy_edit_row_document(dbid, "Riga B", "Nota B con **grassetto**\n- punto")
assert "Nota B con **grassetto**" in J(s.appflowy_get_row(dbid, "Riga B", response_format="json"))["document"]
s.appflowy_edit_row_document(dbid, "Riga A", "Solo nuovo corpo ROWDOC-OK", mode="replace")
docA = J(s.appflowy_get_row(dbid, "Riga A", response_format="json"))["document"]
assert "ROWDOC-OK" in docA and "Corpo della riga" not in docA, docA
s.appflowy_edit_row_document(dbid, "Riga A", "aggiunta ROWDOC-APPEND")
assert "ROWDOC-APPEND" in J(s.appflowy_get_row(dbid, "Riga A", response_format="json"))["document"]
print("row documents: OK")

# fields
show("add_field", s.appflowy_add_field(dbid, "Priorità test", "select", options=["P0", "P1"]))
s.appflowy_add_field(dbid, "Rel test", "relation", related_database=dbid)
try:
    s.appflowy_add_field(dbid, "Priorità test", "text"); raise AssertionError("duplicate field accepted")
except s.ToolError as e:
    print("duplicate field rejected:", str(e)[:60])
show("update_field", s.appflowy_update_field(dbid, "Priorità test", new_name="Priorità", add_options=["P2", "P0"]))
s.appflowy_update_row(dbid, "Riga B", {"Priorità": "P2", "Rel test": ["Riga A"]})
time.sleep(1)
f = next(f for d in [J(s.appflowy_list_databases(response_format="json"))] for x in d if x["id"] == dbid for f in x["fields"] if f["name"] == "Priorità")
assert f["options"] == ["P0", "P1", "P2"] and f["type"] == "select", f
rb = J(s.appflowy_get_row(dbid, "Riga B", response_format="json"))
assert rb["Priorità"] == "P2" and rb["Rel test"] == ["Riga A"], rb
print("fields: OK")

# callouts, toggles, colours round-trip
rich = """> [!warning] Attento <font color="red">rosso</font> e <mark>evidenziato</mark>
<details><summary>## Sezione</summary>
- dentro
  - nested
</details>
<details><summary>Semplice</summary>
testo nel toggle
</details>"""
r = J(s.appflowy_create_page(pid, "_MCP child A", rich)); cid = r["id"]
md = s.appflowy_get_page(cid); show("rich read back", md, 900)
for needle in ['> [!warning] Attento <font color="red">rosso</font> e <mark>evidenziato</mark>',
               "<details><summary>## Sezione</summary>", "- dentro", "  - nested", "<details><summary>Semplice</summary>",
               "testo nel toggle", "</details>"]:
    assert needle in md, f"missing {needle!r}"
print("callout/toggle/colour: OK")

# rename + move (inside the scratch page only)
bid = J(s.appflowy_create_page(pid, "_MCP child B"))["id"]
s.appflowy_rename_page(bid, "_MCP child B renamed")
s.appflowy_move_page(bid, cid)
time.sleep(1)
v = {x["id"]: x for x in s.folder()}
assert v[bid]["name"] == "_MCP child B renamed" and v[bid]["parent"] == cid, v[bid]
s.appflowy_move_page(bid, pid, after=cid)
time.sleep(1)
kids = [x["id"] for x in s.folder() if x["parent"] == pid]
assert kids.index(bid) == kids.index(cid) + 1, kids
try:
    s.appflowy_move_page(pid, cid); raise AssertionError("cycle accepted")
except s.ToolError as e:
    print("cycle rejected:", e)
print("rename + move: OK")

# The server's own row API decodes rows with the Rust collab library (like desktop clients). It
# silently drops rows it cannot decode (a float row timestamp did that), so wait until it sees ours.
ids = ",".join(r["row_id"] for r in J(s.appflowy_query_database(dbid, response_format="json"))["rows"] if r[prim])
for _ in range(12):
    det = {d["cells"].get(prim): d for d in s.api("GET", f"/api/workspace/{s.W}/database/{dbid}/row/detail?ids={ids}&with_doc=true")["data"]}
    if {"Riga A", "Riga B"} <= set(det) and det["Riga B"]["has_doc"]:
        break
    time.sleep(10)
assert {"Riga A", "Riga B"} <= set(det) and det["Riga B"]["has_doc"], det
print("server-side decode of written rows: OK")

# ---- batch 2: trash/restore, duplicate, icon, create db, delete row, views, changes, upload
cA = next(v["id"] for v in s.folder() if v["parent"] == pid and v["name"] == "_MCP child A")
s.appflowy_set_page_icon(cA, "📌")
assert next(v for v in s.folder() if v["id"] == cA)["icon"] == "📌"
s.appflowy_set_page_icon(cA, "")
dup = J(s.appflowy_duplicate_page(cA, " DUP"))
assert dup["id"] and any(v["id"] == dup["id"] for v in s.folder()), dup
s.appflowy_trash_page(dup["id"])
assert any(i["id"] == dup["id"] for i in J(s.appflowy_list_trash(response_format="json"))["items"])
s.appflowy_restore_page(dup["id"])
time.sleep(1)
assert any(v["id"] == dup["id"] and v["parent"] == pid for v in s.folder()), "restore"
print("icon + duplicate + trash/restore: OK")

nd = J(s.appflowy_create_database(pid, "_MCP db2", fields=[
    {"name": "Fase", "type": "select", "options": ["Lead", "Won"]}, {"name": "Scadenza", "type": "date"},
    {"name": "Fatto", "type": "checkbox"}], primary_field="Titolo"))
info = next(x for x in J(s.appflowy_list_databases(response_format="json")) if x["id"] == nd["database_id"])
assert sorted(f["name"] for f in info["fields"]) == ["Fase", "Fatto", "Scadenza", "Titolo"] and next(f for f in info["fields"] if f.get("primary"))["name"] == "Titolo", info["fields"]
assert info["rows"] == 0, info
for i, (fase, dt) in enumerate([("Lead", "2026-12-20"), ("Won", "2026-12-21"), ("Lead", "")]):
    s.appflowy_create_row(nd["database_id"], {"Titolo": f"R{i}", "Fase": fase, **({"Scadenza": dt} if dt else {})})
s.appflowy_delete_row(nd["database_id"], "R2")
q = J(s.appflowy_query_database(nd["database_id"], response_format="json"))
assert sorted(r["Titolo"] for r in q["rows"]) == ["R0", "R1"], q
print("create_database + delete_row: OK")

b = J(s.appflowy_set_database_view(nd["database_id"], "Board fase", layout="board", group_by="Fase"))
c = J(s.appflowy_set_database_view(nd["database_id"], "Timeline", layout="calendar", date_field="Scadenza"))
g2 = J(s.appflowy_set_database_view(nd["database_id"], "Solo lead", filter={"Fase": "Lead"}, sort=["-Titolo"]))
assert b["created"] and c["created"] and g2["created"]
again = J(s.appflowy_set_database_view(nd["database_id"], "Solo lead", sort=["Titolo"]))
assert not again["created"] and again["view_id"] == g2["view_id"]
time.sleep(1)
vdb = s.Db(nd["database_id"], load_rows=False)
vs = vdb.root["views"]
assert int(vs[b["view_id"]]["layout"]) == 1 and len(vs[b["view_id"]]["groups"]) == 1
assert int(vs[c["view_id"]]["layout"]) == 2 and vs[c["view_id"]]["layout_settings"]["2"]["field_id"] == vdb.field("Scadenza")
fl = vs[g2["view_id"]]["filters"]
assert len(fl) == 1 and fl[0]["children"][0]["content"] == next(o["id"] for o in vdb.options(vdb.field("Fase")) if o["name"] == "Lead")
assert [x["condition"] for x in vs[g2["view_id"]]["sorts"]] == [0.0]
cols = vs[b["view_id"]]["groups"][0]["groups"]
assert all(isinstance(x, dict) for x in cols) and len(cols) == 3, [type(x) for x in cols]  # plain JSON, not Y.Map
iid = vdb.root["metas"]["iid"]
assert iid in vs.keys(), "inline view gone"
assert len(s.api("GET", f"/api/workspace/{s.W}/database/{nd['database_id']}/row")["data"]) == 2
for vid_, lay in [(b["view_id"], 1), (c["view_id"], 2), (g2["view_id"], 0)]:
    assert int(vs[vid_]["layout"]) == lay
names = {v["name"]: v["layout"] for v in s.find_db(nd["database_id"])["views"]}
assert names.get("Board fase") == "board" and names.get("Timeline") == "calendar" and names.get("Solo lead") == "grid", names
print("database views: OK")

ch = J(s.appflowy_recent_changes("1d", database=nd["database_id"], response_format="json"))
assert sorted(r["title"] for r in ch["rows"]["_MCP db2"]) == ["R0", "R1"], ch
assert any(p["id"] == pid for p in ch["pages"]), "scratch page missing from recent pages"
print("recent changes: OK")

import base64, tempfile
png = os.path.join(tempfile.mkdtemp(), "pixel.png")
open(png, "wb").write(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
txt = os.path.join(os.path.dirname(png), "nota.txt"); open(txt, "w").write("ciao")
up = J(s.appflowy_upload_file(cA, png)); up2 = J(s.appflowy_upload_file(cA, txt))
assert up["block"] == "image" and up2["block"] == "file"
md = s.appflowy_get_page(cA)
assert f"![]({up['url']})" in md and f"[📎 nota.txt]({up2['url']})" in md, md[-400:]
req = s.urllib.request.Request(up["url"], headers={"Authorization": "Bearer " + s._token(), "User-Agent": s.UA})
assert s.urllib.request.urlopen(req, timeout=30).read()[:4] == b"\x89PNG"
print("upload image + file: OK")

mem = J(s.appflowy_list_members(response_format="json"))["members"]
assert mem and all(m["id"] for m in mem), mem
who = mem[0]
pm = J(s.appflowy_create_page(pid, "_MCP backlink src", f"Vedi [[_MCP child A]] e chiedi a @[{who['email']}]"))["id"]
md = s.appflowy_get_page(pm)
assert f"@[{who['name']}]" in md and "[[_MCP child A]]" in md, md[-300:]
bl = J(s.appflowy_get_backlinks(cA, response_format="json"))
assert [x["id"] for x in bl["backlinks"]] == [pm], bl
print("members + person mention + backlinks: OK")

s.appflowy_set_favorite(cA, True); s.appflowy_set_favorite(pm, True, after=cA)
fav = [f["id"] for f in J(s.appflowy_list_favorites(response_format="json"))["favorites"]]
assert cA in fav and pm in fav and fav.index(pm) == fav.index(cA) + 1, fav
s.appflowy_set_favorite(cA, False); s.appflowy_set_favorite(pm, False)
fav = [f["id"] for f in J(s.appflowy_list_favorites(response_format="json"))["favorites"]]
assert cA not in fav and pm not in fav
print("favorites: OK")



s.appflowy_trash_page(pid)
assert not any(v["id"] == pid for v in s.folder()); print("trashed: OK")
s.appflowy_restore_page(pid)
purge(pid)
assert not any(x["view_id"] == pid for x in s.api("GET", f"/api/workspace/{s.W}/trash")["data"]["views"])
left = [v["name"] for d in s.api("GET", f"/api/workspace/{s.W}/database")["data"] for v in d["views"] if "MCP" in v["name"]]
assert not left, left
print("deleted from trash, no orphans: OK")
print("ALL OK")
