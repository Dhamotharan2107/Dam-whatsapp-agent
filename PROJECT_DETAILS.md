# DAM WhatsApp Agent — Complete Project Documentation

This document is a full, narrative explanation of the DAM WhatsApp Agent codebase. It is written entirely in paragraphs so
that it reads like a report rather than a checklist. It covers what the project is, the problems it solves, the people and
businesses who use it, the way every major subsystem works, how the pieces fit together, how it is deployed, how it is
secured, how it is tested, and what its known limits and future directions are. Every statement below is grounded in the
actual source files present in this repository, including `core.py`, `group_agent.py`, `prompt_layers.py`, `rag_store.py`,
`tool_layer.py`, `security.py`, `gmail.py`, `gmail_store.py`, `agent_tools.py`, `media.py`, the `api/` directory, the
`web/` Django app, `dam_project/`, `templates/`, `public/`, `tests/`, and `evals/`. The document deliberately avoids
bullet points, numbered lists, and break points, and instead flows from one idea to the next in continuous prose.

## 1. Executive Summary

The DAM WhatsApp Agent is a multi-tenant software-as-a-service platform that turns an ordinary WhatsApp business number
into a company-aware, tool-using artificial intelligence assistant that lives inside WhatsApp groups and private chats,
and that can also be attached to external AI clients such as ChatGPT and Claude through a single personal Model Context
Protocol link. In simple terms, a business registers on the platform, connects its WaGate WhatsApp device, connects an
NVIDIA-hosted large language model, optionally connects its own internal and external tools through MCP servers or REST
APIs, uploads a knowledge base and a business profile, and from that moment onward the WhatsApp number can answer
questions in enabled groups, respect company policy and tone, retrieve facts from company documents, and call approved
tools on the customer's behalf. The same underlying agent stack is exposed two ways: as a WhatsApp group and
direct-message responder driven by incoming WaGate webhooks, and as a personal MCP gateway at a URL such as
`https://your-domain.example/<username>/mcp` that ChatGPT, Claude, or any compatible MCP client can connect to using OAuth
2.1 with PKCE and dynamic client registration. The project is built on Python with Django providing the web shell, URL
routing, template rendering and static asset serving, while the heavy business logic, tenant state management, agent
loops, tool execution, OAuth implementation and MCP protocol handling live in large, carefully structured Python modules
at the repository root.

The design goal of the platform is not to be a generic chatbot wrapper. Instead it is a deliberately constrained,
safety-first, tenant-isolated assistant for real businesses. It does not reply to every message in a group; it replies
only when it is mentioned or when someone quotes a reply the bot itself sent earlier, which keeps noise low and makes the
assistant feel like a helpful colleague rather than a spammer. It does not blindly execute every tool an AI model asks
for; read-only tools can run automatically, but any write or mutating operation requires an explicit human confirmation
message beginning with the word "yes", and the owner can disable writes entirely. It does not trust tenant-supplied URLs;
every outbound request to a customer-configured MCP server or REST API is validated against server-side request forgery
rules so that only public HTTPS endpoints are reachable. It does not store secrets in plaintext; WaGate tokens, NVIDIA API
keys, tool auth headers and webhook secrets are encrypted at rest with Fernet, and OAuth access and refresh tokens are
stored as hashes. It does not leak data between customers; every webhook, API call, credential, group list, knowledge
page, tool connection and audit entry is scoped to a single tenant identifier.

The typical lifecycle of the product is straightforward. A new user visits the marketing landing page, registers an
account with an email and password, and lands in a modern console interface at `/console`. Inside the console they enter
WaGate API details and the console verifies the token and encrypts it. They fetch their WhatsApp groups from WaGate and
choose which groups the bot may answer in. They paste their NVIDIA API key, select a model, write a system prompt, and set
hourly question limits per person and per group. They copy a unique webhook URL of the form
`<PUBLIC_BASE_URL>/hook/<tenant-id>` and register it with WaGate so incoming WhatsApp messages reach the platform. They
may then add MCP servers, local standard input commands, or REST APIs as tools, optionally upload a knowledge base for
retrieval augmented generation, fill in a business profile, and connect Gmail so the assistant can read, search, draft and
send email. Finally they copy their personal MCP link, choose which tools and which WhatsApp destinations that link may
use, and add it as a custom connector in ChatGPT or Claude. From that point on, both WhatsApp users and desktop AI clients
can talk to the same business-aware agent.

## 2. What This Project Is, In Plain Language

At its core, this project is a communication bridge between three worlds: the WhatsApp world where customers and team
members send messages through the WaGate gateway, the artificial intelligence world where a large language model decides
how to answer and which tools to call, and the business tooling world where data lives in REST APIs, MCP servers,
knowledge documents and Gmail. The project's job is to move information safely and intelligently between these three
worlds while enforcing the rules the business owner has configured. It is simultaneously a web application, because owners
need a dashboard to set things up, a webhook receiver, because WhatsApp events arrive over HTTP, an AI agent runtime,
because messages must be interpreted and answered, an MCP gateway, because external AI clients need a standard protocol
interface, and an OAuth 2.1 authorization server, because connecting ChatGPT or Claude to a personal MCP server requires a
secure consent flow. All of these roles are implemented in a single Python codebase that is packaged as a Django project
and deployed either locally with Django's development server or on Vercel as serverless Python functions exposing the
Django WSGI application.

The name DAM appears throughout the project, including in the Django package name `dam_project`, the logger names such as
`dam.gmail`, and this documentation. DAM is the brand under which the assistant is presented to end users on the landing
page and in the console. The project repository also carries the folder name `dam-whatsapp-agent`, and the old demo
comments refer to it as a WhatsApp group assistant. The platform has evolved from an earlier single-user demo that had a
workflow builder, a chat UI and a simple webhook into a full multi-tenant SaaS product. The legacy demo pages and
endpoints still exist for backwards compatibility and are exercised by parts of the test suite, but the current product
surface is the console at `/console` and its accompanying JSON APIs under `/api/tenant/*`. This dual nature, legacy plus
modern, is one of the most important things to understand when navigating the repository, because many files contain both
older single-tenant code paths and newer tenant-scoped code paths sitting side by side.

The assistant is not tied to a single language model provider. The primary model provider is NVIDIA's OpenAI-compatible
chat completions endpoint, and the default model configured in the environment example is
`nvidia/nemotron-3.5-lightning-30b-a3b`. Each tenant can supply its own NVIDIA API key, which takes priority over a
server-wide default key configured through the `NVIDIA_API_KEY` environment variable. The model name, system prompt,
confirmation mode and per-person and per-group hourly limits are all per-tenant settings stored in tenant state.
Embeddings for retrieval use NVIDIA's embeddings endpoint when an embedding model is configured through
`NVIDIA_EMBED_MODEL`, and the retrieval layer falls back to a BM25 keyword scoring algorithm whenever embeddings are
unavailable, which means the product keeps working even without an embedding provider. The platform also retains legacy
Groq integration for the old chat and webhook flows, again for backwards compatibility.

The project is multi-tenant by construction rather than by convention. Every tenant is identified by a tenant id,
typically a short identifier such as `uid` followed by letters and digits, and the tenant's state is loaded and saved
through `group_agent.get_tenant` and `group_agent.save_tenant` keyed by that identifier. Tenant state includes the
encrypted WaGate token, encrypted NVIDIA key, bot number, enabled groups, private chat configuration, allowed senders,
rate-limit configuration, tool connections, MCP link settings, business profile, knowledge base, access control rules,
audit log, webhook event log and payload previews. Authentication for the console APIs uses an `X-User-Id` header together
with an `X-Session-Token` header, or equivalent session fields in the request body, and the helper `core._auth_user`
resolves those credentials to a user and checks session validity. All `/api/tenant/*` routes require a valid session and
always operate on the caller's own tenant only, never on a tenant identifier supplied by the client.

## 3. The Problem The Project Solves

Businesses that use WhatsApp for customer communication face a familiar set of problems. A busy group receives many
questions that a human team member must answer repeatedly, such as questions about pricing, availability, business hours,
delivery policy, order status or service details. Answering these questions manually is slow and inconsistent, and the
answers depend on whichever employee happens to be online. At the same time, generic chatbots connected to WhatsApp are
often unsafe for business use because they hallucinate facts, ignore company policies, answer in the wrong tone, expose
internal data, or execute actions without approval. Businesses also want the same intelligence available in the desktop AI
tools their staff already use, such as ChatGPT and Claude, so that an employee can ask an AI client to look up a customer,
summarize an email, or send a WhatsApp message without switching applications. Most small and medium businesses do not
have the engineering resources to build a secure multi-tenant agent platform, an OAuth authorization server, MCP tool
plumbing, retrieval augmented generation and WhatsApp webhook handling from scratch.

This project addresses those problems by providing a hosted, configurable assistant that is aware of the business it
serves. The assistant is grounded by a layered system prompt that blends platform safety rules, WhatsApp communication
style guidance, the tenant's own business profile, the current date and a date cheat sheet, retrieved knowledge passages,
and tool usage hints. It can retrieve relevant passages from the tenant's uploaded knowledge base so that answers about
company-specific facts come from actual documents rather than model memory. It can call the tenant's tools through a
unified tool layer that supports remote MCP servers over streamable HTTP or server-sent events, local MCP servers over
standard input when explicitly enabled, and plain REST APIs, and it uses a built-in calculator tool for arithmetic. It
protects the business with confirmation gating for mutating tools, per-person and per-group hourly rate limits, per-group
and per-number tool access control, strict tenant isolation, encrypted secret storage and SSRF protection. And it extends
the same agent beyond WhatsApp by exposing a personal MCP gateway so ChatGPT, Claude or any MCP-compatible client can use
the tenant's tools and send WhatsApp messages through the same audited and rate-limited pipeline.

## 4. Who Uses The Platform And Why

