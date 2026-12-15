"""Independent per-server profile publisher. No Docker socket access."""
import hashlib
import json
import os
import re
import subprocess
import time
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlencode
import profile_core as core


def setting(key, default=None):
    value=os.environ.get(key, default)
    if not value: raise ValueError('Missing setting: '+key)
    return value


def at_stage(stage, action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except core.Pending:
        raise
    except Exception as exc:
        exc.hamcult_stage = stage
        raise


def check_state():
    # Exercise real directory write access without changing published state.
    with tempfile.TemporaryFile(dir=setting('STATE_DIR', '/state')):
        pass


def failure_message(exc):
    stage = getattr(exc, 'hamcult_stage', 'configuration or validation')
    detail = type(exc).__name__
    if isinstance(exc, HTTPError):
        detail += f' (HTTP {exc.code})'
    elif isinstance(exc, URLError):
        reason = exc.reason
        detail += ' (' + type(reason).__name__
        if isinstance(getattr(reason, 'errno', None), int):
            detail += f', errno {reason.errno}'
        detail += ')'
    elif isinstance(exc, OSError) and isinstance(exc.errno, int):
        detail += f' (errno {exc.errno})'
    elif stage == 'FTPS upload' and isinstance(exc, RuntimeError):
        match = re.fullmatch(r'FTPS publication failed \(curl exit ([0-9]+)\)', str(exc))
        if match:
            detail += f' (curl exit {match.group(1)})'
    # Never emit raw exception messages, credentials, URLs, or HTTP bodies.
    return f'Publication failed at {stage}: {detail}'


def snapshot():
    with urlopen('http://observer:8080/snapshot',timeout=15) as r:
        return json.loads(r.read(1024*1024))


def observer_request(path, timeout=15):
    try:
        with urlopen('http://observer:8080' + path, timeout=timeout) as r:
            return json.loads(r.read(4 * 1024 * 1024))
    except HTTPError as exc:
        if exc.code == 409:
            # Observer only returns fixed, credential-free HTTP reason phrases.
            reason = exc.reason
            from observer import PENDING_REASONS
            if reason not in PENDING_REASONS:
                reason = 'Waiting for target or mod files to become stable'
            raise core.Pending(reason) from None
        raise


def capture_remote(key):
    data = observer_request('/capture', timeout=600)
    if data.get('startup') != key or not re.fullmatch(r'[0-9a-f]{32}', data.get('token', '')):
        raise core.Pending('Server changed during capture')
    return data['mods'], data['token']


def remote_valid(token):
    return observer_request('/validate/' + token, timeout=600).get('valid') is True


def password():
    path=os.environ.get('FTPS_PASSWORD_FILE')
    return Path(path).read_text().rstrip('\r\n') if path else setting('FTPS_PASSWORD')


def curl_quote(s):
    if any(ord(x)<32 or ord(x)==127 for x in s): raise ValueError('Invalid FTP credential')
    return '"'+s.replace('\\','\\\\').replace('"','\\"')+'"'


def upload(path, remote, host, port, user, secret):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.json',remote): raise ValueError('Invalid remote profile filename')
    if not re.fullmatch(r'[A-Za-z0-9.-]+',host) or not 1<=port<=65535: raise ValueError('Invalid FTP endpoint')
    tmp='hamcult-publish-'+uuid.uuid4().hex+'.tmp'
    config='user = '+curl_quote(user+':'+secret)+'\n'
    cmd=['curl','--disable','--config','-','--silent','--show-error','--fail','--ssl-reqd','--connect-timeout','15','--max-time','180','--upload-file',str(path),'--quote','-RNFR '+tmp,'--quote','-RNTO '+remote,f'ftp://{host}:{port}/{tmp}']
    result=subprocess.run(cmd,input=config,text=True,capture_output=True,timeout=190)
    if result.returncode: raise RuntimeError(f'FTPS publication failed (curl exit {result.returncode})')


def verify(url, payload):
    u=urlsplit(url)
    if u.scheme!='https' or not u.hostname or u.username or u.password or u.fragment: raise ValueError('Invalid public HTTPS URL')
    check=url+('&' if u.query else '?')+urlencode({'hamcult_verify':uuid.uuid4().hex})
    with urlopen(Request(check,headers={'Cache-Control':'no-cache','Accept-Encoding':'identity'}),timeout=30) as r:
        if urlsplit(r.geturl()).scheme!='https': raise RuntimeError('Public profile redirected to non-HTTPS')
        data=r.read(len(payload)+1)
    if data!=payload: raise RuntimeError('Public profile checksum mismatch')


PROFILES = {
    'conan-enhanced': ('enhanced', 'mods-profile.json'),
    'conan-legacy': ('legacy', 'mods-profile-legacy.json'),
}

def profile_settings(remote, public):
    profile = setting('PROFILE_ID', 'conan-enhanced')
    if profile not in PROFILES: raise ValueError('Unsupported profile')
    edition, filename = PROFILES[profile]
    u = urlsplit(public)
    # Allow separate test filenames, never another edition's live endpoint.
    other = PROFILES['conan-legacy' if edition == 'enhanced' else 'conan-enhanced'][1]
    if remote == other or u.path == '/'+other: raise ValueError('Cross-edition publication refused')
    if edition == 'legacy':
        if remote not in ('mods-profile-legacy.json','publisher-legacy-test.json'):
            raise ValueError('Use a dedicated Legacy profile filename')
        if u.scheme != 'https' or u.hostname != 'conan.hamcult.com' or u.path != '/'+remote or u.query or u.fragment:
            raise ValueError('Legacy profile must use its dedicated HTTPS endpoint')
    return profile, edition

def run_once():
    mods_dir=setting('HAMCULT_MODS_DIR','/game-mods')
    modlist=os.environ.get('HAMCULT_MODLIST_PATH') or None
    automatic = os.environ.get('CAPTURE_MODE') == 'observer'
    query = os.environ.get('QUERY_ADDRESS') or None
    min_up=int(setting('MIN_UPTIME','180'))
    if min_up<0: raise ValueError('Invalid minimum uptime')
    remote=setting('FTPS_REMOTE_FILE','mods-profile.json')
    public=setting('PUBLIC_PROFILE_URL','https://conan.hamcult.com/mods-profile.json')
    profile, edition = profile_settings(remote, public)
    allow_empty = edition == 'legacy'
    host=setting('FTPS_HOST','ftp.hamcult.com');port=int(setting('FTPS_PORT','21'));user=setting('FTPS_USERNAME','publisher@hamcult.com')
    site=Path(setting('STATE_DIR','/state'))
    statefile=site/'published.json'
    o=at_stage('observer snapshot', snapshot)
    if not core.eligible(o,min_up): raise core.Pending('Waiting for stable container startup')
    key=core.startup(o)
    server_name = os.environ.get('SERVER_NAME') or core.env(o, 'SERVER_NAME')
    if not server_name:
        if automatic:
            raise core.Pending('Target SERVER_NAME not available; set an override if necessary')
        server_name = 'HamCult Orgy Barn'
    if automatic and not query and not o.get('QueryEndpoints'):
        raise core.Pending('No reachable published IPv4 query mapping; set QUERY_ADDRESS if necessary')
    scope=hashlib.sha256(json.dumps([profile,host,port,user,remote,public,automatic,
        mods_dir if not automatic else None,modlist if not automatic else None,
        query or o.get('QueryEndpoints'),server_name]).encode()).hexdigest()
    try: old=json.loads(statefile.read_text())
    except (OSError,ValueError): old={}
    if isinstance(old,dict) and old.get('startup')==key and old.get('scope')==scope: return 'Already published this startup'
    if not core.query(o,query): raise core.Pending('Waiting for Conan game query response')
    if automatic:
        mods, token = at_stage('observer mod capture', capture_remote, key)
    else:
        mods, checked = at_stage('mod file capture', core.capture, o, mods_dir, modlist, allow_empty=allow_empty)

    def unchanged(now, final=False):
        if (not core.eligible(now, min_up) or core.startup(now) != key
                or core.ids(now, allow_empty=allow_empty) != core.ids(o, allow_empty=allow_empty)
                or (not query and now.get('QueryEndpoints') != o.get('QueryEndpoints'))
                or core.env(now, 'SERVER_NAME') != core.env(o, 'SERVER_NAME')
                or not core.query(now, query)):
            return False
        if automatic:
            return not final or at_stage('observer mod validation', remote_valid, token)
        return all(core.signature(p, allow_empty=allow_empty) == s for p, s in checked.items())

    now=at_stage('observer snapshot', snapshot)
    if not unchanged(now): raise core.Pending('Server or mod files changed during capture')
    payload={'schema':1,'appId':440900,'server':server_name,'startup':key,'publishedAt':datetime.now(timezone.utc).isoformat(),'mods':mods}
    if edition == 'legacy':
        payload.update(schema=2,game='conan-exiles',edition=edition,profileId=profile,adapter='conan-workshop')
    path=site/'candidate.json';at_stage('state candidate write', core.publish, path, payload)
    raw=at_stage('state candidate read', path.read_bytes)
    # Verify again just before the external upload; state is recorded only after HTTPS verification.
    now=at_stage('observer snapshot', snapshot)
    if not unchanged(now, final=True): raise core.Pending('Server or mod files changed before upload')
    if automatic:
        now=at_stage('observer snapshot', snapshot)
        if not unchanged(now): raise core.Pending('Server changed during final validation')
    at_stage('FTPS upload', upload, path, remote, host, port, user, at_stage('FTPS credentials', password))
    at_stage('public HTTPS verification', verify, public, raw)
    at_stage('published state write', core.publish, statefile, {'startup':key,'scope':scope,'sha256':hashlib.sha256(raw).hexdigest()})
    return f'Published {len(mods)} verified mods for this startup'


def main():
    interval=int(setting('POLL_INTERVAL','60'))
    if interval<10: raise ValueError('Polling interval must be at least 10 seconds')
    last=None
    checked=False
    while True:
        try:
            if not checked:
                at_stage('state write check', check_state)
                checked=True
            msg=run_once()
        except core.Pending as e: msg=str(e)
        except Exception as e: msg=failure_message(e)
        if msg!=last: print(msg,flush=True);last=msg
        time.sleep(interval)

if __name__=='__main__': main()
