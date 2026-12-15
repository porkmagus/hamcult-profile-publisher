"""Fixed-target Docker bridge. Host-trusted; no publication credentials."""
import http.client
import ipaddress
import json
import os
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote
import profile_core as core

TARGET = os.environ.get('CONTAINER_NAME', 'conan-exiles-enhanced')
MODS_KEY = os.environ.get('GAME_MODS_ENV', 'MODS')
PORT_KEY = os.environ.get('GAME_QUERY_ENV', 'QUERY_PORT')
CAPTURE_MODE = os.environ.get('CAPTURE_MODE', 'local')
PROFILE = os.environ.get('PROFILE_ID', 'conan-enhanced')
MODS_ROOT = Path(core.MOUNT) / 'ConanSandbox' / 'Mods'
LOCK = threading.Lock()
CAPTURE = None

# Only these fixed, credential-free reasons may be returned to the client.
PENDING_REASONS = frozenset({
    'Waiting for target container', 'Expected one server-files mount on the selected container',
    'Unsupported server-files mount', 'Observer server-files mount is not read-only',
    'Nested game mounts are unsupported', 'Game mount changed; recreate the publisher project',
    'Linked mod directory is unsupported', 'Automatic capture is not enabled',
    'Waiting for running game container', 'Linked modlist is unsupported',
    'Generated modlist does not match configured order (missing or multiple PAKs)',
    'Target changed during capture', 'Content changed during capture',
    'Cannot identify observer container',
})

def pending_reason(exc):
    reason = str(exc)
    return reason if reason in PENDING_REASONS else 'Target or files not ready'

class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect('/var/run/docker.sock')

def inspect_container(name):
    c = UnixHTTP('localhost', timeout=10)
    try:
        c.request('GET', '/containers/' + quote(name, safe='') + '/json')
        r = c.getresponse()
        if r.status == 404:
            return None
        if r.status != 200:
            raise RuntimeError('Docker API unavailable')
        return json.loads(r.read(8 * 1024 * 1024))
    finally:
        c.close()

def query_endpoints(obj, port):
    """Only the chosen target's published IPv4 UDP port; no guessed LAN IP."""
    if not 1 <= port <= 65535:
        raise ValueError('Invalid query port')
    if obj.get('HostConfig', {}).get('NetworkMode') == 'host':
        return [['host.docker.internal', port]]
    out = []
    for binding in (obj.get('NetworkSettings', {}).get('Ports') or {}).get(f'{port}/udp', []) or []:
        host = binding.get('HostIp', '')
        if host in ('', '0.0.0.0'):
            host = 'host.docker.internal'
        else:
            try:
                address = ipaddress.IPv4Address(host)
            except ipaddress.AddressValueError:
                continue
            if address.is_loopback:
                continue
        published = int(binding['HostPort'])
        if 1 <= published <= 65535 and [host, published] not in out:
            out.append([host, published])
    return out

def sanitize(obj):
    state = obj['State']
    safe = {k: state[k] for k in ('Running', 'Restarting', 'Paused', 'Dead', 'StartedAt') if k in state}
    if 'Health' in state:
        safe['Health'] = {'Status': state['Health']['Status']}
    env = obj.get('Config', {}).get('Env', [])
    values = []
    for old, new in [(MODS_KEY, 'MODS'), (PORT_KEY, 'QUERY_PORT'), ('SERVER_NAME', 'SERVER_NAME')]:
        values.extend(new + '=' + v.split('=', 1)[1] for v in env if v.startswith(old + '='))
    result = {'Id': obj['Id'], 'State': safe, 'Config': {'Env': values}}
    port = int(core.env(result, 'QUERY_PORT', '27015'))
    result['QueryEndpoints'] = query_endpoints(obj, port)
    return result

def snapshot():
    obj = inspect_container(TARGET)
    return sanitize(obj) if obj else None