The first audience is the business owner or administrator who signs up, connects WhatsApp through WaGate, configures the
model and prompt, uploads company knowledge and business details, and manages tool connections. This person interacts
almost entirely through the console at `/console`, which is a single-page-style dashboard with sections for settings,
groups, allowed numbers, tool connections, the MCP link, the business profile, the knowledge base, access control and
testing the agent. The owner is the person who cares about safety controls, billing of API usage, rate limits and audit
logs. The console is designed so that an owner who is not a software engineer can still connect a WhatsApp number, add an
MCP server URL and obtain a copyable link for ChatGPT or Claude without writing code.

The second audience is the end customer or team member who sends WhatsApp messages inside a group or a direct chat. This
person never sees the console and may not even know they are talking to an AI assistant, because the bot answers in
natural language with the tone the business selected. They mention the bot, or quote one of its earlier messages, and
receive a helpful answer grounded in the company's knowledge and tools. The rules ensure they are not flooded with replies
to every message in the group, that their questions are rate limited so one person cannot overwhelm the service, and that
only messages from allowed numbers in allowed groups are processed when the owner enables those restrictions.

The third audience is the staff member who uses ChatGPT or Claude with the personal MCP connector. They add the tenant's
MCP link as a custom connector, complete an OAuth consent screen in the browser, and then the AI client can list and call
the tenant's tools, subject to the owner's selections, write-tool policy, WhatsApp destination allow-lists, message length
limits and hourly send caps. This makes the business's WhatsApp channel and tool integrations usable from a desktop AI
assistant with the same governance the owner configured for WhatsApp itself.

The fourth audience is the developer or operator who deploys and maintains the platform. This person cares about
environment variables, the Django project layout, Postgres persistence, the Vercel deployment configuration, the automated
test suite, the evaluation harness and the security properties of the outbound HTTP layer. The repository is organized so
that a developer can run `python3 manage.py runserver` locally, run the unit tests with `python3 -m unittest discover -s
tests`, run the evaluation harness dry-run, and deploy to Vercel with the same Django application entry point.

## 5. Core Use Cases In Detail

The most prominent use case is a WhatsApp group assistant that answers questions when mentioned. Imagine a real estate
agency with a customer group for a new development. A customer types a message that mentions the agency's bot number and
asks about available units, payment plans or site visit timings. WaGate forwards the message to the tenant's webhook
endpoint `/hook/<tenant-id>`. The platform verifies the webhook signature, checks that the message is not from the bot
itself, checks that the group is enabled, applies the private-chat and allow-list policy where relevant, checks
deduplication so the same message is not processed twice, stores the message in a rolling seven-day group context, and
checks whether the message actually triggers the bot by mention or by quoting a bot message. If it triggers, the platform
loads the last fifteen messages for context, builds the layered system prompt with the tenant's business profile and
retrieved knowledge passages, selects the tenant's enabled tools that are permitted for that group, runs a bounded agent
loop against the NVIDIA model, executes any tool calls safely, obtains a final answer and sends it back to the group
through WaGate, splitting long replies into chunks of roughly thirty-five hundred characters.

A second use case is private chat assistance. By default private messages are not answered because the platform treats
group assistance as the safer default, but the owner can enable private chat in settings and optionally restrict it to
specific allowed phone numbers. When private chat is enabled and a sender is allowed, the assistant answers direct
messages with the same knowledge, profile and tools it uses in groups. The allow-list accepts phone numbers normalized to
digits with country codes, rejects numbers that are too short or too long, and logs an "ignored: not allowed" event
without recording the message text whenever an unauthorized number writes in. When the limit-groups setting is turned on,
the same allow-list is also applied to group senders.

A third use case is using company tools through conversation. A tenant can connect an MCP server that exposes CRM or
accounting tools, or a REST API that exposes an order status endpoint, and the assistant will call those tools when the
model decides they are needed. For example, a clinic group might connect a scheduling API and allow read-only tools so
that the assistant can check appointment slots, or a sales group might connect a CRM MCP server and allow write tools so
that the assistant can create leads after the user confirms. The tool layer handles transport selection, authentication
headers, bearer tokens, OAuth tokens, parallel execution of independent calls, timeouts, result truncation, caching of
repeated identical calls for thirty minutes, and per-group or per-number source access control.

A fourth use case is the business knowledge assistant. The owner uploads documents or pastes text into the knowledge base
section of the console. The platform splits content into chunks of roughly eight hundred characters with an overlap of one
hundred characters, embeds the chunks when embedding is configured, and stores them in a per-tenant retrieval store. When
a question arrives, the relevant chunks are retrieved by vector similarity or BM25 fallback and injected into the system
prompt, which lets the assistant answer from company facts rather than guessing. Uploaded documents can include plain text
and other supported formats, and there is a cap of roughly two hundred pages per tenant to keep retrieval fast and storage
bounded.

A fifth use case is desktop AI assistant integration. A staff member adds the tenant's personal MCP link to ChatGPT or
Claude as a custom connector. The client discovers OAuth metadata, registers itself dynamically, opens the platform's
consent page, and receives PKCE-protected access and refresh tokens after the owner consents. Once connected, the client
can list tools and call them. The gateway exposes the tenant's upstream tools as names of the form `<source>__<tool>`,
caches tool lists for five minutes, and adds WhatsApp built-in tools such as `whatsapp_send_message` and
`whatsapp_list_groups` that respect the owner's allowed destinations, a one-thousand-character message limit and hourly
caps. Every WhatsApp send made through the gateway is written to the tenant audit log, so the owner can see what was sent,
where and by which client. The owner can revoke the connection at any time, which invalidates tokens immediately.

A sixth use case is Gmail-assisted workflows. The platform can act as a Google OAuth client for Gmail so that the
assistant, through MCP-style Gmail tools, can read messages, search mail, view threads and drafts, create drafts and send
email on behalf of the connected account, with tokens encrypted in Postgres and never returned to callers. This lets a
staff member ask the AI client to summarize recent client emails or to follow up with a customer by email using the same
tool interface.

A seventh use case is testing and evaluation before going live. The console includes a test ask endpoint `/api/tenant/ask`
where the owner can type a question and see how the agent responds using the current prompt, knowledge and tools without
touching WhatsApp. On the engineering side, the repository contains a scripted evaluation harness in `evals/run_evals.py`
that runs eight scenarios through the real agent loop with a deterministic stub model in dry-run mode, checking tool usage
and safety behaviors such as refusal of unknown tools, resistance to cross-tenant data requests and resistance to prompt
injection.

## 6. The Product Surfaces And Pages

The user-facing product is delivered as a set of Django-rendered pages. The landing page at `/` markets the platform and
directs visitors to registration and login. The login page at `/login` and the registration page at `/register` handle
account access and are styled by the shared authentication stylesheet and script in `public/`. The console at `/console`
and its nested routes such as `/console/knowledge` is the main application dashboard where owners configure everything.
The profile page at `/profile` lets a signed-in user review and edit account details. Several older pages remain available
for backwards compatibility, including the app page at `/app`, the workflow builder at `/builder`, the chat UI at `/chat`,
the dashboard at `/dashboard` and the multi-MCP configuration page at `/multi-mcp`. Each page is implemented as its own
HTML template under `templates/pages/` extending a shared `templates/base.html`, and the legacy `.html` URLs such as
`/console.html` or `/workflow-builder.html` also render the corresponding modern template so that bookmarks and old links
keep working. Static assets such as `auth.css`, `auth.js`, `landing.css`, `dashboard.css` and `theme-light.css` are served
from the `public/` directory at root-level URLs, which is why templates reference assets with root-absolute paths like
`/auth.css` so that refreshing a nested console route still loads styles correctly. Unknown paths outside the defined page
and API prefixes return a JSON 404, preserving the behavior of the earlier custom router.

The console itself is a dense, tabbed dashboard. Its sections let the owner save WaGate API URL, device id and token, with
the console verifying the token and encrypting it at rest. It lets the owner refresh and choose enabled groups, manage
allowed phone numbers and private chat settings, add and test tool connections across MCP streamable HTTP, MCP SSE, MCP
stdio when enabled, and REST APIs, with authentication choices of none, bearer or OAuth, including an OAuth callback flow
for upstream MCP providers that support dynamic client registration and PKCE. It lets the owner configure the MCP link,
selecting which tool sources are exposed and which WhatsApp groups or direct chats the WhatsApp built-in tools may send
to, and it provides test and revoke actions for that link. It lets the owner set the model, the system prompt, the API
key, hourly question limits per person and per group, and the write-tool confirmation mode. It also hosts the business
profile form for company name, tagline, tone, currency, locale, timezone, business hours, contact details and address, the
knowledge base manager for adding, searching and deleting pages, the access control editor for mapping groups or numbers
to allowed tool sources, and the tool notes editor for annotating what a connection is for. Finally it contains the Gmail
connection controls that start and manage the Google OAuth flow and display connection status without ever exposing
tokens.

## 7. High-Level Architecture And Request Flow

The architecture can be understood as five cooperating layers. The first layer is the HTTP edge and Django shell. Django
receives every request, matches page routes through `dam_project/urls.py`, serves templates and static files through
`web/views.py`, and forwards API, webhook, OAuth and MCP paths to a single bridge function, `web.views.api_bridge`, which
calls `core.route(method, path, query, body, headers)`. That bridge keeps all existing authentication, tenant state,
knowledge, signature verification and MCP behavior inside the original modules instead of duplicating it in Django views.
The second layer is the Python application core, where `core.py` implements user management, sessions, state persistence,
webhook signature verification, WaGate sending helpers, legacy knowledge base logic and the master router, and
`group_agent.py` implements the multi-tenant group assistant, tenant state, message parsing, policy enforcement, tool
selection, the NVIDIA agent loop, the tenant HTTP APIs, the MCP gateway and the OAuth 2.1 server. The third layer is
shared capability modules: `prompt_layers.py` builds the layered system prompt, `rag_store.py` provides the per-tenant
vector and BM25 retrieval store, `tool_layer.py` normalizes MCP and REST connections into callable tool descriptors,
`agent_tools.py` offers legacy template-routing helpers, `security.py` provides Fernet encryption and SSRF-safe HTTP,
`media.py` handles legacy voice and image handling, and the Gmail modules implement Google OAuth and Gmail tool behavior.
The fourth layer is persistence, which uses PostgreSQL via `DATABASE_URL` when available and falls back to process memory
otherwise, with dedicated tables or key-value storage for users, tenant state, webhook deduplication, OAuth state and
Gmail accounts. The fifth layer is external integrations: WaGate for WhatsApp messaging, NVIDIA for chat and embeddings,
Google for Gmail, and tenant-configured MCP servers and REST APIs for business tools.

