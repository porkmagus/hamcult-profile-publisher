import importlib.util
from pathlib import Path
import json
import hashlib
import tempfile
import types
import unittest
from unittest.mock import patch
import socket
import threading
from datetime import datetime, timezone, timedelta

spec=importlib.util.spec_from_file_location('publisher',Path(__file__).resolve().parents[1]/'profile_core.py')
p=importlib.util.module_from_spec(spec);spec.loader.exec_module(p)

class TestPublisher(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name);self.site=self.base/'site';self.site.mkdir();(self.site/'index.html').write_text('site');(self.site/'mods-profile.txt').write_text('12345,67890')
        self.mods=self.base/'game'/'ConanSandbox'/'Mods';self.mods.mkdir(parents=True)
        for id,name in [('12345','a.pak'),('67890','b.pak')]:
            folder=self.mods/id;folder.mkdir();(folder/name).write_bytes(name.encode())
        (self.mods/'modlist.txt').write_text('*12345\\a.pak\n*67890\\b.pak\n')
        self.o={'Id':'container','State':{'Running':True,'StartedAt':(datetime.now(timezone.utc)-timedelta(minutes=10)).isoformat(),'Health':{'Status':'healthy'}},'Config':{'Env':['MODS=12345,67890','ADMIN_PASSWORD=secret']},'Mounts':[{'Destination':p.MOUNT,'Source':str(self.base/'game')}]}
        self.args=types.SimpleNamespace(site=str(self.site),container='conan-exiles-enhanced',min_uptime=180,query=None)
    def test_startup_snapshot(self):
        dest=self.site/p.PROFILE
        with patch.object(p,'inspect',return_value=self.o),patch.object(p,'query',return_value=False):
            with self.assertRaises(p.Pending):p.run(self.args)
        self.assertFalse(dest.exists());self.assertTrue((self.site/'mods-profile.txt').exists())
        with patch.object(p,'inspect',return_value=self.o),patch.object(p,'query',return_value=True):
            self.assertIn('Published 2',p.run(self.args));old=dest.read_bytes();data=json.loads(old);self.assertEqual([x['id'] for x in data['mods']],['12345','67890']);self.assertEqual(data['mods'][0]['files'][0]['sha256'],hashlib.sha256(b'a.pak').hexdigest());self.assertNotIn(b'secret',old);self.assertFalse((self.site/'mods-profile.txt').exists())
            (self.mods/'12345'/'a.pak').write_bytes(b'new version')
            with patch.object(p,'capture',side_effect=AssertionError('must not scan again')),patch.object(p,'query',side_effect=AssertionError('must not query again')):
                self.assertIn('Already published',p.run(self.args))
            self.assertEqual(dest.read_bytes(),old)
            self.o['Id']='replacement';self.o['State']['Health']['Status']='starting'
            with self.assertRaises(p.Pending):p.run(self.args)
            self.assertEqual(dest.read_bytes(),old)
            self.o['State']['Health']['Status']='healthy';self.assertIn('Published 2',p.run(self.args));self.assertNotEqual(dest.read_bytes(),old)
    def test_wrong_order_and_missing_file(self):
        with patch.object(p,'inspect',return_value=self.o),patch.object(p,'query',return_value=True):
            (self.mods/'modlist.txt').write_text('*67890\\b.pak\n*12345\\a.pak\n')
            with self.assertRaises(p.Pending):p.run(self.args)
            (self.mods/'modlist.txt').write_text('*12345\\a.pak\n*67890\\b.pak\n');(self.mods/'12345'/'a.pak').unlink()
            with self.assertRaises(OSError):p.run(self.args)
        self.assertFalse((self.site/p.PROFILE).exists())
    def test_restarted_during_capture(self):
        new={**self.o,'Id':'replacement'}
        with patch.object(p,'inspect',side_effect=[self.o,new]),patch.object(p,'query',return_value=True):
            with self.assertRaises(p.Pending):p.run(self.args)
        self.assertFalse((self.site/p.PROFILE).exists())
    def test_explicit_mod_directory_with_unknown_mount(self):
        self.o['Mounts']=[]
        self.args.mods_dir=str(self.mods)
        with patch.object(p,'inspect',return_value=self.o),patch.object(p,'query',return_value=True):
            self.assertIn('Published 2',p.run(self.args))
        data=json.loads((self.site/p.PROFILE).read_text())
        self.assertEqual([m['id'] for m in data['mods']],['12345','67890'])
        self.assertEqual(data['mods'][1]['files'][0]['sha256'],hashlib.sha256(b'b.pak').hexdigest())

    def test_separate_modlist_path(self):
        separate=self.base/'authoritative.txt'
        (self.mods/'modlist.txt').rename(separate)
        self.args.mods_dir=str(self.mods)
        self.args.modlist_path=str(separate)
        with patch.object(p,'inspect',return_value=self.o),patch.object(p,'query',return_value=True):
            self.assertIn('Published 2',p.run(self.args))

    def test_explicit_path_does_not_fall_back(self):
        self.args.mods_dir=str(self.base/'missing')
        with patch.object(p,'inspect',return_value=self.o),patch.object(p,'query',return_value=True):
            with self.assertRaises(OSError):p.run(self.args)
        self.assertFalse((self.site/p.PROFILE).exists())

    def test_relative_paths_rejected(self):
        with self.assertRaises(ValueError):p.root(self.o,'relative/mods')
        with self.assertRaises(ValueError):p.capture(self.o,str(self.mods),'relative.txt')

    def test_query_challenge(self):
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
            s.bind(('127.0.0.1',0));s.settimeout(4);port=s.getsockname()[1];errors=[]
            def serve():
                try:
                    a,addr=s.recvfrom(1024);assert a==p.QUERY;s.sendto(b'\xff\xff\xff\xffA1234',addr);a,addr=s.recvfrom(1024);assert a==p.QUERY+b'1234';s.sendto(b'\xff\xff\xff\xffI\x11Test\x00Map\x00Folder\x00Game\x00',addr)
                except Exception as e:errors.append(e)
            th=threading.Thread(target=serve);th.start();self.assertTrue(p.query(self.o,f'127.0.0.1:{port}'));th.join();self.assertFalse(errors)

if __name__=='__main__':unittest.main()
