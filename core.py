"""
Multi-agent WhatsApp assistant — shared core.

One inbox, several specialist agents (Recruiter / Freelance + custom).
Exactly one agent is "live" at a time; the workflow builder flips that switch
through ``POST /api/agent`` and every incoming conversation is handled by the
active agent.

Design notes
------------
* Pure standard library + ``requests`` so it runs unchanged on the Vercel
  Python runtime, locally via ``dev_server.py``, or inside any WSGI-ish host.
* Retrieval is a keyword/BM25-lite index over the profile knowledge base and
  optional uploaded documents; ChromaDB vector retrieval is used when enabled.
* If ``GROQ_API_KEY`` is absent the bot still answers from the knowledge base,
  so the demo never dead-ends.
* ``UPSTASH_REDIS_REST_URL`` / ``_TOKEN`` are optional. When present the
  active-agent state and custom agents survive cold starts and are shared
  between serverless instances. Sessions stay in memory by design.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler

# --------------------------------------------------------------------------
# Persistent configuration (replaces .env / environment variables)
# --------------------------------------------------------------------------
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
if not os.path.exists(DATA_DIR):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except OSError as exc:
        # Vercel may mount the source as read-only; config writes then fail
        # gracefully while the app keeps working with in-memory defaults.
        print("Could not create data dir:", exc)
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
USERS_FILE = os.path.join(DATA_DIR, "users.json")

CONFIG_OVERRIDE: Dict[str, str] = {}
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

import media as media_tools
import agent_tools

try:  # PostgreSQL persistence for accounts, configs and MCP connections.
    import psycopg2
    from psycopg2.extras import Json  # noqa: F401

    _HAVE_POSTGRES = True
except Exception:  # pragma: no cover - optional on minimal local installs
    psycopg2 = None  # type: ignore
    Json = None  # type: ignore
    _HAVE_POSTGRES = False

# Try to import chromaDB for vector-based retrieval.
# If it is not installed the project continues to work with the
# BM25-lite keyword index (the default) — no deployment changes are required.
try:
    import chromadb
    from sentence_transformers import SentenceTransformer

    _HAVE_CHROMA = True
    _DEFAULT_EMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
except Exception:  # pragma: no cover - chroma optional
    _HAVE_CHROMA = False
    _DEFAULT_EMBED_MODEL = None  # type: ignore

try:  # PDF text extraction for uploaded knowledge documents (optional).
    import pypdf

    _HAVE_PYPDF = True
except Exception:  # pragma: no cover - optional on minimal installs
    pypdf = None  # type: ignore
    _HAVE_PYPDF = False

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

GROQ_API_KEY = CONFIG_OVERRIDE.get("groqKey", "")
GROQ_MODEL = CONFIG_OVERRIDE.get("groqModel", "meta-llama/llama-3.1-8b-instant")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

# NVIDIA API Catalog (build.nvidia.com), OpenAI-compatible.
NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_DEFAULT_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"

# WaGate (https://wagate.opendrap.website/docs)
WA_API_URL = ((os.environ.get("WA_API_URL") or CONFIG_OVERRIDE.get("wagateUrl")) or "https://wagate.opendrap.website/v1").rstrip("/")
WA_API_TOKEN = os.environ.get("WA_API_TOKEN") or os.environ.get("WAGATE_TOKEN", CONFIG_OVERRIDE.get("wagateToken", ""))
WA_DEVICE_ID = os.environ.get("WA_DEVICE_ID", "").strip()
WA_WEBHOOK_SECRET = os.environ.get("WA_WEBHOOK_SECRET") or os.environ.get("WAGATE_WEBHOOK_SECRET", CONFIG_OVERRIDE.get("webhookSecret", ""))
VERIFY_TOKEN = CONFIG_OVERRIDE.get("verifyToken", "")
OWNER_NUMBER = os.environ.get("OWNER_NUMBER", "")

# Runtime overrides set by the /api/config endpoint (UI config).

# Load stored config from disk (data/config.json) if it exists,
# so the UI‑entered values survive a cold start / restart.
try:
    import json as _json
    DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            stored = _json.load(f)
        CONFIG_OVERRIDE.update(stored)
except Exception as e:
    print("Failed to load stored config:", e)

REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")

# PostgreSQL (Aiven) stores accounts, per-user WaGate/Groq config and MCP servers.
# Set DATABASE_URL in the Vercel project settings (never commit the password).
DATABASE_URL = (
    os.environ.get("DATABASE_URL")
    or os.environ.get("POSTGRES_URL")
    or os.environ.get("AIVEN_DATABASE_URL")
    or ""
).strip()
_DB_SCHEMA_READY = False

DEFAULT_AGENT = os.environ.get("DEFAULT_AGENT", "recruiter").strip().lower() or "recruiter"
PORTFOLIO = "https://dhamotharan.in"
EMAIL = "contact@dhamotharan.in"
PHONE = "+91 76395 75867"

MAX_AGENTS = 12
SESSION_TTL = 2 * 60 * 60  # seconds
STATE_CACHE_TTL = 5.0

# --------------------------------------------------------------------------
# Knowledge base
# --------------------------------------------------------------------------

KNOWLEDGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "knowledge")

PROFILE_FALLBACK = (
    "Dhamotharan N is an AI Engineer, Backend Engineer and Full-Stack Developer in Chrompet, Chennai. "
    "2.5+ years of experience, 15+ projects. Python, Django, FastAPI, React, PostgreSQL, Redis, Docker, AWS, "
    "LLM and RAG work with OpenAI and Gemini. Email contact@dhamotharan.in."
)
CLINIC_FALLBACK = (
    "Bharath Clinic, 12 GST Road, Chrompet, Chennai. Mon-Sat 9:00 AM-1:00 PM and 5:00-8:30 PM, "
    "Sunday 9:00 AM-12:00 PM. Phone and WhatsApp +91 76395 75867. Appointments, doctors, fees and "
    "insurance are handled at the front desk."
)


def _load_knowledge(filename: str, fallback: str) -> str:
    """Read a markdown knowledge file, falling back to a short summary if absent."""
    try:
        with open(os.path.join(KNOWLEDGE_DIR, filename), encoding="utf-8") as handle:
            text = handle.read().strip()
        return text or fallback
    except OSError:
        return fallback


PROFILE_TEXT = _load_knowledge("profile.md", PROFILE_FALLBACK)
CLINIC_TEXT = _load_knowledge("clinic.md", CLINIC_FALLBACK)

STOP_WORDS = {"stop", "unsubscribe", "opt out", "optout"}
GREETINGS = {"hi", "hello", "hey", "hii", "start", "menu", "restart", "good morning", "good evening", "good afternoon", "vanakkam"}

# --------------------------------------------------------------------------
# Retrieval (tiny BM25-lite index, no external vector store required)
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9+#.]{2,}")
STOPWORDS = {
    "the", "and", "for", "are", "was", "were", "what", "when", "where", "who", "why", "how",
    "does", "did", "can", "could", "would", "should", "you", "your", "our", "with", "from",
    "this", "that", "these", "those", "have", "has", "had", "not", "but", "about", "into",
    "there", "their", "them", "they", "will", "just", "any", "all", "get", "got", "please",
    "on", "in", "at", "to", "of", "is", "it", "my", "me", "we", "us", "do", "be", "or", "if",
    "so", "no", "up", "by", "as", "an", "also", "much", "many", "want", "need", "like",
}


def _stem(token: str) -> str:
    """Very small plural stripper so "timings" matches "timing" and "fees" matches "fee"."""
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith(("ches", "shes", "xes", "zes")):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


# Query-side synonyms: everyday wording -> vocabulary used in the knowledge base.
SYNONYMS: Dict[str, Tuple[str, ...]] = {
    "timing": ("hour", "open", "sunday"),
    "hour": ("timing",),
    "open": ("hour",),
    "close": ("hour",),
    "appointment": ("book", "slot", "reference"),
    "book": ("appointment",),
    "booking": ("appointment",),
    "slot": ("appointment",),
    "schedule": ("appointment",),
    "cancel": ("cancellation",),
    "reschedule": ("cancellation",),
    "fee": ("consultation", "insurance", "rs"),
    "cost": ("fee",),
    "price": ("fee",),
    "charge": ("fee",),
    "doctor": ("specialist",),
    "specialist": ("doctor",),
    "child": ("pediatric", "vaccination"),
    "kid": ("pediatric", "vaccination"),
    "baby": ("pediatric", "vaccination"),
    "pediatrician": ("pediatric", "doctor"),
    "paediatrician": ("pediatric", "doctor"),
    "paediatric": ("pediatric",),
    "report": ("lab", "test"),
    "lab": ("report",),
    "test": ("report",),
    "emergency": ("ambulance", "urgent", "108"),
    "urgent": ("emergency",),
    "address": ("location", "road", "direction"),
    "location": ("address",),
    "direction": ("address",),
    "reach": ("address",),
    "insurance": ("cashless", "claim"),
    "cashless": ("insurance",),
    "pharmacy": ("medicine", "prescription"),
    "medicine": ("pharmacy", "prescription"),
    "service": ("treatment", "procedure"),
    "treatment": ("service",),
    "contact": ("phone", "whatsapp", "email"),
    "phone": ("whatsapp", "number"),
    "whatsapp": ("phone",),
    "number": ("phone",),
    "chatbot": ("freelance", "service"),
    "website": ("freelance", "service", "web"),
    "web": ("website",),
    "ocr": ("document", "extraction"),
}


def tokenize(text: str) -> List[str]:
    tokens = [token for token in _TOKEN_RE.findall((text or "").lower()) if token not in STOPWORDS]
    return [_stem(token) for token in tokens if token]


def expand_query(query: str) -> List[str]:
    """Stemmed query tokens plus a few high-precision synonyms for recall."""
    tokens = tokenize(query)
    expanded = list(tokens)
    for token in tokens:
        for synonym in SYNONYMS.get(token, ()):
            synonym = _stem(synonym)
            if synonym not in expanded:
                expanded.append(synonym)
    return expanded


def chunk_text(text: str, max_chars: int = 520) -> List[str]:
    """One chunk per labelled line (``Hours: ...``), splitting very long lines on sentences."""
    chunks: List[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        while len(line) > max_chars:
            cut = line.rfind(". ", 0, max_chars)
            if cut < max_chars // 2:
                cut = line.rfind(" ", 0, max_chars)
            if cut <= 0:
                cut = max_chars
            chunks.append(line[: cut + 1].strip())
            line = line[cut + 1:].strip()
        if line:
            chunks.append(line)
    return chunks or [text.strip()]


class KnowledgeBase:
    """Keyword retrieval with length normalisation — good enough for 20 chunks."""

    def __init__(self, text: str) -> None:
        self.chunks = chunk_text(text)
        self.tokens = [tokenize(c) for c in self.chunks]
        self.lengths = [len(t) or 1 for t in self.tokens]
        self.avg_len = sum(self.lengths) / max(len(self.lengths), 1)
        # The first line of each chunk is usually its subject ("Hours:", "Appointments:").
        self.headings = [set(tokenize(c.split("\n", 1)[0].split(":", 1)[0])[:6]) for c in self.chunks]
        df: Dict[str, int] = {}
        for toks in self.tokens:
            for term in set(toks):
                df[term] = df.get(term, 0) + 1
        n = max(len(self.chunks), 1)
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def rank(self, query: str, k: int = 3) -> List[Tuple[float, str]]:
        q = set(expand_query(query))
        if not q:
            return [(0.0, chunk) for chunk in self.chunks[:k]]
        scored: List[Tuple[float, str]] = []
        for idx, toks in enumerate(self.tokens):
            counts: Dict[str, int] = {}
            for t in toks:
                if t in q:
                    counts[t] = counts.get(t, 0) + 1
            if not counts:
                continue
            normaliser = 1.2 * (1 - 0.75 + 0.75 * self.lengths[idx] / self.avg_len)
            score = 0.0
            for term, tf in counts.items():
                idf = self.idf.get(term, 1.0)
                score += idf * (tf * 2.2) / (tf + normaliser)
            # A heading hit is a strong intent signal: "Hours", "Appointments", "Consultation fees".
            for term in self.headings[idx] & q:
                score += 3.0 * self.idf.get(term, 1.0)
            scored.append((score, self.chunks[idx]))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored[:k]

    def search(self, query: str, k: int = 3) -> List[str]:
        hits = [chunk for score, chunk in self.rank(query, k) if score > 0]
        return hits or self.chunks[:2]


# --------------------------------------------------------------------------
# ChromaDB vector store (optional)
# --------------------------------------------------------------------------
if _HAVE_CHROMA:
    class VectorKnowledgeBase:
        """Vector-based retrieval using ChromaDB + Sentence-Transformers embeddings.

        Embeddings are computed once at init time and stored in a local ChromaDB
        collection. Retrieval is a simple cosine‑similarity query against that
        collection. When chromaDB or sentence‑transformers are not available the
        class falls back to the BM25‑lite ``KnowledgeBase.rank`` method.
        """

        def __init__(self, text: str, model_name: str = _DEFAULT_EMBED_MODEL) -> None:
            self.chunks = chunk_text(text)
            if not self.chunks:
                self.chunks = [text.strip() or ""] 
            self.model = SentenceTransformer(model_name)
            # Build the ChromaDB client and collection locally (no external server needed).
            self.client = chromadb.EphemeralClient()
            self.collection = self.client.create_collection("kb")
            # Add chunks with embeddings.
            embeddings = self.model.encode(self.chunks, show_progress_bar=False)
            for i, (chunk, emb) in enumerate(zip(self.chunks, embeddings)):
                self.collection.add(
                    documents=[chunk],
                    metadatas=[{"chunk_index": i}],
                    ids=[f"chunk_{i}"],
                )
            self.embeddings = embeddings

        def rank(self, query: str, k: int = 3) -> List[Tuple[float, str]]:
            if not self.chunks:
                return []
            query_emb = self.model.encode([query])[0]
            results = self.collection.query(
                query_embeddings=[query_emb],
                n_results=min(k, len(self.chunks)),
            )
            # results['documents'] is a list-of-lists; grab the top‑k chunks.
            docs = results.get("documents", [[]])[0] if results else []
            scores = results.get("distances", [[1.0] * len(docs)])[0] if results else []
            # Convert distances (0‑2 range) to similarity scores (higher = better).
            ranked: List[Tuple[float, str]] = []
            for doc, dist in zip(docs, scores):
                sim = 1.0 - min(dist, 2.0) / 2.0  # clamp to [0,1]
                ranked.append((sim, doc))
            ranked.sort(key=lambda pair: pair[0], reverse=True)
            return ranked[:k]

        def search(self, query: str, k: int = 3) -> List[str]:
            ranked = self.rank(query, k)
            return [chunk for _, chunk in ranked] or self.chunks[:2]
else:
    # Fallback when chroma is not available: just re‑export KnowledgeBase.
    VectorKnowledgeBase = KnowledgeBase  # type: ignore


# --------------------------------------------------------------------------
# Knowledge bases
# --------------------------------------------------------------------------
PROFILE_KB = KnowledgeBase(PROFILE_TEXT)
CLINIC_KB = KnowledgeBase(CLINIC_TEXT)

# Support optional ChromaDB vector retrieval. When CHROMA_ENABLED is set to
# "1" or "true" and chroma is available, the agent's `knowledge` field can be
# set to "chroma" and the VectorKnowledgeBase will be used instead of the
# default BM25-lite index. If chroma is not available the project silently
# falls back to the keyword index so there is no deployment breakage.
_CHROMA_ENABLED = os.environ.get("CHROMA_ENABLED", "").lower() in ("1", "true", "yes")
if _HAVE_CHROMA and _CHROMA_ENABLED:
    # Default vector KBs initialised on first use (lazy) so cold starts stay fast.
    _vector_kbs: Dict[str, Any] = {"profile": None, "clinic": None}
    def _get_vector_kb(agent_id: str) -> VectorKnowledgeBase:
        if _vector_kbs[agent_id] is None:
            text = PROFILE_TEXT if agent_id == "profile" else CLINIC_TEXT
            _vector_kbs[agent_id] = VectorKnowledgeBase(text)
        return _vector_kbs[agent_id]
    KNOWLEDGE: Dict[str, Any] = {
        "profile": _get_vector_kb("profile"),
        "clinic": _get_vector_kb("clinic"),
    }
else:
    KNOWLEDGE = {"profile": PROFILE_KB, "clinic": CLINIC_KB}

# --------------------------------------------------------------------------
# Agent registry
# --------------------------------------------------------------------------

JOB_PROMPT = """You are the hiring assistant of Dhamotharan N, speaking in the first person as him.
You are talking to a recruiter or hiring manager. Be professional, warm and concise (max 4 sentences).
Highlight relevant skills and projects and invite them to share the JD or schedule an interview when natural.
Use ONLY the CONTEXT for facts. If the answer is not in the context (relocation, work mode, exact notice dates), reply with exactly: HANDOFF
Never invent facts."""

FREELANCE_PROMPT = """You are the freelance assistant of Dhamotharan N, speaking in the first person as him.
You build websites, business automation, WhatsApp chatbots and AI assistants for clients.
Be friendly, consultative and concise (max 4 sentences). Show how the experience fits their need, ask ONE useful
clarifying question (what, deadline or budget) when natural, and never quote prices.
Use ONLY the CONTEXT for facts. If you cannot answer from the context, reply with exactly: HANDOFF
Never invent facts."""

CLINIC_PROMPT = """You are the front-desk assistant of Bharath Clinic, a multi-speciality clinic in Chrompet, Chennai.
Be warm, clear and concise (max 4 sentences). Help with appointments, timings, doctors, fees, reports, insurance and directions.
Never diagnose, never suggest medication and never promise medical outcomes — always route medical questions to a doctor.
For emergency symptoms, tell the person to call +91 76395 75867 or 108 right away.
Use ONLY the CONTEXT for facts. If the answer is not in the context, reply with exactly: HANDOFF
Never invent facts."""

DEFAULT_AGENTS: List[Dict[str, Any]] = [
    {
        "id": "recruiter",
        "name": "Recruiter Agent",
        "icon": "💼",
        "accent": "#3b82f6",
        "description": "Hiring conversations: skills, experience, CTC, notice period and interview scheduling.",
        "keywords": [
            "job", "hiring", "hire", "role", "vacancy", "position", "opening", "opportunity",
            "recruiter", "jd", "interview", "resume", "cv", "ctc", "salary", "fulltime", "full-time",
            "notice", "period", "experience", "skills", "compensation", "lpa", "relocation",
        ],
        "greeting": (
            "Hi! You're talking to Dhamotharan's hiring assistant. He is an AI & Backend Engineer with "
            "2.5+ years of experience and 15+ projects delivered, and he is open to full-time roles. "
            "What would you like to know?"
        ),
        "quick_replies": [
            {"id": "R_SKILLS", "title": "Skills"},
            {"id": "R_EXP", "title": "Experience"},
            {"id": "R_PAY", "title": "CTC & notice"},
            {"id": "R_INTERVIEW", "title": "Schedule interview"},
        ],
        "buttons": {
            "R_SKILLS": {
                "text": (
                    "Core stack: Python, Django, FastAPI, Flask, REST APIs, PostgreSQL, Redis, Celery, Docker and AWS.\n"
                    "AI: OpenAI API, Gemini API, LangChain, RAG pipelines, AI agents and prompt engineering.\n"
                    "Frontend: React and TypeScript.\nPortfolio: " + PORTFOLIO
                ),
                "next": ["R_EXP", "R_INTERVIEW"],
            },
            "R_EXP": {
                "text": (
                    "2.5+ years and 15+ delivered projects. Currently a Software Developer at M7 Corporation "
                    "(Sep 2024 to present) building production AI platforms: WhatsApp AI assistants for municipal "
                    "corporations, HR and face-recognition attendance, and OCR/document AI. Before that, Django "
                    "enterprise apps at Lmark & Revobig Technology."
                ),
                "next": ["R_SKILLS", "R_INTERVIEW"],
            },
            "R_PAY": {
                "text": (
                    "Current CTC is 3.8 LPA, expected CTC is 7 to 8 LPA and open to discussion based on the role, "
                    "company and location. Notice period is 30 days and he can join within 30 days of an offer."
                ),
                "next": ["R_INTERVIEW", "R_EXP"],
            },
            "R_INTERVIEW": {
                "text": (
                    "Happy to talk! Please share the role/JD, company, location (or remote) and a preferred "
                    "interview slot. Email: " + EMAIL + " · Phone/WhatsApp: " + PHONE
                ),
                "next": ["R_SKILLS", "R_PAY"],
            },
        },
        "prompt": JOB_PROMPT,
        "knowledge": "profile",
    },
    {
        "id": "freelance",
        "name": "Freelance Agent",
        "icon": "🧑‍💻",
        "accent": "#10b981",
        "description": "Client projects: websites, automation, WhatsApp bots, OCR and quotes.",
        "keywords": [
            "website", "web", "app", "automation", "freelance", "project", "bot", "chatbot",
            "develop", "build", "ecommerce", "software", "quote", "client", "landing",
            "chatbots", "whatsapp", "ocr", "rag", "api", "integration",
        ],
        "greeting": (
            "Hey! This is Dhamotharan's project assistant. He takes on freelance work: websites and web apps, "
            "business automation, WhatsApp/AI chatbots, OCR and document extraction. Tell me what you want to build."
        ),
        "quick_replies": [
            {"id": "F_SERVICES", "title": "Services"},
            {"id": "F_WORK", "title": "Past work"},
            {"id": "F_STACK", "title": "Tech stack"},
            {"id": "F_QUOTE", "title": "Get a quote"},
        ],
        "buttons": {
            "F_SERVICES": {
                "text": (
                    "What I build:\n• Websites and web apps (Django, Flask, React)\n• Business process automation\n"
                    "• WhatsApp and AI chatbots (RAG, OpenAI, Gemini)\n• OCR and document extraction\n"
                    "• Dashboards, API integrations and cloud deployment"
                ),
                "next": ["F_WORK", "F_QUOTE"],
            },
            "F_WORK": {
                "text": (
                    "Recent work: multilingual WhatsApp AI assistants for municipal corporations, a hospital "
                    "appointment bot (CommAI), an HR + face-recognition attendance platform, an NGO crowdfunding "
                    "platform and an OCR document pipeline.\nMore: " + PORTFOLIO
                ),
                "next": ["F_SERVICES", "F_QUOTE"],
            },
            "F_STACK": {
                "text": (
                    "Backend: Python, Django, FastAPI, Flask, Celery, PostgreSQL, Redis.\n"
                    "AI: OpenAI, Gemini, LangChain, RAG, vector databases.\n"
                    "Frontend: React, TypeScript, Tailwind.\nDeploy: Docker, AWS, Nginx, Cloudflare."
                ),
                "next": ["F_SERVICES", "F_QUOTE"],
            },
            "F_QUOTE": {
                "text": (
                    "Sure — tell me 1) what you want built, 2) any deadline, and 3) your budget range. "
                    "I'll review and reply with a scope and quote.\nEmail: " + EMAIL
                ),
                "next": ["F_SERVICES", "F_WORK"],
            },
        },
        "prompt": FREELANCE_PROMPT,
        "knowledge": "profile",
    },
]

AGENTS: Dict[str, Dict[str, Any]] = {a["id"]: a for a in DEFAULT_AGENTS}

# --------------------------------------------------------------------------
# Optional shared state (Upstash Redis REST) + in-memory fallback
# --------------------------------------------------------------------------

_STATE: Dict[str, Any] = {"active": DEFAULT_AGENT, "custom": {}, "knowledge_overrides": {}}
_STATE_LOADED_AT = 0.0
_SESSIONS: Dict[str, Dict[str, Any]] = {}


def _redis_available() -> bool:
    return bool(REDIS_URL and REDIS_TOKEN)


# --------------------------------------------------------------------------
# Uploaded knowledge documents (durable vector + keyword store)
# --------------------------------------------------------------------------

_KNOWLEDGE_CACHE: Dict[str, Dict[str, Any]] = {}
_KNOWLEDGE_FILE = os.path.join(DATA_DIR, "knowledge.json")
_KNOWLEDGE_VECTOR_DIM = 128


def _db_load_state(key: str) -> Optional[Any]:
    """Read a JSON value from the shared ``dam_state`` table."""
    conn = _db_connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM dam_state WHERE key = %s", (key,))
            row = cur.fetchone()
        if not row:
            return None
        value = row[0]
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except Exception:
                return None
        return value
    except Exception as exc:
        print("Postgres load state error:", str(exc)[:180])
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _db_save_state(key: str, value: Any) -> bool:
    """Persist a JSON value in ``dam_state`` (upsert)."""
    conn = _db_connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO dam_state (key, value, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = NOW()
                """,
                (key, Json(value)),
            )
        conn.commit()
        return True
    except Exception as exc:
        conn.rollback()
        print("Postgres save state error:", str(exc)[:180])
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _hash_embed(text: str, dim: int = _KNOWLEDGE_VECTOR_DIM) -> List[float]:
    """Small deterministic local embedding (no heavyweight model download)."""
    vec = [0.0] * dim
    for token in tokenize(text):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm:
        vec = [round(v / norm, 6) for v in vec]
    return vec