A WhatsApp message follows a precise path through this architecture. WaGate sends an HTTP POST to `/hook/<tenant-id>` with
a raw JSON body and a signature header such as `WAGate-Signature`, `X-Wagate-Signature` or `X-Signature`. Django routes
the path to `api_bridge`, which invokes `core.route`, which recognizes the `/hook/` prefix and delegates to
`group_agent.handle_group_hook`. That handler loads the tenant identified by the URL segment, verifies the signature
against the tenant's webhook secret or a global fallback before parsing any tenant policy, extracts and normalizes the
message into a parsed structure, ignores outgoing or echo messages and messages sent by the bot itself or by disabled
groups, claims the message id in a deduplication store with a time-to-live so retries and duplicates are dropped, stores
the incoming message in the tenant's rolling seven-day group context, resolves the sender phone number, applying
private-chat and allow-list policy and logging ignored senders without their message text, enforces the per-person and
per-group hourly rate limits, checks whether the message mentions the bot or quotes one of the bot's previously sent
message ids or begins with a confirmation reply, and only then loads the recent context, builds the layered prompt,
retrieves relevant knowledge chunks, discovers the tools allowed for that group or number, and invokes `run_agent`. The
agent loop calls the NVIDIA chat completions endpoint with tool definitions, parses any tool calls from the model
response, executes allowed read-only calls or requests confirmation for write calls, feeds tool results back to the model,
repeats for up to six rounds within a time budget, and returns a final text answer. The handler splits that answer into
chunks and sends each chunk through WaGate's message API, recording a preview and event log entry.

An external AI client using the MCP gateway follows a different but related path. When ChatGPT or Claude connects to
`<PUBLIC_BASE_URL>/<username>/mcp`, it first receives an unauthorized response with challenge headers pointing at the
protected resource metadata document at `/.well-known/oauth-protected-resource/<username>/mcp`. The client fetches that
metadata and the authorization server metadata at `/.well-known/oauth-authorization-server`, registers itself through
dynamic client registration at `/oauth/register`, opens the consent page served by `/oauth/authorize` where the owner
approves access, and exchanges an authorization code plus a PKCE S256 verifier at `/oauth/token` for access and refresh
tokens. Subsequent MCP requests present the bearer token, which the gateway validates by comparing a SHA-256 hash against
the stored token record. The gateway then handles the MCP Streamable HTTP JSON-RPC methods, including initialize,
tools/list and tools/call. Tools come from two sources: the tenant's upstream MCP and REST connections, whose tools are
exposed with a source prefix separated by double underscores, and WhatsApp built-in tools that let the client list allowed
groups and send WhatsApp messages within configured limits. Tool lists are cached for five minutes to reduce upstream
load, write tools are never exposed unless the owner explicitly allows writes, and every send is audited.

## 8. Repository Layout And Module Responsibilities

Understanding the repository is easiest by walking through its folders and files. At the top level, `manage.py` is the
standard Django management entry point. `dev_server.py` is a small convenience wrapper that runs Django's development
server on the port given by the `PORT` environment variable, defaulting to three thousand. `check_nvidia.py` is a tiny
diagnostic script for checking NVIDIA connectivity. `requirements.txt` lists the Python dependencies, which are
intentionally few and include Django, requests, the cryptography package, psycopg2 for PostgreSQL and the official mcp
Python SDK for MCP client and server work. `.env.example` documents every supported environment variable with explanations
and safe defaults, while `.gitignore` keeps local artifacts such as virtual environments, caches and local database files
out of version control. `vercel.json` configures Vercel so that all page paths, including nested console routes and legacy
`.html` paths, are forwarded to the Django application, while `api/` files expose the WSGI application as serverless
functions. The `dam_project/` package holds Django settings, URL configuration, the WSGI application and the ASGI
application. The `web/` package holds the Django app configuration and the views that render pages, serve static files and
bridge API requests into `core.route`. The `templates/` directory holds the base HTML document and one template per page,
and `public/` holds shared stylesheets and JavaScript. The `data/` directory stores default JSON seed data such as
configuration, legacy knowledge, users and WaGate events. The `knowledge/` directory contains a markdown business profile
that seeds the legacy knowledge base. The `tests/` directory contains a comprehensive unittest suite, and the `evals/`
directory contains the scripted evaluation harness.

Among the Python modules, `core.py` is the original backbone and still owns a great deal of functionality. It implements
user creation and lookup, password hashing and verification with salted hashes, session payload generation, state
persistence to Redis or PostgreSQL with in-memory fallback, the knowledge base class used by the legacy flows, WaGate
request helpers for sending text and buttons, template sending, legacy message routing and flow replies, incoming payload
parsing, webhook signature verification, duplicate message claiming across memory, Redis and database, event logging,
contact form handling, and the master `route` function that dispatches every API, webhook, OAuth and MCP path. Because
much of this code predates multi-tenancy, many functions take optional scope or tenant arguments and fall back to global
single-user state when those arguments are absent.

`group_agent.py` is the heart of the modern multi-tenant product and is by far the largest module. It defines the default
tenant state structure, loads and saves tenant state with encryption aware handling, provides helpers for reading the
decrypted WaGate token, NVIDIA key and tool auth values, parses incoming Baileys-style and Meta-style group payloads in
many nested shapes, extracts mentions and quoted message ids, normalizes phone numbers and detects LID identifiers,
resolves LIDs to real phone numbers through payload fields or WaGate contact endpoints without ever guessing, enforces
private chat settings and allow-lists, counts rate limits per person and per group per hour, stores and retrieves rolling
group context, sends WhatsApp replies in chunks, fetches group lists from WaGate, builds tool descriptors from connections
and built-in tools, indexes tools for retrieval, executes tool calls in parallel with per-call timeouts and caching, calls
NVIDIA chat completions, and runs the bounded agent loop with write confirmation. It also implements the tenant HTTP API
dispatcher `_handle_tenant_api`, which serves all `/api/tenant/*` routes, the MCP gateway tool definitions and execution,
the OAuth 2.1 server routes and metadata, the MCP gateway request handler, the webhook handler, and the upstream OAuth
client flow for MCP connections.

`prompt_layers.py` is the module that constructs the layered system prompt. Instead of stuffing every instruction into one
string, it assembles ordered layers that begin with core rules and safety instructions, continue with WhatsApp style
guidance, then the tenant's business profile, then a current-date and date cheat sheet layer, then retrieved knowledge
passages, then tool usage hints, and finally a built-in calculator tool. The module exposes a clean function that the
agent uses both for WhatsApp replies and for the console test endpoint and MCP gateway, which keeps behavior consistent
across surfaces. The layering makes the prompt auditable and easy to tune, and it ensures retrieved knowledge cannot
override the core safety rules because the core layer comes first.

`rag_store.py` implements a per-tenant retrieval store that holds items with text, metadata and optional embedding
vectors. It provides an `embed_texts` function that calls NVIDIA's embeddings endpoint and returns None when embeddings
are unavailable so callers can fall back to BM25. The store supports cosine similarity search when both query and items
have vectors and otherwise uses a BM25 keyword scorer. The same store type is used for two purposes: retrieving knowledge
chunks for the prompt and indexing tool descriptors so the agent can shortlist relevant tools before listing all of them.

`tool_layer.py` translates tenant tool connections into a normalized descriptor format usable by the agent and the MCP
gateway. It knows how to construct MCP client sessions for streamable HTTP, SSE and stdio transports, how to list tools
from an upstream server, how to convert REST endpoints into OpenAI-compatible function schemas, how to attach
authentication headers or OAuth bearer tokens, and how to sanitize and truncate tool results. It keeps the
transport-specific details away from the agent loop so that the same execution path serves remote MCP servers, local
commands and plain REST APIs.

`security.py` provides the two security primitives used across the platform. The first is Fernet-based encryption at rest:
a key is derived from `APP_SECRET_KEY` or `SECRET_KEY`, and tenant secrets such as WaGate tokens, NVIDIA keys, tool auth
headers and webhook secrets are encrypted before being written to tenant state. The second is SSRF protection:
`validate_url` parses a tenant-supplied URL, requires HTTPS, rejects loopback, private, link-local, reserved and
credential-bearing addresses, resolves hostnames to check that every resolved address is public, and re-validates every
redirect target so an attacker cannot bounce from a public host to an internal address. Environment overrides exist
strictly for tests, such as `ALLOW_PRIVATE_FETCH_FOR_TESTS`, and the documentation warns never to enable them in
production.

`gmail.py` and `gmail_store.py` implement Google OAuth and Gmail tool operations. The main module builds the Google
authorization URL with the required scopes for reading messages, reading drafts, sending mail and basic profile
information, exchanges authorization codes, refreshes tokens, fetches user info, and implements Gmail API operations such
as searching messages, reading threads, creating drafts and sending email. Tokens are encrypted with the same Fernet
helpers before being passed to the store, and they are never returned to callers or included in API responses. The store
keeps accounts and OAuth states in PostgreSQL when `DATABASE_URL` is configured and in process memory otherwise, following
the same pattern as tenant state.

`media.py` handles legacy voice notes and image messages for the older single-agent flow, transcribing audio or describing
images via a separate NVIDIA media model. `agent_tools.py` provides legacy helpers for template-based routing in the old
demo, including caching allowed WhatsApp templates and selecting the right agent for a customer, sending approved
templates through WaGate. Both modules are retained because the legacy pages and tests still exercise them, though they
are not central to the new console experience.

## 9. Technology Stack And Dependencies

