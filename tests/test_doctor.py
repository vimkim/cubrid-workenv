"""Diagnosis at the CLI boundary, using disposable native utility fixtures."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / 'bin/cub-workenv'


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cwe-doctor-')
        self.root = Path(self.temp.name)
        self.work = self.root / 'source'
        self.work.mkdir()
        install = self.root / 'install/bin'
        install.mkdir(parents=True)
        for name in ('cubrid', 'csql'):
            binary = install / name
            binary.write_text('#!/bin/sh\necho unexpected-native-command >&2\nexit 98\n')
            binary.chmod(0o755)
        result = subprocess.run([str(CLI), 'init', '--worktree', str(self.work),
            '--install', str(install.parent), '--preset', 'debug', '--no-db',
            '--state-home', str(self.root / 'host'), '--port-start', '47000', '--port-end', '47999'],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.runtime = self.work / '.cub-workenv'
        self.state = json.loads((self.runtime / 'state.json').read_text())

    def tearDown(self):
        shutil.rmtree(self.state['allocation']['tmp'])
        self.temp.cleanup()

    def snapshot(self):
        return {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

    def doctor(self, *extra):
        before = self.snapshot()
        result = subprocess.run([str(CLI), 'doctor', '--worktree', str(self.work), *extra],
                                capture_output=True, text=True)
        self.assertEqual(before, self.snapshot())
        self.assertNotIn('Traceback', result.stderr)
        return result

    def test_config_drift_has_manual_guidance_and_preserves_everything(self):
        conf = self.runtime / 'conf/cubrid.conf'
        conf.write_text(conf.read_text().replace(f"cubrid_port_id={self.state['allocation']['master_port']}", 'cubrid_port_id=9999'))
        result = self.doctor()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cubrid_port_id', result.stderr)
        self.assertIn('manually', result.stderr)

    def test_selection_and_native_error_preserved_with_unknown_owner(self):
        error = self.root / 'native.txt'
        text = 'ERROR: Unable to mount database volume "/missing/testdb_lgat". The volume is in use by user tester on host remote with process 99999999.\n'
        error.write_text(text)
        result = self.doctor('--preset', 'release', '--native-error-file', str(error))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(text, result.stdout)
        self.assertIn('release', result.stderr)
        self.assertIn('unconfirmed', result.stdout)

    def test_external_and_additional_databases_are_valid_but_missing_volume_is_not(self):
        storage = self.root / 'external'
        storage.mkdir()
        for name in ('testdb', 'extra'):
            (storage / name).touch()
            (storage / (name + '_lgat')).touch()
        registry = self.runtime / 'databases/databases.txt'
        registry.write_text(''.join(f'{name} {storage} localhost {storage} file:{storage}\n' for name in ('testdb', 'extra')))
        result = self.doctor()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (storage / 'extra').unlink()
        result = self.doctor()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('extra', result.stderr)

    def test_conflicting_record_and_real_socket_report_pid_without_inventing_owner(self):
        allocation = self.state['allocation']
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', allocation['master_port']))
            listener.listen()
            result = self.doctor()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f'PID {os.getpid()} worktree=unconfirmed', result.stdout)
            self.assertEqual(listener.getsockname()[1], allocation['master_port'])
        other = dict(allocation, worktree=str(self.root / 'other'))
        (self.root / 'host/allocations.json').write_text(json.dumps([allocation, other]))
        result = self.doctor()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Allocation conflict', result.stderr)
        self.assertIn(str(self.root / 'other'), result.stderr)

    def test_database_section_lock_disable_is_diagnosed_without_running_native_command(self):
        conf = self.runtime / 'conf/cubrid.conf'
        conf.write_text(conf.read_text() + '\n[@extra]\nfile_lock=no\n')
        result = self.doctor()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('file_lock=no', result.stderr)
        self.assertIn('native DB locking is disabled', result.stderr)

    def test_live_process_lock_override_is_reported(self):
        allocation = self.state['allocation']
        env = dict(os.environ, CUBRID=str(self.root / 'install'),
            CUBRID_CONF_FILE=str(self.runtime / 'conf/cubrid.conf'),
            CUBRID_DATABASES=str(self.runtime / 'databases'), CUBRID_TMP=allocation['tmp'],
            CUBRID_CUBRID_PORT_ID=str(allocation['master_port']), CUBRID_FILE_LOCK='no')
        proc = subprocess.Popen(['/bin/sleep', '30'], env=env)
        try:
            result = self.doctor()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('CUBRID_FILE_LOCK=no', result.stderr)
            self.assertIsNone(proc.poll())
        finally:
            proc.terminate()
            proc.wait()

    def test_extra_broker_resources_cannot_be_reported_as_fully_checked(self):
        conf = self.runtime / 'conf/cubrid_broker.conf'
        conf.write_text(conf.read_text() + '\n[%manual]\nSERVICE=ON\nBROKER_PORT=49999\nAPPL_SERVER_SHM_ID=12345\n')
        result = self.doctor()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('unallocated', result.stderr)
        self.assertIn('%manual', result.stderr)

    def test_stale_socket_path_reports_uncertainty_without_removing_it(self):
        allocation = self.state['allocation']
        path = Path(allocation['tmp']) / f"CUBRID{allocation['master_port']}"
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(path))
        result = self.doctor()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('stale', result.stderr)
        self.assertTrue(path.exists())

    def test_selected_installation_drift_from_allocation_is_reported(self):
        other = self.root / 'other-install'
        shutil.copytree(self.root / 'install', other)
        state = dict(self.state, install=str(other))
        (self.runtime / 'state.json').write_text(json.dumps(state))
        result = self.doctor()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('installation', result.stderr)

    def test_legacy_additional_registration_without_lob_is_valid(self):
        storage = self.root / 'legacy-storage'
        storage.mkdir()
        (storage / 'extra').touch()
        (storage / 'extra_lgat').touch()
        registry = self.runtime / 'databases/databases.txt'
        registry.write_text(f'extra {storage} localhost {storage}\n')
        result = self.doctor()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('LOB=not registered', result.stdout)
        (storage / 'extra_lgat').unlink()
        result = self.doctor()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('missing physical volume or active log', result.stderr)
        for row in (f'extra {storage} localhost', f'extra {storage} localhost {storage} file:{storage} unexpected'):
            with self.subTest(row=row):
                registry.write_text(row + '\n')
                result = self.doctor()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('malformed registry row', result.stderr)

    def test_legacy_registration_lock_owner_matches_existing_error(self):
        # Exercise both public reports against a real kernel advisory lock on a
        # synthetic volume. This fixture does not launch CUBRID or open a real DB.
        import pwd
        import sys
        storage = self.root / 'lock-fixture'
        storage.mkdir()
        (storage / 'extra').touch()
        active = storage / 'extra_lgat'
        active.touch()
        (self.runtime / 'databases/databases.txt').write_text(f'extra {storage} localhost {storage}\n')
        allocation = self.state['allocation']
        env = dict(os.environ, CUBRID=str(self.root / 'install'),
            CUBRID_CONF_FILE=str(self.runtime / 'conf/cubrid.conf'),
            CUBRID_DATABASES=str(self.runtime / 'databases'), CUBRID_TMP=allocation['tmp'],
            CUBRID_CUBRID_PORT_ID=str(allocation['master_port']))
        child = subprocess.Popen([sys.executable, '-u', '-c',
            'import fcntl,sys; f=open(sys.argv[1], "r+"); fcntl.lockf(f, fcntl.LOCK_EX); print("locked"); input()',
            str(active)], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'locked')
            error = self.root / 'captured-error.txt'
            error.write_text(f'Unable to mount disk volume "{active}". The database is in use by user '
                f'{pwd.getpwuid(os.getuid()).pw_name} on process {child.pid} of host {socket.gethostname()} since fixture.\n')
            result = self.doctor('--native-error-file', str(error))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f'DB extra: native active-log lock PID {child.pid}, worktree={self.work}', result.stdout)
            self.assertIn(f'Native owner confirmed now: PID {child.pid}, worktree={self.work}', result.stdout)
            self.assertIsNone(child.poll())
        finally:
            child.communicate(input='\n', timeout=5)

    def test_live_unix_socket_is_deduplicated_across_connected_peers(self):
        allocation = self.state['allocation']
        sock_path = Path(allocation['tmp']) / f"CUBRID{allocation['master_port']}"
        peers = []
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(sock_path))
            server.listen(4)
            for _ in range(2):
                client = socket.socket(socket.AF_UNIX)
                client.connect(str(sock_path))
                conn, _ = server.accept()
                peers.extend([client, conn])
            try:
                text_result = self.doctor()
                self.assertEqual(text_result.stdout.count(f'Unix socket {sock_path}: occupied;'), 1, text_result.stdout)
                self.assertIn(f'PID {os.getpid()} worktree=unconfirmed', text_result.stdout)
                json_result = self.doctor('--json')
                self.assertEqual(json_result.returncode, 1)
                self.assertEqual(json_result.stderr, '')
                data = json.loads(json_result.stdout)
                self.assertEqual(data['schema'], 1)
                self.assertFalse(data['ok'])
                unix_sockets = data['resources']['unix_sockets']
                self.assertEqual(len(unix_sockets), 1)
                self.assertEqual(unix_sockets[0]['path'], str(sock_path))
                self.assertIn(os.getpid(), [o['pid'] for o in unix_sockets[0]['owners']])
                self.assertEqual(data['resources']['stale_sockets'], [])
            finally:
                for sock in peers:
                    sock.close()

    def test_doctor_json_ready_and_read_only(self):
        storage = self.root / 'ready-db'
        storage.mkdir()
        (storage / 'testdb').touch()
        (storage / 'testdb_lgat').touch()
        (self.runtime / 'databases/databases.txt').write_text(f'testdb {storage} localhost {storage} file:{storage}\n')
        result = self.doctor('--json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, '')
        data = json.loads(result.stdout)
        expected_keys = {
            'schema', 'ok', 'worktree', 'status', 'stage', 'error', 'install',
            'preset', 'state_home', 'allocation', 'databases', 'process_inspection',
            'resources', 'native_error', 'problems',
        }
        self.assertEqual(set(data), expected_keys)
        self.assertEqual(data['schema'], 1)
        self.assertTrue(data['ok'])
        self.assertEqual(data['status'], 'ready')
        self.assertEqual(data['preset'], 'debug')
        self.assertEqual(data['worktree'], str(self.work))
        self.assertEqual(data['problems'], [])
        self.assertEqual(set(data['resources']), {'tcp', 'unix_sockets', 'stale_sockets', 'shm', 'db_locks'})
        self.assertIsInstance(data['process_inspection']['inaccessible_pids'], int)
        self.assertEqual(len(data['databases']), 1)
        self.assertEqual(data['databases'][0]['name'], 'testdb')
        self.assertTrue(data['databases'][0]['verified'])

    def test_doctor_json_error_states_emit_valid_json_without_stderr(self):
        native_file = self.root / 'native-err.txt'
        native_file.write_text('ERROR: test native failure\n')

        uninit = self.root / 'uninit-work'
        uninit.mkdir()
        r_uninit = subprocess.run([str(CLI), 'doctor', '--worktree', str(uninit), '--json'], capture_output=True, text=True)
        self.assertEqual(r_uninit.returncode, 1)
        self.assertEqual(r_uninit.stderr, '')
        d_uninit = json.loads(r_uninit.stdout)
        self.assertEqual((d_uninit['schema'], d_uninit['ok'], d_uninit['status']), (1, False, 'uninitialized'))
        self.assertTrue(d_uninit['problems'])

        r_mismatch = self.doctor('--preset', 'release', '--native-error-file', str(native_file), '--json')
        self.assertEqual(r_mismatch.returncode, 1)
        self.assertEqual(r_mismatch.stderr, '')
        d_mismatch = json.loads(r_mismatch.stdout)
        self.assertEqual((d_mismatch['schema'], d_mismatch['ok'], d_mismatch['status']), (1, False, 'ready'))
        self.assertTrue(any('release' in p for p in d_mismatch['problems']))
        self.assertEqual(d_mismatch['native_error']['text'], 'ERROR: test native failure\n')

        conf_path = self.runtime / 'conf/cubrid.conf'
        saved_conf = conf_path.read_text()
        conf_path.unlink()
        r_missing = self.doctor('--json')
        self.assertEqual(r_missing.returncode, 1)
        self.assertEqual(r_missing.stderr, '')
        d_missing = json.loads(r_missing.stdout)
        self.assertFalse(d_missing['ok'])
        self.assertTrue(any('cubrid.conf' in p for p in d_missing['problems']))
        conf_path.write_text(saved_conf)

        state_path = self.runtime / 'state.json'
        saved_state = state_path.read_text()
        preparing = dict(self.state, status='preparing', stage='database', error='createdb failed')
        state_path.write_text(json.dumps(preparing))
        r_prep = self.doctor('--json')
        self.assertEqual(r_prep.returncode, 1)
        self.assertEqual(r_prep.stderr, '')
        d_prep = json.loads(r_prep.stdout)
        self.assertEqual((d_prep['ok'], d_prep['status'], d_prep['stage'], d_prep['error']),
                         (False, 'preparing', 'database', 'createdb failed'))

        state_path.write_text('{corrupt')
        r_corrupt = self.doctor('--json')
        self.assertEqual(r_corrupt.returncode, 1)
        self.assertEqual(r_corrupt.stderr, '')
        d_corrupt = json.loads(r_corrupt.stdout)
        self.assertEqual((d_corrupt['ok'], d_corrupt['status']), (False, 'invalid'))
        self.assertTrue(d_corrupt['problems'])
        state_path.write_text(saved_state)

        reset_state = dict(
            self.state,
            status='reset',
            stage='numeric resources released; explicit init required',
            allocation={
                'worktree': str(self.work),
                'install': self.state['install'],
                'tmp': self.state['allocation']['tmp'],
                'status': 'reset',
            },
            previous_allocation=self.state['allocation'],
        )
        state_path.write_text(json.dumps(reset_state))
        r_reset = self.doctor('--json')
        self.assertEqual(r_reset.returncode, 1)
        self.assertEqual(r_reset.stderr, '')
        d_reset = json.loads(r_reset.stdout)
        self.assertEqual((d_reset['schema'], d_reset['ok'], d_reset['status']), (1, False, 'reset'))
        self.assertTrue(d_reset['problems'])
        state_path.write_text(saved_state)

    def test_clean_sockets_preview_apply_idempotency_and_safety_refusals(self):
        allocation = self.state['allocation']
        tmp = Path(allocation['tmp'])
        stale_master = tmp / f"CUBRID{allocation['master_port']}"
        stale_pl = tmp / 'sp_testdb.sock'
        stale_setup = tmp / 'cubrid_tcp_setup_server_1'
        live_pl = tmp / 'sp_live.sock'
        regular_sock_name = tmp / 'sp_regular.sock'
        keep_txt = tmp / 'keep.txt'
        target_file = self.root / 'outside-target.txt'
        target_file.write_text('do-not-delete')
        symlink_sock = tmp / 'sp_link.sock'

        for path in (stale_master, stale_pl, stale_setup):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(path))
        regular_sock_name.write_text('not-a-socket')
        keep_txt.write_text('unrelated')
        symlink_sock.symlink_to(target_file)

        with socket.socket(socket.AF_UNIX) as live_sock:
            live_sock.bind(str(live_pl))
            live_sock.listen(1)

            doc_text = self.doctor()
            self.assertEqual(doc_text.returncode, 1)
            self.assertIn('cub-workenv clean-sockets', doc_text.stdout)
            for path in (stale_master, stale_pl, stale_setup, live_pl, regular_sock_name, keep_txt, symlink_sock, target_file):
                self.assertTrue(path.exists() or path.is_symlink())

            doc_json = self.doctor('--json')
            self.assertEqual(doc_json.returncode, 1)
            self.assertEqual(doc_json.stderr, '')
            data = json.loads(doc_json.stdout)
            self.assertEqual(sorted(data['resources']['stale_sockets']), sorted([str(stale_master), str(stale_pl), str(stale_setup)]))
            self.assertEqual([u['path'] for u in data['resources']['unix_sockets']], [str(live_pl)])

            preview = subprocess.run([str(CLI), 'clean-sockets', '--worktree', str(self.work)], capture_output=True, text=True)
            self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
            for path in (stale_master, stale_pl, stale_setup):
                self.assertIn(f'WOULD REMOVE {path}', preview.stdout)
                self.assertTrue(path.exists())
            self.assertIn(f'SKIP {live_pl}:', preview.stdout)
            self.assertIn(f'SKIP {regular_sock_name}:', preview.stdout)
            self.assertIn(f'SKIP {symlink_sock}:', preview.stdout)

            applied = subprocess.run([str(CLI), 'clean-sockets', '--worktree', str(self.work), '--apply'], capture_output=True, text=True)
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            for path in (stale_master, stale_pl, stale_setup):
                self.assertIn(f'REMOVED {path}', applied.stdout)
                self.assertFalse(path.exists() or path.is_symlink())
            self.assertTrue(live_pl.exists())
            self.assertEqual(regular_sock_name.read_text(), 'not-a-socket')
            self.assertTrue(symlink_sock.is_symlink())
            self.assertEqual(target_file.read_text(), 'do-not-delete')
            self.assertEqual(keep_txt.read_text(), 'unrelated')

            rerun = subprocess.run([str(CLI), 'clean-sockets', '--worktree', str(self.work), '--apply'], capture_output=True, text=True)
            self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
            self.assertIn('No stale Unix sockets to remove', rerun.stdout)

        real_dir = self.root / 'symlink-target-tmp'
        real_dir.mkdir()
        foreign_sock = real_dir / 'sp_testdb.sock'
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(foreign_sock))
        shutil.rmtree(tmp)
        tmp.symlink_to(real_dir)
        try:
            refused = subprocess.run([str(CLI), 'clean-sockets', '--worktree', str(self.work), '--apply'], capture_output=True, text=True)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn('symlink', refused.stderr.lower())
            self.assertTrue(foreign_sock.exists())
        finally:
            tmp.unlink()
            tmp.mkdir()
