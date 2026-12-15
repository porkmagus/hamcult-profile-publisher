#!/usr/bin/env python3
"""Publish a content snapshot once per verified Conan container startup."""
import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import socket
import stat
import subprocess
import tempfile

DOCKER = '/usr/bin/docker'
MOUNT = '/home/steam/server-files'
PROFILE = 'mods-profile.json'
ID = re.compile(r'[0-9]{5,20}\Z')
PAK = re.compile(r'\*?([0-9]{5,20})[\\/]([^\\/:*?"<>|\x00\r\n]+\.pak)\Z', re.I)
QUERY = b'\xff\xff\xff\xffTSource Engine Query\x00'

class Pending(Exception): pass


def inspect(name):
    r = subprocess.run([DOCKER, 'inspect', '--type', 'container', name], capture_output=True, text=True, timeout=20)
    if r.returncode:
        if 'no such' in r.stderr.lower(): return None
        raise ValueError('Docker inspect failed')
    return json.loads(r.stdout)[0]


def startup(o):
    return o['Id'] + ':' + o['State']['StartedAt']


def eligible(o, min_uptime):
    if not o: return False
    s = o['State']
    if not s.get('Running') or s.get('Restarting') or s.get('Paused') or s.get('Dead'): return False
    if s.get('Health', {}).get('Status', 'healthy') != 'healthy': return False
    t = datetime.fromisoformat(s['StartedAt'].replace('Z', '+00:00'))
    return (datetime.now(timezone.utc) - t).total_seconds() >= min_uptime


def env(o, key, default=None):
    values = [x.split('=', 1)[1] for x in o['Config']['Env'] if x.startswith(key+'=')]
    if len(values)>1: raise ValueError('Duplicate environment setting '+key)
    return values[0] if values else default


def ids(o, allow_empty=False):
    raw = env(o, 'MODS', None)
    if allow_empty and raw is not None and not raw.strip(): return []
    v = (raw or '').split(',')
    v = [x.strip() for x in v]
    if not 1 <= len(v) <= 300 or any(not ID.fullmatch(x) for x in v) or len(set(v))!=len(v):
        raise ValueError('Invalid or duplicate MODS IDs')
    return v


def addresses(o, override):
    port = int(env(o, 'QUERY_PORT', '27015'))
    if not 1 <= port <= 65535: raise ValueError('Invalid query port')
    if override:
        host, sep, p = override.rpartition(':')
        if not sep or not host or not 1 <= int(p) <= 65535: raise ValueError('Use --query HOST:PORT')
        return [(host, int(p))]
    if 'QueryEndpoints' in o:
        return [(host, int(port)) for host, port in o['QueryEndpoints']]
    n = o.get('NetworkSettings', {})
    out = [(a['IPAddress'], port) for a in n.get('Networks', {}).values() if a.get('IPAddress')]
    if o.get('HostConfig', {}).get('NetworkMode') == 'host': out.append(('127.0.0.1', port))
    for p in (n.get('Ports') or {}).get(f'{port}/udp', []) or []:
        h = p['HostIp']; out.append(('127.0.0.1' if h in ('0.0.0.0','::','') else h, int(p['HostPort'])))
    return list(dict.fromkeys(out))


def query(o, override):
    # Only an actual game-server A2S_INFO reply qualifies, never container uptime alone.
    for host, port in addresses(o, override):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(2.5); s.connect((host,port)); s.send(QUERY); r = s.recv(65535)
                if r.startswith(b'\xff\xff\xff\xffA') and len(r)>=9:
                    s.send(QUERY+r[5:9]); r=s.recv(65535)
                if r.startswith(b'\xff\xff\xff\xffI') and len(r)>12 and r[6:].count(b'\x00')>=4: return True
        except OSError: pass
    return False


def root(o, mods_dir=None):
    if mods_dir:
        path = Path(mods_dir)
        if not path.is_absolute(): raise ValueError('Mods directory must be an absolute path')
        path = path.resolve(strict=True)
        if not path.is_dir(): raise ValueError('Mods directory is not a directory')
        return path
    mounts = [m['Source'] for m in o['Mounts'] if m['Destination']==MOUNT]
    if len(mounts)!=1: raise ValueError('Expected one server-files mount at '+MOUNT)
    return Path(mounts[0]).resolve(strict=True) / 'ConanSandbox' / 'Mods'


def signature(path, allow_empty=False):
    s=path.stat()
    if not stat.S_ISREG(s.st_mode) or (not allow_empty and not s.st_size): raise ValueError('Empty or invalid content: '+path.name)
    return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)


def fingerprint(path, base, checked):
    if path.is_symlink() or not path.resolve(strict=True).is_relative_to(base.resolve(strict=True)):
        raise ValueError('Content outside mod folder')
    before=signature(path); h=hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''): h.update(block)
    if signature(path)!=before: raise Pending('Content changed during capture')
    checked[path]=before
    return {'name':path.name,'size':before[2],'sha256':h.hexdigest()}