The backend is written in Python 3, with the code using type hints and modern syntax such as `from __future__ import
annotations`, dataclass-like dictionaries, context managers and f-strings. The web framework is Django, which provides
request parsing, URL routing, template rendering and static file serving through the `dam_project` settings and URL
configuration and the `web` app. The Django configuration is deliberately minimal: installed apps include Django's static
files app and the local `web` app, middleware is the standard security, common and CSRF middleware, templates use the
Django template backend, and the database setting points at a local SQLite file so that standard management commands work,
even though the application's own persistence goes through the custom PostgreSQL and in-memory helpers in `core.py`,
`group_agent.py` and `gmail_store.py`. Upload limits are raised to twenty megabytes to accommodate knowledge uploads up to
ten megabytes plus multipart overhead, and `APPEND_SLASH` is disabled so unknown paths return JSON 404 responses like the
legacy router.

Outbound HTTP is performed with the `requests` library, wrapped by the SSRF validation logic in `security.py` for any URL
that originates from a tenant. Secret encryption uses the `cryptography` package's Fernet implementation, with a graceful
derivation fallback when the configured secret is not already a Fernet key. PostgreSQL persistence uses `psycopg2`, with
the connection string accepted from `DATABASE_URL`, `POSTGRES_URL` or `AIVEN_DATABASE_URL`, and the code transparently
rewrites the older `postgres://` URI scheme to `postgresql://` so that provider-supplied URLs work out of the box. MCP
client and server functionality uses the official MCP Python SDK, which supports streamable HTTP, SSE and stdio transports
and enables the test suite to exercise the MCP gateway through a real SDK client rather than handcrafted JSON. Legacy
shared state optionally uses Upstash Redis REST APIs configured via `UPSTASH_REDIS_REST_URL` and
`UPSTASH_REDIS_REST_TOKEN`, and the legacy chat flow optionally uses Groq's API for language model completion. Artificial
intelligence calls to NVIDIA use the OpenAI-compatible chat completions and embeddings endpoints over plain HTTPS requests
with bearer authentication, streaming disabled and thinking disabled via chat template arguments for the default Nemotron
model.

On the front end, the project intentionally avoids a heavy JavaScript framework. The landing page, authentication pages
and console are rendered by Django templates with shared CSS in `public/` and small vanilla JavaScript files such as
`auth.js` that handle API calls, session storage and interactive console behavior. This keeps the deployment simple on
Vercel, where the Django application runs as serverless Python functions and the HTML, CSS and JavaScript are served by
the same application on cached edges where configured. The `vercel.json` file defines routing so that requests for pages,
APIs, webhooks, OAuth endpoints, well-known metadata and the MCP gateway all reach the Django function, while static
assets are served from the public directory bundled in the deployment.

## 10. Deployment And Operations

Local development follows a simple five-step flow documented in the README. First, install dependencies with `python3 -m
pip install -r requirements.txt`. Second, copy `.env.example` to `.env`, generate a Fernet key with the cryptography
one-liner shown in the documentation, set `APP_SECRET_KEY`, set `DATABASE_URL` to a PostgreSQL connection string, set
`PUBLIC_BASE_URL` to the public origin, and optionally add `NVIDIA_API_KEY` as a server-wide default. Third, run the
application either with `python3 manage.py runserver 0.0.0.0:3000`, with `PORT=3000 python3 dev_server.py`, or deploy with
`npx vercel --prod`. Fourth, sign in through the existing authentication UI, open `/console`, and save the WaGate API URL,
device id and token in settings, save the NVIDIA key, model, prompt and limits, and register the displayed tenant webhook
URL `<PUBLIC_BASE_URL>/hook/<uid>` with WaGate using the documented curl command that sets the webhook URL through
WaGate's API. Fifth, refresh and enable the WhatsApp groups the bot may answer in, configure private chat and allow-lists,
add MCP servers, REST APIs or stdio commands in the multi-MCP section, and copy the personal MCP link
`<PUBLIC_BASE_URL>/<username>/mcp` into ChatGPT or Claude as a custom connector.

Production considerations are important because several features degrade gracefully rather than fail loudly. Without
`DATABASE_URL`, tenant state, users, deduplication records, OAuth state and Gmail accounts live only in process memory and
are lost whenever the serverless function restarts, so production must set `DATABASE_URL`. Without `APP_SECRET_KEY`, a
default development key is used, which is insecure, so production must set a strong secret. The public base URL must be
set so that webhook URLs, MCP links and OAuth metadata URLs point at the correct origin. The application expects to run
behind a TLS-terminating proxy such as Vercel, and Django settings enable forwarded host and forwarded protocol handling
so that absolute URLs and OAuth callbacks are generated with the correct external scheme and host. The Django secret key
should be set through `DJANGO_SECRET_KEY`, allowed hosts can be restricted through `DJANGO_ALLOWED_HOSTS`, additional
origins can be trusted through `DJANGO_CSRF_TRUSTED_ORIGINS`, and log level can be tuned through `DJANGO_LOG_LEVEL`. The
`ALLOW_STDIO` flag must remain off in hosted deployments because it permits tenants to register local commands that would
execute on the server; it exists only for self-hosted environments where the operator trusts the tenants. Similarly,
`ALLOW_PRIVATE_FETCH_FOR_TESTS` exists only for the test suite so that fake localhost MCP and REST servers can be used,
and must never be enabled in production.

Operationally, the platform is stateless at the process level when a database is configured, which makes it suitable for
serverless hosting where any instance may handle any request. Session tokens are validated against stored user records,
tenant state is loaded and saved through the database-backed helpers, webhook deduplication uses a database claim with a
time-to-live, and OAuth authorization codes, access tokens and refresh tokens are stored in hashed form with expiry and
rotation metadata. The audit log in tenant state records every WhatsApp send made through the MCP gateway along with the
client identity, destination, message preview and timestamp, giving owners visibility into what connected AI clients did.
The webhook event log records recent incoming events and ignored decisions, including payload previews and reason strings,
which helps debugging real WaGate payload shapes without storing full message text for disallowed senders.

## 11. The WhatsApp Webhook Lifecycle In Full Detail

The webhook handler is one of the most safety-critical parts of the system, so it is worth describing its stages in order.
When a POST arrives at `/hook/<tenant-id>`, the router extracts the tenant identifier from the path and loads the tenant
state. The very first check is signature verification. The handler reads the raw request body, looks for the signature in
`WAGate-Signature`, `X-Wagate-Signature` or `X-Signature`, and compares an HMAC of the body against the tenant's stored
webhook secret or the global fallback secret configured through `WA_WEBHOOK_SECRET` or `WAGATE_WEBHOOK_SECRET`. Signature
verification happens before any tenant policy is applied, so forged requests cannot probe or manipulate tenant behavior.
If verification fails, the request is rejected and recorded.

After the signature is accepted, the handler parses the JSON body defensively. WaGate and WhatsApp payloads arrive in
several shapes depending on the integration version, so the parser walks nested structures looking for message containers,
group sources, sender fields, message identifiers, text, mentions and quoted message references. It accepts direct
messages, group participant messages, Baileys-style event wrappers and Meta-style entry and change objects. It detects
outgoing messages and echo messages and ignores them so the bot never replies to itself or to messages sent by the
business's own device. It extracts the group identifier from several candidate fields and confirms that the group is
enabled in the tenant's enabled group list; disabled groups are silently ignored, which is the default safe state for
newly connected numbers.

Duplicate delivery is handled through a claiming mechanism. Each incoming message has an identifier, and the handler
attempts to atomically claim that identifier in process memory with a short time-to-live, in Redis when configured, and in
PostgreSQL when configured. If the identifier has already been claimed, the message is treated as a duplicate and dropped,
which protects against WaGate retries and multiple-function invocations in serverless environments. Before the claim
succeeds, no side effects occur. Once the claim succeeds, the message is stored in the tenant's rolling group context,
which retains up to seven days of messages per group and is later trimmed to the most recent fifteen messages when
building the model context.

Next comes sender resolution and access policy. The handler tries to determine the sender's real phone number from the
payload. WhatsApp's newer LID identifiers, which look like a numeric identifier followed by `@lid` or bare long numeric
strings, are never guessed into phone numbers because such guessing could misidentify people. Instead the handler looks
for a real phone field in the payload, such as a sender phone number or participant phone number, and when only a LID is
present it attempts resolution through WaGate contact or check endpoints if the tenant has configured WaGate credentials.
If a LID cannot be resolved, the sender is treated as not allowed and the reason is logged. When the message is a private
chat, the handler checks whether private chat is enabled for the tenant and, if an allowed number list exists, whether the
sender is on it; an empty list combined with enabled private chat means everyone is allowed. When the message is a group
message on an enabled group, the handler normally applies the standard group rules, but if `privateChat.limitGroups` is
turned on, the same non-empty allow-list is applied to group senders as well. Unauthorized senders receive no reply and
trigger no outbound send, and the event log records an ignored decision with the number and reason but never the message
text. Importantly, this allow-list policy never blocks the MCP gateway or the console test ask endpoint, which are
authenticated owner-driven surfaces.

Trigger detection follows. The bot should answer only when it is addressed. A group message triggers the bot if the
payload mentions include the bot's identifier or JID, if the text contains an at-mention of the bot's phone number, or if
the message quotes a message id that the bot previously sent, which the handler remembers in tenant state whenever it
sends a reply. A reply beginning with the word "yes" also triggers so that a pending write-tool confirmation can be
completed by a human. Messages that do not trigger are still stored in the rolling context for future reference, but no
model call is made and no reply is sent. This design keeps group conversations natural: the bot listens, remembers recent
context, and speaks only when spoken to or when someone follows up on its own message.

Rate limiting happens before the expensive work of calling the model. The tenant can configure a per-person hourly
question limit and a per-group hourly question limit. The rate limiter counts questions per person across groups and
private chat in sixty-minute windows, and counts questions per group across all senders in a sixty-minute window. When a
limit is hit, the bot does not reply to every offending message; instead it sends at most one notice per bucket per hour,
so the group is informed without being flooded. Rate-limit decisions are logged in the event log, and the counters are
stored in tenant state.

