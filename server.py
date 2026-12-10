"""
Open Podcast Studio - self-hosted remote podcast recording.

Authentication: named local users (Argon2) and Authlib OpenID Connect.
New installations create a random one-time Argon2 admin password and print it
once to the server console. Legacy auth.json files are ignored, never imported.
Persist DATA_DIR, keep it private and use HTTPS for public deployments.
"""

import asyncio
import hmac
import json
from urllib.parse import urlencode
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import tempfile
import wave
import zipfile
import io
from contextlib import asynccontextmanager, contextmanager
from html import escape as html_escape, unescape as html_unescape
from html.parser import HTMLParser
from json import dumps as json_dumps
from pathlib import Path

import uvicorn
from fastapi import (Cookie, Depends, FastAPI, HTTPException, Request, Response,
                     WebSocket, WebSocketDisconnect)
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               StreamingResponse)

# ---------------------------------------------------------------------------
# Optionale Abhaengigkeiten
# ---------------------------------------------------------------------------
try:
    import bcrypt as _bcrypt_impl  # Used only to upgrade existing legacy hashes.
    _HAVE_BCRYPT = True
except ImportError:
    _HAVE_BCRYPT = False

try:
    from itsdangerous import TimestampSigner
    _HAVE_ITSDANGEROUS = True
except ImportError:
    _HAVE_ITSDANGEROUS = False

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _check_deps():
    missing = []
    if not _HAVE_BCRYPT:
        missing.append("bcrypt")
    if not _HAVE_ITSDANGEROUS:
        missing.append("itsdangerous")
    if missing:
        print("FEHLER: Fehlende Pakete. Bitte installieren:")
        print(f"  pip install {' '.join(missing)}")
        raise SystemExit(1)

_check_deps()

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------
# Authentication state is managed in auth.sqlite3. No password is read from
# environment variables or legacy auth.json during first-run initialization.
SESSION_SECRET: str      = os.environ.get("SESSION_SECRET", "")
SESSION_MAX_AGE: int     = int(os.environ.get("SESSION_MAX_AGE_HOURS", "12")) * 3600

# Laufzeit-Konfig wird in config.json persistiert (editierbar per Admin-Panel).
# Defaults gelten nur beim allerersten Start.
CONFIG_PATH = None  # wird nach BASE-Definition gesetzt

COOKIE_NAME = "ps_session"  # Use a dedicated application origin.


# Identity store: migrations, permissions and revocable sessions are centralized.
from auth_store import AuthStore


# ---------------------------------------------------------------------------
# Pfade / Konstanten
# ---------------------------------------------------------------------------
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

DEFAULT_SAMPLE_RATE = 48000
DEFAULT_CHANNELS    = 1
SAMPLE_WIDTH        = 2

BASE       = Path(__file__).parent
LOCALE_DIR = BASE / "locale"
DEFAULT_LOCALE = "en"   # Default UI language for new installations

def _data_mount():
    # mountinfo sees same-filesystem bind mounts that ismount() misses. Reject
    # memory-backed filesystems: a mount is not necessarily durable storage.
    try:
        for line in Path('/proc/self/mountinfo').read_text().splitlines():
            fields = line.split()
            if len(fields) > 6 and fields[4] == '/data':
                sep = fields.index('-')
                return sep + 1 < len(fields) and fields[sep + 1] not in ('tmpfs', 'ramfs')
        return False
    except (OSError, ValueError, IndexError):
        return os.path.ismount('/data')


def _data_path(base, env, home, mounted, container):
    explicit = (env.get('DATA_DIR') or '').strip()
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_dir():
            raise RuntimeError(f'DATA_DIR does not exist: {path}. Check the existing data mount.')
    elif mounted:
        path = Path('/data')
    elif container:
        raise RuntimeError('Mount a persistent volume at /data, or mount and select another directory with DATA_DIR.')
    else:
        legacy = base.resolve() / 'data'
        xdg = Path(env.get('XDG_DATA_HOME') or home / '.local' / 'share')
        if not xdg.is_absolute():
            xdg = home / '.local' / 'share'
        path = legacy if legacy.is_dir() else xdg / 'openpodcast'
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path.resolve()


DATA_DIR = _data_path(BASE, os.environ, Path.home(), _data_mount(),
                      Path('/.dockerenv').exists() or Path('/run/.containerenv').exists())
print(f'Open Podcast data directory: {DATA_DIR}', flush=True)
UPLOADS    = DATA_DIR / "uploads"
UPLOADS.mkdir(parents=True, exist_ok=True)
# Verwaltete Branding-Dateien (Logo/Favicon) statt Data-URLs in config.json.
BRANDING_DIR = DATA_DIR / "branding"
BRANDING_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "config.json"


def _load_session_secret(data_dir: Path, configured: str = "") -> str:
    """Reuse an explicit secret or atomically publish one persistent secret.

    A private temporary file is fully written before the no-clobber hard link.
    Concurrent workers therefore never read a partly written secret and cannot
    overwrite each other's key. Storage errors abort startup, not persistence.
    """
    if configured:
        return configured
    path = data_dir / "session_secret"
    if not path.exists():
        fd, temporary = tempfile.mkstemp(prefix=".session-secret-", dir=data_dir)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as out:
                out.write(secrets.token_hex(32) + "\n")
                out.flush()
                os.fsync(out.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass  # Another worker published its complete key first.
        finally:
            Path(temporary).unlink(missing_ok=True)
    secret = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", secret):
        raise RuntimeError("Invalid session_secret file; restore it from backup. "
                           "It will not be silently replaced.")
    return secret


SESSION_SECRET = _load_session_secret(DATA_DIR, SESSION_SECRET)
_SIGNER = TimestampSigner(SESSION_SECRET, salt="podcast-session")
AUTH = AuthStore(DATA_DIR / "auth.sqlite3", secret_key=SESSION_SECRET)

# ---------------------------------------------------------------------------
# Persistente Konfiguration (config.json)
# ---------------------------------------------------------------------------
_CFG_LOCK = threading.Lock()
_CFG_DEFAULTS = {
    "token_days":       7,      # Standard-Laufzeit fuer Gast-Token in Tagen
    "recording_days":   30,     # Aufnahmen aelter als N Tage automatisch loeschen (0=deaktiviert)
    "chunk_hours":      72,     # Rohe Chunk-Dateien aelter als N Std loeschen (Feature 10)
    "log_days":         14,     # Gast-Console-Logs aelter als N Tage loeschen (0=deaktiviert)
    # Custom Branding (Feature 8)
    "brand_name":       "Podcast Studio",
    # Public Open Graph identity shared by /share and tokenized recorder previews.
    "social_title": "",
    "social_description": "Join our online podcast studio for a remote recording session.",
    "social_image_asset": None,
    "brand_color":      "",       # Leer = Akzentfarbe des aktiven Presets
    "brand_favicon":    "",     # Legacy Data-URL (nur noch Fallback beim Lesen)
    # Erweitertes Theming: Hintergrund, Buttontext und allgemeine Textfarbe
    # sind jetzt eigene Tokens. Leer = Wert aus dem gewaehlten Preset.
    "brand_preset":     "default",  # stable IDs: default=Dark, dark=Light, contrast
    "brand_bg":         "",         # Seitenhintergrund
    "brand_text":       "",         # Allgemeine UI-Textfarbe
    "brand_on_brand":   "",         # Textfarbe auf Brand-Flaechen (Buttons)
    # Verwaltete Branding-Dateien unter DATA_DIR/branding/ (Punkt 7).
    # Gespeichert wird nur Metadata; die Bytes liegen als Datei auf der Platte.
    "brand_logo_asset":        None,   # {"file","name","size","mime","updated_at"}
    "brand_favicon_asset":     None,
    # Logo/Favicon gehoeren zum jeweils gewaehlten globalen Theme-Preset.
    "global_preset_assets":    {},
    # Eigene globale Preset-Definitionen. Die Keys der eingebauten Presets
    # sind reserviert; Varianten davon werden als neue Presets angelegt.
    "global_presets":     [],
    # Wiederverwendbare Branding-Presets fuer Gaeste. Der Admin pflegt die
    # Bibliothek; Hosts weisen beim Erstellen eines Raums genau ein Preset zu.
    "branding_presets":  [],
    "room_preset_assignments": {},
    # Legacy-Mapping wird nur noch fuer bestehende Installationen gelesen.
    "room_branding":    {},
    "locale":            "en",   # Default language for a fresh installation
    "room_locales":      {},      # Optional recorder locale per room
    # Archived rooms -- list of room names
    "archived_rooms":   [],
    # Aufnahme-Schutzmechanismen (Recording guardrails)
    "require_guest_online": True,   # Start nur, wenn mindestens ein Gast online ist
    "require_guest_ready":  False,  # Gaeste muessen sich aktiv bereit melden
    "clip_threshold_dbfs":  -1.0,   # ab diesem Spitzenpegel gilt ein Sample als Clipping
    "clip_min_samples":     3,      # so viele aufeinanderfolgende Samples = echtes Clipping
}

def _cfg_load() -> dict:
    """Laedt config.json; fehlende Schluessel werden mit Defaults aufgefuellt.

    WICHTIG: config.json soll *immer* existieren (auch wenn nie Branding gesetzt
    wurde), damit alle Clients Branding konsistent vom Server beziehen koennen.
    """
    try:
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text())
            cfg  = dict(_CFG_DEFAULTS)
            cfg.update({k: v for k, v in data.items() if k in _CFG_DEFAULTS})
            return cfg
    except Exception:
        pass

    # Erststart oder defekte Datei -> Defaults schreiben und zurueckgeben.
    try:
        cfg = dict(_CFG_DEFAULTS)
        _cfg_save(cfg)
        return cfg
    except Exception:
        return dict(_CFG_DEFAULTS)

def _cfg_save(cfg: dict):
    with _CFG_LOCK:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2))

def _cfg_get(key: str):
    return _cfg_load().get(key, _CFG_DEFAULTS.get(key))


def _normalise_locale(value: str) -> str:
    value = str(value or DEFAULT_LOCALE).lower().replace('_', '-')
    code = value.split('-', 1)[0]
    if not re.fullmatch(r"[a-z]{2,3}", code):
        return DEFAULT_LOCALE
    candidate = LOCALE_DIR / f"{code}.json"
    return code if candidate.is_file() else DEFAULT_LOCALE


def _available_locales() -> list[dict]:
    result = []
    for path in sorted(LOCALE_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            meta = data.get("meta", {})
            result.append({"code": path.stem, "name": meta.get("name", path.stem),
                           "native_name": meta.get("native_name", path.stem)})
        except Exception:
            continue
    return result


def _load_locale(locale: str) -> dict:
    code = _normalise_locale(locale)
    try:
        return json.loads((LOCALE_DIR / f"{code}.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _global_locale() -> str:
    return _normalise_locale(_cfg_get("locale"))


def _room_locale(room: str) -> str:
    overrides = _cfg_get("room_locales") or {}
    return _normalise_locale(overrides.get(room) or _global_locale())

SAFE = re.compile(r"^[a-zA-Z0-9_-]+$")
# Dateinamen verwalteter Branding-Assets (kein Pfad, keine Traversal-Zeichen).
SAFE_FILE = re.compile(r"^[a-zA-Z0-9._-]+$")

# Presence-Schwellen (Heartbeat alle 2 s, Pegel alle 200 ms).
#   <= GUEST_STALE_AFTER      -> 🟢 online
#   <= GUEST_OFFLINE_AFTER    -> 🟡 stale   ("wackelt / keine Heartbeats mehr")
#   danach                    -> 🔴 offline
# Frueher galt GUEST_FORGET_AFTER (600 s) zugleich als Gelb-Grenze -> ein
# laengst verschwundener Gast blieb 10 Minuten lang gelb. Gelb kommt jetzt
# frueh (nach 3 fehlenden Heartbeats) und Rot nach 2 Minuten.
GUEST_STALE_AFTER   = 6.0    # 3 verpasste Heartbeats -> gelb
GUEST_OFFLINE_AFTER = 20.0   # danach rot
GUEST_FORGET_AFTER  = 120.0  # danach ganz aus der Liste entfernen
START_LEAD_SECONDS = 5.0

# Push presence updates even when guests go silent.
# Without this, the host UI only updates when a guest sends a heartbeat,
# so "offline" state changes are not visible until a manual refresh.
PRESENCE_TICK = 2.0

_LOGIN_ATTEMPTS: dict[str, list[float]] = {}
_LOGIN_LOCK = threading.Lock()
_LOGIN_LAST_PRUNE = 0.0
LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 60
LOGIN_MAX_IPS = 20000
LOGIN_PRUNE_INTERVAL = 30

# ---------------------------------------------------------------------------
# SQLite – Token-Datenbank
# ---------------------------------------------------------------------------
DB_PATH = DATA_DIR / "tokens.db"
_DB_LOCK = threading.Lock()


@contextmanager
def _db_conn():
    """Yield a transactional SQLite connection and always close its descriptor."""
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        with conn:
            yield conn
    finally:
        conn.close()


def _init_db():
    with _DB_LOCK, _db_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS guest_tokens (
                id          TEXT PRIMARY KEY,   -- UUID, kurzform
                token       TEXT UNIQUE NOT NULL,
                room        TEXT NOT NULL,
                label       TEXT NOT NULL DEFAULT '',
                created_at  REAL NOT NULL,
                expires_at  REAL NOT NULL,
                revoked     INTEGER NOT NULL DEFAULT 0
            )
        """)
        # Ancestry is committed together with the child token, even across crashes.
        token_columns = {r[1] for r in conn.execute("PRAGMA table_info(guest_tokens)")}
        if "parent_id" not in token_columns:
            conn.execute("ALTER TABLE guest_tokens ADD COLUMN parent_id TEXT")
        conn.execute("CREATE TABLE IF NOT EXISTS room_invitations(room TEXT PRIMARY KEY, token_id TEXT UNIQUE NOT NULL)")
        # Select one canonical legacy room link; preserve its URL and retain aliases for migration.
        for room_row in conn.execute("SELECT DISTINCT room FROM guest_tokens WHERE parent_id IS NULL OR parent_id=''").fetchall():
            room_name=room_row[0]
            if conn.execute("SELECT 1 FROM room_invitations WHERE room=?",(room_name,)).fetchone():continue
            candidate=conn.execute("SELECT id FROM guest_tokens WHERE room=? AND revoked=0 AND expires_at>? AND (parent_id IS NULL OR parent_id='') ORDER BY expires_at DESC,created_at DESC LIMIT 1",(room_name,time.time())).fetchone()
            if candidate:
                conn.execute("INSERT INTO room_invitations VALUES(?,?)",(room_name,candidate[0]))
                conn.execute("UPDATE guest_tokens SET expires_at=253402300799 WHERE id=?",(candidate[0],))
        # Legacy room URLs become aliases of the one canonical invitation.
        # Revoking/deleting that invitation also disables every old alias.
        conn.execute("UPDATE guest_tokens SET parent_id=(SELECT token_id FROM room_invitations WHERE room=guest_tokens.room) WHERE (parent_id IS NULL OR parent_id='') AND room IN (SELECT room FROM room_invitations) AND id NOT IN (SELECT token_id FROM room_invitations)")
        # Persistente Aufnahme-Identitaet: UI-Name und gemeinsame Zeitgrenzen.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS recording_sessions (
                number INTEGER PRIMARY KEY AUTOINCREMENT,
                room TEXT NOT NULL,
                session TEXT NOT NULL,
                created_at REAL NOT NULL,
                start_at INTEGER,
                stop_at INTEGER,
                UNIQUE(room, session)
            )
        """)
        # Marker-Tabelle: Zeitmarken die der Host waehrend der Aufnahme setzt.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS markers (
                id          TEXT PRIMARY KEY,    -- kurze ID
                room        TEXT NOT NULL,
                session     TEXT NOT NULL DEFAULT '',
                kind        TEXT NOT NULL,        -- 'ad' | 'cut_in' | 'cut_out'
                created_at  REAL NOT NULL,        -- Server-Zeit (epoch, s)
                offset_ms   INTEGER NOT NULL DEFAULT 0,  -- ms seit Aufnahmestart
                note        TEXT NOT NULL DEFAULT ''
            )
        """)
        # Raum-Registry: ein Raum existiert, sobald er einmal angelegt/besucht
        # wurde -- unabhaengig davon, ob schon Tokens oder Aufnahmen vorliegen.
        # Dadurch erscheinen neue Raeume sofort in der Admin-Uebersicht.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rooms (
                room        TEXT PRIMARY KEY,
                created_at  REAL NOT NULL
            )
        """)
        # Gast-Console-Logs: persistente Ablage der clientseitigen log()-Events.
        # RAM (GUEST_CONSOLE) bleibt fuer den Live-Blick; hier liegt die Historie,
        # damit Aufnahmen auch nachtraeglich analysiert werden koennen.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS guest_logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                room        TEXT NOT NULL,
                guest       TEXT NOT NULL DEFAULT '',
                session     TEXT NOT NULL DEFAULT '',
                ts          REAL NOT NULL,        -- Client-Zeit (epoch, s)
                level       TEXT NOT NULL DEFAULT 'info',  -- 'info' | 'ok' | 'err'
                msg         TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_guest_logs_room_ts ON guest_logs (room, ts)")
        # Clipping-Ereignisse: uebersteuerte Passagen eines Gastes. Immer an eine
        # session_id gebunden, damit sie einer konkreten Aufnahme zuordenbar sind.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS clip_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                room        TEXT NOT NULL,
                guest       TEXT NOT NULL DEFAULT '',
                session     TEXT NOT NULL DEFAULT '',
                ts          REAL NOT NULL,
                offset_ms   INTEGER NOT NULL DEFAULT 0,
                peak_dbfs   REAL NOT NULL DEFAULT 0,
                samples     INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_clip_events_room_ts ON clip_events (room, ts)")
        conn.commit()

_init_db()

# DB-Migration: note-Spalte in markers sicherstellen (falls alte DB vorhanden)
try:
    with _DB_LOCK, _db_conn() as conn:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(markers)").fetchall()]
        if "note" not in cols:
            conn.execute("ALTER TABLE markers ADD COLUMN note TEXT NOT NULL DEFAULT ''")
            conn.commit()
except Exception as e:
    print("[db] marker note migration failed:", e)


# Raum-Registry ------------------------------------------------------------

def _room_register(room: str) -> None:
    """Legt einen Raum in der Registry an (idempotent). So taucht ein neu
    erstellter Raum sofort in /admin/rooms auf -- nicht erst nach der ersten
    Aufnahme oder Token-Erzeugung."""
    try:
        with _DB_LOCK, _db_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO rooms (room, created_at) VALUES (?, ?)",
                (room, time.time()),
            )
            conn.commit()
    except Exception as e:
        print("[rooms] register failed:", e)


def _room_exists(room: str) -> bool:
    with _DB_LOCK, _db_conn() as c:
        registered=c.execute('SELECT 1 FROM rooms WHERE room=?',(room,)).fetchone()
    return bool(registered or room in ROOMS or (UPLOADS/room).is_dir())


def _room_registry_list() -> list[str]:
    try:
        with _DB_LOCK, _db_conn() as conn:
            rows = conn.execute("SELECT room FROM rooms").fetchall()
        return [r["room"] for r in rows]
    except Exception:
        return []


def _room_registry_delete(room: str) -> None:
    try:
        with _DB_LOCK, _db_conn() as conn:
            conn.execute("DELETE FROM rooms WHERE room=?", (room,))
            conn.commit()
    except Exception:
        pass


# Gast-Console-Logs (persistent) ------------------------------------------

def _guest_logs_store(room: str, guest: str, session: str, lines: list) -> None:
    """Schreibt Console-Zeilen eines Gastes persistent in die DB.

    `lines` ist die vom Client gelieferte Liste aus dict(ts, level, msg).
    Wird zusaetzlich zum RAM-Puffer (GUEST_CONSOLE) aufgerufen.
    """
    if not lines or not isinstance(lines, list):
        return
    now = time.time()
    rows = []
    for ln in lines[-50:]:
        if not isinstance(ln, dict):
            continue
        rows.append((
            room,
            str(guest or "")[:80],
            str(session or "")[:40],
            float(ln.get("ts") or now),
            str(ln.get("level") or "info")[:10],
            str(ln.get("msg") or "")[:400],
        ))
    if not rows:
        return
    try:
        with _DB_LOCK, _db_conn() as conn:
            conn.executemany(
                "INSERT INTO guest_logs (room, guest, session, ts, level, msg) "
                "VALUES (?, ?, ?, ?, ?, ?)", rows)
            conn.commit()
    except Exception as e:
        print("[guest_logs] store failed:", e)


def _clip_event_store(room: str, guest: str, session: str, ts: float,
                      offset_ms: int, peak_dbfs: float, samples: int,
                      duration_ms: int) -> None:
    """Persistiert ein Clipping-Ereignis (Admin-Logs + spaetere Analyse)."""
    try:
        with _DB_LOCK, _db_conn() as conn:
            conn.execute(
                "INSERT INTO clip_events (room, guest, session, ts, offset_ms, "
                "peak_dbfs, samples, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (room, str(guest or "")[:80], str(session or "")[:40], float(ts),
                 int(offset_ms), float(peak_dbfs), int(samples), int(duration_ms)))
            conn.commit()
    except Exception as e:
        print("[clip_events] store failed:", e)


def _clip_events_query(room: str, session: str | None = None,
                       since: float = 0.0, limit: int = 2000) -> list[dict]:
    try:
        with _DB_LOCK, _db_conn() as conn:
            if session:
                rows = conn.execute(
                    "SELECT * FROM clip_events WHERE room=? AND session=? AND ts>? "
                    "ORDER BY ts ASC LIMIT ?",
                    (room, session, float(since), int(limit))).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM clip_events WHERE room=? AND ts>? "
                    "ORDER BY ts ASC LIMIT ?",
                    (room, float(since), int(limit))).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        print("[clip_events] query failed:", e)
        return []