def mount_identity(obj, require_read_only=False):
    if not obj:
        raise core.Pending('Waiting for target container')
    matches = [m for m in obj.get('Mounts', []) if m.get('Destination') == core.MOUNT]
    if len(matches) != 1:
        raise core.Pending('Expected one server-files mount on the selected container')
    m = matches[0]
    if m.get('Type') not in ('bind', 'volume') or not m.get('Source'):
        raise core.Pending('Unsupported server-files mount')
    if require_read_only and m.get('RW') is not False:
        raise core.Pending('Observer server-files mount is not read-only')
    if any(x.get('Destination', '').startswith(core.MOUNT + '/') for x in obj.get('Mounts', [])):
        raise core.Pending('Nested game mounts are unsupported')
    # Docker may omit Name on bind mounts or represent it as an empty string.
    # Only named volumes have a meaningful Name; the source path still must match.
    return (m['Type'], m['Source'], m.get('Name') or None if m['Type'] == 'volume' else None)

def mounted_target():
    raw = inspect_container(TARGET)
    expected = mount_identity(raw)
    # Docker's default hostname is the container ID. No caller-controlled selector.
    own = inspect_container(socket.gethostname())
    if not own:
        raise core.Pending('Cannot identify observer container')
    if mount_identity(own, require_read_only=True) != expected:
        raise core.Pending('Game mount changed; recreate the publisher project')
    if MODS_ROOT.resolve(strict=False) != MODS_ROOT:
        raise core.Pending('Linked mod directory is unsupported')
    return sanitize(raw), expected

def files_match(checked, allow_empty):
    try:
        return all(
            not os.path.lexists(p) if sig is None else
            (not p.is_symlink() and core.signature(p, allow_empty=allow_empty) == sig)
            for p, sig in checked.items()
        )
    except OSError:
        return False

def capture():
    global CAPTURE
    if CAPTURE_MODE != 'observer':
        raise core.Pending('Automatic capture is not enabled')
    with LOCK:
        CAPTURE = None
        obj, mount = mounted_target()
        if not core.eligible(obj, 0):
            raise core.Pending('Waiting for running game container')
        allow_empty = PROFILE == 'conan-legacy'
        ids = core.ids(obj, allow_empty=allow_empty)
        modlist = MODS_ROOT / 'modlist.txt'
        if modlist.is_symlink():
            raise core.Pending('Linked modlist is unsupported')
        # Current HamCult images remove a stale list when MODS is explicitly empty.
        if allow_empty and not ids and not os.path.lexists(modlist):
            mods, checked = [], {modlist: None}
        else:
            mods, checked = core.capture(obj, str(MODS_ROOT), allow_empty=allow_empty)
        now, now_mount = mounted_target()
        if (not core.eligible(now, 0) or core.startup(now) != core.startup(obj)
                or mount != now_mount or core.ids(now, allow_empty=allow_empty) != ids
                or not files_match(checked, allow_empty)):
            raise core.Pending('Target changed during capture')
        token = secrets.token_hex(16)
        CAPTURE = (token, time.monotonic(), core.startup(obj), mount, ids, checked, allow_empty)
        return {'token': token, 'startup': core.startup(obj), 'mods': mods}

def validate(token):
    if CAPTURE_MODE != 'observer':
        return False
    with LOCK:
        if CAPTURE is None:
            return False
        expected, timestamp, startup, mount, ids, checked, allow_empty = CAPTURE
        if token != expected or time.monotonic() - timestamp > 900:
            return False
        try:
            now, current_mount = mounted_target()
            return (core.eligible(now, 0) and core.startup(now) == startup
                    and current_mount == mount and core.ids(now, allow_empty=allow_empty) == ids
                    and files_match(checked, allow_empty))
        except (OSError, ValueError, core.Pending):
            return False

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            if self.path == '/snapshot':
                result = snapshot()
            elif self.path == '/capture':
                result = capture()
            elif self.path.startswith('/validate/') and len(self.path) == len('/validate/') + 32:
                result = {'valid': validate(self.path.removeprefix('/validate/'))}
            else:
                self.send_error(404)
                return
            data = json.dumps(result).encode()
        except core.Pending as exc:
            self.send_error(409, pending_reason(exc))
            return
        except Exception:
            self.send_error(503, 'Observer operation failed')
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def log_message(self, *args):
        pass

if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