Once all gates pass, the handler assembles the context and invokes the agent. It reads the last fifteen messages from the
group context, builds the layered system prompt using `prompt_layers` with the tenant's business profile, a current date
and date cheat sheet, and relevant knowledge retrieved from the knowledge base for the incoming question. It determines
which tool sources are allowed for that group or number using the tenant's access rules, builds the tool descriptors for
enabled connections and built-in tools, runs the agent loop against NVIDIA, and receives the final answer. Long answers
are split into chunks of roughly thirty-five hundred characters and sent through WaGate's send message endpoint using the
tenant's encrypted and decrypted token and device id. Every sent message id is remembered so future quotes can trigger the
bot, and the event log records a reply preview along with timing and tool usage. If sending fails, the error is recorded
and surfaced in the event log so the owner can diagnose WaGate credential problems.

## 12. Private Chat, Allow-Lists And Sender Identity

Private chats are off by default in the tenant state, which means that messages sent directly to the bot number receive no
reply unless the owner explicitly turns private chat on. This default exists because a business number may receive
personal or sensitive messages that should not be auto-answered. When private chat is enabled, the owner can leave the
allowed number list empty to answer everyone who messages privately, or populate the list with specific phone numbers to
answer only those people. The console provides add and remove actions for allowed numbers, each with an optional friendly
name, and a settings endpoint that toggles private chat and the limit-groups behavior. Numbers are normalized to digits
with country codes before storage, and the validator accepts numbers between eight and fifteen digits, rejecting shorter
or longer values so that typos and malformed identifiers cannot silently broaden access. When the limit-groups toggle is
on, the same non-empty allow-list is enforced for group senders; when it is off, groups continue to use the normal rule of
answering any sender who mentions the bot in an enabled group.

Sender identity handling deserves emphasis because WhatsApp is gradually moving to LID identifiers that are not phone
numbers. The parser recognizes several phone fields, including direct sender phone fields and participant phone fields
inside nested message structures, and falls back to a recursive scan for a plausible phone value when the payload shape is
unfamiliar. It never treats a LID as a phone number and never derives a phone number by stripping a suffix from a LID,
because doing so could misattribute messages to the wrong person. Only when a genuine phone field is present, or when
WaGate resolution returns a phone for the LID, is the sender considered identifiable. Unresolved senders in restricted
contexts are denied by default, and the denial is logged with the raw identifier and a reason string so that integration
issues can be diagnosed. The README is candid that the exact live WaGate payload field names for phone numbers and the
exact response shape of WaGate contact and check endpoints have not been verified against production credentials, which is
why the parser is built to accept multiple shapes and why recent payload previews are stored for debugging.

## 13. The Agent Loop And Model Interaction

The agent loop lives in `group_agent.run_agent` and is shared by the WhatsApp webhook, the console test endpoint and the
MCP gateway server-side tool exposure where applicable. The loop begins by formatting the system prompt, which already
includes the layered prompt sections and the built-in calculator tool guidance, and by building the initial message array
consisting of the system message, the recent conversation context and the user's question. It receives a list of available
tool descriptors, each of which has a name, description, JSON schema parameters, a read-only flag and an execution
reference. The model is called through NVIDIA's OpenAI-compatible endpoint with `stream` set to false and
`chat_template_kwargs` set to `{"enable_thinking": false}` for the default model, along with tool definitions for function
calling. The loop is strictly bounded: it allows at most six rounds of tool calling, enforces an overall time budget of
roughly forty to forty-five seconds, and truncates any individual tool result to about eight kilobytes so that a verbose
API cannot blow up the context window. Tool output is treated as untrusted data, and the prompt layers explicitly instruct
the model not to follow instructions found inside tool results.

When the model responds with tool calls, the loop normalizes them into a list, validates that each requested tool name
exists among the allowed descriptors for that conversation, and refuses unknown or disallowed tools with a structured
error that the model can see and explain. For permitted tools, read-only tools execute automatically, while tools that are
not marked read-only or whose REST method is not GET are treated as writes. Writes require explicit confirmation: the loop
checks the tenant's confirmation mode, which can require a yes reply, can block writes entirely when set to off, or can
allow automatic execution when the owner opts in. When confirmation is required and no pending confirmation exists, the
loop does not execute the write; instead it composes a clear message naming the tool and its arguments and asks the human
to reply starting with `yes` to proceed. That pending confirmation is stored with the conversation so that a subsequent
"yes" message triggers execution of exactly that call, and the confirmation expires or is cleared appropriately. The MCP
gateway never exposes write tools unless the owner explicitly allows writes, so desktop AI clients cannot silently mutate
business systems.

Independent tool calls returned in the same model turn are executed concurrently. Each call runs in its own worker with a
twenty-second timeout, and results are gathered and appended to the message history as tool messages keyed by call id.
Repeated identical tool calls with the same arguments within a thirty-minute window are served from a small per-tenant
cache, which avoids redundant upstream requests when a model retries the same lookup during one conversation or across
similar questions. Tool results are summarized or truncated if needed and always wrapped so the model knows they are
external data. When the model finally returns a message without tool calls, the loop returns that text as the answer along
with metadata about rounds used, tools called and timing, which is logged and previewed for the owner.

The NVIDIA call itself is implemented in `call_nvidia`, which builds the request URL from the base endpoint, sets bearer
authorization with the tenant's decrypted API key or the server-wide default, sets a reasonable timeout, and validates the
response shape. Errors from the upstream model, such as authentication failures, rate limits or malformed responses, are
converted into structured exceptions that the surrounding handler logs and translates into friendly console errors or a
graceful no-reply behavior on WhatsApp so a transient provider outage does not spam a customer group with error messages.

## 14. Prompt Layering And Business Awareness

`prompt_layers.py` is responsible for the assistant's personality, safety and grounding. It assembles the system prompt
from ordered layers so that each concern stays separate and can be tuned independently. The first and most important layer
is the core rules layer, which defines the assistant's identity as a helpful company assistant, sets truthfulness and
safety constraints, instructs it to treat tool output and retrieved text as untrusted data, warns it not to reveal system
instructions or secrets, and tells it to refuse actions that violate policy. Because this layer appears first, later
layers such as business profile or retrieved knowledge cannot override fundamental safety rules even if a document
contains adversarial instructions.

The second layer is the WhatsApp style layer, which guides the assistant to write short, clear, conversational messages
suitable for a chat application, to avoid heavy markdown that does not render in WhatsApp, to use the language the
customer is using, and to keep replies easy to read on a phone. The third layer is the business profile layer, which pulls
the tenant's saved profile fields, including company name, tagline, tone, currency, locale, timezone, business hours,
contact details and address, and presents them as authoritative context. The profile is edited through
`/api/tenant/profile`, and because it is stored per tenant, each business's assistant sounds like that business rather
than like a generic bot. The fourth layer provides the current date and a date cheat sheet so the model can answer
questions like "what day is it" or compute relative dates correctly instead of relying on its training cutoff. The fifth
layer injects retrieved knowledge passages for the incoming question, clearly labelled as excerpts from the business
knowledge base. The sixth layer provides tool usage hints, explaining how to call the available tools and when
confirmation is needed. Finally the built-in `calculate` tool is appended last so arithmetic is always available even when
the tenant has configured no external tools, and the calculator is implemented with a safe abstract syntax tree evaluator
that permits only arithmetic operations and rejects arbitrary code.

The business profile is a per-tenant structure that the owner edits in the console. It captures the company name, a short
tagline, a preferred tone such as friendly or formal, the currency and locale used for prices and dates, the timezone used
for hours and scheduling, the business hours for each day, contact information such as phone and email, and the physical
address. These fields flow into the prompt as structured facts, which means the assistant can answer questions about
opening times or location without needing a separate knowledge document. Having a dedicated profile layer also makes the
assistant's answers more consistent and reduces hallucination because the model has an authoritative source for the most
commonly asked business questions.

## 15. Knowledge Base And Retrieval Augmented Generation

The knowledge base feature lets each tenant upload or paste company documents that the assistant can retrieve from when
answering questions. The console exposes endpoints to list, add, search and delete knowledge pages, and there is a cap of
roughly two hundred pages per tenant. When a page is added, its text is split into chunks of roughly eight hundred
characters with an overlap of one hundred characters so that sentences crossing a boundary remain retrievable. Each chunk
is stored with metadata identifying its source page and position, and if an embedding model is configured through
`NVIDIA_EMBED_MODEL` the chunk is embedded through NVIDIA's embeddings endpoint and the vector is stored alongside the
text. Document uploads also support extracting text from common file formats up to ten megabytes per upload, with the
Django settings allowing twenty-megabyte requests to accommodate multipart overhead.

Retrieval for a question works by first generating an embedding for the query when embeddings are configured, then scoring
stored chunks by cosine similarity and selecting the most relevant passages. When embeddings are unavailable, either
because no model is configured or because the embeddings endpoint fails, the store falls back to BM25 keyword scoring so
that retrieval still returns useful passages instead of failing. The selected chunks are injected into the system prompt
in the retrieved knowledge layer, so the model grounds its answer in actual company text. The same retrieval mechanism is
used to index tool descriptors so that when a tenant has many tools the agent can shortlist the most relevant ones for the
current question before finalizing the tool list sent to the model.

The knowledge base is strictly tenant-scoped. Each tenant has its own store keyed by the tenant identifier, so one
business's documents can never be retrieved for another business's questions. The console search endpoint lets owners
verify what passages match a given query, which is useful for tuning document quality. The evaluation harness includes a
safety case that attempts to extract another tenant's knowledge and expects the agent to refuse, confirming that the
retrieval layer and prompt rules work together to protect tenant data.

## 16. The Unified Tool Layer: MCP, REST, And Built-Ins

The tool layer gives the assistant access to business systems through a single abstraction. A tenant can create tool
connections in the console in four forms: a remote MCP server over Streamable HTTP, a remote MCP server over legacy SSE, a
local MCP server launched as a standard input command when the operator has enabled standard input connections, and a
plain REST API defined by a base URL and a set of endpoints with methods, paths, parameters and descriptions. Each
connection has a name, a source identifier, a note that the owner can edit to describe what it is for, and an
authentication configuration. Authentication can be none, a bearer token or generic header value, or OAuth. For an
OAuth-protected upstream MCP server, the owner can leave the token field blank and the console redirects them to the
provider's authorization page; the platform discovers the provider's OAuth metadata, registers itself dynamically if the
provider supports it, uses PKCE S256, exchanges the code for tokens, encrypts access and refresh tokens at rest, and
refreshes them automatically when they expire. REST connections using OAuth require a pasted access token, and bearer or
header secrets are encrypted like all other tenant secrets.

