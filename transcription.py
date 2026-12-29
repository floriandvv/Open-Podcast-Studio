"""Session-scoped transcription sources, temporary audio and export projections."""
import json
import math
import subprocess
import tempfile
import wave
from contextlib import contextmanager
from pathlib import Path

MIX = 'mixdown'  # Real studio tracks always use g_<owner>.


@contextmanager
def whisper_audio(ffmpeg, sources):
    if not sources or any(not p.is_file() or p.is_symlink() for p in sources):
        raise RuntimeError('Missing or unsafe source WAV')
    with tempfile.TemporaryDirectory(prefix='openpodcast-asr-') as folder:
        target = Path(folder) / 'speech.wav'
        args = [str(ffmpeg), '-nostdin', '-hide_banner', '-loglevel', 'error', '-xerror']
        for path in sources:
            args.extend(['-i', str(path)])
        if len(sources) > 1:
            pins = ''.join(f'[{i}:a:0]' for i in range(len(sources)))
            graph = f'{pins}amix=inputs={len(sources)}:duration=longest:dropout_transition=0:normalize=1[m]'
            args.extend(['-filter_complex', graph, '-map', '[m]'])
        else:
            args.extend(['-map', '0:a:0'])
        args.extend(['-vn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', '-f', 'wav', str(target)])
        try:
            proc = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=1800)
            if proc.returncode:
                raise RuntimeError('FFmpeg: cannot convert WAV to 16 kHz mono (exit %d)' % proc.returncode)
            with wave.open(str(target), 'rb') as f:
                if (f.getframerate(), f.getnchannels(), f.getsampwidth(), f.getcomptype()) != (16000, 1, 2, 'NONE') or not f.getnframes():
                    raise RuntimeError('FFmpeg: invalid or empty 16 kHz WAV')
        except (OSError, subprocess.TimeoutExpired, wave.Error, EOFError) as e:
            raise RuntimeError('FFmpeg conversion failed: ' + type(e).__name__) from e
        yield target


def metrics(data):
    out = {}
    for key, aliases in [('progress_percent', ('progress_percent', 'progressPercent', 'percent')),
                         ('eta_seconds', ('eta_seconds', 'etaSeconds', 'remainingSeconds'))]:
        for name in aliases:
            value = data.get(name)
            if type(value) in (float, int) and 0 <= value <= (100 if key == 'progress_percent' else 1e12) and math.isfinite(value):
                out[key] = value
                break
    return out


def source_mode(db, room, session):
    row = db.execute('SELECT mode FROM transcript_sources WHERE room=? AND session=?', (room, session)).fetchone()
    return row[0] if row else 'tracks'


def projection(row, full=False):
    item = {k: row[k] for k in ('room','session','guest','status','model','attempts','updated','error')}
    item.update(metrics(row))
    item['mode'] = 'mixdown' if row['guest'] == MIX else 'tracks'
    item['speaker'] = None if row['guest'] == MIX else speaker_name(row.get('speaker'),row['guest'])
    if full and row['status'] == 'completed':
        item.update(text=row['text'], segments=json.loads(row['segments'] or '[]'))
    return item


def snapshot(db, room, session, full=False):
    mode = source_mode(db, room, session)
    fields = '*' if full else 'room,session,guest,status,model,attempts,updated,error,speaker,progress_percent,eta_seconds'
    rows = db.execute(f'SELECT {fields} FROM transcriptions WHERE room=? AND session=? ORDER BY guest', (room, session))
    entries = [projection(dict(r), full) for r in rows]
    known = {r['guest'] for r in entries}
    tracks = db.execute('SELECT guest,meta,finalized FROM tracks WHERE room=? AND session=? ORDER BY guest', (room, session)).fetchall()
    by_guest = {t['guest']:t['meta'] for t in tracks}
    for row in entries:
        key=row['guest']
        if key!=MIX:
            row['speaker']=track_name(by_guest.get(key),key,row.get('speaker')) or 'Guest'
    waiting_mix = mode == MIX and bool(tracks) and any(not t['finalized'] for t in tracks)
    if waiting_mix and MIX not in known:
        entries.append(dict(room=room,session=session,mode=mode,guest=MIX,speaker=None,status='waiting'))
        known.add(MIX)
    for track in tracks:
        key = MIX if mode == MIX else track['guest']
        if key not in known:
            name = None if key == MIX else (track_name(track['meta'],key) or 'Guest')
            entries.append(dict(room=room,session=session,mode=mode,guest=key,speaker=name,status='not_requested'))
            known.add(key)
    return dict(room=room, session=session, mode=mode, entries=entries)


def speaker_name(label, key):
    value = ' '.join(str(label or '').split())
    return value if value and value != key else 'Guest'


def timestamp(seconds):
    h, ms = divmod(round(seconds*1000), 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f'{h:02}:{m:02}:{s:02}.{ms:03}'


def seconds(part, key):
    if key in part:
        v = part[key]
    else:
        ms = part.get(key+'_ms',part.get(key+'Ms'))
        if type(ms) not in (float,int): return None
        v = ms/1000
    return v if type(v) in (float,int) and 0 <= v < 10**9 and math.isfinite(v) else None


def combine(info):
    """full.wav is already session-aligned. Do not apply guest offsets twice."""
    entries = info['entries']
    if not entries or any(e['status']!='completed' for e in entries):return None
    mix = info['mode']==MIX
    parts=[]
    for e in entries:
        if (e['guest']==MIX)!=mix:return None
        speaker = None if mix else speaker_name(e.get('speaker'),e['guest'])
        old=len(parts)
        for part in e.get('segments',[]):
            start,end=seconds(part,'start'),seconds(part,'end')
            text=part.get('text')
            if not isinstance(text,str):return None
            if not text.strip():continue
            if start is None or end is None or end<=start:return None
            row=dict(start=start,end=end,text=' '.join(text.split()))
            if not mix:row['speaker']=speaker
            parts.append(row)
        if len(parts)==old and (e.get('text') or '').strip():return None
    parts.sort(key=lambda part:part['start'])
    lines=[('' if mix else part['speaker']+' ')+'['+timestamp(part['start'])+'] '+part['text'] for part in parts]
    return dict(room=info['room'],mode=info['mode'],status='completed',segments=parts,text='\n'.join(lines))


def archive(info):
    """Build human-readable transcript files without leaking internal session/guest IDs."""
    files = {}
    summary = {'room': info.get('room'), 'mode': info.get('mode'), 'entries': []}
    def emit(name, entry):
        files['transcripts/'+name+'.txt']=(entry['text']+'\n').encode()
        files['transcripts/'+name+'.json']=json.dumps(entry,ensure_ascii=False,indent=2).encode()
    import re
    room_slug=re.sub(r'[^\w -]','_',str(info.get('room') or 'Room'),flags=re.UNICODE).strip(' _-')[:80] or 'Room'
    used_names=set()
    for n,entry in enumerate(info['entries'],1):
        summary['entries'].append({k:v for k,v in entry.items()
                                   if k not in ('text','segments','error','guest','room','session')})
        if entry['status']!='completed':continue
        single=combine(dict(info,entries=[entry]))
        if single is None:
            single={'room':info.get('room'),'mode':entry.get('mode'),
                    'text':entry.get('text',''),'segments':entry.get('segments',[]),
                    'timing_available':False}
        if entry['guest']==MIX:
            emit(room_slug+'-mixdown',single)
        else:
            import re
            speaker=speaker_name(entry.get('speaker'),entry['guest'])
            single['speaker']=speaker
            slug=re.sub(r'[^\w -]','_',speaker,flags=re.UNICODE).strip(' _-')[:80] or 'Guest'
            name=slug; suffix=2
            while name.casefold() in used_names:
                name=f'{slug}-{suffix}';suffix+=1
            used_names.add(name.casefold())
            emit('tracks/'+room_slug+'-'+name,single)
    combined=combine(info)
    summary['combined_available']=combined is not None
    if combined is not None and info['mode']!=MIX:emit(room_slug+'-session',combined)
    files['transcripts/status.json']=json.dumps(summary,ensure_ascii=False,indent=2).encode()
    return summary,files


def track_name(meta, guest, *fallbacks):
    """Resolve only names belonging to this particular track, never a room-wide name."""
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = {}
    if not isinstance(meta, dict):
        meta = {}
    for value in [meta.get(k) for k in ('display_name','displayName','guest_name','name')] + list(fallbacks):
        if not isinstance(value, str):
            continue
        name = ' '.join(value.split())[:80]
        if name and name != guest and name.casefold() not in ('guest','gast','null','undefined'):
            return name
    return None


def dashboard(db, status, limit=100):
    """Return active work or failures only; completed jobs live in recordings/editor views."""
    if status not in ('active','pending','processing','failed'):
        raise ValueError('Unsupported transcription view')
    if status == 'active':
        state_filter = "t.status IN ('pending','processing')"
        params = (limit,)
    else:
        state_filter = 't.status=?'
        params = (status,limit)
    rows = db.execute(f"""SELECT t.room,t.guest,t.speaker,t.status,t.progress_percent,t.eta_seconds,t.updated,
                       t.error,k.meta FROM transcriptions t LEFT JOIN tracks k
                       ON (k.room,k.session,k.guest)=(t.room,t.session,t.guest)
                       LEFT JOIN takes a ON (a.room,a.session)=(t.room,t.session)
                       WHERE {state_filter} AND coalesce(a.deleted,0)=0 ORDER BY t.updated DESC LIMIT ?""", params)
    out=[]
    for row in rows:
        mix = row['guest']==MIX
        name = None if mix else track_name(row['meta'],row['guest'],row['speaker'])
        if row['status']=='failed':
            out.append(dict(ts=row['updated'],room=row['room'],source='Whisper Spring',
                            message=name or ('Mixdown' if mix else 'Transcription'),
                            detail=(row['error'] or 'Transcription failed')[:600]))
        else:
            out.append(dict(room=row['room'],speaker=name,mode=MIX if mix else 'tracks',
                            status=row['status'],updated=row['updated'],**metrics(dict(row))))
    return out


MAX_RESPONSE = 64*1024*1024


def sse_events(response):
    """Read complete SSE frames incrementally; never publish a partial frame."""
    total=0
    event='message'
    data=[]
    while True:
        raw=response.readline(min(MAX_RESPONSE-total, 1024*1024)+1)
        if not raw:
            if data or event!='message' or getattr(response,'length',None):
                raise RuntimeError('Whisper Spring: interrupted event stream')
            return
        total+=len(raw)
        if total>MAX_RESPONSE or len(raw)>1024*1024:
            raise RuntimeError('Whisper Spring: oversized event stream')
        if not raw.endswith(b'\n'):
            raise RuntimeError('Whisper Spring: incomplete event line')
        line=raw.decode('utf-8-sig').rstrip('\r\n')
        if not line:
            if data or event=='error':
                yield event, '\n'.join(data)
            event='message';data=[]
            continue
        key,_,value=line.partition(':')
        if key=='event':
            event=value.strip()
        elif key=='data':
            data.append(value.removeprefix(' '))


def read_speech(response, progress):
    """Whisper Spring emits millisecond segment times and closes the stream on success."""
    if not 200 <= response.status < 300:
        raise RuntimeError(f'Whisper Spring returned HTTP {response.status}')
    mime=(response.getheader('Content-Type') or '').split(';')[0].strip().lower()
    if mime!='text/event-stream':
        raw=response.read(MAX_RESPONSE+1)
        if len(raw)>MAX_RESPONSE:
            raise RuntimeError('Whisper response exceeded 64 MiB')
        return json.loads(raw.decode('utf-8-sig'))
    parts=[]; last=None; finished=False; started=False
    for event, data in sse_events(response):
        if event in ('error','failed','cancelled','canceled','aborted'):
            raise RuntimeError('Whisper Spring: transcription failed or cancelled')
        if event=='started':
            started=True
        elif event=='progress':
            try:
                value=json.loads(data).get('progress')
            except (ValueError,AttributeError):
                continue
            if type(value) in (int,float) and 0<=value<=100 and (last is None or value>last):
                progress(value)
                last=value
        elif event=='segment':
            item=json.loads(data)
            if not isinstance(item,dict) or not isinstance(item.get('text'),str):
                raise RuntimeError('Whisper Spring: invalid segment')
            start=item.get('start',item.get('startMs',item.get('start_ms')))
            end=item.get('end',item.get('endMs',item.get('end_ms')))
            if not all(type(t) in (int,float) and 0<=t<10**12 for t in (start,end)) or end<start:
                if not item['text'].strip():
                    continue
                raise RuntimeError('Whisper Spring: invalid segment time')
            if end==start:
                if not item['text'].strip():
                    continue
                # Preserve non-empty zero-duration words at their returned onset.
                # Spring reports milliseconds; a 1 ms interval keeps downstream
                # editors/exports valid without shifting adjacent segment starts.
                end=start+1
            parts.append(dict(start=start/1000,end=end/1000,text=item['text']))
        elif event in ('done','completed','complete'):
            finished=True
    # No final JSON event in Spring. Without a progress callback older servers
    # may only send started/segment; accept those only after clean HTTP EOF.
    if not finished and ((last is not None and last!=100) or (not parts and not (started and last==100))):
        raise RuntimeError('Whisper Spring: incomplete transcription stream')
    parts.sort(key=lambda p:p['start'])
    return dict(segments=parts,text=' '.join(p['text'].strip() for p in parts if p['text'].strip()))
