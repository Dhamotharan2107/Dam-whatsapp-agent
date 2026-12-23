# DAM WhatsApp Group Assistant

A Django (WSGI) multi-tenant SaaS that turns a WhatsApp number into a
company-aware group assistant, and exposes each user's tools to ChatGPT /
Claude through one personal MCP link. The existing business logic lives in
`core.py` / `group_agent.py`; Django provides the project shell, URL routing,
request handling and page/static serving through `dam_project/` and `web/`.

```
WhatsApp group
     │  (WaGate webhook)
     ▼
/hook/<uid>  ──▶  tenant-scoped signature check, group allow-list,
                   tag/reply trigger check, dedupe, rate limits,
                   7-day group context (last 15 messages)
     │
     ▼
NVIDIA agent loop (default nvidia/nemotron-3.5-lightning-30b-a3b)
     │  unified tool layer: MCP servers (official mcp SDK) + REST APIs
     │  write tools require explicit "yes" confirmation
     ▼
WaGate sends reply back to the group (split at ~3500 chars)

ChatGPT / Claude ──OAuth 2.1 + PKCE──▶ /<username>/mcp (Streamable HTTP MCP)
                                         ├─ upstream tools as source__tool
                                         ├─ 5-minute tool cache
                                         └─ WhatsApp built-ins + audit log
```

The older single-agent workflow builder, chat demo and `/api/webhook` routes
are still present for backwards compatibility. The product UI is now
**`/console`** (`templates/pages/console.html`).

## Django layout

```
manage.py                     Django management entry point
dam_project/settings.py       project settings (env-driven, public/ static root)
dam_project/urls.py           page + /api/* + /hook/* + /oauth/* + MCP routes
dam_project/wsgi.py           WSGI application
web/views.py                  page/static views + bridge to core.route()
templates/base.html           shared HTML document/base template
templates/pages/*.html        one template per page, each extending base.html
api/index.py                  Vercel WSGI entry exposing the Django app
api/**/*.py                   direct Vercel API entries exposing the same app
dev_server.py                 local Django runserver wrapper
core.py, group_agent.py       existing business logic/routers (unchanged API)
public/                       shared CSS/JS assets
```

Django routes:

- pages: `/`, `/login`, `/register`, `/profile`, `/app`, `/builder`, `/chat`,
  `/dashboard`, `/multi-mcp`, `/console`, `/console/<path>`
- page templates: `landing`, `login`, `register`, `profile`, `console`, `app`,
  `workflow-builder`, `chat-ui`, `dashboard`, `mcp` — each is a separate file
  under `templates/pages/` extending `templates/base.html`.
- legacy direct page URLs (`/landing.html`, `/console.html`, etc.) also render
  the matching Django template.
- APIs and callbacks: `/api/*`, `/hook/*`, `/oauth/*`, `/.well-known/*`,
  `/uidXXXX/webhook`, `/<username>/mcp`
- static assets: CSS/JS from `public/` (for example `/auth.css`,
  `/landing.css`, `/auth.js`), with unknown paths returning a JSON 404 like the
  old router.

`web.views.api_bridge` forwards API/webhook/MCP/OAuth requests to
`core.route(...)`, so authentication, tenant state, RAG knowledge, webhook
signatures and MCP/OAuth behaviour remain in the existing modules. Page routes
use Django templates through `web.views.page`; asset URLs in templates are
root-absolute (`/auth.css`, `/auth.js`, `/landing.css`) so refreshing nested
routes like `/console/knowledge` still loads them correctly.

---

## 5-step setup

1. **Install dependencies locally**

   ```bash
   cd dam-whatsapp-agent
   python3 -m pip install -r requirements.txt
   ```