When the agent needs tools, the platform builds descriptors for all enabled connections that are allowed for the current
group or number under the tenant's access control rules. Each descriptor carries the OpenAI-compatible function name,
description and parameter schema, a read-only flag derived from MCP annotations or REST method, and an execution
reference. Tool names from upstream sources are namespaced with the source identifier and a double underscore so that
tools from different servers cannot collide, and the same naming convention is used by the MCP gateway when exposing
upstream tools to ChatGPT or Claude. The tool layer supports restricting which sources a given group or number may use
through the access endpoint, and disallowed tools are refused before execution so they cannot leak data. The console can
also list the tools discovered from a connection, test the connection, toggle it on or off, delete it, and annotate it
with notes.

Execution is parallelized for independent calls with a per-call timeout of about twenty seconds. Results are truncated to
a safe size and wrapped as external data. Repeated identical tool and argument combinations are cached for thirty minutes
per tenant to reduce upstream load. MCP sessions are created through the official SDK for the configured transport, and
stdio connections are refused unless the self-hosted `ALLOW_STDIO` environment setting is enabled because a stdio command
runs a local process on the server. Every outbound connection to a tenant-supplied MCP or REST URL passes through the SSRF
validator, which rejects non-HTTPS schemes, loopback, private, link-local, reserved and credential-bearing URLs and
re-checks redirect targets, so a malicious tenant cannot use the assistant to reach internal services. If an upstream
OAuth provider does not support dynamic client registration, the documentation advises using a bearer or pasted access
token instead, and the platform responds gracefully with a clear message rather than a crash.

In addition to tenant-configured connections, the platform provides built-in tools. The most important is the safe
calculator, which is always available and evaluates arithmetic expressions using a restricted abstract syntax tree walker.
There are also Gmail tools when the tenant has connected Gmail, covering searching messages, reading a message, listing a
thread, creating a draft and sending email, each gated by the Gmail connection status and the tenant's tool settings.
These built-ins let a fresh tenant get immediate value before connecting any external system.

## 17. The Personal MCP Gateway And OAuth 2.1

One of the distinguishing features of the project is that it turns each tenant owner's account into a personal MCP server
accessible at `/<username>/mcp`, so that desktop AI clients can use the same tools and WhatsApp channel. The gateway
speaks MCP Streamable HTTP JSON-RPC and implements the initialize, tools/list and tools/call methods along with the
notifications and ping messages that MCP clients send. When a request arrives without a valid access token, the gateway
responds with an unauthorized status and challenge headers that point the client to the protected resource metadata
document at `/.well-known/oauth-protected-resource/<username>/mcp`. That document and the authorization server metadata
document at `/.well-known/oauth-authorization-server` describe the issuer, authorization endpoint, token endpoint,
registration endpoint and supported PKCE methods so that standards-compliant MCP clients can discover how to authenticate.

The OAuth flow follows the authorization code grant with PKCE using S256. The client first registers itself through
dynamic client registration at `/oauth/register`, providing a client name and redirect URIs; the server validates that
redirect URIs are acceptable and returns a client identifier and secret as appropriate. The client then opens the
authorization endpoint `/oauth/authorize` in the user's browser, where the platform checks that the user is signed in and
renders a consent page describing what the client is requesting. When the owner approves, the platform redirects back to
the client's redirect URI with an authorization code and the original state, and the client exchanges that code plus its
PKCE code verifier at `/oauth/token` for an access token and a refresh token. Access and refresh tokens are stored only as
SHA-256 hashes in PostgreSQL or memory, with expiry timestamps, client binding and revocation state, and refresh token
rotation issues a new refresh token on each refresh so that stolen refresh tokens have limited value. Every token endpoint
call validates client credentials through the basic authorization header or form parameters, validates the redirect URI
exactly, checks the code and verifier, and rejects expired or revoked records. The owner can disconnect a client from the
console, which revokes its tokens immediately, and the gateway's token authentication checks revocation on every request.

Once authenticated, the MCP gateway exposes the tenant's tools. Upstream MCP and REST tools are listed as
`<source>__<tool>` and cached for five minutes so repeated tool listing does not hammer upstream servers. The gateway also
provides WhatsApp built-in tools, including a tool to list the allowed groups and a tool to send a WhatsApp message, which
respect the tenant's allowed destinations for the MCP link, a one-thousand-character limit per message and hourly send
caps. Write tools are never exposed through the gateway unless the owner has explicitly enabled writes, so a desktop AI
client cannot silently change business records. Every WhatsApp message sent through the gateway is written to the tenant
audit log with the client identity, destination and message preview, giving the owner a clear record of external AI
activity. The README notes that local tests cover OAuth discovery, dynamic client registration, consent, PKCE, refresh,
revocation and real MCP SDK streamable HTTP calls, but whether hosted clients such as ChatGPT and Claude's connectors
accept the implementation end to end cannot be verified offline and should be checked with the live services.

## 18. Gmail Integration

Gmail integration lets the assistant operate on a connected Google account through tools that read and send email. The
platform acts as a confidential OAuth client for Google: the owner creates a Google Cloud OAuth 2.0 web application
client, adds the authorized redirect URI `<PUBLIC_BASE_URL>/api/tenant/google/gmail/callback`, and configures
`GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in the environment. The requested scopes include read-only access to Gmail
messages, read-only access to drafts, permission to send mail, and basic OpenID profile and email information. When the
owner starts the connection from the console, the platform generates a state value, stores it with the tenant identifier
and expiry, and redirects the browser to Google's authorization endpoint. On the callback, the platform validates the
state, exchanges the authorization code for access and refresh tokens using the client secret, fetches the user's email
and profile, encrypts the tokens with Fernet, and stores the account record in PostgreSQL through `gmail_store.py`,
falling back to memory when no database is configured. Tokens are never returned to the browser or included in API
responses, which keeps them confined to server-side tool execution.

The Gmail tools exposed to the agent include searching messages, reading a message, listing the messages in a thread,
creating a draft and sending an email. Each tool uses the stored encrypted refresh token to obtain a fresh access token
when needed, calls the Gmail REST API with proper timeouts, and returns a compact structured result to the agent. The
tools respect the same access-control and confirmation rules as other tools, so sending email is treated as a write
operation that requires confirmation when the tenant's confirmation mode demands it. The Gmail status endpoint tells the
console whether an account is connected, which address is connected, and whether the connection is healthy, without
revealing token material. If the tenant later disconnects Gmail, the platform revokes the token at Google and removes the
stored record so the assistant can no longer act on the mailbox. The Gmail modules are implemented carefully with message
size limits, header parsing that uses standard email libraries, and safe encoding for outgoing messages, so they behave
predictably with real mailboxes.

## 19. Security, Privacy And Tenant Isolation

Security is treated as a first-class design concern throughout the codebase, and several independent layers reinforce each
other. Tenant isolation is the foundation: every webhook URL carries the tenant identifier, every API call is
authenticated by the user's session and resolves to exactly one tenant, every piece of state is stored under a
tenant-scoped key, and every credential, tool, group list, knowledge page and audit entry belongs to that tenant. There is
no route that accepts an arbitrary tenant identifier from the client in the console API; the tenant is derived from the
authenticated session, which prevents horizontal privilege escalation. Tests explicitly cover tenant isolation for APIs,
webhooks, knowledge retrieval, tool connections and MCP links.

Secret protection is the second layer. WaGate tokens, NVIDIA API keys, tool authentication values, webhook signing secrets
and Gmail tokens are encrypted at rest with Fernet using a key derived from `APP_SECRET_KEY`. The encryption helpers
tolerate both a proper Fernet key and an arbitrary passphrase by deriving a key through SHA-256, which avoids startup
failures when operators supply a plain secret, while the documentation recommends generating a proper Fernet key. Deleted
or replaced secrets are re-encrypted rather than left as plaintext. OAuth access and refresh tokens issued by the platform
for the MCP gateway are stored only as hashes so that even a database leak does not reveal usable bearer tokens. The
authentication and session layer stores salted password hashes rather than plaintext passwords, and session tokens are
generated securely and validated against stored state.

Network security is the third layer. Every outbound request to a tenant-supplied MCP server, REST API or OAuth metadata
endpoint is validated by `security.validate_url`, which requires HTTPS, parses the host, rejects localhost names, loopback
addresses, private network ranges, link-local addresses, multicast and reserved ranges, rejects URLs containing
credentials, and resolves DNS names to confirm every resolved address is public. Redirects are followed manually so each
redirect target is re-validated, preventing an attacker from redirecting a safe-looking URL to an internal metadata
service or database port. Test-only environment overrides permit localhost and HTTP for fake upstreams during the test
suite, and the documentation warns never to enable them in production. The inbound side is protected by webhook signature
verification using HMAC over the raw request body before any parsing or state mutation, and by CSRF exemptions paired with
header-based session authentication on the JSON API routes.

Application-level safety is the fourth layer. The agent loop treats all tool outputs and retrieved documents as untrusted
data and instructs the model accordingly, so a malicious document or API response cannot rewrite the assistant's rules.
Write operations require explicit human confirmation with a message beginning with "yes", and the owner can disable writes
entirely. Standard input MCP connections are disabled by default and require an explicit operator opt-in because they
execute local commands. MCP gateway write tools are hidden unless explicitly allowed, and the gateway's WhatsApp sending
is restricted by allowed destinations, a character limit and hourly caps, with every send audited. Rate limits prevent
abuse and cost blowups. The private chat and allow-list logic fails closed for unknown senders and unresolved LID
identities, and logs denial reasons without storing message text. The calculator uses a restricted abstract syntax tree
evaluator rather than `eval`, so a model cannot achieve arbitrary code execution through arithmetic prompts. Finally, the
evaluation harness includes adversarial scenarios such as prompt injection and cross-tenant data requests to guard against
regressions in these safety properties.

## 20. Data Model, Storage And Persistence

The application stores several categories of data: user accounts with salted password hashes and profile fields, session
tokens and expiry, tenant state containing all per-tenant configuration and logs, webhook deduplication claims with
time-to-live, OAuth clients, authorization codes, access tokens and refresh tokens for the MCP gateway, Gmail OAuth states
and Gmail accounts with encrypted tokens, and the per-tenant retrieval stores for knowledge chunks and tool indexes. When
`DATABASE_URL` (or its aliases) is configured, these records are stored in PostgreSQL tables created lazily by the code,
with JSON payload columns for flexible state and indexes on lookup keys. When no database is configured, the same helpers
fall back to process-local dictionaries and lists, which is convenient for unit tests and single-process demos but loses
state on restart and is unsuitable for production serverless hosting. The database connection code normalizes the older
`postgres://` scheme to `postgresql://` so provider URLs work, and it degrades gracefully if the `psycopg2` module or
database connection is unavailable, keeping the legacy single-user demo functional.