def _guest_logs_query(room: str, since: float = 0.0, limit: int = 4000) -> list[dict]:
    """Liefert Console-Logs eines Raums (aelteste zuerst), optional ab `since`."""
    try:
        with _DB_LOCK, _db_conn() as conn:
            rows = conn.execute(
                "SELECT guest, session, ts, level, msg FROM guest_logs "
                "WHERE room=? AND ts > ? ORDER BY ts ASC, id ASC LIMIT ?",
                (room, float(since or 0.0), int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        print("[guest_logs] query failed:", e)
        return []


def _guest_logs_delete_room(room: str) -> None:
    try:
        with _DB_LOCK, _db_conn() as conn:
            conn.execute("DELETE FROM guest_logs WHERE room=?", (room,))
            conn.commit()
    except Exception:
        pass


# Marker-Operationen -------------------------------------------------------

MARKER_KINDS = {"ad", "cut_in", "cut_out"}


def _new_session_id() -> str:
    """Kurze, URL-/Pfad-sichere Session-ID für eine Aufnahme.

    Wir nutzen Base36 aus current time (ms) + 2 Bytes Randomness.
    Ergebnis ist kompakt (gut für UI/Ordnernamen) und ausreichend eindeutig.
    """
    now_ms = int(time.time() * 1000)
    rnd = secrets.token_hex(2)  # 4 hex chars
    base36 = "0123456789abcdefghijklmnopqrstuvwxyz"
    n = now_ms
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = base36[r] + out
    out = out or "0"
    return f"s{out}{rnd}"  # beginnt bewusst mit 's'


def _recording_info(room: str, session: str, start_at: int | None = None,
                    stop_at: int | None = None) -> dict:
    """Stable public name; legacy timestamps are decoded without renaming paths."""
    created = time.time()
    if re.fullmatch(r"s[0-9a-z]+[0-9a-f]{4}", session):
        try:
            candidate = int(session[1:-4], 36) / 1000
            if 1577836800 < candidate < created + 86400:
                created = candidate
        except ValueError:
            pass
    if start_at is not None:
        created = start_at / 1000
    with _DB_LOCK, _db_conn() as conn:
        row = conn.execute("SELECT * FROM recording_sessions WHERE room=? AND session=?",
                           (room, session)).fetchone()
        if row is None:
            conn.execute("INSERT INTO recording_sessions (room,session,created_at,start_at,stop_at) "
                         "VALUES (?,?,?,?,?)", (room, session, created, start_at, stop_at))
        elif start_at is not None or stop_at is not None:
            conn.execute("UPDATE recording_sessions SET start_at=COALESCE(?,start_at), "
                         "stop_at=COALESCE(?,stop_at) WHERE room=? AND session=?",
                         (start_at, stop_at, room, session))
        conn.commit()
        data = dict(conn.execute("SELECT * FROM recording_sessions WHERE room=? AND session=?",
                                 (room, session)).fetchone())
    stamp = time.strftime("%d.%m.%Y %H:%M:%S UTC", time.gmtime(data["created_at"]))
    word = "Recording" if _global_locale() == "en" else "Aufnahme"
    data["label"] = f"{word} {data['number']:03d} · {room} · {stamp}"
    return data


def _session_has_files(room: str, session: str) -> bool:
    root = UPLOADS / room
    return root.is_dir() and any((g / session).is_dir() for g in root.iterdir() if g.is_dir())


def _session_in_use(room: str, session: str) -> bool:
    # Caller may already hold _LOCK; do not acquire it recursively.
    r = ROOMS.get(room, {})
    if r.get("rec_session") != session:
        return False
    cmd = r.get("command", {})
    if r.get("rec_state") == "recording":
        return True
    if cmd.get("action") == "stop" and time.time() * 1000 < (cmd.get("stop_at") or 0) + 120000:
        return True
    return any(g.get("session") == session and g.get("state") in ("recording", "uploading")
               and time.time() - g.get("last_seen", 0) < 120 for g in r.get("guests", {}).values())


def _prune_session_metadata(room: str, session: str) -> bool:
    """Only remove shared markers after the LAST participant track is gone."""
    if _session_has_files(room, session) or _session_in_use(room, session):
        return False
    with _DB_LOCK, _db_conn() as conn:
        conn.execute("DELETE FROM markers WHERE room=? AND session=?", (room, session))
        conn.execute("DELETE FROM recording_sessions WHERE room=? AND session=?", (room, session))
        conn.commit()
    mix = _mixdown_path(room, session)
    mix.unlink(missing_ok=True)
    return True


def _recording_catalog(room: str) -> list[dict]:
    root = UPLOADS / room
    ids = {s.name for g in (root.iterdir() if root.is_dir() else []) if g.is_dir()
           for s in g.iterdir() if s.is_dir() and SAFE.fullmatch(s.name)}
    r = ROOMS.get(room, {})
    sid = r.get("rec_session")
    if sid and _session_in_use(room, sid):
        ids.add(sid)
    return sorted((_recording_info(room, sid) for sid in ids),
                  key=lambda x: (x["created_at"], x["number"]), reverse=True)


def _marker_create(room: str, session: str, kind: str,
                   offset_ms: int = 0, note: str = "") -> dict:
    marker_id = secrets.token_hex(4)
    now       = time.time()
    with _DB_LOCK, _db_conn() as conn:
        conn.execute(
            "INSERT INTO markers (id, room, session, kind, created_at, offset_ms, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (marker_id, room, session[:40], kind, now, int(offset_ms), note[:200]),
        )
        conn.commit()
    return {"id": marker_id, "room": room, "session": session, "kind": kind,
            "created_at": now, "offset_ms": int(offset_ms), "note": note}


def _marker_list(room: str, session: str | None = None) -> list[dict]:
    with _DB_LOCK, _db_conn() as conn:
        if session:
            rows = conn.execute(
                "SELECT * FROM markers WHERE room=? AND session=? ORDER BY offset_ms ASC, created_at ASC",
                (room, session)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM markers WHERE room=? ORDER BY created_at DESC", (room,)).fetchall()
    return [dict(r) for r in rows]


def _marker_sessions(room: str) -> list[str]:
    """Alle Sessions eines Raums, fuer die Marker existieren (neueste zuerst)."""
    with _DB_LOCK, _db_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT session FROM markers WHERE room=? AND session<>'' "
            "ORDER BY session DESC",
            (room,),
        ).fetchall()
    return [str(r["session"]) for r in rows if r["session"]
            and (_session_has_files(room, str(r["session"]))
                 or _session_in_use(room, str(r["session"])))]


def _marker_delete(marker_id: str) -> bool:
    with _DB_LOCK, _db_conn() as conn:
        cur = conn.execute("DELETE FROM markers WHERE id=?", (marker_id,))
        conn.commit()
    return cur.rowcount > 0


# Token-Operationen --------------------------------------------------------

def _token_create(room: str, days: int, label: str = "", parent_id: str | None = None, expires_at: float | None = None) -> dict:
    """Erzeugt einen neuen Gast-Token und speichert ihn in der DB."""
    token_id  = secrets.token_hex(4)          # kurze ID fuer Verwaltung
    token_val = secrets.token_urlsafe(32)      # 256-Bit Einladungstoken
    now       = time.time()
    expires   = now + days * 86400 if expires_at is None else expires_at
    with _DB_LOCK, _db_conn() as conn:
        conn.execute(
            "INSERT INTO guest_tokens (id, token, room, label, created_at, expires_at, parent_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (token_id, token_val, room, label[:80], now, expires, parent_id),
        )
        conn.commit()
    return {"id": token_id, "token": token_val, "room": room,
            "label": label, "created_at": now, "expires_at": expires, "parent_id": parent_id}


def _token_resolve(token_val: str) -> dict | None:
    """
    Prueft Token und gibt {room, expires_at, ...} zurueck, oder None.
    Timing-sicher: auch bei fehlendem Token wird verglichen.
    """
    with _DB_LOCK, _db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM guest_tokens WHERE revoked=0", ()
        ).fetchall()
    # Timing-sicherer Vergleich ueber alle Zeilen
    found = None
    for r in row:
        if hmac.compare_digest(r["token"], token_val):
            found = r
    if found is None:
        return None
    if time.time() > found["expires_at"]:
        return None  # abgelaufen
    return dict(found)


def _token_list(room: str) -> list[dict]:
    with _DB_LOCK, _db_conn() as conn:
        rows = conn.execute(
            "SELECT t.* FROM guest_tokens t JOIN room_invitations i ON i.token_id=t.id WHERE i.room=? ORDER BY t.created_at DESC", (room,)
        ).fetchall()
    return [dict(r) for r in rows]


def _token_revoke(token_id: str) -> bool:
    with _DB_LOCK, _db_conn() as conn:
        cur = conn.execute(
            "UPDATE guest_tokens SET revoked=1 WHERE id=?", (token_id,)
        )
        conn.commit()
    return cur.rowcount > 0




_MARKER_WRITE_LOCK = threading.Lock()
_MARKER_COPY_BLOCK = 1024 * 1024
MARKER_MAX_PER_WAV = 5000


def _wav_add_markers(wav_path: Path, markers: list[dict]):
    """Replace RIFF cue/label chunks by streaming the WAV through a temp file."""
    import stat
    import struct

    if len(markers) > MARKER_MAX_PER_WAV:
        raise ValueError("too many markers for one WAV")
    ordered = sorted(markers, key=lambda m: max(0, int(m.get("offset_ms") or 0)))

    def chunk(cid: bytes, payload: bytes) -> bytes:
        return cid + struct.pack("<I", len(payload)) + payload + (b"\0" if len(payload) & 1 else b"")

    cue_entries = []
    label_entries = []
    with _MARKER_WRITE_LOCK, wav_path.open("rb") as source:
        file_size = os.fstat(source.fileno()).st_size
        header = source.read(12)
        if len(header) != 12 or header[:4] != b"RIFF" or header[8:] != b"WAVE":
            return False
        riff_end = struct.unpack("<I", header[4:8])[0] + 8
        if riff_end != file_size:
            raise ValueError("unsupported or truncated RIFF length")

        sample_rate = 0
        block_align = 0
        data_size = None
        pos = 12
        while pos < riff_end:
            source.seek(pos)
            raw = source.read(8)
            if len(raw) != 8:
                raise ValueError("truncated RIFF chunk header")
            cid, size = raw[:4], struct.unpack("<I", raw[4:])[0]
            payload = pos + 8
            end = payload + size + (size & 1)
            if end > riff_end:
                raise ValueError("RIFF chunk exceeds file boundary")
            if cid == b"fmt " and size >= 16:
                fmt = source.read(16)
                fmt_values = struct.unpack("<HHIIHH", fmt)
                sample_rate = fmt_values[2]
                block_align = fmt_values[4]
            elif cid == b"data":
                data_size = size
            pos = end
        if not sample_rate or not block_align or data_size is None:
            return False
        if data_size % block_align:
            raise ValueError("WAV data chunk ends mid-frame")
        frames = data_size // block_align
        for cue_id, marker in enumerate(ordered, start=1):
            offset_ms = max(0, int(marker.get("offset_ms") or 0))
            sample_offset = min(frames, int(round(offset_ms * sample_rate / 1000.0)))
            cue_entries.append(struct.pack("<II4sIII", cue_id, sample_offset, b"data", 0, 0, sample_offset))
            kind = str(marker.get("kind") or "")[:40]
            note = str(marker.get("note") or "")[:200]
            label = (kind + (": " if note else "") + note).strip() or kind or "marker"
            label_payload = struct.pack("<I", cue_id) + label.encode("utf-8", errors="replace") + b"\0"
            label_entries.append(chunk(b"labl", label_payload))
        marker_chunks = b""
        if cue_entries:
            marker_chunks = chunk(b"cue ", struct.pack("<I", len(cue_entries)) + b"".join(cue_entries))
            marker_chunks += chunk(b"LIST", b"adtl" + b"".join(label_entries))

        fd, tmp_name = tempfile.mkstemp(prefix=".markers-", suffix=".wav", dir=wav_path.parent)
        temporary = None
        try:
            temporary = Path(tmp_name)
            output = os.fdopen(fd, "wb")
            fd = -1  # ownership transferred to the file object
            with output:
                output.write(b"RIFF\0\0\0\0WAVE")
                source.seek(12)
                pos = 12
                while pos < riff_end:
                    source.seek(pos)
                    raw = source.read(8)
                    cid, size = raw[:4], struct.unpack("<I", raw[4:])[0]
                    payload = pos + 8
                    end = payload + size + (size & 1)
                    is_old_marker = cid == b"cue "
                    if cid == b"LIST" and size >= 4:
                        source.seek(payload)
                        is_old_marker = source.read(4) == b"adtl"
                    if not is_old_marker:
                        source.seek(pos)
                        output.write(source.read(8))
                        source.seek(payload)
                        remaining = size + (size & 1)
                        while remaining:
                            block = source.read(min(_MARKER_COPY_BLOCK, remaining))
                            if not block:
                                raise ValueError("truncated RIFF chunk payload")
                            output.write(block)
                            remaining -= len(block)
                    pos = end
                output.write(marker_chunks)
                new_size = output.tell() - 8
                if new_size > 0xFFFFFFFF:
                    raise ValueError("RIFF output exceeds 4 GiB")
                output.seek(4)
                output.write(struct.pack("<I", new_size))
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary, stat.S_IMODE(wav_path.stat().st_mode))
            os.replace(temporary, wav_path)
            return True
        finally:
            if fd >= 0:
                try:os.close(fd)
                except OSError:pass
            if temporary is not None:
                try:temporary.unlink(missing_ok=True)
                except OSError:pass
            else:
                try:os.unlink(tmp_name)
                except OSError:pass

def _session_wavs(room: str, session: str) -> list[tuple[str, Path]]:
    """Liefert alle fertigen Gast-WAVs einer Session, stabil nach Gast sortiert."""
    check_ident(room, session)
    room_dir = UPLOADS / room
    if not room_dir.exists():
        return []
    wavs = []
    for guest_dir in sorted(room_dir.iterdir()):
        if not guest_dir.is_dir() or guest_dir.name.startswith("."):
            continue
        wav = guest_dir / session / "full.wav"
        if wav.exists() and wav.stat().st_size > 44:
            wavs.append((guest_dir.name, wav))
    return wavs


def _mixdown_path(room: str, session: str) -> Path:
    check_ident(room, session)
    # Abgeleitete Dateien bewusst ausserhalb der Gast-/Session-Baumstruktur
    # halten, damit /sessions und Cleanup sie nicht als Gastaufnahme interpretieren.
    return DATA_DIR / "mixdowns" / room / session / "mixdown.mp3"


_MIXDOWN_SEMAPHORE = threading.BoundedSemaphore(2)
MIXDOWN_TIMEOUT_SECONDS = 1800


def _ensure_session_mixdown(room: str, session: str, force: bool = False) -> Path | None:
    """Create/update a mixdown with bounded process concurrency and disk-backed output."""
    tmp = None
    acquired = False
    try:
        wavs = _session_wavs(room, session)
        if not wavs:
            return None
        dest = _mixdown_path(room, session)
        snapshot = []
        for guest, path in wavs:
            stat_result = path.stat()
            snapshot.append((guest, path, stat_result.st_size, stat_result.st_mtime_ns))
        newest_wav_ns = max(item[3] for item in snapshot)
        if (not force and dest.is_file() and dest.stat().st_size > 0
                and dest.stat().st_mtime_ns >= newest_wav_ns):
            return dest
        if not _MIXDOWN_SEMAPHORE.acquire(blocking=False):
            return None
        acquired = True
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".mixdown-", suffix=".tmp.mp3", dir=dest.parent)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb"):
                pass
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        cmd = [FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
               "-filter_complex_threads", "1"]
        for _, path, _, _ in snapshot:
            cmd += ["-i", str(path)]
        if len(snapshot) == 1:
            cmd += ["-map", "0:a:0", "-vn", "-codec:a", "libmp3lame", "-b:a", "192k", str(tmp)]
        else:
            inputs = "".join(f"[{i}:a:0]" for i in range(len(snapshot)))
            graph = f"{inputs}amix=inputs={len(snapshot)}:duration=longest:dropout_transition=0:normalize=1[mix]"
            cmd += ["-filter_complex", graph, "-map", "[mix]", "-vn",
                    "-codec:a", "libmp3lame", "-b:a", "192k", str(tmp)]
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=MIXDOWN_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired:
            print("[mixdown] FFmpeg-Zeitlimit erreicht")
            return None
        except OSError as exc:
            print("[mixdown] FFmpeg konnte nicht gestartet werden:", exc)
            return None
        if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            print("[mixdown] FFmpeg fehlgeschlagen (keine Ausgabe erzeugt)")
            return None
        current = _session_wavs(room, session)
        current_snapshot = []
        for guest, path in current:
            stat_result = path.stat()
            current_snapshot.append((guest, path, stat_result.st_size, stat_result.st_mtime_ns))
        if current_snapshot != snapshot:
            print("[mixdown] Quelldateien änderten sich während der Erzeugung; Ausgabe verworfen")
            return None
        os.replace(tmp, dest)
        return dest
    except OSError as exc:
        print("[mixdown] Dateioperation fehlgeschlagen:", exc)
        return None
    finally:
        if acquired:
            _MIXDOWN_SEMAPHORE.release()
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def safe(*parts):
    for p in parts:
        if not SAFE.match(p):
            raise HTTPException(400, "Ungueltiger Pfad-Bestandteil: " + p)
    return UPLOADS.joinpath(*parts)


def check_ident(*parts):
    for p in parts:
        if not SAFE.match(p):
            raise HTTPException(400, "Ungueltiger Bezeichner: " + p)


# ---------------------------------------------------------------------------
# Session / Auth
# ---------------------------------------------------------------------------

def _make_session_cookie(user_id: str) -> str:
    """Issue an opaque, revocable user session; role-only cookies are rejected."""
    return AUTH.create_session(user_id, SESSION_MAX_AGE)


def _session_role(token: str) -> str | None:
    user = AUTH.session_user(token)
    return user["role"] if user else None


def _check_rate_limit(ip: str) -> bool:
    global _LOGIN_LAST_PRUNE
    now = time.monotonic()
    with _LOGIN_LOCK:
        if now - _LOGIN_LAST_PRUNE >= LOGIN_PRUNE_INTERVAL:
            cutoff = now - LOGIN_WINDOW_SECONDS
            expired = [key for key, stamps in _LOGIN_ATTEMPTS.items()
                       if not stamps or stamps[-1] <= cutoff]
            for key in expired:
                _LOGIN_ATTEMPTS.pop(key, None)
            _LOGIN_LAST_PRUNE = now
        attempts = _LOGIN_ATTEMPTS.get(ip)
        if attempts is None:
            # Never evict a still-active bucket: that would let attackers
            # bypass the per-IP limit by cycling source addresses.
            if len(_LOGIN_ATTEMPTS) >= LOGIN_MAX_IPS:
                return False
            attempts = []
        attempts = [stamp for stamp in attempts
                    if now - stamp < LOGIN_WINDOW_SECONDS]
        if len(attempts) >= LOGIN_MAX_ATTEMPTS:
            _LOGIN_ATTEMPTS[ip] = attempts
            return False
        attempts.append(now)
        _LOGIN_ATTEMPTS[ip] = attempts
        return True


def require_auth(ps_session: str | None = Cookie(default=None)):
    """Beliebig eingeloggt (admin ODER host)."""
    if not ps_session or _session_role(ps_session) is None:
        # Roadmap 6: abgelehnte Zugriffe zaehlen, damit die Diagnose-Ansicht
        # zwischen "leer" und "nicht angemeldet" unterscheiden kann.
        _diag_bump("auth_failures")
        _diag_bump("room_list_unauthenticated")
        raise HTTPException(
            status_code=303,
            headers={"Location": "/login"},
            detail="Nicht authentifiziert",
        )
    return _session_role(ps_session)


def require_admin(ps_session: str | None = Cookie(default=None)):
    """Nur die Admin-Rolle (Feature 13)."""
    role = _session_role(ps_session) if ps_session else None
    if role is None:
        _diag_bump("auth_failures")
        _diag_bump("room_list_unauthenticated")
        raise HTTPException(status_code=303, headers={"Location": "/login"},
                            detail="Nicht authentifiziert")
    if role != "admin":
        _diag_bump("room_list_denied")
        _error_record("auth", "Admin-Route ohne Admin-Rolle aufgerufen",
                      detail=f"Rolle: {role}")
        raise HTTPException(status_code=403, detail="Nur fuer Admins")
    return role


# ---------------------------------------------------------------------------
# Roadmap 6: Betriebs-Telemetrie fuer Health & Diagnostics
# ---------------------------------------------------------------------------
# Der Server sammelt einige leichte Kennzahlen im Speicher, damit das
# Admin-Panel einen echten Zustandsbericht zeigen kann statt nur "laeuft".
# Alles ist bewusst fluechtig: nach einem Neustart beginnt die Messung neu.
SERVER_START_TS = time.time()

# Ringpuffer fuer die letzten Serverfehler. Kein Log-Ersatz, sondern das, was
# ein Admin im Panel sofort sehen muss.
ERROR_LOG_MAX = 100
_ERROR_LOG: list[dict] = []
_ERROR_LOG_LOCK = threading.Lock()

# Zaehler fuer Zugriffe auf die Raumliste (Roadmap 6: room-list request status
# und Berechtigungsfehler sichtbar machen).
_DIAG_COUNTERS = {
    "room_list_ok": 0,
    "room_list_denied": 0,
    "room_list_unauthenticated": 0,
    "room_list_error": 0,
    "auth_failures": 0,
    "upload_chunks": 0,
    "upload_bytes": 0,
    "upload_errors": 0,
    "finish_ok": 0,
    "finish_errors": 0,
    "wav_rebuilds": 0,
}
_DIAG_LOCK = threading.Lock()

# Letzter Raumlisten-Zugriff, damit im Panel sichtbar ist, wann und mit welchem
# Ergebnis zuletzt gelesen wurde.
_ROOM_LIST_LAST: dict = {}


def _diag_bump(key: str, amount: int = 1) -> None:
    with _DIAG_LOCK:
        if key in _DIAG_COUNTERS:
            _DIAG_COUNTERS[key] += amount


def _diag_snapshot() -> dict:
    with _DIAG_LOCK:
        return dict(_DIAG_COUNTERS)


def _error_record(source: str, message: str, room: str = "", detail: str = "") -> None:
    """Legt einen Fehler in den Ringpuffer und schreibt ihn auf stdout.

    `source` ist die Herkunft (z. B. "ws-host", "upload", "merge"), damit ein
    Admin die Meldung ohne Code-Kenntnis zuordnen kann.
    """
    entry = {
        "ts": time.time(),
        "source": str(source)[:40],
        "room": str(room)[:80],
        "message": str(message)[:500],
        "detail": str(detail)[:1000],
    }
    with _ERROR_LOG_LOCK:
        _ERROR_LOG.append(entry)
        if len(_ERROR_LOG) > ERROR_LOG_MAX:
            del _ERROR_LOG[:len(_ERROR_LOG) - ERROR_LOG_MAX]
    print(f"[{entry['source']}] {entry['message']}" + (f" :: {entry['detail']}" if detail else ""))


def _errors_recent(limit: int = 50, since: float = 0.0) -> list[dict]:
    with _ERROR_LOG_LOCK:
        rows = [e for e in _ERROR_LOG if e["ts"] > since]
    return rows[-limit:][::-1]