def modlist_path(base, override=None):
    path = Path(override) if override else base / 'modlist.txt'
    if not path.is_absolute(): raise ValueError('Modlist path must be an absolute path')
    return path


def capture(o, mods_dir=None, modlist_override=None, allow_empty=False):
    base=root(o, mods_dir); modlist=modlist_path(base, modlist_override); before=signature(modlist, allow_empty=allow_empty)
    raw=modlist.read_text(encoding='utf-8-sig'); pairs=[]
    for line in raw.splitlines():
        if not line.strip(): continue
        m=PAK.fullmatch(line.strip())
        if not m: raise ValueError('Unexpected generated modlist entry')
        pairs.append(m.groups())
    if [id for id,_ in pairs]!=ids(o, allow_empty=allow_empty):
        raise Pending('Generated modlist does not match configured order (missing or multiple PAKs)')
    checked={modlist:before}; mods=[]
    for id,name in pairs:
        folder=base/id; pak=folder/name
        if folder.is_symlink(): raise ValueError('Linked Workshop folder')
        files=[fingerprint(pak,base,checked)]
        for ext in ('.ucas','.utoc'):
            companion=pak.with_suffix(ext)
            if companion.exists(): files.append(fingerprint(companion,base,checked))
        mods.append({'id':id,'pak':name,'files':files})
    return mods,checked


def publish(dest, payload):
    fd,name=tempfile.mkstemp(prefix='.mods-profile-',dir=dest.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(payload,f,indent=2,ensure_ascii=False); f.write('\n'); f.flush(); os.fsync(f.fileno())
        os.chmod(name,0o644); os.replace(name,dest)
    finally:
        if os.path.exists(name): os.unlink(name)


def run(args):
    site=Path(args.site).resolve(strict=True)
    if not (site/'index.html').is_file(): raise ValueError('Website index.html missing')
    dest=site/PROFILE
    o=inspect(args.container)
    if not eligible(o,args.min_uptime): raise Pending('Waiting for stable container startup')
    key=startup(o)
    try:
        old=json.loads(dest.read_text())
    except (OSError,ValueError): old={}
    if isinstance(old,dict) and old.get('schema')==1 and old.get('startup')==key and old.get('mods'):
        # No query, file scans, hashing, or rewrites once this startup has been captured.
        (site/'mods-profile.txt').unlink(missing_ok=True)
        return 'Already published this startup'
    if not query(o,args.query): raise Pending('Waiting for Conan game query response')
    mods,checked=capture(o,getattr(args,'mods_dir',None),getattr(args,'modlist_path',None))
    now=inspect(args.container)
    if not eligible(now,args.min_uptime) or startup(now)!=key or not query(now,args.query): raise Pending('Server restarted or stopped responding during capture')
    if any(signature(p)!=s for p,s in checked.items()): raise Pending('Server mod files changed during capture')
    payload={'schema':1,'appId':440900,'server':'HamCult Orgy Barn','startup':key,'publishedAt':datetime.now(timezone.utc).isoformat(),'mods':mods}
    publish(dest,payload)
    (site/'mods-profile.txt').unlink(missing_ok=True)
    return f'Published {len(mods)} verified mods for this startup'


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--container',default='conan-exiles-enhanced');p.add_argument('--site',default='/opt/hamcult-conan-web/site');p.add_argument('--min-uptime',type=int,default=180);p.add_argument('--query',help='Optional IPv4 host:port override for A2S probe');p.add_argument('--check-only',action='store_true',help='Inspect readiness and modlist location without publishing or hashing')
    p.add_argument('--mods-dir',default=os.environ.get('HAMCULT_MODS_DIR') or None,help='Absolute directory containing Workshop ID folders; defaults to original mount discovery')
    p.add_argument('--modlist-path',default=os.environ.get('HAMCULT_MODLIST_PATH') or None,help='Absolute path to generated modlist; defaults to modlist.txt inside mods directory')
    a=p.parse_args()
    if not a.container or a.container.startswith('-') or a.min_uptime<0:p.error('Invalid configuration')
    try:
        if a.check_only:
            o=inspect(a.container)
            if not eligible(o,a.min_uptime): raise Pending('Container not yet eligible')
            print('Server modlist:',modlist_path(root(o,a.mods_dir),a.modlist_path));print('Configured mod count:',len(ids(o)));print('Query ready:',query(o,a.query));return
        msg=run(a)
        if msg!='Already published this startup': print(msg)
    except Pending as e: print(str(e))
    except (OSError,ValueError,KeyError,TypeError,IndexError,subprocess.TimeoutExpired) as e:
        # Do not print raw inspect data, which may include credentials.
        p.exit(1,f'Profile publish failed: {type(e).__name__}: {e}\n')

if __name__=='__main__': main()
