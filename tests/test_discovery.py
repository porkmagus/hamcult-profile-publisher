import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from datetime import datetime, timezone, timedelta
import observer
import publisher
import profile_core as core


class DiscoveryTests(unittest.TestCase):
    def test_query_mapping(self):
        obj = {'NetworkSettings': {'Ports': {'27015/udp': [
            {'HostIp': '0.0.0.0', 'HostPort': '27025'},
            {'HostIp': '127.0.0.1', 'HostPort': '27026'},
            {'HostIp': '192.168.6.10', 'HostPort': '27027'},
            {'HostIp': '::', 'HostPort': '27025'},
        ]}}}
        endpoints = observer.query_endpoints(obj, 27015)
        self.assertEqual(endpoints, [['host.docker.internal', 27025], ['192.168.6.10', 27027]])
        self.assertEqual(core.addresses({'Config': {'Env': []}, 'QueryEndpoints': endpoints}, None),
                         [('host.docker.internal', 27025), ('192.168.6.10', 27027)])
        self.assertEqual(core.addresses({'Config': {'Env': []}, 'QueryEndpoints': endpoints}, 'manual:27099'),
                         [('manual', 27099)])

    def test_mount_identity(self):
        mount = {'Destination': core.MOUNT, 'Source': '/actual/game', 'Type': 'bind', 'RW': True}
        target = {'Mounts': [mount]}
        with self.assertRaises(core.Pending):
            observer.mount_identity(target, require_read_only=True)
        inherited = {'Mounts': [{**mount, 'RW': False}]}
        self.assertEqual(observer.mount_identity(target), observer.mount_identity(inherited, True))
        inherited['Mounts'][0]['Name'] = ''
        self.assertEqual(observer.mount_identity(target), observer.mount_identity(inherited, True))
        nested = {'Mounts': [mount, {'Destination': core.MOUNT + '/ConanSandbox'}]}
        with self.assertRaises(core.Pending):
            observer.mount_identity(nested)

    def test_pending_diagnostics_are_safe(self):
        self.assertEqual(observer.pending_reason(core.Pending('Observer server-files mount is not read-only')),
                         'Observer server-files mount is not read-only')
        self.assertEqual(observer.pending_reason(core.Pending('secret path or credential')), 'Target or files not ready')

    def test_archive_capture_order_and_companions(self):
        obj = {'Id': 'target', 'Config': {'Env': ['MODS=12345']}}
        manifest = {'name': 'modlist.txt', 'size': 12, 'sha256': 'manifest'}
        pak = {'name': 'a.pak', 'size': 1, 'sha256': 'pak'}
        companion = {'name': 'a.ucas', 'size': 1, 'sha256': 'companion'}
        with patch.object(observer, 'require_directory', return_value=True), \
                patch.object(observer, 'read_file', side_effect=[
                    (manifest, b'*12345\\a.pak\n'), (pak, None), (companion, None), (None, None)]):
            mods, observed = observer.archive_capture(obj, False)
            self.assertEqual(observed, manifest)
            self.assertEqual(mods, [{'id': '12345', 'pak': 'a.pak', 'files': [pak, companion]}])

    def test_capture_token_and_file_change(self):
        obj = {'Id': 'target', 'State': {'Running': True,
                'StartedAt': (datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat()},
                'Config': {'Env': ['MODS=12345']}}
        before = ([{'id': '12345', 'files': [{'sha256': 'before'}]}], {'sha256': 'manifest'})
        after = ([{'id': '12345', 'files': [{'sha256': 'after'}]}], {'sha256': 'manifest'})
        with patch.object(observer, 'CAPTURE_MODE', 'observer'), \
                patch.object(observer, 'target', return_value=(obj, ('bind', '/game', None))), \
                patch.object(observer, 'archive_capture', side_effect=[before, before, after]):
            data = observer.capture()
            self.assertTrue(observer.validate(data['token']))
            self.assertFalse(observer.validate(data['token']))
            self.assertFalse(observer.validate('invalid'))

    def test_legacy_empty_list_deleted(self):
        obj = {'Id': 'target', 'Config': {'Env': ['MODS=']}}
        with patch.object(observer, 'require_directory', return_value=True), \
                patch.object(observer, 'read_file', return_value=(None, None)):
            self.assertEqual(observer.archive_capture(obj, True), ([], None))
            with self.assertRaises(ValueError):
                observer.archive_capture({'Id': 'target', 'Config': {'Env': []}}, True)

    def test_archive_rejects_symlink_and_nonregular(self):
        for mode in (1 << 27, 1 << 31, 1 << 25):
            with self.assertRaises(core.Pending):
                observer.file_meta({'mode': mode, 'size': 5, 'mtime': 't'}, False)
        self.assertEqual(observer.file_meta({'mode': 0o644, 'size': 5, 'mtime': 't'}, False),
                         (5, 't', 0o644))

    def test_remote_publisher_does_not_need_game_mount(self):
        with tempfile.TemporaryDirectory() as tmp:
            obj = {'Id': 'target', 'State': {'Running': True,
                    'StartedAt': (datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat()},
                    'Config': {'Env': ['MODS=12345', 'SERVER_NAME=Auto server']},
                    'QueryEndpoints': [['host.docker.internal', 27025]]}
            env = {'STATE_DIR': tmp, 'CAPTURE_MODE': 'observer', 'PROFILE_ID': 'conan-enhanced',
                   'FTPS_PASSWORD': 'test', 'FTPS_REMOTE_FILE': 'publisher-test.json',
                   'PUBLIC_PROFILE_URL': 'https://conan.hamcult.com/publisher-test.json'}
            with patch.dict(os.environ, env, clear=True), patch.object(publisher, 'snapshot', return_value=obj), \
                    patch.object(publisher.core, 'query', return_value=True), \
                    patch.object(publisher.core, 'capture', side_effect=AssertionError('local capture used')), \
                    patch.object(publisher, 'capture_remote', return_value=([{'id': '12345'}], 'token')), \
                    patch.object(publisher, 'remote_valid', return_value=True) as check, \
                    patch.object(publisher, 'upload') as upload, patch.object(publisher, 'verify'):
                self.assertEqual(publisher.run_once(), 'Published 1 verified mods for this startup')
                self.assertEqual(check.call_count, 1)
                upload.assert_called_once()
                self.assertIn('Auto server', (Path(tmp)/'candidate.json').read_text())

if __name__ == '__main__':
    unittest.main()
