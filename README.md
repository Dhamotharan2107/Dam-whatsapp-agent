# dam-whatsapp-agent

A small, deployable project that combines:

1. **A visual, node-based workflow builder** for a multi-agent WhatsApp assistant.
2. **A Vercel Python serverless API** with RAG over a profile knowledge base, WAGATE delivery and Groq replies.
3. **A live chat UI** that talks to the same API, so switching the agent in the builder changes who answers the chat.

```
WhatsApp ──▶ WAGATE ──▶ /api/webhook ──┐
                                       ├─▶ active agent ─▶ RAG (profile / custom docs) ─▶ Groq
Browser chat ─────────▶ /api/chat ─────┘                          │
                                                                  └─▶ WAGATE send (text + numbered options)
Builder ──────────────▶ /api/agent  (which agent is live)
```

---

## Quick start

```bash
cd dam-whatsapp-agent
cp .env.example .env          # optional — works without keys
python3 dev_server.py         # http://localhost:3000
```

Open:

| Page | URL | What it does |
| --- | --- | --- |
| Landing | `http://localhost:3000/` | Links to both apps |
| Workflow builder | `http://localhost:3000/workflow-builder.html` | Drag-and-drop nodes, demo toggles, add/edit/delete agents |
| Chat demo | `http://localhost:3000/chat-ui.html` | Real conversation with the active agent |

No API key? The bot falls back to **knowledge-base answers**, so the booking flow, menus and switching still work end to end.

Deploy:

```bash
npx vercel --prod
```

Add the environment variables from `.env.example` in the Vercel project settings. Static pages are served from `public/`, Python functions from `api/`. `vercel.json` adds the friendly routes `/builder` and `/chat`.

---

## Demo script (the requested behaviour)

1. Open the builder. **Recruiter** is live; Freelance is dimmed with `OFF`.
2. Watch the green dashed arrow: it runs from the WhatsApp inbox to the Recruiter node.
3. Click **Freelance** (card or the large demo toggle) → Freelance becomes `LIVE`, Recruiter goes `OFF`.
4. Open the chat → the header says **Freelance Agent** and the greeting is project-focused.
5. In the chat, type `stop freelance and use recruiter` → the bot acknowledges the switch and the recruiter greeting appears. The builder syncs on its next refresh/sync.
6. In the builder, click **Recruiter** again → back to hiring answers.

Only one agent ever answers. If a visitor asks about another domain, the live agent offers a switch button instead of answering out of character.

---

## What's in the box

```
dam-whatsapp-agent/
├── api/
│   ├── index.py        # GET  /api        health + config flags
│   ├── agent.py        # GET/POST /api/agent   list agents, flip the live one
│   ├── chat.py         # GET/POST /api/chat    web chat transport
│   └── webhook.py      # GET/POST /api/webhook WAGATE verification + messages
├── knowledge/
│   └── profile.md      # personal RAG knowledge base
├── core.py             # config, KB loading, agents, booking flow, RAG, routing, HTTP router
├── dev_server.py       # local static server + API, loads .env
├── public/
│   ├── index.html
│   ├── workflow-builder.html
│   └── chat-ui.html
├── vercel.json
├── requirements.txt
└── .env.example
```

### Builder features

- **Two default agents** — Recruiter and Freelance. Recruiter is live on first load.
- **Single-active invariant** — activating a node deactivates the others. Clicking the live node keeps it live (no accidental empty inbox).
- **Drag & drop** — pointer-based, works with mouse and touch, stays inside the canvas, positions persist in `localStorage`.
- **Add agent** — name, type (recruiter / freelance / support / sales / custom), emoji, accent colour, description, routing keywords and greeting. Custom agents are registered with the API so the chat can actually use them.
- **Edit / delete** — inline modal, delete confirmation, at least one agent is always kept.
- **Connection lines** — SVG bezier arrows from the WhatsApp inbox to each agent; the live path is animated and green.
- **Demo mode** — large ON/OFF toggles at the top, plus a live WhatsApp-style preview you can type into.
- **Backend sync** — status panel, API base setting, custom agents registered on create, active agent pushed on every switch.
- **Import / export / reset / tidy**, keyboard support (`N` new agent, `Del` delete focused node, arrows move a focused node), toasts instead of `alert()`.

