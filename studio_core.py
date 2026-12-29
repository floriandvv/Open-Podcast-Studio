"""Non-Jitsi recording reliability and production workflow extension.
Installed by server.py after application routes have been registered.
Single-process deployment: filesystem commits + SQLite WAL, bounded workers.
"""
from __future__ import annotations
import asyncio
import transcription as tr
import copy
import csv
import hashlib
import hmac
import http.client
import io
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import wave
import zipfile
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from recording_profiles import normalize_profile, resolve_profile, expected_streams
from recording_processing import build_recording
from marker_migration import (migrate_legacy_markers, rekey_marker_extras, clear_marker_migration,
                              numeric_category_mapping, migrate_marker_kind_column)
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.background import BackgroundTask

PROFILE_BASE = dict(sample_rate=48000, channels=1, width=1280, height=720, fps=30,
                    audio_bitrate=192000, video_bitrate=5000000, chunk_ms=5000,
                    max_duration_s=14400, container="pcm", codec="pcm_s16le", video=False)
PROFILES = [dict(PROFILE_BASE, id="audio-standard", name="Audio Standard"),
            dict(PROFILE_BASE, id="audio-high", name="Audio High Quality", sample_rate=96000, channels=2)]
DEFAULTS = dict(transcription_mode='tracks', show_markers=True, share_links_enabled=False, share_link_ttl_hours=168, transfer_provider='off', profiles=PROFILES, default_profile="audio-standard",
                marker_categories=[dict(id=1, label="Werbung", color="#f59e0b"),
                                   dict(id=2, label="Schnitt Anfang", color="#e5484d"),
                                   dict(id=3, label="Schnitt Ende", color="#30a46c")],
                consent_text="Ich stimme der Aufnahme, lokalen Zwischenspeicherung und Übertragung meiner Audio-/Videodaten für diese Produktion zu. Live-Call-Daten werden durch den gewählten Live-Call-Anbieter verarbeitet.",
                consent_text_en="I consent to recording, local storage and transfer of my audio/video data for this production. Live-call data is processed by the selected live-call provider.", privacy_policy="", retention_days=30, diagnostic_days=14,
                storage_region="Nicht konfiguriert", backup_policy="Nicht konfiguriert",
                collect_device_metadata=False, automatic_chapters=False,
                max_guests=12, max_duration_s=14400, max_chunk_bytes=67108864,
                max_track_bytes=21474836480, min_free_bytes=1073741824,
                requests_per_minute=240, token_requests_per_minute=180,
                admission_minutes=1440, upload_kbps=512, pause_uploads_during_recording=False,
                upload_throttle_enabled=False, pause_uploads_during_call=False, upload_min_kbps=0)
IDENT = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
HASH = re.compile(r"^[0-9a-f]{64}$")


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def atomic_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".commit-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        if hasattr(os, "O_DIRECTORY"):
            d = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(d)
            finally:
                os.close(d)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode()


