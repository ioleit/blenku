# Blenku

Your life as a quest log. Blenku is a personal task tracker that looks and works like the
quest log of a video game: **Story** quests for the big arcs (find a job), **Side quests** for
everything else (repair the sink). Every quest has a journal of updates, and each update names
your next move (call, wait, buy, go to, write, do it, note). The latest move is the quest's
icon in the log, so you see at a glance what each quest needs next.

Claude can work with your quest log through Blenku's MCP connector: start quests, log updates,
tick off objectives.

Small on purpose: Python, Starlette, SQLite, server-rendered HTML with plain forms. No
JavaScript build.

## Run it locally

Needs [uv](https://docs.astral.sh/uv/).

```sh
./run.sh              # http://127.0.0.1:8765, data in ./data/blenku.db
./run.sh test         # all tests, including phone and desktop browser tests
./run.sh test-fast    # without the browser tests
```

Without sign-in settings Blenku runs in **local mode**: no login, one built-in user. Only
expose that on a network you trust (`BLENKU_HOST=0.0.0.0 ./run.sh`).

## Concepts

| Thing | Meaning |
|---|---|
| Quest | a top-level task, kind `story` or `side`. At most one quest is **tracked** (highlighted in the log) |
| Objective | a subtask of a quest. "Objective done" closes the next open one; with none left, it completes the quest |
| Requires / unlocks | a quest can require other tasks first; until they're done it is **locked** (padlock, sorted last, can't be completed). Completing a quest shows what it unlocked |
| Update | a journal entry: text plus a next move. Quests unlocked in the last 24 hours get a yellow diamond |
| Level | 1 + completed quests ÷ 3. Cosmetic |
| Time block | a named stretch of time with the tasks picked for it (older feature, under `/now` and `/time-blocks`) |
| Event | append-only log of changes; journals and time-block reports are computed from it |

Cycles (including indirect ones through objectives) are refused.

## Users, sign-in and the connector

- **Users**: all data belongs to a user. `db.connect(path, user=...)` makes a connection
  that acts for one user, and every function in `store` reads and changes only that user's
  rows; another user's task is reported as not existing.
- **Sign-in** (`auth.py`): [WorkOS AuthKit](https://workos.com/docs/authkit) (hosted sign-in
  page with Google, Microsoft, GitHub, Apple or email) or plain Google with your own OAuth
  client. Authorization code flow with PKCE, signed session cookie, same-origin check on
  form posts. Users are keyed by `<provider>:<account id>`.
- **MCP connector** (`mcp_server.py`): Streamable HTTP at `/mcp`. Read tools (list quests, get
  quest, search tasks) are separate from create and change tools, and every tool has a title
  and read-only / destructive hints.