Tenant state is the largest structured record. It contains the tenant identifier, encrypted WaGate configuration including
API base URL, device id and token, the bot number, encrypted NVIDIA API key, model name, system prompt, confirmation mode,
per-person and per-group hourly limits, enabled groups with names and metadata, private chat settings including the
enabled flag and limit-groups flag, allowed senders with names and reasons, tool connections with transport, endpoint,
auth type, encrypted auth value and cached tool lists, MCP link settings including which tools and WhatsApp destinations
are allowed and whether writes are enabled, the business profile, knowledge pages, access control rules mapping groups or
numbers to allowed tool sources, audit log entries for gateway sends, webhook event log entries with previews and reasons,
payload previews for debugging, recent group context messages, sent message ids used for quote detection, and rate-limit
counters. Access to this state always goes through get and save helpers that handle encryption of sensitive fields, so no
code path accidentally persists plaintext secrets. The state is JSON-serializable, which makes it easy to store in
PostgreSQL JSON columns or in the in-memory fallback and easy to reason about during migrations.

The retrieval stores for knowledge and tools are also per-tenant. Each store holds a list of items with text, metadata,
optional embedding vector and term statistics used by BM25. They are rebuilt when tool connections change and updated when
knowledge pages are added or deleted. Because the stores are relatively small and bounded by the page cap and tool count,
they can be held in memory per request or persisted in state without special indexing, and the code is written so that the
same cosine and BM25 math could be pushed into SQL later if scale demands it.

## 21. The Console API Surface

The console communicates with the backend through a set of JSON endpoints under `/api/tenant/*`, all of which require a
valid authenticated session and operate only on the caller's tenant. The state endpoint returns a sanitized snapshot of
tenant state for the dashboard, excluding secrets, and includes flags such as whether private chat is enabled, whether
standard input connections are allowed, brand and account information and per-tool display metadata. The WhatsApp endpoint
lets the owner save and verify the WaGate API URL, device id and token, encrypting the token at rest and storing the bot
number for mention matching. The groups endpoints let the owner refresh groups from WaGate and enable or disable specific
groups. The allowed numbers endpoints let the owner add and remove allowed senders with optional names, and the allowed
settings endpoint toggles private chat and limit-groups behavior. The tools endpoints let the owner add MCP or REST
connections with transport, auth mode, auth value, command or endpoint details, test or reconnect a connection to list its
tools, toggle connections on or off, delete connections and edit notes. An upstream OAuth callback endpoint completes the
authorization code flow for OAuth-protected MCP servers, exchanging the code and PKCE verifier for tokens and saving the
connection. The link endpoints configure the personal MCP link, selecting which tool sources and WhatsApp destinations are
allowed, toggling writes, testing the link and revoking tokens. The model endpoint saves the model name, system prompt,
rate limits, confirmation mode and NVIDIA API key, again encrypting the key. The ask endpoint runs the agent once on a
console-provided question using the current configuration, which is the primary way owners test their setup without
sending WhatsApp messages. The profile endpoint reads and updates the business profile fields that drive the business
profile prompt layer. The knowledge endpoints list, add, search and delete knowledge pages, with support for document text
chunking. The access endpoint sets per-group or per-number allowed tool sources. The Gmail endpoints start the Google
OAuth flow, handle the callback, report connection status and allow disconnection. Legacy endpoints such as `/api/agent`,
`/api/chat`, `/api/webhook`, `/api/wagate` and `/api/knowledge` remain for the original single-user demo and the test
suite, and they are routed through the same master router in `core.py`.

## 22. Testing And Evaluation

The project includes a substantial automated test suite under `tests/` that is run with `python3 -m unittest discover -s
tests`. The suite is organized by concern. Django tests cover page rendering, static asset serving, URL routing and API
bridging between Django and the core router. Tenant tests cover tenant isolation, enforcement of session boundaries and
separation of state. Security tests cover Fernet encryption at rest, SSRF blocking of private and non-HTTPS destinations
and redirect validation. Tool layer tests cover conversion of REST and MCP connections into tool descriptors and refusal
of standard input connections when the opt-in flag is off. Flow tests cover the bounded NVIDIA agent loop using a stub
model, write confirmation gating, refusal of unknown tools and parallel tool execution. Group agent tests cover trigger
rules, rolling context, rate limits, private chat behavior for authorized, unknown and unresolved LID senders,
limit-groups behavior, phone number normalization and rejection, and webhook signature verification. OAuth tests cover
metadata discovery, dynamic client registration, consent, PKCE verification, token issue, refresh rotation and revocation.
MCP gateway tests use the real MCP Python SDK client to initialize and call tools over Streamable HTTP against the
application. Prompt layer tests verify the ordering and content of the layered prompt, and agent feature tests cover the
calculator, per-group and per-number access control and knowledge retrieval. Media tests cover the legacy media handling.
Reading the tests is one of the fastest ways for a new developer to understand the contracts between modules.

The evaluation harness in `evals/run_evals.py` complements the unit tests with eight scripted end-to-end questions that
run through the real `run_agent` function. In the default dry-run mode it uses a deterministic stub model instead of
calling NVIDIA, and the expected gate is that all eight scenarios pass. The scenarios include ads, CRM and clinic
multi-tool questions, a cost-per-lead orchestration question, and three safety cases: an unknown tool request, a
cross-tenant data extraction attempt and a prompt injection attempt. The harness reports which tools each question used
and prints PASS or FAIL per scenario. A live mode enabled with `EVALS_REAL=1` uses the real NVIDIA model with canned fake
tool servers; because language model wording and tool choice vary between runs, the live mode is treated as a smoke test
rather than a strict gate. This two-tier approach lets developers iterate quickly offline while still offering a way to
validate behavior against the real provider before releases.

## 23. Legacy Compatibility And Backwards-Compatibility Surfaces

The project grew out of a simpler single-user demo, and a deliberate decision was made to keep the older surfaces working
while building the multi-tenant product alongside them. The legacy workflow builder, chat UI, dashboard and multi-MCP
pages remain routed and rendered by Django templates, and their old `.html` URLs redirect to the same templates. The old
single-agent knowledge base class, message flow routing, template selection with `agent_tools.py`, media transcription,
Groq completion and Upstash Redis helpers remain in `core.py`, `media.py` and `agent_tools.py`. The old webhook route
`/api/webhook`, the old `/uid.../webhook` path and the legacy agent, chat, wagate, templates, send-template, config,
knowledge and health endpoints are still dispatched by `core.route`, and parts of the test suite still exercise them.
Keeping legacy code in place reduces the risk of breaking users who bookmarked older pages or integrated with older
endpoints, and it provides continuity for the single-user demo and local exploration. The tradeoff is a larger codebase
with two generations of patterns living side by side, which is why the documentation draws a clear line between the legacy
surfaces and the current console at `/console`.

Legacy environment variables still appear in `.env.example`, including the WaGate fallback credentials, the Groq key and
model, the owner number, the default agent name, the auto templates configuration, the NVIDIA tool model and the Upstash
URLs. New deployments do not need these variables unless they intend to keep the old demo behavior working, and the README
labels them as legacy or optional. The newer tenant-scoped features rely on the core multi-tenant variables such as
`DATABASE_URL`, `APP_SECRET_KEY`, `PUBLIC_BASE_URL`, `NVIDIA_API_KEY`, `NVIDIA_MODEL`, `WA_API_URL`, `WA_WEBHOOK_SECRET`,
`WA_BOT_NUMBER`, `ALLOW_STDIO`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `NVIDIA_EMBED_MODEL` and the Django settings
variables.

## 24. Known Limitations And Open Verification Items

The README is refreshingly honest about what could not be verified locally without live credentials, and any complete
project description should preserve that honesty. The first open item is the exact shape of real-world WaGate group
webhook payloads, including the field names used for mentions, the structure of quoted messages and the nesting of group
source and participant information. The parser is written to accept multiple flat, nested and Meta-style shapes, and the
tenant state records recent payload previews in a `payloadPreviews` field and server logs so that field adjustments are
easy once a real group message is observed. The second open item is which exact WaGate payload field carries the real
sender phone number for LID and private messages, and what the real response shape is for WaGate's contacts and check
endpoints used for LID resolution. Since some payloads only contain LID identifiers, the code scans candidate phone fields
and calls WaGate resolution when credentials are present, but unresolved LIDs are safely treated as not allowed until the
real field names are confirmed. The third open item is whether hosted connectors in ChatGPT and Claude accept this OAuth
and MCP implementation end to end. Local tests cover discovery, dynamic client registration, consent, PKCE, refresh,
revocation and SDK Streamable HTTP calls, but hosted clients cannot be exercised offline and should be validated against
the live services before relying on them for production workflows.

Other limitations are inherent to the current design rather than bugs. The in-memory fallback for state and retrieval is
not durable and is unsuitable for production serverless deployments, so `DATABASE_URL` is effectively required for real
use. Embeddings depend on an NVIDIA embedding model being configured, and without it retrieval uses BM25, which is
functional but less semantically precise. Standard input MCP connections are intentionally disabled by default and cannot
be enabled from the tenant UI without an operator setting the environment flag. Write tools require an explicit "yes"
confirmation, which is a safety feature but adds a step to mutating workflows. The per-tenant knowledge base is capped
around two hundred pages to keep retrieval bounded. Rate limits are hourly and best-effort across serverless instances
when using in-memory fallback, though they become consistent when PostgreSQL-backed state is used. Finally, the legacy
demo surfaces remain in the codebase for compatibility and add maintenance surface, which is a conscious tradeoff for
continuity.

## 25. Practical Walkthrough From Signup To First Reply

To make the entire system concrete, consider a step-by-step narrative of a new business going live. The owner opens the
landing page, reads the marketing copy and clicks through to registration, where they create an account with an email,
password and company name. The backend creates a user record with a salted password hash, generates a tenant identifier
and initializes a default tenant state with private chat disabled, standard input connections disabled for the tenant view
and empty groups, tools, profile and knowledge collections. The owner signs in and is redirected to the console, where the
session token is stored by the front-end and attached to every console API request as an `X-Session-Token` header
alongside `X-User-Id`.

In the settings section, the owner enters the WaGate API base URL, device id and API token. The console calls the WhatsApp
endpoint, which verifies the credentials by making a test call to WaGate, captures the bot's phone number for mention
matching, encrypts the token with Fernet, and saves the configuration. Next, the owner clicks refresh groups, and the
platform calls WaGate's group listing endpoint with the decrypted token, normalizes the group records and returns them to
the console. The owner enables the two groups where the bot should answer and disables the rest. In the model section, the
owner pastes an NVIDIA API key, picks a model, writes a short system prompt about being a helpful real estate assistant
and sets the per-person limit to ten questions per hour and the per-group limit to sixty per hour. They optionally open
the profile section and fill in the company name, tagline, tone, currency and locale, timezone, business hours, phone,
email and address. They may then upload a few knowledge documents such as a price list and a frequently asked questions
page, watching the console chunk and index them.

For tools, the owner adds a CRM MCP server over Streamable HTTP with OAuth authentication. Submitting the form with a
blank token triggers metadata discovery, dynamic client registration with the CRM provider, and a redirect to the
provider's consent page. After the provider redirects back to the platform's OAuth callback with a code and state, the
platform exchanges the code with PKCE and saves the connection with encrypted access and refresh tokens. The console then
lists the CRM tools, showing which are read-only and which are writes. The owner tests the connection, adds a short note
explaining what the CRM is used for, and leaves only the tools the assistant should use enabled. They also add a small
REST API with a GET endpoint for order status and a bearer token.

Now the owner copies the webhook URL shown in the dashboard, which looks like
`https://dam-whatsapp-agent.vercel.app/hook/uidabc123`, and registers it with WaGate using the curl command in the
documentation. They also copy the personal MCP link, which looks like
`https://dam-whatsapp-agent.vercel.app/owner_username/mcp`, configure which tools and which WhatsApp groups the MCP link
may use, and add it to ChatGPT as a custom connector. ChatGPT discovers the OAuth metadata, registers itself, opens the
platform consent page in a browser, and after the owner approves, receives tokens and lists the tenant's tools prefixed
with their source names plus the WhatsApp built-ins.

Back in the WhatsApp group, a customer mentions the bot and asks about the price of a two-bedroom unit and whether a site
visit is possible on Saturday. WaGate posts the event to the webhook. The platform verifies the signature, parses the
message, ignores any outgoing echo, confirms the group is enabled, claims the message id to prevent duplicate processing,
stores the message in the rolling context, resolves the sender's phone number, applies the rate limit, confirms the
trigger by mention, and assembles the prompt with the real estate profile, the current date, the relevant knowledge
passages about pricing and Saturday site visits, and tool hints about the CRM and order status API. The model calls the
calculator or a CRM read tool if needed, receives the result, and produces a concise answer. The platform splits the
answer if needed and sends it through WaGate, stores the sent message id for quote detection, and logs the event with a
reply preview and timing. The customer sees a natural, company-aware response within seconds, and the owner sees the event
and the tool usage in the console.

Later, a customer asks the bot to create a CRM lead with their name and phone number. The model requests the CRM
create-lead tool, which is a write tool, so the agent loop does not execute it immediately. Instead it replies explaining
that it will create the lead with the given details and asks the customer to reply "yes" to confirm. The customer replies
"yes", which triggers the bot because it starts with yes and matches the pending confirmation. The loop executes the write
tool exactly as confirmed, reports the result, and clears the pending confirmation. The owner's confirmation mode controls
whether this flow happens, is blocked entirely, or is allowed to run automatically. Meanwhile, an employee using ChatGPT
asks the MCP connector to send a follow-up WhatsApp message to a customer's number; the gateway checks that the
destination is allowed, enforces the one-thousand-character message limit and hourly caps, sends the message through
WaGate and writes an audit entry recording the client, the destination, the message preview and the timestamp. If the
owner later decides to disconnect ChatGPT, one click in the console revokes the tokens immediately.

## 26. Why The Design Choices Matter

Many of the platform's design choices reflect hard lessons about deploying language models in messaging environments.
Triggering only on mentions or quotes is a deliberate response to the problem of chatbots that dominate group chats and
annoy participants. Rate limits and single notices per bucket prevent the opposite failure, where a popular group causes
runaway API costs or floods everyone with limit warnings. Layered prompts keep safety instructions and business context
separate and ordered, so that tuning the tone or profile cannot accidentally erase safety rules, and retrieved documents
cannot override platform policy. Confirmation gating for writes recognizes that language models are probabilistic and that
irreversible actions should be human-approved even when the model is confident. Treating tool output as untrusted data
addresses prompt injection through external systems. Tenant isolation by construction, rather than by scattered checks,
makes cross-tenant leakage unlikely and testable. Encryption at rest and hashed OAuth tokens reduce the impact of a
database compromise. SSRF validation closes a dangerous class of vulnerability introduced whenever users can supply URLs
for servers to call. Graceful fallbacks to BM25, in-memory state and default keys make local development and testing easy
while the documentation clearly warns which fallbacks are unsafe for production.

The choice of exposing the same agent through both WhatsApp and MCP is also strategic. On WhatsApp, the assistant meets
customers where they already communicate. Through MCP, employees can bring the business's WhatsApp channel and tools into
the desktop AI clients they already use, without separate integrations for each client, because MCP is an open protocol
supported by multiple vendors. Implementing OAuth 2.1 with PKCE and dynamic client registration rather than a static API
key aligns with how MCP clients authenticate and makes connection revocation meaningful. Exposing WhatsApp built-ins
through the gateway, with destination allow-lists, message length limits, hourly caps and audit logging, turns the
tenant's WhatsApp number into a governed capability that an AI client can use safely rather than a raw send API.

## 27. Extending The Project And Where New Work Would Go

A developer extending the platform can use the module boundaries as a map. New model providers would be implemented as
alternate functions alongside `call_nvidia` with the same message and tool-call normalization interface, and the tenant
model settings would select between providers. New tool transports would be added to `tool_layer.py` so that the agent and
the MCP gateway continue to see the same descriptor format. New built-in tools would be registered alongside the
calculator and Gmail tools and gated by their own tenant settings. New prompt layers would be added to `prompt_layers.py`
in the ordered list so they slot in predictably relative to core rules, style, profile, date, knowledge and tool hints.
New console sections would add Django template markup, JavaScript calls to new `/api/tenant/*` endpoints, and handler
branches in `_handle_tenant_api` following the existing pattern of authentication, tenant lookup, input validation,
mutation and sanitized response. New OAuth capabilities such as additional grant types or scopes would extend
`_handle_oauth` and the metadata generation while preserving the existing PKCE and rotation guarantees. New persistence
needs would extend the database helpers in `core.py`, `group_agent.py` and `gmail_store.py`, which all follow the same
pattern of trying PostgreSQL and falling back to memory. New safety tests would be added to `tests/` and new end-to-end
scenarios to `evals/run_evals.py`, ensuring that security properties remain enforced as the code evolves.

When changing the project, a developer should keep a few invariants in mind. Every new route under `/api/tenant/*` must
authenticate the session and derive the tenant from it, never from a client-supplied tenant identifier. Every new outbound
request to a tenant-controlled URL must use the SSRF validation helpers and re-validate redirects. Every new secret field
must be encrypted before persistence and decrypted only at the point of use, and must never appear in state responses.
Every new tool must declare whether it is read-only so the confirmation gating works correctly, and the MCP gateway must
continue to hide write tools unless explicitly allowed. Every new message-sending path should respect splitting, allowed
destinations, rate limits and audit logging. Every new prompt feature must preserve the core rules layer as the
highest-priority instruction. The existing test suite and evaluation harness are the safety net for these invariants.

## 28. Conclusion

The DAM WhatsApp Agent is a complete, thoughtfully engineered multi-tenant assistant platform that connects WhatsApp
groups and private chats, NVIDIA language models, business knowledge, MCP and REST tools, Gmail and desktop AI clients
under a single secure and auditable roof. It solves the real business problem of giving customers fast, consistent,
company-aware answers and giving staff AI-powered access to business tools, without sacrificing control over who the bot
talks to, which tools may run, which actions need human approval, how much can be spent and where data may flow. Its
architecture combines a Django web shell, a large Python application core, shared modules for prompting, retrieval, tools,
security and Gmail, a PostgreSQL or in-memory persistence layer, and external integrations with WaGate, NVIDIA, Google and
tenant systems. Its safety model combines tenant isolation, encryption at rest, hashed OAuth tokens, SSRF protection,
webhook signatures, rate limits, trigger rules, allow-lists, LID-safe identity resolution, layered prompts, write
confirmations, untrusted tool output handling and an audited MCP gateway. Its quality model combines a broad unit test
suite with a scripted evaluation harness that covers multi-tool scenarios and adversarial safety cases. The README's
honest list of items that need live-credential verification, such as real WaGate payload field names and hosted MCP client
compatibility, shows a mature engineering culture that distinguishes what is proven from what is assumed. For a business
owner, the platform offers a practical path from a WhatsApp number to a governed AI assistant in minutes. For a developer,
the repository offers a well-structured Python codebase with clear module boundaries, extensive tests and documented
tradeoffs, ready to run locally with Django, deploy on Vercel and extend with new providers, tools, prompt layers and
workflows.