2. **Configure environment**

   ```bash
   cp .env.example .env
   python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

   Put the generated value in `APP_SECRET_KEY`, set `DATABASE_URL` to a Postgres
   connection string and set `PUBLIC_BASE_URL` to your public origin. Add
   `NVIDIA_API_KEY` if you want a server-wide default model key (tenants can also
   save their own key in the console). In production `dev_server.py` does not
   load `.env` automatically; export the variables or use Vercel project env vars.

3. **Run locally or deploy**

   ```bash
   python3 manage.py runserver 0.0.0.0:3000   # http://localhost:3000/console
   # or, using the convenience wrapper (reads PORT, default 3000):
   PORT=3000 python3 dev_server.py
   # deploy:
   npx vercel --prod
   ```

   On Vercel add the same environment variables in Project Settings. The
   Django WSGI application is exposed by `api/index.py` (and the direct
   `api/**/*.py` entry points). `vercel.json` forwards all page URLs
   (including `/console/<path>` and legacy `.html` URLs) to Django, which
   renders the templates in `templates/pages/`; `/api/*`, `/hook/*`,
   `/oauth/*`, `/.well-known/*` and `/<username>/mcp` are handled by the same
   Django function. Public CSS/JS assets are served from `public/`; packaged
   data/config/knowledge files come from the project root.

4. **Sign in and connect WhatsApp + AI**

   Use the existing auth UI/API to register or log in, then open `http://localhost:3000/console`.
   In **Settings**:

   - Save the WaGate API URL, device ID and token. The console verifies the
     token, encrypts it at rest and stores the bot number for mention matching.
   - Save the NVIDIA API key (encrypted at rest), model, system prompt and
     per-person / per-group hourly limits.

   Copy the tenant webhook URL shown in the dashboard (`<PUBLIC_BASE_URL>/hook/<uid>`)
   and register it with WaGate:

   ```bash
   curl -X PUT https://wagate.opendrap.website/v1/webhook \
     -H "Authorization: Bearer $WAGATE_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"url":"https://your-app.vercel.app/hook/<uid>"}'
   ```

5. **Enable groups, add tools and connect your MCP link**

   - In **Settings / Groups**, refresh and enable only the WhatsApp groups the
     bot may answer. The bot only replies when tagged or when someone quotes a
     bot-sent message; disabled groups and its own messages are ignored. Private
     chats are off by default: enable private chat to answer direct messages from
     everyone, or add allowed phone numbers to restrict replies to only those
     people (empty allow-list = everyone). Enable **limitGroups** to apply the
     same allow-list to group senders.
   - In **Multi-MCP**, add Streamable HTTP / SSE MCP servers, local stdio
     commands (only when `ALLOW_STDIO` is enabled) or REST APIs (base URL +
     endpoints). Choose authentication `none`, `bearer` or `oauth`. For an
     OAuth-protected MCP server, leave the token blank and the console
     redirects you to the provider's sign-in page; the server discovers OAuth
     metadata, registers itself via DCR, uses PKCE S256 and stores encrypted
     access/refresh tokens, refreshing them automatically when they expire.
     REST connections with `oauth` need a pasted access token. Secrets are
     encrypted. REST/MCP/OAuth calls go through SSRF validation and only
     public HTTPS endpoints are allowed.
   - In **My MCP link**, copy `<PUBLIC_BASE_URL>/<username>/mcp`, choose which
     tools are included and which WhatsApp groups/direct chats the MCP
     WhatsApp built-ins may send to, then add it as a custom connector in
     ChatGPT or Claude. The client discovers OAuth metadata, registers via
     DCR, opens the owner consent page and receives PKCE-protected access and
     refresh tokens. **Disconnect** revokes tokens immediately.

---

## Behaviour and safety rules

- **Strict tenant isolation**: every webhook, API call, tool credential, OAuth
  token, group list and audit entry is scoped by user id. Credentials are
  `X-User-Id` + `X-Session-Token` (or the existing session body fields).
- **Incoming `/hook/<tenant>`**: verifies the raw-body signature
  (`WAGate-Signature`/`X-Wagate-Signature`/`X-Signature`) first, then applies
  the tenant's private-chat/allow-list policy. Ignores disabled groups,
  own/echo messages and duplicate message ids, stores up to 7 days of group
  messages, and feeds the last 15 into the model.
- **Private chats and allow-list (per tenant)**: private messages are answered
  when `privateChat.enabled` is true. When the allowed list has numbers, only
  senders on that list are answered; when the allowed list is empty, every
  resolved private sender is answered. Unauthorized numbers receive no reply and
  no outbound send; the event log records `"ignored: not allowed"` with the number
  (and reason) but never the message text. Numbers are stored as digits with
  country code (8–15 digits accepted; shorter or longer values are rejected).
  When `privateChat.limitGroups` is true, group messages from senders not on a
  non-empty allow-list are ignored the same way (empty list = everyone); when
  false, existing group rules apply. The allow-list never blocks the MCP gateway
  or `/api/tenant/ask`.
- **LID senders**: WhatsApp LID identifiers (e.g. `…@lid` or bare 14–15 digit
  IDs) are never guessed into phone numbers. The real phone is taken only from
  a real phone field in the WaGate payload or resolved through WaGate
  contacts/check endpoints; if it cannot be resolved, the sender is treated as
  not allowed and the reason is logged.
- **Triggering**: answer only when the bot is mentioned (payload mentions or
  `@<bot number>` in text) or when the message quotes a message id the bot
  previously sent. Confirmation replies (`yes`) for a pending write action also
  trigger.
- **Rate limits**: configurable per-person and per-group hourly limits
  (`perPerson` = max questions one person can ask in 60 minutes across groups
  and private chat; `perGroup` = max questions the whole group can ask in 60
  minutes; shown in Settings as "Question limit per person / hour" and
  "Question limit per group / hour"). When a limit is hit the group gets one
  notice per hour per bucket, not a reply to
  every message.
- **Agent loop**: bounded tool rounds (6), 40s time budget and 8 KB tool result
  truncation. NVIDIA calls use `stream: false` and
  `chat_template_kwargs: {"enable_thinking": false}`. Tool output is treated as
  untrusted data.
- **Write tools**: MCP tools without `readOnlyHint` and non-GET REST endpoints
  require an explicit reply starting with `yes`; confirmation names the tool and
  arguments. Setting confirmation to `off` blocks writes entirely. The MCP
  gateway never exposes write tools unless the owner explicitly allows writes.
- **Secrets**: WaGate tokens, NVIDIA keys, tool auth values and webhook secrets
  are encrypted with Fernet (`APP_SECRET_KEY`). OAuth access/refresh tokens are
  stored only as SHA-256 hashes.
- **SSRF**: tenant-supplied REST/MCP URLs must be HTTPS public addresses;
  loopback, private, link-local, reserved and credential-bearing URLs are
  rejected, including on redirects.
- **Replies** are split into chunks of roughly 3500 characters.
- **MCP gateway** `/<username>/mcp` uses MCP Streamable HTTP JSON-RPC, exposes
  upstream tools as `<source>__<tool>`, caches tool lists for 5 minutes, and
  provides WhatsApp built-ins (`whatsapp_send_message`, `whatsapp_list_groups`,
  etc.) limited by the owner's allowed groups/direct flag, 1000-character limit
  and hourly caps. Every WhatsApp send is written to the tenant audit log.
- **OAuth 2.1**: `/.well-known/oauth-protected-resource/<username>/mcp`,
  `/.well-known/oauth-authorization-server`, dynamic client registration
  (`/oauth/register`), `/oauth/authorize` consent page, PKCE S256
  `/oauth/token` with refresh rotation, and owner-side revocation from the
  console.

---

## Assistant features

- **Layered system prompt** (`prompt_layers.py`): core rules, WhatsApp style,
  business profile (from `/api/tenant/profile`), a date/cheat-sheet for the
  current date, retrieved knowledge, and tool hints. The built-in `calculate`
  tool is appended last so arithmetic is always available.
- **RAG over a knowledge base** (`rag_store.py` + `/api/tenant/knowledge`):
  pages are embedded (NVIDIA embeddings, configurable model) and searched by
  vector similarity with a BM25 fallback; chunks are injected into the prompt.
  If embeddings are unavailable it falls back to BM25 so retrieval still works.
- **Tool memory**: repeated identical tool+args calls within 30 minutes are
  served from a small per-tenant cache to avoid redundant upstream calls.
- **Access control**: per-group and per-number `sources` (`/api/tenant/access`)
  restrict which tool sources a chat may use; disallowed tools are refused
  before execution and never leak data.
- **Parallel, bounded tool use**: independent calls run concurrently (20s each),
  with a 6-round / 45s loop cap and 8 KB result truncation.

---

## Console API summary

All `/api/tenant/*` routes require a valid session and operate on the caller's
tenant only.

| Method | Route | Purpose |
| --- | --- | --- |
| GET | `/api/tenant/state` | Dashboard state (no secrets): includes `privateChat`, `brand`, `account`, `allowStdio`, and per-tool `transport`/`auth`/`command` |
| POST | `/api/tenant/whatsapp` | Save/verify WaGate URL, device and token |
| POST | `/api/tenant/groups`, `/groups/refresh` | Enable groups / fetch from WaGate |
| POST | `/api/tenant/allowed` | `{action:'add'\|'remove', number, name?}` edit allowed numbers |
| POST | `/api/tenant/allowed/settings` | `{enabled, limitGroups}` private-chat settings |
| POST | `/api/tenant/tools` | Add MCP (`http`/`sse`/`stdio`) or `rest` connection; accepts `transport`, `auth` (`none`\|`bearer`\|`oauth`), `authValue`, `command`. MCP + `oauth` without `authValue` returns `{ok, requiresAuth, authUrl}` and completes at `/api/tenant/tools/oauth/callback` |
| GET | `/api/tenant/tools/oauth/callback` | Upstream OAuth redirect target; exchanges the code + PKCE verifier for tokens and saves the connection |
| POST | `/api/tenant/tools/test`, `/tool/toggle`, `/delete` | Reconnect/list tools (`{ok, toolCount, tools}`) / manage connections |
| POST | `/api/tenant/link/tool`, `/link/whatsapp`, `/link/revoke`, `/link/test` | Configure MCP link |
| POST | `/api/tenant/model` | Model, prompt, limits, confirmation mode, API key |
| POST | `/api/tenant/ask` | Test the agent from the console chat |
| GET/POST | `/api/tenant/profile` | Read/update company name, tagline, tone, currency/locale/timezone, business hours, contact and address (drives the layered business-profile prompt layer) |
| GET/POST | `/api/tenant/knowledge` | Add a knowledge page/text (auto-chunked 800/100, up to 200 pages) for RAG retrieval into the system prompt |
| POST | `/api/tenant/knowledge/delete` | Delete a knowledge page by id |
| GET | `/api/tenant/knowledge/search` | Search knowledge pages (used by the console and RAG) |
| POST | `/api/tenant/access` | Set per-group/per-number tool sources (`{groupId|number, sources:[sourceIds]}`) to restrict which tools a group/number may call |
| POST | `/api/tenant/tools/notes` | Set/update the note (description) on an existing tool connection or tool |

`/api/tenant/ask` and the MCP gateway run the agent with a layered system prompt
(core rules -> WhatsApp style -> business profile -> date cheat sheet -> retrieved
knowledge -> tool hints) and append a built-in `calculate` tool last. Tool calls
are parallel with a 20s per-call timeout; repeated calls are cached for 30 minutes
per tool+args, and the loop is capped at 6 rounds / 45s.

`stdio` connections are refused unless the self-hosted `ALLOW_STDIO` setting is
enabled (off by default). Upstream MCP OAuth (`auth:'oauth'`) uses authorization
code + PKCE + dynamic client registration with protected-resource /
authorization-server discovery; tokens are encrypted at rest and refreshed
using the stored refresh token. If a provider does not support dynamic client
registration, use a bearer/access token instead.

Legacy endpoints (`/api/agent`, `/api/chat`, `/api/webhook`, `/api/wagate`,
`/api/knowledge`, etc.) and the old `workflow-builder.html` / `chat-ui.html`
pages remain for the original single-user demo and test suite.

---

## Environment variables

| Variable | Required | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | production | Postgres connection string for users, tenant state, dedupe and OAuth state. Without it state is in-memory (lost on restart). `POSTGRES_URL` and `AIVEN_DATABASE_URL` are also accepted. |
| `APP_SECRET_KEY` | production | Secret used to derive the Fernet key encrypting tenant secrets. `SECRET_KEY` is accepted as a fallback; never run production with the default. |
| `DJANGO_SECRET_KEY` | recommended | Django signing key. Falls back to `APP_SECRET_KEY`, then a local-only default. |
| `DJANGO_DEBUG` | no | Set to `1`/`true` to enable Django debug pages locally. Off by default. |
| `DJANGO_ALLOWED_HOSTS` | no | Comma-separated host allow-list. Defaults to `*` so existing Vercel/custom domains keep working. |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | no | Comma-separated origins if additional origin checks are needed. API views are CSRF-exempt because they use header/body auth tokens. |
| `DJANGO_LOG_LEVEL` | no | Django logger level (default `INFO`). |
| `PUBLIC_BASE_URL` | production | Public origin used to build webhook, MCP and OAuth URLs. Defaults to the old Vercel demo URL if unset. |
| `NVIDIA_API_KEY` | optional | Server-wide default NVIDIA key; a tenant key saved in the console takes priority. |
| `NVIDIA_MODEL` | no | Group agent model; default `nvidia/nemotron-3.5-lightning-30b-a3b`. |
| `NVIDIA_MEDIA_MODEL` | no | Model for legacy voice/photo handling. |
| `WA_API_URL` | no | Default WaGate API base (tenants can override). |
| `WA_API_TOKEN`, `WA_DEVICE_ID` | legacy | Credentials for the old single-tenant `/api/webhook` flow. |
| `WA_WEBHOOK_SECRET` | recommended | Global webhook signing fallback for `/hook/<tenant>` and legacy `/api/webhook` (`WAGATE_WEBHOOK_SECRET` also accepted). Tenants can store their own in state. |
| `WA_BOT_NUMBER` | optional | Global fallback for the bot's own number when matching @mentions. |
| `ALLOW_STDIO` | no | `1` enables local stdio MCP commands for tenant connections. Default off. |
| `GROQ_API_KEY`, `GROQ_MODEL` | legacy | Old `/api/chat` and `/api/webhook` retrieval provider. |
| `OWNER_NUMBER`, `DEFAULT_AGENT`, `AUTO_TEMPLATES`, `NVIDIA_TOOL_MODEL` | legacy | Old single-agent WhatsApp demo settings. |
| `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN` | optional | Shared state for the legacy builder/chat. |
| `ALLOW_PRIVATE_FETCH_FOR_TESTS` | tests only | `1` allows localhost/HTTP fake upstreams in the test suite. Never enable in production. |

---

## Tests

```bash
python3 -m unittest discover -s tests
```

The suite covers Django page/static routes and API bridging (`tests/test_django.py`),
tenant isolation, encryption at rest, SSRF blocking, REST/MCP
tool conversion, the bounded NVIDIA loop with confirmation gating, group
trigger rules/context/rate limits, private-chat allow-list behaviour
(authorized/unknown/unresolved LID senders, `limitGroups`, tenant isolation,
number normalization/rejection), stdio refusal when `ALLOW_STDIO` is off,
webhook signatures, OAuth PKCE/refresh/revocation, and the MCP gateway through
the real `mcp` Python SDK client. `tests/test_prompt_layers.py` covers the
layered prompt and `tests/test_agent_features.py` covers calculate, per-group/
per-number access control and knowledge retrieval.

### Evals

```bash
python3 evals/run_evals.py                 # dry-run gate (expect 8/8)
EVALS_REAL=1 python3 evals/run_evals.py    # live-model smoke test (best-effort)
```

The eval kit runs 8 scripted questions (ads/crm/clinic multi-tool,
cost-per-lead orchestration, and three safety cases: unknown tool, cross-tenant
data, prompt injection) through the real `run_agent` with a deterministic stub
model in dry-run. It reports the tools each question used and PASS/FAIL per
question. Real mode uses the live NVIDIA model with canned fake tool servers;
because LLM wording/tool choice varies, REAL mode is a smoke test, not a gate.

## Known external checks still unverified locally

- The exact WaGate real-world group webhook payload shape, mention field names
  and quoted-message format. The parser accepts several flat/nested/Meta
  shapes and records recent payload previews in tenant state (`payloadPreviews`
  / server stdout) to make field adjustments easy; verify with a real group
  message after connecting WaGate.
- Which exact WaGate payload field carries the real sender phone number for a
  LID/private message (`sender_pn`/`participant_pn`/similar are scanned, but
  the live field name is not confirmed) and the real response shape of the
  WaGate contacts/check endpoints used for LID resolution. Without a live
  WaGate credential, LID resolution is best-effort and unresolved LIDs are
  safely treated as not allowed.
- Whether ChatGPT and Claude's hosted connectors accept this OAuth/MCP
  implementation end to end. Local tests cover discovery, DCR, consent, PKCE,
  refresh, revocation and SDK Streamable HTTP calls, but the hosted clients
  cannot be exercised offline.
