# appflowy-mcp

An [MCP](https://modelcontextprotocol.io) server for self-hosted [AppFlowy](https://appflowy.com)
(AppFlowy-Cloud). It lets Claude, or any MCP client, read and write AppFlowy pages and databases:
documents as Markdown, database rows with readable values, views, files, favorites and more.

Two ways to run it, same tools:
- **Local (stdio)**: one AppFlowy account from an env file. For one person, in Claude Code / Claude Desktop.
- **Remote (Streamable HTTP + OAuth 2.1)**: one deployment for a whole team. Each person signs in with
  their own AppFlowy account, so the tools see and change exactly what that person can.

Tested against AppFlowy-Cloud (open-source) `c5bcfd33` and AppFlowy-Web `84a53592` (2025-10). AppFlowy has no
public, stable API for most of this: the server reads and writes the same Yjs collabs the web app does,
so a very different AppFlowy version may need changes.

## Tools

All tools start with `appflowy_`. They carry MCP annotations (readOnlyHint, destructiveHint, idempotentHint;
openWorldHint is false because they only touch this workspace). Their inputs have descriptions, limits and examples.
List tools take `limit`/`offset` and return `total`, `has_more` and `next_offset`, and they answer in
`response_format` `markdown` (the default, compact) or `json`. Responses are capped at 25,000 characters
and say how to get the rest. Errors are short and say what to do next.

| Tool | Read-only | What it does |
|---|---|---|
| `appflowy_search_pages(query, in_text, limit, offset, response_format)` | yes | Finds pages, databases and views by title, or by text with `in_text`. Returns the id, type and sidebar path of each. |
| `appflowy_get_page(page, start_char)` | yes | Returns a document page as Markdown. `page` is a view id or a title. |
| `appflowy_list_databases(response_format)` | yes | Lists every database with its views and fields: types, select options and relation targets. |
| `appflowy_query_database(database, where, search, fields, limit, offset, response_format)` | yes | Returns rows with readable values: option names, ISO dates, relation titles. In `where`, `{"Status": "Done"}` is an exact match and `{"Note": "~invoice"}` is a contains match. |
| `appflowy_get_row(database, row, response_format)` | yes | Returns one row plus its page body as Markdown. |
| `appflowy_create_page(parent, title, markdown)` | no | Creates a new document page. |
| `appflowy_append_to_page(page, markdown)` | no | Adds Markdown at the end of a page. |
| `appflowy_replace_page_content(page, markdown)` | no, destructive | Replaces the whole body of a page. The title stays. |
| `appflowy_trash_page(page)` | no, destructive | Moves a page to the trash (restorable). This is the only removal tool, and it refuses spaces. |
| `appflowy_create_row(database, values, document)` | no | Adds a row from readable values, for example `{"Status": "Todo", "Tags": ["Backend"], "Due": "2026-12-24"}`. |
| `appflowy_update_row(database, row, values)` | no, destructive | Changes cells. `""` or `null` clears a cell. |
| `appflowy_rename_page(page, new_title)` | no | Renames a page, view or space. |
| `appflowy_move_page(page, new_parent, after)` | no | Moves a page under another parent, optionally after a given sibling. It refuses spaces and moves that would create a cycle. |
| `appflowy_edit_row_document(database, row, markdown, mode)` | no, destructive | Appends to or replaces a row's page body, and creates the body if the row has none. |
| `appflowy_add_field(database, name, type, options, related_database)` | no | Adds a field: text, number, date, select, multi_select, checkbox, url, checklist or relation. |
| `appflowy_update_field(database, field, new_name, add_options)` | no | Renames a field and/or adds select options. Fields cannot be deleted or retyped. |
| `appflowy_list_trash()` | yes | Lists the pages in the trash. |
| `appflowy_restore_page(page)` | no | Restores a trashed page to where it was. |
| `appflowy_duplicate_page(page, suffix)` | no | Copies a page and its subpages next to the original. |
| `appflowy_set_page_icon(page, emoji)` | no | Sets the page's emoji icon. An empty emoji removes it. |
| `appflowy_create_database(parent, title, fields, primary_field)` | no | Creates a new grid with the given fields and no rows. AppFlowy's default Type/Done fields and blank rows are removed. |
| `appflowy_delete_row(database, row)` | no, destructive | Removes a row from every view, as the app does. Rows have no trash. |
| `appflowy_set_database_view(database, view, layout, filter, sort, group_by, date_field)` | no, destructive | Adds a grid, board or calendar view, or changes an existing view's filter, sort, board grouping or calendar date. For a timeline, use a calendar view named "Timeline". |
| `appflowy_recent_changes(since, database)` | yes | Lists rows created or edited since a given time, and pages whose sidebar entry changed. |
| `appflowy_upload_file(page, path, as_image)` | no | Uploads a local file and appends it to the page as an image or file block. |
| `appflowy_list_members()` | yes | Lists workspace members: name, e-mail, role, id. |
| `appflowy_get_backlinks(page)` | yes | Lists document pages that mention or link to a page. Results are cached for 2 minutes. |
| `appflowy_list_favorites()` | yes | Lists this account's favorites. |
| `appflowy_set_favorite(page, favorite, after)` | no | Adds a page to favorites, optionally at a position, or removes it. |

Markdown support covers headings, paragraphs, **bold** / *italic* / `code` / ~~strike~~ / links,
`- ` and `1. ` lists (nested by indentation), `- [ ]` todos, `>` quotes, code fences,
`---` dividers, pipe tables and `![](url)` images. `[[Page title]]` is a page mention in both directions.
Extensions, read and written the same way:
- Callout: `> [!note] text` (note, tip, info, warning, important, caution, success, or any emoji: `> [!📌] text`).
- Toggle: `<details><summary>Title</summary>` ... `</details>`. A summary that starts with `## ` makes a toggle heading. `- ▸ item` also works for writing.
- Colours: `<font color="red">text</font>` (gray, brown, orange, yellow, green, blue, purple, pink, red, or `#RRGGBB`) and `<mark>highlight</mark>`.
- An embedded database reads as `[database: name]`.

Writable cell types are text, number, URL, date, single select, multi select, checkbox and relation.
A select value that has no option yet becomes a new option, the same as typing it in the app.

## Local setup (stdio)

Needs [uv](https://docs.astral.sh/uv/) and Python 3.12+.

1. Put the config in `~/.config/appflowy-mcp/env` (`chmod 600`), or set the same names in the environment
   (another file: `APPFLOWY_ENV_FILE=/path`):
   ```
   APPFLOWY_URL=https://appflowy.example.com
   APPFLOWY_WORKSPACE_ID=<workspace uuid, from the web app URL /app/<id>/...>
   APPFLOWY_EMAIL=bot@example.com
   APPFLOWY_PASSWORD=...
   ```
   A dedicated account with the Member role is a good idea: the tools can do what that account can.
2. Register it, e.g. in Claude Code for one project:
   ```
   claude mcp add -s local appflowy -- uv --directory /path/to/appflowy-mcp run server.py
   ```
   Claude Desktop: `{"command": "uv", "args": ["--directory", "/path/to/appflowy-mcp", "run", "server.py"]}`.

## Remote mode (team deployment, per-user OAuth)

`APPFLOWY_MCP_TRANSPORT=http` makes `server.py` serve Streamable HTTP at `/mcp` (code in `remote.py`):

- OAuth 2.1 with the MCP SDK's built-in authorization server: metadata at
  `/.well-known/oauth-authorization-server` and `/.well-known/oauth-protected-resource/mcp`, dynamic client
  registration (`/register`), PKCE S256 (`/authorize`, `/token`), revocation (`/revoke`). A redirect_uri must
  match one the client registered.
- `/authorize` shows a sign-in page (`/mcp/login`, title from `MCP_LOGIN_TITLE`). The password goes once to
  AppFlowy's GoTrue (`grant_type=password`) and is never stored or logged. The account must be a workspace member.
- The server keeps that user's GoTrue session (access + refresh token, refreshed before expiry). Clients get
  opaque tokens of this server (access 1 h, refresh 30 days, rotated on use), stored only as SHA-256 hashes.
  Everything is in one Fernet-encrypted file (`MCP_STORE`, chmod 600) keyed by `MCP_STORE_KEY`.
  Revoking a token ends that sign-in.
- Sign-in is rate-limited: 8 failures per 15 minutes per client IP (`CF-Connecting-IP` if present) and per e-mail.
  The HTTP access log is off, since OAuth query strings carry codes.

Environment:

| Variable | |
|---|---|
| `APPFLOWY_MCP_TRANSPORT` | `http` |
| `APPFLOWY_URL`, `APPFLOWY_WORKSPACE_ID` | the AppFlowy server and workspace |
| `MCP_PUBLIC_URL` | public base URL (the OAuth issuer), e.g. `https://appflowy.example.com` |
| `MCP_STORE_KEY` | `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `MCP_STORE` | default `/data/store.enc` |
| `MCP_LOGIN_TITLE` | default `AppFlowy MCP` |
| `MCP_PORT` | default `8000` |

### Docker Compose, next to AppFlowy-Cloud

Add a service to the AppFlowy-Cloud compose project (e.g. in `docker-compose.override.yml`):

```yaml
services:
  appflowy_mcp:
    build: ./appflowy-mcp          # this repository
    restart: unless-stopped
    environment:
      APPFLOWY_URL: https://appflowy.example.com
      APPFLOWY_WORKSPACE_ID: <workspace uuid>
      MCP_PUBLIC_URL: https://appflowy.example.com
    env_file: [mcp.env]            # MCP_STORE_KEY=..., chmod 600
    volumes: [mcp_data:/data]
volumes:
  mcp_data:
```

and these locations to the `server` block of AppFlowy's nginx config, before `location /`:

```nginx
location /mcp {
    proxy_pass http://appflowy_mcp:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_buffering off;
    proxy_read_timeout 300s;
}
location ~ ^/(authorize|token|register|revoke)$ {
    proxy_pass http://appflowy_mcp:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
location ~ ^/\.well-known/oauth-(authorization-server|protected-resource) {
    proxy_pass http://appflowy_mcp:8000;
    proxy_set_header Host $host;
}
```

Then `docker compose up -d --build appflowy_mcp` and reload nginx. Serve it over HTTPS only.

**Optional web-compat helper.** Recent AppFlowy-Web builds call
`GET /api/workspace/{w}/collab/{id}/collab-exists` before opening a row's page body. The open-source
server has no such route; its `/row-document-collab-exists` takes a *row* id. If the web gets "missing" for a
body that exists (for example by rewriting the call to that route), it recreates the body empty and the text is
lost. The remote mode also serves this route: it fetches the collab with the caller's own token and answers
`false` only on an explicit not-found (other errors give 503, so the web retries). Route it from nginx if your
web build calls it (the `location` must come before AppFlowy's own `/api` location):

```nginx
location ~ ^/api/workspace/([^/]+)/collab/([^/]+)/collab-exists$ {
    proxy_pass http://appflowy_mcp:8000;
    proxy_set_header Host $host;
}
```

### Connecting

- Claude.ai: Settings > Connectors > Add custom connector, URL `https://appflowy.example.com/mcp`, then Connect
  and sign in.
- Claude Code: `claude mcp add --transport http appflowy https://appflowy.example.com/mcp`, then `/mcp` in a
  session (or `claude mcp login appflowy`).

## How it talks to AppFlowy

- Auth: `POST /gotrue/token?grant_type=password` gives an access token (7 days). It refreshes automatically, and logs in again on a 401.
  Every request sends `User-Agent: curl/8.7.1`, because some proxies (e.g. Cloudflare) 403 Python's default UA.
- Reads: `GET /api/workspace/v1/{W}/collab/{id}?collab_type=N` returns the raw Yjs state, which is decoded with pycrdt
  (0 document, 1 database, 4 database row). Rows come from the database's view row orders.
  A row's document id is `uuid5(row_id, "document_id")`.
- Page writes use server endpoints, so the server builds the blocks itself: `POST page-view` with
  `page_data` (create) and `POST page-view/{id}/append-block` (append). Markdown is converted to their
  block JSON (`{type, data: {delta}, children}`). Tables use the `simple_table` format that the imported pages use.
- New rows: `POST /database/{db}/row` (the server adds the row to every view and creates the row document
  from Markdown). Cell values and page clearing are Yjs updates sent to `/collab/{id}/web-update` with
  `client-version: web` and `device-id` headers. That is the same call the web app makes.
- Yjs client ids are 32-bit. pycrdt's default 53-bit ids broke the JS web clients, which then dropped our inserts.

## Tests

- `smoke.py`: end to end against a live server, with the local config. It reads whatever the workspace holds,
  then writes only inside a scratch page `_MCP test` it creates in the first space, checks every tool, and
  deletes the scratch tree permanently at the end. `uv run python smoke.py` (`--read-only` for the reads).
- `remote_test.py`: the OAuth flow and per-user identity against a remote deployment, with two accounts
  (forged token 401, registration, PKCE, wrong password, code exchange, tools, favorites per user, refresh
  rotation, revocation). See its docstring for the variables.
- Evaluations: to check how well a model uses the tools on your data, write question/answer pairs about pages
  and rows in your own workspace (answers that are stable and checkable by string match) and run them with
  your MCP client of choice. None ship here, because they depend on workspace data.

## Limitations

- No version history or comments: the open-source AppFlowy-Cloud server has no API for page history, and
  its comments exist only on published pages.
- People: `@[Name]` or `@[e-mail]` is written as an `@Name` link to `mailto:`, not as a real person mention.
  AppFlowy-Web (tested build) offers no people in its @-menu and renders API-made person mentions as "@deleted"
  (the server returns `uuid` where the web expects `person_id`). Real person mentions are read as `@[Name]`.
- No real delete: `trash_page` moves to the trash; `delete_row` is the one hard delete (rows have no trash).
  No membership or permission changes, on purpose.
- Rollup, person, checklist and media cells are read-only. Created and last-edited times come from the row.
- A field retyped in AppFlowy can keep cells of its old type; they are decoded by their own type and converted.
- Never write a row's `last_modified`: pycrdt stores numbers as f64, and the server then silently drops the
  row from its row APIs. (This server never does.)
- Board columns, `field_orders` and `row_orders` items must be plain JSON objects, not Y.Map, or the web app
  ignores them; the database's inline view (`metas.iid`) must never be deleted.
- `recent_changes` cannot see edits inside documents (AppFlowy exposes no content edit time); it sees row edits
  and sidebar changes. `/recent` is only filled by the web app.
- Uploaded files live at `/api/file_storage/{W}/v1/blob/{page}/{file_id}` and need a login to open.
- Deleting a page from the trash leaves its child views as orphans in `/database`; `list_databases` hides them.
- View filters support text, url, select, multi-select and checkbox fields, joined with AND.
- Dates are UTC.

## License

MIT, see `LICENSE`. This project only talks to AppFlowy over HTTP; AppFlowy itself is AGPL-3.0 and is not
included or modified here.