### Chat features

- Header shows the live agent (icon, name, online state) and opens an agent switcher backed by `/api/agent`.
- Quick-reply chips come from the API, typing indicator, timestamps, link detection.
- Settings dialog for API base URL + demo user id (persisted).
- If the API is unreachable it degrades to local demo replies and shows a banner with **Retry**.

### Agents and knowledge

| Agent | Knowledge | Example flows |
| --- | --- | --- |
| Recruiter | Profile KB | skills, experience, CTC/notice, interview scheduling |
| Freelance | Profile KB | services, past work, stack, quote intake |

The built-in knowledge base is a markdown file: `knowledge/profile.md`. Edit it directly and restart the dev server. If the file is missing, `core.py` falls back to a short inline summary so the bot still answers. Additional documents can be uploaded in the workflow builder for per-agent RAG.

Retrieval is a dependency-free BM25-lite index (`KnowledgeBase`), so no vector database or extra package is needed on the serverless runtime. It stems plurals, expands everyday wording through a small synonym map (`timings → hours`, `booking → appointment`, `fees → consultation`), and boosts section headings so "Sunday timings" lands on `Hours:` instead of the address block. Low-confidence matches hand off to a human instead of returning an unrelated chunk. Swapping in Chroma/FAISS only requires changing `KNOWLEDGE`.

---

## API

### `GET /api/agent`

```json
{
  "ok": true,
  "active": "recruiter",
  "agents": [{ "id": "recruiter", "name": "Recruiter Agent", "icon": "💼", "accent": "#3b82f6", "quickReplies": [] }],
  "storage": "memory",
  "config": { "groq": false, "wagate": false }
}
```

### `POST /api/agent`

```bash
# flip the live agent
curl -X POST localhost:3000/api/agent -H 'Content-Type: application/json' \
  -d '{"active":"recruiter"}'

# register/update custom agents (the builder does this automatically)
curl -X POST localhost:3000/api/agent -H 'Content-Type: application/json' \
  -d '{"active":"support","agents":[{"id":"support","name":"Support Agent","icon":"🎧",
       "description":"Orders and refunds","keywords":["refund","order"],
       "quickReplies":[{"title":"Track order"},{"title":"Refund"}]}]}'
```

### `POST /api/chat`

```bash
curl -X POST localhost:3000/api/chat -H 'Content-Type: application/json' \
  -d '{"from":"demo","text":"I need an appointment"}'
```

Response:

```json
{
  "ok": true,
  "agent": { "id": "recruiter", "name": "Recruiter Agent", "icon": "💼" },
  "replies": [
    { "type": "text", "body": "Sure, let's book it. What is the patient's full name?" }
  ],
  "engine": "flow",
  "switched": false,
  "active": "recruiter",
  "booking": false
}
```

`GET /api/chat?from=demo&text=hello` works too, for quick smoke tests. `{"reset": true}` clears the session and returns the agent greeting.

### `GET/POST /api/webhook`

- `GET` is the legacy Meta-style verification endpoint (`hub.verify_token` vs `WA_WEBHOOK_SECRET`). WaGate does not need it.
- `POST` accepts WaGate events (`{"event":"message.received","from":"919...","message":"hi"}`) plus Meta Cloud API shapes. Duplicate message ids are ignored.
- Duplicate deliveries are collapsed using the message id (with a nested `wamid` / content fallback) in Postgres/Redis so retries do not trigger multiple replies. Outgoing echoes (`fromMe`) are ignored.
- Group, broadcast, status and newsletter messages are ignored; replies are only sent to 1:1 chats.
- When `WA_WEBHOOK_SECRET` is set, every POST must carry a valid `X-Signature` HMAC-SHA256 of the raw body, otherwise the API returns `401`.

