"""Fixed-target Docker bridge. Host-trusted; no publication credentials."""
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import secrets
import socket
import threading
import time
import tarfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import PurePosixPath
from urllib.parse import quote
import profile_core as core

TARGET = os.environ.get('CONTAINER_NAME', 'conan-exiles-enhanced')
MODS_KEY = os.environ.get('GAME_MODS_ENV', 'MODS')
PORT_KEY = os.environ.get('GAME_QUERY_ENV', 'QUERY_PORT')
CAPTURE_MODE = os.environ.get('CAPTURE_MODE', 'local')
PROFILE = os.environ.get('PROFILE_ID', 'conan-enhanced')
MODS_ROOT = PurePosixPath(core.MOUNT) / 'ConanSandbox' / 'Mods'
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
    'Cannot identify observer container', 'Missing mod file',
    'Unexpected archive entry', 'Mod file changed during capture',
    'Linked or non-directory game path', 'Linked or non-regular game file',
    'Modlist exceeds size limit', 'Empty mod file',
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

def archive_request(container_id, path, method):
    # Internal callers use only a fixed mod root, validated Workshop IDs, and PAK
    # basenames from the server's own modlist. No path is accepted from HTTP clients.
    if not isinstance(path, PurePosixPath) or '..' in path.parts or not (
            path == MODS_ROOT.parent or path == MODS_ROOT or MODS_ROOT in path.parents):
        raise ValueError('Invalid internal archive path')
    connection = UnixHTTP('localhost', timeout=60)
    try:
        connection.request(method, '/containers/' + quote(container_id, safe='') +
                           '/archive?path=' + quote(str(path), safe=''))
        response = connection.getresponse()
        if response.status == 404:
            connection.close()
            return None, None, None
        if response.status != 200:
            raise RuntimeError('Docker archive unavailable')
        header = response.getheader('X-Docker-Container-Path-Stat')
        meta = json.loads(base64.b64decode(header, validate=True))
        return connection, response, meta
    except Exception:
        connection.close()
        raise

def archive_stat(container_id, path):
    conn, response, meta = archive_request(container_id, path, 'HEAD')
    if conn:
        conn.close()
    return meta

def require_directory(container_id, path, missing_ok=False):
    meta = archive_stat(container_id, path)
    if meta is None and missing_ok:
        return False
    # Go os.FileMode: ModeDir is 1<<31, ModeSymlink is 1<<27;
    # exclude any additional type bits and link targets.
    if meta is None or int(meta['mode']) & 0xfff80000 != 1 << 31 or meta.get('linkTarget'):
        raise core.Pending('Linked or non-directory game path')
    return True

def file_meta(meta, allow_empty):
    if meta is None:
        raise core.Pending('Missing mod file')
    if int(meta['mode']) & 0xfff80000 or meta.get('linkTarget'):
        raise core.Pending('Linked or non-regular game file')
    size = int(meta['size'])
    if size < 0 or (not allow_empty and size == 0):
        raise core.Pending('Empty mod file')
    return size, meta['mtime'], int(meta['mode'])

def read_file(container_id, path, *, optional=False, keep=False, allow_empty=False):
    before = archive_stat(container_id, path)
    if before is None and optional:
        return None, None
    signature = file_meta(before, allow_empty)
    if keep and signature[0] > 1024 * 1024:
        raise core.Pending('Modlist exceeds size limit')
    conn, response, header = archive_request(container_id, path, 'GET')
    if not conn:
        raise core.Pending('Missing mod file')
    h = hashlib.sha256()
    chunks = []
    try:
        if file_meta(header, allow_empty) != signature:
            raise core.Pending('Mod file changed during capture')
        with tarfile.open(fileobj=response, mode='r|') as archive:
            member = archive.next()
            if (member is None or not member.isfile() or member.name != path.name
                    or member.size != signature[0]):
                raise core.Pending('Unexpected archive entry')
            stream = archive.extractfile(member)
            remaining = member.size
            while remaining:
                block = stream.read(min(1024 * 1024, remaining))
                if not block:
                    raise core.Pending('Mod file changed during capture')
                h.update(block)
                if keep:
                    chunks.append(block)
                remaining -= len(block)
            if archive.next() is not None:
                raise core.Pending('Unexpected archive entry')
    finally:
        conn.close()
    after = archive_stat(container_id, path)
    if file_meta(after, allow_empty) != signature:
        raise core.Pending('Mod file changed during capture')
    return {'name': path.name, 'size': signature[0], 'sha256': h.hexdigest()}, b''.join(chunks) if keep else None

