import json
import os
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
import subprocess
from urllib.error import HTTPError, URLError
import publisher as p
import observer

class ContainerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name); self.state=root/'state';self.state.mkdir();self.mods=root/'mods';self.mods.mkdir()
        (self.mods/'12345').mkdir();(self.mods/'12345'/'a.pak').write_bytes(b'content');(self.mods/'modlist.txt').write_text('*12345\\a.pak\n')
        self.obj={'Id':'id1','State':{'Running':True,'StartedAt':(datetime.now(timezone.utc)-timedelta(minutes=10)).isoformat(),'Health':{'Status':'healthy'}},'Config':{'Env':['MODS=12345','QUERY_PORT=27015','ADMIN_PASSWORD=secret']}}
        env=patch.dict(os.environ,{'STATE_DIR':str(self.state),'HAMCULT_MODS_DIR':str(self.mods),'HAMCULT_MODLIST_PATH':str(self.mods/'modlist.txt'),'FTPS_PASSWORD':'fake_secret','FTPS_PASSWORD_FILE':''});env.start();self.addCleanup(env.stop)
        snap=patch.object(p,'snapshot',return_value=self.obj);self.snap=snap.start();self.addCleanup(snap.stop)
        q=patch.object(p.core,'query',return_value=True);q.start();self.addCleanup(q.stop)
    def test_sanitized(self):
        safe=observer.sanitize(self.obj);self.assertNotIn('secret',json.dumps(safe));self.assertEqual(safe['Config']['Env'],['MODS=12345','QUERY_PORT=27015'])
    def test_success_and_once(self):
        with patch.object(p,'upload') as up,patch.object(p,'verify') as v:
            self.assertIn('Published 1',p.run_once());self.assertIn('Already published',p.run_once());up.assert_called_once();v.assert_called_once()
            data=json.loads((self.state/'candidate.json').read_text());self.assertEqual(data['schema'],1);self.assertEqual(data['appId'],440900);self.assertEqual(data['mods'][0]['id'],'12345');self.assertNotIn('secret',json.dumps(data))
            self.obj['Id']='id2';self.assertIn('Published 1',p.run_once());self.assertEqual(up.call_count,2)
    def test_legacy_and_vanilla(self):
        with patch.dict(os.environ,{'PROFILE_ID':'conan-legacy','FTPS_REMOTE_FILE':'mods-profile-legacy.json','PUBLIC_PROFILE_URL':'https://conan.hamcult.com/mods-profile-legacy.json'}),patch.object(p,'upload') as up,patch.object(p,'verify'):
            self.assertIn('Published 1',p.run_once())
            data=json.loads((self.state/'candidate.json').read_text())
            self.assertEqual((data['schema'],data['edition'],data['profileId'],data['adapter']),(2,'legacy','conan-legacy','conan-workshop'))
            self.obj['Id']='vanilla';self.obj['Config']['Env']=['MODS=','QUERY_PORT=27015']
            (self.mods/'modlist.txt').write_bytes(b'')
            self.assertIn('Published 0',p.run_once())
            self.assertEqual(json.loads((self.state/'candidate.json').read_text())['mods'],[])
            self.obj['Id']='missing';self.obj['Config']['Env']=['QUERY_PORT=27015']
            with self.assertRaises(ValueError):p.run_once()
            self.assertEqual(up.call_count,2)
    def test_cross_edition_refused(self):
        with patch.dict(os.environ,{'PROFILE_ID':'conan-legacy'}),patch.object(p,'upload') as up:
            with self.assertRaises(ValueError):p.run_once()
            up.assert_not_called()
    def test_failed_verification_retries(self):
        with patch.object(p,'upload') as up,patch.object(p,'verify',side_effect=[RuntimeError('mismatch'),None]):
            with self.assertRaises(RuntimeError):p.run_once()
            self.assertFalse((self.state/'published.json').exists());self.assertIn('Published 1',p.run_once());self.assertEqual(up.call_count,2)
    def test_failed_upload_never_marks_success(self):
        with patch.object(p,'upload',side_effect=RuntimeError('failed')),patch.object(p,'verify') as v:
            with self.assertRaises(RuntimeError):p.run_once()
            self.assertFalse((self.state/'published.json').exists());v.assert_not_called()
    def test_restart_before_upload(self):
        changed={**self.obj,'Id':'id2'};self.snap.side_effect=[self.obj,self.obj,changed]
        with patch.object(p,'upload') as up:
            with self.assertRaises(p.core.Pending):p.run_once()
            up.assert_not_called()
    def test_curl_command_safe(self):
        with patch.object(p.subprocess,'run',return_value=subprocess.CompletedProcess([],0)) as cmd:
            p.upload(self.state/'candidate.json','mods-profile.json','ftp.hamcult.com',21,'publisher@hamcult.com','a"\\password')
            args,kw=cmd.call_args;joined=' '.join(args[0]);self.assertNotIn('password',joined);self.assertIn('--ssl-reqd',joined);self.assertIn('-RNTO mods-profile.json',joined);self.assertIn('user = ',kw['input']);self.assertNotIn('--insecure',joined)
    def test_state_preflight_preserves_existing_files(self):
        existing=self.state/'published.json'
        existing.write_text('original')
        p.check_state()
        self.assertEqual(existing.read_text(), 'original')
        self.assertEqual(list(self.state.iterdir()), [existing])
    def test_permission_failure_is_stage_specific(self):
        with patch.object(p.tempfile, 'TemporaryFile', side_effect=PermissionError(13, 'private detail')):
            with self.assertRaises(PermissionError) as err:
                p.at_stage('state write check', p.check_state)
        self.assertEqual(p.failure_message(err.exception), 'Publication failed at state write check: PermissionError (errno 13)')
    def test_observer_and_public_errors_are_distinct_and_safe(self):
        for stage, exc, expected in [
            ('observer snapshot', URLError(ConnectionRefusedError(111, 'private URL')), 'URLError (ConnectionRefusedError, errno 111)'),
            ('public HTTPS verification', HTTPError('https://private', 404, 'private body', None, None), 'HTTPError (HTTP 404)'),
            ('FTPS upload', RuntimeError('FTPS publication failed (curl exit 67)'), 'RuntimeError (curl exit 67)'),
        ]:
            with self.assertRaises(type(exc)) as err:
                p.at_stage(stage, unittest.mock.Mock(side_effect=exc))
            self.assertEqual(p.failure_message(err.exception), f'Publication failed at {stage}: {expected}')
    def test_remote_path_rejected(self):
        with self.assertRaises(ValueError):p.upload(self.state/'x','../index.php','ftp.hamcult.com',21,'u','p')

if __name__=='__main__':unittest.main()