def number(value, low, high, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise HTTPException(422, f"{name}: number required")
    if value != int(value) or not low <= value <= high:
        raise HTTPException(422, f"{name}: expected integer {low}..{high}")
    return int(value)


class Studio:
    def __init__(self, api):
        self.a = api
        self.root = api["DATA_DIR"]
        self.uploads = api["UPLOADS"]
        self.path = self.root / "studio.sqlite3"
        self.lock = threading.RLock()
        self.marker_wav_apply_lock = threading.Lock()
        self.transfers = {}
        self.limit_lock = threading.Lock()
        self.guest_sockets = {}
        self.guest_socket_rooms = {}
        self.rate = OrderedDict()
        self.jobs = asyncio.Semaphore(2)
        self.whisper_url = os.getenv("WHISPER_SPRING_URL", "http://host.docker.internal:8080").strip().rstrip("/")
        self.whisper_model = os.getenv("WHISPER_MODEL", "ggml-tiny").strip()
        try:
            self.whisper_timeout = float(os.getenv("WHISPER_TIMEOUT_S", "3600"))
        except (TypeError, ValueError):
            self.whisper_timeout = 3600.0
        if not math.isfinite(self.whisper_timeout):
            self.whisper_timeout = 3600.0
        self.whisper_timeout = max(10.0, min(self.whisper_timeout, 14400.0))
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", self.whisper_model):
            raise RuntimeError("WHISPER_MODEL must contain 1-80 letters, digits, dots, underscores or hyphens")
        self.transcription_task = None
        # Last committed room snapshots let maintenance skip idle SQLite opens.
        self._room_state_saved = {}
        self.production = os.getenv("STUDIO_PRODUCTION", "0") == "1"
        self.origins = set(filter(None, os.getenv("STUDIO_ALLOWED_ORIGINS", "").split(",")))
        self.init_db()
        self.migrate_marker_ids()
        self.config = self.load_config()
        self.migrate_marker_type_ids()
        self.repair_deleted_room_data()
        self.repair_track_names()
        self.restore_rooms()

    @contextmanager
    def db(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def init_db(self):
        with self.db() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript("""
            CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS security (id INTEGER PRIMARY KEY, epoch TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS takes (room TEXT, session TEXT, title TEXT DEFAULT '',
              description TEXT DEFAULT '', episode TEXT DEFAULT '', editorial TEXT DEFAULT 'draft',
              profile TEXT NOT NULL, created REAL NOT NULL, deleted INTEGER DEFAULT 0,
              PRIMARY KEY(room,session));
            CREATE TABLE IF NOT EXISTS tracks (room TEXT, session TEXT, guest TEXT,
              owner TEXT NOT NULL, meta TEXT NOT NULL, expected INTEGER, interrupted INTEGER DEFAULT 0,
              finalized INTEGER DEFAULT 0, report TEXT, telemetry TEXT DEFAULT '{}', updated REAL,
              PRIMARY KEY(room,session,guest));
            CREATE TABLE IF NOT EXISTS chunks (room TEXT, session TEXT, guest TEXT, idx INTEGER,
              size INTEGER NOT NULL, sha TEXT NOT NULL, ext TEXT NOT NULL, attempts INTEGER DEFAULT 1,
              PRIMARY KEY(room,session,guest,idx));
            CREATE TABLE IF NOT EXISTS room_state (room TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS marker_extra (id TEXT PRIMARY KEY, label TEXT DEFAULT '',
              color TEXT DEFAULT '#30a46c', locked INTEGER DEFAULT 0, approved INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS share_links(id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL,
              room TEXT NOT NULL, session TEXT NOT NULL, filename TEXT NOT NULL, created REAL NOT NULL,
              expires REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, ts REAL, actor TEXT,
              action TEXT, target TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS privacy_requests (id TEXT PRIMARY KEY, owner TEXT, room TEXT,
              kind TEXT, state TEXT DEFAULT 'open', created REAL);
            CREATE TABLE IF NOT EXISTS guest_consents(owner TEXT PRIMARY KEY, room TEXT NOT NULL, digest TEXT NOT NULL, accepted REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS admissions (owner TEXT PRIMARY KEY, first_seen REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS guest_claims (owner TEXT PRIMARY KEY, client_hash TEXT NOT NULL,
              parent_owner TEXT, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS guest_claim_parent ON guest_claims(parent_owner);
            CREATE TABLE IF NOT EXISTS guest_sessions(owner TEXT PRIMARY KEY,room TEXT NOT NULL,
              credential_hash TEXT NOT NULL UNIQUE,client_hash TEXT NOT NULL,invitation_id TEXT NOT NULL,
              created REAL NOT NULL,expires REAL NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
            CREATE UNIQUE INDEX IF NOT EXISTS guest_session_browser ON guest_sessions(room,client_hash) WHERE revoked=0;
            CREATE TABLE IF NOT EXISTS transcript_sources(room TEXT,session TEXT,mode TEXT NOT NULL,
              PRIMARY KEY(room,session));
            CREATE TABLE IF NOT EXISTS transcriptions(room TEXT NOT NULL,session TEXT NOT NULL,guest TEXT NOT NULL,
              status TEXT NOT NULL,model TEXT NOT NULL,text TEXT,segments TEXT,error TEXT,
              attempts INTEGER NOT NULL DEFAULT 0,next_attempt REAL NOT NULL DEFAULT 0,
              created REAL NOT NULL,updated REAL NOT NULL,PRIMARY KEY(room,session,guest));
            CREATE INDEX IF NOT EXISTS transcription_queue ON transcriptions(status,next_attempt,created);
            """)
            c.execute('BEGIN IMMEDIATE')
            columns = {x[1] for x in c.execute('PRAGMA table_info(transcriptions)')}
            for name, kind in [('speaker','TEXT'),('inputs','TEXT'),('progress_percent','REAL'),('eta_seconds','REAL')]:
                if name not in columns:
                    c.execute(f'ALTER TABLE transcriptions ADD COLUMN {name} {kind}')
            # Transactional, repeatable upgrade: historical chunks retain the "main" namespace.
            if 'logical' not in {r[1] for r in c.execute('PRAGMA table_info(chunks)')}:
                c.execute('ALTER TABLE chunks RENAME TO chunks_v1')
                c.execute("CREATE TABLE chunks(room TEXT,session TEXT,guest TEXT,logical TEXT NOT NULL DEFAULT 'main',idx INTEGER,size INTEGER NOT NULL,sha TEXT NOT NULL,ext TEXT NOT NULL,attempts INTEGER DEFAULT 1,PRIMARY KEY(room,session,guest,logical,idx))")
                c.execute("INSERT INTO chunks SELECT room,session,guest,'main',idx,size,sha,ext,attempts FROM chunks_v1")
                c.execute('DROP TABLE chunks_v1')
            if 'stream_expected' not in {r[1] for r in c.execute('PRAGMA table_info(tracks)')}:
                c.execute('ALTER TABLE tracks ADD COLUMN stream_expected TEXT')
            c.execute("INSERT OR IGNORE INTO security VALUES (1,?)", (secrets.token_hex(16),))
            # A worker process may have stopped while sending a WAV; resume durable jobs after restart.
            c.execute("UPDATE transcriptions SET status='pending',progress_percent=NULL,eta_seconds=NULL,next_attempt=0,updated=? WHERE status='processing'",
                      (time.time(),))

    def repair_track_names(self):
        # Historical takes may have a name in only one of the two databases/sidecars.
        with self.db() as c:
            rows=c.execute("""SELECT k.room,k.guest,k.session,k.meta,t.speaker FROM tracks k
                LEFT JOIN transcriptions t USING(room,guest,session)""").fetchall()
            for row in rows:
                room,guest,sid=row['room'],row['guest'],row['session']
                name=tr.track_name(row['meta'],guest,row['speaker'])
                if not name and all(IDENT.fullmatch(v) for v in (room,guest,sid)):
                    sidecar=self.uploads/room/guest/sid/'meta.json'
                    try:
                        if (sidecar.is_file() and not sidecar.is_symlink() and sidecar.stat().st_size<=131072
                                and sidecar.resolve().is_relative_to(self.uploads.resolve())):
                            name=tr.track_name(sidecar.read_text(encoding='utf-8'),guest)
                    except (OSError,UnicodeError,RuntimeError):
                        continue
                if not name:continue
                try:meta=json.loads(row['meta'] or '{}')
                except (TypeError,ValueError):meta={}
                if not isinstance(meta,dict):meta={}
                if meta.get('display_name')!=name:
                    meta['display_name']=name
                    c.execute('UPDATE tracks SET meta=? WHERE room=? AND guest=? AND session=?',
                              (json.dumps(meta),room,guest,sid))
                if row['speaker']!=name:
                    c.execute('UPDATE transcriptions SET speaker=? WHERE room=? AND guest=? AND session=?',
                              (name,room,guest,sid))

    def migrate_marker_ids(self):
        """Convert legacy random marker IDs to integers and rekey metadata safely."""
        with self.a['_DB_LOCK'], self.a['_db_conn']() as c:
            mapping=migrate_legacy_markers(c)
        if mapping:
            with self.db() as c:
                rekey_marker_extras(c,mapping)
                c.commit()
            with self.a['_DB_LOCK'], self.a['_db_conn']() as c:
                clear_marker_migration(c)
                c.commit()

    def migrate_marker_type_ids(self):
        """Migrate category IDs with a durable mapping that survives partial upgrades."""
        stored_cfg=self.a['_cfg_load']()
        categories=list(self.config.get('marker_categories') or [])
        presets=list(stored_cfg.get('branding_presets') or [])
        definitions=list(categories)
        for preset in presets:
            if isinstance(preset,dict):definitions.extend(preset.get('marker_categories') or [])

        with self.a['_DB_LOCK'],self.a['_db_conn']() as c:
            # Capture legacy text IDs before INTEGER affinity can canonicalize values such as "01".
            marker_kinds=[str(r[0]) for r in c.execute('SELECT DISTINCT kind FROM markers')]
            values=[]
            def add_value(value):
                if isinstance(value,bool) or value is None:return
                text=str(value)
                if text not in values:values.append(text)
            for item in categories:
                if isinstance(item,dict):add_value(item.get('id'))
            for preset in presets:
                if isinstance(preset,dict):
                    for item in preset.get('marker_categories') or []:
                        if isinstance(item,dict):add_value(item.get('id'))
            for value in marker_kinds:add_value(value)

            c.execute('CREATE TABLE IF NOT EXISTS marker_category_migration(old_id TEXT PRIMARY KEY,new_id INTEGER NOT NULL)')
            pending={str(row['old_id']):int(row['new_id']) for row in c.execute('SELECT old_id,new_id FROM marker_category_migration')}
            mapping=numeric_category_mapping(values,definitions,pending)
            for old,new in mapping.items():
                c.execute('INSERT OR IGNORE INTO marker_category_migration(old_id,new_id) VALUES(?,?)',(old,new))
            # Always reload the durable assignments: a prior partial attempt wins.
            mapping={str(row['old_id']):int(row['new_id']) for row in c.execute('SELECT old_id,new_id FROM marker_category_migration')}
            for old,new in mapping.items():
                c.execute('UPDATE markers SET kind=? WHERE kind=?',(new,old))
            migrate_marker_kind_column(c)

        def convert_list(items):
            result=[];seen=set()
            for raw in items:
                if not isinstance(raw,dict):continue
                old=str(raw.get('id',''))
                new=mapping.get(old)
                if new is None:continue
                if new in seen:continue
                seen.add(new);result.append(dict(raw,id=new))
            return result

        converted=convert_list(categories)
        category_ids={item['id'] for item in converted}
        for old in marker_kinds:
            new=mapping.get(str(old))
            if new is not None and new not in category_ids:
                converted.append(dict(id=new,label='Legacy marker type',color='#6b7280'))
                category_ids.add(new)
        self.config['marker_categories']=converted
        stored_cfg['branding_presets']=[dict(p,marker_categories=convert_list(p.get('marker_categories') or []))
            if isinstance(p,dict) else p for p in presets]

        if stored_cfg!=self.a['_cfg_load']():self.a['_cfg_save'](stored_cfg)
        with self.db() as c:
            row=c.execute('SELECT value FROM settings WHERE id=1').fetchone()
            if row:
                stored=json.loads(row[0]);stored['marker_categories']=converted
                c.execute('INSERT OR REPLACE INTO settings VALUES(1,?)',(json.dumps(stored),))
        self.a['MARKER_KINDS']=set(item['id'] for item in converted)
        with self.a['_DB_LOCK'],self.a['_db_conn']() as c:
            c.execute('DELETE FROM marker_category_migration')

    def load_config(self):
        with self.db() as c:
            row = c.execute("SELECT value FROM settings WHERE id=1").fetchone()
        stored=json.loads(row[0]) if row else {}
        previous=copy.deepcopy(stored)
        dropbox=stored.pop('dropbox_enabled',False) is True
        drive=stored.pop('google_drive_enabled',False) is True
        if 'transfer_provider' not in stored:
            stored['transfer_provider']=('off' if dropbox==drive else 'dropbox' if dropbox else 'google_drive')
        if stored['transfer_provider'] not in ('off','dropbox','google_drive'):
            stored['transfer_provider']='off'
        if any(k not in DEFAULTS for k in stored):
            raise RuntimeError("Stored configuration contains unsupported settings; use a new DATA_DIR")
        config = copy.deepcopy(DEFAULTS)
        config.update(copy.deepcopy(stored))
        # Migrate only the exact former stock wording; preserve custom consent text.
        for key,old,new in [('consent_text','gewählten Jitsi-Anbieter','gewählten Live-Call-Anbieter'),
                            ('consent_text_en','selected Jitsi provider','selected live-call provider')]:
            if config[key]==DEFAULTS[key].replace(new,old):config[key]=DEFAULTS[key]
        # Default consent wording is a localized resource, not a second editor.
        for code,key in [('de','consent_text'),('en','consent_text_en')]:
            if key not in stored:
                wording=self.a.get('_load_locale',lambda _: {})(code).get('ux',{}).get('consent_default_text')
                if isinstance(wording,str) and wording.strip():config[key]=wording
        # Global audio-quality presets; historical takes keep their snapshots.
        config["profiles"] = [normalize_profile(p) for p in config["profiles"]]
        # Persist the upgrade once; never rewrite historical take/track snapshots.
        if config != previous:
            with self.db() as c:
                c.execute("INSERT OR REPLACE INTO settings VALUES(1,?)", (json.dumps(config),))
        return config

    def audit(self, actor, action, target="", detail=None):
        # Never persist credentials, full request bodies, IPs or device labels.
        with self.db() as c:
            c.execute("INSERT INTO audit(ts,actor,action,target,detail) VALUES(?,?,?,?,?)",
                      (time.time(), actor[:80], action[:100], target[:240], json.dumps(detail or {})[:4000]))

    def ident(self, *parts):
        if any(not isinstance(x, str) or not IDENT.fullmatch(x) for x in parts):
            raise HTTPException(400, "Invalid identifier")

    def dest(self, room, guest, session):
        self.ident(room, guest, session)
        p = self.uploads / room / guest / session
        if not p.resolve().is_relative_to(self.uploads.resolve()):
            raise HTTPException(400, "Invalid path")
        return p

    def role(self, request, admin=False):
        role = self.a["_session_role"](request.cookies.get(self.a["COOKIE_NAME"], ""))
        if not role:
            raise HTTPException(401, "Authentication required")
        if admin and role != "admin":
            raise HTTPException(403, "Admin required")
        return role

    def derived_token(self, owner):
        with self.db() as c:
            row = c.execute("SELECT parent_owner FROM guest_claims WHERE owner=?", (owner,)).fetchone()
        return bool(row and row[0])

    def token_parent_valid(self, token):
        """Derived credentials never survive revocation/deletion/expiry of the invitation."""
        with self.db() as c:
            row = c.execute("SELECT parent_owner FROM guest_claims WHERE owner=?", (token["id"],)).fetchone()
        parent_id = token.get("parent_id") or (row[0] if row else None)
        visited={token['id']}
        with self.a['_DB_LOCK'],self.a['_db_conn']() as c:
            while parent_id:
                if parent_id in visited or len(visited)>32:return False
                visited.add(parent_id)
                parent=c.execute('SELECT room,expires_at,revoked,parent_id FROM guest_tokens WHERE id=?',(parent_id,)).fetchone()
                if not parent or parent['revoked'] or parent['expires_at']<=time.time() or parent['room']!=token['room']:return False
                parent_id=parent['parent_id']
        return True

    def resolve_guest(self, value):
        if not isinstance(value,str) or len(value)>256:return None
        if not value.startswith('gs_'):
            # Recovery-only compatibility: legacy claims still need their browser proof.
            return self.a['_token_resolve'](value)
        digest=hashlib.sha256(value.encode()).hexdigest()
        with self.db() as c:
            row=c.execute('SELECT * FROM guest_sessions WHERE credential_hash=? AND revoked=0',(digest,)).fetchone()
        if not row or row['expires']<=time.time():return None
        with self.a['_DB_LOCK'],self.a['_db_conn']() as c:
            invitation=c.execute('SELECT revoked,expires_at FROM guest_tokens WHERE id=?',(row['invitation_id'],)).fetchone()
        if not invitation or invitation['revoked'] or invitation['expires_at']<=time.time():return None
        return dict(id=row['owner'],room=row['room'],token=value,expires_at=min(row['expires'],invitation['expires_at']),client_hash=row['client_hash'],session_kind='guest')

    def check_guest_client(self, token, client):
        if not isinstance(client,str) or not re.fullmatch(r'[0-9a-f]{64}',client):
            raise HTTPException(403,'ux.guest_identity_required')
        if token.get('session_kind')=='guest':expected=token['client_hash']
        else:
            with self.db() as c:row=c.execute('SELECT client_hash FROM guest_claims WHERE owner=?',(token['id'],)).fetchone()
            expected=row[0] if row else ''
        if not expected or not hmac.compare_digest(expected,hashlib.sha256(client.encode()).hexdigest()):
            raise HTTPException(403,'ux.guest_identity_required')

    async def join_guest(self, room, request: Request):
        """Invitation authorizes admission only; the server owns independent guest sessions."""
        self.ident(room)
        value=request.headers.get('authorization','')
        invitation=self.a['_token_resolve'](value[7:]) if value.startswith('Bearer ') else None
        client=request.headers.get('x-guest-client','')
        if not re.fullmatch(r'[0-9a-f]{64}',client):raise HTTPException(422,'ux.guest_identity_required')
        p=await self.payload(request)
        if set(p)-{'resume_token'}:raise HTTPException(422,'ux.invalid_settings')
        if not invitation or invitation['room']!=room:raise HTTPException(403,'ux.guest_invitation_invalid')
        cfg=self.a['_cfg_load']()
        if room in set(cfg.get('archived_rooms',[])):raise HTTPException(403,'ux.guest_invitation_invalid')
        self.rate_check('join:'+invitation['id'],60)
        with self.lock:
            canonical=self.a['_canonical_invitation'](room,create=False)
            if not canonical:raise HTTPException(403,'ux.guest_invitation_invalid')
            resume=p.get('resume_token','')
            current=self.resolve_guest(resume) if isinstance(resume,str) else None
            if current and current['room']==room:
                try:self.check_guest_client(current,client)
                except HTTPException:current=None
            if current and current.get('session_kind')!='guest':
                with self.db() as c:pending=c.execute('SELECT 1 FROM tracks WHERE owner=? AND finalized=0 LIMIT 1',(current['id'],)).fetchone()
                if not pending:current=None
            if current and current.get('session_kind')!='guest':
                # Keep historical owner and bearer fingerprint for pending pre-update chunks.
                return dict(ok=True,token=resume,guest='g_'+current['id'],invitation_token=canonical['token'],legacy=True)
            digest=hashlib.sha256(client.encode()).hexdigest()
            expires=min(canonical['expires_at'], self.a['_invitation_deadline'](time.time(),cfg))
            with self.db() as c:
                row=c.execute('SELECT * FROM guest_sessions WHERE room=? AND client_hash=? AND revoked=0',(room,digest)).fetchone()
                if row:
                    owner=row['owner']
                    if current and current['id']==owner:credential=resume
                    else:
                        if owner in self.guest_sockets:raise HTTPException(409,'ux.guest_identity_busy')
                        credential='gs_'+secrets.token_urlsafe(32)
                    c.execute('UPDATE guest_sessions SET credential_hash=?,expires=?,invitation_id=? WHERE owner=?',
                              (hashlib.sha256(credential.encode()).hexdigest(),expires,canonical['id'],owner))
                else:
                    owner=secrets.token_hex(16);credential='gs_'+secrets.token_urlsafe(32)
                    c.execute('INSERT INTO guest_sessions VALUES(?,?,?,?,?,?,?,0)',
                              (owner,room,hashlib.sha256(credential.encode()).hexdigest(),digest,canonical['id'],time.time(),expires))
                c.execute('INSERT OR REPLACE INTO admissions VALUES(?,?)',(owner,time.time()))
            self.audit('guest','session.admit',room,{'owner':owner})
        return dict(ok=True,token=credential,guest='g_'+owner,invitation_token=canonical['token'],expires_at=expires,legacy=False)

    def revoke_guest_owner(self, owner):
        with self.db() as c:c.execute('UPDATE guest_sessions SET revoked=1 WHERE owner=?',(owner,))
        self.a['_token_revoke'](owner)

    def reserve_guest_socket(self, token, socket):
        with self.lock:
            if token["id"] in self.guest_sockets:
                return False
            self.guest_sockets[token["id"]] = socket
            self.guest_socket_rooms[token["id"]] = token["room"]
        return True

    def release_guest_socket(self, token, socket):
        with self.lock:
            if self.guest_sockets.get(token["id"]) is socket:
                del self.guest_sockets[token["id"]]
                self.guest_socket_rooms.pop(token["id"],None)

    def guest(self, request, room, guest=None, admission=False):
        header = request.headers.get("authorization", "")
        value = header[7:] if header.startswith("Bearer ") else ""
        t = self.resolve_guest(value) if value else None
        if not t or t["room"] != room:
            raise HTTPException(403, "Invalid or revoked invitation")
        self.check_guest_client(t, request.headers.get("x-guest-client", ""))
        if guest and guest != "g_" + t["id"]:
            raise HTTPException(403, "Track identity does not belong to invitation")
        # Personal credentials already enforce both configured and invitation deadlines.
        if admission and t.get('session_kind') != 'guest':
            with self.db() as c:
                c.execute("INSERT OR IGNORE INTO admissions VALUES(?,?)", (t["id"], time.time()))
                first = c.execute("SELECT first_seen FROM admissions WHERE owner=?", (t["id"],)).fetchone()[0]
            if time.time() - first > self.config["admission_minutes"] * 60:
                raise HTTPException(403, "Admission expired; request a new invitation. Existing uploads remain recoverable.")
        self.rate_check("token:" + t["id"], self.config["token_requests_per_minute"])
        return t

    def rate_check(self, key, limit):
        now = time.monotonic()
        with self.limit_lock:
            value = self.rate.pop(key, (now, 0))
            start, count = value if now - value[0] < 60 else (now, 0)
            self.rate[key] = (start, count + 1)
            while len(self.rate) > 20000:
                self.rate.popitem(last=False)
        if count >= limit:
            raise HTTPException(429, "Rate limit", headers={"Retry-After": "60"})

    def profile(self, room):
        base = next(p for p in self.config["profiles"] if p["id"] == self.config["default_profile"])
        return resolve_profile(base, not self.a["_room"](room)["settings"].get("audio_only", True))

    def take(self, room, session, create=False):
        self.ident(room, session)
        with self.db() as c:
            if create:
                c.execute("INSERT OR IGNORE INTO takes(room,session,profile,created) VALUES(?,?,?,?)",
                          (room, session, json.dumps(self.profile(room)), time.time()))
            row = c.execute("SELECT * FROM takes WHERE room=? AND session=?", (room, session)).fetchone()
        if row and row["deleted"]:
            raise HTTPException(410, "Session deleted; recovery uploads are blocked")
        return dict(row) if row else None

    def require_session(self, room, session):
        self.ident(room, session)
        with self.a["_db_conn"]() as c:
            exists = c.execute("SELECT 1 FROM recording_sessions WHERE room=? AND session=?", (room, session)).fetchone()
        if not exists:
            raise HTTPException(404, "Unknown recording session")
        return self.take(room, session, create=True)

    def purge_room_data(self, room):
        """Delete the local incarnation, not pending provider-cleanup conferences."""
        with self.lock:
            with self.a['_DB_LOCK'],self.a['_db_conn']() as c:
                owners={r[0] for r in c.execute('SELECT id FROM guest_tokens WHERE room=?',(room,))}
                markers=[str(r[0]) for r in c.execute('SELECT id FROM markers WHERE room=?',(room,))]
                for table in ('room_invitations','guest_tokens','markers','recording_sessions','clip_events','guest_logs','rooms'):
                    c.execute('DELETE FROM '+table+' WHERE room=?',(room,))
                c.commit()
            with self.db() as c:
                share_ids=[r[0] for r in c.execute('SELECT id FROM share_links WHERE room=?',(room,))]
                for table in ('guest_sessions','guest_consents','tracks'):
                    owners.update(r[0] for r in c.execute('SELECT owner FROM '+table+' WHERE room=?',(room,)))
                for owner in owners:
                    for table in ('admissions','guest_claims'):
                        c.execute('DELETE FROM '+table+' WHERE owner=?',(owner,))
                for marker in markers:c.execute('DELETE FROM marker_extra WHERE id=?',(marker,))
                for table in ('guest_sessions','guest_consents','privacy_requests','chunks','transcriptions','transcript_sources','tracks','takes','room_state','share_links'):
                    c.execute('DELETE FROM '+table+' WHERE room=?',(room,))
            for share_id in share_ids:self.unlink_share_archive(share_id)
            for owner in owners:
                self.guest_sockets.pop(owner,None)
                self.guest_socket_rooms.pop(owner,None)

    def repair_deleted_room_data(self):
        """Repair only demonstrably orphaned pre-fix data; keep current takes/files."""
        with self.a['_DB_LOCK'],self.a['_db_conn']() as c:
            registry={r['room']:r['created_at'] for r in c.execute('SELECT room,created_at FROM rooms')}
            sessions={(r['room'],r['session']) for r in c.execute('SELECT room,session FROM recording_sessions')}
            token_ids={r['id'] for r in c.execute('SELECT id FROM guest_tokens')}
            marker_ids={str(r['id']) for r in c.execute('SELECT id FROM markers')}
        with self.lock,self.db() as c:
            orphan_takes=[(r['room'],r['session']) for r in c.execute('SELECT room,session FROM takes') if (r['room'],r['session']) not in sessions]
            for room,session in orphan_takes:
                # Missing registry/session alone must not delete recoverable physical media.
                physical=self.uploads/room
                if physical.exists() and any((g/session).exists() for g in physical.iterdir()):continue
                for table in ('chunks','tracks','takes'):c.execute('DELETE FROM '+table+' WHERE room=? AND session=?',(room,session))
            stale_owners=[r['owner'] for r in c.execute('SELECT owner,invitation_id FROM guest_sessions') if r['invitation_id'] not in token_ids]
            for owner in stale_owners:
                for table in ('guest_sessions','guest_consents','admissions','guest_claims'):c.execute('DELETE FROM '+table+' WHERE owner=?',(owner,))
            for row in c.execute('SELECT id FROM marker_extra').fetchall():
                if row['id'] not in marker_ids:c.execute('DELETE FROM marker_extra WHERE id=?',(row['id'],))
            for row in c.execute('SELECT room,value FROM room_state').fetchall():
                room=row['room'];value=json.loads(row['value']);session=value.get('rec_session') or value.get('command',{}).get('session')
                gone=room not in registry and not (self.uploads/room).exists()
                stale=session and (room,session) not in sessions and not (self.uploads/room).exists()
                if gone or stale:c.execute('DELETE FROM room_state WHERE room=?',(room,))
        # An orphaned canonical invitation must never appear in the management UI.
        with self.a['_DB_LOCK'],self.a['_db_conn']() as c:
            c.execute('DELETE FROM room_invitations WHERE token_id NOT IN (SELECT id FROM guest_tokens)')
            c.commit()

    def restore_rooms(self):
        with self.db() as c:
            rows = c.execute("SELECT * FROM room_state").fetchall()
        for row in rows:
            value = json.loads(row["value"])
            r = self.a["_room"](row["room"])
            r.update(value)
            self._room_state_saved[row["room"]] = row["value"]

    def persist_room(self, room):
        # Serialize with recording transitions and room deletion. A committed
        # in-memory snapshot avoids even opening SQLite when state is unchanged.
        with self.lock:
            r = self.a["ROOMS"].get(room)
            if r is None:
                return
            value = {k: r[k] for k in ("command", "settings", "rec_state", "rec_session", "rec_started_at", "previous_session") if k in r}
            encoded = json.dumps(value)
            if self._room_state_saved.get(room) == encoded:
                return
            # The SQL predicate remains authoritative: it also avoids a write
            # when a row exists but the RAM snapshot has not seen it yet.
            with self.db() as c:
                c.execute("""INSERT INTO room_state(room,value) VALUES(?,?)
                    ON CONFLICT(room) DO UPDATE SET value=excluded.value
                    WHERE room_state.value IS NOT excluded.value""", (room, encoded))
            self._room_state_saved[room] = encoded

    def track(self, room, guest, session, owner=None):
        self.take(room, session)
        with self.db() as c:
            row = c.execute("SELECT * FROM tracks WHERE room=? AND session=? AND guest=?", (room, session, guest)).fetchone()
        if not row:
            raise HTTPException(409, "Commit recording metadata before uploading chunks")
        if owner and row["owner"] != owner:
            raise HTTPException(403, "Track ownership mismatch")
        return dict(row)

    async def body(self, request, limit=65536):
        data = bytearray()
        async for block in request.stream():
            if len(data) + len(block) > limit:
                raise HTTPException(413, "Request too large")
            data.extend(block)
        return bytes(data)

    async def payload(self, request):
        try:
            value = json.loads(await self.body(request))
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (ValueError, UnicodeError):
            raise HTTPException(400, "JSON object required")

    @contextmanager
    def transfer(self, room, session):
        key = (room, session)
        with self.lock:
            self.transfers[key] = self.transfers.get(key, 0) + 1
        try:
            yield
        finally:
            with self.lock:
                self.transfers[key] -= 1
                if not self.transfers[key]:
                    del self.transfers[key]

    def busy(self, room, session):
        return (room, session) in self.transfers or self.a['_session_in_use'](room, session)

    async def meta(self, room, guest, session, request: Request):
        with self.transfer(room, session):
            return await self._meta(room,guest,session,request)

    async def _meta(self, room, guest, session, request: Request):
        token = self.guest(request, room, guest)
        take = self.require_session(room, session)
        data = await self.payload(request)
        if data.get("consent") is not True:
            raise HTTPException(403, "Recording consent required")
        effective = json.loads(take["profile"])
        sr = number(data.get("sample_rate", 48000), 8000, 192000, "sample_rate")
        ch = number(data.get("channels", 1), 1, 2, "channels")
        if (sr, ch) != (effective["sample_rate"], effective["channels"]):
            raise HTTPException(409, "ux.profile_changed")
        with self.db() as c:
            receipt=c.execute("SELECT digest FROM guest_consents WHERE owner=? AND room=?",(token["id"],room)).fetchone()
        if not receipt:raise HTTPException(403,"ux.consent_required")
        live=self.a['ROOMS'].get(room,{}).get('guests',{}).get(guest,{})
        live_name=live.get('display_name') if live.get('session')==session else None
        speaker=tr.track_name(data,guest,live_name) or ''
        meta = dict(display_name=speaker, sample_rate=sr, channels=ch, profile=json.loads(take["profile"]),
                    consent=True, consent_sha256=receipt[0],
                    started_at=number(data.get("started_at", int(time.time()*1000)), 0, 9999999999999, "started_at"),
                    diagnostics_consent=bool(data.get("diagnostics_consent")))
        if self.config["collect_device_metadata"] and meta["diagnostics_consent"]:
            meta["browser"] = str(data.get("browser", "unknown"))[:160]
            meta["os"] = str(data.get("os", "unknown"))[:80]
        else:
            meta["browser"] = meta["os"] = "not collected"
        if effective.get("schema_version") == 2:
            streams = data.get("streams")
            if not isinstance(streams, dict) or set(streams) != expected_streams(effective):
                raise HTTPException(422, "ux.stream_manifest_invalid")
            clean = {}
            for logical, stream in streams.items():
                if not isinstance(stream, dict): raise HTTPException(422, "ux.stream_manifest_invalid")
                ext=stream.get("ext");mime=stream.get("mime","")
                lossless_audio=logical=='audio' and effective['audio_quality']=='lossless'
                allowed={'pcm'} if lossless_audio else {'webm','mp4'} if logical in ('video','media') else {'webm','ogg','mp4'}
                if ext not in allowed or not isinstance(mime,str) or len(mime)>200:
                    raise HTTPException(422, "ux.stream_manifest_invalid")
                base_mime=mime.split(';')[0].strip().lower()
                valid_mimes={'pcm':{'audio/pcm'},'webm':{'audio/webm','video/webm'},'mp4':{'audio/mp4','video/mp4'},'ogg':{'audio/ogg'}}
                if base_mime not in valid_mimes[ext] or logical in ('video','media') and not base_mime.startswith('video/'):
                    raise HTTPException(422, "ux.stream_manifest_invalid")
                clean[logical]=dict(ext=ext,mime=mime,requested=str(stream.get('requested',''))[:200],
                    fallback=bool(stream.get('fallback')),started_at=number(stream.get('started_at',meta['started_at']),0,9999999999999,'started_at'))
            meta['streams']=clean
        dest = self.dest(room, guest, session)
        with self.lock, self.db() as c:
            old = c.execute("SELECT meta,owner,guest FROM tracks WHERE room=? AND session=? AND guest=?", (room, session, guest)).fetchone()
            owned = c.execute("SELECT guest FROM tracks WHERE room=? AND session=? AND owner=?", (room, session, token["id"])).fetchone()
            if owned and owned["guest"] != guest:
                raise HTTPException(409, "One invitation can own only one track per session")
            if old:
                if old["owner"] != token["id"]:
                    raise HTTPException(403, "Track ownership mismatch")
                before = json.loads(old["meta"])
                if (before["sample_rate"], before["channels"]) != (sr, ch) or before.get('streams') != meta.get('streams'):
                    raise HTTPException(409, "Track format is immutable")
                if speaker and not tr.track_name(before,guest):
                    before['display_name']=speaker
                    c.execute('UPDATE tracks SET meta=? WHERE room=? AND guest=? AND session=?',
                              (json.dumps(before),room,guest,session))
                    c.execute('UPDATE transcriptions SET speaker=? WHERE room=? AND guest=? AND session=?',
                              (speaker,room,guest,session))
                    atomic_bytes(dest/'meta.json', json_bytes(before))
                return {"ok": True, "meta": before}
            c.execute("INSERT INTO tracks(room,session,guest,owner,meta,updated) VALUES(?,?,?,?,?,?)",
                      (room, session, guest, token["id"], json.dumps(meta), time.time()))
            # Invalidate a partial mix immediately when a recovered guest registers.
            if tr.source_mode(c,room,session) == tr.MIX:
                c.execute("DELETE FROM transcriptions WHERE room=? AND session=? AND guest=?",(room,session,tr.MIX))
            atomic_bytes(dest / "meta.json", json_bytes(meta))
        return {"ok": True, "meta": meta}

    async def upload(self, room, guest, session, chunk, request: Request, ext: str = "pcm", logical: str = "main"):
        with self.transfer(room, session):
            return await self._upload(room,guest,session,chunk,request,ext,logical)

    async def _upload(self, room, guest, session, chunk, request: Request, ext: str = "pcm", logical: str = "main"):
        token = self.guest(request, room, guest)
        if not re.fullmatch(r"\d{6}", chunk) or ext not in ("pcm", "webm", "mp4", "ogg") or logical not in ("main","audio","video","media"):
            raise HTTPException(400, "Invalid chunk index or container")
        sha = request.headers.get("x-chunk-sha256", "")
        if not HASH.fullmatch(sha):
            raise HTTPException(422, "SHA-256 required")
        track = self.track(room, guest, session, token["id"])
        streams=json.loads(track['meta']).get('streams')
        if streams and (logical not in streams or ext!=streams[logical]['ext']) or not streams and logical!='main':
            raise HTTPException(422,'ux.stream_manifest_invalid')
        idx = int(chunk)
        data = await self.body(request, self.config["max_chunk_bytes"])
        if not data or hashlib.sha256(data).hexdigest() != sha:
            raise HTTPException(422, "Chunk checksum mismatch or empty chunk")
        if ext == "pcm" and len(data) % (2 * json.loads(track["meta"])["channels"]):
            raise HTTPException(422, "Partial PCM frame")
        with self.lock, self.db() as c:
            self.take(room, session)
            track=self.track(room,guest,session,token['id'])
            old = c.execute("SELECT * FROM chunks WHERE room=? AND session=? AND guest=? AND logical=? AND idx=?", (room,session,guest,logical,idx)).fetchone()
            path = self.chunk_path(room,guest,session,logical,idx,ext)
            if old:
                if (old["sha"], old["size"], old["ext"]) != (sha, len(data), ext):
                    raise HTTPException(409, "Conflicting duplicate chunk; original preserved")
                c.execute("UPDATE chunks SET attempts=attempts+1 WHERE room=? AND session=? AND guest=? AND logical=? AND idx=?", (room,session,guest,logical,idx))
                if not path.exists() or digest(path) != sha:
                    atomic_bytes(path, data)
                return dict(ok=True, logical=logical, idx=idx, bytes=len(data), sha256=sha, duplicate=True)
            if track["finalized"] or track["expected"] is not None:
                raise HTTPException(409, "Track is sealed")
            total = c.execute("SELECT COALESCE(SUM(size),0) FROM chunks WHERE room=? AND session=? AND guest=?", (room,session,guest)).fetchone()[0]
            if total + len(data) > self.config["max_track_bytes"]:
                raise HTTPException(413, "Track storage limit reached")
            if shutil.disk_usage(self.root).free < self.config["min_free_bytes"] + len(data):
                raise HTTPException(507, "Storage reserve reached; preserve local recording")
            atomic_bytes(path, data)
            c.execute("INSERT INTO chunks(room,session,guest,logical,idx,size,sha,ext) VALUES(?,?,?,?,?,?,?,?)",
                      (room,session,guest,logical,idx,len(data),sha,ext))
            c.execute("UPDATE tracks SET updated=? WHERE room=? AND session=? AND guest=?", (time.time(),room,session,guest))
        return dict(ok=True, logical=logical, idx=idx, bytes=len(data), sha256=sha, duplicate=False)

    def chunk_path(self,room,guest,session,logical,idx,ext):
        prefix='chunk-' if logical=='main' else 'chunk-'+logical+'-'
        return self.dest(room,guest,session)/f"{prefix}{idx:06d}.{ext}"

    def manifest(self, room, guest, session, request: Request):
        token = self.guest(request,room,guest)
        t = self.track(room,guest,session,token["id"])
        with self.db() as c:
            rows = c.execute("SELECT logical,idx,size,sha,ext,attempts FROM chunks WHERE room=? AND session=? AND guest=? ORDER BY logical,idx", (room,session,guest)).fetchall()
        # Only acknowledge bytes that still exist and pass validation, not stale DB receipts.
        valid=[]
        for row in rows:
            path=self.chunk_path(room,guest,session,row['logical'],row['idx'],row['ext'])
            if path.exists() and path.stat().st_size==row['size'] and digest(path)==row['sha']:valid.append(dict(row))
        return dict(ok=True, expected=t["expected"],stream_expected=json.loads(t['stream_expected']) if t['stream_expected'] else None,
                    finalized=bool(t["finalized"]),chunks=valid,report=json.loads(t["report"]) if t["report"] else None)

    def build(self, room, guest, session, repair=False):
        return build_recording(self,room,guest,session,repair)

    def ffmpeg(self,args):
        try:
            result=subprocess.run([self.a["FFMPEG"],"-y","-nostdin","-v","error",*args],capture_output=True,timeout=1800)
        except (OSError,subprocess.TimeoutExpired):
            raise HTTPException(503,"Media processor unavailable or timed out")
        if result.returncode:
            raise HTTPException(422,"Media conversion failed; original chunks preserved")

    async def finish(self, room, guest, session, request: Request):
        with self.transfer(room, session):
            return await self._finish(room,guest,session,request)

    async def _finish(self, room, guest, session, request: Request):
        token=self.guest(request,room,guest)
        data=await self.payload(request)
        with self.lock:
            t=self.track(room,guest,session,token["id"])
            meta=json.loads(t['meta'])
            names=set(meta.get('streams',{'main':{}}))
            counts=data.get('expected_streams') if meta.get('streams') else {'main':data.get('expected_chunks')}
            if not isinstance(counts,dict) or set(counts)!=names:raise HTTPException(422,'ux.stream_manifest_invalid')
            counts={k:number(v,1,999999,'expected_chunks') for k,v in counts.items()}
            count=sum(counts.values())
            if t['finalized']:
                before=json.loads(t['stream_expected']) if t['stream_expected'] else {'main':t['expected']}
                if counts!=before:raise HTTPException(409,'ux.stream_manifest_conflict')
                self.enqueue_transcription(room,guest,session)
                return dict(ok=True,finalized=True,report=json.loads(t['report']))
            if t['stream_expected'] and json.loads(t['stream_expected'])!=counts:
                raise HTTPException(409,'ux.stream_manifest_conflict')
            with self.db() as c:
                for logical,n in counts.items():
                    got=c.execute('SELECT idx FROM chunks WHERE room=? AND session=? AND guest=? AND logical=? ORDER BY idx',(room,session,guest,logical)).fetchall()
                    if [r[0] for r in got]!=list(range(n)):
                        raise HTTPException(409,dict(reason='missing_chunks',logical=logical,expected=n,received=len(got)))
                c.execute('UPDATE tracks SET expected=?,stream_expected=?,interrupted=? WHERE room=? AND session=? AND guest=?',
                    (count,json.dumps(counts),int(bool(data.get('interrupted'))),room,session,guest))
        async with self.jobs:
            report=await asyncio.to_thread(self.build,room,guest,session)
        # Persist only a completed, assembled guest WAV; the separate worker handles network I/O.
        self.enqueue_transcription(room,guest,session)
        await self.a["_broadcast_host_status"](room)
        return dict(ok=True,finalized=True,report=report)

    def enqueue_transcription(self,room,guest,session):
        wav=self.dest(room,guest,session)/"full.wav"
        if not wav.is_file() or wav.is_symlink() or wav.stat().st_size<=44:
            raise RuntimeError("Finalized full.wav is missing or invalid; transcription was not queued")
        now = time.time()
        with self.lock, self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            tracks = c.execute('SELECT guest,meta,finalized FROM tracks WHERE room=? AND session=? ORDER BY guest',
                               (room,session)).fetchall()
            speakers = {t['guest']: tr.track_name(t['meta'],t['guest']) for t in tracks}
            if tr.source_mode(c,room,session) == tr.MIX:
                if not tracks or any(not t['finalized'] for t in tracks):
                    return  # Last finalization (including recovery) queues the complete mix.
                key, inputs, speaker = tr.MIX, list(speakers), None
            else:
                key, inputs, speaker = guest, [guest], speakers.get(guest)
            c.execute("""INSERT OR IGNORE INTO transcriptions
                      (room,session,guest,status,model,created,updated,inputs,speaker)
                      VALUES(?,?,?,'pending',?,?,?,?,?)""",
                      (room,session,key,self.whisper_model,now,now,json.dumps(inputs),speaker))

    def claim_transcription(self):
        now=time.time()
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute("SELECT room,session,guest,model,attempts,inputs,created FROM transcriptions WHERE status='pending' AND next_attempt<=? ORDER BY created LIMIT 1",
                          (now,)).fetchone()
            if not row:
                return None
            c.execute("UPDATE transcriptions SET status='processing',attempts=attempts+1,error=NULL,progress_percent=NULL,eta_seconds=NULL,updated=? WHERE room=? AND session=? AND guest=? AND status='pending'",
                      (now,row['room'],row['session'],row['guest']))
            return dict(dict(row), attempts=row['attempts']+1)

    def transcribe_wav(self,job):
        inputs = json.loads(job['inputs']) if job.get('inputs') else [job['guest']]
        paths = [self.dest(job['room'],g,job['session'])/'full.wav' for g in inputs]
        with tr.whisper_audio(self.a['FFMPEG'],paths) as wav:
            self.upload_speech(job,wav)

    def upload_speech(self,job,wav):
        parsed=urlsplit(self.whisper_url)
        if parsed.scheme not in ("http","https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise RuntimeError("WHISPER_SPRING_URL must be an HTTP(S) base URL without credentials, query or fragment")
        target=(parsed.path.rstrip("/")+"/api/transcription") or "/api/transcription"
        boundary="----OpenPodcast"+secrets.token_hex(18)
        head=(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"full.wav\"\r\n"
              "Content-Type: audio/wav\r\n\r\n").encode("ascii")
        tail=(f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{job['model']}"
              f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"responseFormat\"\r\n\r\njson"
              f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"stream\"\r\n\r\ntrue"
              f"\r\n--{boundary}--\r\n").encode("ascii")
        length=len(head)+wav.stat().st_size+len(tail)
        def body():
            yield head
            with wav.open("rb") as source:
                for block in iter(lambda:source.read(1024*1024),b""):
                    yield block
            yield tail
        connection_cls=http.client.HTTPSConnection if parsed.scheme=="https" else http.client.HTTPConnection
        conn=connection_cls(parsed.hostname,parsed.port,timeout=self.whisper_timeout)
        try:
            conn.request("POST",target,body=body(),headers={
                "Accept":"text/event-stream, application/json",
                "Content-Type":f"multipart/form-data; boundary={boundary}",
                "Content-Length":str(length),
                "Connection":"close",
            })
            response=conn.getresponse()
            def update(value):
                # Commit immediately; never hold a DB transaction across network reads.
                with self.db() as c:
                    changed=c.execute("""UPDATE transcriptions SET progress_percent=?,updated=?
                        WHERE room=? AND session=? AND guest=? AND created=? AND attempts=?
                        AND status='processing'""",(value,time.time(),job['room'],job['session'],
                        job['guest'],job['created'],job['attempts'])).rowcount
                    if not changed:
                        raise RuntimeError('Whisper Spring: obsolete transcription attempt')
            result=tr.read_speech(response,update)
            if not isinstance(result,dict) or not isinstance(result.get("text"),str) or not isinstance(result.get("segments"),list):
                raise RuntimeError("Whisper Spring returned JSON without a text string and segments array")
            if not all(isinstance(part,dict) for part in result['segments']):
                raise RuntimeError('Whisper Spring returned invalid segments')
            extra = tr.metrics(result)
            with self.db() as c:
                c.execute("""UPDATE transcriptions SET status='completed',text=?,segments=?,error=NULL,
                    next_attempt=0,updated=?,progress_percent=?,eta_seconds=?
                    WHERE room=? AND session=? AND guest=? AND created=? AND attempts=? AND status='processing'""",
                    (result['text'],json.dumps(result['segments'],ensure_ascii=False,allow_nan=False),time.time(),
                     extra.get('progress_percent'),extra.get('eta_seconds'),job['room'],job['session'],job['guest'],job['created'],job['attempts']))
        finally:
            conn.close()

    def transcribe_job(self,job):
        try:
            self.transcribe_wav(job)
        except Exception as exc:
            now=time.time()
            attempts=int(job.get("attempts",1))
            retry=attempts<3
            delay=min(60,10*(2**max(0,attempts-1)))
            message=(str(exc) or exc.__class__.__name__)[:1000]
            if not isinstance(exc, RuntimeError):
                message = 'Whisper Spring: ' + message
            with self.db() as c:
                c.execute("UPDATE transcriptions SET status=?,error=?,next_attempt=?,progress_percent=NULL,eta_seconds=NULL,updated=? WHERE room=? AND session=? AND guest=? AND created=? AND attempts=? AND status='processing'",
                          ("pending" if retry else "failed",message,now+delay if retry else 0,now,job["room"],job["session"],job["guest"],job["created"],attempts))

    async def transcription_worker(self):
        while True:
            try:
                job=self.claim_transcription()
                if job:
                    await asyncio.to_thread(self.transcribe_job,job)
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                self.a["_error_record"]("studio","Transcription worker failed; inspect Whisper Spring connectivity")
            await asyncio.sleep(2)

    def transcript_list(self,room:str,session:str,request:Request):
        role = self.role(request)
        self.require_session(room,session)
        with self.db() as c:
            c.execute('BEGIN')
            info = tr.snapshot(c,room,session)
        if role != 'admin':
            for item in info['entries']:
                item.pop('error',None)
        return JSONResponse(info,headers={'Cache-Control':'private, no-store'})

    def transcription_get(self,room,guest,session,request: Request):
        role = self.role(request)
        self.ident(room,guest,session)
        self.require_session(room,session)
        if guest=='combined':
            with self.db() as c:
                c.execute('BEGIN')
                result=tr.combine(tr.snapshot(c,room,session,True))
            if result is None:raise HTTPException(409,'ux.tr_no_timing')
            self.audit(role,'transcription.view',f'{room}/{session}')
            return JSONResponse(result,headers={'Cache-Control':'private, no-store'})
        with self.db() as c:
            row=c.execute('SELECT * FROM transcriptions WHERE room=? AND guest=? AND session=?',
                          (room,guest,session)).fetchone()
        if not row:
            raise HTTPException(404,'Transcription not found')
        self.audit(role,'transcription.view',f'{room}/{guest}/{session}')
        result=tr.projection(dict(row),True)
        if result['status']=='completed':
            formatted=tr.combine(dict(room=room,mode=result['mode'],entries=[result]))
            if formatted:result.update(formatted)
        if role != 'admin':
            result.pop('error',None)
        return JSONResponse(result,headers={'Cache-Control':'private, no-store'})

    async def transcription_retry(self,room,guest,session,request: Request):
        role=self.role(request,True)
        self.ident(room,guest,session)
        self.require_session(room,session)
        now=time.time()
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute("SELECT status FROM transcriptions WHERE room=? AND guest=? AND session=?",
                          (room,guest,session)).fetchone()
            if not row:
                raise HTTPException(404,"Transcription not found")
            if row["status"]!="failed":
                raise HTTPException(409,"Only failed transcriptions can be retried")
            c.execute("UPDATE transcriptions SET status='pending',attempts=0,next_attempt=0,error=NULL,progress_percent=NULL,eta_seconds=NULL,updated=? WHERE room=? AND guest=? AND session=?",
                      (now,room,guest,session))
        self.audit(role,"transcription.retry",f"{room}/{guest}/{session}")
        return {"ok":True}

    async def telemetry(self,room,guest,session,request: Request):
        t=self.guest(request,room,guest)
        self.track(room,guest,session,t["id"])
        p=await self.payload(request)
        allowed=("local_bytes","uploaded_bytes","backlog_bytes","retry_count","eta_s","peak_dbfs","clip_count","state")
        clean={k:p[k] for k in allowed if k in p and (isinstance(p[k],str) and len(p[k])<100 or isinstance(p[k],(float,int)) and math.isfinite(p[k]))}
        clean["events"]=[dict(type=str(e.get("type",""))[:50],at=e.get("at")) for e in p.get("events",[])[:200]]
        clean["seen_at"]=time.time()
        with self.db() as c:
            c.execute("UPDATE tracks SET telemetry=? WHERE room=? AND session=? AND guest=?",(json.dumps(clean),room,session,guest))
        return {"ok":True}

    def validate_categories(self, cats, minimum=1):
        if not isinstance(cats,list) or not minimum <= len(cats) <= 30:
            raise HTTPException(422, 'ux.category_invalid')
        result = {}
        for cat in cats:
            if not isinstance(cat,dict):
                raise HTTPException(422,'ux.category_invalid')
            key, label, color = (cat.get(k) for k in ('id','label','color'))
            if (isinstance(key,bool) or not isinstance(key,int) or not 1<=key<=9007199254740991 or key in result or
                not isinstance(label,str) or not 1 <= len(label.strip()) <= 100 or
                not isinstance(color,str) or not re.fullmatch(r'#[a-fA-F0-9]{6}',color)):
                raise HTTPException(422,'ux.category_invalid')
            result[key] = dict(id=key,label=label.strip(),color=color)
        return list(result.values())

    def categories(self, room):
        preset = self.a['_room_preset'](room) or {}
        overrides = preset.get('marker_categories',[])
        return list({item['id']:item for item in self.config['marker_categories'] + overrides}.values())

    def markers(self,room,session):
        rows=self.a["_marker_list"](room,session)
        with self.db() as c:
            extra={}
            for start in range(0, len(rows), 500):
                ids = [str(r["id"]) for r in rows[start:start+500]]
                sql = "SELECT * FROM marker_extra WHERE id IN (" + ",".join("?" for _ in ids) + ")"
                extra.update((str(r["id"]),dict(r)) for r in c.execute(sql, ids))
        category_labels={item['id']:item.get('label','Marker') for item in self.categories(room)}
        result=[]
        for row in rows:
            item=dict(row)
            if isinstance(item.get('kind'),str) and item['kind'].isdigit():item['kind']=int(item['kind'])
            item['kind_label']=category_labels.get(item.get('kind'),'Marker')
            item.update({k:v for k,v in extra.get(str(row['id']),{}).items() if k!='id'})
            result.append(item)
        return result

    def editor_catalog(self, room: str, request: Request):
        self.role(request)
        self.ident(room)
        with self.db() as c:
            takes = {r["session"]: r for r in c.execute(
                "SELECT session,title,deleted FROM takes WHERE room=?", (room,))}
        entries = []
        for item in self.a["_recording_catalog"](room):
            take = takes.get(item["session"])
            if take and take["deleted"]:
                continue
            entries.append(dict(item, title=take["title"] if take else ""))
        return {"ok": True, "recordings": entries}

    def editor_duration(self, room, session):
        self.take(room, session)  # checks identifiers and durable tombstones
        state = self.a["ROOMS"].get(room, {})
        if state.get("rec_session") == session and (state.get("rec_state") == "recording"
                or (state.get("command", {}).get("stop_at") or 0) > time.time()*1000):
            raise HTTPException(409, "ux.editor_pending")
        # Read headers only. MP3 padding is not part of the source timeline.
        duration = 0
        for _, path in self.a["_session_wavs"](room, session):
            try:
                with wave.open(str(path), "rb") as track:
                    duration = max(duration, round(1000*track.getnframes()/track.getframerate()))
            except (wave.Error, EOFError, OSError, ZeroDivisionError):
                continue
        if duration <= 0:
            raise HTTPException(409, "ux.editor_pending")
        return duration

    def editor_data(self, room: str, session: str, request: Request):
        self.role(request)
        duration = self.editor_duration(room, session)
        tracks=[]
        with self.db() as c:
            rows=c.execute('SELECT guest,meta,finalized FROM tracks WHERE room=? AND session=? ORDER BY guest',(room,session)).fetchall()
        for row in rows:
            path=self.dest(room,row['guest'],session)/'full.wav'
            if row['finalized'] and path.is_file() and not path.is_symlink():
                meta=json.loads(row['meta'] or '{}')
                locale=self.a['_global_locale']()
                fallback=self.a['_load_locale'](locale).get('host',{}).get('status_guest','Guest')
                tracks.append({'guest':row['guest'],'display_name':tr.track_name(meta,row['guest']) or fallback})
        return dict(ok=True, duration_ms=duration, markers=self.markers(room, session),
                    categories=self.categories(room), sharing=bool(self.config.get('share_links_enabled')),
                    share_tracks=tracks, providers={
                      'dropbox':bool(self.config['transfer_provider']=='dropbox' and os.getenv('DROPBOX_ACCESS_TOKEN')),
                      'google_drive':bool(self.config['transfer_provider']=='google_drive' and os.getenv('GOOGLE_DRIVE_ACCESS_TOKEN'))})

    def edit_timeline(self, room, session, method, p, role):
        with self.lock:
            duration = self.editor_duration(room, session)
            offset = p.get("offset_ms")
            note = p.get("note", "")
            if method != "DELETE" and (type(offset) is not int or not 0 <= offset <= duration
                                       or not isinstance(note, str) or len(note) > 200):
                raise HTTPException(422, "ux.editor_range")
            if method == "POST":
                kind = p.get("kind")
                if isinstance(kind,str) and kind.isdigit():kind=int(kind)
                if isinstance(kind,bool) or not isinstance(kind,int) or kind not in {x['id'] for x in self.categories(room)}:
                    raise HTTPException(422, "ux.editor_kind_error")
                mid = self.a["_marker_create"](room, session, kind, offset, note)["id"]
            else:
                mid = p.get("id")
                if isinstance(mid,bool) or not isinstance(mid,int) or mid < 1 or self.marker_locked(mid):
                    raise HTTPException(423, "ux.editor_locked")
                with self.a["_DB_LOCK"], self.a["_db_conn"]() as c:
                    # Optimistic concurrency: a stale tab must not undo someone else's edit.
                    where = " WHERE id=? AND room=? AND session=? AND offset_ms=? AND note=?"
                    args = (mid, room, session, p.get("previous_ms"), p.get("previous_note"))
                    if type(args[3]) is not int or not isinstance(args[4], str):
                        raise HTTPException(422, "ux.editor_conflict")
                    if method == "DELETE":
                        result = c.execute("DELETE FROM markers" + where, args)
                    else:
                        result = c.execute("UPDATE markers SET offset_ms=?,note=?" + where, (offset, note) + args)
                    if not result.rowcount:
                        raise HTTPException(409, "ux.editor_conflict")
                    c.commit()
                if method == "DELETE":
                    with self.db() as c:
                        c.execute("DELETE FROM marker_extra WHERE id=?", (mid,))
            self.audit(role, "timeline." + method.lower(), str(mid))
            return dict(ok=True, id=mid, markers=self.markers(room, session))

    def apply_timeline_markers_to_wavs(self, room: str, session: str):
        """Apply the latest committed session markers to all finalized guest WAVs."""
        list_wavs = self.a.get("_session_wavs")
        add_markers = self.a.get("_wav_add_markers")
        if not callable(list_wavs) or not callable(add_markers):
            return dict(found=0, updated=0, failed=1)
        # Serialize read-current-markers + file writes. If concurrent edits land,
        # the later waiter re-reads the database and leaves every WAV at latest state.
        with self.marker_wav_apply_lock:
            markers = self.markers(room, session)
            wavs = list_wavs(room, session)
            updated = failed = 0
            for guest, wav_path in wavs:
                try:
                    if add_markers(wav_path, markers):
                        updated += 1
                    else:
                        failed += 1
                except Exception as exc:
                    failed += 1
                    self.audit("server", "timeline.wav_marker_apply_failed",
                               f"{room}/{session}/{guest}", {"error": type(exc).__name__})
            return dict(found=len(wavs), updated=updated, failed=failed)

    async def editor_write(self, room: str, session: str, request: Request):
        role = self.role(request)
        payload = await self.payload(request)
        result = await asyncio.to_thread(self.edit_timeline, room, session, request.method, payload, role)
        try:
            wavs = await asyncio.to_thread(self.apply_timeline_markers_to_wavs, room, session)
            result["wav_status"] = ("partial" if wavs["failed"] else
                                    "updated" if wavs["found"] else "pending")
        except Exception as exc:
            self.audit("server", "timeline.wav_marker_apply_failed",
                       f"{room}/{session}", {"error": type(exc).__name__})
            result["wav_status"] = "error"
        await self.a["_broadcast_host_status"](room)
        return result

    def marker_locked(self,id_):
        with self.db() as c:
            row=c.execute("SELECT locked FROM marker_extra WHERE id=?",(id_,)).fetchone()
        return bool(row and row[0])

    async def marker_edit(self,id_,request: Request):
        role=self.role(request)
        if not isinstance(id_,str) or not id_.isdigit() or int(id_)<1:raise HTTPException(404,'Marker not found')
        id_=int(id_)
        p=await self.payload(request)
        with self.a["_db_conn"]() as c:
            m=c.execute("SELECT * FROM markers WHERE id=?",(id_,)).fetchone()
        if not m:
            raise HTTPException(404,"Marker not found")
        if self.a["_session_in_use"](m["room"],m["session"]) and any(k in p for k in ("locked","approved")):
            raise HTTPException(409,"Stop recording before approval/locking")
        if self.marker_locked(id_) and not (role=="admin" and p.get("locked") is False):
            raise HTTPException(423,"Marker locked")
        with self.lock,self.db() as c:
            row=c.execute("SELECT * FROM marker_extra WHERE id=?",(id_,)).fetchone()
            value=dict(row) if row else dict(id=id_,label="",color="#30a46c",locked=0,approved=0)
            for key in ("label","color","locked","approved"):
                if key in p:
                    value[key]=p[key]
            value["label"]=str(value["label"])[:200]
            if not re.fullmatch(r"#[0-9a-fA-F]{6}",str(value["color"])):
                raise HTTPException(422,"Invalid marker color")
            c.execute("INSERT OR REPLACE INTO marker_extra VALUES(?,?,?,?,?)",(id_,value["label"],value["color"],int(bool(value["locked"])),int(bool(value["approved"]))))
        self.audit(role,"marker.edit",str(id_))
        return {"ok":True}

    def marker_export_bytes(self,room,session,fmt):
        rows=self.markers(room,session)
        if fmt=="json":
            return json_bytes(rows),"application/json"
        if fmt=="csv":
            s=io.StringIO();w=csv.writer(s);w.writerow(["offset_ms","category","label","note","color","approved"])
            def cell(v):
                v=str(v)
                return "'"+v if v.startswith(("=","+","-","@","\t","\r")) else v
            for m in rows:
                w.writerow([m["offset_ms"],cell(m.get("kind_label") or m["kind"]),cell(m.get("label","")),cell(m.get("note","")),m.get("color",""),bool(m.get("approved"))])
            return ("\ufeff"+s.getvalue()).encode(),"text/csv"
        if fmt=="audacity":
            return "".join(f"{m['offset_ms']/1000:.3f}\t{m['offset_ms']/1000:.3f}\t{str(m.get('label') or m.get('note') or m.get('kind_label') or m['kind']).replace(chr(10),' ').replace(chr(9),' ')}\n" for m in rows).encode(),"text/plain"
        if fmt=="chapters":
            def esc(s):
                return re.sub(r"([\\=;#])",r"\\\1",str(s)).replace("\n"," ")
            with self.a["_db_conn"]() as c:
                t=c.execute("SELECT start_at,stop_at FROM recording_sessions WHERE room=? AND session=?",(room,session)).fetchone()
            end=max(0,t["stop_at"]-t["start_at"]) if t and t["stop_at"] and t["start_at"] else 0
            out=[";FFMETADATA1\n"]
            for i,m in enumerate(rows):
                stop=rows[i+1]["offset_ms"] if i+1<len(rows) else end
                if stop>m["offset_ms"]:
                    out.append(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={m['offset_ms']}\nEND={stop}\ntitle={esc(m.get('label') or m.get('note') or m.get('kind_label') or m['kind'])}\n")
            return "".join(out).encode(),"text/plain"
        raise HTTPException(422,"Unknown export format")

    def export_markers(self,room,session,request: Request,format: str="json"):
        self.role(request);self.ident(room,session)
        data,mime=self.marker_export_bytes(room,session,format)
        return Response(data,media_type=mime,headers={"Content-Disposition":f'attachment; filename="markers-{session}.{format if format in ("csv","json") else "txt"}"'})

    def overview(self,request: Request,room: str=""):
        self.role(request)
        if room:self.ident(room)
        with self.db() as c:
            takes=[dict(r) for r in c.execute("SELECT * FROM takes WHERE deleted=0 AND (?='' OR room=?) ORDER BY created DESC LIMIT 500",(room,room))]
            tracks=[dict(r) for r in c.execute("SELECT t.* FROM tracks t JOIN takes s ON s.room=t.room AND s.session=t.session WHERE s.deleted=0 AND (?='' OR t.room=?)",(room,room))]
        for s in takes:
            s["profile"]=json.loads(s["profile"])
            s["tracks"]=[]
            for t in tracks:
                if (t["room"],t["session"])==(s["room"],s["session"]):
                    s["tracks"].append(dict(guest=t["guest"],expected=t["expected"],finalized=bool(t["finalized"]),
                                            report=json.loads(t["report"]) if t["report"] else None,telemetry=json.loads(t["telemetry"])))
            states=[t["report"]["status"] if t["report"] else "incomplete" for t in s["tracks"]]
            s["status"]="incomplete" if not states or "incomplete" in states else "complete_with_warnings" if "complete_with_warnings" in states else "complete"
            # Offline invitees with no track are not silently reported as complete.
            s["markers"]=self.markers(s["room"],s["session"])
        return {"ok":True,"sessions":takes,"config":{k:self.config[k] for k in ("profiles","marker_categories","default_profile")}}

    async def session_edit(self,room,session,request: Request):
        role=self.role(request);self.take(room,session,create=True)
        p=await self.payload(request)
        fields={k:str(p[k])[:(4000 if k=="description" else 200)] for k in ("title","description","episode","editorial") if k in p}
        if fields.get("editorial","draft") not in ("draft","review","approved","published"):
            raise HTTPException(422,"Invalid editorial status")
        if fields:
            with self.db() as c:
                c.execute("UPDATE takes SET "+",".join(k+"=?" for k in fields)+" WHERE room=? AND session=?",(*fields.values(),room,session))
        self.audit(role,"session.edit",f"{room}/{session}")
        return {"ok":True}

    def recording_file(self,room,guest,session,filename,request: Request):
        self.role(request,True)
        t=self.track(room,guest,session)
        report=json.loads(t['report']) if t['report'] else {}
        if filename=='quality.json' and t['finalized']:pass
        elif filename not in report.get('files',{}):raise HTTPException(404)
        if not re.fullmatch(r'[a-zA-Z0-9_.-]+',filename):raise HTTPException(404)
        path=self.dest(room,guest,session)/filename
        if not path.is_file() or path.is_symlink():raise HTTPException(404)
        return FileResponse(path,filename=f'{room}_{guest}_{session}_{filename}')

    def package(self,room,session):
        with self.lock:
            take=self.take(room,session,create=True)
            if self.a["_session_in_use"](room,session):
                raise HTTPException(409,"Session still active")
            paths=[]
            root=self.uploads/room
            for guest in root.iterdir() if root.exists() else []:
                d=guest/session
                if not guest.is_dir() or not d.is_dir():continue
                for p in sorted(d.iterdir()):
                    if p.is_file() and not p.is_symlink() and not p.name.startswith("."):
                        paths.append((p,f"tracks/{guest.name}/{p.name}"))
            if not paths:raise HTTPException(404,"No recording data")
            folder=self.root/"exports";folder.mkdir(exist_ok=True)
            tmp=folder/(secrets.token_hex(12)+".zip")
            sums={}
            with zipfile.ZipFile(tmp,"w",zipfile.ZIP_STORED,allowZip64=True) as z:
                for p,name in paths:
                    sums[name]=digest(p);z.write(p,name)
                take["profile"]=json.loads(take["profile"])
                with self.db() as c:
                    c.execute('BEGIN')
                    take['transcription'],contents=tr.archive(tr.snapshot(c,room,session,True))
                contents['metadata.json']=json_bytes(take)
                for fmt in ("json","csv","audacity","chapters"):
                    contents["markers."+fmt]=self.marker_export_bytes(room,session,fmt)[0]
                mix=self.a["_ensure_session_mixdown"](room,session)
                if mix:
                    sums["mixdown.mp3"]=digest(mix);z.write(mix,"mixdown.mp3")
                for name,data in contents.items():
                    sums[name]=hashlib.sha256(data).hexdigest();z.writestr(name,data)
                z.writestr("SHA256SUMS", "".join(f"{sha}  {name}\n" for name,sha in sorted(sums.items())))
            sha=digest(tmp)
            self.audit("admin","session.export",f"{room}/{session}",dict(sha256=sha,bytes=tmp.stat().st_size))
            return tmp,sha

    async def external_archive(self,room,session,payload):
        kind=payload.get('kind','session_zip')
        if kind not in ('session_zip','tracks'):raise HTTPException(422,'ux.share_invalid')
        export_dir=self.root/'exports';export_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
        target=export_dir/('transfer-'+secrets.token_hex(12)+'.zip')
        if kind=='session_zip':
            source,_=await asyncio.to_thread(self.package,room,session)
            try:shutil.copyfile(source,target)
            except BaseException:target.unlink(missing_ok=True);raise
            finally:source.unlink(missing_ok=True)
            return target,f'{room}-session.zip'
        files=payload.get('files')
        if not isinstance(files,list) or not 1<=len(files)<=50:raise HTTPException(422,'ux.share_invalid')
        selected=[]
        for item in files:
            if not isinstance(item,dict):raise HTTPException(422,'ux.share_invalid')
            guest=item.get('guest');name=item.get('filename','full.wav')
            if not isinstance(guest,str) or not IDENT.fullmatch(guest) or name!='full.wav':raise HTTPException(422,'ux.share_invalid')
            track=self.track(room,guest,session)
            if not track.get('finalized'):raise HTTPException(409,'ux.share_not_ready')
            path=self.dest(room,guest,session)/'full.wav'
            if path.is_symlink() or not path.is_file():raise HTTPException(409,'ux.share_not_ready')
            meta=json.loads(track.get('meta') or '{}')
            display=' '.join(str(meta.get('display_name') or '').split()) or 'Guest'
            label=re.sub(r'[^\w .-]','_',display,flags=re.UNICODE).strip(' .')[:80] or 'Guest'
            selected.append((path,label))
        def write_zip():
            used=set()
            with zipfile.ZipFile(target,'w',zipfile.ZIP_DEFLATED,allowZip64=True) as z:
                for path,label in selected:
                    name=f'recordings/{room}-{label}.wav';n=2
                    while name in used:name=f'recordings/{room}-{label} ({n}).wav';n+=1
                    used.add(name);z.write(path,name)
        try:await asyncio.to_thread(write_zip)
        except BaseException:target.unlink(missing_ok=True);raise
        return target,f'{room}-recordings.zip'

    def upload_external(self,provider,path,filename):
        import urllib.parse
        token=os.getenv('DROPBOX_ACCESS_TOKEN' if provider=='dropbox' else 'GOOGLE_DRIVE_ACCESS_TOKEN','').strip()
        if not token:raise HTTPException(503,'ux.provider_unconfigured')
        size=Path(path).stat().st_size
        if size>100*1024*1024:raise HTTPException(413,'ux.provider_file_too_large')
        def send(conn,method,target,body,headers):
            conn.request(method,target,body=body,headers=headers)
            response=conn.getresponse();raw=response.read(2*1024*1024+1)
            if len(raw)>2*1024*1024:raise HTTPException(502,'ux.provider_response_invalid')
            if response.status<200 or response.status>=300:raise HTTPException(502,'ux.provider_upload_failed')
            try:return json.loads(raw.decode('utf-8')) if raw else {}
            except (UnicodeError,ValueError):raise HTTPException(502,'ux.provider_response_invalid') from None
        def file_body(prefix=b'',suffix=b''):
            yield prefix
            with Path(path).open('rb') as source:
                for block in iter(lambda:source.read(1024*1024),b''):yield block
            yield suffix
        try:
            if provider=='dropbox':
                remote=f'/OpenPodcast/{filename}'
                arg=json.dumps({'path':remote,'mode':'add','autorename':True,'mute':True,'strict_conflict':False},separators=(',',':'))
                conn=http.client.HTTPSConnection('content.dropboxapi.com',timeout=180)
                try:
                    body=file_body();result=send(conn,'POST','/2/files/upload',body,{
                      'Authorization':'Bearer '+token,'Dropbox-API-Arg':arg,'Content-Type':'application/octet-stream',
                      'Content-Length':str(size),'Connection':'close'})
                finally:conn.close()
                display_path=result.get('path_display')
                if not isinstance(display_path,str):raise HTTPException(502,'ux.provider_response_invalid')
                conn=http.client.HTTPSConnection('api.dropboxapi.com',timeout=30)
                try:
                    share_body=json.dumps({'path':display_path},separators=(',',':')).encode()
                    shared=send(conn,'POST','/2/sharing/create_shared_link_with_settings',
                      share_body,{'Authorization':'Bearer '+token,'Content-Type':'application/json',
                      'Content-Length':str(len(share_body)),'Connection':'close'})
                finally:conn.close()
                url=shared.get('url')
                if not isinstance(url,str) or not url.startswith('https://'):raise HTTPException(502,'ux.provider_response_invalid')
                return url
            if provider=='google_drive':
                boundary='----OpenPodcast'+secrets.token_hex(16)
                metadata=json.dumps({'name':filename,'mimeType':'application/zip'},separators=(',',':')).encode()
                prefix=(f'--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n'.encode()+metadata+
                        f'\r\n--{boundary}\r\nContent-Type: application/zip\r\n\r\n'.encode())
                suffix=f'\r\n--{boundary}--\r\n'.encode()
                conn=http.client.HTTPSConnection('www.googleapis.com',timeout=180)
                try:
                    query=urllib.parse.urlencode({'uploadType':'multipart','fields':'id,name,webViewLink'})
                    result=send(conn,'POST','/upload/drive/v3/files?'+query,file_body(prefix,suffix),{
                      'Authorization':'Bearer '+token,'Content-Type':f'multipart/related; boundary={boundary}',
                      'Content-Length':str(len(prefix)+size+len(suffix)),'Connection':'close'})
                finally:conn.close()
                file_id=result.get('id');url=result.get('webViewLink')
                if not isinstance(file_id,str):raise HTTPException(502,'ux.provider_response_invalid')
                # Explicit activation in Admin authorizes link-access for this export.
                conn=http.client.HTTPSConnection('www.googleapis.com',timeout=30)
                try:
                    permission_body=json.dumps({'type':'anyone','role':'reader'},separators=(',',':')).encode()
                    conn.request('POST','/drive/v3/files/'+urllib.parse.quote(file_id,safe='')+'/permissions',
                      permission_body,{'Authorization':'Bearer '+token,'Content-Type':'application/json',
                      'Content-Length':str(len(permission_body)),'Connection':'close'})
                    response=conn.getresponse();raw=response.read(1024*1024+1)
                    if response.status<200 or response.status>=300:raise HTTPException(502,'ux.provider_upload_failed')
                finally:conn.close()
                if not isinstance(url,str) or not url.startswith('https://'):raise HTTPException(502,'ux.provider_response_invalid')
                return url
        except HTTPException:raise
        except (OSError,TimeoutError,http.client.HTTPException) as exc:
            raise HTTPException(502,'ux.provider_upload_failed') from exc
        raise HTTPException(422,'ux.provider_unconfigured')

    async def provider_transfer(self,room,session,request: Request):
        actor=self.role(request)
        self.require_session(room,session)
        if self.busy(room,session):raise HTTPException(409,'ux.editor_pending')
        payload=await self.payload(request);provider=payload.get('provider')
        if provider not in ('dropbox','google_drive'):raise HTTPException(422,'ux.provider_unconfigured')
        if provider!=self.config['transfer_provider']:raise HTTPException(404,'ux.provider_disabled')
        env_key='DROPBOX_ACCESS_TOKEN' if provider=='dropbox' else 'GOOGLE_DRIVE_ACCESS_TOKEN'
        if not os.getenv(env_key):raise HTTPException(503,'ux.provider_unconfigured')
        archive,filename=await self.external_archive(room,session,payload)
        try:
            if archive.stat().st_size>100*1024*1024:raise HTTPException(413,'ux.provider_file_too_large')
            url=await asyncio.to_thread(self.upload_external,provider,archive,filename)
            self.audit(actor,'provider.transfer',f'{room}/{session}',{'provider':provider,'bytes':archive.stat().st_size})
            return {'ok':True,'provider':provider,'url':url,'filename':filename}
        finally:archive.unlink(missing_ok=True)

    async def create_share(self,room,session,request: Request):
        actor=self.role(request)
        self.require_session(room,session)
        if not self.config.get('share_links_enabled'):
            raise HTTPException(404,'ux.share_disabled')
        if self.busy(room,session):
            raise HTTPException(409,'ux.editor_pending')
        payload=await self.payload(request)
        kind=payload.get('kind','session_zip')
        if kind not in ('session_zip','tracks'):
            raise HTTPException(422,'ux.share_invalid')
        share_id=secrets.token_hex(16)
        token=secrets.token_urlsafe(32)
        token_hash=hashlib.sha256(token.encode('ascii')).hexdigest()
        directory=self.root/'shares'
        directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        if directory.is_symlink():raise HTTPException(500,'Share storage is unsafe')
        archive=directory/(share_id+'.zip')
        try:
            if kind=='session_zip':
                source, _ = await asyncio.to_thread(self.package,room,session)
                try: shutil.copyfile(source,archive)
                finally: source.unlink(missing_ok=True)
                filename=f'{room}-session.zip'
            else:
                files=payload.get('files')
                if not isinstance(files,list) or not 1<=len(files)<=50:
                    raise HTTPException(422,'ux.share_invalid')
                selected=[]
                for item in files:
                    if not isinstance(item,dict):raise HTTPException(422,'ux.share_invalid')
                    guest=item.get('guest');name=item.get('filename','full.wav')
                    if not isinstance(guest,str) or not IDENT.fullmatch(guest) or name!='full.wav':
                        raise HTTPException(422,'ux.share_invalid')
                    track=self.track(room,guest,session)
                    if not track or not track.get('finalized'):
                        raise HTTPException(409,'ux.share_not_ready')
                    path=self.dest(room,guest,session)/'full.wav'
                    if path.is_symlink() or not path.is_file():raise HTTPException(409,'ux.share_not_ready')
                    meta=json.loads(track.get('meta') or '{}')
                    label=' '.join(str(meta.get('display_name') or '').split()) or 'Gast'
                    safe_label=re.sub(r'[^\w .-]','_',label,flags=re.UNICODE).strip(' .')[:80] or 'Gast'
                    selected.append((guest,path,safe_label))
                with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED,allowZip64=True) as z:
                    used=set()
                    for guest,path,label in selected:
                        name=f'recordings/{label}.wav';n=2
                        while name in used:
                            name=f'recordings/{label} ({n}).wav';n+=1
                        used.add(name);z.write(path,name)
                filename=f'{room}-recordings.zip'
            if archive.is_symlink() or not archive.is_file():raise OSError('Share archive not created')
            expires=time.time()+int(self.config.get('share_link_ttl_hours',168))*3600
            with self.db() as c:
                c.execute('INSERT INTO share_links(id,token_hash,room,session,filename,created,expires,revoked) VALUES(?,?,?,?,?,?,?,0)',
                          (share_id,token_hash,room,session,filename,time.time(),expires))
            self.audit(actor,'share.create',f'{room}/{session}',{'kind':kind,'expires':int(expires)})
            return {'ok':True,'share_id':share_id,'url':'/s/'+token,'expires':expires,'filename':filename}
        except BaseException:
            archive.unlink(missing_ok=True)
            raise

    def unlink_share_archive(self,share_id):
        if not isinstance(share_id,str) or not re.fullmatch(r'[a-f0-9]{32}',share_id):return
        directory=self.root/'shares'
        if directory.is_symlink() or not directory.is_dir():return
        path=directory/(share_id+'.zip')
        if path.parent.resolve()==directory.resolve():path.unlink(missing_ok=True)

    def public_share(self,token: str):
        if not isinstance(token,str) or not re.fullmatch(r'[A-Za-z0-9_-]{40,64}',token):
            raise HTTPException(404,'Share link unavailable')
        digest_token=hashlib.sha256(token.encode('ascii')).hexdigest()
        with self.db() as c:
            row=c.execute('SELECT * FROM share_links WHERE token_hash=?',(digest_token,)).fetchone()
        if not row or row['revoked'] or row['expires']<=time.time():
            raise HTTPException(404,'Share link unavailable')
        share_dir=self.root/'shares'
        path=share_dir/(row['id']+'.zip')
        if share_dir.is_symlink() or path.is_symlink() or not path.is_file() or path.parent.resolve()!=share_dir.resolve():
            raise HTTPException(404,'Share link unavailable')
        return FileResponse(path,filename=row['filename'],media_type='application/zip',headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    async def revoke_share(self,room,session,share_id,request: Request):
        actor=self.role(request)
        self.ident(room,session)
        if not isinstance(share_id,str) or not re.fullmatch(r'[a-f0-9]{32}',share_id):raise HTTPException(404,'Share not found')
        with self.db() as c:
            row=c.execute('SELECT * FROM share_links WHERE id=? AND room=? AND session=?',(share_id,room,session)).fetchone()
            if not row:raise HTTPException(404,'Share not found')
            c.execute('UPDATE share_links SET revoked=1 WHERE id=?',(share_id,))
        self.unlink_share_archive(share_id)
        self.audit(actor,'share.revoke',f'{room}/{session}',{'share_id':share_id})
        return {'ok':True}

    async def export_session(self,room,session,request: Request):
        self.role(request,True)
        async with self.jobs:
            path,sha=await asyncio.to_thread(self.package,room,session)
        return FileResponse(path,filename=f"{room}-{session}.zip",headers={"X-Checksum-SHA256":sha},background=BackgroundTask(path.unlink,missing_ok=True))

    def delete_take(self,room,session,actor):
        self.ident(room,session)
        with self.lock:
            self.take(room,session,create=True)
            if self.busy(room,session):
                raise HTTPException(409,"Cannot delete an active or uploading session")
            # Durable tombstone is the atomic visibility/authorization boundary.
            # A crash during physical cleanup is completed by maintenance on restart.
            with self.db() as c:
                c.execute("UPDATE takes SET deleted=1 WHERE room=? AND session=?",(room,session))
            self.purge_take(room,session)
            self.audit(actor,"session.delete",f"{room}/{session}")

    def purge_take(self,room,session):
        self.ident(room,session)
        with self.db() as c:
            share_ids=[r['id'] for r in c.execute('SELECT id FROM share_links WHERE room=? AND session=?',(room,session))]
            c.execute('DELETE FROM share_links WHERE room=? AND session=?',(room,session))
        for share_id in share_ids:self.unlink_share_archive(share_id)
        root=self.uploads/room
        if root.is_symlink() or (self.root/'mixdowns'/room/session).resolve() != (self.root/'mixdowns'/room/session).absolute():
            raise OSError('Unsafe recording directory')
        for g in list(root.iterdir()) if root.exists() else []:
            d=g/session
            if g.is_symlink() or d.is_symlink():
                raise OSError('Unsafe track directory')
            if g.is_dir() and d.exists():shutil.rmtree(d)
        mix = self.a["_mixdown_path"](room,session)
        for file in (mix, mix.with_suffix('.ffmetadata'), mix.with_name('chapters.tmp.mp3')):
            file.unlink(missing_ok=True)
        with self.a["_db_conn"]() as c:
            ids=[str(r[0]) for r in c.execute("SELECT id FROM markers WHERE room=? AND session=?",(room,session))]
            for table in ("markers","recording_sessions","guest_logs","clip_events"):
                c.execute(f"DELETE FROM {table} WHERE room=? AND session=?",(room,session))
            c.commit()
        with self.db() as c:
            for id_ in ids:c.execute("DELETE FROM marker_extra WHERE id=?",(id_,))
            c.execute("DELETE FROM chunks WHERE room=? AND session=?",(room,session))
            c.execute("DELETE FROM transcriptions WHERE room=? AND session=?",(room,session))
            c.execute("DELETE FROM transcript_sources WHERE room=? AND session=?",(room,session))
            c.execute("DELETE FROM tracks WHERE room=? AND session=?",(room,session))
            c.execute("UPDATE takes SET title='',description='',episode='' WHERE room=? AND session=?",(room,session))

    async def action(self,room,session,action,request: Request):
        role=self.role(request,True);self.ident(room,session)
        self.take(room,session)
        if action=="delete":
            await asyncio.to_thread(self.delete_take,room,session,role)
        elif action in ("rebuild","mixdown"):
            if self.busy(room,session):raise HTTPException(409,"Session active or uploading")
            async with self.jobs:
                if action=="rebuild":
                    with self.db() as c: guests=[r[0] for r in c.execute("SELECT guest FROM tracks WHERE room=? AND session=?",(room,session))]
                    if not guests:raise HTTPException(404,"No manifested tracks")
                    for guest in guests:await asyncio.to_thread(self.build,room,guest,session,True)
                def mix():
                    with self.lock:return self.a["_ensure_session_mixdown"](room,session,force=True)
                path=await asyncio.to_thread(mix)
                if not path:raise HTTPException(422,"Mixdown failed; tracks preserved")
                if self.config["automatic_chapters"]:
                    chapter=path.with_suffix(".ffmetadata")
                    atomic_bytes(chapter,self.marker_export_bytes(room,session,"chapters")[0])
                    out=path.with_name("chapters.tmp.mp3")
                    await asyncio.to_thread(self.ffmpeg,["-i",str(path),"-i",str(chapter),"-map_metadata","1","-map_chapters","1","-codec","copy",str(out)])
                    os.replace(out,path)
                self.audit(role,"session."+action,f"{room}/{session}",dict(sha256=digest(path)))
        else:raise HTTPException(404,"Unknown action")
        return {"ok":True}

    def settings_get(self,request: Request):
        self.role(request,True)
        return {"ok":True,"config":dict(self.config, retention_days=self.a['_cfg_get']('recording_days'))}

    async def settings_set(self,request: Request):
        role=self.role(request,True);p=await self.payload(request)
        upload_keys=set(self.upload_policy())
        if set(p)-upload_keys and any(r.get("rec_state") == "recording" for r in self.a["ROOMS"].values()):
            raise HTTPException(409, "ux.recording_busy")
        cfg=json.loads(json.dumps(self.config))
        if any(k not in DEFAULTS for k in p):raise HTTPException(422,"Unknown setting")
        cfg.update(p)
        if 'retention_days' not in p:
            cfg['retention_days'] = self.a['_cfg_get']('recording_days')
        bounds=dict(retention_days=(0,3650),diagnostic_days=(1,365),share_link_ttl_hours=(1,720),max_guests=(1,100),max_duration_s=(60,86400),
                    max_chunk_bytes=(65536,268435456),max_track_bytes=(1048576,1099511627776),min_free_bytes=(0,1099511627776),
                    requests_per_minute=(30,10000),token_requests_per_minute=(30,10000),admission_minutes=(5,43200))
        for k,(lo,hi) in bounds.items():cfg[k]=number(cfg[k],lo,hi,k)
        try:
            for k,lo,hi in (("upload_kbps",32,100000),("upload_min_kbps",0,80000)):
                cfg[k]=number(cfg[k],lo,hi,k)
            for k in ("upload_throttle_enabled","pause_uploads_during_call","pause_uploads_during_recording"):
                if not isinstance(cfg[k],bool):raise ValueError(k)
        except (HTTPException,ValueError):
            raise HTTPException(422,"ux.upload_invalid_settings") from None
        if cfg["upload_throttle_enabled"] and not cfg["pause_uploads_during_call"] and cfg["upload_min_kbps"]*1.25>cfg["upload_kbps"]:
            raise HTTPException(422,"ux.upload_invalid_threshold")
        if cfg['transcription_mode'] not in ('tracks','mixdown'):
            raise HTTPException(422,'Invalid transcription mode')
        if cfg['transfer_provider'] not in ('off','dropbox','google_drive'):
            raise HTTPException(422,'ux.provider_unconfigured')
        for k in ("collect_device_metadata","automatic_chapters","show_markers","share_links_enabled"):
            if not isinstance(cfg[k],bool):raise HTTPException(422,f"{k}: boolean required")
        for k in ("consent_text","consent_text_en","privacy_policy","storage_region","backup_policy"):
            if not isinstance(cfg[k],str) or len(cfg[k])>12000:raise HTTPException(422,f"Invalid {k}")
        if not cfg["consent_text"].strip() or not cfg["consent_text_en"].strip():raise HTTPException(422,"ux.consent_empty")
        for k in ("consent_text","consent_text_en"):cfg[k]=cfg[k].strip()
        if not isinstance(cfg["profiles"],list) or not 1<=len(cfg["profiles"])<=20:raise HTTPException(422,"1..20 profiles required")
        ids=set()
        try:cfg['profiles']=[normalize_profile(pro) for pro in cfg['profiles']]
        except ValueError:raise HTTPException(422,'ux.profile_invalid') from None
        for pro in cfg['profiles']:
            self.ident(pro.get('id',''))
            if pro['id'] in ids:raise HTTPException(422,'ux.profile_invalid')
            ids.add(pro['id'])
            if not isinstance(pro.get('name'),str) or not 1<=len(pro['name'])<=100:raise HTTPException(422,'ux.profile_invalid')
        if cfg["default_profile"] not in ids:raise HTTPException(422,"Unknown default profile")
        cats=self.validate_categories(cfg['marker_categories'])
        cfg['marker_categories']=cats
        with self.lock,self.db() as c:
            if set(p)-upload_keys and any(r.get("rec_state") == "recording" for r in self.a["ROOMS"].values()):
                raise HTTPException(409, "ux.recording_busy")
            c.execute("INSERT OR REPLACE INTO settings VALUES(1,?)",(json.dumps(cfg),))
            if 'retention_days' in p:
                admin = self.a['_cfg_load']()
                admin['recording_days'] = cfg['retention_days']
                self.a['_cfg_save'](admin)
            self.config=cfg
            self.a["MARKER_KINDS"]=set(x["id"] for x in cats)
        self.audit(role,"settings.update",detail={"fields":list(p)})
        return {"ok":True,"config":cfg}

    def upload_policy(self):
        return {k:self.config[k] for k in ("upload_kbps","upload_min_kbps","upload_throttle_enabled",
                "pause_uploads_during_call","pause_uploads_during_recording")}

    def consent_policy(self,room):
        """A single authoritative localized text/digest snapshot for display and receipt."""
        config=self.config
        locale="en" if self.a["_room_locale"](room)=="en" else "de"
        text=config["consent_text_en" if locale=="en" else "consent_text"]
        return dict(consent_text=text,consent_locale=locale,consent_digest=hashlib.sha256(text.encode()).hexdigest())

    async def consent(self, room, request: Request):
        token = self.guest(request, room, admission=True)
        p = await self.payload(request)
        if p.get("accepted") is not True:
            raise HTTPException(422, "ux.consent_required")
        with self.lock,self.db() as c:
            policy=self.consent_policy(room)
            supplied=p.get("digest")
            if not isinstance(supplied,str) or not HASH.fullmatch(supplied) or not hmac.compare_digest(supplied,policy["consent_digest"]):
                raise HTTPException(409,"ux.consent_changed")
            c.execute("INSERT OR REPLACE INTO guest_consents VALUES(?,?,?,?)",
                      (token["id"], room, policy["consent_digest"], time.time()))
        return {"ok": True}

    def bootstrap(self,room,request: Request):
        token=self.guest(request,room,admission=True)
        r=self.a["ROOMS"].get(room,{})
        pro=self.profile(room)
        if r.get("rec_session") and r.get("rec_state")=="recording":
            t=self.take(room,r["rec_session"])
            if t:pro=json.loads(t["profile"])
        with self.lock:
            policy={k:self.config[k] for k in ("privacy_policy","retention_days","storage_region","backup_policy","collect_device_metadata","upload_kbps","pause_uploads_during_recording","max_duration_s")}
            policy['retention_days'] = self.a['_cfg_get']('recording_days')
            policy.update(self.upload_policy())
            policy.update(self.consent_policy(room))
        return dict(ok=True,guest="g_"+token["id"],profile=pro,policy=policy)


    def operations(self,request: Request):
        self.role(request,True)
        with self.db() as c:
            audit=[dict(r) for r in c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 200")]
            privacy=[dict(r) for r in c.execute("SELECT * FROM privacy_requests ORDER BY created DESC LIMIT 200")]
            failed=[dict(r) for r in c.execute("SELECT room,session,guest,updated FROM tracks WHERE finalized=0 AND updated<?",(time.time()-300,))]
        free=shutil.disk_usage(self.root).free
        return dict(ok=True,free_bytes=free,storage_alert=free<self.config["min_free_bytes"]*2,stalled_uploads=failed,audit=audit,privacy_requests=privacy,production=self.production)

    async def privacy_resolve(self,id_,request: Request):
        role=self.role(request,True);p=await self.payload(request)
        with self.db() as c:r=c.execute("SELECT * FROM privacy_requests WHERE id=?",(id_,)).fetchone()
        if not r:raise HTTPException(404,"Request not found")
        with self.db() as c:tracks=[dict(x) for x in c.execute("SELECT room,session,guest FROM tracks WHERE owner=?",(r["owner"],))]
        if r["kind"]=="delete":
            if p.get("confirm_delete_sessions") is not True:raise HTTPException(409,"Deletion includes shared mixes and full sessions; explicit approval required")
            sessions=sorted({(t["room"],t["session"]) for t in tracks})
            if any(self.busy(*s) for s in sessions):raise HTTPException(409,"A recording or upload is active")
            for room,s in sessions:await asyncio.to_thread(self.delete_take,room,s,role)
            self.revoke_guest_owner(r["owner"])
        else:
            # Admin downloads identified session packages and supplies them securely to requester.
            if p.get("delivered") is not True:
                return {"ok":True,"state":"awaiting_delivery","sessions":tracks}
        with self.db() as c:c.execute("UPDATE privacy_requests SET state='completed' WHERE id=?",(id_,))
        self.audit(role,"privacy.complete",id_)
        return {"ok":True}

    async def security_action(self,action,request: Request):
        self.role(request,True)
        if action not in ("invalidate","rotate"):raise HTTPException(404,"Unknown action")
        with self.lock:
            if action=="rotate":
                if os.getenv("SESSION_SECRET"):
                    raise HTTPException(409,"Externally managed secret: rotate in your secret manager and restart")
                directory=self.root/"secret-backups";directory.mkdir(mode=0o700,exist_ok=True);os.chmod(directory,0o700)
                backup=directory/(str(int(time.time()))+"-"+secrets.token_hex(4)+".key")
                atomic_bytes(backup,self.a["SESSION_SECRET"].encode());os.chmod(backup,0o600)
                value=secrets.token_urlsafe(48)
                atomic_bytes(self.root/"session_secret",value.encode());os.chmod(self.root/"session_secret",0o600)
                self.a["SESSION_SECRET"]=value
                self.a["_SIGNER"]=self.a["TimestampSigner"](value,salt="podcast-session")
            with self.db() as c:c.execute("UPDATE security SET epoch=? WHERE id=1",(secrets.token_hex(16),))
            # Sessions are opaque AuthStore records rather than role-signed cookies.
            self.a["AUTH"].revoke_all_sessions()
        self.audit("admin","security."+action)
        return {"ok":True,"reauthenticate":True}

    async def maintenance(self):
        last_cleanup=0
        while True:
            try:
                for room,r in list(self.a["ROOMS"].items()):
                    if r.get("rec_state")=="recording":
                        t=self.take(room,r["rec_session"])
                        pro=json.loads(t["profile"]) if t else self.profile(room)
                        deadline=r.get("rec_started_at",time.time()*1000)/1000+min(pro["max_duration_s"],self.config["max_duration_s"])
                        if time.time()>=deadline:
                            self.a["_apply_trigger"](room,"stop",force=True)
                            await self.a["_broadcast_guests"](room)
                    self.persist_room(room)
                if time.time()-last_cleanup>3600:
                    await asyncio.to_thread(self.cleanup)
                    last_cleanup=time.time()
            except Exception:
                self.a["_error_record"]("studio","Maintenance failed; inspect storage and database")
            await asyncio.sleep(5)

    def cleanup(self):
        with self.lock:
            now = time.time()
            recording_days = self.a['_cfg_get']('recording_days')
            if type(recording_days) is not int or not 0 <= recording_days <= 3650:
                recording_days = 0  # Invalid policy must never trigger destructive cleanup.
            chunk_hours = self.a['_cfg_get']('chunk_hours')
            if type(chunk_hours) is not int or not 1 <= chunk_hours <= 8760:
                chunk_hours = 72
            log_days = self.a['_cfg_get']('log_days')
            if type(log_days) is not int or not 0 <= log_days <= 3650:
                log_days = 0  # 0 means retention cleanup is disabled.
            with self.db() as c:
                deleted=[tuple(r) for r in c.execute("SELECT room,session FROM takes WHERE deleted=1")]
                stale=[tuple(r) for r in c.execute(
                    "SELECT room,session FROM takes WHERE deleted=0 AND created<?",
                    (now-recording_days*86400,))] if recording_days else []
                cutoff=now-self.config["diagnostic_days"]*86400
                c.execute("UPDATE tracks SET telemetry='{}' WHERE updated<?",(cutoff,))
                c.execute("DELETE FROM audit WHERE ts<?",(cutoff,))
                c.execute("DELETE FROM privacy_requests WHERE state='completed' AND created<?",(cutoff,))
                # Only stale, unfinalized chunks are purged; finalized source recordings remain intact.
                chunk_cutoff = now - chunk_hours * 3600
                chunks = [dict(r) for r in c.execute(
                    "SELECT ch.room,ch.session,ch.guest,ch.logical,ch.idx,ch.ext,t.finalized "
                    "FROM chunks ch LEFT JOIN tracks t "
                    "ON t.room=ch.room AND t.session=ch.session AND t.guest=ch.guest "
                    "WHERE COALESCE(t.finalized,0)=0")]
                expired_shares=[r['id'] for r in c.execute('SELECT id FROM share_links WHERE expires<? OR revoked=1',(now,))]
                c.execute('DELETE FROM share_links WHERE expires<? OR revoked=1',(now,))
            # Guest console logs are stored in tokens.db, not studio.sqlite3.
            if log_days:
                with self.a["_DB_LOCK"], self.a["_db_conn"]() as c:
                    c.execute("DELETE FROM guest_logs WHERE received_at<?",(now-log_days*86400,))
                    c.commit()
            for share_id in expired_shares:
                self.unlink_share_archive(share_id)
            for room,s in deleted:
                self.purge_take(room,s)
            for room,s in stale:
                if not self.busy(room,s):
                    self.delete_take(room,s,"retention")
            for row in chunks:
                room,session=row['room'],row['session']
                if self.busy(room,session):
                    continue
                try:
                    path=self.chunk_path(room,row['guest'],session,row['logical'],row['idx'],row['ext'])
                    if path.is_symlink():
                        continue
                    stat=path.stat(follow_symlinks=False)
                    if stat.st_mtime < chunk_cutoff and path.is_file():
                        path.unlink(missing_ok=True)
                except (OSError, HTTPException, ValueError):
                    continue
            for p in (self.root/"exports").glob("*.zip") if (self.root/"exports").exists() else []:
                if p.stat().st_mtime<now-86400:p.unlink(missing_ok=True)


class SecurityMiddleware:
    """ASGI origin, TLS, revocation, resource and tombstone enforcement."""
    def __init__(self, app, studio):self.app=app;self.s=studio
    async def __call__(self,scope,receive,send):
        if scope["type"] not in ("http","websocket"):return await self.app(scope,receive,send)
        s=self.s;headers=dict(scope.get("headers",[]));path=scope.get("path","");ws=scope["type"]=="websocket"
        async def deny(code,text):
            if ws:await send({"type":"websocket.close","code":4403})
            else:await JSONResponse({"detail":text},status_code=code)(scope,receive,send)
        if s.production and scope.get("scheme") not in ("https","wss"):
            return await deny(426,"HTTPS/WSS required")
        host=headers.get(b"host",b"").decode()
        origin=headers.get(b"origin",b"").decode()
        allowed=s.origins or {("https" if scope.get("scheme") in ("https","wss") else "http")+"://"+host}
        if origin and origin not in allowed and path != '/api/calls/webhook':return await deny(403,"Origin denied")
        if s.production and not s.origins:return await deny(503,"Configure STUDIO_ALLOWED_ORIGINS")
        if scope.get("method") in ("POST","PUT","PATCH","DELETE") and not origin and b"cookie" in headers and headers.get(b"sec-fetch-site")==b"cross-site":
            return await deny(403,"Cross-site write denied")
        try:
            s.rate_check("ip:"+str(scope.get("client",("unknown",))[0]),s.config["requests_per_minute"])
        except HTTPException as e:return await deny(e.status_code,e.detail)
        auth_role=None;token=None;value=""
        if ws:
            from http.cookies import SimpleCookie
            jar=SimpleCookie();jar.load(headers.get(b"cookie",b"").decode())
            cookie=jar.get(s.a["COOKIE_NAME"])
            if path.startswith("/ws/host/"):
                auth_role=s.a["_session_role"](cookie.value if cookie else "")
                if not auth_role:return await deny(401,"Authentication required")
            elif path.startswith("/ws/guest/"):
                q=parse_qs(scope.get("query_string",b"").decode());value=q.get("token",[""])[0]
                token=s.resolve_guest(value)
                parts=path.split("/")
                if value and (not token or token["room"]!=parts[-2] or parts[-1]!="g_"+token["id"]):return await deny(403,"Invalid guest identity")
                if not IDENT.fullmatch(parts[-2]) or not IDENT.fullmatch(parts[-1]):return await deny(403,"Invalid guest identity")
                guests=s.a["ROOMS"].get(parts[-2],{}).get("guests",{})
                active=sum(time.time()-g.get("last_seen",0)<120 for g in guests.values())
                if parts[-1] not in guests and active>=s.config["max_guests"]:return await deny(429,"Room full")
        # Restrict private media and reject deleted sessions.
        request=Request(scope) if not ws else None
        if not ws:
            if path.startswith(("/uploads/","/download/")):
                try:s.role(request,True)
                except HTTPException as e:return await deny(e.status_code,e.detail)
            parts=path.split("/")
            candidates=[]
            if len(parts)>=5 and parts[1] in ("download","uploads","meta","finish","upload"):
                candidates=[(parts[2],parts[4])]
            if len(parts)>=6 and parts[1:3]==["admin","preview"]:candidates=[(parts[3],parts[5])]
            if len(parts)>=5 and parts[1:3] in (["host","mixdown"],["admin","session-export"]):candidates=[(parts[3],parts[4])]
            for room,session in candidates:
                try:s.take(room,session)
                except HTTPException as e:return await deny(e.status_code,e.detail)
        original_receive=receive
        count=0;window=time.monotonic();body_bytes=0
        async def guarded_receive():
            nonlocal count,window,body_bytes,token,value
            msg=await original_receive()
            if msg["type"]=="http.request":
                body_bytes+=len(msg.get("body",b""))
                cap=s.config["max_chunk_bytes"] if path.startswith("/upload/") else 8*1024*1024
                if body_bytes>cap:raise HTTPException(413,"Request too large")
            if msg["type"]=="websocket.receive":
                size=len(msg.get("text","") or "")+len(msg.get("bytes",b"") or b"")
                if time.monotonic()-window>=1:window=time.monotonic();count=0
                count+=1
                if size>65536:
                    from starlette.websockets import WebSocketDisconnect
                    await send({'type':'websocket.close','code':4403});raise WebSocketDisconnect(4403)
                if path.startswith('/ws/guest/') and token is None:
                    try:
                        frame=json.loads(msg.get('text') or msg.get('bytes') or b'{}')
                        value=frame.get('token','') if frame.get('type')=='hello' else ''
                        token=s.resolve_guest(value)
                    except (ValueError,TypeError,AttributeError):token=None
                    if not token or token['room']!=path.split('/')[-2] or 'g_'+token['id']!=path.split('/')[-1]:
                        from starlette.websockets import WebSocketDisconnect
                        await send({'type':'websocket.close','code':4403});raise WebSocketDisconnect(4403)
                revoked=token and not s.resolve_guest(value)
                expired=auth_role and not s.a["_session_role"](cookie.value if cookie else "")
                if size>65536 or count>40 or revoked or expired:
                    from starlette.websockets import WebSocketDisconnect
                    await send({"type":"websocket.close","code":4403})
                    raise WebSocketDisconnect(4403)
            return msg
        async def guarded_send(msg):
            if msg["type"]=="http.response.start":
                h=list(msg.get("headers",[]))
                policy="default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'"
                extra = " ".join(getattr(s,"jitsi_connect_sources",[]))
                if extra: policy=policy.replace("connect-src 'self'", "connect-src 'self' "+extra)
                permissions = "camera=(self), microphone=(self), geolocation=()"
                # Delegate only to the selected HTTPS origin on call pages; never on Admin.
                public_origin = getattr(s, "jitsi_embed_origin", lambda: "")()
                sdk_url = getattr(s, "jitsi_sdk_url", lambda: public_origin + "/external_api.js")()
                if public_origin and path in ("/host", "/host.html", "/recorder.html"):
                    # MiroTalk embeds directly; do not authorize an unused remote SDK.
                    if sdk_url:policy = policy.replace("script-src 'self'", "script-src 'self' " + sdk_url)
                    policy += "; frame-src " + public_origin
                    permissions = 'camera=(self "' + public_origin + '"), microphone=(self "' + public_origin + '"), geolocation=()'
                else:
                    policy += "; frame-src 'none'"
                # Share HTML and its public image must be cacheable by social preview crawlers.
                cache_control = b"private, no-store"
                if scope.get('method') in ('GET', 'HEAD') and msg.get('status') == 200:
                    if path == '/share' or re.fullmatch(r'/share/theme/[a-z0-9_-]{2,40}', path):
                        cache_control = b'public, max-age=300'
                    elif path == '/branding/opengraph-image' or re.fullmatch(r'/branding/preset/[a-z0-9_-]{2,40}/opengraph-image', path):
                        cache_control = b'public, max-age=86400'
                h = [(key,val) for key,val in h if key.lower() != b"cache-control"]
                h.extend([(b"x-content-type-options",b"nosniff"),(b"referrer-policy",b"no-referrer"),(b"x-frame-options",b"SAMEORIGIN"),(b"content-security-policy",policy.encode()),(b"permissions-policy",permissions.encode()),(b"cache-control",cache_control)])
                if s.production:h.append((b"strict-transport-security",b"max-age=31536000"))
                for i,(key,val) in enumerate(h):
                    if key.lower()==b"set-cookie" and s.production and b"secure" not in val.lower():h[i]=(key,val+b"; Secure")
                msg=dict(msg,headers=h)
                if scope.get("method") in ("POST","PUT","PATCH","DELETE") and path.startswith(("/admin/","/host/","/rooms")) and msg["status"]<400:
                    s.audit("authenticated","http."+scope["method"],path)
            await send(msg)
        return await self.app(scope,guarded_receive,guarded_send)


def install(api):
    s=Studio(api);app=api["app"]
    resolve_token = api["_token_resolve"]
    def resolve_with_parent(value):
        token = resolve_token(value)
        return token if token and s.token_parent_valid(token) else None
    api["_token_resolve"] = resolve_with_parent
    original_trigger=api["_apply_trigger"]
    def trigger(room,action,issued_at=None,force=False):
        if action=="start":
            if shutil.disk_usage(s.root).free<s.config["min_free_bytes"]:
                return dict(ok=False,blocked=True,reason="storage_low",detail="Storage reserve reached",command=None)
            r=api["_room"](room)

        with s.lock:
            result=original_trigger(room,action,issued_at,force)
            if action=='start' and result.get('ok') and not result.get('duplicate'):
                mode = s.config['transcription_mode']
                sid = result['command']['session']
                with s.db() as db:
                    db.execute('INSERT OR IGNORE INTO transcript_sources VALUES(?,?,?)',(room,sid,mode))
        if result.get("ok"):
            cmd=result.get("command") or {}
            if cmd.get("session"):s.take(room,cmd["session"],create=True)
            s.persist_room(room)
            s.audit("host","recording."+action,room)
        return result
    api["_apply_trigger"]=trigger
    api["MARKER_KINDS"]=set(c["id"] for c in s.config["marker_categories"])
    app.add_middleware(SecurityMiddleware,studio=s)
    app.add_api_route("/upload/{room}/{guest}/{session}/{chunk}",s.upload,methods=["PUT"])
    app.add_api_route("/meta/{room}/{guest}/{session}",s.meta,methods=["POST"])
    app.add_api_route("/finish/{room}/{guest}/{session}",s.finish,methods=["POST"])
    app.add_api_route("/admin/session-export/{room}/{session}",s.export_session,methods=["GET"])
    app.add_api_route("/s/{token}",s.public_share,methods=["GET"])
    prefix="/api/studio"
    routes=[("/editor/{room}",s.editor_catalog,["GET"]),
            ("/editor/{room}/{session}",s.editor_data,["GET"]),
            ("/editor/{room}/{session}",s.editor_write,["POST","PATCH","DELETE"]),
            ("/file/{room}/{guest}/{session}/{filename}",s.recording_file,["GET"]),("/join/{room}",s.join_guest,["POST"]),("/consent/{room}",s.consent,["POST"]),("/bootstrap/{room}",s.bootstrap,["GET"]),("/manifest/{room}/{guest}/{session}",s.manifest,["GET"]),
            ("/telemetry/{room}/{guest}/{session}",s.telemetry,["POST"]),("/sessions",s.overview,["GET"]),
            ("/transcripts/{room}/{session}",s.transcript_list,["GET"]),
            ("/transcription/{room}/{guest}/{session}",s.transcription_get,["GET"]),
            ("/transcription/{room}/{guest}/{session}/retry",s.transcription_retry,["POST"]),
            ("/session/{room}/{session}",s.session_edit,["PATCH"]),("/session/{room}/{session}/{action}",s.action,["POST"]),
            ("/share/{room}/{session}",s.create_share,["POST"]),
            ("/share/{room}/{session}/{share_id}/revoke",s.revoke_share,["POST"]),
            ("/transfer/{room}/{session}",s.provider_transfer,["POST"]),
            ("/markers/{room}/{session}/export",s.export_markers,["GET"]),("/marker/{id_}",s.marker_edit,["PATCH"]),
            ("/settings",s.settings_get,["GET"]),("/settings",s.settings_set,["PUT"]),
            ("/privacy-request/{id_}",s.privacy_resolve,["POST"]),
            ("/operations",s.operations,["GET"]),("/security/{action}",s.security_action,["POST"])]
    for path,handler,methods in routes:app.add_api_route(prefix+path,handler,methods=methods)
    @app.get("/assets/{name}")
    def client_asset(name: str):
        if name not in ("audio-profiles.js", "recording-media.js", "recording-formats.js", "ux.js"):
            raise HTTPException(404)
        return FileResponse(api["BASE"]/name, media_type="application/javascript")
    async def startup():
        if s.production and not s.origins:
            raise RuntimeError("Production requires explicit allowed origins")
        s.task=asyncio.create_task(s.maintenance())
        s.transcription_task=asyncio.create_task(s.transcription_worker())
    async def shutdown():
        for task in (getattr(s,"task",None),getattr(s,"transcription_task",None)):
            if task:
                task.cancel()
                try:await task
                except asyncio.CancelledError:pass
    api["_register_lifecycle"](startup, shutdown)
    return s
