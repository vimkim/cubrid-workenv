"""Lifecycle gc and deinit tests in private Linux PID/IPC namespaces."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / 'bin/cub-workenv'


if os.environ.get('CWE_IN_NAMESPACE') != '1':
    class LifecycleNamespaceTest(unittest.TestCase):
        def test_public_gc_and_deinit_lifecycle(self):
            if not shutil.which('unshare') or not shutil.which('setpriv'):
                self.skipTest('Linux unshare and setpriv required for isolated lifecycle tests')
            prefix = [
                'unshare', '--user', '--map-root-user', '--pid', '--fork', '--mount-proc', '--ipc',
                'setpriv', '--bounding-set=-all',
            ]
            probe = subprocess.run([*prefix, 'true'], capture_output=True, text=True)
            if probe.returncode:
                self.skipTest('Private PID/IPC namespace unavailable: ' + probe.stderr.strip())
            env = dict(os.environ, CWE_IN_NAMESPACE='1')
            result = subprocess.run(
                [*prefix, 'python3', str(Path(__file__).resolve()), '-v'],
                capture_output=True, text=True, timeout=60, env=env,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
else:
    sys.path.insert(0, str(CLI.parents[1]))
    from cubrid_workenv.allocation import available

    def find_port_range(width=20, start=46200):
        port = start
        while port + width - 1 <= 65000:
            if all(available(p) for p in range(port, port + width)):
                return port, port + width - 1
            port += width
        raise RuntimeError('No free contiguous port range found')

    def make_install(path):
        (path / 'bin').mkdir(parents=True, exist_ok=True)
        for name in ('cubrid', 'csql'):
            binary = path / 'bin' / name
            binary.write_text('#!/bin/sh\nexit 0\n')
            binary.chmod(0o755)
        return path

    def bind_unix_socket(path):
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(path))
        sock.listen()
        return sock

    def create_unbound_unix_socket(path):
        with bind_unix_socket(path):
            pass

    class LifecycleFixture(unittest.TestCase):
        def setUp(self):
            self.temp = tempfile.TemporaryDirectory(prefix='cwe-life-')
            self.root = Path(self.temp.name)
            self.home = self.root / 'host'
            self.port_start, self.port_end = find_port_range()
            self.cleanup_dirs = []

        def tearDown(self):
            for path in self.cleanup_dirs:
                if path.is_symlink():
                    path.unlink(missing_ok=True)
                elif path.exists():
                    shutil.rmtree(path, ignore_errors=True)
            registry = self.home / 'allocations.json'
            if registry.exists():
                for record in json.loads(registry.read_text()):
                    tmp = Path(record['tmp'])
                    if tmp.exists():
                        shutil.rmtree(tmp, ignore_errors=True)
            self.temp.cleanup()

        def cli(self, *args, code=0):
            result = subprocess.run([str(CLI), *map(str, args)], capture_output=True, text=True)
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            return result

        def init_tree(self, name):
            tree = self.root / name
            tree.mkdir(parents=True, exist_ok=True)
            install = make_install(self.root / f'{name}-install')
            self.cli(
                'init', '--worktree', tree, '--install', install,
                '--preset', 'debug', '--state-home', self.home, '--no-db',
                '--port-start', self.port_start, '--port-end', self.port_end,
            )
            state = json.loads((tree / '.cub-workenv/state.json').read_text())
            self.cleanup_dirs.append(Path(state['allocation']['tmp']))
            return tree, state

        def records(self):
            return json.loads((self.home / 'allocations.json').read_text())

    class GcCases(LifecycleFixture):
        def test_preview_is_strictly_readonly_even_when_namespace_missing_or_clean_tmp(self):
            absent_home = self.root / 'missing-home'
            res = self.cli('gc', '--state-home', absent_home)
            self.assertIn('nothing to reclaim', res.stdout)
            self.assertFalse(absent_home.exists())

            tree, state = self.init_tree('orphan')
            shutil.rmtree(tree / '.cub-workenv')
            tmp_dir = Path(state['allocation']['tmp'])
            sock = tmp_dir / 'sp_testdb.sock'
            create_unbound_unix_socket(sock)
            before_registry = (self.home / 'allocations.json').read_bytes()

            preview = self.cli('gc', '--state-home', self.home, '--clean-tmp')
            self.assertIn('WOULD RECLAIM', preview.stdout)
            self.assertEqual((self.home / 'allocations.json').read_bytes(), before_registry)
            self.assertTrue(sock.exists())
            self.assertTrue(tmp_dir.is_dir())

        def test_reclaims_deleted_and_missing_dot_dir_and_keeps_active(self):
            deleted_tree, _ = self.init_tree('deleted')
            orphan_tree, _ = self.init_tree('orphan')
            active_tree, _ = self.init_tree('active')
            shutil.rmtree(deleted_tree)
            shutil.rmtree(orphan_tree / '.cub-workenv')

            preview = self.cli('gc', '--state-home', self.home)
            self.assertIn(f'WOULD RECLAIM {deleted_tree}: idle allocation (deleted worktree)', preview.stdout)
            self.assertIn(f'WOULD RECLAIM {orphan_tree}: idle allocation (missing .cub-workenv)', preview.stdout)
            self.assertNotIn(str(active_tree), preview.stdout)

            applied = self.cli('gc', '--state-home', self.home, '--apply')
            self.assertIn(f'RECLAIMED {deleted_tree}', applied.stdout)
            self.assertIn(f'RECLAIMED {orphan_tree}', applied.stdout)
            self.assertEqual([r['worktree'] for r in self.records()], [str(active_tree)])

            repeat = self.cli('gc', '--state-home', self.home, '--apply')
            self.assertIn('No stale allocations to reclaim', repeat.stdout)

        def test_busy_and_symlink_candidates_kept_with_nonzero_exit(self):
            busy_port_tree, busy_port_state = self.init_tree('busy-port')
            busy_proc_tree, busy_proc_state = self.init_tree('busy-proc')
            idle_tree, _ = self.init_tree('idle')
            dangling_tree, _ = self.init_tree('dangling')

            shutil.rmtree(busy_port_tree)
            shutil.rmtree(busy_proc_tree / '.cub-workenv')
            shutil.rmtree(idle_tree)
            shutil.rmtree(dangling_tree)
            dangling_tree.symlink_to(self.root / 'nowhere')

            with socket.socket() as listener:
                listener.bind(('127.0.0.1', busy_port_state['allocation']['master_port']))
                listener.listen()
                proc = subprocess.Popen(
                    ['sleep', '30'],
                    env=dict(os.environ, CUBRID=busy_proc_state['install']),
                )
                try:
                    preview = self.cli('gc', '--state-home', self.home, code=1)
                    self.assertIn(f'KEEP {busy_port_tree}', preview.stdout)
                    self.assertIn(f'KEEP {busy_proc_tree}', preview.stdout)
                    self.assertIn(f'KEEP {dangling_tree}', preview.stdout)
                    self.assertIn(f'WOULD RECLAIM {idle_tree}', preview.stdout)

                    applied = self.cli('gc', '--state-home', self.home, '--apply', code=1)
                    self.assertIn(f'RECLAIMED {idle_tree}', applied.stdout)
                    remaining = {r['worktree'] for r in self.records()}
                    self.assertEqual(remaining, {str(busy_port_tree), str(busy_proc_tree), str(dangling_tree)})
                finally:
                    proc.terminate()
                    proc.wait()

        def test_clean_tmp_removes_unbound_cubrid_sockets_and_orphan_dirs_only(self):
            orphan_sock_tree, orphan_sock_state = self.init_tree('orphan-sock')
            orphan_file_tree, orphan_file_state = self.init_tree('orphan-file')
            active_tree, active_state = self.init_tree('active')

            shutil.rmtree(orphan_sock_tree / '.cub-workenv')
            sock_tmp = Path(orphan_sock_state['allocation']['tmp'])
            for name in ('sp_testdb.sock', 'CUBRID46200', 'cubrid_tcp_setup_server.sock'):
                create_unbound_unix_socket(sock_tmp / name)

            shutil.rmtree(orphan_file_tree / '.cub-workenv')
            file_tmp = Path(orphan_file_state['allocation']['tmp'])
            create_unbound_unix_socket(file_tmp / 'sp_testdb.sock')
            (file_tmp / 'keep-note.txt').write_text('do not delete')

            base = Path('/tmp') / f'cwe-{os.getuid()}'
            base.mkdir(mode=0o700, exist_ok=True)
            orphan_empty = base / 'test-orphan-empty'
            orphan_sockets = base / 'test-orphan-sockets'
            orphan_mixed = base / 'test-orphan-mixed'
            orphan_live = base / 'test-orphan-live'
            orphan_unknown_sock = base / 'test-orphan-unknown'
            orphan_link = base / 'test-orphan-link'
            for path in (orphan_empty, orphan_sockets, orphan_mixed, orphan_live, orphan_unknown_sock):
                path.mkdir(mode=0o700)
                self.cleanup_dirs.append(path)
            orphan_link.symlink_to(self.root)
            self.cleanup_dirs.append(orphan_link)

            create_unbound_unix_socket(orphan_sockets / 'sp_a.sock')
            create_unbound_unix_socket(orphan_sockets / 'CUBRID12345')
            create_unbound_unix_socket(orphan_mixed / 'sp_a.sock')
            (orphan_mixed / 'user-file').write_text('keep')
            create_unbound_unix_socket(orphan_unknown_sock / 'custom.sock')

            live_sock = bind_unix_socket(orphan_live / 'sp_live.sock')
            try:
                self.cli('gc', '--state-home', self.home, '--apply', '--clean-tmp')
            finally:
                live_sock.close()

            self.assertFalse(sock_tmp.exists())
            self.assertTrue(file_tmp.is_dir())
            self.assertFalse((file_tmp / 'sp_testdb.sock').exists())
            self.assertEqual((file_tmp / 'keep-note.txt').read_text(), 'do not delete')
            self.assertTrue(Path(active_state['allocation']['tmp']).is_dir())

            self.assertFalse(orphan_empty.exists())
            self.assertFalse(orphan_sockets.exists())
            self.assertTrue(orphan_mixed.is_dir())
            self.assertTrue((orphan_mixed / 'sp_a.sock').exists())
            self.assertTrue((orphan_mixed / 'user-file').exists())
            self.assertTrue(orphan_live.is_dir())
            self.assertTrue((orphan_live / 'sp_live.sock').exists())
            self.assertTrue(orphan_unknown_sock.is_dir())
            self.assertTrue((orphan_unknown_sock / 'custom.sock').exists())
            self.assertTrue(orphan_link.is_symlink())

    class DeinitCases(LifecycleFixture):
        def test_preview_and_apply_without_remove_dir_preserve_dot_dir(self):
            tree, state = self.init_tree('one')
            tmp_dir = Path(state['allocation']['tmp'])
            create_unbound_unix_socket(tmp_dir / 'sp_testdb.sock')
            (tree / '.cub-workenv/db').mkdir()
            (tree / '.cub-workenv/db/data').write_text('retained db')
            before = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

            preview = self.cli('deinit', '--worktree', tree)
            self.assertIn('WOULD DEINIT', preview.stdout)
            self.assertIn(f'KEEP {tree / ".cub-workenv"}', preview.stdout)
            self.assertEqual(before, {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
            self.assertTrue((tmp_dir / 'sp_testdb.sock').exists())

            applied = self.cli('deinit', '--worktree', tree, '--apply')
            self.assertIn(f'DEINIT {tree}', applied.stdout)
            self.assertEqual(self.records(), [])
            self.assertFalse(tmp_dir.exists())
            self.assertTrue((tree / '.cub-workenv').is_dir())
            self.assertEqual((tree / '.cub-workenv/db/data').read_text(), 'retained db')

        def test_remove_dir_cleans_control_artifacts_preserves_external_db_and_allows_reinit(self):
            tree, state = self.init_tree('reinit')
            folder = tree / '.cub-workenv'
            (folder / 'db').mkdir()
            (folder / 'created-extra.json').write_text('{"name":"extra"}\n')
            (folder / 'createdb-extra.log').write_text('ok\n')
            external_db = self.root / 'external-db/data'
            external_db.mkdir(parents=True)
            (external_db / 'extdb').write_bytes(b'external-data')
            (folder / 'databases/databases.txt').write_text(f'extdb {external_db} localhost {external_db}\n')

            preview = self.cli('deinit', '--worktree', tree, '--remove-dir')
            self.assertIn(f'WOULD REMOVE {folder}', preview.stdout)
            self.assertTrue(folder.is_dir())

            self.cli('deinit', '--worktree', tree, '--apply', '--remove-dir')
            self.assertFalse(folder.exists())
            self.assertFalse(Path(state['allocation']['tmp']).exists())
            self.assertEqual(self.records(), [])
            self.assertEqual((external_db / 'extdb').read_bytes(), b'external-data')

            repeat = self.cli('deinit', '--worktree', tree, '--state-home', self.home, '--apply', '--remove-dir')
            self.assertIn('nothing to deinit', repeat.stdout)

            self.init_tree('reinit')
            self.assertEqual(len(self.records()), 1)

        def test_remove_dir_refuses_db_contents_unknown_files_and_symlinks_without_mutating(self):
            for case_name, setup_fn in (
                ('nonempty-db', lambda f: ((f / 'db').mkdir(), (f / 'db/testdb').write_text('db'))),
                ('unknown-file', lambda f: (f / 'notes.txt').write_text('keep')),
                ('symlink-entry', lambda f: (f / 'link').symlink_to(self.root)),
            ):
                tree, state = self.init_tree(case_name)
                folder = tree / '.cub-workenv'
                setup_fn(folder)
                before_records = self.records()
                res = self.cli('deinit', '--worktree', tree, '--apply', '--remove-dir', code=1)
                self.assertIn('Refusing --remove-dir', res.stderr)
                self.assertTrue(folder.is_dir())
                self.assertEqual(self.records(), before_records)
                self.assertTrue(Path(state['allocation']['tmp']).is_dir())

        def test_blocks_on_port_process_live_socket_and_init_lock(self):
            tree, state = self.init_tree('blocked')
            before_records = self.records()

            with socket.socket() as listener:
                listener.bind(('127.0.0.1', state['allocation']['master_port']))
                listener.listen()
                res = self.cli('deinit', '--worktree', tree, '--apply', '--remove-dir', code=1)
                self.assertIn('TCP', res.stderr)

            proc = subprocess.Popen(['sleep', '30'], env=dict(os.environ, CUBRID=state['install']))
            try:
                res = self.cli('deinit', '--worktree', tree, '--apply', code=1)
                self.assertIn('live', res.stderr)
            finally:
                proc.terminate()
                proc.wait()

            live_sock = bind_unix_socket(Path(state['allocation']['tmp']) / 'sp_testdb.sock')
            try:
                res = self.cli('deinit', '--worktree', tree, '--apply', code=1)
                self.assertIn('live Unix socket', res.stderr)
            finally:
                live_sock.close()

            with (tree / '.cub-workenv/init.lock').open('r+') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                res = self.cli('deinit', '--worktree', tree, '--apply', code=1)
                self.assertIn('operation active', res.stderr)

            self.assertEqual(self.records(), before_records)
            self.assertTrue((tree / '.cub-workenv').is_dir())

        def test_works_on_reset_and_incomplete_preparing_environments(self):
            reset_tree, _ = self.init_tree('reset-env')
            self.cli('reset', '--worktree', reset_tree, '--apply')
            self.cli('deinit', '--worktree', reset_tree, '--apply', '--remove-dir')
            self.assertFalse((reset_tree / '.cub-workenv').exists())
            self.assertEqual(self.records(), [])

            prep_tree, prep_state = self.init_tree('prep-env')
            prep_state['status'] = 'preparing'
            prep_state['stage'] = 'database'
            (prep_tree / '.cub-workenv/state.json').write_text(json.dumps(prep_state))
            self.cli('deinit', '--worktree', prep_tree, '--apply', '--remove-dir')
            self.assertFalse((prep_tree / '.cub-workenv').exists())
            self.assertEqual(self.records(), [])


if __name__ == '__main__':
    unittest.main()