def archive_capture(obj, allow_empty):
    container_id = obj['Id']
    ids = core.ids(obj, allow_empty=allow_empty)
    require_directory(container_id, MODS_ROOT.parent)
    if not require_directory(container_id, MODS_ROOT, missing_ok=allow_empty and not ids):
        return [], None
    manifest, raw = read_file(container_id, MODS_ROOT / 'modlist.txt', optional=allow_empty and not ids,
                              keep=True, allow_empty=allow_empty)
    if manifest is None:
        return [], None
    pairs = []
    for line in raw.decode('utf-8-sig').splitlines():
        if not line.strip():
            continue
        match = core.PAK.fullmatch(line.strip())
        if not match:
            raise ValueError('Unexpected generated modlist entry')
        pairs.append(match.groups())
    if [mod_id for mod_id, _ in pairs] != ids:
        raise core.Pending('Generated modlist does not match configured order (missing or multiple PAKs)')
    mods = []
    for mod_id, name in pairs:
        folder = MODS_ROOT / mod_id
        require_directory(container_id, folder)
        pak = folder / name
        file, _ = read_file(container_id, pak)
        files = [file]
        for ext in ('.ucas', '.utoc'):
            companion, _ = read_file(container_id, pak.with_suffix(ext), optional=True)
            if companion is not None:
                files.append(companion)
        mods.append({'id': mod_id, 'pak': name, 'files': files})
    return mods, manifest

def target():
    raw = inspect_container(TARGET)
    mount = mount_identity(raw)
    return sanitize(raw), mount

def same_target(obj, mount, ids, allow_empty):
    now, current_mount = target()
    return (core.eligible(now, 0) and core.startup(now) == core.startup(obj)
            and current_mount == mount and core.ids(now, allow_empty=allow_empty) == ids)

def capture():
    global CAPTURE
    if CAPTURE_MODE != 'observer':
        raise core.Pending('Automatic capture is not enabled')
    with LOCK:
        CAPTURE = None
        obj, mount = target()
        if not core.eligible(obj, 0):
            raise core.Pending('Waiting for running game container')
        allow_empty = PROFILE == 'conan-legacy'
        ids = core.ids(obj, allow_empty=allow_empty)
        mods, manifest = archive_capture(obj, allow_empty)
        if not same_target(obj, mount, ids, allow_empty):
            raise core.Pending('Target changed during capture')
        token = secrets.token_hex(16)
        CAPTURE = (token, time.monotonic(), obj, mount, ids, allow_empty, mods, manifest)
        return {'token': token, 'startup': core.startup(obj), 'mods': mods}

def validate(token):
    if CAPTURE_MODE != 'observer':
        return False
    with LOCK:
        if CAPTURE is None:
            return False
        expected, timestamp, obj, mount, ids, allow_empty, mods, manifest = CAPTURE
        if token != expected or time.monotonic() - timestamp > 900:
            return False
        try:
            if not same_target(obj, mount, ids, allow_empty):
                return False
            # Docker archive metadata does not include inode/ctime. Re-read the
            # content before upload instead of trusting timestamps alone.
            current = archive_capture(obj, allow_empty)
            return current == (mods, manifest) and same_target(obj, mount, ids, allow_empty)
        except (OSError, ValueError, core.Pending, tarfile.TarError):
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