Connect WaGate after deploying:

```bash
curl -X PUT https://wagate.opendrap.website/v1/webhook \
  -H "Authorization: Bearer $WA_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"url":"https://your-app.vercel.app/api/webhook"}'
```

WaGate sends native quick replies only through templates. This project keeps things dependency-free: buttons are delivered as numbered text options (`1. Book appointment`), and a numeric reply is mapped back to the original button id.

### `GET /api`

Health, active agent, agent ids, and which integrations are configured.

---

## Environment variables

| Variable | Required | Purpose |
| --- | --- | --- |
| `NVIDIA_API_KEY` | no | build.nvidia.com key (`nvapi-...`). Takes priority over a saved Groq key. |
| `NVIDIA_MODEL` | no | Default `nvidia/nemotron-3.5-lightning-30b-a3b`. |
| `NVIDIA_MEDIA_MODEL` | no | Model for voice notes and photos. Default `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`. |
| `AUTO_TEMPLATES` | no | Templates the bot may send, as `name: when to send; name2: when to send`. |
| `NVIDIA_TOOL_MODEL` | no | Model that picks the agent and template. |
| `GROQ_API_KEY` | no | Enables LLM replies. Without it, answers come from the KB. |
| `GROQ_MODEL` | no | Default `meta-llama/llama-3.1-8b-instant`. |
| `WA_API_URL` | no | WaGate API base. Default `https://wagate.opendrap.website/v1`. |
| `WA_API_TOKEN` | for WhatsApp | Organization token from WaGate → API keys. |
| `WA_DEVICE_ID` | no | Device ID or name. Blank = first connected device. |
| `WA_WEBHOOK_SECRET` | yes for webhook | Secret for `X-Signature` HMAC verification. |
| `VERIFY_TOKEN` | no | Legacy Meta-style `hub.verify_token` value. |
| `OWNER_NUMBER` | no | Receives booking requests and handoffs. |
| `DEFAULT_AGENT` | no | Agent live on a cold boot. Default `recruiter`. |
| `UPSTASH_REDIS_REST_URL` / `_TOKEN` | no | Shares the active agent + custom agents across serverless instances. |

### State and production notes

- Without Redis the active agent and custom agents live in **module memory**. Vercel may route requests to different instances, which can make the builder and chat disagree after a cold start. Set the Upstash variables for stable behaviour.
- Chat sessions (booking progress, short history) are always in memory with a 2-hour TTL. For production, move `_session()` to Redis or a database.
- The builder works fully offline as a local demo; the sync panel tells you when the API is unreachable.
- `POST /api/agent` is intentionally unauthenticated for the demo. Add an admin token before exposing it publicly.
- WhatsApp interactive buttons are capped at 3; the web UI shows all quick replies.

---

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The suite exercises the router directly (no server needed): greeting, switching via natural language, button payloads, recruiter/freelance answers, knowledge-base retrieval ranking, low-confidence handoff, custom agent registration, and webhook parsing.

---

## Fixed from the original files

The attached `workflow-builder.html` had a few blockers that made it non-functional; this rebuild addresses them:

- Node markup wrote `style="left:…"` **inside the class attribute**, so nodes were never positioned.
- HTML5 `dragstart` was used on plain `<div>`s without `draggable`, so drag & drop never fired; positions were also calculated from the wrong element.
- Connection lines were redrawn inside a `forEach` during render, using bounding boxes before layout settled.
- Demo toggles were hard-coded to three agents and `alert()`-driven; deleting nodes could leave `activeAgent` pointing at nothing.
- `chat-ui.html` never rendered a bot reply (it only logged the `{ok:true}` response) and called a webhook endpoint that returns no message body.
- The Python file had no clinic agent, no `/api/chat`, no single-agent state, and its webhook used a framework-style `handler(request)` instead of a Vercel `handler` class.