def _fmt_uptime(seconds: float) -> str:
    s = int(max(0, seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


# ---------------------------------------------------------------------------
# Raum-State (In-Memory)
# ---------------------------------------------------------------------------
ROOMS = {}
GUEST_CONSOLE = {}  # room -> list[dict]
_CONSOLE_LOCK = threading.Lock()

_LOCK = threading.Lock()


def _room(room):
    r = ROOMS.get(room)
    if r is None:
        r = {"command":  {"action": None, "start_at": None, "session": None, "issued_at": 0},
             "settings": {"audio_only": True, "debug_level": 0},
             "guests":   {},
             # Idempotenz-Buch: verarbeitete Trigger (action|session|issued_at).
             "cmd_seen": {},
             "rec_state": "idle"}
        ROOMS[room] = r
    return r


def _prune(room_obj):
    now = time.time()
    dead = [g for g, info in room_obj["guests"].items()
            if now - info.get("last_seen", 0) > GUEST_FORGET_AFTER]
    for g in dead:
        room_obj["guests"].pop(g, None)


def _prune_level_throttle(max_age: float = 300.0) -> None:
    """Raeumt die Pegel-Drossel-Map auf.

    _LEVEL_LAST_SENT bekommt pro Raum einen Eintrag und wurde frueher nie
    geleert -> bei vielen kurzlebigen Raeumen ein langsam wachsendes Leck.
    Eintraege, die laenger als max_age nicht mehr angefasst wurden, gehoeren
    zu Raeumen ohne aktive Gaeste und koennen weg.
    """
    now = time.time()
    stale = [rm for rm, ts in _LEVEL_LAST_SENT.items() if now - ts > max_age]
    for rm in stale:
        _LEVEL_LAST_SENT.pop(rm, None)


# ---------------------------------------------------------------------------
# Roadmap 5: Single-Host-Instance Lock (Session Locking)
# ---------------------------------------------------------------------------
# Pro Raum darf genau EINE Host-Instanz steuern (Start/Stopp/Settings/Marker/
# Mikrofonwahl). Weitere Host-Clients erhalten einen Read-only-Zustand.
#
# Modell:
#   _HOST_LOCKS[room] = {
#       "room": str, "client_id": str, "role": "host"|"admin",
#       "label": str,               # Anzeigename fuer die UI
#       "acquired_at": float,       # Unix-Sekunden
#       "last_renew": float,
#       "expires_at": float,        # Ablauf; wird bei jedem Renew verlaengert
#       "connected": bool,          # WebSocket der steuernden Instanz offen?
#   }
#
# Lebenszyklus:
#   acquire  -> erster Client bekommt den Lock (mode="control")
#   renew    -> Heartbeat (WS-Ping oder HTTP) verlaengert expires_at
#   release  -> expliziter Verzicht (Tab schliessen, "Steuerung abgeben")
#   recovery -> nach Disconnect laeuft eine kurze Kulanzzeit (GRACE); danach
#               ist der Lock "stale" und wird beim naechsten Zugriff automatisch
#               freigegeben. Ein Serverneustart leert die Locks vollstaendig,
#               weil der Zustand absichtlich nur In-Memory gehalten wird.
HOST_LOCK_TTL = 30.0      # Gueltigkeit ab dem letzten Renew (verbundener Host)
HOST_LOCK_GRACE = 20.0    # Kulanzzeit nach einem Disconnect (Reload/Netzwerk)

_HOST_LOCKS: dict[str, dict] = {}
_HOST_LOCK_MUTEX = threading.Lock()

# Steuerbefehle, die den Lock zwingend brauchen.
LOCK_GUARDED_ACTIONS = ("trigger", "settings", "marker", "marker_delete", "set_mic")


def _lock_public(lock: dict | None, now: float | None = None) -> dict | None:
    """Serialisierbare Sicht auf einen Lock (ohne interne Felder)."""
    if not lock:
        return None
    now = now if now is not None else time.time()
    return {
        "room":        lock["room"],
        "client_id":   lock["client_id"],
        "role":        lock["role"],
        "label":       lock.get("label", ""),
        "acquired_at": round(lock["acquired_at"], 3),
        "last_renew":  round(lock["last_renew"], 3),
        "expires_at":  round(lock["expires_at"], 3),
        "expires_in":  round(max(0.0, lock["expires_at"] - now), 1),
        "connected":   bool(lock.get("connected")),
        "ttl":         HOST_LOCK_TTL,
        "grace":       HOST_LOCK_GRACE,
    }


def _lock_is_stale(lock: dict, now: float) -> bool:
    return now >= lock["expires_at"]


def _lock_prune_locked(room: str, now: float) -> dict | None:
    """Entfernt einen abgelaufenen Lock. Erwartet _HOST_LOCK_MUTEX."""
    lock = _HOST_LOCKS.get(room)
    if lock is None:
        return None
    if _lock_is_stale(lock, now):
        _HOST_LOCKS.pop(room, None)
        return None
    return lock


def _lock_get(room: str) -> dict | None:
    now = time.time()
    with _HOST_LOCK_MUTEX:
        lock = _lock_prune_locked(room, now)
        return dict(lock) if lock else None


def _lock_acquire(room: str, client_id: str, role: str = "host",
                  label: str = "", force: bool = False) -> dict:
    """Versucht den Lock zu bekommen.

    Rueckgabe: {"mode": "control"|"readonly", "lock": <public>,
                "acquired": bool, "takeover": bool, "reason": str}
    """
    now = time.time()
    with _HOST_LOCK_MUTEX:
        cur = _lock_prune_locked(room, now)
        takeover = False
        reason = ""
        if cur and cur["client_id"] != client_id and not force:
            # Fremder, gueltiger Lock -> Read-only.
            return {"mode": "readonly", "acquired": False, "takeover": False,
                    "reason": "locked_by_other", "lock": _lock_public(cur, now)}
        if cur and cur["client_id"] != client_id and force:
            takeover = True
            reason = "takeover"
        elif cur and cur["client_id"] == client_id:
            reason = "renewed"
        else:
            reason = "acquired"
        lock = {
            "room": room,
            "client_id": client_id,
            "role": role,
            "label": label or (cur or {}).get("label", ""),
            "acquired_at": (cur or {}).get("acquired_at", now) if reason == "renewed" else now,
            "last_renew": now,
            "expires_at": now + HOST_LOCK_TTL,
            "connected": True,
        }
        _HOST_LOCKS[room] = lock
        return {"mode": "control", "acquired": True, "takeover": takeover,
                "reason": reason, "lock": _lock_public(lock, now)}


def _lock_renew(room: str, client_id: str) -> dict:
    now = time.time()
    with _HOST_LOCK_MUTEX:
        cur = _lock_prune_locked(room, now)
        if cur is None:
            return {"mode": "none", "renewed": False, "reason": "no_lock", "lock": None}
        if cur["client_id"] != client_id:
            return {"mode": "readonly", "renewed": False, "reason": "locked_by_other",
                    "lock": _lock_public(cur, now)}
        cur["last_renew"] = now
        cur["expires_at"] = now + HOST_LOCK_TTL
        cur["connected"] = True
        return {"mode": "control", "renewed": True, "reason": "renewed",
                "lock": _lock_public(cur, now)}


def _lock_release(room: str, client_id: str) -> dict:
    now = time.time()
    with _HOST_LOCK_MUTEX:
        cur = _lock_prune_locked(room, now)
        if cur is None:
            return {"released": False, "reason": "no_lock", "lock": None}
        if cur["client_id"] != client_id:
            return {"released": False, "reason": "not_owner",
                    "lock": _lock_public(cur, now)}
        _HOST_LOCKS.pop(room, None)
        return {"released": True, "reason": "released", "lock": None}


def _lock_mark_disconnected(room: str, client_id: str) -> dict | None:
    """Disconnect der steuernden Instanz: Lock bleibt fuer HOST_LOCK_GRACE
    reserviert, damit ein Reload oder kurzer Netzausfall die Steuerung
    zurueckbekommt. Danach ist er stale und faellt an den naechsten Host."""
    now = time.time()
    with _HOST_LOCK_MUTEX:
        cur = _lock_prune_locked(room, now)
        if cur is None or cur["client_id"] != client_id:
            return None
        cur["connected"] = False
        cur["expires_at"] = min(cur["expires_at"], now + HOST_LOCK_GRACE)
        return _lock_public(cur, now)


def _lock_holds(room: str, client_id: str) -> bool:
    """True, wenn client_id aktuell steuern darf.

    Ist kein Lock vorhanden (z. B. direkt nach einem Serverneustart), darf ein
    identifizierter Client steuern und bekommt den Lock implizit.
    """
    if not client_id:
        # Ohne Client-Kennung nur erlauben, wenn niemand den Raum haelt.
        return _lock_get(room) is None
    res = _lock_acquire(room, client_id)
    return res["mode"] == "control"


# ---------------------------------------------------------------------------
# WebSocket-Hub (Phase 5: Echtzeit-Kanal)
# ---------------------------------------------------------------------------
# Pro Raum halten wir zwei Mengen offener WebSockets:
#   - host_sockets[room]  : Host-/Admin-Panels (empfangen den Raum-Status-Push)
#   - guest_sockets[room] : Gast-Recorder      (empfangen command + settings)
# Der In-Memory-Zustand ROOMS bleibt die einzige Quelle der Wahrheit. Bei jeder
# Aenderung (Trigger, Settings, Marker, Heartbeat) pushen wir an die passende
# Gruppe. Der Chunk-Upload laeuft UNVERAENDERT ueber HTTP (PUT /upload ...).
#
# Wichtig: WebSockets leben im asyncio-Loop. Die Sende-Funktionen sind async.
# Aus synchronen HTTP-Routen (Trigger/Settings/Marker) stossen wir den Broadcast
# ueber den laufenden Event-Loop an (run_coroutine_threadsafe-frei, da FastAPI-
# Handler async sind -> wir machen die relevanten Routen async und awaiten).
_WS_HOSTS:  dict[str, set] = {}
_WS_GUESTS: dict[str, set] = {}
_WS_LOCK = threading.Lock()


def _ws_add(bucket: dict, room: str, ws) -> None:
    with _WS_LOCK:
        bucket.setdefault(room, set()).add(ws)


def _ws_remove(bucket: dict, room: str, ws) -> None:
    with _WS_LOCK:
        s = bucket.get(room)
        if s:
            s.discard(ws)
            if not s:
                bucket.pop(room, None)


def _ws_targets(bucket: dict, room: str) -> list:
    with _WS_LOCK:
        return list(bucket.get(room, ()))


async def _ws_send(ws, payload: dict) -> bool:
    try:
        await ws.send_json(payload)
        return True
    except Exception:
        return False


async def _broadcast_guests(room: str) -> None:
    """Schickt command + settings + server_time an alle Gaeste eines Raums."""
    with _LOCK:
        r = _room(room)
        msg = {
            "type":        "command",
            "command":     dict(r["command"]),
            "settings":    dict(r["settings"]),
            # Guardrails muessen auch beim Gast bekannt sein: nur so kann der
            # Recorder die Bereit-Meldung anfordern und Clipping korrekt melden.
            "guardrails":  {
                "require_guest_ready": bool(_cfg_get("require_guest_ready")),
                "clip_threshold_dbfs": float(_cfg_get("clip_threshold_dbfs")),
                "clip_min_samples":    int(_cfg_get("clip_min_samples")),
            },
            "server_time": int(time.time() * 1000),
            # issued_at steckt in command, aber wir lassen es explizit drin und
            # sorgen hier dafür, dass es immer mitkommt (für Client-Dedupe/Debug).
        }
    for ws in _ws_targets(_WS_GUESTS, room):
        ok = await _ws_send(ws, msg)
        if not ok:
            _ws_remove(_WS_GUESTS, room, ws)


async def _broadcast_host_status(room: str) -> None:
    """Schickt den vollstaendigen Raum-Status an alle Host-Panels eines Raums."""
    payload = _build_status(room)
    payload["type"] = "status"
    for ws in _ws_targets(_WS_HOSTS, room):
        ok = await _ws_send(ws, payload)
        if not ok:
            _ws_remove(_WS_HOSTS, room, ws)


# --- Sprint 2 (QA): leichtgewichtiger Pegel-Kanal --------------------------
# Der volle Status-Push (inkl. Marker-DB-Query) ist zu teuer, um ihn mehrmals
# pro Sekunde zu senden. Gaeste schicken darum zusaetzlich zum 2s-Heartbeat
# ein sehr kleines {"type":"level"}-Paket (~250ms), das nur den RMS traegt.
# Wir spiegeln es unveraendert an die Host-Panels; der Host glaettet lokal.
LEVEL_MIN_INTERVAL = 0.12          # Broadcast-Drossel pro Raum (Sekunden)
_LEVEL_LAST_SENT: dict[str, float] = {}


async def _broadcast_host_levels(room: str) -> None:
    """Schickt nur die aktuellen Pegel aller Gaeste an die Host-Panels."""
    now = time.time()
    last = _LEVEL_LAST_SENT.get(room, 0.0)
    if now - last < LEVEL_MIN_INTERVAL:
        return
    _LEVEL_LAST_SENT[room] = now
    targets = _ws_targets(_WS_HOSTS, room)
    if not targets:
        return
    with _LOCK:
        r = _room(room)
        levels = [{"guest": g,
                   "rms":  float(i.get("rms", 0.0) or 0.0),
                   "peak": float(i.get("peak", 0.0) or 0.0)}
                  for g, i in r["guests"].items()]
    msg = {"type": "levels", "room": room, "levels": levels,
           "server_time": int(now * 1000)}
    for ws in targets:
        if not await _ws_send(ws, msg):
            _ws_remove(_WS_HOSTS, room, ws)


def _guest_ready_state(info: dict, conn_state: str) -> dict:
    """Fasst zusammen, ob ein Gast technisch und explizit aufnahmebereit ist."""
    perms = info.get("permissions") or {}
    mic_ok = bool(info.get("mic_active", False)) and perms.get("microphone") != "denied"
    cam_needed = not bool(info.get("audio_only", True))
    cam_ok = (not cam_needed) or (perms.get("camera") != "denied"
                                  and bool(info.get("cam_active", False)))
    device_ok = not bool(info.get("mic_mismatch_flag"))
    blockers = []
    if conn_state != "online":
        blockers.append("offline")
    if perms.get("microphone") == "denied":
        blockers.append("mic_permission")
    elif not mic_ok:
        blockers.append("mic_signal")
    if cam_needed and not cam_ok:
        blockers.append("camera")
    if not device_ok:
        blockers.append("device_mismatch")
    return {
        "tech_ready": conn_state == "online" and mic_ok and cam_ok and device_ok,
        "declared_ready": bool(info.get("declared_ready")),
        "blockers": blockers,
    }


def _start_gate(room: str) -> dict:
    """Prueft, ob eine Aufnahme gestartet werden darf.

    Regeln (Admin-konfigurierbar):
      - require_guest_online : mindestens ein Gast ist online und technisch bereit
      - require_guest_ready  : jeder online-Gast hat sich aktiv bereit gemeldet
    """
    status = _build_status(room)
    guests = status.get("guests", [])
    online = [g for g in guests if g.get("connection") == "online"]
    require_online = bool(_cfg_get("require_guest_online"))
    require_ready = bool(_cfg_get("require_guest_ready"))
    tech_ready = [g for g in online if (g.get("ready") or {}).get("tech_ready")]

    if require_online and not online:
        return {"ok": False, "reason": "no_guest_online",
                "detail": "Kein Gast ist online. Die Aufnahme kann nicht starten.",
                "guests": []}
    if require_online and not tech_ready:
        names = ", ".join((g.get("display_name") or g.get("guest") or "?") for g in online)
        return {"ok": False, "reason": "no_guest_ready",
                "detail": f"Kein Gast ist aufnahmebereit ({names}). "
                          "Pruefe Mikrofon-Freigabe und Geraeteauswahl.",
                "guests": [g.get("guest") for g in online]}
    if require_ready:
        missing = [g for g in online if not (g.get("ready") or {}).get("declared_ready")]
        if missing:
            names = ", ".join((g.get("display_name") or g.get("guest") or "?") for g in missing)
            return {"ok": False, "reason": "not_declared_ready",
                    "detail": f"Diese Gaeste haben sich noch nicht bereit gemeldet: {names}.",
                    "guests": [g.get("guest") for g in missing]}
    return {"ok": True, "reason": "", "detail": "",
            "guests": [g.get("guest") for g in tech_ready]}


def _cmd_remember(r: dict, action: str, session: str, issued_at: int) -> bool:
    """Idempotenz: True, wenn dieser Befehl neu ist (und damit auszufuehren).

    Der Schluessel besteht aus action + session + issued_at -- exakt der Tripel,
    den auch der Recorder zum Deduplizieren nutzt. Wiederholte Zustellungen
    (Reconnect, Doppelklick, Retry) bleiben dadurch folgenlos.
    """
    seen = r.setdefault("cmd_seen", {})
    key = f"{action}|{session or ''}|{int(issued_at)}"
    now = time.time()
    for k, ts in list(seen.items()):
        if now - ts > 3600:
            seen.pop(k, None)
    if key in seen:
        return False
    seen[key] = now
    return True


def _build_status(room: str) -> dict:
    """Erzeugt das Status-Objekt (Gaeste, command, settings, marker) -- die
    gemeinsame Basis fuer HTTP /host/status und den WebSocket-Push."""
    now_s = time.time()
    with _LOCK:
        r = _room(room)
        _prune(r)
        guests = []
        for info in r["guests"].values():
            age  = now_s - info.get("last_seen", 0)
            conn = ("online" if age <= GUEST_STALE_AFTER
                    else "stale" if age <= GUEST_OFFLINE_AFTER
                    else "offline")
            row  = {k: info.get(k) for k in (
                "guest", "client_id", "display_name", "session", "state",
                "mic_label", "speaker_label", "rms", "queue", "rec_mb", "up_mb")}
            # Sprint 2: Mic-Inventar + aktuelles Geraet + Wechsel-Status.
            row["mic_devices"]          = info.get("mic_devices", [])
            row["current_mic_deviceId"] = info.get("current_mic_deviceId", "")
            row["active_mic_deviceId"]  = info.get("active_mic_deviceId", "")
            row["mic_active"]           = bool(info.get("mic_active", True))
            row["mic_alert"]            = info.get("mic_alert")
            row["mic_lost_during_recording"] = bool(info.get("mic_lost_during_recording"))
            # Auswahl != aktives Geraet -> der Host sieht die Abweichung direkt.
            row["mic_mismatch"] = bool(
                info.get("current_mic_deviceId") and info.get("active_mic_deviceId")
                and info.get("current_mic_deviceId") != info.get("active_mic_deviceId"))
            info["mic_mismatch_flag"] = row["mic_mismatch"]
            # Berechtigungen + Geraetepruefung (Start-Gate).
            row["permissions"]    = dict(info.get("permissions") or {})
            row["cam_active"]     = bool(info.get("cam_active", False))
            row["ready"]          = _guest_ready_state(info, conn)
            row["declared_ready"] = bool(info.get("declared_ready"))
            # Clipping-Telemetrie (live).
            row["clipping"]       = bool(info.get("clipping"))
            row["clip_count"]     = int(info.get("clip_count", 0) or 0)
            row["clip_last_dbfs"] = float(info.get("clip_last_dbfs", 0.0) or 0.0)
            row["clip_last_ts"]   = float(info.get("clip_last_ts", 0.0) or 0.0)
            row["peak"]           = float(info.get("peak", 0.0) or 0.0)
            row["mic_pending"]          = bool(info.get("mic_cmd"))
            row["mic_last_result"]      = info.get("mic_last_result")
            row["connection"]         = conn
            row["seconds_since_seen"] = round(age, 1)
            guests.append(row)
        guests.sort(key=lambda x: (x.get("display_name") or x.get("guest") or "").lower())
        lobby_rows = _lobby_list(r, now_s)
        cmd      = dict(r["command"])
        settings = dict(r["settings"])
        cur_session = r.get("rec_session", "")
    markers = _marker_list(room, cur_session) if cur_session else []
    # Fix (Review): Der Host brauchte bisher pro Status-Push zwei zusaetzliche
    # HTTP-Requests, um die Marker der im Dropdown gewaehlten Session zu holen.
    # Wir liefern die bekannten Sessions gleich mit, damit der Client nur noch
    # bei einem echten Session-Wechsel nachladen muss.
    try:
        catalog = _recording_catalog(room)
        sessions_known = [entry["session"] for entry in catalog]
        if cur_session not in sessions_known:
            cur_session, markers = "", []
    except Exception:
        sessions_known, catalog = [], []
    return {
        "ok": True, "room": room, "server_time": int(now_s * 1000),
        "command": cmd, "settings": settings, "guests": guests,
        # Punkt 8: Wartende Gaeste, die noch keinen Namen bestaetigt haben.
        "lobby": lobby_rows,
        "lobby_count": len(lobby_rows),
        "online_count": sum(1 for g in guests if g["connection"] == "online"),
        "ready_count": sum(1 for g in guests
                           if (g.get("ready") or {}).get("tech_ready")),
        "markers": markers, "session": cur_session,
        "marker_sessions": sessions_known,
        "recording_sessions": catalog,
        # Roadmap 5: Wer steuert diesen Raum gerade?
        "lock": _lock_public(_lock_get(room)),
        "guardrails": {
            "require_guest_online": bool(_cfg_get("require_guest_online")),
            "require_guest_ready":  bool(_cfg_get("require_guest_ready")),
            "clip_threshold_dbfs":  float(_cfg_get("clip_threshold_dbfs")),
            "clip_min_samples":     int(_cfg_get("clip_min_samples")),
        },
    }


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
_LIFESPAN_STARTUP = []
_LIFESPAN_SHUTDOWN = []


def _register_lifecycle(startup, shutdown):
    """Register application lifecycle handlers without deprecated on_event."""
    _LIFESPAN_STARTUP.append(startup)
    _LIFESPAN_SHUTDOWN.append(shutdown)


@asynccontextmanager
async def _app_lifespan(app):
    started = []
    try:
        for handler in _LIFESPAN_STARTUP:
            await handler()
            started.append(handler)
        yield
    finally:
        for handler in reversed(started):
            await _LIFESPAN_SHUTDOWN[_LIFESPAN_STARTUP.index(handler)]()


app = FastAPI(lifespan=_app_lifespan)


# ── Login / Logout ──────────────────────────────────────────────────────────

# Login, logout and OIDC routes are installed by auth_routes below.


def _page_gate(admin_only=False):
    # Only interactive pages start login. Do not copy arbitrary query parameters
    # (especially credentials) into the OIDC flow or change API/guest semantics.
    def gate(request: Request):
        try:
            guard = require_admin if admin_only else require_auth
            return guard(request.cookies.get(COOKIE_NAME))
        except HTTPException as exc:
            if exc.status_code != 303:
                raise
            target = request.url.path
            room = request.query_params.get('room', '')
            if target in ('/host', '/host.html') and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', room):
                target += '?' + urlencode({'room': room})
            raise HTTPException(303, 'Login required', headers={
                'Location': '/login?' + urlencode({'next': target}),
                'Cache-Control': 'private, no-store',
            }) from None
    return gate


# ── Geschuetzte Seiten ───────────────────────────────────────────────────────

@app.get("/")
@app.get("/index.html")
def index(_auth=Depends(_page_gate())):
    return _render_page("index.html")


# ---------------------------------------------------------------------------
# Sprint 3: Branding flickerfrei ausliefern
# ---------------------------------------------------------------------------
# Frueher holte jede Seite das Branding per fetch('/branding') NACH dem ersten
# Paint. Bis die Antwort da war, galt der CSS-Default (--brand: var(--ok)) ->
# beim Reload blitzte kurz Gruen auf den Buttons auf. Workaround war ein
# "visibility:hidden bis Branding da"-Hack, der die Seite flackern/springen
# liess.
#
# Jetzt rendert der Server die Branding-Variablen direkt in den <head> der
# HTML-Seite. Beim ersten Paint stimmen die Farben bereits -- kein FOUC,
# kein Verstecken der Seite, kein zusaetzlicher Request.
# Semantische Farben (--ok/--warn/--accent) werden bewusst NICHT angefasst.

def _hex_parse(color: str) -> tuple[int, int, int] | None:
    raw = str(color or "").strip()
    m = re.match(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$", raw)
    if not m:
        return None
    h = m.group(1)
    if len(h) == 3:               # #abc -> #aabbcc
        h = "".join(c * 2 for c in h)
    n = int(h, 16)
    return (n >> 16) & 255, (n >> 8) & 255, n & 255


def _brand_hover(rgb: tuple[int, int, int]) -> str:
    """Hover-Farbe: ~18 % Richtung Weiss aufhellen (wie bisher im Client)."""
    mix = lambda c: max(0, min(255, round(c + (255 - c) * 0.18)))
    return "#" + "".join(f"{mix(c):02x}" for c in rgb)


# ---------------------------------------------------------------------------
# Theme-Presets und abgeleitete Farbtokens
# ---------------------------------------------------------------------------
# Bisher war nur die Primaerfarbe konfigurierbar; Hintergrund, Textfarbe und
# der Text auf Brand-Flaechen waren in jeder Seite fest verdrahtet. Jetzt gibt
# es drei versionierte Presets als Basis, die einzeln ueberschrieben werden
# koennen. Alles Weitere (Panels, Rahmen, gedaempfter Text) wird aus Hinter-
# grund und Textfarbe berechnet, damit ein helles Theme nicht von Hand
# nachgepflegt werden muss.

BRAND_PRESETS = {
    "default":  {"version": 2, "label": "Dark", "appearance": "dark",
                 "bg": "#0f1115", "text": "#e8eaed", "brand": "#30a46c"},
    "dark":     {"version": 2, "label": "Light", "appearance": "light",
                 "bg": "#f6f7f9", "text": "#15171b", "brand": "#30a46c"},
    "contrast": {"version": 1, "label": "High Contrast",
                 "bg": "#000000", "text": "#ffffff", "brand": "#ffd400"},
}
DEFAULT_PRESET = "default"


def _global_presets(cfg: dict | None = None) -> dict[str, dict]:
    """Eingebaute und vom Admin angelegte globale Presets als gemeinsamer Katalog."""
    cfg = cfg or _cfg_load()
    result = {key: {**value, "key": key, "builtin": True}
              for key, value in BRAND_PRESETS.items()}
    for raw in cfg.get("global_presets") or []:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or "").strip().lower()
        if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", key)
                or key in BRAND_PRESETS):
            # Eingebaute Presets sind reserviert und duerfen nicht durch
            # benutzerdefinierte Datensaetze ueberschrieben werden.
            continue
        base = BRAND_PRESETS[DEFAULT_PRESET]
        result[key] = {
            "key": key,
            "label": str(raw.get("label") or base["label"])[:60],
            "version": int(raw.get("version") or base.get("version") or 1),
            "bg": str(raw.get("bg") or base["bg"]),
            "text": str(raw.get("text") or base["text"]),
            "brand": str(raw.get("brand") or base["brand"]),
            "on_brand": str(raw.get("on_brand") or ""),
            "appearance": str(raw.get("appearance") or "dark"),
            "builtin": key in BRAND_PRESETS,
            "custom": True,
        }
    return result


def _brand_preset(name: str | None = None, cfg: dict | None = None) -> dict:
    presets = _global_presets(cfg)
    key = str(name or "").strip().lower()
    return presets.get(key, presets[DEFAULT_PRESET])


def _rel_lum(rgb: tuple[int, int, int]) -> float:
    def lin(v: float) -> float:
        c = v / 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(rgb[0]) + 0.7152 * lin(rgb[1]) + 0.0722 * lin(rgb[2])


def _contrast(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    la, lb = _rel_lum(a), _rel_lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> str:
    """Mischt zwei Farben; t=0 ergibt a, t=1 ergibt b."""
    return "#" + "".join(f"{round(a[i] + (b[i] - a[i]) * t):02x}" for i in range(3))


def _theme_tokens(cfg: dict) -> dict:
    """Berechnet alle Theme-Variablen aus Preset plus Overrides.

    Panels, Rahmen und gedaempfter Text werden aus Hintergrund und Textfarbe
    abgeleitet. Dadurch funktioniert auch ein heller Hintergrund, ohne dass
    jede Seite eigene Regeln braucht.
    """
    preset = _brand_preset(cfg.get("brand_preset"), cfg)
    preset_key = str(preset.get("key") or DEFAULT_PRESET)

    def pick(key: str, fallback: str) -> str:
        val = str(cfg.get(key) or "").strip()
        return val if _hex_parse(val) else fallback

    bg_hex    = pick("brand_bg", preset["bg"])
    text_hex  = pick("brand_text", preset["text"])
    brand_hex = pick("brand_color", preset["brand"])

    bg    = _hex_parse(bg_hex)    or _hex_parse(preset["bg"])
    text  = _hex_parse(text_hex)  or _hex_parse(preset["text"])
    brand = _hex_parse(brand_hex) or _hex_parse(preset["brand"])

    # Panels heben sich leicht vom Hintergrund ab -- Richtung Text, damit die
    # Abstufung bei hellen wie dunklen Themes in die richtige Richtung geht.
    panel  = _mix(bg, text, 0.06)
    panel2 = _mix(bg, text, 0.03)
    border = _mix(bg, text, 0.18)
    muted  = _mix(text, bg, 0.38)
    # Weitere abgeleitete Flaechen: bisher standen diese Werte als feste
    # Hex-Codes in jeder Seite und haben jedes helle Theme gebrochen.
    muted_2       = _mix(text, bg, 0.55)   # zweite, ruhigere Textstufe
    border_strong = _mix(bg, text, 0.30)   # Rahmen auf Bedienelementen
    surface_hover = _mix(bg, text, 0.10)   # Hover-Flaeche auf Panels

    # Manuelle Buttontextfarben sind verbindlich. Schwarz/Weiss wird nur
    # automatisch gewaehlt, wenn kein Override gespeichert ist. Schlechter
    # Kontrast erzeugt eine Warnung, aber keine heimliche Ueberschreibung.
    requested_on = str(cfg.get("brand_on_brand") or preset.get("on_brand") or "").strip()
    on_brand_manual = bool(_hex_parse(str(cfg.get("brand_on_brand") or "").strip()))
    on_brand_effective = requested_on if _hex_parse(requested_on) else _brand_on(brand)

    return {
        "preset":         preset["label"],
        "preset_key":     preset_key,
        "preset_version": preset["version"],
        "color_scheme":   "light" if _rel_lum(bg) > 0.5 else "dark",
        "bg":             bg_hex,
        "panel":          panel,
        "panel2":         panel2,
        "border":         border,
        "text":           text_hex,
        "muted":          muted,
        "muted_2":        muted_2,
        "border_strong":  border_strong,
        "surface_hover":  surface_hover,
        "brand":          brand_hex,
        "brand_hover":    _brand_hover(brand),
        "brand_on":       on_brand_effective,
        "brand_on_requested": requested_on,
        "brand_on_manual":    on_brand_manual,
        "brand_on_adjusted":  False,
        "brand_on_warning":   on_brand_manual and _contrast(_hex_parse(on_brand_effective), brand) < 4.5,
        "bg_manual":          bool(_hex_parse(str(cfg.get("brand_bg") or "").strip())),
        "text_manual":        bool(_hex_parse(str(cfg.get("brand_text") or "").strip())),
        "contrast_text_bg":   round(_contrast(text, bg), 2),
        "contrast_on_brand":  round(_contrast(_hex_parse(on_brand_effective) or (255, 255, 255), brand), 2),
    }


def _brand_on(rgb: tuple[int, int, int]) -> str:
    """Textfarbe auf Brand-Flaechen nach WCAG-Kontrast (schwarz oder weiss)."""
    def lin(v: float) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4
    L = 0.2126 * lin(rgb[0]) + 0.7152 * lin(rgb[1]) + 0.0722 * lin(rgb[2])
    c_white = (max(L, 1.0) + 0.05) / (min(L, 1.0) + 0.05)
    c_black = (max(L, 0.0) + 0.05) / (min(L, 0.0) + 0.05)
    return "#000000" if c_black >= c_white else "#ffffff"



# ---------------------------------------------------------------------------
# Punkt 7: Branding als verwaltete Dateien (kein Data-URL-Blob in config.json)
# ---------------------------------------------------------------------------
# Frueher wanderten Logo und Favicon als base64-Data-URL in config.json. Das
# blaeht die Konfiguration auf, macht jedes Backup teuer und schickt bei jedem
# Seitenaufruf denselben Blob durch den <head>. Jetzt liegen die Bytes als
# Datei unter DATA_DIR/branding/, config.json haelt nur noch Metadaten, und
# die Auslieferung laeuft ueber eine eigene Route mit ETag/Cache-Header.

# Pro globalem Preset gibt es genau ein Logo sowie ein optionales Favicon.
BRANDING_KINDS = ("logo", "favicon")
BRANDING_MIME = {
    "image/png":     ".png",
    "image/jpeg":    ".jpg",
    "image/svg+xml": ".svg",
    "image/webp":    ".webp",
    "image/gif":     ".gif",
    "image/x-icon":  ".ico",
    "image/vnd.microsoft.icon": ".ico",
}
BRANDING_MAX_BYTES = 2 * 1024 * 1024


def _branding_asset(kind: str) -> dict | None:
    """Metadaten eines Branding-Assets; None wenn nicht gesetzt/Datei fehlt."""
    if kind not in BRANDING_KINDS:
        return None
    cfg = _cfg_load()
    preset_key = str(cfg.get("brand_preset") or DEFAULT_PRESET)
    per_preset = cfg.get("global_preset_assets") or {}
    meta = (per_preset.get(preset_key) or {}).get(kind)
    if not isinstance(meta, dict):
        return None
    fname = str(meta.get("file") or "")
    if not fname or not SAFE_FILE.match(fname):
        return None
    path = BRANDING_DIR / fname
    if not path.is_file():
        return None
    return dict(meta)


def _branding_asset_path(kind: str) -> Path | None:
    meta = _branding_asset(kind)
    if not meta:
        return None
    return BRANDING_DIR / str(meta["file"])


def _branding_asset_url(kind: str) -> str:
    """Oeffentliche URL inkl. Versions-Query, damit Browser sauber neu laden."""
    meta = _branding_asset(kind)
    if not meta:
        return ""
    return f"/branding/{kind}?v={int(meta.get('updated_at') or 0)}"


def _global_preset_asset_url(preset_key: str, kind: str = "logo",
                             cfg: dict | None = None) -> str:
    cfg = cfg or _cfg_load()
    meta = ((cfg.get("global_preset_assets") or {}).get(preset_key) or {}).get(kind)
    if not isinstance(meta, dict):
        return ""
    fname = str(meta.get("file") or "")
    if not fname or not SAFE_FILE.match(fname) or not (BRANDING_DIR / fname).is_file():
        return ""
    return (f"/branding/global-preset/{preset_key}/{kind}"
            f"?v={int(meta.get('updated_at') or 0)}")


def _branding_store(kind: str, data: bytes, mime: str, original_name: str,
                    preset_key: str | None = None) -> dict:
    """Schreibt ein Branding-Asset und ersetzt ein evtl. vorhandenes."""
    if kind not in BRANDING_KINDS:
        raise HTTPException(400, "Unbekannter Branding-Typ")
    if not data:
        raise HTTPException(400, "Leere Datei")
    if len(data) > BRANDING_MAX_BYTES:
        raise HTTPException(413, "Datei zu gross (max. 2 MB)")
    mime = (mime or "").split(";")[0].strip().lower()
    ext = BRANDING_MIME.get(mime)
    if not ext:
        raise HTTPException(415, "Nicht unterstuetztes Bildformat")
    if mime == "image/svg+xml" and re.search(rb"<script|javascript:|onload=",
                                             data[:200000], re.I):
        # SVG kann Skripte tragen -> aktive Inhalte werden abgelehnt.
        raise HTTPException(400, "SVG mit aktiven Inhalten wird abgelehnt")

    cfg = _cfg_load()
    preset_key = str(preset_key or cfg.get("brand_preset") or DEFAULT_PRESET)
    old_meta = ((cfg.get("global_preset_assets") or {}).get(preset_key) or {}).get(kind)
    old = (BRANDING_DIR / str(old_meta.get("file"))) if isinstance(old_meta, dict) and SAFE_FILE.match(str(old_meta.get("file") or "")) else None
    fname = f"{kind}-{secrets.token_hex(8)}{ext}"
    (BRANDING_DIR / fname).write_bytes(data)
    meta = {
        "file": fname,
        "name": str(original_name or fname)[:120],
        "size": len(data),
        "mime": mime,
        "updated_at": int(time.time()),
    }
    per_preset = dict(cfg.get("global_preset_assets") or {})
    slot = dict(per_preset.get(preset_key) or {})
    slot[kind] = meta
    per_preset[preset_key] = slot
    cfg["global_preset_assets"] = per_preset
    cfg[f"brand_{kind}_asset"] = meta
    if kind == "favicon":
        cfg["brand_favicon"] = ""   # Legacy-Data-URL ist damit abgeloest.
    _cfg_save(cfg)
    if old and old.name != fname:
        try:
            old.unlink()
        except OSError:
            pass
    return meta


def _branding_clear(kind: str, preset_key: str | None = None) -> None:
    cfg = _cfg_load()
    preset_key = str(preset_key or cfg.get("brand_preset") or DEFAULT_PRESET)
    old_meta = ((cfg.get("global_preset_assets") or {}).get(preset_key) or {}).get(kind)
    old = ((BRANDING_DIR / str(old_meta.get("file")))
           if isinstance(old_meta, dict)
           and SAFE_FILE.match(str(old_meta.get("file") or "")) else None)
    per_preset = dict(cfg.get("global_preset_assets") or {})
    slot = dict(per_preset.get(preset_key) or {})
    slot[kind] = None
    per_preset[preset_key] = slot
    cfg["global_preset_assets"] = per_preset
    cfg[f"brand_{kind}_asset"] = None
    if kind == "favicon":
        cfg["brand_favicon"] = ""
    _cfg_save(cfg)
    if old:
        try:
            old.unlink()
        except OSError:
            pass


def _preset_asset_url(preset_id: str, meta: dict | None) -> str:
    if not preset_id or not isinstance(meta, dict):
        return ""
    fname = str(meta.get("file") or "")
    if not fname or not SAFE_FILE.match(fname) or not (BRANDING_DIR / fname).is_file():
        return ""
    return f"/branding/preset/{preset_id}/logo?v={int(meta.get('updated_at') or 0)}"


def _room_presets_public(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or _cfg_load()
    result = []
    for raw in cfg.get("branding_presets") or []:
        if not isinstance(raw, dict) or not raw.get("id") or not raw.get("name"):
            continue
        p = dict(raw)
        p["logo"] = _preset_asset_url(str(p["id"]), p.get("logo_asset"))
        p["social_image"] = _social_image_url(p, str(p["id"]))
        result.append(p)
    return result


def _room_preset(room: str, cfg: dict | None = None) -> dict | None:
    cfg = cfg or _cfg_load()
    preset_id = str((cfg.get("room_preset_assignments") or {}).get(room) or "")
    return next((p for p in _room_presets_public(cfg) if str(p.get("id")) == preset_id), None)


SOCIAL_IMAGE_MAX_BYTES = 5 * 1024 * 1024
SOCIAL_IMAGE_MAX_PIXELS = 20_000_000
SOCIAL_IMAGE_MIN_DIMENSIONS = (240, 126)


def _social_image_dimensions(data: bytes, mime: str) -> tuple[int, int]:
    """Read dimensions from PNG/JPEG headers without trusting MIME or decoding uploads."""
    if mime == "image/png":
        if (len(data) < 45 or not data.startswith(b"\x89PNG\r\n\x1a\n")
                or data[8:16] != b"\x00\x00\x00\rIHDR"
                or not data.endswith(b"IEND\xaeB`\x82")):
            raise HTTPException(400, "Invalid PNG image")
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if mime != "image/jpeg" or len(data) < 16 or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise HTTPException(415, "Use a valid JPEG or PNG image")
    pos = 2
    sof = {0xC0,0xC1,0xC2,0xC3,0xC5,0xC6,0xC7,0xC9,0xCA,0xCB,0xCD,0xCE,0xCF}
    while pos < len(data) - 4:
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos >= len(data): break
        marker = data[pos]; pos += 1
        if marker in (0xD8,0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if pos + 2 > len(data): break
        size = int.from_bytes(data[pos:pos+2], "big")
        if size < 2 or pos + size > len(data): break
        if marker in sof:
            if size < 7: break
            return int.from_bytes(data[pos+5:pos+7], "big"), int.from_bytes(data[pos+3:pos+5], "big")
        pos += size
    raise HTTPException(400, "Invalid or unsupported JPEG image")


def _preview_preset(cfg, preset_id):
    if not re.fullmatch(r'[a-z0-9_-]{2,40}', preset_id):
        raise HTTPException(404, 'Unknown room theme')
    for p in cfg.get('branding_presets') or []:
        if isinstance(p, dict) and p.get('id') == preset_id:
            return p
    raise HTTPException(404, 'Unknown room theme')


def _social_image_url(cfg: dict | None = None, preset_id: str = '') -> str:
    cfg = cfg or _cfg_load()
    meta = cfg.get("social_image_asset")
    if not isinstance(meta, dict) or not SAFE_FILE.match(str(meta.get("file") or "")):
        return ""
    if not (BRANDING_DIR / str(meta["file"])).is_file():
        return ""
    version = str(meta.get("version") or meta.get("updated_at") or 0)
    base = f'/branding/preset/{preset_id}/opengraph-image' if preset_id else '/branding/opengraph-image'
    return base + '?' + urlencode({'v': version})


def _save_social_image(data: bytes, original_name: str, preset_id: str = '') -> dict:
    cfg = _cfg_load()
    owner = _preview_preset(cfg, preset_id) if preset_id else cfg
    if not data or len(data) > SOCIAL_IMAGE_MAX_BYTES:
        raise HTTPException(413, "Choose an image up to 5 MB")
    mime = "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg" if data.startswith(b"\xff\xd8") else ""
    if not mime:
        raise HTTPException(415, "Only JPEG and PNG images are supported")
    width, height = _social_image_dimensions(data, mime)
    if (width < SOCIAL_IMAGE_MIN_DIMENSIONS[0] or height < SOCIAL_IMAGE_MIN_DIMENSIONS[1]
            or width * height > SOCIAL_IMAGE_MAX_PIXELS):
        raise HTTPException(400, "Image must be at least 240 x 126 and no larger than 20 megapixels")
    suffix = ".png" if mime == "image/png" else ".jpg"
    name = "opengraph-" + secrets.token_hex(12) + suffix
    destination = BRANDING_DIR / name
    fd, temporary = tempfile.mkstemp(prefix=".opengraph-", dir=BRANDING_DIR)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)
    old_meta = owner.get("social_image_asset")
    meta = {"file": name, "name": str(Path(original_name or name).name)[:120],
            "size": len(data), "mime": mime, "width": width, "height": height,
            "updated_at": int(time.time()), "version": secrets.token_hex(6)}
    owner["social_image_asset"] = meta
    try:
        _cfg_save(cfg)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    if isinstance(old_meta, dict) and SAFE_FILE.match(str(old_meta.get("file") or "")):
        old = BRANDING_DIR / str(old_meta["file"])
        if old != destination: old.unlink(missing_ok=True)
    return meta


def _public_site_origin(request: Request | None = None) -> str:
    configured = [v.strip().rstrip("/") for v in os.environ.get("STUDIO_ALLOWED_ORIGINS", "").split(",") if v.strip()]
    if configured:
        return configured[0]
    if request is not None:
        return request.url.scheme + "://" + request.url.netloc
    return "http://localhost:8000"


def _preview_values(cfg, preset=None):
    preset = preset or {}
    pid = preset.get('id', '')
    themed_image = _social_image_url(preset, pid) if pid else ''
    return {
        'title': str(preset.get('social_title') or preset.get('name') or cfg.get('social_title') or cfg.get('brand_name') or 'Podcast Studio')[:120],
        'description': str(preset.get('social_description') or cfg.get('social_description') or _CFG_DEFAULTS['social_description'])[:300],
        'site': str(preset.get('name') or cfg.get('brand_name') or 'Podcast Studio')[:60],
        'path': '/share/theme/' + pid if pid else '/share',
        'image': themed_image or _social_image_url(cfg),
        'asset': (preset if themed_image else cfg).get('social_image_asset') or {},
    }


def _social_meta(request: Request | None = None, cfg: dict | None = None, preset=None) -> str:
    cfg = cfg or _cfg_load()
    origin = _public_site_origin(request)
    preview = _preview_values(cfg, preset)
    title, description, image = preview['title'], preview['description'], preview['image']
    image_url = origin + image if image else ""
    values = {"og:type":"website", "og:site_name":preview["site"],
              "og:title":title, "og:description":description,
              "og:url":origin + preview["path"], "twitter:card":"summary_large_image",
              "twitter:title":title, "twitter:description":description}
    if image_url:
        values["og:image"] = image_url
        values["twitter:image"] = image_url
        meta = preview["asset"]
        values["og:image:alt"] = title
        if meta.get("width") and meta.get("height"):
            values["og:image:width"] = str(meta["width"])
            values["og:image:height"] = str(meta["height"])
        if meta.get("mime") in ("image/jpeg", "image/png"):
            values["og:image:type"] = meta["mime"]
    return "\n".join(f'<meta property="{key}" content="{html_escape(value, quote=True)}">' if key.startswith("og:")
                      else f'<meta name="{key}" content="{html_escape(value, quote=True)}">'
                      for key, value in values.items())


def _branding_public() -> dict:
    """Was alle Seiten (und das Admin-Panel) ueber das Branding wissen muessen."""
    cfg = _cfg_load()
    logo = _branding_asset("logo")
    fav = _branding_asset("favicon")
    tok = _theme_tokens(cfg)
    return {
        "ok": True,
        "name":  cfg.get("brand_name", "Podcast Studio"),
        "social_title": cfg.get("social_title") or cfg.get("brand_name", "Podcast Studio"),
        "social_description": cfg.get("social_description") or _CFG_DEFAULTS["social_description"],
        "social_image": _social_image_url(cfg),
        "color": tok["brand"],
        # favicon bleibt aus Kompatibilitaet ein einzelnes URL-Feld.
        "favicon": _branding_asset_url("favicon"),
        "logo":    _branding_asset_url("logo"),
        "theme": tok,
        "presets": [
            {**v, "logo": _global_preset_asset_url(k, "logo", cfg)}
            for k, v in _global_presets(cfg).items()
        ],
        "room_presets": _room_presets_public(cfg),
        "room_preset_assignments": cfg.get("room_preset_assignments") or {},
        "room_branding": _cfg_get("room_branding") or {},
        "assets": {
            "logo":       {**logo, "url": _branding_asset_url("logo")} if logo else None,
            "favicon":    {**fav, "url": _branding_asset_url("favicon")} if fav else None,
        },
    }


def _script_json(value) -> str:
    """JSON embedded in HTML must not be able to close its script element."""
    return json_dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _branding_head(room: str | None = None, request: Request | None = None) -> str:
    """Baut den <head>-Block: Theme-Variablen, Titel-Suffix, Favicon, JSON."""
    cfg = _cfg_load()
    tok = _theme_tokens(cfg)
    name    = str(cfg.get("brand_name", "Podcast Studio"))
    favicon = _branding_asset_url("favicon")
    logo    = _branding_asset_url("logo")

    # Ein Raum verweist auf ein vom Admin vorbereitetes Preset. Das Preset
    # wirkt ausschliesslich im Gast-Recorder; Host und Admin behalten bewusst
    # das globale Theme, sehen aber den Preset-Namen als Kontext.
    room_over = {}
    if room:
        preset = _room_preset(room, cfg)
        if preset:
            room_over = preset
            if preset.get("name"):
                name = str(preset["name"])[:60]
            if preset.get("logo"):
                logo = str(preset["logo"])
            p_cfg = {
                "brand_preset": "dark" if preset.get("appearance") == "light" else "default",
                "brand_color": preset.get("brand_color") or cfg.get("brand_color"),
                "brand_bg": preset.get("bg") or ("#f6f7f9" if preset.get("appearance") == "light" else "#0f1115"),
                "brand_text": preset.get("text") or ("#15171b" if preset.get("appearance") == "light" else "#e8eaed"),
                "brand_on_brand": preset.get("on_brand") or "",
            }
            tok = _theme_tokens(p_cfg)

    css = (
        '<style id="brand-vars">:root{'
        f'color-scheme:{tok["color_scheme"]};'
        f'--bg:{tok["bg"]};'
        f'--panel:{tok["panel"]};'
        f'--panel2:{tok["panel2"]};'
        f'--border:{tok["border"]};'
        f'--text:{tok["text"]};'
        f'--muted:{tok["muted"]};'
        f'--muted-2:{tok["muted_2"]};'
        f'--border-strong:{tok["border_strong"]};'
        f'--surface-hover:{tok["surface_hover"]};'
        f'--brand:{tok["brand"]};'
        f'--brand-hover:{tok["brand_hover"]};'
        f'--brand-on:{tok["brand_on"]};'
        '}</style>'
    )

    ico = ""
    if favicon and favicon.startswith(("data:", "/", "http")):
        ico = f'<link rel="icon" href="{html_escape(favicon, quote=True)}">'

    payload = _script_json({
        "ok": True, "name": name, "color": tok["brand"],
        "favicon": favicon, "logo": logo,
        "theme": tok, "room": room or "", "room_branding": room_over,
    })
    js = f"<script>window.__BRANDING__={payload};</script>"
    return css + ico + _social_meta(request, cfg, room_over) + js


def _locale_text(text: str, locale: str, data: dict) -> str:
    """Translate template text before the browser can paint it."""
    if locale == "de" or not text.strip():
        return text
    key = text.strip()
    compact = re.sub(r"\s+", " ", key)
    ui = data.get("ui", {})
    translated = ui.get(key, ui.get(compact))
    if translated is None:
        for source, target in sorted(data.get("patterns", {}).items(),
                                     key=lambda item: len(item[0]), reverse=True):
            ids = re.findall(r"\{(\d+)\}", source)
            parts = re.split(r"(\{\d+\})", source)
            pattern = "".join("(.*?)" if re.fullmatch(r"\{\d+\}", p)
                              else re.escape(p) for p in parts)
            match = re.fullmatch(pattern, compact, re.S)
            if match:
                values = dict(zip(ids, match.groups()))
                translated = re.sub(r"\{(\d+)\}", lambda m: values.get(m[1], m[0]), target)
                break
    if translated is None:
        # Single pass: never translate a replacement for a second time.
        keys = sorted((k for k in ui if len(k.strip()) >= 3 and ui[k] != k),
                      key=len, reverse=True)
        if keys:
            pattern = "|".join((r"(?<!\w)" if k[0].isalnum() or k[0] == "_" else "")
                               + re.escape(k)
                               + (r"(?!\w)" if k[-1].isalnum() or k[-1] == "_" else "")
                               for k in keys)
            translated = re.sub(pattern, lambda m: ui[m[0]], key)
        else:
            translated = key
    return text[:len(text) - len(text.lstrip())] + str(translated) + text[len(text.rstrip()):]


def _localize_html(source: str, locale: str, data: dict) -> str:
    """Localize markup only; never modify scripts, styles or machine values.

    Uses the standard library so first-paint localization needs no extra
    dependency, network request, hidden body, or delayed reveal.
    """
    class PageTranslator(HTMLParser):
        VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
                "link", "meta", "param", "source", "track", "wbr"}
        EXCLUDED = {"script", "style", "textarea", "code", "pre"}

        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.output = []
            self.stack = []
            self.text = []

        def excluded(self):
            return bool(self.stack and self.stack[-1][1])

        def flush(self):
            if not self.text:
                return
            raw = "".join(self.text)
            self.text.clear()
            if self.excluded():
                self.output.append(raw)
            else:
                self.output.append(html_escape(_locale_text(html_unescape(raw), locale, data), quote=False))

        def lookup(self, key):
            value = data
            for part in key.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            return value if isinstance(value, str) else None

        def start(self, tag, attrs, closed=False):
            self.flush()
            values = dict(attrs)
            excluded = (self.excluded() or tag in self.EXCLUDED or
                        values.get("translate") == "no" or "data-i18n-ignore" in values)
            keyed = None if excluded else self.lookup(values.get("data-i18n", ""))
            for attr, value in attrs:
                if value is None:
                    continue
                if tag == "html" and attr == "lang":
                    values[attr] = locale
                elif not excluded and (attr in {"placeholder", "title", "aria-label", "alt"} or
                      (attr == "value" and tag == "input" and values.get("type") in {"submit", "button"})):
                    values[attr] = _locale_text(value, locale, data)
            if tag == "html":
                values["lang"] = locale
            if not excluded:
                for attr in ("placeholder", "title", "aria-label"):
                    key = values.get("data-i18n-" + attr)
                    if key and self.lookup(key) is not None:
                        values[attr] = self.lookup(key)
            # Leave untouched tags byte-for-byte intact, including script attrs.
            if values == dict(attrs):
                self.output.append(self.get_starttag_text())
            else:
                rendered = "".join(" " + k if v is None else
                                   ' ' + k + '="' + html_escape(v, quote=True) + '"'
                                   for k, v in values.items())
                self.output.append("<" + tag + rendered + (" />" if closed else ">"))
            if not closed and tag not in self.VOID:
                self.stack.append((tag, excluded, keyed, len(self.output)))

        def handle_starttag(self, tag, attrs):
            self.start(tag, attrs)

        def handle_startendtag(self, tag, attrs):
            self.start(tag, attrs, True)

        def handle_endtag(self, tag):
            self.flush()
            if self.stack and self.stack[-1][0] == tag:
                _, _, keyed, start = self.stack.pop()
                if keyed is not None:
                    self.output[start:] = [html_escape(keyed, quote=False)]
            self.output.append("</" + tag + ">")

        def handle_data(self, text):
            self.text.append(text)

        def handle_entityref(self, name):
            self.text.append("&" + name + ";")

        def handle_charref(self, name):
            self.text.append("&#" + name + ";")

        def handle_comment(self, text):
            self.flush()
            self.output.append("<!--" + text + "-->")

        def handle_decl(self, text):
            self.flush()
            self.output.append("<!" + text + ">")

    parser = PageTranslator()
    parser.feed(source)
    parser.close()
    parser.flush()
    return "".join(parser.output)


def _render_page(filename: str, status_code: int = 200, room: str | None = None, request: Request | None = None) -> HTMLResponse:
    """Liefert eine HTML-Seite mit serverseitig eingesetztem Branding aus.

    Der Marker <!--BRANDING--> steht in jeder Seite als LETZTES Element im
    <head>. Dadurch gewinnen die injizierten :root-Variablen gegen die
    Default-Werte im Seiten-CSS (gleiche Spezifitaet -> letzte Regel gewinnt)
    und die Farben stimmen bereits beim ersten Paint.
    """
    path = BASE / filename
    try:
        html = path.read_text(encoding="utf-8")
    except OSError:
        raise HTTPException(404, "Seite nicht gefunden")

    global_locale = _global_locale()
    page_locale = _room_locale(room) if room else global_locale
    locale_data = _load_locale(page_locale)
    html = _localize_html(html, page_locale, locale_data)
    block = _branding_head(room, request)
    locale_bootstrap = r"""
<style id="a11y-base">
/* Punkt 6: sichtbare Tastatur-Fokuszustaende auf allen Seiten.
   :focus-visible trifft nur Tastatur-/AT-Navigation, Mausklicks bleiben ruhig.
   Zwei Ringe (Marke + dunkler Aussenring) halten den Kontrast auf hellen
   UND dunklen Flaechen ueber 3:1. */
:where(a,button,input,select,textarea,summary,[tabindex]:not([tabindex="-1"])):focus-visible{
  outline:3px solid var(--brand,#30a46c);
  outline-offset:2px;
  box-shadow:0 0 0 5px rgba(0,0,0,.55);
  border-radius:6px;
}
/* Fokus im Dateiauswahl-Wrapper sichtbar machen: der native Input ist
   optisch versteckt, der Ring gehoert deshalb an das umgebende Label. */
.file-btn:focus-within{outline:3px solid var(--brand,#30a46c);outline-offset:2px}
/* Sprungmarke: nur sichtbar, wenn sie den Fokus hat. */
.skip-link{position:absolute;left:-9999px;top:0;z-index:9999;padding:10px 16px;
  background:var(--brand,#30a46c);color:var(--brand-on,#fff);border-radius:0 0 8px 0;
  font:600 14px/1.2 inherit;text-decoration:none}
.skip-link:focus{left:0}
.visually-hidden{position:absolute;width:1px;height:1px;margin:-1px;padding:0;
  overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap;border:0}
@media (prefers-reduced-motion: reduce){
  *,*::before,*::after{animation-duration:.001ms !important;animation-iteration-count:1 !important;
    transition-duration:.001ms !important;scroll-behavior:auto !important}
}
/* Punkt 6: enge Viewports. Listen und Raster brechen auf eine Spalte um,
   Bedienflaechen bleiben mindestens 44 px hoch. */
@media (max-width: 720px){
  .wrap,.panel{padding-left:12px;padding-right:12px}
  .topbar{flex-wrap:wrap;gap:8px}
  .topbar .row{flex-wrap:wrap}
  .guest-grid,.guests,.rooms-grid,.overview-dashboard{grid-template-columns:1fr !important}
  .mk-row{display:grid !important;grid-template-columns:auto 1fr;gap:6px 10px;align-items:center}
  .mk-shifts{grid-column:1/-1;display:flex;flex-wrap:wrap}
  .mk-note{grid-column:1/-1;width:100%}
  .cfg-row{flex-direction:column;align-items:flex-start !important;gap:8px}
  .link-box{flex-direction:column;align-items:stretch}
  .link-box input,.link-box button{width:100%}
  button,.btn,[role="button"]{min-height:44px}
  table{display:block;overflow-x:auto}
}
</style>
<script id="localization-bootstrap">
window.OpenPodcastI18n = {
  locale: __PAGE_LOCALE__,
  globalLocale: __GLOBAL_LOCALE__,
  data: {}, ui: {}, _uiKeys: [], _uiSubKeys: [], _patterns: [],
  _textSources: new WeakMap(), _attributeSources: new WeakMap(), _loadVersion: 0,
  setData(code, data) {
    this.locale = code;
    this.data = data || {};
    this.ui = this.data.ui || {};
    this._translatedValues = new Set(Object.values(this.ui));
    this._uiKeys = Object.keys(this.ui).sort((a,b) => b.length-a.length);
    this._uiSubKeys = this._uiKeys.filter(k => k.trim().length >= 3 && this.ui[k] !== k);
    const escape = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    this._patterns = Object.entries(this.data.patterns || {}).map(([source, target]) => {
      const ids = [];
      const tokens = source.split(/(\{\d+\})/g);
      const expression = tokens.map(part => {
        const m = /^\{(\d+)\}$/.exec(part);
        if (!m) return escape(part);
        ids.push(m[1]); return '(.*?)';
      }).join('');
      return {re: new RegExp('^' + expression + '$', 's'), ids, target, source,
        weight: source.replace(/\{\d+\}/g, '').length};
    }).sort((a,b) => b.weight-a.weight);
    document.documentElement.lang = code;
  },
  async load(locale) {
    const code = locale || this.locale || 'de';
    if (code === this.locale && Object.keys(this.data).length) {
      this.apply(document);
      return;
    }
    const version = ++this._loadVersion;
    const res = await fetch('/locales/' + encodeURIComponent(code), {cache:'no-store'});
    if (!res.ok) throw new Error('Locale HTTP ' + res.status);
    const data = await res.json();
    if (version !== this._loadVersion) return; // A newer selection always wins.
    this.setData(data.meta?.code || code, data);
    this.apply(document);
    document.dispatchEvent(new CustomEvent('i18n:applied', {detail:{locale:this.locale}}));
  },
  t(key, fallback) {
    return key.split('.').reduce((o,k)=>o && o[k], this.data) ?? fallback ?? key;
  },
  s(text) {
    const raw = String(text == null ? '' : text);
    if (this.locale === 'de') return raw;
    const key = raw.trim();
    if (!key) return raw;
    const compact = key.replace(/\s+/g, ' ');
    const lead = raw.match(/^\s*/)[0], trail = raw.match(/\s*$/)[0];
    const hit = this.ui[key] ?? this.ui[compact];
    if (hit != null) return lead + hit + trail;
    if (this._translatedValues.has(key) || this._translatedValues.has(compact)) return raw;
    for (const p of this._patterns) {
      const match = p.re.exec(compact);
      if (!match) continue;
      const values = {};
      p.ids.forEach((id,i) => { values[id] = match[i+1]; });
      // These captures are application-generated status/error messages, not names.
      const messageSlots = {
        'Gast {0}: {1}, wartet seit {2} Sekunden': ['1'],
        'Fehler: {0}': ['0'],
        'Wechsel fehlgeschlagen: {0}': ['0'],
        'Keine Aufnahmebereitschaft. {0}': ['0']
      };
      for (const id of messageSlots[p.source] || []) {
        if (values[id] !== compact) values[id] = this.s(values[id]);
      }
      // Captures can contain names, room IDs or device labels. Never translate them.
      return lead + p.target.replace(/\{(\d+)\}/g, (all,id) => values[id] ?? all) + trail;
    }
    // Legacy mixed text: match whole words only and never reprocess replacements.
    // In particular, German "Marker" must not match English "Markers".
    const parts = [];
    let out = raw;
    const word = c => !!c && /[\p{L}\p{N}_]/u.test(c);
    for (const source of this._uiSubKeys) {
      let cursor = 0, next = '', at;
      while ((at = out.indexOf(source, cursor)) !== -1) {
        const end = at + source.length;
        if ((word(source[0]) && word(out[at-1])) ||
            (word(source[source.length-1]) && word(out[end]))) {
          next += out.slice(cursor, end); cursor = end; continue;
        }
        next += out.slice(cursor, at) + '\u0000' + (parts.push(this.ui[source])-1) + '\u0000';
        cursor = end;
      }
      out = next + out.slice(cursor);
    }
    return out.replace(/\u0000(\d+)\u0000/g, (_,i) => parts[Number(i)]);
  },
  _excluded(el) {
    return !el || !!el.closest('script,style,textarea,code,pre,[translate="no"],[data-i18n-ignore]');
  },
  _translateNode(n) {
    if (this._excluded(n.parentElement) || !n.nodeValue.trim()) return;
    const prior = this._textSources.get(n);
    const source = prior && n.nodeValue === prior.output ? prior.source : n.nodeValue;
    const output = this.s(source);
    this._textSources.set(n, {source, output});
    if (n.nodeValue !== output) n.nodeValue = output;
  },
  _translateTextNodes(root) {
    if (root.nodeType === 3) { this._translateNode(root); return; }
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) this._translateNode(walker.currentNode);
  },
  _elements(root, selector) {
    const result = root.querySelectorAll ? [...root.querySelectorAll(selector)] : [];
    if (root.matches && root.matches(selector)) result.unshift(root);
    return result;
  },
  _translateAttributes(root) {
    const attrs = ['placeholder','title','aria-label','alt','value'];
    for (const el of this._elements(root, attrs.map(a=>'['+a+']').join(','))) {
      if (this._excluded(el)) continue;
      const cache = this._attributeSources.get(el) || {};
      for (const a of attrs) {
        if (a === 'value' && !(el.tagName === 'INPUT' && ['button','submit'].includes(el.type))) continue;
        const value = el.getAttribute(a);
        if (value == null) continue;
        const source = cache[a] && value === cache[a].output ? cache[a].source : value;
        const output = this.s(source);
        cache[a] = {source, output};
        if (value !== output) el.setAttribute(a, output);
      }
      this._attributeSources.set(el, cache);
    }
  },
  apply(root=document) {
    if (!root) return;
    this._translateTextNodes(root);
    this._translateAttributes(root);
    for (const attr of ['data-i18n','data-i18n-html','data-i18n-placeholder','data-i18n-title','data-i18n-aria-label']) {
      for (const el of this._elements(root, '['+attr+']')) {
        if (this._excluded(el)) continue;
        const value = this.t(el.getAttribute(attr), null);
        if (value === el.getAttribute(attr) || value == null) continue;
        if (attr === 'data-i18n') { if (el.textContent !== value) el.textContent = value; }
        else if (attr === 'data-i18n-html') { if (el.innerHTML !== value) el.innerHTML = value; }
        else {
          const target = attr.slice('data-i18n-'.length);
          if (el.getAttribute(target) !== value) el.setAttribute(target, value);
        }
      }
    }
  },
  install() {
    if (this._installed) return;
    this._installed = true;
    const originalAlert = window.alert.bind(window), originalConfirm = window.confirm.bind(window);
    window.alert = message => originalAlert(this.translateMessage(message));
    window.confirm = message => originalConfirm(this.translateMessage(message));
    const start = () => {
      this._injectSkipLink();
      this.apply(document);
      const pending = new Set();
      const observer = new MutationObserver(records => {
        for (const record of records) {
          if (record.type === 'childList') {
            for (const node of record.addedNodes) pending.add(node);
          } else pending.add(record.target);
        }
        if (!pending.size) return;
        {
          // Stop observing our own writes; only changed subtrees need work.
          observer.disconnect();
          try { for (const node of pending) if (node.isConnected) this.apply(node); }
          finally { pending.clear(); observer.observe(document.body, options); }
        }
      });
      const options = {childList:true, subtree:true, characterData:true, attributes:true,
        attributeFilter:['placeholder','title','aria-label','alt','value']};
      if (document.body) observer.observe(document.body, options);
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, {once:true});
    else start();
  },
  _injectSkipLink() {
    if (document.querySelector('.skip-link')) return;
    const main = document.querySelector('main, .wrap');
    if (!main) return;
    if (!main.id) main.id = 'main-content';
    const a = document.createElement('a');
    a.className = 'skip-link'; a.href = '#' + main.id;
    a.dataset.i18n = 'common.skip_to_content';
    a.textContent = this.t('common.skip_to_content', 'Zum Inhalt springen');
    document.body.insertBefore(a, document.body.firstChild);
    if (!main.hasAttribute('tabindex')) main.setAttribute('tabindex', '-1');
  },
  translateMessage(message) {
    const text = String(message ?? '');
    return this.data.messages?.[text] ?? this.s(text);
  }
};
window.OpenPodcastI18n.setData(__PAGE_LOCALE__, __LOCALE_DATA__);
window.OpenPodcastI18n.install();
// ---------------------------------------------------------------------------
// Branding-Logo des aktiven Presets
// ---------------------------------------------------------------------------
// Jedes Preset besitzt genau ein Logo. Eine automatische Hell-/Dunkel-Variante
// gibt es bewusst nicht mehr; das Logo wird zusammen mit dem Preset gepflegt.
window.OpenPodcastBranding = {
  get data() { return window.__BRANDING__ || {}; },
  logoUrl() {
    return this.data.logo || '';
  },
  brandName() { return this.data.name || 'Podcast Studio'; },
  // Setzt <img> auf das passende Logo; blendet es aus, wenn keins existiert.
  applyLogo(img) {
    if (!img) return false;
    const url = this.logoUrl();
    if (!url) { img.removeAttribute('src'); return false; }
    img.src = url;
    img.alt = this.brandName();
    return true;
  }
};

// ---------------------------------------------------------------------------
// Punkt 6: Dialog-Verhalten fuer alle Seiten an einer Stelle
// ---------------------------------------------------------------------------
// Die Modals (Gastlink, Clipping, Gast-Logs) waren nur per Maus bedienbar:
// kein Escape, kein Fokus im Dialog, und der Tab-Fokus lief hinter dem
// Overlay weiter. Statt das in jeder Seite einzeln zu loesen, beobachten wir
// hier zentral jedes [role="dialog"] und ergaenzen das fehlende Verhalten.
window.OpenPodcastDialogs = {
  _open: null,
  _lastFocus: null,
  FOCUSABLE: 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])',

  isVisible(el) {
    if (el.hidden) return false;
    const cs = getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden';
  },

  focusables(dialog) {
    return [...dialog.querySelectorAll(this.FOCUSABLE)].filter(el => this.isVisible(el));
  },

  onOpen(dialog) {
    if (this._open === dialog) return;
    this._open = dialog;
    this._lastFocus = document.activeElement;
    // Alles ausserhalb des Dialogs fuer Screenreader stummschalten.
    [...document.body.children].forEach(node => {
      if (node !== dialog && !node.contains(dialog) && !node.classList.contains('skip-link')) {
        if (!node.hasAttribute('aria-hidden')) { node.setAttribute('aria-hidden', 'true'); node.dataset.opsInert = '1'; }
      }
    });
    const first = this.focusables(dialog)[0];
    (first || dialog).focus({ preventScroll: true });
    if (!first && !dialog.hasAttribute('tabindex')) dialog.setAttribute('tabindex', '-1');
  },

  onClose() {
    if (!this._open) return;
    document.querySelectorAll('[data-ops-inert]').forEach(node => {
      node.removeAttribute('aria-hidden'); delete node.dataset.opsInert;
    });
    this._open = null;
    // Fokus zurueck auf das Element, das den Dialog geoeffnet hat.
    if (this._lastFocus && document.contains(this._lastFocus)) {
      try { this._lastFocus.focus({ preventScroll: true }); } catch {}
    }
    this._lastFocus = null;
  },

  // Schliessen ohne die Schliess-Logik der Seite zu kennen: wir klicken den
  // vorhandenen Schliessen-Button. So bleibt jede Seite Herr ihres Zustands.
  requestClose(dialog) {
    const btn = dialog.querySelector('[data-dialog-close],[id$="Close"],[id^="close"],#closeModal');
    if (btn) { btn.click(); return; }
    dialog.style.display = 'none';
    dialog.classList.remove('show');
    this.onClose();
  },

  install() {
    document.addEventListener('keydown', (e) => {
      const dialog = this._open;
      if (!dialog) return;
      if (e.key === 'Escape') { e.preventDefault(); this.requestClose(dialog); return; }
      if (e.key !== 'Tab') return;
      const items = this.focusables(dialog);
      if (!items.length) { e.preventDefault(); return; }
      const first = items[0], last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    });

    const scan = () => {
      const dialogs = [...document.querySelectorAll('[role="dialog"]')];
      const open = dialogs.find(d => this.isVisible(d));
      if (open) this.onOpen(open); else this.onClose();
    };
    document.addEventListener('DOMContentLoaded', () => {
      scan();
      new MutationObserver(scan).observe(document.body, {
        attributes: true, attributeFilter: ['style', 'class', 'hidden'], subtree: true, childList: true,
      });
    });
  }
};
window.OpenPodcastDialogs.install();

</script>"""
    locale_bootstrap = locale_bootstrap.replace("__PAGE_LOCALE__", json_dumps(page_locale)).replace("__GLOBAL_LOCALE__", json_dumps(global_locale))
    locale_bootstrap = locale_bootstrap.replace("__LOCALE_DATA__", _script_json(locale_data))
    block += locale_bootstrap
    marker = "<!--BRANDING-->"
    if marker in html:
        # Kein re.sub -> keine Backslash-/Gruppen-Escapes im Ersetzungstext.
        html = html.replace(marker, block, 1)
    else:
        # Fallback: direkt vor </head> einsetzen (nicht nach <head>, sonst
        # ueberschreibt das Seiten-CSS die Branding-Variablen wieder).
        idx = html.lower().find("</head>")
        if idx != -1:
            html = html[:idx] + block + html[idx:]
        else:
            html = block + html

    return HTMLResponse(html, status_code=status_code,
                        headers={"Cache-Control": "no-store"})


@app.get("/locales/{locale}")
def locale_data(locale: str):
    code = _normalise_locale(locale)
    return JSONResponse(_load_locale(code), headers={"Cache-Control": "no-store"})


@app.get("/locales")
def locales():
    return {"ok": True, "locales": _available_locales()}


@app.get("/branding")
def branding():
    """Oeffentliches Branding (Name/Farbe/Logo/Favicon) fuer alle Seiten."""
    return _branding_public()


@app.get("/branding/preset/{preset_id}/logo")
def branding_preset_logo(preset_id: str):
    preset = next((p for p in (_cfg_get("branding_presets") or [])
                   if isinstance(p, dict) and str(p.get("id")) == preset_id), None)
    meta = preset.get("logo_asset") if preset else None
    if not isinstance(meta, dict) or not SAFE_FILE.match(str(meta.get("file") or "")):
        raise HTTPException(404, "Kein Preset-Logo hinterlegt")
    path = BRANDING_DIR / str(meta["file"])
    if not path.is_file():
        raise HTTPException(404, "Preset-Logo fehlt")
    return FileResponse(path, media_type=str(meta.get("mime") or "application/octet-stream"),
                        headers={"Cache-Control": "public, max-age=604800, immutable"})


@app.get("/branding/global-preset/{preset_key}/{kind}")
def branding_global_preset_file(preset_key: str, kind: str):
    if kind not in BRANDING_KINDS or preset_key not in _global_presets():
        raise HTTPException(404, "Preset-Asset nicht gefunden")
    cfg = _cfg_load()
    meta = ((cfg.get("global_preset_assets") or {}).get(preset_key) or {}).get(kind)
    if not isinstance(meta, dict) or not SAFE_FILE.match(str(meta.get("file") or "")):
        raise HTTPException(404, "Preset-Asset nicht gefunden")
    path = BRANDING_DIR / str(meta["file"])
    if not path.is_file():
        raise HTTPException(404, "Preset-Asset fehlt")
    return FileResponse(path, media_type=str(meta.get("mime") or "application/octet-stream"),
                        headers={"Cache-Control": "public, max-age=604800, immutable"})


@app.post("/admin/branding/global-preset/{preset_key}/{kind}")
async def admin_global_preset_asset_upload(preset_key: str, kind: str,
                                           request: Request,
                                           _role=Depends(require_admin)):
    cfg = _cfg_load()
    if preset_key not in _global_presets(cfg) or kind not in BRANDING_KINDS:
        raise HTTPException(404, "Preset-Asset nicht gefunden")
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(400, "Feld 'file' fehlt")
    meta = _branding_store(kind, await upload.read(),
                           getattr(upload, "content_type", "") or "",
                           getattr(upload, "filename", "") or kind,
                           preset_key=preset_key)
    return {"ok": True, "kind": kind,
            "asset": {**meta, "url": _global_preset_asset_url(preset_key, kind)}}


@app.delete("/admin/branding/global-preset/{preset_key}/{kind}")
def admin_global_preset_asset_delete(preset_key: str, kind: str,
                                     _role=Depends(require_admin)):
    cfg = _cfg_load()
    if preset_key not in _global_presets(cfg) or kind not in BRANDING_KINDS:
        raise HTTPException(404, "Preset-Asset nicht gefunden")
    _branding_clear(kind, preset_key=preset_key)
    return {"ok": True, "kind": kind, "asset": None}



@app.post("/admin/branding/opengraph-image")
async def social_preview_image_upload(request: Request, _role=Depends(require_admin)):
    return await _social_upload(request)


@app.post('/admin/branding/preset/{preset_id}/opengraph-image')
async def preset_social_upload(preset_id: str, request: Request, _role=Depends(require_admin)):
    return await _social_upload(request, preset_id)


async def _social_upload(request, preset_id=''):
    ctype=(request.headers.get("content-type") or "").lower()
    if ctype.startswith("multipart/form-data"):
        form=await request.form(); upload=form.get("file")
        if upload is None or not hasattr(upload,"read"): raise HTTPException(400,"Field 'file' is required")
        data=await upload.read(SOCIAL_IMAGE_MAX_BYTES+1)
        filename=getattr(upload,"filename","") or "preview-image"
    else:
        data=await request.body();filename=request.headers.get("x-filename","preview-image")
    meta = _save_social_image(data, filename, preset_id)
    return {'ok': True, 'asset': {**meta, 'url': _social_image_url({'social_image_asset': meta}, preset_id)}}


@app.delete("/admin/branding/opengraph-image")
def social_preview_image_delete(_role=Depends(require_admin)):
    return _clear_social_image()


@app.delete('/admin/branding/preset/{preset_id}/opengraph-image')
def preset_social_delete(preset_id: str, _role=Depends(require_admin)):
    return _clear_social_image(preset_id)


def _clear_social_image(preset_id=''):
    cfg = _cfg_load()
    owner = _preview_preset(cfg, preset_id) if preset_id else cfg
    meta = owner.pop('social_image_asset', None)
    _cfg_save(cfg)
    if isinstance(meta,dict) and SAFE_FILE.match(str(meta.get("file") or "")):
        (BRANDING_DIR/str(meta["file"])).unlink(missing_ok=True)
    return {"ok":True,"asset":None}


@app.head('/share', include_in_schema=False)
@app.get("/share", response_class=HTMLResponse)
def public_share_page(request: Request):
    return _share_response(request)


@app.head('/share/theme/{preset_id}', include_in_schema=False)
@app.get('/share/theme/{preset_id}', response_class=HTMLResponse)
def theme_share_page(preset_id: str, request: Request):
    return _share_response(request, preset_id)


def _share_response(request, preset_id=''):
    cfg = _cfg_load()
    preset = _preview_preset(cfg, preset_id) if preset_id else None
    preview = _preview_values(cfg, preset)
    title, description, name = (html_escape(preview[k]) for k in ('title','description','site'))
    image = preview['image']
    image_html=(f'<img class="preview-image" src="{html_escape(image,quote=True)}" alt="">' if image else '')
    meta=_social_meta(request,cfg,preset)
    palette = dict(cfg)
    if preset:
        palette.update(brand_color=preset.get('brand_color'), brand_bg=preset.get('bg'),
                       brand_text=preset.get('text'), brand_on_brand=preset.get('on_brand'),
                       brand_preset='dark' if preset.get('appearance') == 'light' else 'default')
    colors = _theme_tokens(palette)
    page=f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><meta name="description" content="{description}">{meta}
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:{colors['bg']};color:{colors['text']};font:16px/1.5 system-ui,sans-serif}}main{{width:min(92vw,680px);padding:30px;box-sizing:border-box;border:1px solid {colors['border']};border-radius:18px;background:{colors['panel']}}}.preview-image{{display:block;width:100%;aspect-ratio:1200/630;object-fit:cover;border-radius:10px;margin-bottom:22px}}h1{{font-size:clamp(1.6rem,4vw,2.4rem);line-height:1.15;margin:0 0 12px}}p{{color:{colors['text']}}}a{{display:inline-block;margin-top:12px;padding:12px 20px;border-radius:8px;background:{colors['brand']};color:{colors['brand_on']};text-decoration:none;font-weight:650}}a:focus-visible{{outline:3px solid white;outline-offset:3px}}</style></head>
<body><main>{image_html}<h1>{title}</h1><p>{description}</p><p>{name}</p><a href="/login">Open the studio</a></main></body></html>'''
    return HTMLResponse(page,headers={"Cache-Control":"public, max-age=300","Referrer-Policy":"no-referrer"})


@app.head('/branding/opengraph-image', include_in_schema=False)
@app.get("/branding/opengraph-image")
def social_preview_image():
    return _social_file(_cfg_load())


@app.head('/branding/preset/{preset_id}/opengraph-image', include_in_schema=False)
@app.get('/branding/preset/{preset_id}/opengraph-image')
def preset_social_file(preset_id: str):
    return _social_file(_preview_preset(_cfg_load(), preset_id))


def _social_file(owner):
    meta = owner.get('social_image_asset')
    if not isinstance(meta, dict) or not SAFE_FILE.match(str(meta.get("file") or "")):
        raise HTTPException(404, "No social preview image uploaded")
    path = BRANDING_DIR / str(meta["file"])
    if not path.is_file(): raise HTTPException(404, "Social preview image missing")
    return FileResponse(path, media_type=meta.get("mime") or "image/jpeg",
                        headers={"Cache-Control":"public, max-age=86400"})



@app.get("/branding/{kind}")
def branding_file(kind: str):
    """Liefert ein verwaltetes Branding-Asset aus DATA_DIR/branding/ aus."""
    if kind not in BRANDING_KINDS:
        raise HTTPException(404, "Unbekannter Branding-Typ")
    meta = _branding_asset(kind)
    if not meta:
        raise HTTPException(404, "Kein Asset hinterlegt")
    path = BRANDING_DIR / str(meta["file"])
    return FileResponse(
        path,
        media_type=str(meta.get("mime") or "application/octet-stream"),
        headers={
            # Der Dateiname enthaelt ein Zufallstoken und die URL eine Version:
            # Ein neues Asset bekommt eine neue URL, daher ist langes Caching sicher.
            "Cache-Control": "public, max-age=604800, immutable",
        },
    )


@app.post("/admin/branding/preset/{preset_id}/logo")
async def admin_preset_logo_upload(preset_id: str, request: Request,
                                   _role=Depends(require_admin)):
    cfg = _cfg_load()
    presets = list(cfg.get("branding_presets") or [])
    idx = next((i for i, p in enumerate(presets)
                if isinstance(p, dict) and str(p.get("id")) == preset_id), -1)
    if idx < 0:
        raise HTTPException(404, "Branding-Preset nicht gefunden")
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(400, "Feld 'file' fehlt")
    data = await upload.read()
    mime = (getattr(upload, "content_type", "") or "").split(";")[0].lower()
    ext = BRANDING_MIME.get(mime)
    if not data or not ext or len(data) > BRANDING_MAX_BYTES:
        raise HTTPException(400, "Ungültige Logo-Datei")
    fname = f"preset-{preset_id}-{secrets.token_hex(8)}{ext}"
    (BRANDING_DIR / fname).write_bytes(data)
    meta = {"file": fname, "name": str(getattr(upload, "filename", "") or fname)[:120],
            "size": len(data), "mime": mime, "updated_at": int(time.time())}
    old = presets[idx].get("logo_asset")
    presets[idx] = {**presets[idx], "logo_asset": meta}
    cfg["branding_presets"] = presets
    _cfg_save(cfg)
    if isinstance(old, dict) and SAFE_FILE.match(str(old.get("file") or "")):
        try: (BRANDING_DIR / str(old["file"])).unlink()
        except OSError: pass
    return {"ok": True, "asset": {**meta, "url": _preset_asset_url(preset_id, meta)}}


@app.delete("/admin/branding/preset/{preset_id}/logo")
def admin_preset_logo_delete(preset_id: str, _role=Depends(require_admin)):
    cfg = _cfg_load()
    presets = list(cfg.get("branding_presets") or [])
    idx = next((i for i, p in enumerate(presets)
                if isinstance(p, dict) and str(p.get("id")) == preset_id), -1)
    if idx < 0:
        raise HTTPException(404, "Branding-Preset nicht gefunden")
    old = presets[idx].get("logo_asset")
    presets[idx] = {**presets[idx], "logo_asset": None}
    cfg["branding_presets"] = presets
    _cfg_save(cfg)
    if isinstance(old, dict) and SAFE_FILE.match(str(old.get("file") or "")):
        try: (BRANDING_DIR / str(old["file"])).unlink()
        except OSError: pass
    return {"ok": True}


@app.post("/admin/branding/{kind}")
async def admin_branding_upload(kind: str, request: Request,
                                _role=Depends(require_admin)):
    """Laedt Logo oder Favicon als verwaltete Datei hoch (multipart oder raw)."""
    if kind not in BRANDING_KINDS:
        raise HTTPException(404, "Unbekannter Branding-Typ")
    ctype = (request.headers.get("content-type") or "").lower()
    if ctype.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(400, "Feld 'file' fehlt")
        data = await upload.read()
        mime = getattr(upload, "content_type", "") or ""
        name = getattr(upload, "filename", "") or kind
    else:
        data = await request.body()
        mime = ctype
        name = request.headers.get("x-filename", kind)
    meta = _branding_store(kind, data, mime, name)
    return {"ok": True, "kind": kind, "asset": {**meta, "url": _branding_asset_url(kind)}}


@app.delete("/admin/branding/{kind}")
def admin_branding_delete(kind: str, _role=Depends(require_admin)):
    if kind not in BRANDING_KINDS:
        raise HTTPException(404, "Unbekannter Branding-Typ")
    _branding_clear(kind)
    return {"ok": True, "kind": kind, "asset": None}


@app.post("/admin/branding/theme/preview")
async def admin_branding_preview(request: Request, _role=Depends(require_admin)):
    """Berechnet die Theme-Tokens, ohne etwas zu speichern.

    Das Admin-Panel nutzt das fuer die Live-Vorschau: dieselbe Berechnung wie
    beim Ausliefern, damit die Vorschau nicht von der spaeteren Realitaet
    abweicht (inkl. Kontrastkorrektur der Buttonschrift).
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    cfg = dict(_cfg_load())
    for key in ("brand_preset", "brand_color", "brand_bg", "brand_text", "brand_on_brand"):
        if key in payload:
            cfg[key] = str(payload[key] or "")
    return {"ok": True, "theme": _theme_tokens(cfg)}


@app.post("/admin/branding/theme/reset")
def admin_branding_reset(_role=Depends(require_admin)):
    """Setzt Farben auf das Default-Preset zurueck; Dateien bleiben erhalten."""
    cfg = _cfg_load()
    cfg["brand_preset"]   = DEFAULT_PRESET
    cfg["brand_color"]    = ""
    cfg["brand_bg"]       = ""
    cfg["brand_text"]     = ""
    cfg["brand_on_brand"] = ""
    _cfg_save(cfg)
    return {"ok": True, "theme": _theme_tokens(cfg)}


@app.get("/admin.html")
@app.get("/admin")
def admin(_role=Depends(_page_gate(admin_only=True))):
    return _render_page("admin.html")


@app.get("/host.html")
@app.get("/host")
def host(request: Request, _auth=Depends(_page_gate())):
    # Das Host-Studio bleibt global eingefärbt. Das gewählte Raum-Preset wird
    # dort nur als Label neben dem Raumnamen angezeigt; die Gastseite erhält
    # das eigentliche Raum-Theme über den tokengebundenen Recorder-Render.
    return _render_page("host.html")


# ── Recorder: Token-Pruefung ─────────────────────────────────────────────────

@app.head('/recorder.html', include_in_schema=False)
@app.get("/recorder.html")
def recorder(request: Request, token: str | None = None):
    """
    Ohne Token oder mit ungueltigem/abgelaufenem Token -> token_error.html.
    Mit gueltigem Token -> recorder.html ausliefern.
    Das JS im Recorder holt den Raum dann via /token/resolve.
    """
    if not token:
        return _render_page("token_error.html", status_code=403)
    info = _token_resolve(token)
    if info is None:
        return _render_page("token_error.html", status_code=403)
    return _render_page("recorder.html", room=info.get("room"), request=request)


@app.post("/lobby/{room}")
async def lobby_ping(room: str, request: Request):
    """Recorder meldet Anwesenheit in der Lobby -- vor der Namenseingabe.

    Abgesichert ueber den Gast-Token: nur wer den Einladungslink hat, kann
    im Host-Panel auftauchen.
    """
    check_ident(room)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid lobby payload")
    info = STUDIO.guest(request, room, admission=True)
    client_id = str(payload.get("client_id") or "")[:64]
    if not SAFE.match(client_id):
        raise HTTPException(400, "client_id fehlt oder ist ungueltig")
    if payload.get("leave"):
        _lobby_drop(room, client_id)
    else:
        _lobby_touch(room, client_id, str(payload.get("stage") or "naming"))
    await _broadcast_host_status(room)
    return {"ok": True}


@app.get("/token/resolve")
def token_resolve(token: str | None = None):
    """
    Gibt {ok, room, expires_at} zurueck, wenn der Token gueltig ist.
    Wird vom Recorder-JS beim Start einmalig aufgerufen.
    """
    if not token:
        raise HTTPException(403, "Kein Token angegeben")
    info = _token_resolve(token)
    if info is None:
        raise HTTPException(403, "Token ungueltig oder abgelaufen")
    return {
        "ok":         True,
        "room":       info["room"],
        "expires_at": info["expires_at"],
        "permanent": info["expires_at"] >= 253402300799,
        "label":      info.get("label", ""),
        "locale":     _room_locale(info["room"]),
        "branding":   ((_cfg_get("room_branding") or {}).get(info["room"]) or {}),
    }


# ── Host: Token-Verwaltung ───────────────────────────────────────────────────

def _canonical_invitation(room: str, create: bool = True) -> dict | None:
    """Exactly one reusable, non-expiring room invitation. Guests are never links."""
    with _DB_LOCK, _db_conn() as c:
        row=c.execute("SELECT t.* FROM guest_tokens t JOIN room_invitations i ON i.token_id=t.id WHERE i.room=? AND t.revoked=0 AND t.expires_at>?",(room,time.time())).fetchone()
        if row:return dict(row)
        if not create:return None
        # Explicit host link creation after revocation/deletion rotates only this room link.
        now=time.time()
        while True:
            owner=secrets.token_hex(4);value=secrets.token_urlsafe(32)
            try:
                c.execute("INSERT INTO guest_tokens(id,token,room,label,created_at,expires_at) VALUES(?,?,?,?,?,?)",(owner,value,room,room,now,253402300799))
                break
            except sqlite3.IntegrityError:continue
        c.execute("INSERT OR REPLACE INTO room_invitations VALUES(?,?)",(room,owner))
        c.commit()
        return dict(id=owner,token=value,room=room,label=room,created_at=now,expires_at=253402300799,revoked=0,parent_id=None)


@app.post("/host/token/{room}")
async def host_token_create(room, _auth=Depends(require_auth)):
    check_ident(room)
    if room in set(_cfg_load().get("archived_rooms", [])):
        raise HTTPException(400, "Raum ist archiviert (keine neuen Gastlinks)")
    _room_register(room)
    token=_canonical_invitation(room)
    return dict(ok=True,**{k:token[k] for k in ('id','token','room','label','expires_at')},
                link='/recorder.html?token='+token['token'],existing=True,permanent=True)


@app.get("/host/tokens/{room}")
def host_token_list(room, active_only: int = 0, _auth=Depends(require_auth)):
    """Token eines Raums.
    Feature 11: Das Host-Panel ruft mit active_only=1 auf und sieht so nur
    aktive Token (widerrufene/abgelaufene verschwinden aus der Anzeige).
    Das Admin-Panel ruft ohne Flag auf und sieht die vollstaendige Liste.
    """
    check_ident(room)
    now  = time.time()
    toks = _token_list(room)
    for t in toks:
        t["expired"] = t["expires_at"] < now
        t["active"]  = not t["revoked"] and not t["expired"]
    if active_only:
        toks = [t for t in toks if t["active"]]
    return {"ok": True, "room": room, "tokens": toks}


@app.delete("/host/token/hard/{token_id}")
def host_token_hard_delete(token_id: str, _auth=Depends(require_auth)):
    """Feature 11: Token wirklich aus der DB entfernen, sodass er auch aus der
    Host-Anzeige verschwindet (nicht nur widerrufen)."""
    if not re.match(r"^[0-9a-f]{8}$", token_id):
        raise HTTPException(400, "Ungueltige Token-ID")
    with _DB_LOCK, _db_conn() as conn:
        cur = conn.execute("DELETE FROM guest_tokens WHERE id=?", (token_id,))
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "Token nicht gefunden")
    return {"ok": True, "deleted": token_id}


@app.delete("/host/token/{token_id}")
def host_token_revoke(token_id: str, _auth=Depends(require_auth)):
    """Token widerrufen (permanent, nicht loeschbar)."""
    if not re.match(r"^[0-9a-f]{8}$", token_id):
        raise HTTPException(400, "Ungueltige Token-ID")
    ok = _token_revoke(token_id)
    if not ok:
        raise HTTPException(404, "Token nicht gefunden")
    return {"ok": True, "revoked": token_id}


# ── Admin: Alle Gast-Token raumuebergreifend ─────────────────────────────────

@app.get("/admin/tokens")
def admin_token_list(_role=Depends(require_admin)):
    """Liste ALLER Gast-Token (alle Raeume) mit Status fuer das Admin-Panel.
    Liefert keine vollstaendigen Token-Werte zurueck, sondern nur eine kurze
    Vorschau (erste/letzte Zeichen) -- der vollstaendige Token ist ein Geheimnis
    und wird nur einmalig bei der Erzeugung im Host-Studio gezeigt.
    """
    now = time.time()
    with _DB_LOCK, _db_conn() as conn:
        rows = conn.execute(
            "SELECT id, token, room, label, created_at, expires_at, revoked "
            "FROM guest_tokens WHERE id IN (SELECT token_id FROM room_invitations) ORDER BY created_at DESC"
        ).fetchall()
    out = []
    for r in rows:
        tok = r["token"] or ""
        preview = (tok[:6] + "…" + tok[-4:]) if len(tok) > 12 else "…"
        expired = r["expires_at"] < now
        out.append({
            "id":            r["id"],
            "room":          r["room"],
            "label":         r["label"],
            "token_preview": preview,
            "created_at":    r["created_at"],
            "expires_at":    r["expires_at"],
            "permanent":     r["expires_at"] >= 253402300799,
            "revoked":       bool(r["revoked"]),
            "expired":       expired,
            "active":        (not r["revoked"]) and (not expired),
        })
    return {"ok": True, "tokens": out, "server_time": int(now * 1000)}


@app.delete("/admin/token/hard/{token_id}")
def admin_token_delete(token_id: str, _role=Depends(require_admin)):
    """Token endgueltig aus der Datenbank loeschen (Admin).
    WICHTIG: Diese spezifischere Route muss VOR /admin/token/{token_id}
    deklariert werden, sonst faengt der generische Pfad 'hard' als token_id ab.
    """
    if not re.match(r"^[0-9a-f]{8}$", token_id):
        raise HTTPException(400, "Ungueltige Token-ID")
    with _DB_LOCK, _db_conn() as conn:
        cur = conn.execute("DELETE FROM guest_tokens WHERE id=?", (token_id,))
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "Token nicht gefunden")
    return {"ok": True, "deleted": token_id}


@app.delete("/admin/token/{token_id}")
def admin_token_revoke(token_id: str, _role=Depends(require_admin)):
    """Token widerrufen (Admin). Der Link wird sofort ungueltig, der Eintrag
    bleibt zur Nachvollziehbarkeit erhalten."""
    if not re.match(r"^[0-9a-f]{8}$", token_id):
        raise HTTPException(400, "Ungueltige Token-ID")
    if not _token_revoke(token_id):
        raise HTTPException(404, "Token nicht gefunden")
    return {"ok": True, "revoked": token_id}


# ── Health ───────────────────────────────────────────────────────────────────

@app.head("/health")
@app.get("/health")
def health():
    return {"ok": True}


# ── Gast-API (offen) ─────────────────────────────────────────────────────────







# ── Host-Lock-API (Roadmap 5) ────────────────────────────────────────────────
# Der Lock ist auch ohne WebSocket explizit steuerbar. Das macht Erwerb,
# Erneuerung, Freigabe und Wiederaufnahme testbar und erlaubt einen sauberen
# Release beim Schliessen des Tabs (sendBeacon/keepalive).

def _lock_client_id(payload: dict) -> str:
    cid = str(payload.get("client_id") or "")[:64]
    return cid if re.match(r"^[A-Za-z0-9_-]{8,64}$", cid) else ""


@app.get("/host/lock/{room}")
def host_lock_state(room, role=Depends(require_auth), client_id: str = ""):
    """Aktueller Lock-Zustand eines Raums (ohne ihn zu erwerben)."""
    check_ident(room)
    lock = _lock_get(room)
    cid = _lock_client_id({"client_id": client_id})
    mine = bool(lock and cid and lock["client_id"] == cid)
    return {"ok": True, "room": room, "locked": bool(lock), "mine": mine,
            "mode": "control" if mine else ("readonly" if lock else "free"),
            "lock": _lock_public(lock)}


@app.post("/host/lock/{room}/acquire")
async def host_lock_acquire(room, request: Request, role=Depends(require_auth)):
    """Lock erwerben. Body: { client_id, label?, force? }

    `force` ist nur fuer Admins erlaubt: ein Admin kann eine haengende, aber
    formal noch gueltige Host-Instanz uebernehmen. Hosts bekommen bei einem
    fremden Lock immer `mode: "readonly"`.
    """
    check_ident(room)
    _room_register(room)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    cid = _lock_client_id(payload)
    if not cid:
        raise HTTPException(400, "client_id fehlt oder ist ungueltig")
    label = str(payload.get("label") or "")[:80]
    force = bool(payload.get("force")) and role == "admin"
    res = _lock_acquire(room, cid, role=role, label=label, force=force)
    res.update({"ok": True, "room": room})
    if res["mode"] == "control":
        await _broadcast_host_status(room)
    return res


@app.post("/host/lock/{room}/renew")
async def host_lock_renew(room, request: Request, role=Depends(require_auth)):
    """Lock erneuern. Body: { client_id }"""
    check_ident(room)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    cid = _lock_client_id(payload)
    if not cid:
        raise HTTPException(400, "client_id fehlt oder ist ungueltig")
    res = _lock_renew(room, cid)
    res.update({"ok": True, "room": room})
    return res


@app.post("/host/lock/{room}/release")
async def host_lock_release(room, request: Request, role=Depends(require_auth)):
    """Lock freigeben. Body: { client_id }"""
    check_ident(room)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    cid = _lock_client_id(payload)
    if not cid:
        raise HTTPException(400, "client_id fehlt oder ist ungueltig")
    res = _lock_release(room, cid)
    res.update({"ok": True, "room": room})
    if res.get("released"):
        await _broadcast_host_status(room)
    return res


# ── Host-API (geschuetzt) ─────────────────────────────────────────────────────

@app.get("/host/status/{room}")
def host_status(room, _auth=Depends(require_auth)):
    check_ident(room)
    _room_register(room)   # Raum sofort in der Admin-Uebersicht sichtbar machen
    return JSONResponse(_build_status(room))


@app.get("/host/marker_sessions/{room}")
def host_marker_sessions(room: str, _auth=Depends(require_auth)):
    """Liefert alle Sessions, für die es Marker in der DB gibt (absteigend)."""
    check_ident(room)
    catalog = _recording_catalog(room)
    return {"ok": True, "room": room, "sessions": [s["session"] for s in catalog],
            "recording_sessions": catalog}


@app.post("/host/room/{room}/ensure")
def host_room_ensure(room, _auth=Depends(require_auth)):
    """Registriert einen Raum, sobald der Host das Studio oeffnet -- damit er
    sofort (vor dem ersten Token/der ersten Aufnahme) in /admin/rooms erscheint."""
    check_ident(room)
    _room_register(room)
    return {"ok": True, "room": room}


def _apply_trigger(room: str, action: str, issued_at: int | None = None,
                   force: bool = False) -> dict:
    """Fuehrt start/stop/clear aus -- idempotent und mit Start-Gate.

    Idempotenz: Jeder Trigger wird ueber (action, session, issued_at) im Raum
    vermerkt; eine wiederholte Zustellung desselben Tripels aendert nichts.
    Zusaetzlich zustandsbezogen: ein zweites "start" bei laufender Aufnahme
    erzeugt KEINE neue session_id, ein "stop" ohne Aufnahme bleibt folgenlos.
    """
    now_ms = int(time.time() * 1000)
    issued = int(issued_at or now_ms)

    if action not in ("start", "stop", "clear"):
        return {"ok": False, "blocked": True, "duplicate": False, "reason": "bad_action",
                "detail": "action muss start, stop oder clear sein", "command": None}

    if action == "start" and not force:
        gate = _start_gate(room)
        if not gate["ok"]:
            with _LOCK:
                cmd = dict(_room(room)["command"])
            return {"ok": False, "blocked": True, "duplicate": False,
                    "reason": gate["reason"], "detail": gate["detail"], "command": cmd}

    with _LOCK:
        r = _room(room)
        state = r.get("rec_state", "idle")
        cur_session = r.get("rec_session", "")
        if action in ("start", "clear") and r.get("command", {}).get("action") == "stop":
            stop_at = int(r["command"].get("stop_at") or 0)
            busy = any(g.get("state") in ("starting", "recording", "stopping", "uploading", "finalizing")
                       and now_ms / 1000 - g.get("last_seen", 0) < 120
                       for g in r["guests"].values())
            if now_ms < stop_at + 1000 or busy:
                return {"ok": False, "blocked": True, "duplicate": False,
                        "reason": "still_finishing", "detail": "Aufnahme wird noch abgeschlossen.",
                        "command": dict(r["command"])}

        # Zustandsbezogene Idempotenz.
        if action == "start" and state == "recording":
            return {"ok": True, "duplicate": True, "blocked": False,
                    "reason": "already_recording", "detail": "Aufnahme laeuft bereits.",
                    "command": dict(r["command"])}
        if action == "stop" and state != "recording":
            return {"ok": True, "duplicate": True, "blocked": False,
                    "reason": "not_recording", "detail": "Es laeuft keine Aufnahme.",
                    "command": dict(r["command"])}

        # Trigger-Dedupe ueber (action, session, issued_at).
        dedupe_session = cur_session if action in ("stop", "clear") else ""
        if not _cmd_remember(r, action, dedupe_session, issued):
            return {"ok": True, "duplicate": True, "blocked": False, "reason": "duplicate",
                    "detail": "Befehl bereits verarbeitet.", "command": dict(r["command"])}

        if action == "start":
            sid = _new_session_id()
            r["command"] = {"action": "start",
                            "start_at": now_ms + int(START_LEAD_SECONDS * 1000),
                            "session": sid, "issued_at": now_ms}
            r["rec_started_at"] = now_ms + int(START_LEAD_SECONDS * 1000)
            info = _recording_info(room, sid, start_at=r["rec_started_at"])
            r["command"]["label"] = info["label"]
            r["rec_session"]    = sid
            r["rec_state"]      = "recording"
        elif action == "stop":
            # Same absolute timeline as START, with enough lead for delivery.
            start_at = int(r.get("rec_started_at") or now_ms)
            cancelled = now_ms < start_at
            stop_at = now_ms if cancelled else now_ms + 2000
            r["command"] = {"action": "stop", "start_at": start_at,
                            "stop_at": stop_at, "cancelled": cancelled,
                            "session": cur_session, "issued_at": now_ms}
            _recording_info(room, cur_session, stop_at=stop_at)
            r["rec_state"] = "idle"
            # rec_session bleibt bestehen: Marker und Clip-Events der gerade
            # beendeten Aufnahme brauchen die Session-Bindung weiterhin.
        else:  # clear
            r["command"] = {"action": None, "start_at": None,
                            "session": None, "issued_at": now_ms}
            r["rec_state"] = "idle"
        cmd = dict(r["command"])

    return {"ok": True, "duplicate": False, "blocked": False, "reason": "",
            "detail": "", "command": cmd}


@app.get("/host/start_check/{room}")
def host_start_check(room, _auth=Depends(require_auth)):
    """Vorabpruefung fuer den Host-Startknopf (Gaeste online/bereit, Geraete)."""
    check_ident(room)
    return {"ok": True, "room": room, "gate": _start_gate(room)}


@app.post("/host/trigger/{room}")
async def host_trigger(room, request: Request, _auth=Depends(require_auth)):
    check_ident(room)
    _room_register(room)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = str(payload.get("action") or "")
    try:
        issued_at = int(payload.get("issued_at") or 0) or None
    except (TypeError, ValueError):
        issued_at = None
    force  = bool(payload.get("force"))
    now_ms = int(time.time() * 1000)

    # Roadmap 5: Nur die steuernde Host-Instanz darf Aufnahmen starten/stoppen.
    cid = _lock_client_id(payload)
    if not _lock_holds(room, cid):
        cur = _lock_get(room)
        return JSONResponse(status_code=409, content={
            "ok": False, "reason": "readonly",
            "detail": "Dieser Raum wird bereits von einer anderen Host-Instanz gesteuert.",
            "mode": "readonly", "lock": _lock_public(cur), "server_time": now_ms})

    res = _apply_trigger(room, action, issued_at, force)
    if res.get("reason") == "bad_action":
        raise HTTPException(400, res["detail"])
    if res.get("blocked"):
        return JSONResponse(status_code=409, content={
            "ok": False, "reason": res["reason"], "detail": res["detail"],
            "command": res.get("command"), "server_time": now_ms})
    if not res.get("duplicate"):
        # Echtzeit-Push: Gaeste bekommen den Befehl sofort, Host-Panels den Status.
        await _broadcast_guests(room)
        await _broadcast_host_status(room)
    return {"ok": True, "command": res["command"],
            "duplicate": res.get("duplicate", False),
            "reason": res.get("reason", ""), "server_time": now_ms}


@app.post("/host/settings/{room}")
async def host_settings(room, request: Request, _auth=Depends(require_auth)):
    check_ident(room)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    now_ms = int(time.time() * 1000)
    # Roadmap 5: Settings sind ein Steuerbefehl -> Lock erforderlich.
    if not _lock_holds(room, _lock_client_id(payload)):
        return JSONResponse(status_code=409, content={
            "ok": False, "reason": "readonly",
            "detail": "Nur-Lesen-Modus: eine andere Host-Instanz steuert diesen Raum.",
            "mode": "readonly", "lock": _lock_public(_lock_get(room)),
            "server_time": now_ms})
    with _LOCK:
        r = _room(room)
        if "audio_only" in payload and r.get("rec_state") == "recording":
            raise HTTPException(409, "ux.recording_busy")
        s = r["settings"]
        if "audio_only" in payload:
            s["audio_only"] = bool(payload.get("audio_only"))
        if "debug_level" in payload:
            try:
                lvl = int(payload.get("debug_level") or 0)
            except (TypeError, ValueError):
                lvl = 0
            s["debug_level"] = max(0, min(2, lvl))
        settings = dict(s)
    await _broadcast_guests(room)
    await _broadcast_host_status(room)
    return {"ok": True, "settings": settings, "server_time": now_ms}


# ── Host-API: Marker ─────────────────────────────────────────────────────────

@app.post("/host/marker/{room}")
async def host_marker_create(room, request: Request, _auth=Depends(require_auth)):
    """Setzt einen Marker waehrend (oder nach) der Aufnahme.
    Body: { kind: 'ad'|'cut_in'|'cut_out', note?: str }
    Der Offset (ms seit Aufnahmestart) wird serverseitig berechnet.
    """
    check_ident(room)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    kind = str(payload.get("kind", ""))
    if kind not in MARKER_KINDS:
        raise HTTPException(400, "kind muss 'ad', 'cut_in' oder 'cut_out' sein")
    note = str(payload.get("note", ""))
    now_ms = int(time.time() * 1000)
    with _LOCK:
        r = _room(room)
        started = r.get("rec_started_at") or now_ms
        cur_session = r.get("rec_session", "")
    # Marker sind STRIKT an eine session_id gebunden. Der Client darf die
    # Session explizit mitschicken (z.B. Nachtrag zu einer beendeten Aufnahme);
    # ohne Session wird nichts gespeichert, damit kein Marker allein im
    # Raumzustand haengen bleibt.
    session = str(payload.get("session") or cur_session or "")[:40]
    if not session:
        raise HTTPException(409, "Kein aktiver session_id -- Marker koennen nur "
                                 "innerhalb einer Aufnahme-Session gesetzt werden.")
    if payload.get("session") and session != cur_session:
        if session not in _marker_sessions(room):
            raise HTTPException(400, "Unbekannte session_id fuer diesen Raum.")
    offset_ms = max(0, now_ms - int(started)) if session == cur_session else 0
    try:
        offset_ms = max(0, int(payload.get("offset_ms", offset_ms)))
    except (TypeError, ValueError):
        pass
    m = _marker_create(room, session, kind, offset_ms, note)
    await _broadcast_host_status(room)
    return {"ok": True, "marker": m}


@app.post("/host/marker/{marker_id}/note")
async def host_marker_set_note(marker_id: str, request: Request, _auth=Depends(require_auth)):
    """Setzt/aktualisiert die Notiz eines Markers.
    Body: { note: str }
    """
    if not re.match(r"^[0-9a-f]{8}$", marker_id):
        raise HTTPException(400, "Ungueltige Marker-ID")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    note = str(payload.get("note", ""))[:200]

    room = None
    with _DB_LOCK, _db_conn() as conn:
        row = conn.execute("SELECT room FROM markers WHERE id=?", (marker_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Marker nicht gefunden")
        room = row["room"]
        conn.execute("UPDATE markers SET note=? WHERE id=?", (note, marker_id))
        conn.commit()

    if room:
        await _broadcast_host_status(room)
    return {"ok": True, "id": marker_id, "note": note}


@app.post("/host/marker/{marker_id}/shift")
async def host_marker_shift(marker_id: str, request: Request, _auth=Depends(require_auth)):
    """Verschiebt einen Marker zeitlich um delta_ms (kann negativ sein).
    Body: { delta_ms: int }

    Hinweis: Offset ist ms seit Aufnahmestart; clamp >= 0.
    """
    if not re.match(r"^[0-9a-f]{8}$", marker_id):
        raise HTTPException(400, "Ungueltige Marker-ID")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    try:
        delta = int(payload.get("delta_ms") or 0)
    except (TypeError, ValueError):
        delta = 0
    delta = max(-600000, min(600000, delta))  # +/- 10 Minuten Safety

    room = None
    with _DB_LOCK, _db_conn() as conn:
        row = conn.execute("SELECT room, offset_ms FROM markers WHERE id=?", (marker_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Marker nicht gefunden")
        room = row["room"]
        new_off = max(0, int(row["offset_ms"] or 0) + delta)
        conn.execute("UPDATE markers SET offset_ms=? WHERE id=?", (new_off, marker_id))
        conn.commit()

    if room:
        await _broadcast_host_status(room)
    return {"ok": True, "id": marker_id, "delta_ms": delta, "offset_ms": new_off}


@app.get("/host/markers/{room}")
def host_marker_list(room, session: str | None = None, _auth=Depends(require_auth)):
    """Marker eines Raums (optional auf eine Session gefiltert)."""
    check_ident(room)
    markers = _marker_list(room, session)
    return {"ok": True, "room": room, "markers": markers}


@app.post("/host/apply_markers/{room}")
async def host_apply_markers(room: str, request: Request, _role=Depends(require_admin)):
    """Wendet die Marker einer Session auf alle full.wav dieser Session an.

    Body: { session: str }

    Überschreibt die WAV-Datei in-place (RIFF cue/LIST adtl wird neu geschrieben).
    """
    check_ident(room)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    session = str(payload.get("session") or "")
    if not session or len(session) > 40 or not SAFE.fullmatch(session):
        raise HTTPException(400, "Ungueltige Session")

    markers = _marker_list(room, session)

    room_dir = safe(room)
    if not room_dir.exists() or not room_dir.is_dir():
        raise HTTPException(404, "Raum nicht gefunden")

    updated = []
    for guest_dir in sorted(room_dir.iterdir()):
        if not guest_dir.is_dir():
            continue
        sess_dir = guest_dir / session
        wav_path = sess_dir / "full.wav"
        if wav_path.exists() and wav_path.stat().st_size > 44:
            try:
                applied = await asyncio.to_thread(_wav_add_markers, wav_path, markers)
                if applied:
                    updated.append(str(wav_path.relative_to(UPLOADS)))
            except Exception as e:
                print("[markers] apply failed:", e)

    if not updated:
        raise HTTPException(404, "Keine full.wav für diese Session gefunden")

    # Der Mixdown wird beim naechsten Abruf anhand der WAV-Zeitstempel erneuert.
    # Kein langer FFmpeg-Lauf im Async-Handler und kein blockierter Event-Loop.
    await _broadcast_host_status(room)
    return {"ok": True, "room": room, "session": session, "markers": len(markers), "wavs": updated}


@app.delete("/host/marker/{marker_id}")
async def host_marker_delete(marker_id: str, _auth=Depends(require_auth)):
    if not re.match(r"^[0-9a-f]{8}$", marker_id):
        raise HTTPException(400, "Ungueltige Marker-ID")
    # Raum des Markers ermitteln, damit der Status-Push den richtigen Raum trifft.
    room = None
    try:
        with _DB_LOCK, _db_conn() as conn:
            row = conn.execute("SELECT room FROM markers WHERE id=?", (marker_id,)).fetchone()
            if row:
                room = row["room"]
    except Exception:
        pass
    if not _marker_delete(marker_id):
        raise HTTPException(404, "Marker nicht gefunden")
    if room:
        await _broadcast_host_status(room)
    return {"ok": True, "deleted": marker_id}


# ── Download (geschuetzt, korrekter Dateiname + MIME) ─────────────────────────

@app.get("/download/{room}/{guest}/{session}")
def download_recording(room, guest, session, _role=Depends(require_admin)):
    """Liefert die fertige WAV mit korrektem Content-Type und sprechendem
    Dateinamen aus. Behebt den Bug, bei dem der Browser sonst eine
    JSON-Fehlerseite als '.json' speichert bzw. eine falsche Endung waehlt.
    """
    dest_dir = safe(room, guest, session)
    wav_path = dest_dir / "full.wav"
    if not wav_path.exists():
        raise HTTPException(404, "Aufnahme noch nicht zusammengefuehrt (full.wav fehlt)")
    filename = f"{room}_{guest}_{session}.wav"
    return FileResponse(
        str(wav_path),
        media_type="audio/wav",
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Admin: Globale Konfig ────────────────────────────────────────────────────

@app.get("/admin/config")
def admin_config_get(_auth=Depends(require_admin)):
    """Globale Einstellungen lesen."""
    return {"ok": True, "config": _cfg_load()}


@app.post("/admin/config")
async def admin_config_set(request: Request, _auth=Depends(require_admin)):
    """Globale Einstellungen schreiben.
    Body: { token_days?: int, recording_days?: int }
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    cfg = _cfg_load()
    files_to_delete: list[Path] = []
    if "token_days" in payload:
        cfg["token_days"]     = max(1, min(365, int(payload["token_days"])))
    if "recording_days" in payload:
        cfg["recording_days"] = max(0, min(3650, int(payload["recording_days"])))
    if "chunk_hours" in payload:
        cfg["chunk_hours"]    = max(1, min(8760, int(payload["chunk_hours"])))
    if "log_days" in payload:
        cfg["log_days"]       = max(0, min(3650, int(payload["log_days"])))
    if "require_guest_online" in payload:
        cfg["require_guest_online"] = bool(payload["require_guest_online"])
    if "require_guest_ready" in payload:
        cfg["require_guest_ready"]  = bool(payload["require_guest_ready"])
    if "clip_threshold_dbfs" in payload:
        try:
            cfg["clip_threshold_dbfs"] = max(-12.0, min(0.0, float(payload["clip_threshold_dbfs"])))
        except (TypeError, ValueError):
            pass
    if "clip_min_samples" in payload:
        try:
            cfg["clip_min_samples"] = max(1, min(100, int(payload["clip_min_samples"])))
        except (TypeError, ValueError):
            pass
    if "locale" in payload:
        # _normalise_locale faellt auf DEFAULT_LOCALE zurueck, wenn keine
        # passende Datei in locale/ existiert -- ungueltige Codes koennen die
        # Oberflaeche also nicht unbrauchbar machen.
        cfg["locale"] = _normalise_locale(payload["locale"])
    if "room_locales" in payload and isinstance(payload["room_locales"], dict):
        cfg["room_locales"] = {
            str(room)[:64]: _normalise_locale(code)
            for room, code in payload["room_locales"].items()
            if SAFE.match(str(room))
        }
    if "brand_name" in payload:
        cfg["brand_name"]     = str(payload["brand_name"] or "Podcast Studio")[:60]
    if "social_title" in payload:
        cfg["social_title"] = str(payload["social_title"] or "").strip()[:120]
    if "social_description" in payload:
        text = str(payload["social_description"] or "").strip()
        if len(text) > 300:
            raise HTTPException(422, "Social description must be 300 characters or fewer")
        cfg["social_description"] = text or _CFG_DEFAULTS["social_description"]
    if "brand_color" in payload:
        c = str(payload["brand_color"] or "").strip()
        if not c or re.match(r"^#[0-9a-fA-F]{6}$", c):
            cfg["brand_color"] = c
    if "brand_preset" in payload:
        key = str(payload["brand_preset"] or "").strip().lower()
        if key in _global_presets(cfg):
            cfg["brand_preset"] = key
            # Ein Presetwechsel bedeutet bewusst: exakt dieses Preset nutzen.
            if payload.get("reset_brand_overrides", True):
                cfg["brand_color"] = ""
                cfg["brand_bg"] = ""
                cfg["brand_text"] = ""
                cfg["brand_on_brand"] = ""
    if "global_presets" in payload and isinstance(payload["global_presets"], list):
        presets = []
        seen = set()
        for raw in payload["global_presets"][:50]:
            if not isinstance(raw, dict):
                continue
            key = str(raw.get("key") or "").strip().lower()
            if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", key)
                    or key in seen or key in BRAND_PRESETS):
                continue
            label = str(raw.get("label") or "").strip()[:60]
            if not label:
                continue
            def global_col(name, fallback):
                val = str(raw.get(name) or "").strip()
                return val if _hex_parse(val) else fallback
            presets.append({
                "key": key, "label": label,
                "version": max(1, int(raw.get("version") or 1)),
                "appearance": "light" if raw.get("appearance") == "light" else "dark",
                "brand": global_col("brand", "#30a46c"),
                "bg": global_col("bg", "#0f1115"),
                "text": global_col("text", "#e8eaed"),
                "on_brand": global_col("on_brand", "#ffffff"),
            })
            seen.add(key)
        old_custom_keys = {str(p.get("key")) for p in cfg.get("global_presets") or []
                           if isinstance(p, dict)}
        new_custom_keys = {p["key"] for p in presets}
        removed_keys = old_custom_keys - new_custom_keys
        per_preset_assets = dict(cfg.get("global_preset_assets") or {})
        for removed_key in removed_keys:
            for meta in (per_preset_assets.pop(removed_key, {}) or {}).values():
                if isinstance(meta, dict) and SAFE_FILE.match(str(meta.get("file") or "")):
                    files_to_delete.append(BRANDING_DIR / str(meta["file"]))
        cfg["global_preset_assets"] = per_preset_assets
        cfg["global_presets"] = presets
        if cfg.get("brand_preset") not in _global_presets(cfg):
            cfg["brand_preset"] = DEFAULT_PRESET
            cfg["brand_color"] = ""
            cfg["brand_bg"] = ""
            cfg["brand_text"] = ""
            cfg["brand_on_brand"] = ""
    # Leerer String setzt einen Override bewusst zurueck auf den Preset-Wert.
    for key in ("brand_bg", "brand_text", "brand_on_brand"):
        if key in payload:
            val = str(payload[key] or "").strip()
            if not val:
                cfg[key] = ""
            elif re.match(r"^#[0-9a-fA-F]{6}$", val):
                cfg[key] = val
    if "branding_presets" in payload and isinstance(payload["branding_presets"], list):
        old_room_presets = [p for p in cfg.get("branding_presets") or []
                            if isinstance(p, dict)]
        presets = []
        seen = set()
        for raw in payload["branding_presets"][:50]:
            if not isinstance(raw, dict):
                continue
            pid = str(raw.get("id") or "").strip().lower()
            if not re.match(r"^[a-z0-9_-]{2,40}$", pid) or pid in seen:
                continue
            name = str(raw.get("name") or "").strip()[:60]
            if not name:
                continue
            old = next((p for p in cfg.get("branding_presets") or []
                        if isinstance(p, dict) and str(p.get("id")) == pid), {})
            def col(key, fallback):
                val = str(raw.get(key) or "").strip()
                return val if _hex_parse(val) else fallback
            presets.append({
                "id": pid, "name": name,
                "appearance": "light" if raw.get("appearance") == "light" else "dark",
                "brand_color": col("brand_color", "#30a46c"),
                "bg": col("bg", "#0f1115"),
                "text": col("text", "#e8eaed"),
                "on_brand": col("on_brand", ""),
                "logo_asset": old.get("logo_asset"),
                "social_title": str(raw.get('social_title', old.get('social_title')) or '').strip()[:120],
                "social_description": str(raw.get('social_description', old.get('social_description')) or '').strip()[:300],
                "social_image_asset": old.get('social_image_asset'),  # server-owned metadata only
            })
            seen.add(pid)
        valid = {p["id"] for p in presets}
        for old_preset in old_room_presets:
            if str(old_preset.get("id")) in valid:
                continue
            for asset in ('logo_asset','social_image_asset'):
                meta = old_preset.get(asset)
                if isinstance(meta, dict) and SAFE_FILE.fullmatch(str(meta.get('file') or '')):
                    files_to_delete.append(BRANDING_DIR / str(meta['file']))
        cfg["branding_presets"] = presets
        cfg["room_preset_assignments"] = {
            r: p for r, p in (cfg.get("room_preset_assignments") or {}).items()
            if p in valid
        }
    if "brand_favicon" in payload:
        cfg["brand_favicon"]  = str(payload["brand_favicon"] or "")[:200000]
    _cfg_save(cfg)
    for path in files_to_delete:
        try:
            path.unlink()
        except OSError:
            pass
    return {"ok": True, "config": cfg, "theme": _theme_tokens(cfg)}


# ── Admin: Passwort-Reset (Feature 2 + 13) ───────────────────────────────────

# Named-user password administration is installed by auth_routes below.


# ── Admin: Einzelne Aufnahme loeschen (Feature 3) ────────────────────────────



# ── Rollengetrennte Audio-Ausgabe ───────────────────────────────────────────

@app.get("/host/mixdown/{room}/{session}")
def host_mixdown(room, session, _auth=Depends(require_auth)):
    """Einzige Audio-Ausgabe fuer Hosts: gemeinsamer MP3-Mixdown der Session."""
    path = _ensure_session_mixdown(room, session)
    if path is None or not path.exists():
        raise HTTPException(404, "MP3-Mixdown noch nicht verfügbar")
    return FileResponse(str(path), media_type="audio/mpeg",
                        headers={"Content-Disposition": "inline",
                                 "Cache-Control": "no-store"})


@app.get("/admin/preview/{room}/{guest}/{session}")
def admin_preview_recording(room, guest, session, _role=Depends(require_admin)):
    """Admin-Vorschau einer einzelnen WAV-Spur."""
    dest_dir = safe(room, guest, session)
    wav_path = dest_dir / "full.wav"
    if not wav_path.exists():
        raise HTTPException(404, "full.wav noch nicht vorhanden")
    return FileResponse(str(wav_path), media_type="audio/wav",
                        headers={"Content-Disposition": "inline"})




# ── ZIP-Export aller Spuren eines Raums (Feature 4) ──────────────────────────

@app.get("/export/{room}")
def export_room_zip(room, _role=Depends(require_admin)):
    """Packt alle full.wav eines Raums in ein ZIP und streamt es."""
    check_ident(room)
    room_dir = safe(room)
    if not room_dir.exists() or not room_dir.is_dir():
        raise HTTPException(404, "Raum nicht gefunden")

    wavs = []
    for guest_dir in sorted(room_dir.iterdir()):
        if not guest_dir.is_dir():
            continue
        for sess_dir in sorted(guest_dir.iterdir()):
            if not sess_dir.is_dir():
                continue
            wav = sess_dir / "full.wav"
            if wav.exists():
                arc = f"{room}/{guest_dir.name}_{sess_dir.name}.wav"
                wavs.append((wav, arc))
    if not wavs:
        raise HTTPException(404, "Keine fertigen Aufnahmen (full.wav) in diesem Raum")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for wav, arc in wavs:
            zf.write(str(wav), arc)
    buf.seek(0)
    fname = f"{room}_tracks.zip"
    return StreamingResponse(
        buf, media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# ── Roadmap 6: Health & Diagnostics + manueller WAV-Rebuild ──────────────────

def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def _upload_backlog() -> dict:
    """Findet Sessions mit Chunks, aber ohne fertige full.wav.

    Das ist der eigentliche Rueckstand: Material liegt auf der Platte, ist aber
    noch nicht zusammengefuehrt. Genau diese Sessions sind Kandidaten fuer den
    manuellen WAV-Rebuild.
    """
    pending: list[dict] = []
    total_chunks = 0
    total_bytes = 0
    if UPLOADS.exists():
        for room_dir in sorted(UPLOADS.iterdir()):
            if not room_dir.is_dir():
                continue
            for guest_dir in sorted(room_dir.iterdir()):
                if not guest_dir.is_dir():
                    continue
                for sess_dir in sorted(guest_dir.iterdir()):
                    if not sess_dir.is_dir():
                        continue
                    chunks = sorted(p for ext in ("pcm","webm","mp4","ogg") for p in sess_dir.glob("chunk-*."+ext))
                    if not chunks:
                        continue
                    wav = sess_dir / "full.wav"
                    if wav.exists() and wav.stat().st_size > 44:
                        continue
                    size = 0
                    newest = 0.0
                    for c in chunks:
                        try:
                            st = c.stat()
                            size += st.st_size
                            newest = max(newest, st.st_mtime)
                        except OSError:
                            continue
                    total_chunks += len(chunks)
                    total_bytes += size
                    pending.append({
                        "room": room_dir.name,
                        "guest": guest_dir.name,
                        "session": sess_dir.name,
                        "chunks": len(chunks),
                        "size_mb": round(size / 1024 / 1024, 2),
                        "kind": "pcm" if chunks[0].suffix == ".pcm" else "webm",
                        "last_chunk_ts": round(newest, 1),
                        "age_minutes": round(max(0.0, time.time() - newest) / 60, 1),
                    })
    pending.sort(key=lambda x: x["last_chunk_ts"], reverse=True)
    return {"sessions": pending, "count": len(pending),
            "chunks": total_chunks, "size_mb": round(total_bytes / 1024 / 1024, 2)}


def _ws_connection_stats() -> dict:
    """Zaehlt offene WebSockets pro Rolle und Raum."""
    with _WS_LOCK:
        hosts = {room: len(s) for room, s in _WS_HOSTS.items() if s}
        guests = {room: len(s) for room, s in _WS_GUESTS.items() if s}
    return {
        "host_sockets": sum(hosts.values()),
        "guest_sockets": sum(guests.values()),
        "rooms_with_hosts": len(hosts),
        "rooms_with_guests": len(guests),
        "per_room_hosts": hosts,
        "per_room_guests": guests,
    }


def _active_rooms_diag() -> list[dict]:
    """Raeume mit aktueller Aktivitaet: Host verbunden, Gaeste online, Aufnahme."""
    now_s = time.time()
    ws = _ws_connection_stats()
    rows = []
    with _LOCK:
        names = list(ROOMS.keys())
    for name in names:
        status = _build_status(name)
        guests = status.get("guests", [])
        online = [g for g in guests if g.get("connection") == "online"]
        cmd = status.get("command") or {}
        now_ms = int(now_s * 1000)
        start_at = cmd.get("start_at")
        recording = bool(cmd.get("action") == "start" and start_at
                         and now_ms >= int(start_at))
        host_sockets = ws["per_room_hosts"].get(name, 0)
        if not (host_sockets or online or recording):
            continue
        lock = _lock_get(name)
        # Summe des noch nicht hochgeladenen Materials, wie die Gaeste es melden.
        queue = sum(int(g.get("queue") or 0) for g in guests)
        rows.append({
            "room": name,
            "host_sockets": host_sockets,
            "guest_sockets": ws["per_room_guests"].get(name, 0),
            "guests_online": len(online),
            "guests_known": len(guests),
            "recording": recording,
            "session": status.get("session", ""),
            "pending_chunks": queue,
            "locked": bool(lock),
            "lock_role": (lock or {}).get("role", ""),
            "lock_connected": bool((lock or {}).get("connected")),
        })
    rows.sort(key=lambda x: (not x["recording"], x["room"].lower()))
    return rows


def _ping_stats() -> dict:
    """Latenz-/Frische-Kennzahlen aus den Gast-Heartbeats.

    Wir messen keinen eigenen RTT, sondern wie alt der letzte Heartbeat je Gast
    ist. Das beantwortet die operative Frage: reagieren die Clients noch?
    """
    now_s = time.time()
    ages: list[float] = []
    stale = 0
    with _LOCK:
        for r in ROOMS.values():
            for info in r.get("guests", {}).values():
                last = info.get("last_seen") or 0
                if not last:
                    continue
                age = now_s - last
                ages.append(age)
                if age > GUEST_STALE_AFTER:
                    stale += 1
    if not ages:
        return {"guests_measured": 0, "avg_age_s": 0.0, "max_age_s": 0.0,
                "stale_guests": 0, "stale_after_s": GUEST_STALE_AFTER}
    return {
        "guests_measured": len(ages),
        "avg_age_s": round(sum(ages) / len(ages), 1),
        "max_age_s": round(max(ages), 1),
        "stale_guests": stale,
        "stale_after_s": GUEST_STALE_AFTER,
    }


def _live_sample(data, guest, now):
    # A separate, volatile sample for this authenticated socket only. Never put
    # counters, secrets, device inventory or the clock in the room database.
    def number(key, maximum):
        value = data.get(key)
        if type(value) not in (int, float) or not 0 <= value <= maximum:
            return None
        return value

    return {'name': str(data.get('display_name') or guest)[:80], 'seen': now,
            'state': str(data.get('state') or '')[:20],
            'kbps': number('upload_kbps_15s', 1e10), 'queue': number('queue', 1e9),
            'peak': number('peak', 1), 'retries': number('upload_retries', 1e9)}


def _live_rooms_snapshot():
    now = time.monotonic()
    with _WS_LOCK:
        hosts = {room: len(group) for room, group in _WS_HOSTS.items() if group}
        guests = {room: [dict(ws.state.live_sample) for ws in group]
                  for room, group in _WS_GUESTS.items() if group}
    with _LOCK:
        recording = {room for room, r in ROOMS.items() if r.get('rec_state') == 'recording'}
    rows = []
    for room in sorted(set(hosts) | set(guests) | recording, key=str.casefold):
        members = guests.get(room, [])
        for g in members:
            seen = g.pop('seen', None)
            age = None if seen is None else max(0, now - seen)
            g['age_s'] = round(age, 1) if age is not None else None
            g['stale'] = age is not None and age > GUEST_STALE_AFTER
            if age is None or g['stale']:
                for field in ('kbps', 'peak', 'queue', 'state', 'retries'):
                    g[field] = None
        rows.append({'room': room, 'hosts': hosts.get(room, 0), 'recording': room in recording,
                     'guests': sorted(members, key=lambda g: g['name'].casefold())})
    return {'rooms': rows, 'time_ms': int(time.time() * 1000)}


def _live_admin(request: Request):
    try:
        return require_admin(request.cookies.get(COOKIE_NAME))
    except HTTPException as exc:
        if exc.status_code == 303:
            raise HTTPException(401, 'Login required') from None
        raise


@app.get('/admin/live-rooms')
def admin_live_rooms(_role=Depends(_live_admin)):
    return _live_rooms_snapshot()


@app.get("/admin/diagnostics")
def admin_diagnostics(_role=Depends(require_admin), errors: int = 30):
    """Zustandsbericht fuer die Health-&-Diagnostics-Ansicht im Admin-Panel."""
    now_s = time.time()
    uptime = now_s - SERVER_START_TS
    counters = _diag_snapshot()
    backlog = _upload_backlog()
    ws = _ws_connection_stats()
    ping = _ping_stats()
    active = _active_rooms_diag()

    # Ableitung eines Gesamtzustands. "warn" statt "ok", sobald etwas
    # Aufmerksamkeit braucht -- der Admin soll nicht Zahlen vergleichen muessen.
    recent_errors = _errors_recent(limit=max(1, min(int(errors or 30), 100)))
    problems = []
    if backlog["count"]:
        problems.append(f"{backlog['count']} Session(s) ohne fertige WAV")
    if ping["stale_guests"]:
        problems.append(f"{ping['stale_guests']} Gast/Gaeste ohne aktuellen Heartbeat")
    if counters["upload_errors"]:
        problems.append(f"{counters['upload_errors']} Upload-Fehler")
    if counters["room_list_denied"]:
        problems.append(f"{counters['room_list_denied']} abgelehnte Raumlisten-Zugriffe")
    fresh_errors = [e for e in recent_errors if now_s - e["ts"] < 900]
    if fresh_errors:
        problems.append(f"{len(fresh_errors)} Fehler in den letzten 15 Minuten")
    state = "ok" if not problems else "warn"

    data_bytes = _dir_size_bytes(UPLOADS)
    try:
        du = shutil.disk_usage(str(DATA_DIR))
        disk = {"total_gb": round(du.total / 1024 ** 3, 1),
                "used_gb": round(du.used / 1024 ** 3, 1),
                "free_gb": round(du.free / 1024 ** 3, 1),
                "free_pct": round(du.free / du.total * 100, 1) if du.total else 0.0}
    except Exception as e:
        disk = {"error": str(e)}

    return {
        "ok": True,
        "state": state,
        "problems": problems,
        "server_time": int(now_s * 1000),
        "uptime": {"seconds": round(uptime, 1), "human": _fmt_uptime(uptime),
                   "started_at": round(SERVER_START_TS, 1)},
        "websocket": {
            "backend": "uvicorn/websockets (FastAPI WebSocket)",
            "transport": "ws/wss (kein HTTP-Poll-Fallback)",
            **ws,
        },
        "active_rooms": active,
        "active_rooms_count": len(active),
        "registered_rooms": len(_room_registry_list()),
        "ping": ping,
        "upload_backlog": backlog,
        "counters": counters,
        "room_list": {
            "last": dict(_ROOM_LIST_LAST),
            "ok": counters["room_list_ok"],
            "denied": counters["room_list_denied"],
            "unauthenticated": counters["room_list_unauthenticated"],
            "errors": counters["room_list_error"],
        },
        "storage": {
            "data_dir": str(DATA_DIR),
            "uploads_mb": round(data_bytes / 1024 / 1024, 1),
            "disk": disk,
        },
        "locks": {
            "held": len(_HOST_LOCKS),
            "ttl_s": HOST_LOCK_TTL,
            "grace_s": HOST_LOCK_GRACE,
        },
        "recent_errors": recent_errors,
    }


@app.get("/admin/diagnostics/logs")
def admin_diagnostics_logs(_role=Depends(require_admin),
                           since: float = 0.0, limit: int = 300):
    """Client-Logs aller Raeume, jung zuerst -- fuer die Diagnose-Ansicht.

    Die raumbezogene Ansicht (/admin/room/{room}/logs) bleibt unveraendert;
    hier geht es um den instanzweiten Blick.
    """
    limit = max(1, min(int(limit or 300), 2000))
    rows: list[dict] = []
    try:
        with _DB_LOCK, _db_conn() as conn:
            cur = conn.execute(
                "SELECT room, guest, session, ts, level, msg FROM guest_logs "
                "WHERE ts > ? ORDER BY ts DESC LIMIT ?", (since, limit))
            rows = [dict(r) for r in cur.fetchall()]
    except Exception as e:
        _error_record("diagnostics", "Client-Logs konnten nicht gelesen werden",
                      detail=str(e))
        raise HTTPException(500, "Client-Logs konnten nicht gelesen werden")
    counts = {"info": 0, "ok": 0, "warn": 0, "err": 0}
    for r in rows:
        lvl = str(r.get("level") or "info")
        counts[lvl] = counts.get(lvl, 0) + 1
    return {"ok": True, "lines": rows, "count": len(rows), "levels": counts,
            "newest_ts": rows[0]["ts"] if rows else since}




# ── Raum-Management: Liste / Archivieren / Loeschen (Feature 6) ───────────────

def _rooms_overview(include_archived: bool = True) -> list[dict]:
    """Raumuebersicht mit Statistik, Archiv-Flag, Live-Status und Lock-Zustand.

    Gemeinsame Basis fuer die Host-Route (/rooms) und die Admin-Route
    (/admin/rooms). Die Daten sind identisch; nur die Verwaltungsaktionen
    (archivieren, loeschen, Downloads) bleiben Admin-only.
    """
    cfg = _cfg_load()
    archived = set(cfg.get("archived_rooms", []))
    rooms = {}
    # Raeume aus uploads
    if UPLOADS.exists():
        for room_dir in UPLOADS.iterdir():
            if not room_dir.is_dir():
                continue
            sess = 0
            size = 0.0
            for gd in room_dir.iterdir():
                if not gd.is_dir():
                    continue
                for sd in gd.iterdir():
                    if not sd.is_dir():
                        continue
                    sess += 1
                    full = sd / "full.wav"
                    if full.exists():
                        size += full.stat().st_size
            rooms[room_dir.name] = {"room": room_dir.name, "sessions": sess,
                                    "size_mb": round(size / 1024 / 1024, 1)}
    # Raeume aus aktiven Tokens (auch ohne Aufnahmen)
    with _DB_LOCK, _db_conn() as conn:
        for r in conn.execute("SELECT DISTINCT room FROM guest_tokens").fetchall():
            rooms.setdefault(r["room"], {"room": r["room"], "sessions": 0, "size_mb": 0.0})
    # Raeume aus der Registry (sofort sichtbar nach dem Erstellen, auch ohne
    # Tokens oder Aufnahmen).
    for name in _room_registry_list():
        rooms.setdefault(name, {"room": name, "sessions": 0, "size_mb": 0.0})
    out = []
    for name, info in rooms.items():
        info["archived"] = name in archived
        # "online" bedeutet: ein Host ist im Raum.
        # Gäste alleine sollen den Raum NICHT als live markieren.
        host_online = bool(ROOMS.get(name, {}).get("host_online"))
        info["online"] = host_online

        # Recording-Status: nur wenn Host online ist.
        # command.action == 'start' + start_at erreicht => recording.
        try:
            r = ROOMS.get(name, {})
            cmd = (r.get("command") or {})
            now_ms = int(time.time() * 1000)
            start_at = cmd.get("start_at")
            action = cmd.get("action")
            info["recording"] = bool(host_online and action == "start" and start_at and now_ms >= int(start_at))
            info["countdown"] = bool(host_online and action == "start" and start_at and now_ms < int(start_at))
        except Exception:
            info["recording"] = False
            info["countdown"] = False
        # Roadmap 5: Lock-Zustand fuer die Uebersicht.
        lock = _lock_get(name)
        info["locked"] = bool(lock)
        info["lock"] = _lock_public(lock) if lock else None
        info["lock_role"] = (lock or {}).get("role", "")
        info["lock_label"] = (lock or {}).get("label", "")
        # Ein Lock ohne offene Verbindung laeuft in der Kulanzzeit aus.
        info["lock_reconnecting"] = bool(lock and not lock.get("connected"))
        out.append(info)
    out.sort(key=lambda x: x["room"].lower())
    if not include_archived:
        out = [r for r in out if not r.get("archived")]
    return out


@app.get("/rooms/{room}/branding")
def room_branding_context(room: str, _role=Depends(require_auth)):
    check_ident(room)
    return {"ok": True, "room": room, "preset": _room_preset(room)}


@app.post("/rooms")
async def rooms_create(request: Request, _role=Depends(require_auth)):
    """Legt einen Raum an und weist das vom Host gewaehlte Gast-Preset zu."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    room = str(payload.get("room") or "").strip()
    check_ident(room)
    preset_id = str(payload.get("preset_id") or "").strip()
    # Serialize duplicate checking and registration with deletion/call changes.
    with STUDIO.lock:
        if _room_exists(room):raise HTTPException(409,'ux.room_exists')
        cfg = _cfg_load()
        valid = {str(p.get("id")) for p in cfg.get("branding_presets") or [] if isinstance(p, dict)}
        if preset_id and preset_id not in valid:raise HTTPException(400, "Unbekanntes Branding-Preset")
        assignments = dict(cfg.get("room_preset_assignments") or {})
        if preset_id:assignments[room] = preset_id
        else:assignments.pop(room, None)
        cfg["room_preset_assignments"] = assignments
        _cfg_save(cfg)
        _room_register(room)
    return {"ok": True, "room": room, "preset_id": preset_id,
            "branding": _room_preset(room, cfg)}


@app.get("/rooms")
def rooms_list(role=Depends(require_auth)):
    """Raumuebersicht fuer authentifizierte Hosts UND Admins.

    Hosts brauchen die Liste, um bestehende Raeume zu finden und zu oeffnen,
    ohne den Raumnamen manuell zu tippen. Archivierte Raeume liefern wir nur
    an Admins aus; fuer Hosts ist die Liste reine Navigation.
    """
    is_admin = (role == "admin")
    try:
        rooms = _rooms_overview(include_archived=is_admin)
    except Exception as e:
        _diag_bump("room_list_error")
        _error_record("room-list", "Raumliste konnte nicht erstellt werden", detail=str(e))
        raise HTTPException(500, "Raumliste konnte nicht erstellt werden")
    _diag_bump("room_list_ok")
    _ROOM_LIST_LAST.update({"ts": time.time(), "role": role, "status": 200,
                            "count": len(rooms), "route": "/rooms"})
    return {"ok": True, "role": role, "is_admin": is_admin, "rooms": rooms}


@app.get("/admin/rooms")
def admin_rooms(_role=Depends(require_admin)):
    """Alle Raeume mit Statistik + Archiv-Flag (Admin-Sicht)."""
    try:
        rooms = _rooms_overview(include_archived=True)
    except Exception as e:
        _diag_bump("room_list_error")
        _error_record("room-list", "Raumliste konnte nicht erstellt werden", detail=str(e))
        raise HTTPException(500, "Raumliste konnte nicht erstellt werden")
    _diag_bump("room_list_ok")
    _ROOM_LIST_LAST.update({"ts": time.time(), "role": "admin", "status": 200,
                            "count": len(rooms), "route": "/admin/rooms"})
    return {"ok": True, "role": "admin", "is_admin": True, "rooms": rooms}


@app.post("/admin/room/{room}/archive")
async def admin_room_archive(room, request: Request, _role=Depends(require_admin)):
    """Raum (de)archivieren. Body: { archived: bool }"""
    check_ident(room)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    want = bool(payload.get("archived", True))
    cfg = _cfg_load()
    arch = set(cfg.get("archived_rooms", []))
    if want:
        arch.add(room)
    else:
        arch.discard(room)
    cfg["archived_rooms"] = sorted(arch)
    _cfg_save(cfg)
    return {"ok": True, "room": room, "archived": want}


@app.delete("/admin/room/{room}")
async def admin_room_delete(room, _role=Depends(require_admin)):
    """Delete the local room incarnation; retire its provider calls independently."""
    check_ident(room)
    with STUDIO.lock:
        current=ROOMS.get(room,{})
        if current.get('rec_state')=='recording' or current.get('command',{}).get('action')=='start':
            raise HTTPException(409,'ux.room_delete_recording')
        room_dir=safe(room)
        uploads_abs=UPLOADS.resolve()
        mix_room=DATA_DIR/'mixdowns'/room
        if room_dir.exists() and not room_dir.resolve().is_relative_to(uploads_abs):
            raise HTTPException(400,'ux.invalid_room_path')
        if mix_room.exists() and not mix_room.resolve().is_relative_to((DATA_DIR/'mixdowns').resolve()):
            raise HTTPException(400,'ux.invalid_room_path')
        # Gather old sockets before clearing their registries. Never touch replacement sockets.
        with _WS_LOCK:
            sockets=list(_WS_HOSTS.pop(room,set()) | _WS_GUESTS.pop(room,set()))
        for owner,value in list(STUDIO.guest_socket_rooms.items()):
            if value==room:
                sock=STUDIO.guest_sockets.get(owner)
                if sock is not None and sock not in sockets:sockets.append(sock)
        CALLS.retire_room(room)
        if room_dir.exists():shutil.rmtree(room_dir)
        if mix_room.exists():shutil.rmtree(mix_room)
        STUDIO.purge_room_data(room)
        cfg=_cfg_load()
        cfg['archived_rooms']=sorted(set(cfg.get('archived_rooms',[]))-{room})
        assignments=dict(cfg.get('room_preset_assignments') or {});assignments.pop(room,None)
        cfg['room_preset_assignments']=assignments
        _cfg_save(cfg)
        ROOMS.pop(room,None)
        STUDIO._room_state_saved.pop(room,None)
        with _HOST_LOCK_MUTEX:_HOST_LOCKS.pop(room,None)
        with _CONSOLE_LOCK:GUEST_CONSOLE.pop(room,None)
        STUDIO.audit('admin','room.delete',room)
    # An old handler must not recreate/mutate a newly created room during finally.
    async def disconnect(sock):
        try:await sock.close(code=4404,reason='Room deleted')
        except Exception:pass
    await asyncio.gather(*(disconnect(sock) for sock in sockets))
    return {'ok':True,'deleted':room}



@app.get("/admin/room/{room}/guests")
def admin_room_guests(room, _role=Depends(require_admin)):
    """Live-Gastliste eines Raums (wie host_status, aber Admin-Zugriff)."""
    check_ident(room)
    now_s = time.time()
    with _LOCK:
        r = _room(room)
        _prune(r)
        guests = []
        for info in r["guests"].values():
            age  = now_s - info.get("last_seen", 0)
            conn = ("online" if age <= GUEST_STALE_AFTER
                    else "stale" if age <= GUEST_OFFLINE_AFTER else "offline")
            row = {k: info.get(k) for k in (
                "guest", "client_id", "display_name", "session", "state",
                "mic_label", "speaker_label", "rms", "queue", "rec_mb", "up_mb")}
            # Sprint 2: Mic-Inventar + aktuelles Geraet + Wechsel-Status.
            row["mic_devices"]          = info.get("mic_devices", [])
            row["current_mic_deviceId"] = info.get("current_mic_deviceId", "")
            row["mic_pending"]          = bool(info.get("mic_cmd"))
            row["mic_last_result"]      = info.get("mic_last_result")
            row["connection"]         = conn
            row["seconds_since_seen"] = round(age, 1)
            guests.append(row)
        guests.sort(key=lambda x: (x.get("display_name") or x.get("guest") or "").lower())
    return {"ok": True, "room": room, "server_time": int(now_s * 1000), "guests": guests,
            "online_count": sum(1 for g in guests if g["connection"] == "online")}


# ── Sessions-API (geschuetzt) ─────────────────────────────────────────────────

@app.get("/admin/room/{room}/clips")
def admin_room_clips(room, session: str | None = None, since: float = 0.0,
                     _role=Depends(require_admin)):
    """Persistierte Clipping-Ereignisse eines Raums, optional je Session."""
    check_ident(room)
    rows = _clip_events_query(room, session=session, since=since)
    groups: dict[str, dict] = {}
    for r in rows:
        g = str(r.get("guest") or "")
        grp = groups.setdefault(g, {"guest": g, "count": 0, "worst_dbfs": -120.0,
                                    "last_ts": 0.0, "events": []})
        grp["count"] += 1
        grp["worst_dbfs"] = max(grp["worst_dbfs"], float(r.get("peak_dbfs") or -120.0))
        grp["last_ts"] = max(grp["last_ts"], float(r.get("ts") or 0.0))
        grp["events"].append({
            "ts": r.get("ts"), "session": r.get("session"),
            "offset_ms": r.get("offset_ms"), "peak_dbfs": r.get("peak_dbfs"),
            "samples": r.get("samples"), "duration_ms": r.get("duration_ms"),
        })
    out = sorted(groups.values(), key=lambda x: x["last_ts"], reverse=True)
    return {"ok": True, "room": room, "session": session or "",
            "server_time": time.time(), "guests": out,
            "total": sum(g["count"] for g in out)}


@app.get("/admin/room/{room}/logs")
def admin_room_logs(room, since: float = 0.0, _role=Depends(require_admin)):
    """Gast-Console-Logs eines Raums, gruppiert pro Gast (persistente DB-Historie).

    Antwortform:
      {
        ok: true,
        room: "<room>",
        server_time: <epoch_s>,
        guests: [
          {
            guest: "<id>",
            last_ts: <epoch_s>,
            counts: { info, ok, warn, err },
            last: { ts, level, msg, session },   # juengstes Ereignis (Inline-Zeile)
            lines: [ { ts, level, msg, session }, ... ]  # chronologisch
          }, ...
        ]
      }

    `since` erlaubt Delta-Polling: nur Zeilen mit ts > since werden geliefert.
    """
    check_ident(room)
    rows = _guest_logs_query(room, since=since)
    groups: dict[str, dict] = {}
    for r in rows:
        g = str(r.get("guest") or "")
        grp = groups.get(g)
        if grp is None:
            grp = {"guest": g, "last_ts": 0.0,
                   "counts": {"info": 0, "ok": 0, "warn": 0, "err": 0},
                   "last": None, "lines": []}
            groups[g] = grp
        line = {"ts": r.get("ts"), "level": r.get("level"),
                "msg": r.get("msg"), "session": r.get("session")}
        grp["lines"].append(line)
        lvl = line["level"] if line["level"] in grp["counts"] else "info"
        grp["counts"][lvl] += 1
        if (line["ts"] or 0) >= grp["last_ts"]:
            grp["last_ts"] = line["ts"] or 0
            grp["last"] = line
    # Gaeste nach juengstem Ereignis sortieren (aktivste oben).
    guests = sorted(groups.values(), key=lambda x: x["last_ts"], reverse=True)
    return {"ok": True, "room": room, "server_time": time.time(), "guests": guests}


@app.get("/sessions")
def sessions(role=Depends(require_auth)):
    """Session-Inventar fuer Host und Admin.

    Die Liste bleibt transportseitig flach (eine Zeile pro Gastspur), enthaelt
    aber gemeinsame Mixdown-Felder. Die UIs gruppieren zuerst nach Raum+Session.
    Hosts erhalten keine WAV-/ZIP-URLs; diese Endpunkte sind zusaetzlich
    serverseitig auf die Admin-Rolle beschraenkt.
    """
    out = []
    archived = set(_cfg_get("archived_rooms") or [])
    session_keys = set()
    for room_dir in (sorted(UPLOADS.iterdir()) if UPLOADS.exists() else []):
        if not room_dir.is_dir():
            continue
        for guest_dir in sorted(room_dir.iterdir()):
            if not guest_dir.is_dir():
                continue
            for sess_dir in sorted(guest_dir.iterdir()):
                if not sess_dir.is_dir():
                    continue
                chunks = [p for ext in ("pcm","webm","mp4","ogg") for p in sess_dir.glob("chunk-*."+ext)]
                full = sess_dir / "full.wav"
                has_wav = full.exists() and full.stat().st_size > 44
                last_seen = max([sess_dir.stat().st_mtime]
                                + [p.stat().st_mtime for p in chunks]
                                + ([full.stat().st_mtime] if has_wav else []))
                created_at = sess_dir.stat().st_ctime
                state = ("complete" if has_wav and chunks else
                         "wav_only" if has_wav else
                         "chunks_only" if chunks else "prepared")
                out.append({
                    "room": room_dir.name, "guest": guest_dir.name,
                    "session": sess_dir.name,
                    "label": _recording_info(room_dir.name, sess_dir.name)["label"],
                    "chunks": len(chunks), "chunks_count": len(chunks),
                    "merged": has_wav, "has_wav": has_wav,
                    "size_mb": round((full.stat().st_size if has_wav else
                        sum(c.stat().st_size for c in chunks)) / 1024 / 1024, 2),
                    "created_at": created_at, "last_seen": last_seen,
                    "archived": room_dir.name in archived, "online": False,
                    "deleted": False, "state": state,
                })
                if has_wav:
                    session_keys.add((room_dir.name, sess_dir.name))

    # Admins see persisted quality results, including older finalized takes.
    reports = {}
    if role == "admin":
        with STUDIO.db() as c:
            for track in c.execute("SELECT room,guest,session,report FROM tracks WHERE report IS NOT NULL"):
                report = json.loads(track["report"])
                reports[(track["room"],track["guest"],track["session"])] = {
                    k: report[k] for k in ("status","warnings","expected_duration_s","raw_duration_s","duration_s",
                        "start_deviation_s","end_deviation_s","duration_tolerance_s","start_tolerance_s","streams","files","video_audio_delta_s","flac_sample_identical") if k in report}
                reports[(track["room"],track["guest"],track["session"])]["telemetry"] = {"events":report.get("telemetry",{}).get("events",[])}
    for row in out:
        row["quality_report"] = reports.get((row["room"],row["guest"],row["session"]))
        if row['quality_report'] and row['quality_report'].get('files'):
            row['size_mb']=round(sum(f.get('bytes',0) for f in row['quality_report']['files'].values())/1024/1024,2)

    # Mixdowns werden nicht beim Listen der Sessions erzeugt: Die MP3-Route
    # erstellt sie bei Bedarf erst beim Abruf. Verfügbarkeit (WAV-Quelle)
    # und bereits vorhandene MP3-Datei sind getrennte Zustände.
    mix_state = {}
    for room_name, session_name in session_keys:
        available = True
        try:
            mix_path = _mixdown_path(room_name, session_name)
            exists = mix_path.is_file() and mix_path.stat().st_size > 0
        except OSError:
            exists = False
        mix_state[(room_name, session_name)] = (available, exists)
    for row in out:
        available, exists = mix_state.get((row["room"], row["session"]), (False, False))
        row["mixdown_available"] = available
        row["has_mixdown"] = exists
        row["mixdown_url"] = (f"/host/mixdown/{row['room']}/{row['session']}"
                              if available else None)
        # Explizit nur Admin-Metadaten markieren; keine privilegierten URLs an Hosts.
        row["admin_assets"] = bool(role == "admin")
    out.sort(key=lambda r: (r["last_seen"], r["room"], r["session"], r["guest"]), reverse=True)
    return JSONResponse(out)


# ── WebSocket-Endpunkte (Phase 5: Echtzeit) ──────────────────────────────────
# Zwei Kanaele, beide an den vorhandenen ROOMS-Zustand gekoppelt. Der
# Chunk-Upload bleibt bewusst bei HTTP (PUT /upload ...) -- nur die Steuer- und
# Telemetriedaten laufen hier in Echtzeit.


# ---------------------------------------------------------------------------
# Punkt 8: Lobby-Presence -- Gaeste erscheinen vor der Namenseingabe
# ---------------------------------------------------------------------------
# Bisher tauchte ein Gast erst im Host-Panel auf, nachdem er seinen Namen
# bestaetigt hatte. Der Host sah also nicht, dass jemand schon wartet.
# Jetzt meldet der Recorder direkt nach dem Aufloesen des Tokens eine Lobby-
# Praesenz. Die Identitaet kommt aus einer pro Recorder-Dokument
# erzeugten client_id -- getrennte Dokumente teilen keine Lobby-Identitaet.

LOBBY_FORGET_AFTER = 45.0   # Sekunden ohne Lobby-Ping -> Eintrag verfaellt


def _lobby_touch(room: str, client_id: str, stage: str = "naming") -> dict:
    """Legt eine Lobby-Praesenz an oder haelt sie frisch."""
    now = time.time()
    with _LOCK:
        r = _room(room)
        lobby = r.setdefault("lobby", {})
        retired = r.setdefault("lobby_retired", {})
        for cid, until in list(retired.items()):
            if until <= now:
                retired.pop(cid, None)
        # A delayed ping must never undo a leave or an authenticated join.
        if client_id in retired or any(
            g.get("client_id") == client_id for g in r["guests"].values()
        ):
            lobby.pop(client_id, None)
            return {}
        entry = lobby.get(client_id)
        if entry is None:
            # Kurzes, gut vorlesbares Kuerzel: der Host kann so ueber
            # "Gast A" / "Gast B" sprechen, bevor Namen existieren.
            used = {e.get("label") for e in lobby.values()}
            idx = 0
            while _lobby_label(idx) in used:
                idx += 1
            entry = {
                "client_id": client_id,
                "label": _lobby_label(idx),
                "joined_at": now,
            }
            lobby[client_id] = entry
        entry["stage"] = stage if stage in ("joining", "naming", "named") else "naming"
        entry["last_seen"] = now
        return dict(entry)


def _lobby_label(index: int) -> str:
    """A, B, ... Z, AA, AB ... -- stabil und ohne Zaehlerluecken im UI."""
    label = ""
    n = index
    while True:
        label = chr(ord("A") + (n % 26)) + label
        n = n // 26 - 1
        if n < 0:
            break
    return label


def _lobby_retire(room_obj: dict, client_id: str, now: float) -> None:
    retired = room_obj.setdefault("lobby_retired", {})
    for cid, until in list(retired.items()):
        if until <= now:
            retired.pop(cid, None)
    retired[client_id] = now + LOBBY_FORGET_AFTER * 2
    # Bound memory even for many short-lived invitation visits.
    while len(retired) > 4096:
        retired.pop(next(iter(retired)))


def _lobby_drop(room: str, client_id: str) -> None:
    with _LOCK:
        r = _room(room)
        r.get("lobby", {}).pop(client_id, None)
        _lobby_retire(r, client_id, time.time())


def _lobby_list(room_obj: dict, now: float | None = None) -> list[dict]:
    """Aktive Lobby-Eintraege; abgelaufene werden dabei entfernt."""
    now = time.time() if now is None else now
    lobby = room_obj.setdefault("lobby", {})
    joined = {g.get("client_id") for g in room_obj.get("guests", {}).values()}
    retired = room_obj.setdefault("lobby_retired", {})
    for cid, until in list(retired.items()):
        if until <= now:
            retired.pop(cid, None)
    stale = [cid for cid, e in lobby.items()
             if cid in joined or cid in retired
             or now - e.get("last_seen", 0) > LOBBY_FORGET_AFTER]
    for cid in stale:
        lobby.pop(cid, None)
    rows = []
    for e in lobby.values():
        rows.append({
            "client_id": e["client_id"],
            "label": e["label"],
            "stage": e.get("stage", "naming"),
            "waiting_seconds": round(now - e.get("joined_at", now), 1),
            "seconds_since_seen": round(now - e.get("last_seen", now), 1),
        })
    rows.sort(key=lambda x: x["label"])
    return rows


def _apply_guest_telemetry(room: str, guest: str, payload: dict) -> None:
    """Apply an authenticated WebSocket guest heartbeat to ROOMS."""
    # Konsolen-Logs (optional) mitschreiben.
    lines = payload.get("console") or []
    if lines and isinstance(lines, list):
        now = time.time()
        with _CONSOLE_LOCK:
            buf = GUEST_CONSOLE.setdefault(room, [])
            for ln in lines[-50:]:
                if not isinstance(ln, dict):
                    continue
                buf.append({
                    "ts": float(ln.get("ts") or now),
                    "guest": guest,
                    "session": str(payload.get("session", ""))[:40],
                    "level": str(ln.get("level") or "info")[:10],
                    "msg": str(ln.get("msg") or "")[:400],
                })
            if len(buf) > 3000:
                del buf[:-2000]
        # Persistente Ablage (Historie + spaetere Analyse).
        _guest_logs_store(room, guest, str(payload.get("session", "")), lines)
    now_s = time.time()
    with _LOCK:
        r = _room(room)
        g = r["guests"].get(guest, {})
        client_id = str(payload.get("client_id") or "")[:64]
        if client_id and SAFE.fullmatch(client_id):
            g["client_id"] = client_id
            r.setdefault("lobby", {}).pop(client_id, None)
            _lobby_retire(r, client_id, now_s)
        g.update({
            "guest":         guest,
            "display_name":  str(payload.get("display_name", guest))[:80],
            "session":       str(payload.get("session", ""))[:40],
            "state":         str(payload.get("state", "idle"))[:20],
            "mic_label":     str(payload.get("mic_label", "unbekannt"))[:120],
            "speaker_label": str(payload.get("speaker_label", "Standard"))[:120],
            "rms":           float(payload.get("rms", 0.0) or 0.0),
            "queue":         int(payload.get("queue", 0) or 0),
            "rec_mb":        float(payload.get("rec_mb", 0.0) or 0.0),
            "up_mb":         float(payload.get("up_mb", 0.0) or 0.0),
            "last_seen":     now_s,
        })
        # Sprint 2: Mikrofon-Inventar + aktuelles Geraet uebernehmen.
        devs_in = payload.get("mic_devices")
        if isinstance(devs_in, list):
            clean = []
            for d in devs_in:
                if isinstance(d, dict) and str(d.get("deviceId", "")):
                    clean.append({
                        "deviceId": str(d.get("deviceId", ""))[:200],
                        "label":    str(d.get("label", "") or "Mikrofon")[:120],
                    })
            g["mic_devices"] = clean[:20]
        if "current_mic_deviceId" in payload:
            g["current_mic_deviceId"] = str(payload.get("current_mic_deviceId", ""))[:200]
        # Tatsaechlich gebundenes Geraet + Warnhinweise. Auswahl und aktives
        # Geraet koennen nach einem Hotplug auseinanderlaufen -- der Host soll
        # sehen, was wirklich aufgenommen wird.
        if "active_mic_deviceId" in payload:
            g["active_mic_deviceId"] = str(payload.get("active_mic_deviceId", ""))[:200]
        if "mic_active" in payload:
            g["mic_active"] = bool(payload.get("mic_active"))
        alert = payload.get("mic_alert")
        if isinstance(alert, dict) and alert.get("text"):
            g["mic_alert"] = {
                "kind": str(alert.get("kind", "warn"))[:10],
                "text": str(alert.get("text", ""))[:200],
            }
        elif "mic_alert" in payload:
            g.pop("mic_alert", None)
        if "mic_lost_during_recording" in payload:
            g["mic_lost_during_recording"] = bool(payload.get("mic_lost_during_recording"))
        # --- Guardrails: Berechtigungen, Kamera, Bereitschaft ---------------
        perms_in = payload.get("permissions")
        if isinstance(perms_in, dict):
            g["permissions"] = {
                "microphone": str(perms_in.get("microphone", "unknown"))[:10],
                "camera":     str(perms_in.get("camera", "unknown"))[:10],
            }
        if "cam_active" in payload:
            g["cam_active"] = bool(payload.get("cam_active"))
        if "audio_only" in payload:
            g["audio_only"] = bool(payload.get("audio_only"))
        if "declared_ready" in payload:
            g["declared_ready"] = bool(payload.get("declared_ready"))
        if "peak" in payload:
            try:
                g["peak"] = float(payload.get("peak") or 0.0)
            except (TypeError, ValueError):
                pass
        # Ergebnis nur fuer den EXAKT passenden Mic-Befehl akzeptieren.
        # Der Recorder sendet Telemetrie wiederholt; eine alte Bestaetigung darf
        # daher keinen spaeteren Befehl loeschen oder dessen Status ueberschreiben.
        res = payload.get("mic_last_result")
        if isinstance(res, dict):
            current_cmd = g.get("mic_cmd")
            result_cmd_id = str(res.get("command_id", ""))[:64]
            expected_cmd_id = (
                str(current_cmd.get("command_id", ""))[:64]
                if isinstance(current_cmd, dict) else ""
            )
            if current_cmd and result_cmd_id and result_cmd_id == expected_cmd_id:
                g["mic_last_result"] = {
                    "command_id": result_cmd_id,
                    "ok":     bool(res.get("ok")),
                    "label":  str(res.get("label", "") or "")[:120],
                    "error":  str(res.get("error", "") or "")[:160],
                }
                g.pop("mic_cmd", None)
        r["guests"][guest] = g


@app.websocket("/ws/guest/{room}/{guest}")
async def ws_guest(websocket: WebSocket, room: str, guest: str, token: str | None = None):
    # Zugang wie beim Recorder ueber den Gast-Token absichern.
    if not SAFE.match(room) or not SAFE.match(guest):
        await websocket.close(code=4000)
        return
    await websocket.accept()
    try:
        hello=await asyncio.wait_for(websocket.receive_json(),timeout=10)
        if not isinstance(hello,dict) or hello.get('type')!='hello':raise HTTPException(403)
        info=STUDIO.resolve_guest(hello.get('token') or token)
        if not info or info['room']!=room or guest!='g_'+info['id']:raise HTTPException(403)
        STUDIO.check_guest_client(info,hello.get('client'))
    except (HTTPException,asyncio.TimeoutError,WebSocketDisconnect,ValueError,TypeError):
        await websocket.close(code=4403);return
    if not STUDIO.reserve_guest_socket(info, websocket):
        await websocket.close(code=4409, reason="Guest identity already connected")
        return
    room_instance=_room(room)
    websocket.state.live_sample = {"name": guest, "seen": None}
    _ws_add(_WS_GUESTS, room, websocket)
    try:
        # Initialer State-Push (command + settings), damit der Gast sofort
        # weiss, ob z.B. gerade eine Aufnahme laeuft.
        await _broadcast_guests(room)
        while True:
            data = await websocket.receive_json()
            if ROOMS.get(room) is not room_instance:
                await websocket.close(code=4404);break
            mtype = data.get("type")
            if mtype == "heartbeat":
                _apply_guest_telemetry(room, guest, data)
                with _WS_LOCK:
                    websocket.state.live_sample = _live_sample(data, guest, time.monotonic())
                # Host-Panels live aktualisieren.
                await _broadcast_host_status(room)
                # Antwort mit aktueller server_time/command/settings.
                with _LOCK:
                    r = _room(room)
                    gi = r["guests"].get(guest, {})
                    # Sprint 2: gast-gezieltes Mic-Kommando mitliefern (falls gesetzt).
                    mic_cmd = gi.get("mic_cmd")
                    await _ws_send(websocket, {
                        "type": "command",
                        "command": dict(r["command"]),
                        "settings": dict(r["settings"]),
                        "guardrails": {
                            "require_guest_ready": bool(_cfg_get("require_guest_ready")),
                            "clip_threshold_dbfs": float(_cfg_get("clip_threshold_dbfs")),
                            "clip_min_samples":    int(_cfg_get("clip_min_samples")),
                        },
                        "mic_cmd": dict(mic_cmd) if mic_cmd else None,
                        "server_time": int(time.time() * 1000),
                    })
            elif mtype == "level":
                # Nur Pegel aktualisieren -- kein voller Status-Rebuild.
                try:
                    rms = float(data.get("rms", 0.0) or 0.0)
                except (TypeError, ValueError):
                    rms = 0.0
                try:
                    peak = float(data.get("peak", 0.0) or 0.0)
                except (TypeError, ValueError):
                    peak = 0.0
                with _LOCK:
                    gi = _room(room)["guests"].get(guest)
                    if gi is not None:
                        gi["rms"] = rms
                        gi["peak"] = peak
                        gi["last_seen"] = time.time()
                await _broadcast_host_levels(room)
            elif mtype == "ready":
                # Gast meldet sich aktiv bereit (oder widerruft die Meldung).
                ready = bool(data.get("ready"))
                with _LOCK:
                    gi = _room(room)["guests"].get(guest)
                    if gi is not None:
                        gi["declared_ready"] = ready
                        gi["last_seen"] = time.time()
                await _broadcast_host_status(room)
            elif mtype == "clip":
                # Clipping-Ereignis: an die Session gebunden persistieren und
                # den Host sofort informieren.
                now_s = time.time()
                try:
                    peak_dbfs = float(data.get("peak_dbfs", 0.0) or 0.0)
                except (TypeError, ValueError):
                    peak_dbfs = 0.0
                try:
                    samples = int(data.get("samples", 0) or 0)
                except (TypeError, ValueError):
                    samples = 0
                try:
                    duration_ms = max(0, int(data.get("duration_ms", 0) or 0))
                except (TypeError, ValueError):
                    duration_ms = 0
                with _LOCK:
                    r = _room(room)
                    session = str(data.get("session") or r.get("rec_session", ""))[:40]
                    started = r.get("rec_started_at") or int(now_s * 1000)
                    gi = r["guests"].get(guest)
                    if gi is not None:
                        gi["clipping"] = True
                        gi["clip_count"] = int(gi.get("clip_count", 0) or 0) + 1
                        gi["clip_last_dbfs"] = peak_dbfs
                        gi["clip_last_ts"] = now_s
                        gi["last_seen"] = now_s
                        display = gi.get("display_name") or guest
                    else:
                        display = guest
                offset_ms = max(0, int(now_s * 1000) - int(started))
                if session:
                    _clip_event_store(room, guest, session, now_s, offset_ms,
                                      peak_dbfs, samples, duration_ms)
                # Zusaetzlich in die Gast-Logs, damit das Ereignis in der
                # bestehenden Admin-Logansicht ohne Extra-Klick sichtbar ist.
                _guest_logs_store(room, guest, session, [{
                    "ts": now_s, "level": "err",
                    "msg": f"Clipping: {display} uebersteuert "
                           f"({peak_dbfs:.1f} dBFS, {duration_ms} ms)",
                }])
                await _broadcast_host_status(room)
            elif mtype == "clip_clear":
                with _LOCK:
                    gi = _room(room)["guests"].get(guest)
                    if gi is not None:
                        gi["clipping"] = False
                await _broadcast_host_status(room)
            elif mtype == "ping":
                await _ws_send(websocket, {"type": "pong",
                                          "server_time": int(time.time() * 1000)})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        _error_record("ws-guest", "Gast-WebSocket-Fehler", room=room, detail=str(e))
    finally:
        _ws_remove(_WS_GUESTS, room, websocket)
        STUDIO.release_guest_socket(info, websocket)


@app.websocket("/ws/host/{room}")
async def ws_host(websocket: WebSocket, room: str,
                  ps_session: str | None = Cookie(default=None)):
    # Host-/Admin-Auth ueber das Session-Cookie.
    if not SAFE.match(room) or _session_role(ps_session or "") is None:
        await websocket.close(code=4401)
        return
    role = _session_role(ps_session or "") or "host"
    if not _room_exists(room):
        await websocket.close(code=4404);return
    await websocket.accept()
    if not _room_exists(room):
        await websocket.close(code=4404);return
    # Mark host presence for room overview (index + admin rooms list)
    with _LOCK:
        r = _room(room)
        r["host_online"] = True
        r["host_last_seen"] = time.time()
        room_instance=r
    _ws_add(_WS_HOSTS, room, websocket)

    # Roadmap 5: Lock-Zustand dieser Verbindung. Die Client-Kennung kommt mit
    # der ersten "hello"-Nachricht; bis dahin ist die Verbindung read-only.
    client_id = ""
    mode = "readonly"

    async def send_lock_state(extra: dict | None = None) -> None:
        lock = _lock_get(room)
        msg = {"type": "lock", "room": room, "mode": mode,
               "mine": bool(client_id and lock and lock["client_id"] == client_id),
               "locked": bool(lock), "lock": _lock_public(lock),
               "client_id": client_id,
               "server_time": int(time.time() * 1000)}
        if extra:
            msg.update(extra)
        await _ws_send(websocket, msg)

    try:
        # Initialer Status-Push.
        await _ws_send(websocket, {**_build_status(room), "type": "status"})
        await send_lock_state({"reason": "awaiting_hello"})
        while True:
            data = await websocket.receive_json()
            if ROOMS.get(room) is not room_instance:
                await websocket.close(code=4404);break
            mtype = data.get("type")
            now_ms = int(time.time() * 1000)

            # ── Lock-Protokoll ────────────────────────────────────────────
            if mtype == "hello":
                cid = _lock_client_id(data)
                if not cid:
                    await send_lock_state({"reason": "bad_client_id"})
                    continue
                client_id = cid
                res = _lock_acquire(room, cid, role=role,
                                    label=str(data.get("label") or "")[:80],
                                    force=bool(data.get("force")) and role == "admin")
                mode = res["mode"]
                await send_lock_state({"reason": res["reason"],
                                       "takeover": res.get("takeover", False)})
                await _broadcast_host_status(room)
                continue
            if mtype == "lock_renew":
                if not client_id:
                    await send_lock_state({"reason": "no_client_id"})
                    continue
                res = _lock_renew(room, client_id)
                if res["mode"] == "none":
                    # Lock ist weg (Serverneustart oder stale) -> neu erwerben.
                    res = _lock_acquire(room, client_id, role=role)
                mode = res["mode"] if res["mode"] != "none" else "readonly"
                await send_lock_state({"reason": res["reason"]})
                continue
            if mtype == "lock_acquire":
                if not client_id:
                    client_id = _lock_client_id(data)
                if not client_id:
                    await send_lock_state({"reason": "no_client_id"})
                    continue
                res = _lock_acquire(room, client_id, role=role,
                                    label=str(data.get("label") or "")[:80],
                                    force=bool(data.get("force")) and role == "admin")
                mode = res["mode"]
                await send_lock_state({"reason": res["reason"],
                                       "takeover": res.get("takeover", False)})
                await _broadcast_host_status(room)
                continue
            if mtype == "lock_release":
                if client_id:
                    _lock_release(room, client_id)
                mode = "readonly"
                await send_lock_state({"reason": "released"})
                await _broadcast_host_status(room)
                continue

            # ── Steuerbefehle: nur mit gueltigem Lock ─────────────────────
            if mtype in LOCK_GUARDED_ACTIONS:
                if not client_id or not _lock_holds(room, client_id):
                    mode = "readonly"
                    await send_lock_state({"reason": "denied_readonly",
                                           "denied_action": mtype})
                    continue
                mode = "control"

            if mtype == "trigger":
                action = str(data.get("action") or "")
                try:
                    issued_at = int(data.get("issued_at") or 0) or None
                except (TypeError, ValueError):
                    issued_at = None
                res = _apply_trigger(room, action, issued_at, bool(data.get("force")))
                if res.get("blocked"):
                    await _ws_send(websocket, {
                        "type": "trigger_result", "ok": False, "action": action,
                        "reason": res.get("reason", ""), "detail": res.get("detail", ""),
                        "server_time": now_ms})
                else:
                    await _ws_send(websocket, {
                        "type": "trigger_result", "ok": True, "action": action,
                        "duplicate": bool(res.get("duplicate")),
                        "reason": res.get("reason", ""),
                        "command": res.get("command"), "server_time": now_ms})
                    if not res.get("duplicate"):
                        await _broadcast_guests(room)
                await _broadcast_host_status(room)
            elif mtype == "settings":
                with _LOCK:
                    r = _room(room)
                    s = r["settings"]
                    if "audio_only" in data:
                        s["audio_only"] = bool(data.get("audio_only"))
                    if "debug_level" in data:
                        try:
                            lvl = int(data.get("debug_level") or 0)
                        except (TypeError, ValueError):
                            lvl = 0
                        s["debug_level"] = max(0, min(2, lvl))
                await _broadcast_guests(room)
                await _broadcast_host_status(room)
            elif mtype == "marker":
                kind = str(data.get("kind", ""))
                if kind in MARKER_KINDS:
                    note = str(data.get("note", ""))
                    with _LOCK:
                        r = _room(room)
                        started = r.get("rec_started_at") or now_ms
                        cur_session = r.get("rec_session", "")
                    session = str(data.get("session") or cur_session or "")[:40]
                    if not session:
                        # Ohne session_id kein Marker -- der Raumzustand allein
                        # ist keine gueltige Bindung.
                        await _ws_send(websocket, {
                            "type": "marker_result", "ok": False, "reason": "no_session",
                            "detail": "Marker brauchen eine laufende Aufnahme-Session.",
                            "server_time": now_ms})
                    else:
                        offset_ms = max(0, now_ms - int(started)) if session == cur_session else 0
                        m = _marker_create(room, session, kind, offset_ms, note)
                        await _ws_send(websocket, {"type": "marker_result", "ok": True,
                                                   "marker": m, "server_time": now_ms})
                        await _broadcast_host_status(room)
            elif mtype == "marker_delete":
                mid = str(data.get("id", ""))
                if re.match(r"^[0-9a-f]{8}$", mid):
                    _marker_delete(mid)
                    await _broadcast_host_status(room)
            elif mtype == "set_mic":
                # Sprint 2: Host waehlt Gast-Mikrofon. Wir legen ein GAST-GEZIELTES
                # Kommando am Gast ab; ausgeliefert wird es im Heartbeat-Reply an
                # genau diesen Gast (siehe ws_guest). Ausfuehrung + Fallback beim Gast.
                tgt = str(data.get("guest", ""))
                did = str(data.get("deviceId", ""))[:200]
                lbl = str(data.get("label", ""))[:120]
                if SAFE.match(tgt) and did:
                    with _LOCK:
                        r = _room(room)
                        gi = r["guests"].get(tgt)
                        if gi is not None:
                            # Eindeutige ID statt nur Millisekunden-Zeitstempel:
                            # Sie koppelt Recorder-Antwort und Pending-Befehl 1:1.
                            command_id = secrets.token_hex(12)
                            gi["mic_cmd"] = {
                                "deviceId": did, "label": lbl,
                                "issued_at": now_ms,
                                "command_id": command_id,
                            }
                            gi.pop("mic_last_result", None)
                    await _broadcast_host_status(room)
            elif mtype == "ping":
                # Der Host-Ping erneuert gleichzeitig den Lock (Heartbeat).
                if client_id:
                    res = _lock_renew(room, client_id)
                    if res["mode"] == "none":
                        res = _lock_acquire(room, client_id, role=role)
                    new_mode = res["mode"] if res["mode"] != "none" else "readonly"
                    if new_mode != mode:
                        mode = new_mode
                        await send_lock_state({"reason": res["reason"]})
                    else:
                        mode = new_mode
                await _ws_send(websocket, {"type": "pong", "server_time": now_ms,
                                          "mode": mode})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        _error_record("ws-host", "Host-WebSocket-Fehler", room=room, detail=str(e))
    finally:
        _ws_remove(_WS_HOSTS, room, websocket)
        # Roadmap 5: Der Lock bleibt fuer HOST_LOCK_GRACE reserviert, damit ein
        # Reload oder ein kurzer Netzausfall die Steuerung zurueckbekommt.
        if ROOMS.get(room) is room_instance:
            if client_id:_lock_mark_disconnected(room, client_id)
            remaining = bool(_ws_targets(_WS_HOSTS, room))
            with _LOCK:
                if ROOMS.get(room) is room_instance:
                    room_instance["host_online"] = remaining
                    room_instance["host_last_seen"] = time.time()
            try:await _broadcast_host_status(room)
            except Exception:pass


# ── Static Uploads ─────────────────────────────────────────────────────────
@app.get("/uploads/{asset_path:path}")
def protected_upload(asset_path: str, _auth=Depends(require_auth)):
    base = UPLOADS.resolve()
    path = (base / asset_path).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise HTTPException(404, "File not found")
    return FileResponse(path, headers={"Cache-Control": "private, no-store"})


# ── Auto-Lösch-Task ───────────────────────────────────────────────────────────









# A real same-origin module works with script-src 'self'; blob: is not needed.
# Register before studio_core's asset routes and security middleware.
@app.get("/recording/pcm-worklet.js")
def recording_pcm_worklet():
    return FileResponse(Path(__file__).with_name("pcm-worklet.js"),
                        media_type="application/javascript",
                        headers={"Cache-Control": "no-cache"})


# Install authentication before studio_core can register catch-all asset routes.
from auth_routes import install as install_authentication
AUTHENTICATION = install_authentication(globals())

# Recording integrity and call orchestration.
from studio_core import install as _install_studio
STUDIO = _install_studio(globals())
from calls.jitsi import install as install_calls
CALLS = install_calls(globals(), STUDIO)


# ── Presence tick (host status push even without guest heartbeats) ───────────
# Fixes: host UI not updating "stale/offline" unless a guest sends data.
# We broadcast the computed status periodically for rooms that currently have
# at least one host websocket connected.
try:
    import asyncio

    async def _presence_loop():
        while True:
            try:
                # Snapshot rooms that have hosts connected
                with _WS_LOCK:
                    rooms = list(_WS_HOSTS.keys())
                for room in rooms:
                    try:
                        await _broadcast_host_status(room)
                    except Exception:
                        pass
                # Pegel-Drossel-Map periodisch aufraeumen (kein Wachstum ueber Zeit).
                _prune_level_throttle()
            except Exception:
                pass
            await asyncio.sleep(float(PRESENCE_TICK or 2.0))

    _PRESENCE_TASK = None

    async def _startup_presence_task():
        global _PRESENCE_TASK
        if _PRESENCE_TASK is None or _PRESENCE_TASK.done():
            _PRESENCE_TASK = asyncio.create_task(_presence_loop(), name="openpodcast-presence")

    async def _shutdown_presence_task():
        global _PRESENCE_TASK
        task = _PRESENCE_TASK
        _PRESENCE_TASK = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    _register_lifecycle(_startup_presence_task, _shutdown_presence_task)
except Exception:
    pass


if __name__ == "__main__":
    # Uvicorn >= 0.35 auto-selects its current sans-I/O WebSocket backend.
    try:
        import websockets  # noqa: F401
    except ImportError:
        print("FEHLER: WebSocket-Backend fehlt; Uvicorn Standard-Extras erforderlich.")
        raise SystemExit(1)

    _ws_impl = "auto"
    print(f"[start] WebSocket-Backend: {_ws_impl}")
    print("[start] Server laeuft auf http://0.0.0.0:8000  (LAN: http://<deine-IP>:8000)")
    uvicorn.run(app, host="0.0.0.0", port=8000, ws=_ws_impl)
