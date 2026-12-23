"""PostgreSQL store for Gmail OAuth accounts and authorization states.

Tokens are already Fernet-encrypted by ``gmail.py`` before they reach this
module.  The database never receives plaintext access/refresh tokens.  When
``DATABASE_URL`` is not configured the module falls back to process memory so
local tests and single-process demos keep working; production deployments must
set ``DATABASE_URL``.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

try:  # pragma: no cover - optional dependency guard
    import psycopg2
except Exception:  # pragma: no cover
    psycopg2 = None  # type: ignore


_SCHEMA_READY = False
_LOCK = threading.Lock()
_MEM_ACCOUNTS: Dict[Tuple[str, str], Dict[str, Any]] = {}
_MEM_STATES: Dict[str, Dict[str, Any]] = {}


def _database_url() -> str:
    value = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()
    if value.startswith("postgres://"):
        return "postgresql://" + value[len("postgres://"):]
    return value


def _connect():
    if psycopg2 is None:
        return None
    url = _database_url()
    if not url:
        return None
    try:
        return psycopg2.connect(url, connect_timeout=5)
    except Exception as exc:
        print("Gmail Postgres connect error:", str(exc)[:180])
        return None


def _ensure_schema() -> bool:
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return True
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS gmail_accounts (
                    tenant_uid TEXT NOT NULL,
                    account_key TEXT NOT NULL,
                    email TEXT NOT NULL,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT,
                    expires_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                    scope TEXT NOT NULL DEFAULT '',
                    connected_at DOUBLE PRECISION NOT NULL,
                    revoked_at DOUBLE PRECISION,
                    is_default BOOLEAN NOT NULL DEFAULT FALSE,
                    PRIMARY KEY (tenant_uid, account_key)
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS gmail_accounts_tenant_idx "
                "ON gmail_accounts (tenant_uid)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS gmail_oauth_states (
                    state TEXT PRIMARY KEY,
                    tenant_uid TEXT NOT NULL,
                    account_hint TEXT,
                    redirect_uri TEXT NOT NULL,
                    code_verifier TEXT NOT NULL,
                    return_to TEXT,
                    created_at DOUBLE PRECISION NOT NULL,
                    used BOOLEAN NOT NULL DEFAULT FALSE
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS gmail_oauth_states_created_idx "
                "ON gmail_oauth_states (created_at)"
            )
        conn.commit()
        _SCHEMA_READY = True
        return True
    except Exception as exc:
        print("Gmail Postgres schema error:", str(exc)[:180])
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _using_postgres() -> bool:
    return _database_url() != "" and _ensure_schema()


def _clean_key(value: Any) -> str:
    return str(value or "").strip()


def _summary(row: Tuple[Any, ...]) -> Dict[str, Any]:
    return {
        "accountKey": row[0],
        "email": row[1],
        "isDefault": bool(row[2]),
        "connectedAt": float(row[3] or 0),
        "expiresAt": float(row[4] or 0),
        "scope": str(row[5] or ""),
        "revoked": bool(row[6]),
    }


# ---------------------------------------------------------------------------
# Public account API (never returns token material)
# ---------------------------------------------------------------------------

def list_accounts(tenant_uid: str) -> List[Dict[str, Any]]:
    uid = _clean_key(tenant_uid)
    if not uid:
        return []
    if not _using_postgres():
        with _LOCK:
            rows = [
                (key, rec["email"], bool(rec.get("isDefault")), float(rec.get("connectedAt") or 0),
                 float(rec.get("expiresAt") or 0), str(rec.get("scope") or ""), bool(rec.get("revoked")))
                for (owner, key), rec in _MEM_ACCOUNTS.items()
                if owner == uid
            ]
        return [_summary(row) for row in rows if not row[6]]
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT account_key, email, is_default, connected_at, expires_at, scope,
                       (revoked_at IS NOT NULL)
                FROM gmail_accounts
                WHERE tenant_uid = %s AND revoked_at IS NULL
                ORDER BY is_default DESC, connected_at ASC
                """,
                (uid,),
            )
            return [_summary(row) for row in cur.fetchall()]
    except Exception as exc:
        print("Gmail list accounts error:", str(exc)[:180])
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_account(tenant_uid: str, account_key: Optional[str] = None,
                *, include_tokens: bool = True) -> Optional[Dict[str, Any]]:
    uid = _clean_key(tenant_uid)
    if not uid:
        return None
    key = _clean_key(account_key)
    if not _using_postgres():
        with _LOCK:
            matches = [
                (k, rec) for (owner, k), rec in _MEM_ACCOUNTS.items()
                if owner == uid and not rec.get("revoked")
                and (not key or k == key or rec.get("email") == key)
            ]
            if not matches:
                return None
            if key and len(matches) > 1:
                matches = [(k, rec) for k, rec in matches if k == key] or matches[:1]
            k, rec = matches[0]
        out = {
            "accountKey": k,
            "email": rec.get("email") or "",
            "accessToken": rec.get("accessToken") or "",
            "refreshToken": rec.get("refreshToken") or "",
            "expiresAt": float(rec.get("expiresAt") or 0),
            "scope": str(rec.get("scope") or ""),
            "connectedAt": float(rec.get("connectedAt") or 0),
            "isDefault": bool(rec.get("isDefault")),
        }
        return out if include_tokens else {k: v for k, v in out.items() if k not in ("accessToken", "refreshToken")}
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            if key:
                cur.execute(
                    """
                    SELECT account_key, email, access_token, refresh_token, expires_at, scope,
                           connected_at, is_default
                    FROM gmail_accounts
                    WHERE tenant_uid = %s AND revoked_at IS NULL
                      AND (account_key = %s OR lower(email) = lower(%s))
                    ORDER BY is_default DESC, connected_at ASC
                    LIMIT 1
                    """,
                    (uid, key, key),
                )
            else:
                cur.execute(
                    """
                    SELECT account_key, email, access_token, refresh_token, expires_at, scope,
                           connected_at, is_default
                    FROM gmail_accounts
                    WHERE tenant_uid = %s AND revoked_at IS NULL
                    ORDER BY is_default DESC, connected_at ASC
                    LIMIT 1
                    """,
                    (uid,),
                )
            row = cur.fetchone()
        if not row:
            return None
        out = {
            "accountKey": row[0],
            "email": row[1],
            "accessToken": row[2] or "",
            "refreshToken": row[3] or "",
            "expiresAt": float(row[4] or 0),
            "scope": str(row[5] or ""),
            "connectedAt": float(row[6] or 0),
            "isDefault": bool(row[7]),
        }
        return out if include_tokens else {k: v for k, v in out.items() if k not in ("accessToken", "refreshToken")}
    except Exception as exc:
        print("Gmail get account error:", str(exc)[:180])
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def save_account(tenant_uid: str, account: Dict[str, Any]) -> bool:
    uid = _clean_key(tenant_uid)
    key = _clean_key(account.get("accountKey") or account.get("email"))
    if not uid or not key:
        return False
    record = {
        "accountKey": key,
        "email": str(account.get("email") or key),
        "accessToken": str(account.get("accessToken") or ""),
        "refreshToken": str(account.get("refreshToken") or ""),
        "expiresAt": float(account.get("expiresAt") or 0),
        "scope": str(account.get("scope") or ""),
        "connectedAt": float(account.get("connectedAt") or time.time()),
        "isDefault": bool(account.get("isDefault")),
        "revoked": False,
    }
    if not _using_postgres():
        with _LOCK:
            _MEM_ACCOUNTS[(uid, key)] = record
            if record["isDefault"]:
                for (owner, _k), rec in list(_MEM_ACCOUNTS.items()):
                    if owner == uid and _k != key:
                        rec["isDefault"] = False
        return True
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO gmail_accounts
                    (tenant_uid, account_key, email, access_token, refresh_token, expires_at,
                     scope, connected_at, revoked_at, is_default)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL, %s)
                ON CONFLICT (tenant_uid, account_key) DO UPDATE SET
                    email = EXCLUDED.email,
                    access_token = EXCLUDED.access_token,
                    refresh_token = EXCLUDED.refresh_token,
                    expires_at = EXCLUDED.expires_at,
                    scope = EXCLUDED.scope,
                    connected_at = EXCLUDED.connected_at,
                    revoked_at = NULL,
                    is_default = EXCLUDED.is_default
                """,
                (
                    uid, key, record["email"], record["accessToken"], record["refreshToken"],
                    record["expiresAt"], record["scope"], record["connectedAt"], record["isDefault"],
                ),
            )
            if record["isDefault"]:
                cur.execute(
                    "UPDATE gmail_accounts SET is_default = FALSE "
                    "WHERE tenant_uid = %s AND account_key <> %s",
                    (uid, key),
                )
        conn.commit()
        return True
    except Exception as exc:
        print("Gmail save account error:", str(exc)[:180])
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def set_default(tenant_uid: str, account_key: str) -> bool:
    uid = _clean_key(tenant_uid)
    key = _clean_key(account_key)
    if not uid or not key:
        return False
    if not _using_postgres():
        with _LOCK:
            rec = _MEM_ACCOUNTS.get((uid, key))
            if not rec:
                return False
            for (_o, _k), item in _MEM_ACCOUNTS.items():
                if _o == uid:
                    item["isDefault"] = (_k == key)
            return True
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE gmail_accounts SET is_default = FALSE WHERE tenant_uid = %s",
                (uid,),
            )
            cur.execute(
                "UPDATE gmail_accounts SET is_default = TRUE "
                "WHERE tenant_uid = %s AND account_key = %s AND revoked_at IS NULL",
                (uid, key),
            )
            cur.execute("SELECT 1 FROM gmail_accounts WHERE tenant_uid = %s AND account_key = %s",
                        (uid, key))
            if cur.fetchone() is None:
                conn.rollback()
                return False
        conn.commit()
        return True
    except Exception as exc:
        print("Gmail set default error:", str(exc)[:180])
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def delete_account(tenant_uid: str, account_key: str) -> bool:
    uid = _clean_key(tenant_uid)
    key = _clean_key(account_key)
    if not uid or not key:
        return False
    if not _using_postgres():
        with _LOCK:
            return _MEM_ACCOUNTS.pop((uid, key), None) is not None
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM gmail_accounts WHERE tenant_uid = %s AND account_key = %s",
                (uid, key),
            )
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception as exc:
        print("Gmail delete account error:", str(exc)[:180])
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# OAuth state (single-use, server-side)
# ---------------------------------------------------------------------------

def create_state(state: str, tenant_uid: str, account_hint: str, redirect_uri: str,
                 code_verifier: str, return_to: str, ttl: float = 900) -> bool:
    state = _clean_key(state)
    uid = _clean_key(tenant_uid)
    if not state or not uid or not redirect_uri or not code_verifier:
        return False
    now = time.time()
    if not _using_postgres():
        with _LOCK:
            _MEM_STATES[state] = {
                "tenantUid": uid,
                "accountHint": _clean_key(account_hint),
                "redirectUri": redirect_uri,
                "codeVerifier": code_verifier,
                "returnTo": _clean_key(return_to),
                "createdAt": now,
                "used": False,
            }
            return True
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO gmail_oauth_states
                    (state, tenant_uid, account_hint, redirect_uri, code_verifier, return_to,
                     created_at, used)
                VALUES (%s, %s, %s, %s, %s, %s, %s, FALSE)
                """,
                (state, uid, _clean_key(account_hint), redirect_uri, code_verifier,
                 _clean_key(return_to), now),
            )
            cur.execute("DELETE FROM gmail_oauth_states WHERE created_at < %s", (now - ttl - 300,))
        conn.commit()
        return True
    except Exception as exc:
        print("Gmail oauth state save error:", str(exc)[:180])
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def pop_state(state: str) -> Optional[Dict[str, Any]]:
    state = _clean_key(state)
    if not state:
        return None
    if not _using_postgres():
        with _LOCK:
            rec = _MEM_STATES.pop(state, None)
            return rec
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE gmail_oauth_states
                SET used = TRUE
                WHERE state = %s AND used = FALSE
                RETURNING tenant_uid, account_hint, redirect_uri, code_verifier, return_to, created_at
                """,
                (state,),
            )
            row = cur.fetchone()
        if not row:
            conn.rollback()
            return None
        conn.commit()
        return {
            "tenantUid": row[0],
            "accountHint": row[1] or "",
            "redirectUri": row[2],
            "codeVerifier": row[3],
            "returnTo": row[4] or "",
            "createdAt": float(row[5] or 0),
        }
    except Exception as exc:
        print("Gmail oauth state consume error:", str(exc)[:180])
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass