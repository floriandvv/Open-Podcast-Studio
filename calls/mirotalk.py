"""MiroTalk SFU direct-join adapter. Install alongside jitsi.py in calls/.

No Jitsi SDK assumptions: MiroTalk uses its documented /join URL. Optional
REST credentials are bound to CALL_PROVIDER_URL and remain on the application server.
"""
import json
import os
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, quote, urlencode, urlsplit


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class MiroTalk:
    def __init__(self, normalize_origin):
        self.normalize = normalize_origin
        value = os.getenv('CALL_PROVIDER_URL', '').strip()
        self.origin = normalize_origin(value) if value else ''
        self.api_key = os.getenv('CALL_PROVIDER_API_KEY', '').strip()
        self.username = os.getenv('CALL_PROVIDER_USERNAME', '').strip()
        self.password = os.getenv('CALL_PROVIDER_PASSWORD', '')

    def ready(self, selected_origin):
        if not selected_origin:
            return False
        if self.username or self.password:
            if not (self.username and self.password and self.api_key):
                return False
        if self.api_key:
            # Changing the Admin URL must never redirect a credential to another host.
            return bool(self.origin == selected_origin and
                        '\r' not in self.api_key and '\n' not in self.api_key)
        return True

    def api(self, method, path, body=None):
        if not self.api_key or not self.ready(self.origin):
            raise ValueError('MiroTalk REST configuration unavailable')
        req = urllib.request.Request(
            self.origin + '/api/v1' + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Authorization': self.api_key, 'Content-Type': 'application/json',
                     'Accept': 'application/json'})
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=8) as response:
            if not 200 <= response.status < 300:
                raise ValueError('MiroTalk REST request failed')
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError('MiroTalk REST response too large')
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('error') or data.get('success') is False:
            raise ValueError('Invalid MiroTalk REST response')
        return data

    def join_url(self, selected_origin, call, name, start_video=False):
        if not self.ready(selected_origin):
            raise ValueError('MiroTalk configuration unavailable')
        seconds = max(1, int(call['deadline'] - time.time()))
        duration = f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}'
        values = dict(room=call['conference'], roomPassword='0', name=name, avatar='0',
                      audio='1', video='1' if call['mode'] == 'video' and start_video else '0',
                      screen='0', chat='0', hide='0', notify='0', duration=duration)
        if self.api_key:
            payload = dict(room=call['conference'], roomPassword=False, name=name,
                           avatar=False, audio=True, video=values['video'] == '1',
                           screen=False, chat=False, hide=False, notify=False, duration=duration)
            if self.username:
                payload['token'] = dict(username=self.username, password=self.password,
                                        presenter=False, expire='120s')
            result = self.api('POST', '/join', payload)
            remote = result.get('join')
            if not isinstance(remote, str) or len(remote) > 16384:
                raise ValueError('Invalid MiroTalk join URL')
            url = urlsplit(remote)
            if (url.scheme != 'https' or url.username or url.password or url.fragment or
                    self.normalize('https://' + url.netloc) != selected_origin or url.path != '/join'):
                raise ValueError('Untrusted MiroTalk join URL')
            query = parse_qs(url.query)
            if query.get('room') != [call['conference']]:
                raise ValueError('Unexpected MiroTalk room')
            # Copy only the opaque join token, never arbitrary provider URL options.
            if self.username and not query.get('token'):
                raise ValueError('MiroTalk join token missing')
            if query.get('token'):
                if len(query['token']) != 1:
                    raise ValueError('Ambiguous MiroTalk token')
                values['token'] = query['token'][0]
        return selected_origin + '/join?' + urlencode(values)

    def close(self, conference):
        if not self.api_key:
            return False  # Embedded clients disconnect locally; no remote claim.
        try:
            data = self.api('DELETE', '/meeting/' + quote(conference, safe=''), {})
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                exc.close()
                return False  # Absent room or unsupported endpoint, not verified destruction.
            raise
        if data.get('success') is not True:
            raise ValueError('MiroTalk did not confirm closure')
        # The response confirms this instant, not revocation of previously copied links.
        return True
