"""Persistent identities and authorization; Argon2 passwords, SQLite transactions.

OIDC protocol and token validation are exclusively handled by Authlib in
 auth_routes.py. This module stores application users, permissions and sessions.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken
from urllib.parse import unquote, urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

PASSWORDS = PasswordHasher()
USERNAME = re.compile(r"^[a-z0-9][a-z0-9_.@-]{2,63}$")
DEFAULT_SETTINGS = {
    "login_mode": "local", "auto_redirect": False, "auto_provision": True,
    "provider_name": "OpenID Connect", "issuer": "", "client_id": "",
    "client_secret": "", "redirect_uri": "", "scopes": "openid profile email groups",
    "groups_claim": "groups", "token_endpoint_auth_method": "client_secret_basic",
}


class AuthError(ValueError):
    def __init__(self, key: str, status: int = 400):
        self.key, self.status = "ux.auth_" + key, status
        super().__init__(self.key)


def username(value):
    if not isinstance(value, str) or not USERNAME.fullmatch(value.strip().lower()):
        raise AuthError("invalid_username")
    return value.strip().lower()


def password_hash(value):
    if not isinstance(value, str) or not 12 <= len(value) or len(value.encode("utf-8")) > 1024:
        raise AuthError("password_policy")
    return PASSWORDS.hash(value)


def safe_next(value):
    """Only same-origin absolute paths, never protocol-relative or encoded variants."""
    if not isinstance(value, str) or len(value) > 2048:
        return "/"
    decoded = value
    for _ in range(16):
        decoded_next = unquote(decoded)
        if decoded_next == decoded:
            break
        decoded = decoded_next
    else:
        return "/"
    if (not decoded.startswith("/") or decoded.startswith("//") or "\\" in decoded
            or any(ord(c) < 32 or ord(c) == 127 for c in decoded)):
        return "/"
    try:
        parts = urlsplit(decoded)
    except ValueError:
        return "/"
    if parts.scheme or parts.netloc or parts.path.rstrip("/") in ("/login", "/logout") or parts.path.startswith("/auth/"):
        return "/"
    return value


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class AuthStore:
    def __init__(self, path, secret_key=None):
        if not secret_key:
            raise RuntimeError("SESSION_SECRET is required to protect authentication data")
        self._cipher = Fernet(__import__('base64').urlsafe_b64encode(hashlib.sha256(secret_key.encode()).digest()))
        self.path = Path(path)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        self.dummy_hash = PASSWORDS.hash(secrets.token_urlsafe(32))
        from contextlib import closing
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript('''
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL, source TEXT NOT NULL CHECK(source IN ('local','oidc')),
                    issuer TEXT, subject TEXT, password_hash TEXT,
                    active INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL,
                    UNIQUE(issuer, subject));
                CREATE TABLE IF NOT EXISTS groups (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                    role TEXT NOT NULL CHECK(role IN ('admin','host')),
                    oidc_names TEXT NOT NULL DEFAULT '[]');
                CREATE TABLE IF NOT EXISTS memberships (
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                    PRIMARY KEY(user_id,group_id));
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS flows (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, expires INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS limits (
                    key TEXT PRIMARY KEY, started INTEGER NOT NULL, attempts INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
                CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires);
                CREATE INDEX IF NOT EXISTS memberships_group ON memberships(group_id);
                CREATE INDEX IF NOT EXISTS flows_expiry ON flows(expires);
                CREATE INDEX IF NOT EXISTS limits_started ON limits(started);
            ''')
        bootstrap_password = None
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM meta WHERE key='schema'").fetchone():
                # BEGIN IMMEDIATE serializes first-run initialization across workers.
                # Legacy auth.json is intentionally never used as a password source.
                if db.execute("SELECT 1 FROM users").fetchone():
                    raise RuntimeError("Authentication database has no schema version; restore backup")
                bootstrap_password = secrets.token_urlsafe(32)
                hashes = [password_hash(bootstrap_password), None]
                for name, role, encoded in zip(("admin", "host"), ("admin", "host"), hashes):
                    uid, gid = str(uuid.uuid4()), str(uuid.uuid4())
                    db.execute("INSERT INTO groups VALUES (?,?,?,'[]')", (gid, name + "s", role))
                    db.execute("INSERT INTO users VALUES (?,?,?,'local',NULL,NULL,?,1,?)",
                               (uid, name, name, encoded, int(time.time())))
                    db.execute("INSERT INTO memberships VALUES (?,?)", (uid, gid))
                self._meta_set(db, "settings", DEFAULT_SETTINGS)
                self._meta_set(db, "schema", 1)
            if self._meta_get(db, "schema") != 1:
                raise RuntimeError("Unsupported authentication database schema")
        with self.transaction() as db:
            # Carry over proof only for an exact match of the previous provider and mappings.
            cfg = self._meta_get(db, 'settings')
            if self._meta_get(db,'verified_provider') == self.fingerprint(cfg,db,legacy=True):
                self._meta_set(db,'verified_provider',self.fingerprint(cfg,db))
            # A temporarily unavailable provider must not block server startup.
            # All interactive edits below enforce a usable successor transactionally.
            self._protect_admin(db)
        if bootstrap_password is not None:
            print("\n" + "=" * 72)
            print("Open Podcast: One-time administrator setup password")
            print("Username: admin")
            print(f"Password: {bootstrap_password}")
            print("Save it securely and change it in the admin panel after signing in.")
            print("The host account has no password yet; set one in the admin panel.")
            print("=" * 72 + "\n", flush=True)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def read(self):
        db = self.connect()
        try:
            db.execute("BEGIN")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _meta_get(self, db, key, default=None):
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        value = json.loads(row[0])
        if key == "settings" and value.get("client_secret"):
            try:
                value["client_secret"] = self._cipher.decrypt(value["client_secret"].encode()).decode("utf-8")
            except (InvalidToken, UnicodeDecodeError, AttributeError):
                raise RuntimeError("Cannot decrypt stored OIDC secret; restore SESSION_SECRET") from None
        return value

    def _meta_set(self, db, key, value):
        stored = dict(value) if isinstance(value, dict) else value
        if key == "settings" and isinstance(stored, dict) and stored.get("client_secret"):
            stored["client_secret"] = self._cipher.encrypt(stored["client_secret"].encode("utf-8")).decode("ascii")
        db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(stored)))

    @staticmethod
    def _role(db, uid):
        roles = {r[0] for r in db.execute('''SELECT g.role FROM groups g JOIN memberships m
            ON g.id=m.group_id JOIN users u ON u.id=m.user_id WHERE u.id=? AND u.active=1''', (uid,))}
        return "admin" if "admin" in roles else "host" if "host" in roles else None

    def _protect_admin(self, db):
        """At least one administrator must still be able to use an enabled login method."""
        cfg = self._meta_get(db, 'settings')
        mode = cfg['login_mode']
        if mode in ('local', 'both') and db.execute("""SELECT 1 FROM users u
                JOIN memberships m ON m.user_id=u.id JOIN groups g ON g.id=m.group_id
                WHERE u.source='local' AND u.active=1 AND length(u.password_hash)>0
                AND g.role='admin' LIMIT 1""").fetchone():
            return
        if (mode in ('both', 'oidc') and cfg.get('issuer') and
                self._meta_get(db, 'verified_provider') == self.fingerprint(cfg,db) and
                db.execute("""SELECT 1 FROM users u JOIN memberships m ON m.user_id=u.id
                    JOIN groups g ON g.id=m.group_id WHERE u.active=1 AND u.source='oidc'
                    AND u.issuer=? AND length(u.subject)>0 AND g.role='admin'
                    AND g.oidc_names!='[]' LIMIT 1""", (cfg['issuer'],)).fetchone()):
            return
        raise AuthError('last_admin',409)

    @staticmethod
    def provider_changed(old, new):
        policy = {'login_mode','auto_redirect','provider_name','auto_provision'}
        return any(old.get(k) != new.get(k) for k in DEFAULT_SETTINGS.keys() - policy)

    def settings(self):
        with self.read() as db:
            return self._meta_get(db, "settings")

    @staticmethod
    def effective_settings(settings):
        return {**settings, "client_secret": os.environ.get("OIDC_CLIENT_SECRET") or settings["client_secret"]}

    def fingerprint(self, settings=None, db=None, *, legacy=False):
        if db is None:
            with self.read() as conn:
                return self.fingerprint(settings, conn, legacy=legacy)
        cfg = self.effective_settings(settings or self._meta_get(db, "settings"))
        # Display and login policy changes do not alter the OIDC trust configuration.
        trust = {k: v for k, v in cfg.items() if k not in ("login_mode", "auto_redirect", "provider_name")}
        if not legacy:
            # Account creation is checked inside the identity transaction on every login.
            trust.pop('auto_provision',None)
        trust["mappings"] = [tuple(row) for row in db.execute("SELECT id,role,oidc_names FROM groups ORDER BY id")]
        return digest(json.dumps(trust, sort_keys=True))

    def save_settings(self, settings, expected=None):
        with self.transaction() as db:
            if expected is not None and expected != self._meta_get(db, 'settings'):
                raise AuthError('config_changed',409)
            if settings["login_mode"] == "oidc" and self._meta_get(db, "verified_provider") != self.fingerprint(settings, db):
                raise AuthError("test_required", 409)
            old = self._meta_get(db, "settings")
            changed_trust = self.fingerprint(old, db) != self.fingerprint(settings, db)
            if changed_trust or settings["login_mode"] == "local":
                db.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE source='oidc')")
            if settings["login_mode"] == "oidc" and old["login_mode"] != "oidc":
                db.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE source='local')")
            self._meta_set(db, "settings", settings)
            self._protect_admin(db)

    def public_state(self):
        with self.read() as db:
            cfg = self._meta_get(db, "settings")
            safe_cfg = {k: v for k, v in cfg.items() if k != "client_secret"}
            safe_cfg["secret_configured"] = bool(self.effective_settings(cfg)["client_secret"])
            safe_cfg["secret_from_env"] = bool(os.environ.get("OIDC_CLIENT_SECRET"))
            users = []
            for row in db.execute("SELECT id,username,display_name,source,active,created_at FROM users ORDER BY username"):
                user = dict(row)
                user["active"] = bool(user["active"])
                user["groups"] = [r[0] for r in db.execute("SELECT group_id FROM memberships WHERE user_id=?", (user["id"],))]
                user["role"] = self._role(db, user["id"])
                users.append(user)
            groups = [{**dict(row), "oidc_names": json.loads(row["oidc_names"])} for row in db.execute("SELECT * FROM groups ORDER BY name")]
            return {"settings": safe_cfg, "users": users, "groups": groups,
                    "provider_verified": self._meta_get(db, "verified_provider") == self.fingerprint(cfg, db)}

    def verify_local(self, name, password, lifetime=None, recovery=False):
        try:
            name = username(name)
        except AuthError:
            name = ""
        if not isinstance(password, str) or len(password.encode()) > 1024:
            return None
        with self.read() as db:
            row = db.execute("SELECT * FROM users WHERE username=? AND source='local'", (name,)).fetchone()
        encoded = row["password_hash"] if row and row["password_hash"] else self.dummy_hash
        valid, upgrade = False, False
        try:
            if encoded.startswith("$2"):
                import bcrypt  # Only for legacy migration; never truncate passwords.
                valid = len(password.encode()) <= 72 and bcrypt.checkpw(password.encode(), encoded.encode())
                upgrade = valid
            else:
                valid = PASSWORDS.verify(encoded, password)
                upgrade = valid and PASSWORDS.check_needs_rehash(encoded)
        except (VerificationError, InvalidHashError, ValueError, TypeError):
            valid = False
        if not valid or not row or not row["active"]:
            return None
        new_hash = PASSWORDS.hash(password) if upgrade else encoded
        with self.transaction() as db:
            current = db.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
            if not current or not current["active"] or current["password_hash"] != encoded or not self._role(db, row["id"]):
                return None
            if upgrade:
                db.execute("UPDATE users SET password_hash=? WHERE id=?", (new_hash, row["id"]))
            if lifetime is not None:
                cfg = self._meta_get(db, "settings")
                if cfg["login_mode"] == "oidc" and not recovery:
                    return None
                if recovery and self._role(db, row["id"]) != "admin":
                    return None
                token = secrets.token_urlsafe(32)
                db.execute("DELETE FROM sessions WHERE expires<=?", (int(time.time()),))
                db.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(token), row["id"], int(time.time()) + lifetime))
                return row["id"], token
            return row["id"]

    def authenticate_local(self, name, password, lifetime, recovery=False):
        return self.verify_local(name, password, lifetime, recovery)

    def save_user(self, payload, uid=None):
        encoded = password_hash(payload["password"]) if payload.get("password") else None
        with self.transaction() as db:
            old = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone() if uid else None
            if uid and not old:
                raise AuthError("not_found", 404)
            if old and old["source"] == "oidc":
                if any(k in payload for k in ("username", "password", "groups")):
                    raise AuthError("managed_externally")
                name = old["username"]
                gids = None
            else:
                name = username(payload.get("username", old["username"] if old else ""))
                gids = payload.get("groups", [r[0] for r in db.execute("SELECT group_id FROM memberships WHERE user_id=?", (uid,))])
                if not isinstance(gids, list) or len(gids) > 100 or not all(isinstance(g, str) and db.execute("SELECT 1 FROM groups WHERE id=?", (g,)).fetchone() for g in gids):
                    raise AuthError("invalid_groups")
            active = payload.get("active", bool(old["active"]) if old else True)
            display = payload.get("display_name", old["display_name"] if old else name)
            if type(active) is not bool or not isinstance(display, str) or not 1 <= len(display.strip()) <= 120:
                raise AuthError("invalid_input")
            if not old and not encoded:
                raise AuthError("password_policy")
            uid = uid or str(uuid.uuid4())
            try:
                if old:
                    db.execute("UPDATE users SET username=?,display_name=?,active=?,password_hash=? WHERE id=?",
                               (name, display.strip(), active, encoded or old["password_hash"], uid))
                else:
                    db.execute("INSERT INTO users VALUES (?,?,?,'local',NULL,NULL,?,?,?)", (uid, name, display.strip(), encoded, active, int(time.time())))
            except sqlite3.IntegrityError:
                raise AuthError("duplicate", 409) from None
            if gids is not None:
                db.execute("DELETE FROM memberships WHERE user_id=?", (uid,))
                db.executemany("INSERT INTO memberships VALUES (?,?)", [(uid, gid) for gid in set(gids)])
            self._protect_admin(db)
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            return uid

    def delete_user(self, uid):
        with self.transaction() as db:
            if not db.execute("DELETE FROM users WHERE id=?", (uid,)).rowcount:
                raise AuthError("not_found", 404)
            self._protect_admin(db)

    def save_group(self, payload, gid=None):
        name = payload.get("name")
        names = payload.get("oidc_names", [])
        role = payload.get("role")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or role not in ("admin", "host"):
            raise AuthError("invalid_input")
        if not isinstance(names, list) or len(names) > 100 or not all(isinstance(n, str) and 1 <= len(n) <= 200 for n in names):
            raise AuthError("invalid_groups")
        with self.transaction() as db:
            if gid:
                current = db.execute("SELECT oidc_names FROM groups WHERE id=?", (gid,)).fetchone()
                if current is None:
                    raise AuthError("not_found", 404)
                # Local-only edits omit this field; an explicit [] still clears it.
                if "oidc_names" not in payload:
                    names = json.loads(current["oidc_names"])
            gid = gid or str(uuid.uuid4())
            try:
                db.execute('''INSERT INTO groups VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,role=excluded.role,oidc_names=excluded.oidc_names''', (gid, name.strip(), role, json.dumps(sorted(set(names)))))
            except sqlite3.IntegrityError:
                raise AuthError("duplicate", 409) from None
            self._protect_admin(db)
            db.execute("DELETE FROM sessions WHERE user_id IN (SELECT user_id FROM memberships WHERE group_id=?)", (gid,))
            db.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE source='oidc')")
            return gid

    def delete_group(self, gid):
        with self.transaction() as db:
            db.execute("DELETE FROM sessions WHERE user_id IN (SELECT user_id FROM memberships WHERE group_id=?)", (gid,))
            if not db.execute("DELETE FROM groups WHERE id=?", (gid,)).rowcount:
                raise AuthError("not_found", 404)
            self._protect_admin(db)
            db.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE source='oidc')")

    def oidc_identity(self, issuer, subject, claims, fingerprint):
        try:
            return self._oidc_identity(issuer, subject, claims, fingerprint)
        except AuthError as exc:
            if exc.key in ("ux.auth_no_access", "ux.auth_invalid_groups"):
                # A verified login which has lost access revokes older sessions too.
                with self.transaction() as db:
                    row = db.execute("SELECT id FROM users WHERE source='oidc' AND issuer=? AND subject=?", (issuer, subject)).fetchone()
                    if row:
                        db.execute("DELETE FROM sessions WHERE user_id=?", (row[0],))
                        db.execute("DELETE FROM memberships WHERE user_id=?", (row[0],))
            raise

    def _oidc_identity(self, issuer, subject, claims, fingerprint):
        if not isinstance(subject, str) or not 1 <= len(subject) <= 255:
            raise AuthError("oidc_failed", 401)
        with self.transaction() as db:
            cfg = self._meta_get(db, "settings")
            if fingerprint != self.fingerprint(cfg, db) or issuer != cfg["issuer"]:
                raise AuthError("config_changed", 409)
            external = claims.get(cfg["groups_claim"], [])
            if not isinstance(external, list) or len(external) > 1000 or not all(isinstance(x, str) and len(x) <= 200 for x in external):
                raise AuthError("invalid_groups", 403)
            gids = [r["id"] for r in db.execute("SELECT * FROM groups") if set(json.loads(r["oidc_names"])) & set(external)]
            if not gids:
                raise AuthError("no_access", 403)
            user = db.execute("SELECT * FROM users WHERE source='oidc' AND issuer=? AND subject=?", (issuer, subject)).fetchone()
            if user and not user["active"]:
                raise AuthError("no_access", 403)
            display = claims.get("name") or claims.get("preferred_username") or "OIDC"
            if not isinstance(display, str):
                display = "OIDC"
            if not user:
                if not cfg["auto_provision"]:
                    raise AuthError("no_access", 403)
                uid = str(uuid.uuid4())
                try:
                    name = username(claims.get("preferred_username", ""))
                except AuthError:
                    name = "oidc-" + uuid.uuid4().hex
                if db.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
                    name = "oidc-" + uuid.uuid4().hex
                db.execute("INSERT INTO users VALUES (?,?,?,'oidc',?,?,NULL,1,?)", (uid, name, display[:120], issuer, subject, int(time.time())))
            else:
                uid = user["id"]
            previous = {r[0] for r in db.execute("SELECT group_id FROM memberships WHERE user_id=?", (uid,))}
            if previous != set(gids):
                db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            db.execute("DELETE FROM memberships WHERE user_id=?", (uid,))
            db.executemany("INSERT INTO memberships VALUES (?,?)", [(uid, gid) for gid in gids])
            db.execute("UPDATE users SET display_name=? WHERE id=?", (display[:120], uid))
            if self._role(db, uid) == "admin":
                self._meta_set(db, "verified_provider", fingerprint)
            return uid

    def create_session(self, uid, lifetime, expected_fingerprint=None):
        token = secrets.token_urlsafe(32)
        with self.transaction() as db:
            if expected_fingerprint is not None and expected_fingerprint != self.fingerprint(db=db):
                raise AuthError("config_changed", 409)
            if not self._role(db, uid):
                raise AuthError("no_access", 403)
            db.execute("DELETE FROM sessions WHERE expires<=?", (int(time.time()),))
            db.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(token), uid, int(time.time()) + lifetime))
        return token

    def session_user(self, token):
        if not isinstance(token, str) or not 20 <= len(token) <= 200:
            return None
        with self.read() as db:
            row = db.execute('''SELECT u.id,u.username,u.display_name,u.source FROM sessions s
                JOIN users u ON u.id=s.user_id WHERE s.id=? AND s.expires>? AND u.active=1''', (digest(token), int(time.time()))).fetchone()
            if not row:
                return None
            role = self._role(db, row["id"])
            return {**dict(row), "role": role} if role else None

    def revoke_session(self, token):
        with self.transaction() as db:
            db.execute("DELETE FROM sessions WHERE id=?", (digest(token),))

    def revoke_user(self, uid):
        with self.transaction() as db:
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))

    def revoke_all_sessions(self):
        """Invalidate every local and OIDC session immediately."""
        with self.transaction() as db:
            db.execute("DELETE FROM sessions")

    def store_flow(self, payload):
        token = secrets.token_urlsafe(32)
        with self.transaction() as db:
            db.execute("DELETE FROM flows WHERE expires<=?", (int(time.time()),))
            if db.execute("SELECT count(*) FROM flows").fetchone()[0] >= 10000:
                raise AuthError("rate_limited", 429)
            protected = self._cipher.encrypt(json.dumps(payload).encode("utf-8")).decode("ascii")
            db.execute("INSERT INTO flows VALUES (?,?,?)", (digest(token), protected, int(time.time()) + 600))
        return token

    def pop_flow(self, token):
        with self.transaction() as db:
            row = db.execute("SELECT payload FROM flows WHERE id=? AND expires>?", (digest(token), int(time.time()))).fetchone()
            db.execute("DELETE FROM flows WHERE id=?", (digest(token),))
        if not row:
            return None
        try:
            return json.loads(self._cipher.decrypt(row[0].encode("ascii")).decode("utf-8"))
        except (InvalidToken, UnicodeDecodeError, ValueError):
            raise RuntimeError("Cannot decrypt stored OIDC flow; restore SESSION_SECRET") from None

    def allow_attempt(self, key, maximum=10, seconds=60):
        now = int(time.time())
        key = digest(key)
        with self.transaction() as db:
            db.execute("DELETE FROM limits WHERE started<=?", (now - 600,))
            row = db.execute("SELECT * FROM limits WHERE key=?", (key,)).fetchone()
            if not row or row["started"] <= now - seconds:
                if not row and db.execute("SELECT count(*) FROM limits").fetchone()[0] >= 20000:
                    return False
                db.execute("INSERT OR REPLACE INTO limits VALUES (?,?,1)", (key, now))
                return True
            if row["attempts"] >= maximum:
                return False
            db.execute("UPDATE limits SET attempts=attempts+1 WHERE key=?", (key,))
            return True