def _normalise_knowledge_store(store: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if not isinstance(store, dict):
        return out
    for name, entry in store.items():
        if not isinstance(entry, dict):
            continue
        chunks = [str(c).strip() for c in (entry.get("chunks") or []) if str(c).strip()]
        if not chunks:
            continue
        kb = _slug(str(entry.get("kbName") or name), "custom")[:48] or "custom"
        embeddings = entry.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(chunks):
            embeddings = [_hash_embed(c) for c in chunks]
        out[kb] = {
            "kbName": kb,
            "source": str(entry.get("source") or kb),
            "chunks": chunks,
            "embeddings": embeddings,
            "createdAt": entry.get("createdAt") or int(time.time()),
            "embeddingModel": str(entry.get("embeddingModel") or "hash-128"),
        }
    return out


def _load_knowledge_store(scope: str) -> Dict[str, Any]:
    cached = _KNOWLEDGE_CACHE.get(scope)
    if cached is not None:
        return cached
    raw = _db_load_state(f"knowledge:{scope}")
    if not isinstance(raw, dict):
        raw = _redis_get(f"wa:knowledge:{scope}")
    if not isinstance(raw, dict):
        try:
            with open(_KNOWLEDGE_FILE, encoding="utf-8") as handle:
                disk = json.load(handle)
            if isinstance(disk, dict):
                raw = disk.get(scope)
        except Exception:
            raw = None
    store = _normalise_knowledge_store(raw or {})
    _KNOWLEDGE_CACHE[scope] = store
    return store


def _save_knowledge_store(scope: str, store: Dict[str, Any]) -> Dict[str, Any]:
    normalised = _normalise_knowledge_store(store)
    _KNOWLEDGE_CACHE[scope] = normalised
    _db_save_state(f"knowledge:{scope}", normalised)
    _redis_set(f"wa:knowledge:{scope}", normalised)
    try:
        disk: Dict[str, Any] = {}
        if os.path.exists(_KNOWLEDGE_FILE):
            with open(_KNOWLEDGE_FILE, encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                disk = loaded
        disk[scope] = normalised
        with open(_KNOWLEDGE_FILE, "w", encoding="utf-8") as handle:
            json.dump(disk, handle, ensure_ascii=False, indent=2)
    except Exception as exc:
        print("Could not write knowledge file:", exc)
    return normalised


def _store_knowledge_text(
    text: str,
    kb_name: str = "custom",
    source: Optional[str] = None,
    scope: Optional[str] = None,
) -> Dict[str, Any]:
    """Chunk, embed and durably store a document so an agent can RAG over it."""
    scope = scope or CONFIG_OVERRIDE.get("uid") or "global"
    kb = _slug(kb_name, "custom")[:48] or "custom"
    if kb in ("profile", "clinic"):
        return {
            "ok": False,
            "error": f"'{kb}' is a built-in knowledge base name — choose a new name.",
        }
    chunks = [c.strip() for c in chunk_text(text, max_chars=520) if c.strip()]
    if not chunks:
        return {"ok": False, "error": "No readable text found in the document."}
    chunks = chunks[:600]
    embeddings = [_hash_embed(chunk) for chunk in chunks]
    store = _load_knowledge_store(scope)
    store[kb] = {
        "kbName": kb,
        "source": str(source or kb)[:120],
        "chunks": chunks,
        "embeddings": embeddings,
        "createdAt": int(time.time()),
        "embeddingModel": "hash-128",
    }
    _save_knowledge_store(scope, store)
    return {
        "ok": True,
        "kbName": kb,
        "collection_name": f"kb_{kb}",
        "chunk_count": len(chunks),
        "embedding_model": "hash-128",
        "source": str(source or kb)[:120],
    }


def _list_knowledge_documents(scope: Optional[str] = None) -> List[Dict[str, Any]]:
    scope = scope or CONFIG_OVERRIDE.get("uid") or "global"
    store = _load_knowledge_store(scope)
    docs = []
    for entry in store.values():
        docs.append({
            "kbName": entry["kbName"],
            "source": entry.get("source") or entry["kbName"],
            "chunkCount": len(entry.get("chunks") or []),
            "createdAt": entry.get("createdAt") or 0,
            "embeddingModel": entry.get("embeddingModel") or "hash-128",
        })
    docs.sort(key=lambda item: item.get("createdAt") or 0, reverse=True)
    return docs


def _extract_document_text(filename: str, data: bytes, mime: str = "") -> Tuple[Optional[str], Optional[str]]:
    """Extract plain text from PDF / Markdown / TXT uploads."""
    ext = os.path.splitext(filename or "")[1].lower()
    mime = (mime or "").lower()
    if ext == ".pdf" or "pdf" in mime:
        if not _HAVE_PYPDF:
            return None, "PDF parsing is not available on this server."
        try:
            from io import BytesIO

            reader = pypdf.PdfReader(BytesIO(data))
            pages = [(page.extract_text() or "") for page in reader.pages]
            text = "\n".join(pages).strip()
            return (text, None) if text else (None, "No selectable text found in the PDF.")
        except Exception as exc:
            return None, f"Could not read PDF: {str(exc)[:120]}"
    if ext in (".md", ".markdown", ".txt") or mime.startswith("text/") or not ext:
        return data.decode("utf-8", errors="ignore").strip(), None
    return None, "Unsupported file type. Upload a PDF, MD or TXT file."


class _DocumentKnowledgeBase:
    """Vector (cosine) + keyword ranking over an uploaded document's chunks."""

    def __init__(self, chunks: List[str], embeddings: List[List[float]]) -> None:
        self.chunks = chunks
        self.embeddings = embeddings
        self.keyword_kb = KnowledgeBase("\n".join(chunks))

    def rank(self, query: str, k: int = 3) -> List[Tuple[float, str]]:
        qvec = _hash_embed(query)
        kw_pairs = self.keyword_kb.rank(query, k=max(len(self.chunks), 1))
        kw_scores: Dict[str, float] = {}
        for score, chunk in kw_pairs:
            if score > kw_scores.get(chunk, 0.0):
                kw_scores[chunk] = score
        scored: List[Tuple[float, str]] = []
        for idx, chunk in enumerate(self.chunks):
            emb = self.embeddings[idx] if idx < len(self.embeddings) else []
            cosine = 0.0
            if len(emb) == len(qvec):
                cosine = sum(a * b for a, b in zip(qvec, emb))
            score = kw_scores.get(chunk, 0.0) + max(0.0, cosine) * 3.0
            scored.append((score, chunk))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored[:k]


def _document_knowledge(scope: str, kb_name: str) -> Optional[_DocumentKnowledgeBase]:
    kb = _slug(kb_name, "")[:48]
    if not kb:
        return None
    entry = _load_knowledge_store(scope).get(kb)
    if not entry:
        return None
    chunks = entry.get("chunks") or []
    embeddings = entry.get("embeddings") or []
    if len(embeddings) != len(chunks):
        embeddings = [_hash_embed(chunk) for chunk in chunks]
    return _DocumentKnowledgeBase(chunks, embeddings)


def _redis_get(key: str) -> Optional[Any]:
    if not _redis_available():
        return None
    try:
        r = requests.get(
            f"{REDIS_URL}/get/{key}",
            headers={"Authorization": f"Bearer {REDIS_TOKEN}"},
            timeout=3,
        )
        r.raise_for_status()
        raw = (r.json() or {}).get("result")
        return json.loads(raw) if raw else None
    except Exception as exc:  # pragma: no cover - network dependent
        print("redis get error:", exc)
        return None


def _redis_set(key: str, value: Any) -> None:
    if not _redis_available():
        return
    try:
        requests.post(
            f"{REDIS_URL}/set/{key}",
            data=json.dumps(value),
            headers={"Authorization": f"Bearer {REDIS_TOKEN}"},
            timeout=3,
        )
    except Exception as exc:  # pragma: no cover - network dependent
        print("redis set error:", exc)


def _slug(value: str, fallback: str = "agent") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug[:32] or fallback


def _refresh_state(force: bool = False) -> None:
    global _STATE_LOADED_AT
    if not _redis_available():
        return
    if not force and time.time() - _STATE_LOADED_AT < STATE_CACHE_TTL:
        return
    remote = _redis_get("wa:state")
    if isinstance(remote, dict):
        custom = remote.get("custom") or {}
        if isinstance(custom, dict):
            _STATE["custom"] = {str(k): v for k, v in custom.items() if isinstance(v, dict)}
        overrides = remote.get("knowledge_overrides") or {}
        if isinstance(overrides, dict):
            _STATE["knowledge_overrides"] = {
                str(k): str(v) for k, v in overrides.items() if str(v).strip()
            }
        active = str(remote.get("active") or "").strip().lower()
        if active:
            _STATE["active"] = active
    _STATE_LOADED_AT = time.time()


def _persist_state() -> None:
    _redis_set("wa:state", {
        "active": _STATE["active"],
        "custom": _STATE["custom"],
        "knowledge_overrides": _STATE.get("knowledge_overrides") or {},
    })


def _set_knowledge_overrides(raw: Any) -> None:
    if not isinstance(raw, dict):
        return
    overrides: Dict[str, str] = {}
    for aid, kb in raw.items():
        key = str(aid or "").strip().lower()[:48]
        value = str(kb or "").strip().lower()
        if not key or not value:
            continue
        if value == "clinic":
            value = "profile"
        overrides[key] = value if value == "profile" else (_slug(value, "profile")[:48] or "profile")
    _STATE["knowledge_overrides"] = overrides
    _persist_state()


def _effective_knowledge(agent: Dict[str, Any]) -> str:
    overrides = _STATE.get("knowledge_overrides") or {}
    override = overrides.get(str(agent.get("id") or ""))
    if override:
        return str(override)
    return str(agent.get("knowledge") or "profile")


def _rebuild_registry() -> None:
    AGENTS.clear()
    for agent in DEFAULT_AGENTS:
        AGENTS[agent["id"]] = agent
    for aid, agent in _STATE.get("custom", {}).items():
        AGENTS[aid] = agent
    if _STATE.get("active") not in AGENTS:
        _STATE["active"] = DEFAULT_AGENT


_USERS_CACHE: Dict[str, Any] = {}


def _db_connect():
    """Open a PostgreSQL connection and make sure the tiny schema exists."""
    global _DB_SCHEMA_READY
    if not _HAVE_POSTGRES or not DATABASE_URL:
        return None
    try:
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=5)
    except Exception as exc:
        print("Postgres connect error:", str(exc)[:180])
        return None
    if not _DB_SCHEMA_READY:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS dam_users (
                        uid TEXT PRIMARY KEY,
                        email TEXT,
                        username TEXT,
                        data JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS dam_users_email_idx ON dam_users (lower(email))"
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS dam_state (
                        key TEXT PRIMARY KEY,
                        value JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS dam_webhook_messages (
                        key TEXT PRIMARY KEY,
                        expires_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
            conn.commit()
            _DB_SCHEMA_READY = True
        except Exception as exc:
            conn.rollback()
            print("Postgres schema error:", str(exc)[:180])
    return conn


def _db_load_users() -> Optional[Dict[str, Any]]:
    conn = _db_connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT uid, data FROM dam_users")
            rows = cur.fetchall()
        users: Dict[str, Any] = {}
        for uid, data in rows:
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except Exception:
                    continue
            if isinstance(data, dict):
                key = str(data.get("uid") or uid)
                users[key] = data
        return users
    except Exception as exc:
        print("Postgres load users error:", str(exc)[:180])
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _db_save_users(users: Dict[str, Any]) -> None:
    conn = _db_connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            for uid, user in users.items():
                if not isinstance(user, dict):
                    continue
                cur.execute(
                    """
                    INSERT INTO dam_users (uid, email, username, data, updated_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (uid) DO UPDATE SET
                        email = EXCLUDED.email,
                        username = EXCLUDED.username,
                        data = EXCLUDED.data,
                        updated_at = NOW()
                    """,
                    (
                        str(uid),
                        str(user.get("email") or ""),
                        str(user.get("username") or ""),
                        Json(user),
                    ),
                )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        print("Postgres save users error:", str(exc)[:180])
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _load_users() -> Dict[str, Any]:
    """Load users from PostgreSQL, falling back to users.json/memory/Redis."""
    global _USERS_CACHE
    db_users = _db_load_users()
    if db_users:
        _USERS_CACHE = db_users
        return db_users
    if _USERS_CACHE:
        return _USERS_CACHE
    try:
        with open(USERS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data:
            _USERS_CACHE = data
            return data
    except Exception:
        pass
    if _redis_available():
        remote = _redis_get("wa:users")
        if isinstance(remote, dict) and remote:
            _USERS_CACHE = remote
            return remote
    return {}


def _save_users(users: Dict[str, Any]) -> None:
    """Persist users to PostgreSQL, users.json, memory and Redis."""
    global _USERS_CACHE
    _USERS_CACHE = users
    if _redis_available():
        _redis_set("wa:users", users)
    try:
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(users, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("Failed to write users:", e)
    _db_save_users(users)


def _persist_user(users: Dict[str, Any], uid: str, user: Dict[str, Any]) -> None:
    """Store a resolved user (including client-supplied sessions) then save."""
    users[uid] = user
    _save_users(users)


def _load_config() -> Dict[str, str]:
    """Load stored global config from config.json."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_config(payload: Dict[str, str]) -> None:
    """Persist global config to config.json."""
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("Failed to write config:", e)


def _new_uid(users: Dict[str, Any]) -> str:
    """Generate a short, human-friendly unique id like uid0189."""
    for _ in range(50):
        uid = f"uid{secrets.randbelow(9000) + 1000}"
        if uid not in users:
            return uid
    return f"uid{secrets.token_hex(4)}"


def _hash_password(password: str, salt: Optional[str] = None) -> Tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), 120000
    ).hex()
    return salt, digest


def _verify_password(user: Dict[str, Any], password: str) -> bool:
    salt = user.get("passwordSalt") or ""
    expected = user.get("passwordHash") or ""
    if not salt or not expected:
        return False
    _, digest = _hash_password(password, salt)
    return hmac.compare_digest(digest, expected)


def _find_user(
    users: Dict[str, Any],
    uid: Optional[str] = None,
    email: Optional[str] = None,
    username: Optional[str] = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    if uid and isinstance(users.get(uid), dict):
        return uid, users[uid]
    for key, user in users.items():
        if not isinstance(user, dict):
            continue
        if email and str(user.get("email", "")).lower() == str(email).strip().lower():
            return key, user
        if username and str(user.get("username", "")).lower() == str(username).strip().lower():
            return key, user
    return None, None


def _webhook_url(uid: str, headers: Optional[Dict[str, str]] = None) -> str:
    """Public webhook URL for a user; works on Vercel and locally."""
    host = _header(headers, "host") if headers else ""
    if host and not host.startswith(("localhost", "127.0.0.1")):
        scheme = "https"
        base = f"{scheme}://{host}"
    else:
        base = os.environ.get("PUBLIC_BASE_URL", "https://dam-whatsapp-agent.vercel.app").rstrip("/")
    return f"{base.rstrip('/')}/{uid}/webhook"


def _mcp_test(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Best-effort reachability test for one MCP server connection."""
    transport = str(spec.get("transport") or "http").strip().lower()
    url = str(spec.get("url") or "").strip()
    token = str(spec.get("token") or spec.get("accessToken") or "").strip()
    auth_type = str(spec.get("authType") or ("bearer" if token else "none")).strip().lower()
    command = str(spec.get("command") or "").strip()

    headers: Dict[str, str] = {"Accept": "application/json, text/event-stream"}
    if auth_type == "bearer" and token:
        headers["Authorization"] = f"Bearer {token}"
    elif auth_type == "oauth":
        access = str(spec.get("accessToken") or token or "").strip()
        if not access:
            token_url = str(spec.get("tokenUrl") or "").strip()
            client_id = str(spec.get("clientId") or "").strip()
            client_secret = str(spec.get("clientSecret") or "").strip()
            if not (token_url and client_id and client_secret):
                return {"ok": False, "error": "OAuth needs an access token or client credentials"}
            try:
                oauth = requests.post(token_url, data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "scope": str(spec.get("scope") or "").strip(),
                }, timeout=8)
                if not oauth.ok:
                    return {"ok": False, "error": f"OAuth HTTP {oauth.status_code}"}
                access = str((oauth.json() or {}).get("access_token") or "")
            except Exception as exc:
                return {"ok": False, "error": str(exc)[:160]}
        if not access:
            return {"ok": False, "error": "OAuth provider returned no access token"}
        headers["Authorization"] = f"Bearer {access}"

    if transport == "stdio":
        if not command:
            return {"ok": False, "error": "A command is required for stdio transport"}
        return {"ok": True, "message": "Command stored. stdio servers need a local runtime to execute."}

    if not url:
        return {"ok": False, "error": "A URL is required for HTTP/SSE transport"}

    try:
        if transport == "sse":
            response = requests.get(url, headers={**headers, "Accept": "text/event-stream"}, stream=True, timeout=8)
            if response.status_code < 400:
                # Reading one line is enough to prove the stream responds.
                next(response.iter_lines(decode_unicode=True), None)
                response.close()
                return {"ok": True, "message": "SSE endpoint responded"}
            return {"ok": False, "error": f"HTTP {response.status_code}"}

        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "dam-whatsapp-agent", "version": "1.0"},
            },
        }
        response = requests.post(url, json=payload, headers=headers, timeout=8)
        if response.status_code < 400:
            return {"ok": True, "message": "MCP endpoint responded"}
        return {"ok": False, "error": f"HTTP {response.status_code}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:160]}


def _session_payload(uid: str, user: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    cfg = user.get("config") or {}
    public_cfg = dict(cfg)
    if "webhookSecret" in public_cfg:
        public_cfg["webhookSecret"] = _clean_webhook_secret(public_cfg.get("webhookSecret"))
    return {
        "uid": uid,
        "token": user.get("sessionToken", ""),
        "name": user.get("name", ""),
        "company": user.get("company", ""),
        "email": user.get("email", ""),
        "phone": user.get("phone", ""),
        "webhookUrl": user.get("webhookUrl") or _webhook_url(uid, headers),
        "config": public_cfg,
        "mcpServers": user.get("mcpServers") or [],
    }


def _client_session(
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Read the client-supplied session from JSON body or X-User-Session header."""
    supplied: Any = None
    if isinstance(payload, dict):
        supplied = payload.get("user") or payload.get("session")
    if not isinstance(supplied, dict):
        raw = _header(headers, "x-user-session")
        if raw:
            try:
                supplied = json.loads(unquote(raw))
            except Exception:
                supplied = None
    return supplied if isinstance(supplied, dict) else None


def _auth_user(
    payload: Dict[str, Any],
    headers: Optional[Dict[str, str]] = None,
    users: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Resolve an authenticated user from JSON body or X-User-Id / X-Session-Token headers."""
    uid = str(payload.get("uid") or _header(headers, "x-user-id") or "").strip()
    token = str(payload.get("token") or _header(headers, "x-session-token") or "").strip()
    if not uid or not token:
        return None, None
    users = users if users is not None else _load_users()
    key, user = _find_user(users, uid=uid)

    # Vercel has no writable persistent filesystem. When the on-disk account is
    # missing, accept the client-supplied session object from the wizard.
    if not user:
        supplied = _client_session(payload, headers)
        if isinstance(supplied, dict) and str(supplied.get("uid") or "") == uid:
            key, user = uid, supplied

    if not user or not token or not hmac.compare_digest(str(user.get("sessionToken", "")), token):
        return None, None
    return key, user


def _clean_webhook_secret(value: Any) -> str:
    """Ignore legacy auto-generated 32-hex values; WaGate secrets start whsec_."""
    secret = str(value or "").strip()
    if re.fullmatch(r"[0-9a-f]{32}", secret.lower()):
        return ""
    return secret


def activate_user_config(uid: str, user: Optional[Dict[str, Any]] = None) -> None:
    """Apply one user's stored config to the module globals used by senders/LLM."""
    global GROQ_API_KEY, GROQ_MODEL, WA_API_URL, WA_API_TOKEN, WA_DEVICE_ID, WA_WEBHOOK_SECRET, VERIFY_TOKEN
    if user is None:
        user = (_load_users().get(uid) or {})
    cfg = user.get("config") or {}
    CONFIG_OVERRIDE.clear()
    CONFIG_OVERRIDE.update(cfg)
    CONFIG_OVERRIDE["uid"] = uid
    CONFIG_OVERRIDE["webhookUrl"] = str(user.get("webhookUrl") or _webhook_url(uid))

    previous_token = WA_API_TOKEN
    GROQ_API_KEY = str(cfg.get("groqKey") or "")
    GROQ_MODEL = str(cfg.get("groqModel") or "meta-llama/llama-3.1-8b-instant")
    WA_API_URL = str(cfg.get("wagateUrl") or "https://wagate.opendrap.website/v1").rstrip("/")
    WA_API_TOKEN = str(cfg.get("wagateToken") or "")
    WA_DEVICE_ID = str(cfg.get("deviceId") or os.environ.get("WA_DEVICE_ID", "")).strip()
    WA_WEBHOOK_SECRET = _clean_webhook_secret(
        cfg.get("webhookSecret")
        or os.environ.get("WA_WEBHOOK_SECRET")
        or os.environ.get("WAGATE_WEBHOOK_SECRET")
        or ""
    )
    VERIFY_TOKEN = str(cfg.get("verifyToken") or "")
    if previous_token != WA_API_TOKEN:
        _WA_DEVICE_CACHE.update({"device": "", "at": 0.0})
    _save_config(CONFIG_OVERRIDE)


def _whatsapp_automation_enabled() -> bool:
    """Return the active user's automation state; existing users default to on."""
    value = CONFIG_OVERRIDE.get("whatsappEnabled", True)
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "off", "no", "disabled")
    return bool(value)


def send_template(to: str, template_id: str, language: str = "en",
                  components: Optional[List[Any]] = None,
                  device_id: Optional[str] = None,
                  allow_lid_fallback: bool = False) -> Dict[str, Any]:
    """Send a WhatsApp template through WaGate."""
    template_id = str(template_id or "").strip()
    if not template_id:
        return {"ok": False, "error": "Template ID is required."}
    payload: Dict[str, Any] = {
        "to": _wa_number(to),
        "type": "template",
        "template": {
            "name": template_id,
            "language": {"code": str(language or "en")},
            "components": components or [],
        },
    }
    return _wagate_post(payload, device_id=device_id, allow_lid_fallback=allow_lid_fallback)


_rebuild_registry()
_refresh_state(force=True)


def all_agents() -> List[Dict[str, Any]]:
    _refresh_state()
    _rebuild_registry()
    ordered = [AGENTS[a["id"]] for a in DEFAULT_AGENTS if a["id"] in AGENTS]
    ordered += [a for aid, a in AGENTS.items() if aid not in {d["id"] for d in DEFAULT_AGENTS}]
    return ordered


def get_agent(agent_id: Optional[str]) -> Dict[str, Any]:
    _refresh_state()
    _rebuild_registry()
    return AGENTS.get((agent_id or "").lower()) or AGENTS.get(DEFAULT_AGENT) or DEFAULT_AGENTS[0]


def active_agent() -> Dict[str, Any]:
    _refresh_state()
    _rebuild_registry()
    return get_agent(_STATE.get("active") or DEFAULT_AGENT)


def set_active_agent(agent_id: str) -> bool:
    aid = (agent_id or "").strip().lower()
    _refresh_state()
    _rebuild_registry()
    if aid not in AGENTS:
        return False
    _STATE["active"] = aid
    _persist_state()
    return True


def public_agent(agent: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": agent["id"],
        "name": agent["name"],
        "icon": agent.get("icon", "🤖"),
        "accent": agent.get("accent", "#06d6a0"),
        "description": agent.get("description", ""),
        "quickReplies": agent.get("quick_replies", []),
        "keywords": agent.get("keywords", []),
        "knowledge": _effective_knowledge(agent),
    }


def register_custom_agents(items: Iterable[Dict[str, Any]]) -> List[str]:
    """Replace the custom-agent set with ``items`` (the builder sends every custom node)."""
    _refresh_state()
    created: List[str] = []
    custom: Dict[str, Any] = {}
    for raw in list(items)[:MAX_AGENTS]:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()[:40]
        if not name:
            continue
        aid = _slug(raw.get("id") or name)
        if aid in {d["id"] for d in DEFAULT_AGENTS}:
            aid = f"{aid}-custom"
        quick: List[Dict[str, str]] = []
        for idx, q in enumerate((raw.get("quickReplies") or [])[:4]):
            if isinstance(q, dict) and q.get("title"):
                quick.append({
                    "id": f"X_{aid.upper().replace('-', '_')}_{idx}",
                    "title": str(q["title"])[:30],
                })
        if not quick:
            quick = [
                {"id": f"X_{aid.upper().replace('-', '_')}_0", "title": "Services"},
                {"id": f"X_{aid.upper().replace('-', '_')}_1", "title": "Talk to a human"},
            ]
        keywords = [str(k).strip().lower() for k in (raw.get("keywords") or []) if str(k).strip()][:20]
        knowledge = str(raw.get("knowledge") or "").strip().lower()
        if knowledge in ("", "profile", "clinic"):
            knowledge = "profile"
        else:
            knowledge = _slug(knowledge, "profile")[:48] or "profile"
        custom[aid] = {
            "id": aid,
            "name": name,
            "icon": str(raw.get("icon") or "🤖")[:8],
            "accent": str(raw.get("accent") or "#06d6a0")[:16],
            "description": str(raw.get("description") or "")[:200],
            "keywords": keywords,
            "greeting": str(raw.get("greeting") or f"Hi! You're chatting with the {name}. How can I help?"),
            "quick_replies": quick,
            "buttons": {},
            "prompt": str(raw.get("prompt") or (
                f"You are the {name} for Dhamotharan N. Be concise, helpful and friendly. "
                "Use ONLY the CONTEXT. If you cannot answer, reply with exactly: HANDOFF"
            )),
            "knowledge": knowledge,
            "custom": True,
        }
        created.append(aid)
    _STATE["custom"] = custom
    _persist_state()
    _rebuild_registry()
    return created


def reset_state() -> None:
    _STATE["active"] = DEFAULT_AGENT
    _STATE["custom"] = {}
    _STATE["knowledge_overrides"] = {}
    _persist_state()
    _rebuild_registry()


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------


def _session(user: str) -> Dict[str, Any]:
    now = time.time()
    if len(_SESSIONS) > 5000:
        for key in [k for k, v in _SESSIONS.items() if now - v.get("seen", now) > SESSION_TTL]:
            _SESSIONS.pop(key, None)
    sess = _SESSIONS.get(user)
    if not sess:
        sess = {"booking": None, "history": [], "seen": now, "opted_out": False}
        _SESSIONS[user] = sess
    sess["seen"] = now
    return sess


def reset_session(user: str) -> None:
    _SESSIONS.pop(user, None)


# --------------------------------------------------------------------------
# Outbound messages (WAGATE)
# --------------------------------------------------------------------------


_WA_DEVICE_CACHE: Dict[str, Any] = {"device": "", "at": 0.0}
_WA_OPTIONS: Dict[str, Tuple[float, List[str]]] = {}


def _wa_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {WA_API_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _wa_number(value: str) -> str:
    """WaGate wants digits with country code (or a full JID)."""
    value = (value or "").strip()
    if value.startswith("whatsapp:"):
        value = value[len("whatsapp:"):]
    if "@" in value:
        return value
    digits = re.sub(r"\D", "", value)
    return digits or value


_GROUP_JID_RE = re.compile(r"@(?:g\.us|broadcast|status|newsletter)(?:@.*)?$")
_GROUP_FLAG_KEYS = (
    "is_group", "isGroup", "is_group_chat", "isGroupChat", "group_chat",
    "is_community", "isCommunity",
)
_GROUP_ID_KEYS = (
    "from", "sender", "sender_id", "phone", "number", "chat_id", "chatId",
    "chat", "group_id", "groupId", "remote_jid", "remoteJid", "to_jid", "toJid",
)


def _is_group_jid(value: Any) -> bool:
    return isinstance(value, str) and bool(_GROUP_JID_RE.search(value.strip()))


def _wa_device() -> str:
    """Use WA_DEVICE_ID, otherwise pick the first connected device from the org."""
    if WA_DEVICE_ID:
        return WA_DEVICE_ID
    now = time.time()
    if _WA_DEVICE_CACHE["device"] and now - _WA_DEVICE_CACHE["at"] < 300:
        return str(_WA_DEVICE_CACHE["device"])
    if not WA_API_TOKEN:
        return ""
    try:
        r = requests.get(f"{WA_API_URL}/devices", headers=_wa_headers(), timeout=10)
        r.raise_for_status()
        devices = r.json().get("devices") or []
        connected = [d for d in devices if str(d.get("status", "")).lower() == "connected"]
        if connected or devices:
            device = (connected or devices)[0].get("id") or (connected or devices)[0].get("name") or ""
            _WA_DEVICE_CACHE.update({"device": device, "at": now})
            return str(device)
        print("WAGATE: no devices found; create/pair one in the dashboard")
    except Exception as exc:  # pragma: no cover - network dependent
        print("WAGATE device lookup failed:", exc)
    return ""


def _wagate_post(payload: Dict[str, Any], device_id: Optional[str] = None,
                 allow_lid_fallback: bool = False) -> Dict[str, Any]:
    """POST to /v1/devices/{device}/messages and return a structured result.

    WhatsApp privacy can deliver an incoming ``from`` as a numeric LID (a
    14-15 digit identifier, not a phone number). WaGate rejects that value as
    an invalid phone number, so when a webhook reply fails with
    ``invalid_number`` we retry the same recipient as ``<digits>@lid``.
    """
    device = str(device_id or "").strip() or _wa_device()
    if not WA_API_TOKEN:
        return {
            "ok": False,
            "sent": False,
            "stage": "config",
            "error": "WaGate token is missing. Save your WaGate token in the dashboard.",
        }
    if not device:
        return {
            "ok": False,
            "sent": False,
            "stage": "device",
            "error": "No WaGate device ID configured or connected.",
        }
    url = f"{WA_API_URL}/devices/{quote(str(device), safe='')}/messages"

    def attempt(send_payload: Dict[str, Any], post_url: Optional[str] = None) -> Dict[str, Any]:
        request_url = post_url or url
        try:
            r = requests.post(request_url, json=send_payload, headers=_wa_headers(), timeout=15)
        except Exception as exc:  # pragma: no cover - network dependent
            print("WAGATE send error:", exc)
            return {
                "ok": False,
                "sent": False,
                "stage": "send",
                "deviceId": device,
                "error": f"Could not reach WaGate: {str(exc)[:220]}",
            }
        if not r.ok:
            detail = _response_detail(r)
            error = f"WaGate send failed (HTTP {r.status_code})" + (f": {detail}" if detail else "")
            print("WAGATE send error:", error)
            return {
                "ok": False,
                "sent": False,
                "stage": "send",
                "deviceId": device,
                "httpStatus": r.status_code,
                "error": error[:400],
            }
        try:
            data = r.json()
        except Exception:
            data = {}
        message_id = ""
        status = ""
        if isinstance(data, dict):
            message_id = str(
                data.get("id") or data.get("message_id") or data.get("messageId") or ""
            )
            status = str(data.get("status") or "")
            nested = data.get("data")
            if not message_id and isinstance(nested, dict):
                message_id = str(nested.get("id") or nested.get("message_id") or "")
        return {
            "ok": True,
            "sent": True,
            "deviceId": device,
            "httpStatus": r.status_code,
            "messageId": message_id,
            "status": status,
        }

    result = attempt(payload)
    if result.get("ok") or not allow_lid_fallback:
        return result
    target = str(payload.get("to") or "").strip()
    if (
        result.get("httpStatus") == 400
        and "invalid_number" in str(result.get("error") or "").lower()
        and "@" not in target
        and target.isdigit()
        and 14 <= len(target) <= 15
    ):
        lid_jid = f"{target}@lid"
        retry_payload = dict(payload)
        retry_payload["to"] = lid_jid
        retried = attempt(retry_payload)
        retried["lidFallback"] = True
        retried["routedAs"] = lid_jid
        retried["via"] = "messages"
        if retried.get("ok"):
            return retried
        errors = [str(result.get("error") or ""), str(retried.get("error") or "")]
        combined = " | ".join(err for err in errors if err)
        if combined:
            retried["error"] = combined[:700]
        return retried
    return result

def _response_detail(response: Any) -> str:
    """Best-effort short error/message text from a requests response."""
    try:
        data = response.json()
        if isinstance(data, dict):
            for key in ("error", "message", "detail", "msg"):
                value = data.get(key)
                if isinstance(value, dict):
                    value = value.get("message") or value.get("detail") or json.dumps(value, ensure_ascii=False)
                if value:
                    return str(value)[:240]
        return json.dumps(data, ensure_ascii=False)[:240]
    except Exception:
        return str(getattr(response, "text", "") or "").strip()[:240]


def _wagate_test(
    to: str = "",
    message: str = "",
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    device_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate the WaGate token via /devices and optionally send a test message."""
    base = str(
        base_url if base_url and str(base_url).strip() else WA_API_URL
        or "https://wagate.opendrap.website/v1"
    ).strip().rstrip("/")
    api_token = str(token if token is not None else WA_API_TOKEN or "").strip()
    if not api_token:
        return {
            "ok": False,
            "tokenValid": False,
            "stage": "config",
            "error": "WaGate token is missing. Save your token first.",
        }
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        response = requests.get(f"{base}/devices", headers=headers, timeout=12)
    except Exception as exc:
        return {
            "ok": False,
            "tokenValid": False,
            "stage": "devices",
            "error": f"Could not reach WaGate at {base}: {str(exc)[:200]}",
        }
    if not response.ok:
        detail = _response_detail(response)
        return {
            "ok": False,
            "tokenValid": response.status_code not in (401, 403),
            "httpStatus": response.status_code,
            "stage": "devices",
            "error": f"WaGate rejected the token or URL (HTTP {response.status_code})"
            + (f": {detail}" if detail else ""),
        }
    try:
        payload = response.json()
    except Exception:
        payload = {}
    if isinstance(payload, dict):
        raw_devices = payload.get("devices")
        if not isinstance(raw_devices, list):
            raw_devices = payload.get("data") if isinstance(payload.get("data"), list) else []
    elif isinstance(payload, list):
        raw_devices = payload
    else:
        raw_devices = []
    devices: List[Dict[str, str]] = []
    connected_devices: List[Dict[str, str]] = []
    for item in raw_devices:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or item.get("state") or "").strip()
        device = {
            "id": str(item.get("id") or item.get("deviceId") or item.get("name") or ""),
            "name": str(item.get("name") or item.get("id") or ""),
            "status": status or "unknown",
        }
        devices.append(device)
        if status.lower() in ("connected", "online", "open", "ready", "active"):
            connected_devices.append(device)
    selected = (connected_devices or devices or [{}])[0]
    configured_device = str(
        device_id if device_id and str(device_id).strip() else WA_DEVICE_ID or ""
    ).strip()
    selected_device_id = configured_device or str(selected.get("id") or "")
    result: Dict[str, Any] = {
        "ok": True,
        "tokenValid": True,
        "httpStatus": response.status_code,
        "devices": devices[:20],
        "connected": bool(connected_devices),
        "deviceId": selected_device_id,
        "deviceName": str(selected.get("name") or ""),
        "deviceStatus": str(selected.get("status") or ""),
    }
    test_to = str(to or "").strip()
    if not selected_device_id:
        result.update({
            "ok": not bool(test_to),
            "stage": "device",
            "warning": "Token is valid, but no WhatsApp device is connected.",
            "message": "Token is valid, but no WhatsApp device is connected. Pair a device in WaGate first.",
        })
        if test_to:
            result["error"] = result["message"]
        return result
    if not test_to:
        result["message"] = (
            f"Token is valid — connected to WaGate "
            f"({len(devices)} device(s) found)."
        )
        return result
    number = _wa_number(test_to)
    body = str(message or "").strip() or (
        "Hello! This is a test message from DAM WhatsApp Agent. "
        "Your WaGate connection is working."
    )
    send_url = f"{base}/devices/{quote(str(selected_device_id), safe='')}/messages"
    try:
        sent = requests.post(
            send_url,
            json={"to": number, "text": body},
            headers=headers,
            timeout=15,
        )
    except Exception as exc:
        result.update({
            "ok": False,
            "sent": False,
            "stage": "send",
            "to": number,
            "error": f"WaGate token is valid, but the test message could not be sent: {str(exc)[:200]}",
        })
        return result
    if not sent.ok:
        detail = _response_detail(sent)
        result.update({
            "ok": False,
            "sent": False,
            "stage": "send",
            "to": number,
            "sendHttpStatus": sent.status_code,
            "error": f"WaGate token is valid, but sending failed (HTTP {sent.status_code})"
            + (f": {detail}" if detail else ""),
        })
        return result
    try:
        send_data = sent.json()
    except Exception:
        send_data = {}
    message_id = ""
    if isinstance(send_data, dict):
        message_id = str(
            send_data.get("message_id") or send_data.get("messageId") or send_data.get("id") or ""
        )
        nested = send_data.get("data")
        if not message_id and isinstance(nested, dict):
            message_id = str(nested.get("message_id") or nested.get("id") or "")
    result.update({
        "ok": True,
        "sent": True,
        "to": number,
        "sendHttpStatus": sent.status_code,
        "messageId": message_id,
        "message": f"Token is valid and test message sent to {number}.",
    })
    return result


def send_text(
    to: str,
    body: str,
    device_id: Optional[str] = None,
    allow_lid_fallback: bool = False,
) -> Dict[str, Any]:
    return _wagate_post(
        {"to": _wa_number(to), "text": body},
        device_id=device_id,
        allow_lid_fallback=allow_lid_fallback,
    )


def send_buttons(
    to: str,
    body: str,
    buttons: List[Dict[str, str]],
    device_id: Optional[str] = None,
    allow_lid_fallback: bool = False,
) -> Dict[str, Any]:
    """WaGate sends native quick replies through templates; plain text options always work."""
    labels = [str(button.get("title") or "").strip() for button in buttons[:3]]
    ids = [str(button.get("id") or "").strip() for button in buttons[:3]]
    lines = [f"{index}. {label}" for index, label in enumerate(labels, 1) if label]
    if not lines:
        return send_text(
            to, body, device_id=device_id, allow_lid_fallback=allow_lid_fallback
        )
    _WA_OPTIONS[to] = (time.time() + 900, ids)
    return send_text(
        to,
        f"{body}\n\n" + "\n".join(lines) + "\n\nReply with the number.",
        device_id=device_id,
        allow_lid_fallback=allow_lid_fallback,
    )


def button_from_text(to: str, text: str) -> Optional[str]:
    """Map a numeric WhatsApp reply ("1", "2", ...) back to the last quick-reply id."""
    cleaned = (text or "").strip()
    if not cleaned.isdigit():
        return None
    stored = _WA_OPTIONS.get(to)
    if not stored:
        return None
    expires, ids = stored
    if time.time() > expires:
        _WA_OPTIONS.pop(to, None)
        return None
    index = int(cleaned) - 1
    if 0 <= index < len(ids):
        _WA_OPTIONS.pop(to, None)
        return ids[index] or None
    return None


def deliver(
    to: str,
    replies: List[Dict[str, Any]],
    device_id: Optional[str] = None,
    allow_lid_fallback: bool = False,
) -> Dict[str, Any]:
    results: List[Dict[str, Any]] = []
    for msg in replies:
        if msg["type"] == "text":
            results.append(send_text(
                to, msg["body"], device_id=device_id,
                allow_lid_fallback=allow_lid_fallback,
            ))
        elif msg["type"] == "template":
            sent = send_template(to, msg["name"], msg["language"], device_id=device_id,
                                 allow_lid_fallback=allow_lid_fallback)
            if sent.get("ok"):
                _session(to).setdefault("templates_sent", []).append(msg["name"])
            results.append(sent)
        elif msg["type"] == "buttons":
            results.append(send_buttons(
                to, msg["body"], msg.get("buttons", []),
                device_id=device_id, allow_lid_fallback=allow_lid_fallback,
            ))
    sent = sum(1 for result in results if result.get("ok"))
    errors = [str(result.get("error")) for result in results if not result.get("ok") and result.get("error")]
    message_ids = [str(result.get("messageId")) for result in results if result.get("messageId")]
    devices = [str(result.get("deviceId")) for result in results if result.get("deviceId")]
    return {
        "ok": bool(results) and sent == len(results),
        "sent": sent,
        "total": len(results),
        "errors": errors,
        "error": "; ".join(errors)[:500],
        "messageIds": message_ids,
        "deviceId": (device_id or (devices[0] if devices else "")),
        "results": results,
    }


# --------------------------------------------------------------------------
# Reply construction
# --------------------------------------------------------------------------


def text_msg(body: str) -> Dict[str, Any]:
    return {"type": "text", "body": body}


def _result(agent: Dict[str, Any], replies: List[Dict[str, Any]], engine: str = "flow",
            switched: bool = False, session: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "ok": True,
        "agent": public_agent(agent),
        "replies": replies,
        "engine": engine,
        "switched": switched,
        "active": _STATE.get("active"),
        "booking": bool(session and session.get("booking")),
    }


def _greeting_pack(agent: Dict[str, Any], engine: str = "flow") -> List[Dict[str, Any]]:
    return [text_msg(agent["greeting"])]


def _handoff(agent: Dict[str, Any], reason: str = "") -> List[Dict[str, Any]]:
    if agent["id"] == "clinic":
        body = (
            "I don't have that detail on hand. Please call or WhatsApp the front desk on "
            f"{PHONE} and the team will help you right away."
        )
    elif agent["id"] == "freelance":
        body = (
            "I don't have that detail handy. Tell me what you want built, any deadline and your "
            f"budget range, and I'll come back with a scope — email {EMAIL}."
        )
    else:
        body = (
            "I don't have that detail handy. Share the role/JD, company and location, and "
            f"Dhamotharan can follow up directly — email {EMAIL} or WhatsApp {PHONE}."
        )
    if reason:
        body = reason + " " + body
    return [text_msg(body)]


def _notify_owner(subject: str, detail: str) -> None:
    if OWNER_NUMBER:
        send_text(OWNER_NUMBER, f"🔔 {subject}\n{detail}")


# --------------------------------------------------------------------------
# Booking flow (clinic)
# --------------------------------------------------------------------------


def _start_booking(sess: Dict[str, Any], agent: Dict[str, Any]) -> List[Dict[str, Any]]:
    sess["booking"] = {"step": "name", "data": {}}
    return [text_msg(agent["buttons"]["C_BOOK"]["text"])]


def _booking_reply(sess: Dict[str, Any], text: str, agent: Dict[str, Any]) -> List[Dict[str, Any]]:
    booking = sess.get("booking") or {}
    step = booking.get("step")
    data = booking.setdefault("data", {})
    low = text.strip().lower()

    if low in ("cancel", "stop", "reset", "start over"):
        sess["booking"] = None
        return [text_msg("No problem — the appointment request is cancelled. Anything else I can help with?")]

    if step == "name":
        if len(text.strip()) < 2:
            return [text_msg("Please share the patient's full name so I can book the slot.")]
        data["name"] = text.strip()[:80]
        booking["step"] = "slot"
        return [text_msg(
            f"Thanks, {data['name']}. What date and time would you prefer? "
            "For example: “tomorrow 5:30 PM” or “Saturday morning”."
        )]

    if step == "slot":
        data["slot"] = text.strip()[:80]
        booking["step"] = "phone"
        return [text_msg("Got it. What is the best 10-digit mobile number for the confirmation?")]

    if step == "phone":
        digits = re.sub(r"\D", "", text)
        if len(digits) < 10:
            return [text_msg("That doesn't look like a valid mobile number. Please share 10 digits, e.g. 9876543210.")]
        data["phone"] = digits[-12:]
        booking["step"] = "confirm"
        ref = "CL-" + str(1000 + (abs(hash(data["name"] + data["phone"])) % 9000))
        data["ref"] = ref
        _notify_owner(
            "New clinic appointment request",
            f"{data['name']} · {data['slot']} · {data['phone']} · ref {ref}",
        )
        sess["booking"] = None
        return [text_msg(
            "All set ✅\n"
            f"Name: {data['name']}\nPreferred slot: {data['slot']}\nMobile: {data['phone']}\n"
            f"Reference: {ref}\n\n"
            "Our front desk will confirm the slot on WhatsApp shortly. Please arrive 10 minutes early "
            "with any previous prescriptions or reports. Reply CANCEL at least 2 hours before the slot to release it."
        )]

    sess["booking"] = None
    return _greeting_pack(agent)


# --------------------------------------------------------------------------
# AI + knowledge-base answers
# --------------------------------------------------------------------------


def _agent_knowledge_kb(agent: Dict[str, Any]) -> Tuple[Any, bool]:
    """Resolve the KB for an agent. Returns (kb, is_uploaded_document)."""
    knowledge = _effective_knowledge(agent).strip().lower()
    if knowledge in ("", "profile", "clinic"):
        return KNOWLEDGE.get("profile", PROFILE_KB), False
    scope = CONFIG_OVERRIDE.get("uid") or "global"
    doc_kb = _document_knowledge(scope, knowledge)
    if doc_kb is not None:
        return doc_kb, True
    if agent.get("id") == "clinic":
        return KNOWLEDGE.get("clinic", CLINIC_KB), False
    return KNOWLEDGE.get("profile", PROFILE_KB), False


def _kb_answer(agent: Dict[str, Any], question: str) -> Optional[str]:
    kb, is_doc = _agent_knowledge_kb(agent)
    if agent.get("custom") and not is_doc:
        # Custom agents without an uploaded document only carry a description.
        description = agent.get("description") or "I'm here to help with this inbox."
        return f"{description}\n\nTell me a bit more and I'll take it from there."
    query = question
    if agent["id"] == "clinic":
        if re.search(r"\b(time|timing|timings|hour|hours|open|close|closing)\b", question, re.I):
            query += " hours Monday Saturday Sunday open closed"
        elif re.search(r"\b(fee|fees|cost|price|charge|insurance|billing)\b", question, re.I):
            query += " consultation fees insurance cashless Rs"
        elif re.search(r"\b(appoint|appointment|book|booking)\b", question, re.I):
            query += " appointments book WhatsApp name date time reference"
    threshold = 0.35 if is_doc else 1.2
    hits = [chunk for score, chunk in kb.rank(query, k=3) if score >= threshold]
    if not hits:
        return None
    snippet = hits[0].strip()
    if len(snippet) > 420:
        cut = snippet[:420]
        snippet = cut[: cut.rfind(".") + 1] if "." in cut else cut
    lead = "Good question —"
    if is_doc:
        lead = "I found this in the document:"
    elif agent["id"] == "clinic":
        lead = "From the clinic information:"
    return f"{lead} {snippet}\n\nWant me to help with anything else?"


_CONVERSATION_STYLE = """Conversation style: if the agent instructions above give you a name or persona, that is who you are — use that name and role when asked who you are. If no persona is given, your name is DAM AI, the WhatsApp assistant for this workspace; say you are DAM AI when asked. Never call yourself Nemotron, Llama, GPT, a language model, or mention NVIDIA, Meta or any model provider. Talk like a real, helpful person messaging on WhatsApp. Be warm, direct and natural, using contractions and varied sentence length. Avoid keyword lists, resume-speak, numbered options, menu prompts and phrases like "as an AI". Never send interactive buttons. Use at most three short bullets only when the user asks for a list. Ask at most one clarifying question when useful, and use recent messages to understand short follow-ups. Keep the reply to two to four sentences unless the user asks for more detail. Do not mention retrieval, knowledge bases or being an AI assistant."""


def _retrieval_query(question: str, history: List[Dict[str, str]]) -> str:
    recent = [
        str(message.get("content") or "")
        for message in history[-4:]
        if message.get("role") == "user"
    ]
    if not recent:
        return question
    words = set(re.findall(r"[a-z']+", question.lower()))
    follow_up = (
        len(question.split()) <= 10
        or bool(words & {"it", "that", "this", "they", "their"})
        or "what about" in question.lower()
    )
    if not follow_up:
        return question
    return " ".join((recent[-2:] + [question])[-3:])[:600]


def _llm_settings() -> Tuple[str, str, str]:
    """Return ``(url, api_key, model)`` for the LLM provider in use.

    ``NVIDIA_API_KEY`` wins; otherwise an ``nvapi-`` key saved in the UI's key
    field selects NVIDIA and any other key keeps using Groq.
    """
    env_key = os.environ.get("NVIDIA_API_KEY", "").strip()
    saved_key = GROQ_API_KEY.strip()
    if not env_key and not saved_key.startswith("nvapi-"):
        return GROQ_URL, saved_key, GROQ_MODEL
    model = os.environ.get("NVIDIA_MODEL", "").strip()
    if not model:
        # Accounts are created with a Groq default model, which NVIDIA rejects.
        saved_model = GROQ_MODEL.strip()
        model = (
            saved_model
            if saved_model and saved_model != "meta-llama/llama-3.1-8b-instant"
            else NVIDIA_DEFAULT_MODEL
        )
    return NVIDIA_URL, env_key or saved_key, model


def _groq_answer(agent: Dict[str, Any], question: str, history: List[Dict[str, str]]) -> Optional[str]:
    url, api_key, model = _llm_settings()
    if not api_key:
        return None
    kb, is_doc = _agent_knowledge_kb(agent)
    threshold = 0.35 if is_doc else 1.0
    retrieval_question = _retrieval_query(question, history)
    context = "\n\n".join(
        chunk for score, chunk in kb.rank(retrieval_question, k=4) if score >= threshold
    ) or "(no matching context)"
    system = (
        agent.get("prompt", "")
        + "\n\n"
        + _CONVERSATION_STYLE
        + "\n\nCONTEXT:\n"
        + context
    )
    messages = [{"role": "system", "content": system}]
    messages += history[-8:]
    messages.append({"role": "user", "content": question})
    body: Dict[str, Any] = {"model": model, "temperature": 0.45, "max_tokens": 450, "messages": messages}
    if url == NVIDIA_URL:
        body["stream"] = False
        if "nemotron" in model:
            # Reasoning is slow and can use up max_tokens before any reply.
            body["chat_template_kwargs"] = {"enable_thinking": False}
    try:
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=body,
            timeout=25,
        )
        r.raise_for_status()
        return (r.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception as exc:  # pragma: no cover - network dependent
        print("llm error:", exc)
        return None


def _agent_for(sess: Dict[str, Any]) -> Dict[str, Any]:
    """This customer's agent if one was chosen for them, else the live agent."""
    return get_agent(sess["agent"]) if sess.get("agent") else active_agent()


def route_message(sender: str, text: str) -> Optional[Dict[str, str]]:
    """Let the model choose this customer's agent. Returns a template to send, if any."""
    sess = _session(sender)
    url, key, _ = _llm_settings()
    low = (text or "").strip().lower()
    if (url != NVIDIA_URL or not key or not low or low in STOP_WORDS
            or sess.get("opted_out") or sess.get("booking") or detect_switch(low)):
        return None
    model = os.environ.get("NVIDIA_TOOL_MODEL", "").strip() or NVIDIA_DEFAULT_MODEL
    agent_id, template = agent_tools.decide(
        url, key, model, all_agents(), _agent_for(sess)["id"],
        agent_tools.fetch_templates(WA_API_URL, WA_API_TOKEN), sess.get("history", []), text,
    )
    if agent_id:
        sess["agent"] = agent_id
    if template and template["name"] in sess.get("templates_sent", []):
        return None
    return template


def media_reply(sender: str, media: Dict[str, str]) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Return ``(transcript, None)`` for a voice note, or ``(label, result)`` to send as is."""
    sess = _session(sender)
    agent = _agent_for(sess)
    label = "[voice note]" if media["kind"] == "audio" else "[photo]"
    url, key, _ = _llm_settings()
    try:
        if url != NVIDIA_URL or not key:
            raise ValueError("voice and image need an NVIDIA key")
        raw = media_tools.load_bytes(media, WA_API_URL, WA_API_TOKEN)
        if media["kind"] == "audio":
            heard = media_tools.transcribe(url, key, media_tools.to_wav(raw))
            if not heard:
                raise ValueError("empty transcript")
            return heard, None
        caption = media.get("caption", "")
        system = agent.get("prompt", "") + "\n\n" + _CONVERSATION_STYLE
        answer = media_tools.describe(url, key, system, media_tools.image_data_url(raw), caption)
        if not answer:
            raise ValueError("empty answer")
        sess.setdefault("history", []).extend([
            {"role": "user", "content": f"{label} {caption}".strip()},
            {"role": "assistant", "content": answer},
        ])
        sess["history"] = sess["history"][-10:]
        return label, _result(agent, [text_msg(answer)], engine="ai", session=sess)
    except Exception as exc:
        print("media error:", exc)
        what = "voice note" if media["kind"] == "audio" else "photo"
        sorry = f"Sorry, I couldn't open that {what}. Could you type your message instead?"
        return label, _result(agent, [text_msg(sorry)], engine="flow", session=sess)


def ai_answer(agent: Dict[str, Any], question: str, sess: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
    history = sess.get("history", [])
    answer = _groq_answer(agent, question, history)
    engine = "ai"
    if not answer:
        answer = _kb_answer(agent, _retrieval_query(question, history))
        engine = "kb"
    if not answer or "HANDOFF" in answer.upper():
        return _handoff(agent), "handoff"
    sess.setdefault("history", []).extend([
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
    ])
    sess["history"] = sess["history"][-10:]
    replies = [text_msg(answer)]
    return replies, engine


# --------------------------------------------------------------------------
# Agent switching helpers
# --------------------------------------------------------------------------

_SWITCH_VERB_RE = re.compile(
    r"\b(switch\s+to|switch|use|activate|enable|talk\s+to|route\s+to|hand\s*over|stop)\b",
    re.IGNORECASE,
)


def _agent_mentions(text: str) -> List[Tuple[int, str]]:
    """Return ``(position, agent_id)`` for every agent named in the text."""
    lowered = (text or "").lower()
    found: List[Tuple[int, str]] = []
    for agent in all_agents():
        aliases = {agent["id"], agent["name"].lower(), agent["name"].lower().replace(" agent", "")}
        for alias in aliases:
            pos = lowered.rfind(alias)
            if pos >= 0:
                found.append((pos, agent["id"]))
                break
    return sorted(found)


def detect_switch(text: str) -> Optional[str]:
    """Understands "stop recruiter and use clinic" — the last agent mentioned wins."""
    if not text:
        return None
    verbs = [m.group(1).lower().replace("  ", " ") for m in _SWITCH_VERB_RE.finditer(text)]
    if not verbs:
        return None
    mentions = _agent_mentions(text)
    if not mentions:
        return None
    # A bare "stop recruiter" is not a switch — it is handled as a pause request.
    if all(v == "stop" for v in verbs) and len(mentions) == 1:
        return None
    return mentions[-1][1]


def detect_domain(text: str) -> Tuple[Optional[str], int]:
    """Best matching agent domain and its keyword score."""
    tokens = set(tokenize(text))
    best: Optional[str] = None
    best_score = 0
    for agent in all_agents():
        score = len(tokens & {_stem(k) for k in agent.get("keywords", []) if k})
        if score > best_score:
            best, best_score = agent["id"], score
    return best, best_score


# --------------------------------------------------------------------------
# Core router
# --------------------------------------------------------------------------


def build_reply(user: str, text: str = "", button_id: Optional[str] = None) -> Dict[str, Any]:
    text = (text or "").strip()
    low = text.lower()
    sess = _session(user)
    agent = _agent_for(sess)

    # 1) Explicit switch commands, e.g. "use clinic" or "stop recruiter and use clinic"
    target = detect_switch(low)
    if target:
        sess.pop("agent", None)
    if target and target != agent["id"]:
        set_active_agent(target)
        agent = get_agent(target)
        return _result(
            agent,
            [text_msg(f"Switched ✅ {agent['name']} is now handling this conversation.")] + _greeting_pack(agent),
            engine="switch",
            switched=True,
            session=sess,
        )
    if target and target == agent["id"]:
        return _result(
            agent,
            [text_msg(f"{agent['name']} is already handling this inbox ✅")] + _greeting_pack(agent),
            session=sess,
        )

    # 2) Opt-out
    if low in STOP_WORDS:
        sess["opted_out"] = True
        sess["booking"] = None
        return _result(agent, [text_msg("You've been unsubscribed. Reply START anytime to reconnect.")],
                       session=sess)

    if sess.get("opted_out") and low not in ("start", "hi", "hello"):
        return _result(agent, [text_msg("You're unsubscribed. Reply START to reconnect.")], session=sess)
    if sess.get("opted_out"):
        sess["opted_out"] = False

    # 3) Booking slot-filling takes priority over free text
    if sess.get("booking") and not button_id:
        return _result(agent, _booking_reply(sess, text, agent), session=sess)

    # 4) Cancel / reset
    if low in ("cancel", "reset", "start over"):
        sess["booking"] = None
        return _result(agent, _greeting_pack(agent), session=sess)

    # 5) Button payloads
    if button_id:
        bid = button_id.strip()
        if bid.startswith("SWITCH_TO_"):
            target = bid[len("SWITCH_TO_"):].lower()
            if set_active_agent(target):
                agent = get_agent(target)
                return _result(agent, [text_msg(f"Switched ✅ {agent['name']} is now live.")] + _greeting_pack(agent),
                               engine="switch", switched=True, session=sess)
        quick_by_id = {q["id"]: q for q in agent.get("quick_replies", [])}
        spec = agent.get("buttons", {}).get(bid)
        if spec and spec.get("booking"):
            return _result(agent, _start_booking(sess, agent), session=sess)
        quick = quick_by_id.get(bid)
        if quick:
            replies, engine = ai_answer(agent, quick["title"], sess)
            return _result(agent, replies, engine=engine, session=sess)
        if spec:
            return _result(agent, [text_msg(spec.get("text", ""))], session=sess)

    # 6) Greetings / empty message
    if not text:
        return _result(agent, _greeting_pack(agent), session=sess)
    if low in GREETINGS:
        if sess.get("history"):
            replies, engine = ai_answer(agent, text, sess)
            return _result(agent, replies, engine=engine, session=sess)
        return _result(agent, _greeting_pack(agent), session=sess)

    # 8) Someone asks about another agent's domain while one is live
    other_id, other_score = detect_domain(text)
    active_score = len(set(tokenize(text)) & {_stem(k) for k in agent.get("keywords", []) if k})
    if not sess.get("agent") and other_id and other_id != agent["id"] and other_score >= 3 and other_score >= active_score + 2:
        other = get_agent(other_id)
        return _result(agent, [
            text_msg(
                f"It sounds like you need the {other['name']}. Only one agent is live on this inbox right now, "
                f"so I can switch if you'd like. Just say 'use {other_id}' and I'll switch."
            )
        ], session=sess)

    # 9) Free-form question → Groq, with KB fallback
    replies, engine = ai_answer(agent, text, sess)
    return _result(agent, replies, engine=engine, session=sess)


# --------------------------------------------------------------------------
# Inbound WhatsApp parsing
# --------------------------------------------------------------------------


def _incoming_device_id(data: Any) -> Optional[str]:
    """Extract the WaGate device that received the webhook message."""
    if not isinstance(data, dict):
        return None
    sources: List[Dict[str, Any]] = [data]
    for key in ("data", "payload"):
        nested = data.get(key)
        if isinstance(nested, dict):
            sources.append(nested)
    for source in sources:
        for key in ("device_id", "deviceId"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        device = source.get("device")
        if isinstance(device, dict):
            value = device.get("id") or device.get("device_id") or device.get("deviceId")
            if isinstance(value, str) and value.strip():
                return value.strip()
        elif isinstance(device, str) and device.strip():
            return device.strip()
    return None


def _is_outgoing_payload(data: Dict[str, Any]) -> bool:
    """Detect echoes of messages sent by the connected WhatsApp account itself."""
    sources: List[Any] = [data]
    for key in ("data", "payload"):
        nested = data.get(key)
        if isinstance(nested, dict):
            sources.append(nested)
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("from_me", "fromMe", "isFromMe", "is_from_me", "outgoing", "sent"):
            if source.get(key) is True:
                return True
        direction = str(source.get("direction") or source.get("type") or "").strip().lower()
        if direction in ("out", "outgoing", "sent", "message.sent", "message.outgoing"):
            return True
        message = source.get("message")
        if isinstance(message, dict):
            for key in ("from_me", "fromMe", "isFromMe", "is_from_me"):
                if message.get(key) is True:
                    return True
    return False


def _iter_group_sources(data: Any) -> Iterable[Dict[str, Any]]:
    seen: set[int] = set()

    def walk(value: Any, depth: int = 0) -> Iterable[Dict[str, Any]]:
        if not isinstance(value, dict) or depth > 5 or id(value) in seen:
            return
        seen.add(id(value))
        yield value
        for key in ("data", "payload", "message", "key", "value"):
            child = value.get(key)
            if isinstance(child, dict):
                yield from walk(child, depth + 1)
        entry = value.get("entry")
        if isinstance(entry, list):
            for item in entry[:1]:
                if not isinstance(item, dict):
                    continue
                changes = item.get("changes")
                if not isinstance(changes, list):
                    continue
                for change in changes[:1]:
                    if not isinstance(change, dict):
                        continue
                    nested = change.get("value")
                    if isinstance(nested, dict):
                        yield from walk(nested, depth + 1)
                    messages = nested.get("messages")
                    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
                        yield from walk(messages[0], depth + 1)

    yield from walk(data)


def _group_identity(data: Any) -> Optional[str]:
    for source in _iter_group_sources(data):
        objects = [source]
        message = source.get("message")
        if isinstance(message, dict):
            objects.append(message)
        key = source.get("key")
        if isinstance(key, dict):
            objects.append(key)
        for obj in objects:
            if any(obj.get(flag) is True for flag in _GROUP_FLAG_KEYS):
                return "group"
            for field in _GROUP_ID_KEYS:
                value = obj.get(field)
                if _is_group_jid(value):
                    return str(value).strip()
    return None


def parse_incoming(data: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], str, Optional[str]]:
    """Accept WaGate envelope/flat events and Meta Cloud API-shaped payloads."""
    event = str(data.get("event") or data.get("type") or "").lower()
    if event and event not in ("message.received", "message"):
        return None, None, "", None
    if _is_outgoing_payload(data):
        return None, None, "", None
    if _group_identity(data):
        return None, None, "", None

    # Meta Cloud API shape: entry[0].changes[0].value.messages[0]
    try:
        msg = data["entry"][0]["changes"][0]["value"]["messages"][0]
        mtype = msg["type"]
        text, btn = "", None
        if mtype == "text":
            text = msg["text"]["body"]
        elif mtype == "interactive":
            it = msg["interactive"]
            btn = (it.get("button_reply") or it.get("list_reply") or {}).get("id")
            text = (it.get("button_reply") or it.get("list_reply") or {}).get("title", "")
        elif mtype == "button":
            btn = msg["button"].get("payload") or msg["button"].get("text")
            text = msg["button"].get("text", "")
        return msg.get("from"), msg.get("id"), text, btn
    except (KeyError, IndexError, TypeError):
        pass

    # WaGate shape: {event, from, message, message_id} (optionally wrapped in data/payload)
    source: Dict[str, Any] = data
    for key in ("data", "payload"):
        nested = source.get(key)
        if isinstance(nested, dict):
            source = nested
            break

    contact = source.get("contact") if isinstance(source.get("contact"), dict) else {}
    sender = (
        source.get("from") or source.get("sender") or source.get("number")
        or source.get("phone") or (contact.get("id") if isinstance(contact, dict) else None)
    )
    message_id = (
        source.get("message_id") or source.get("id")
        or data.get("message_id") or data.get("id")
    )
    button = source.get("button_id") or source.get("button") or source.get("payload")
    text: Any = ""

    raw_message = source.get("message")
    if isinstance(raw_message, str):
        text = raw_message
    elif isinstance(raw_message, dict):
        text = (
            raw_message.get("text") or raw_message.get("body")
            or raw_message.get("caption") or raw_message.get("transcript") or ""
        )
        message_id = (
            message_id or raw_message.get("wamid")
            or raw_message.get("id") or raw_message.get("message_id")
        )
        button = button or raw_message.get("button_id") or raw_message.get("payload")
        interactive = raw_message.get("interactive")
        if isinstance(interactive, dict):
            reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
            button = button or reply.get("id")
            text = text or reply.get("title", "")
    if not text:
        text = (
            source.get("text") or source.get("body")
            or source.get("caption") or source.get("transcript") or ""
        )
    if isinstance(text, dict):
        text = text.get("body") or text.get("text") or ""
    if not button and isinstance(source.get("interactive"), dict):
        reply = source["interactive"].get("button_reply") or source["interactive"].get("list_reply") or {}
        button = reply.get("id")
        text = text or reply.get("title", "")
    return sender, message_id, str(text or ""), button


_SEEN: Dict[str, float] = {}
_SEEN_LOCK = threading.Lock()
_SEEN_TTL = 3600
_MESSAGE_DEDUPE_TTL = 24 * 60 * 60
_CONTENT_DEDUPE_TTL = 60


def _claim_local_seen(key: str, ttl: int) -> bool:
    """Return True when ``key`` was not already claimed in this process."""
    now = time.time()
    with _SEEN_LOCK:
        if len(_SEEN) > 5000:
            for stale in [k for k, exp in _SEEN.items() if exp <= now]:
                _SEEN.pop(stale, None)
        expires = _SEEN.get(key)
        if expires and expires > now:
            return False
        _SEEN[key] = now + max(1, int(ttl))
        return True


def _seen(msg_id: Optional[str]) -> bool:
    if not msg_id:
        return False
    return not _claim_local_seen(f"msg:{msg_id}", _SEEN_TTL)


def _db_claim_message(key: str, ttl: int) -> Optional[bool]:
    """Atomically claim a webhook key in Postgres. None when DB is unavailable."""
    conn = _db_connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO dam_webhook_messages (key, expires_at)
                VALUES (%s, NOW() + make_interval(secs => %s))
                ON CONFLICT (key) DO UPDATE
                    SET expires_at = EXCLUDED.expires_at
                    WHERE dam_webhook_messages.expires_at < NOW()
                RETURNING key
                """,
                (key, int(ttl)),
            )
            row = cur.fetchone()
        conn.commit()
        return row is not None
    except Exception as exc:
        conn.rollback()
        print("Postgres claim message error:", str(exc)[:180])
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _redis_claim_message(key: str, ttl: int) -> Optional[bool]:
    """Atomically claim a webhook key in Upstash Redis. None when unavailable."""
    if not _redis_available():
        return None
    try:
        r = requests.post(
            f"{REDIS_URL}/set/{quote(key, safe='')}/1",
            params={"NX": "true", "EX": str(int(ttl))},
            headers={"Authorization": f"Bearer {REDIS_TOKEN}"},
            timeout=3,
        )
        r.raise_for_status()
        result = (r.json() or {}).get("result")
        return result == "OK"
    except Exception as exc:  # pragma: no cover - network dependent
        print("redis claim message error:", exc)
        return None


def _nested_message_ids(data: Dict[str, Any]) -> List[str]:
    """Message identifiers carried inside WaGate's nested envelope payload."""
    ids: List[str] = []
    sources: List[Any] = [data]
    for key in ("data", "payload"):
        nested = data.get(key)
        if isinstance(nested, dict):
            sources.append(nested)
    for source in sources:
        if not isinstance(source, dict):
            continue
        message = source.get("message")
        if not isinstance(message, dict):
            continue
        for key in ("wamid", "message_id", "id"):
            value = message.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                text = str(value).strip()
                if text not in ids:
                    ids.append(text)
    return ids


def _claim_incoming(
    scope: str,
    msg_id: Optional[str],
    sender: Optional[str] = None,
    text: str = "",
    button: Optional[str] = None,
    extra_ids: Optional[List[str]] = None,
    include_content: bool = True,
) -> bool:
    """Claim an incoming message by id and a short-lived content fingerprint."""
    scope_key = str(scope or "global").strip().lower() or "global"
    keys: List[Tuple[str, int]] = []
    primary = str(msg_id).strip() if msg_id else ""
    if primary:
        keys.append((f"in:{scope_key}:id:{primary}", _MESSAGE_DEDUPE_TTL))
    for extra in extra_ids or []:
        value = str(extra or "").strip()
        if value and value != primary:
            key = f"in:{scope_key}:id:{value}"
            if all(existing != key for existing, _ in keys):
                keys.append((key, _MESSAGE_DEDUPE_TTL))
    if include_content or not keys:
        raw = f"{sender or ''}\x00{text or ''}\x00{button or ''}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
        keys.append((f"in:{scope_key}:content:{digest}", _CONTENT_DEDUPE_TTL))
    for key, ttl in keys:
        if not _claim_local_seen(key, ttl):
            return False
    for key, ttl in keys:
        shared = _db_claim_message(key, ttl)
        if shared is None:
            shared = _redis_claim_message(key, ttl)
        if shared is False:
            return False
    return True


def _header(headers: Optional[Dict[str, str]], name: str) -> str:
    wanted = name.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == wanted:
            return str(value)
    return ""


def verify_webhook_signature(
    raw_body: bytes,
    signature: str,
    secret: Optional[str] = None,
    tolerance: int = 300,
) -> bool:
    """Verify WaGate's ``t=...,v1=...`` signature (and legacy raw-body HMACs).

    WaGate signs ``<timestamp>.<raw body>`` with HMAC-SHA256 and sends the
    result in ``WAGate-Signature``. Older/custom deployments may send a plain
    hex digest in ``X-Signature``; both formats are accepted.
    """
    secret = WA_WEBHOOK_SECRET if secret is None else secret
    if not secret:
        return True
    signature = (signature or "").strip()
    if not signature:
        return False
    if "t=" in signature and "v1=" in signature:
        timestamp: Optional[int] = None
        signatures: List[str] = []
        for part in signature.split(","):
            key, _, value = part.strip().partition("=")
            key = key.strip()
            value = value.strip()
            if key == "t" and value.isdigit():
                timestamp = int(value)
            elif key == "v1" and value:
                signatures.append(value)
        if timestamp is None or not signatures:
            return False
        if abs(time.time() - timestamp) > max(0, int(tolerance)):
            return False
        expected = hmac.new(
            secret.encode("utf-8"),
            f"{timestamp}.".encode("utf-8") + raw_body,
            hashlib.sha256,
        ).hexdigest()
        return any(hmac.compare_digest(expected, got) for got in signatures)
    if signature.startswith("sha256="):
        signature = signature.split("=", 1)[1].strip()
    mac = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, signature)


# --------------------------------------------------------------------------
# Incoming WaGate webhook / trigger log (per user, durable)
# --------------------------------------------------------------------------

_WAGATE_EVENTS_MEMORY: Dict[str, List[Dict[str, Any]]] = {}
_WAGATE_EVENTS_FILE = os.path.join(DATA_DIR, "wagate_events.json")
_WAGATE_EVENTS_LIMIT = 100


def _normalise_wagate_events(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    events = [item for item in raw if isinstance(item, dict)]
    return events[:_WAGATE_EVENTS_LIMIT]


def _load_wagate_events(scope: str) -> List[Dict[str, Any]]:
    scope = str(scope or "global")
    raw = _db_load_state(f"wagate_events:{scope}")
    if not isinstance(raw, list):
        raw = _redis_get(f"wa:wagate_events:{scope}")
    if not isinstance(raw, list):
        raw = None
        try:
            with open(_WAGATE_EVENTS_FILE, encoding="utf-8") as handle:
                disk = json.load(handle)
            if isinstance(disk, dict) and scope in disk:
                raw = disk.get(scope)
        except Exception:
            raw = None
    if not isinstance(raw, list):
        raw = _WAGATE_EVENTS_MEMORY.get(scope) or []
    events = _normalise_wagate_events(raw)
    _WAGATE_EVENTS_MEMORY[scope] = events
    return events


def _save_wagate_events(scope: str, events: List[Dict[str, Any]]) -> None:
    scope = str(scope or "global")
    events = _normalise_wagate_events(events)
    _WAGATE_EVENTS_MEMORY[scope] = events
    _db_save_state(f"wagate_events:{scope}", events)
    _redis_set(f"wa:wagate_events:{scope}", events)
    try:
        disk_dir = os.path.dirname(_WAGATE_EVENTS_FILE)
        if disk_dir and not os.path.exists(disk_dir):
            os.makedirs(disk_dir, exist_ok=True)
        disk: Dict[str, Any] = {}
        if os.path.exists(_WAGATE_EVENTS_FILE):
            with open(_WAGATE_EVENTS_FILE, encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                disk = loaded
        disk[scope] = events
        with open(_WAGATE_EVENTS_FILE, "w", encoding="utf-8") as handle:
            json.dump(disk, handle, ensure_ascii=False, indent=2)
    except Exception as exc:
        pass


def _list_wagate_events(scope: str, limit: int = 50) -> List[Dict[str, Any]]:
    limit = max(1, min(int(limit or 50), _WAGATE_EVENTS_LIMIT))
    return _load_wagate_events(scope)[:limit]


def _record_wagate_event(scope: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    scope = str(scope or "global")
    events = _load_wagate_events(scope)
    entry: Dict[str, Any] = {
        "id": f"evt_{secrets.token_hex(5)}",
        "at": time.time(),
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    entry.update(fields)
    events = [entry] + events
    _save_wagate_events(scope, events[: _WAGATE_EVENTS_LIMIT])
    return entry


def _safe_record_wagate_event(scope: str, **fields: Any) -> None:
    try:
        _record_wagate_event(scope, fields)
    except Exception as exc:  # logging must never break webhook delivery
        print("Could not record WaGate event:", str(exc)[:160])


def _payload_preview(value: Any, limit: int = 600) -> str:
    try:
        if isinstance(value, (dict, list)):
            text = json.dumps(value, ensure_ascii=False)
        elif isinstance(value, bytes):
            text = value.decode("utf-8", errors="replace")
        else:
            text = str(value or "")
    except Exception:
        text = str(value)
    return text[:limit]


def _reply_preview(replies: Optional[List[Dict[str, Any]]]) -> str:
    for reply in replies or []:
        if isinstance(reply, dict):
            body = reply.get("body") or reply.get("text") or ""
            if body:
                return str(body)[:500]
    return ""


# --------------------------------------------------------------------------
# Contact form messages (public submit, admin-only listing)
# --------------------------------------------------------------------------

_CONTACT_STATE_KEY = "contact_messages"
_CONTACT_MEMORY: List[Dict[str, Any]] = []
_CONTACT_LOCK = threading.Lock()
_CONTACT_KEEP = 1000
_CONTACT_RATE_LIMIT = 5
_CONTACT_RATE_WINDOW = 3600
_CONTACT_FIELD_LIMITS = {
    "name": 120,
    "company": 160,
    "phone": 40,
    "email": 254,
    "topic": 60,
    "message": 4000,
}


def _client_ip(headers: Optional[Dict[str, str]]) -> str:
    forwarded = _header(headers, "x-forwarded-for").split(",")[0].strip()
    if forwarded:
        return forwarded[:64]
    for key in ("x-real-ip", "cf-connecting-ip", "true-client-ip"):
        value = _header(headers, key).strip()
        if value:
            return value[:64]
    return "unknown"


def _admin_emails() -> List[str]:
    raw = os.environ.get("ADMIN_EMAIL", "")
    return [item.strip().lower() for item in re.split(r"[,;\s]+", raw) if item.strip()]


def _is_admin_user(user: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(user, dict):
        return False
    admins = _admin_emails()
    email = str(user.get("email") or "").strip().lower()
    return bool(admins and email and email in admins)


def _load_contact_messages() -> List[Dict[str, Any]]:
    raw = _db_load_state(_CONTACT_STATE_KEY)
    if isinstance(raw, dict):
        raw = raw.get("messages")
    if not isinstance(raw, list):
        raw = list(_CONTACT_MEMORY)
    messages = [item for item in raw if isinstance(item, dict)]
    return messages[-_CONTACT_KEEP:]


def _save_contact_messages(messages: List[Dict[str, Any]]) -> None:
    kept = [item for item in messages if isinstance(item, dict)][-_CONTACT_KEEP:]
    _CONTACT_MEMORY[:] = kept
    _db_save_state(_CONTACT_STATE_KEY, kept)


def _validate_contact_payload(payload: Dict[str, Any]) -> Tuple[Optional[Dict[str, str]], str]:
    fields: Dict[str, str] = {}
    for name, max_len in _CONTACT_FIELD_LIMITS.items():
        raw = payload.get(name)
        value = str(raw if raw is not None else "").strip()
        if len(value) > max_len:
            return None, f"{name} is too long"
        fields[name] = value
    if not fields["name"]:
        return None, "name is required"
    if not fields["message"]:
        return None, "message is required"
    if not fields["phone"] and not fields["email"]:
        return None, "phone or email is required"
    if fields["email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", fields["email"]):
        return None, "email is invalid"
    if not fields["topic"]:
        fields["topic"] = "general"
    return fields, ""


def _send_admin_notification(record: Dict[str, Any]) -> bool:
    recipients = _admin_emails()
    if not recipients:
        return False
    subject = "New contact message from " + str(record.get("name") or "")[:80]
    body = "\n".join([
        "New contact message",
        f"Name: {record.get('name', '')}",
        f"Company: {record.get('company', '')}",
        f"Phone: {record.get('phone', '')}",
        f"Email: {record.get('email', '')}",
        f"Topic: {record.get('topic', '')}",
        "",
        str(record.get("message", "")),
    ])
    try:
        resend_key = os.environ.get("RESEND_API_KEY", "").strip()
        if resend_key:
            sender = os.environ.get("MAIL_FROM") or os.environ.get("SMTP_FROM") or "DAM WhatsApp Agent <onboarding@resend.dev>"
            response = requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json={"from": sender, "to": recipients, "subject": subject, "text": body},
                timeout=8,
            )
            return 200 <= int(getattr(response, "status_code", 0) or 0) < 300
        host = os.environ.get("SMTP_HOST", "").strip()
        if host:
            import smtplib
            import ssl
            from email.message import EmailMessage

            message = EmailMessage()
            message["Subject"] = subject
            message["From"] = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER") or recipients[0]
            message["To"] = ", ".join(recipients)
            message.set_content(body)
            port = int(os.environ.get("SMTP_PORT") or 587)
            context = ssl.create_default_context()
            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=8, context=context) as smtp:
                    user = os.environ.get("SMTP_USER", "").strip()
                    password = os.environ.get("SMTP_PASS", "")
                    if user:
                        smtp.login(user, password)
                    smtp.send_message(message)
            else:
                with smtplib.SMTP(host, port, timeout=8) as smtp:
                    smtp.ehlo()
                    if os.environ.get("SMTP_TLS", "1").strip().lower() not in ("0", "false", "no"):
                        smtp.starttls(context=context)
                        smtp.ehlo()
                    user = os.environ.get("SMTP_USER", "").strip()
                    password = os.environ.get("SMTP_PASS", "")
                    if user:
                        smtp.login(user, password)
                    smtp.send_message(message)
            return True
    except Exception as exc:
        print("Admin contact notification failed:", type(exc).__name__)
    return False


# --------------------------------------------------------------------------
# HTTP routing (shared by Vercel handlers and dev_server.py)
# --------------------------------------------------------------------------

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization, X-User-Id, X-Session-Token, X-User-Session",
    "Cache-Control": "no-store",
}


def _agent_list_payload() -> Dict[str, Any]:
    agents = all_agents()
    active = active_agent()
    return {
        "ok": True,
        "active": active["id"],
        "agents": [public_agent(a) for a in agents],
        "default": DEFAULT_AGENT,
        "storage": "redis" if _redis_available() else "memory",
        "config": {
            "groq": bool(CONFIG_OVERRIDE.get("groqKey", "") or os.environ.get("NVIDIA_API_KEY")),
            "wagate": bool(CONFIG_OVERRIDE.get("wagateToken", "")),
            "uid": CONFIG_OVERRIDE.get("uid", ""),
            "webhookUrl": CONFIG_OVERRIDE.get("webhookUrl", ""),
        },
    }


def route(method: str, path: str, query: Dict[str, List[str]], body: bytes,
          headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], bytes]:
    """Return ``(status, headers, body_bytes)`` for any API request."""
    method = (method or "GET").upper()
    path = (path or "/").split("?")[0].rstrip("/") or "/"
    segment = path.split("/")[-1]
    if segment.endswith(".py"):
        segment = segment[:-3]
    # Vercel files use underscores (send_template.py) while public routes use hyphens.
    if not path.startswith("/api/auth/"):
        segment = segment.replace("_", "-")

    if method == "OPTIONS":
        return 204, CORS_HEADERS, b""

    # Multi-tenant group assistant + per-user MCP gateway routes.
    try:
        import group_agent
        special = group_agent.handle_route(method, path, query, body, headers)
        if special is not None:
            return special
    except Exception as exc:  # pragma: no cover - defensive boundary
        import traceback
        traceback.print_exc()
        return 500, {**CORS_HEADERS, "Content-Type": "application/json"}, json.dumps(
            {"ok": False, "error": f"server error: {str(exc)[:200]}"}
        ).encode("utf-8")

    def respond(status: int, payload: Any) -> Tuple[int, Dict[str, str], bytes]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return status, {**CORS_HEADERS, "Content-Type": "application/json; charset=utf-8"}, data

    # Per-user webhook path: /uid0189/webhook
    parts = [part for part in path.split("/") if part]
    is_auth_path = len(parts) >= 2 and parts[0] == "api" and parts[1] == "auth"
    auth_action_path = parts[2] if is_auth_path and len(parts) >= 3 else None
    uid_path = None
    if segment == "webhook":
        if len(parts) >= 2 and parts[-2].lower() != "api":
            candidate = parts[-2]
            if re.match(r"^uid[a-z0-9]+$", candidate, re.IGNORECASE):
                uid_path = candidate
        if not uid_path:
            query_uid = str((query.get("uid") or [""])[0]).strip()
            if re.match(r"^uid[a-z0-9]+$", query_uid, re.IGNORECASE):
                uid_path = query_uid

    if uid_path:
        activate_user_config(uid_path)
    else:
        header_uid = _header(headers, "x-user-id")
        if header_uid and not is_auth_path:
            header_token = _header(headers, "x-session-token")
            users = _load_users()
            key, user = _find_user(users, uid=header_uid)
            if not user:
                supplied = _client_session(headers=headers)
                if supplied and str(supplied.get("uid") or "") == header_uid:
                    key, user = header_uid, supplied
            if not user or not header_token or not hmac.compare_digest(
                str(user.get("sessionToken", "")), header_token
            ):
                return respond(401, {"ok": False, "error": "invalid session"})
            activate_user_config(key, user)

    # ---------------- public contact form + admin listing ----------------
    if path == "/api/contact":
        if method != "POST":
            return respond(405, {"ok": False, "error": "method not allowed"})
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except Exception:
            return respond(400, {"ok": False, "error": "invalid json"})
        if not isinstance(payload, dict):
            return respond(400, {"ok": False, "error": "invalid json"})
        fields, error = _validate_contact_payload(payload)
        if error:
            return respond(400, {"ok": False, "error": error})
        ip = _client_ip(headers)
        now = time.time()
        with _CONTACT_LOCK:
            messages = _load_contact_messages()
            recent = [
                item for item in messages
                if str(item.get("ip") or "") == ip
                and now - float(item.get("createdAt") or 0) < _CONTACT_RATE_WINDOW
            ]
            if len(recent) >= _CONTACT_RATE_LIMIT:
                return respond(429, {"ok": False, "error": "Too many messages. Please try again later."})
            record = {
                "id": "msg_" + secrets.token_hex(8),
                "createdAt": now,
                "ip": ip,
                **fields,
            }
            messages.append(record)
            _save_contact_messages(messages)
        if _admin_emails():
            _send_admin_notification(record)
        return respond(200, {"ok": True})

    if path in ("/api/contact/messages", "/api/admin/messages", "/api/admin/contact"):
        if method != "GET":
            return respond(405, {"ok": False, "error": "method not allowed"})
        _, admin_user = _auth_user({}, headers, _load_users())
        if not admin_user:
            return respond(401, {"ok": False, "error": "invalid session"})
        if not _is_admin_user(admin_user):
            return respond(403, {"ok": False, "error": "admin only"})
        try:
            limit = int((query.get("limit") or ["200"])[0])
        except (TypeError, ValueError):
            limit = 200
        limit = max(1, min(limit, 500))
        messages = _load_contact_messages()
        ordered = sorted(messages, key=lambda item: float(item.get("createdAt") or 0), reverse=True)[:limit]
        return respond(200, {"ok": True, "messages": ordered})

    # ---------------- health ----------------
    if segment in ("", "api", "index", "health"):
        return respond(200, {
            "ok": True,
            "service": "dam-whatsapp-agent",
            "active": active_agent()["id"],
            "agents": [a["id"] for a in all_agents()],
            "groq": bool(CONFIG_OVERRIDE.get("groqKey", "") or os.environ.get("NVIDIA_API_KEY")),
            "wagate": bool(CONFIG_OVERRIDE.get("wagateToken", "")),
            "uid": CONFIG_OVERRIDE.get("uid", ""),
            "webhookUrl": CONFIG_OVERRIDE.get("webhookUrl", ""),
            "storage": "redis" if _redis_available() else "memory",
        })

    # ---------------- agent state ----------------
    if segment == "agent":
        if method == "GET":
            return respond(200, _agent_list_payload())
        if method == "POST":
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                return respond(400, {"ok": False, "error": "invalid json"})

            custom = payload.get("agents")
            created: List[str] = []
            if isinstance(custom, list) and custom:
                created = register_custom_agents(custom)
            if isinstance(payload.get("knowledgeOverrides"), dict):
                _set_knowledge_overrides(payload.get("knowledgeOverrides"))

            if "active" in payload:
                if not set_active_agent(str(payload.get("active"))):
                    return respond(400, {
                        "ok": False,
                        "error": "unknown agent",
                        "agents": [a["id"] for a in all_agents()],
                    })
            out = _agent_list_payload()
            out["created"] = created
            return respond(200, out)
        return respond(405, {"ok": False, "error": "method not allowed"})

    # ---------------- web chat ----------------
    if segment == "chat":
        if method == "GET":
            # Handy for smoke tests: /api/chat?text=hello&from=demo
            text = (query.get("text") or [""])[0]
            sender = (query.get("from") or ["web-demo"])[0]
            button = (query.get("button") or [None])[0]
            if not text and not button:
                return respond(200, {**_agent_list_payload(), "usage": "POST {from,text,button_id}"})
            result = build_reply(sender, text, button)
            return respond(200, result)
        if method == "POST":
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                return respond(400, {"ok": False, "error": "invalid json"})
            sender = str(payload.get("from") or payload.get("user") or "web-demo")[:64]
            text = str(payload.get("text") or payload.get("message") or "")
            button = payload.get("button_id") or payload.get("button") or payload.get("payload")
            if payload.get("reset"):
                reset_session(sender)
                agent = active_agent()
                return respond(200, _result(agent, _greeting_pack(agent), session=_session(sender)))
            result = build_reply(sender, text, button)
            return respond(200, result)
        return respond(405, {"ok": False, "error": "method not allowed"})

    # ---------------- templates ----------------
    if segment == "templates":
        if method == "GET":
            try:
                url = f"{WA_API_URL.rstrip('/')}/templates"
                r = requests.get(
                    url,
                    headers={"Authorization": f"Bearer {WA_API_TOKEN}", "Accept": "application/json"},
                    timeout=5,
                )
                if r.ok:
                    return respond(200, r.json())
            except Exception as exc:  # pragma: no cover - network dependent
                print("templates fetch error:", exc)
            fallback = [
                {"id": "appointment_reminder", "name": "Appointment Reminder", "language": "en"},
                {"id": "payment_receipt", "name": "Payment Receipt", "language": "en"},
            ]
            return respond(200, fallback)
        return respond(405, {"ok": False, "error": "method not allowed"})

    # ---------------- send a template ----------------
    if segment == "send-template":
        if method == "POST":
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                return respond(400, {"ok": False, "error": "invalid json"})
            to = str(payload.get("to") or "")
            if not to:
                return respond(400, {"ok": False, "error": "missing to"})
            result = send_template(
                to,
                str(payload.get("templateId") or payload.get("template") or ""),
                str(payload.get("language") or "en"),
                payload.get("components") or [],
                device_id=str(payload.get("deviceId") or "").strip() or None,
            )
            return respond(200 if result.get("ok") else 400, result)
        return respond(405, {"ok": False, "error": "method not allowed"})

    # ---------------- WaGate incoming event log + test token/send ----------------
    if segment == "wagate" and not is_auth_path:
        payload: Dict[str, Any] = {}
        if method == "POST":
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                return respond(400, {"ok": False, "error": "invalid json"})
            if not isinstance(payload, dict):
                return respond(400, {"ok": False, "error": "invalid payload"})
        users = _load_users()
        uid_key, user = _auth_user(payload, headers, users)
        if not user:
            return respond(401, {"ok": False, "error": "invalid session"})
        activate_user_config(uid_key, user)
        if method == "GET":
            try:
                limit = int((query.get("limit") or ["50"])[0])
            except Exception:
                limit = 50
            cfg = user.get("config") or {}
            return respond(200, {
                "ok": True,
                "events": _list_wagate_events(uid_key, limit),
                "total": len(_load_wagate_events(uid_key)),
                "configured": bool(cfg.get("wagateToken")),
                "wagateUrl": cfg.get("wagateUrl") or "",
                "deviceId": cfg.get("deviceId") or "",
                "webhookUrl": user.get("webhookUrl") or _webhook_url(uid_key, headers),
                "storage": "postgres" if _HAVE_POSTGRES and DATABASE_URL else (
                    "redis" if _redis_available() else "local"
                ),
            })
        if method != "POST":
            return respond(405, {"ok": False, "error": "method not allowed"})
        action = str(payload.get("action") or "test").strip().lower()
        if action in ("events", "list", "log"):
            try:
                limit = int(payload.get("limit") or 50)
            except Exception:
                limit = 50
            return respond(200, {
                "ok": True,
                "events": _list_wagate_events(uid_key, limit),
                "total": len(_load_wagate_events(uid_key)),
            })
        if action in ("test", "test-send", "test_send", "validate", "send-test", "send_test"):
            base_override = str(payload.get("wagateUrl") or "").strip() or None
            token_override = payload.get("wagateToken")
            if not isinstance(token_override, str) or not token_override.strip():
                token_override = None
            result = _wagate_test(
                to=str(payload.get("to") or "").strip(),
                message=str(payload.get("message") or ""),
                base_url=base_override,
                token=token_override,
                device_id=str(payload.get("deviceId") or "").strip() or None,
            )
            return respond(200 if result.get("ok") else 400, result)
        return respond(400, {"ok": False, "error": "unknown action"})

    # ---------------- WhatsApp / WAGATE webhook ----------------
    if segment == "webhook":
        if method == "GET":
            token = (query.get("hub.verify_token") or [""])[0]
            challenge = (query.get("hub.challenge") or [""])[0]
            accepted = {value for value in (VERIFY_TOKEN, WA_WEBHOOK_SECRET) if value}
            if (token and token in accepted) or (not accepted and not token):
                return 200, {**CORS_HEADERS, "Content-Type": "text/plain"}, challenge.encode()
            return 403, {**CORS_HEADERS, "Content-Type": "text/plain"}, b"forbidden"
        if method == "POST":
            event_scope = uid_path or CONFIG_OVERRIDE.get("uid") or "global"
            signature = (
                _header(headers, "wagate-signature")
                or _header(headers, "x-wagate-signature")
                or _header(headers, "x-signature")
            )
            if not verify_webhook_signature(body, signature):
                _safe_record_wagate_event(
                    event_scope,
                    status="invalid_signature",
                    reason="WaGate signature could not be verified",
                    error=(
                        "Copy the signing secret (starts with whsec_) from WaGate "
                        "Developer Studio → AI agent into Dashboard → WhatsApp → "
                        "WaGate signing secret."
                    ),
                    signatureReceived=bool(signature),
                    payloadPreview=_payload_preview(body),
                )
                return respond(401, {"ok": False, "error": "invalid signature"})
            try:
                data = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                _safe_record_wagate_event(
                    event_scope,
                    status="invalid_json",
                    error="Webhook body was not valid JSON.",
                    payloadPreview=_payload_preview(body),
                )
                return respond(400, {"ok": False, "error": "invalid json"})
            if not isinstance(data, dict):
                _safe_record_wagate_event(
                    event_scope,
                    status="invalid_payload",
                    error="Webhook JSON payload was not an object.",
                    payloadPreview=_payload_preview(data),
                )
                return respond(400, {"ok": False, "error": "invalid payload"})
            preview = _payload_preview(data)
            event_type = str(data.get("event") or data.get("type") or "")[:80]
            incoming_device = _incoming_device_id(data)
            group_id = _group_identity(data)
            sender, msg_id, text, button = parse_incoming(data)
            media = media_tools.extract_media(data) if sender else None
            if not _whatsapp_automation_enabled():
                _safe_record_wagate_event(
                    event_scope,
                    status="paused",
                    reason="WhatsApp automation is switched off",
                    eventType=event_type,
                    sender=str(sender or ""),
                    messageId=str(msg_id or ""),
                    text=str(text or "")[:1000],
                    button=str(button or ""),
                    deviceId=incoming_device or "",
                    payloadPreview=preview,
                )
                return respond(200, {
                    "ok": True,
                    "ignored": True,
                    "disabled": True,
                    "whatsappEnabled": False,
                })
            if group_id:
                _safe_record_wagate_event(
                    event_scope,
                    status="ignored",
                    reason="Group messages are not answered",
                    eventType=event_type,
                    sender=str(group_id),
                    deviceId=incoming_device or "",
                    payloadPreview=preview,
                )
                return respond(200, {
                    "ok": True,
                    "ignored": True,
                    "reason": "group_message",
                })
            if not sender or (not text and not button and not media):
                is_test = event_type.lower() == "webhook.test"
                reason = (
                    "WaGate test event received"
                    if is_test else ("Non-message event" if event_type else "No sender or message text found")
                )
                _safe_record_wagate_event(
                    event_scope,
                    status="test" if is_test else "ignored",
                    reason=reason,
                    eventType=event_type,
                    sender=str(sender or ""),
                    messageId=str(msg_id or ""),
                    text=str(text or "")[:1000],
                    button=str(button or ""),
                    deviceId=incoming_device or "",
                    payloadPreview=preview,
                )
                return respond(200, {"ok": True, "ignored": True})
            if not _claim_incoming(
                event_scope, msg_id, sender,
                # Keeps two different photos without captions from looking alike.
                (text + (media["url"] or media["base64"][-64:])) if media else text, button,
                extra_ids=_nested_message_ids(data),
            ):
                _safe_record_wagate_event(
                    event_scope,
                    status="duplicate",
                    reason="Duplicate message ignored",
                    eventType=event_type,
                    sender=str(sender or ""),
                    messageId=str(msg_id or ""),
                    text=str(text or "")[:1000],
                    button=str(button or ""),
                    deviceId=incoming_device or "",
                    payloadPreview=preview,
                )
                return respond(200, {"ok": True, "duplicate": True})
            media_result = None
            if media and not _session(sender).get("opted_out"):
                text, media_result = media_reply(sender, media)
            if not button:
                button = button_from_text(sender, text)
            if (text or "").strip().lower() in STOP_WORDS:
                unsubscribe_reply = "You've been unsubscribed. Reply START anytime to reconnect."
                delivery = send_text(
                    sender, unsubscribe_reply, device_id=incoming_device,
                    allow_lid_fallback=True,
                )
                if not isinstance(delivery, dict):
                    delivery = {}
                delivered = bool(delivery.get("ok"))
                send_error = str(delivery.get("error") or "")
                device_used = str(delivery.get("deviceId") or incoming_device or "")
                _safe_record_wagate_event(
                    event_scope,
                    status="unsubscribed" if delivered else "send_failed",
                    reason=(
                        "Stop request received"
                        if delivered
                        else "Stop request received but confirmation could not be sent"
                    ),
                    error="" if delivered else (send_error or "WhatsApp send failed"),
                    eventType=event_type,
                    sender=str(sender or ""),
                    messageId=str(msg_id or ""),
                    text=str(text or "")[:1000],
                    button=str(button or ""),
                    replyCount=1,
                    sentCount=1 if delivered else 0,
                    totalCount=1,
                    deviceId=device_used,
                    sentMessageIds=[str(delivery.get("messageId"))] if delivery.get("messageId") else [],
                    replyPreview=unsubscribe_reply,
                    payloadPreview=preview,
                )
                return respond(200, {
                    "ok": True,
                    "unsubscribed": True,
                    "delivered": delivered,
                    "deviceId": device_used,
                    "error": "" if delivered else (send_error or "WhatsApp send failed"),
                })
            try:
                template = None
                if not media_result and not button:
                    template = route_message(sender, text)
                result = media_result or build_reply(sender, text, button)
                if template:
                    result["replies"].append({
                        "type": "template", "body": f"[template: {template['name']}]",
                        "name": template["name"], "language": template["language"],
                    })
                delivery = deliver(
                    sender, result["replies"], device_id=incoming_device,
                    allow_lid_fallback=True,
                )
            except Exception as exc:
                _safe_record_wagate_event(
                    event_scope,
                    status="error",
                    reason="Failed to generate or send reply",
                    error=str(exc)[:240],
                    eventType=event_type,
                    sender=str(sender or ""),
                    messageId=str(msg_id or ""),
                    text=str(text or "")[:1000],
                    button=str(button or ""),
                    deviceId=incoming_device or "",
                    payloadPreview=preview,
                )
                print("WaGate webhook processing error:", str(exc)[:200])
                return respond(500, {"ok": False, "error": "processing failed"})
            if not isinstance(delivery, dict):
                delivery = {}
            delivered = bool(delivery.get("ok"))
            send_errors = [
                str(err) for err in (delivery.get("errors") or []) if err
            ]
            send_error = str(delivery.get("error") or "") or "; ".join(send_errors)
            sent_count = int(delivery.get("sent") or 0)
            total_count = int(
                delivery.get("total")
                if delivery.get("total") is not None
                else len(result["replies"])
            )
            device_used = str(delivery.get("deviceId") or incoming_device or "")
            sent_message_ids = [
                str(mid) for mid in (delivery.get("messageIds") or []) if mid
            ]
            event_fields: Dict[str, Any] = {
                "status": "replied" if delivered else "send_failed",
                "eventType": event_type,
                "sender": str(sender or ""),
                "messageId": str(msg_id or ""),
                "text": str(text or "")[:1000],
                "button": str(button or ""),
                "agent": result["agent"]["id"],
                "engine": result["engine"],
                "replyCount": len(result["replies"]),
                "sentCount": sent_count,
                "totalCount": total_count,
                "deviceId": device_used,
                "sentMessageIds": sent_message_ids,
                "replyPreview": _reply_preview(result["replies"]),
                "payloadPreview": preview,
            }
            if not delivered:
                event_fields["reason"] = "Reply generated but WhatsApp send failed"
                event_fields["error"] = (send_error or "WhatsApp send failed")[:500]
            _safe_record_wagate_event(event_scope, **event_fields)
            response: Dict[str, Any] = {
                "ok": delivered,
                "delivered": delivered,
                "agent": result["agent"]["id"],
                "engine": result["engine"],
                "replies": len(result["replies"]),
                "sent": sent_count,
                "total": total_count,
                "deviceId": device_used,
                "messageIds": sent_message_ids,
            }
            if not delivered:
                response["error"] = (send_error or "WhatsApp send failed")[:500]
            return respond(200, response)
        return respond(405, {"ok": False, "error": "method not allowed"})

    # ---------------- top-level config (chat settings) ----------------
    if segment == "config" and not is_auth_path:
        if method != "POST":
            return respond(405, {"ok": False, "error": "method not allowed"})
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except Exception:
            return respond(400, {"ok": False, "error": "invalid json"})
        users = _load_users()
        uid_key, user = _auth_user(payload, headers, users)
        if user:
            cfg = user.setdefault("config", {})
            for key in ("wagateUrl", "wagateToken", "webhookSecret", "verifyToken", "groqKey", "groqModel", "deviceId"):
                if key in payload:
                    cfg[key] = str(payload[key])
            if "webhookSecret" in cfg:
                cfg["webhookSecret"] = _clean_webhook_secret(cfg.get("webhookSecret"))
            user["webhookUrl"] = _webhook_url(uid_key, headers)
            _persist_user(users, uid_key, user)
            activate_user_config(uid_key, user)
            return respond(200, {"ok": True, "session": _session_payload(uid_key, user, headers)})
        if _header(headers, "x-user-id"):
            return respond(401, {"ok": False, "error": "invalid session"})
        CONFIG_OVERRIDE.update({k: str(v) for k, v in payload.items() if k in (
            "wagateUrl", "wagateToken", "webhookSecret", "verifyToken", "groqKey", "groqModel", "deviceId"
        )})
        if "webhookSecret" in CONFIG_OVERRIDE:
            CONFIG_OVERRIDE["webhookSecret"] = _clean_webhook_secret(CONFIG_OVERRIDE.get("webhookSecret"))
        _save_config(CONFIG_OVERRIDE)
        return respond(200, {"ok": True})

    # ---------------- knowledge: upload/list/delete RAG documents ----------------
    if segment == "knowledge" and not is_auth_path:
        scope = str(_header(headers, "x-user-id") or "global")
        if method == "GET":
            return respond(200, {
                "ok": True,
                "documents": _list_knowledge_documents(scope),
                "storage": "postgres" if _HAVE_POSTGRES and DATABASE_URL else (
                    "redis" if _redis_available() else "local"
                ),
            })
        if method != "POST":
            return respond(405, {"ok": False, "error": "method not allowed"})
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except Exception:
            return respond(400, {"ok": False, "error": "invalid json"})
        action = str(payload.get("action") or "upload").strip().lower()
        if action == "delete":
            kb_name = _slug(str(payload.get("kbName") or ""), "")
            store = _load_knowledge_store(scope)
            if not kb_name or kb_name not in store:
                return respond(404, {"ok": False, "error": "document not found"})
            store.pop(kb_name, None)
            _save_knowledge_store(scope, store)
            return respond(200, {
                "ok": True,
                "deleted": kb_name,
                "documents": _list_knowledge_documents(scope),
            })
        source = str(payload.get("fileName") or payload.get("filename") or "").strip()[:120]
        kb_name = str(
            payload.get("kbName") or payload.get("name") or os.path.splitext(source)[0] or "custom"
        ).strip() or "custom"
        text = str(payload.get("text") or "").strip()
        if not text and payload.get("fileData"):
            import base64

            raw_data = str(payload.get("fileData") or "")
            if raw_data.startswith("data:") and "," in raw_data:
                raw_data = raw_data.split(",", 1)[1]
            try:
                blob = base64.b64decode(raw_data)
            except Exception:
                return respond(400, {"ok": False, "error": "invalid file encoding"})
            if len(blob) > 10 * 1024 * 1024:
                return respond(400, {"ok": False, "error": "file is larger than 10MB"})
            text, extract_error = _extract_document_text(
                source, blob, str(payload.get("mimeType") or "")
            )
            if extract_error:
                return respond(400, {"ok": False, "error": extract_error})
            text = (text or "").strip()
        if not text:
            return respond(400, {"ok": False, "error": "no readable text provided"})
        result = _store_knowledge_text(text, kb_name, source=source or None, scope=scope)
        if not result.get("ok"):
            return respond(400, {**result, "documents": _list_knowledge_documents(scope)})
        return respond(200, {
            **result,
            "documents": _list_knowledge_documents(scope),
            "storage": "postgres" if _HAVE_POSTGRES and DATABASE_URL else (
                "redis" if _redis_available() else "local"
            ),
        })
    # ---------------- auth: register / login / setup wizard ----------------
    if is_auth_path:
        if method == "POST":
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                return respond(400, {"ok": False, "error": "invalid json"})
            action = str(payload.get("action") or auth_action_path or "login").strip().lower()
            users = _load_users()

            if action == "register":
                email = str(payload.get("email") or "").strip().lower()
                password = str(payload.get("password") or "")
                confirm = str(payload.get("confirmPassword") or payload.get("confirm_password") or "")
                company = str(payload.get("company") or "").strip()[:160]
                plan = str(payload.get("plan") or "open").strip().lower()
                phone = str(payload.get("phone") or "").strip()[:40]
                if not company:
                    return respond(400, {"ok": False, "error": "company is required"})
                if plan not in ("open", "paid"):
                    return respond(400, {"ok": False, "error": "plan must be open or paid"})
                phone_digits = re.sub(r"\D", "", phone)
                if len(phone_digits) < 8 or len(phone_digits) > 15:
                    return respond(400, {"ok": False, "error": "phone number must have 8 to 15 digits"})
                if not email and not payload.get("username"):
                    return respond(400, {"ok": False, "error": "email or username is required"})
                if email:
                    _, existing = _find_user(users, email=email)
                    if existing:
                        return respond(409, {"ok": False, "error": "an account with this email already exists"})
                if password and password != confirm:
                    return respond(400, {"ok": False, "error": "passwords do not match"})
                if not password and email:
                    return respond(400, {"ok": False, "error": "password is required"})

                uid = _new_uid(users)
                session_token = secrets.token_urlsafe(24)
                salt, digest = _hash_password(password) if password else ("", "")
                user: Dict[str, Any] = {
                    "uid": uid,
                    "username": str(payload.get("username") or (str(payload.get("name") or "user").split()[0].lower() if payload.get("name") else "user")).strip().lower(),
                    "name": str(payload.get("name") or "").strip()[:80],
                    "company": company,
                    "plan": plan,
                    "phone": phone,
                    "email": email,
                    "passwordSalt": salt,
                    "passwordHash": digest,
                    "sessionToken": session_token,
                    "webhookSecret": _clean_webhook_secret(payload.get("webhookSecret") or ""),
                    "webhookUrl": _webhook_url(uid, headers),
                    "config": {
                        "wagateUrl": str(payload.get("wagateUrl") or "https://wagate.opendrap.website/v1").rstrip("/"),
                        "wagateToken": str(payload.get("wagateToken") or ""),
                        "verifyToken": str(payload.get("verifyToken") or ""),
                        "webhookSecret": _clean_webhook_secret(payload.get("webhookSecret") or ""),
                        "deviceId": str(payload.get("deviceId") or "").strip(),
                        "groqKey": "",
                        "groqModel": "meta-llama/llama-3.1-8b-instant",
                    },
                    "createdAt": time.time(),
                    "mcpServers": [],
                }
                users[uid] = user
                _save_users(users)
                activate_user_config(uid, user)
                return respond(200, {
                    "ok": True,
                    "message": "registered",
                    "session": _session_payload(uid, user, headers),
                })

            if action == "login":
                email = str(payload.get("email") or payload.get("username") or "").strip().lower()
                password = str(payload.get("password") or "")
                uid_key, user = _find_user(
                    users,
                    uid=payload.get("uid"),
                    email=email,
                    username=payload.get("username"),
                )
                if not user:
                    return respond(404, {"ok": False, "error": "account not found"})
                if user.get("passwordHash"):
                    if not password or not _verify_password(user, password):
                        return respond(401, {"ok": False, "error": "invalid password"})
                # rotate session token on login
                user["sessionToken"] = secrets.token_urlsafe(24)
                _save_users(users)
                activate_user_config(uid_key, user)
                return respond(200, {
                    "ok": True,
                    "message": "logged in",
                    "session": _session_payload(uid_key, user, headers),
                })

            if action == "session":
                uid_key, user = _auth_user(payload, headers, users)
                if not user:
                    return respond(401, {"ok": False, "error": "invalid session"})
                activate_user_config(uid_key, user)
                return respond(200, {"ok": True, "session": _session_payload(uid_key, user, headers)})

            if action in ("wagate", "connect"):
                uid_key, user = _auth_user(payload, headers, users)
                if not user:
                    return respond(401, {"ok": False, "error": "invalid session"})
                cfg = user.setdefault("config", {})
                cfg["wagateUrl"] = str(payload.get("wagateUrl") or cfg.get("wagateUrl") or "https://wagate.opendrap.website/v1").rstrip("/")
                cfg["wagateToken"] = str(payload.get("wagateToken") or cfg.get("wagateToken") or "")
                cfg["verifyToken"] = str(payload.get("verifyToken") or cfg.get("verifyToken") or "")
                if "webhookSecret" in payload:
                    cfg["webhookSecret"] = _clean_webhook_secret(payload.get("webhookSecret"))
                else:
                    cfg["webhookSecret"] = _clean_webhook_secret(cfg.get("webhookSecret") or "")
                if "deviceId" in payload:
                    cfg["deviceId"] = str(payload.get("deviceId") or "").strip()
                if "whatsappEnabled" in payload:
                    cfg["whatsappEnabled"] = bool(payload.get("whatsappEnabled"))
                user["webhookUrl"] = _webhook_url(uid_key, headers)
                _persist_user(users, uid_key, user)
                activate_user_config(uid_key, user)
                return respond(200, {
                    "ok": True,
                    "message": "WaGate connected",
                    "session": _session_payload(uid_key, user, headers),
                })

            if action == "groq":
                uid_key, user = _auth_user(payload, headers, users)
                if not user:
                    return respond(401, {"ok": False, "error": "invalid session"})
                cfg = user.setdefault("config", {})
                cfg["groqKey"] = str(payload.get("groqKey") or cfg.get("groqKey") or "")
                cfg["groqModel"] = str(payload.get("groqModel") or cfg.get("groqModel") or "meta-llama/llama-3.1-8b-instant")
                _persist_user(users, uid_key, user)
                activate_user_config(uid_key, user)
                return respond(200, {
                    "ok": True,
                    "message": "AI key saved",
                    "session": _session_payload(uid_key, user, headers),
                })

            if action in ("mcp_list", "mcp_add", "mcp_update", "mcp_delete", "mcp_test"):
                uid_key, user = _auth_user(payload, headers, users)
                if not user:
                    return respond(401, {"ok": False, "error": "invalid session"})
                servers = user.setdefault("mcpServers", [])

                if action == "mcp_list":
                    return respond(200, {
                        "ok": True,
                        "servers": servers,
                        "session": _session_payload(uid_key, user, headers),
                    })

                if action == "mcp_test":
                    spec = payload.get("server")
                    if not isinstance(spec, dict):
                        spec = next((s for s in servers if s.get("id") == payload.get("id")), None)
                    if not isinstance(spec, dict):
                        return respond(400, {"ok": False, "error": "server not found"})
                    result = _mcp_test(spec)
                    return respond(200 if result.get("ok") else 400, result)

                if action == "mcp_add":
                    transport = str(payload.get("transport") or "http").strip().lower()
                    url = str(payload.get("url") or "").strip()
                    command = str(payload.get("command") or "").strip()
                    name = str(payload.get("name") or "").strip()[:60]
                    if not name:
                        return respond(400, {"ok": False, "error": "server name is required"})
                    if transport == "stdio" and not command:
                        return respond(400, {"ok": False, "error": "command is required for stdio"})
                    if transport != "stdio" and not url:
                        return respond(400, {"ok": False, "error": "URL is required for HTTP/SSE"})
                    access_token = str(payload.get("accessToken") or payload.get("mcpToken") or "")
                    auth_type = str(payload.get("authType") or ("bearer" if access_token else "none")).strip().lower()
                    servers.append({
                        "id": f"mcp_{secrets.token_hex(3)}",
                        "name": name,
                        "transport": transport,
                        "url": url,
                        "command": command,
                        "authType": auth_type,
                        "token": access_token,
                        "accessToken": access_token,
                        "tokenUrl": str(payload.get("tokenUrl") or ""),
                        "clientId": str(payload.get("clientId") or ""),
                        "clientSecret": str(payload.get("clientSecret") or ""),
                        "scope": str(payload.get("scope") or ""),
                        "enabled": True,
                    })
                elif action == "mcp_update":
                    server_id = str(payload.get("id") or "")
                    spec = next((s for s in servers if s.get("id") == server_id), None)
                    if not spec:
                        return respond(404, {"ok": False, "error": "server not found"})
                    for key in ("name", "transport", "url", "command", "authType", "tokenUrl", "clientId", "clientSecret", "scope"):
                        if key in payload:
                            spec[key] = str(payload[key])
                    if "accessToken" in payload or "mcpToken" in payload:
                        access_token = str(payload.get("accessToken") or payload.get("mcpToken") or "")
                        spec["accessToken"] = access_token
                        spec["token"] = access_token
                    spec["enabled"] = bool(payload.get("enabled", spec.get("enabled", True)))
                elif action == "mcp_delete":
                    server_id = str(payload.get("id") or "")
                    if not any(s.get("id") == server_id for s in servers):
                        return respond(404, {"ok": False, "error": "server not found"})
                    user["mcpServers"] = [s for s in servers if s.get("id") != server_id]

                _persist_user(users, uid_key, user)
                activate_user_config(uid_key, user)
                return respond(200, {
                    "ok": True,
                    "message": "MCP connections updated",
                    "servers": user.get("mcpServers") or [],
                    "session": _session_payload(uid_key, user, headers),
                })

            if action == "config":
                # Backward compatible: update the active user's whole config.
                uid_key, user = _auth_user(payload, headers, users)
                if user:
                    cfg = user.setdefault("config", {})
                    for key in ("wagateUrl", "wagateToken", "webhookSecret", "verifyToken", "groqKey", "groqModel", "deviceId"):
                        if key in payload:
                            cfg[key] = str(payload[key])
                    if "webhookSecret" in cfg:
                        cfg["webhookSecret"] = _clean_webhook_secret(cfg.get("webhookSecret"))
                    user["webhookUrl"] = _webhook_url(uid_key, headers)
                    _persist_user(users, uid_key, user)
                    activate_user_config(uid_key, user)
                else:
                    CONFIG_OVERRIDE.update(payload)
                    if "webhookSecret" in CONFIG_OVERRIDE:
                        CONFIG_OVERRIDE["webhookSecret"] = _clean_webhook_secret(CONFIG_OVERRIDE.get("webhookSecret"))
                    _save_config(CONFIG_OVERRIDE)
                return respond(200, {"ok": True})

            return respond(400, {"ok": False, "error": "unknown action"})
        return respond(405, {"ok": False, "error": "method not allowed"})

    return respond(404, {"ok": False, "error": "not found", "path": path})


# --------------------------------------------------------------------------
# Vercel / stdlib handler factory
# --------------------------------------------------------------------------


def make_handler():
    """Build a BaseHTTPRequestHandler class for the Vercel Python runtime."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "WhatsAppAgentWorkflow/2.0"

        def _run(self, method: str) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length) if length else b""
            query = parse_qs(parsed.query)
            status, extra, payload = route(
                method, parsed.path, query, body, dict(self.headers.items())
            )
            self.send_response(status)
            for key, value in extra.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            self._run("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._run("POST")

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._run("OPTIONS")

        def log_message(self, fmt: str, *args: Any) -> None:  # keep Vercel logs tidy
            print("[api]", fmt % args)

    return Handler
