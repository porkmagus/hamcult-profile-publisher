"""Minimal fixed-target Docker inspection bridge. This process is host-trusted."""
import http.client
import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

TARGET = os.environ.get('CONTAINER_NAME', 'conan-exiles-enhanced')
MODS_KEY = os.environ.get('GAME_MODS_ENV', 'MODS')
PORT_KEY = os.environ.get('GAME_QUERY_ENV', 'QUERY_PORT')

class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect('/var/run/docker.sock')

def sanitize(obj):
    state = obj['State']
    safe = {k:state[k] for k in ('Running','Restarting','Paused','Dead','StartedAt') if k in state}
    if 'Health' in state:
        safe['Health'] = {'Status':state['Health']['Status']}
    env = obj.get('Config',{}).get('Env',[])
    values=[]
    for old,new in [(MODS_KEY,'MODS'),(PORT_KEY,'QUERY_PORT')]:
        values.extend(new+'='+v.split('=',1)[1] for v in env if v.startswith(old+'='))
    return {'Id':obj['Id'],'State':safe,'Config':{'Env':values}}

def snapshot():
    c=UnixHTTP('localhost', timeout=10)
    try:
        c.request('GET','/containers/'+quote(TARGET,safe='')+'/json')
        r=c.getresponse()
        if r.status==404: return None
        if r.status!=200: raise RuntimeError('Docker API unavailable')
        return sanitize(json.loads(r.read(8*1024*1024)))
    finally: c.close()

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path!='/snapshot': self.send_error(404); return
        try:
            data=json.dumps(snapshot()).encode()
        except Exception:
            self.send_error(503);return
        self.send_response(200); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    def log_message(self,*args): pass

if __name__=='__main__':
    ThreadingHTTPServer(('0.0.0.0',8080),Handler).serve_forever()