- **OAuth server** (`oauth.py`): the connector's authorization server, on the endpoints of the
  [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
  (`/.well-known/oauth-*`, `/register`, `/authorize`, `/token`, `/revoke`): dynamic client
  registration, PKCE S256, a consent page after sign-in, rotating refresh tokens, revocation.
  Codes and tokens are stored as hashes. Loopback redirect URIs match on any port, for
  command-line clients. Access tokens also work on the JSON API.
- **Pages**: `/signin`, `/account` (connected apps, sign-out, delete account), `/docs`,
  `/privacy`, `/terms`.

Connect Claude: add a custom connector with the URL `https://<your host>/mcp`. In Claude Code:
`claude mcp add --transport http blenku https://<your host>/mcp`.

## Configuration

| Variable | Meaning |
|---|---|
| `BLENKU_WORKOS_CLIENT_ID`, `BLENKU_WORKOS_API_KEY` | WorkOS AuthKit; turns sign-in on. Register `<public url>/auth/callback` as a redirect URI at WorkOS |
| `BLENKU_GOOGLE_CLIENT_ID`, `BLENKU_GOOGLE_CLIENT_SECRET` | instead of WorkOS: your own Google OAuth client, same redirect URI |
| `BLENKU_SECRET_KEY` | signs session cookies, 32+ characters; required with sign-in. Changing it signs everyone out |
| `BLENKU_PUBLIC_URL` | the https URL of the deployment; issuer and resource URL of the connector. Required with sign-in |
| `BLENKU_OPERATOR`, `BLENKU_CONTACT` | who runs the deployment and a contact email, shown on the legal pages |
| `BLENKU_DB` | SQLite file (default `./data/blenku.db`; `/data/blenku.db` in the image) |
| `BLENKU_HOST`, `BLENKU_PORT` or `PORT` | where to listen (default `127.0.0.1:8765`) |
| `BLENKU_TZ` | time zone for showing times and reading form input (default `Europe/Berlin`) |

## Deploy

The `Dockerfile` builds a single-process image that keeps its SQLite database on a volume
mounted at `/data`. Run one instance (SQLite), set the variables above, and use
`/api/health` as the health check. The app trusts `X-Forwarded-*` headers from the proxy in
front of it. Back up the database with `sqlite3 blenku.db ".backup out.db"` (safe while
running, WAL mode).

## Layout

| Path | What |
|---|---|
| `blenku/store.py` | all domain rules; every interface goes through it |
| `blenku/db.py` | connection and migrations (append-only list, `PRAGMA user_version`) |
| `blenku/quests.py` | the quest view: log sections, icons, journal, completion stats (reads only) |
| `blenku/quest_pages.py`, `templates/quest*.html`, `static/quest.css` | quest pages (`/`, `/quests/...`) |
| `blenku/web.py`, `templates/`, `static/style.css` | task and time-block pages (`/now`, `/tasks`, `/time-blocks`) |
| `blenku/auth.py`, `blenku/pages.py` | sign-in, sessions, account and legal pages |
| `blenku/oauth.py`, `blenku/mcp_server.py` | connector: OAuth server and MCP tools |
| `blenku/api.py` | JSON API |
| `blenku/app.py` | app factory, configuration from the environment |

Extending: a new field goes into `extra` right away, or gets a migration in `db.py`; a new
rule goes into `store.py` with a test; a new page is a route plus a template.

## JSON API

For agents and scripts, with a session cookie or an access token from the connector flow
(`Authorization: Bearer`). Times are UTC (`2026-11-21T09:00:00Z`); input accepts any ISO 8601
offset. Errors: `{"error": "..."}` with 400, 401 or 404.

```
GET    /api/tasks?status=todo,doing&state=blocked&ready=1&q=text
POST   /api/tasks                 {title, notes?, status?, parent_id?, extra?, arc?}
POST   /api/tasks/bulk            {text, parent_id?, block_id?}      indented outline
GET    /api/tasks/{id}            includes history and time_blocks
PATCH  /api/tasks/{id}            {title?, notes?, status?, parent_id?, extra?, arc?, tracked?}
DELETE /api/tasks/{id}
GET    /api/tasks/{id}/updates    newest first
POST   /api/tasks/{id}/updates    {text, move?}   move: call|wait|buy|go|write|do|note
POST   /api/edges                 {src, dst, kind: "blocks"|"parent"}
DELETE /api/edges                 {src, dst, kind}
GET    /api/time-blocks?state=current
POST   /api/time-blocks           {title?, starts_at?, ends_at | minutes, task_ids?}
GET    /api/time-blocks/{id}      includes tasks and closed_during
PATCH  /api/time-blocks/{id}      {title?, notes?, starts_at?, ends_at?}
POST   /api/time-blocks/{id}/end
DELETE /api/time-blocks/{id}
POST   /api/time-blocks/{id}/tasks           {task_id}
DELETE /api/time-blocks/{id}/tasks/{task_id}
GET    /api/health
```

## Tests

Phone tests run in WebKit with an iPhone 13 profile, desktop tests in Chromium at 1280×800;
`tests/test_ui_layout.py` checks every page on both for sideways scrolling, touch target size
and input font size. Where WebKit can't run, `BLENKU_PHONE_BROWSER=chromium ./run.sh test`
runs the phone tests in Chromium with the same profile. `tests/test_mcp.py` walks through the
connector flow the way Claude does it.

## License

Code: no license chosen yet. The bundled Barlow Condensed font is under the SIL Open Font
License (`blenku/static/fonts/OFL.txt`).
