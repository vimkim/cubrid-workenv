"""Read-only host-wide status CLI tests."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI = REPO_ROOT / 'bin/cub-workenv'


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cwe-status-')
        self.root = Path(self.temp.name).resolve()
        self.state_home = self.root / 'state-home'
        self.install_base = self.root / 'install-template'
        (self.install_base / 'bin').mkdir(parents=True)
        for name in ('cubrid', 'csql'):
            executable = self.install_base / 'bin' / name
            executable.write_text('#!/bin/sh\necho unexpected-native-command >&2\nexit 98\n')
            executable.chmod(0o755)
        self.alloc_tmps = []
        self.next_port = 48100
        self.next_shm = 0x62400000

    def tearDown(self):
        for tmp_dir in self.alloc_tmps:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        self.temp.cleanup()

    def _run(self, *args, cwd=None):
        return subprocess.run(
            [str(CLI), *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
        )

    def _init_workenv(self, name):
        worktree = self.root / name
        worktree.mkdir(parents=True, exist_ok=True)
        install = self.root / f'install-{name}'
        shutil.copytree(self.install_base, install)
        p_start, p_end = self.next_port, self.next_port + 20
        s_start, s_end = self.next_shm, self.next_shm + 20
        self.next_port += 25
        self.next_shm += 25
        result = self._run(
            'init',
            '--worktree', str(worktree),
            '--install', str(install),
            '--preset', f'preset-{name}',
            '--no-db',
            '--state-home', str(self.state_home),
            '--port-start', str(p_start),
            '--port-end', str(p_end),
            '--shm-start', hex(s_start),
            '--shm-end', hex(s_end),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads((worktree / '.cub-workenv/state.json').read_text())
        self.alloc_tmps.append(Path(state['allocation']['tmp']))
        return worktree, state

    def _snapshot(self, root):
        snap = {}
        for path in sorted(root.rglob('*')):
            if path.is_symlink():
                snap[str(path)] = ('symlink', os.readlink(path))
            elif path.is_file():
                snap[str(path)] = ('file', path.read_bytes())
            elif path.is_dir():
                snap[str(path)] = ('dir', None)
        return snap

    def _cubrid_env(self, worktree, state):
        allocation = state['allocation']
        runtime = worktree / '.cub-workenv'
        return dict(
            os.environ,
            CUBRID=state['install'],
            CUBRID_CONF_FILE=str(runtime / 'conf/cubrid.conf'),
            CUBRID_DATABASES=str(runtime / 'databases'),
            CUBRID_TMP=allocation['tmp'],
            CUBRID_CUBRID_PORT_ID=str(allocation['master_port']),
        )

    def test_missing_state_home_and_empty_registry_are_read_only(self):
        missing = self.root / 'missing-state-home'
        res_text = self._run('status', '--state-home', str(missing))
        self.assertEqual(res_text.returncode, 0, res_text.stderr)
        self.assertIn('No allocations recorded.', res_text.stdout)
        self.assertFalse(missing.exists())

        res_json = self._run('status', '--state-home', str(missing), '--json')
        self.assertEqual(res_json.returncode, 0, res_json.stderr)
        self.assertEqual(res_json.stderr, '')
        data = json.loads(res_json.stdout)
        self.assertEqual((data['schema'], data['ok'], data['entries']), (1, True, []))
        self.assertEqual(data['summary']['total'], 0)
        self.assertFalse(missing.exists())

        empty_home = self.root / 'empty-state-home'
        empty_home.mkdir()
        (empty_home / 'allocations.json').write_text('[]\n')
        before = self._snapshot(empty_home)
        res_empty = self._run('list', '--state-home', str(empty_home), '--json')
        self.assertEqual(res_empty.returncode, 0, res_empty.stderr)
        self.assertEqual(json.loads(res_empty.stdout)['summary']['total'], 0)
        self.assertEqual(before, self._snapshot(empty_home))

    def test_multi_workenv_matrix_filters_sort_and_immutability(self):
        wt_active, st_active = self._init_workenv('active')
        wt_dormant, st_dormant = self._init_workenv('dormant')
        wt_conflict, st_conflict = self._init_workenv('conflict')
        wt_deleted, _ = self._init_workenv('deleted')
        wt_orphaned, _ = self._init_workenv('orphaned')
        wt_reset, _ = self._init_workenv('reset')

        # Prepare active DB files and lock target.
        db_dir = self.root / 'active-db'
        db_dir.mkdir()
        (db_dir / 'testdb').touch()
        active_log = db_dir / 'testdb_lgat'
        active_log.touch()
        (wt_active / '.cub-workenv/databases/databases.txt').write_text(
            f'testdb {db_dir} localhost {db_dir} file:{db_dir}\n'
        )

        # Prepare stale unbound socket in dormant TMP.
        stale_sock = Path(st_dormant['allocation']['tmp']) / 'sp_testdb.sock'
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(stale_sock))

        # Remove deleted worktree and orphaned .cub-workenv, and reset wt_reset.
        shutil.rmtree(wt_deleted)
        shutil.rmtree(wt_orphaned / '.cub-workenv')
        reset_res = self._run('reset', '--worktree', str(wt_reset), '--apply')
        self.assertEqual(reset_res.returncode, 0, reset_res.stderr)

        # Spawn a matching-env child holding TCP master_port, UDS, and DB lock for wt_active.
        alloc_active = st_active['allocation']
        active_uds = Path(alloc_active['tmp']) / f"CUBRID{alloc_active['master_port']}"
        child_code = """
import fcntl, socket, sys
port = int(sys.argv[1])
uds_path = sys.argv[2]
lock_path = sys.argv[3]
tcp = socket.socket()
tcp.bind(('127.0.0.1', port))
tcp.listen(1)
uds = socket.socket(socket.AF_UNIX)
uds.bind(uds_path)
uds.listen(1)
f = open(lock_path, 'r+')
fcntl.lockf(f, fcntl.LOCK_EX)
print('ready', flush=True)
sys.stdin.readline()
"""
        child = subprocess.Popen(
            [sys.executable, '-c', child_code, str(alloc_active['master_port']), str(active_uds), str(active_log)],
            env=self._cubrid_env(wt_active, st_active),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        # Foreign socket bound on wt_conflict's master_port from this test process (no CUBRID env).
        foreign = socket.socket()
        try:
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            foreign.bind(('127.0.0.1', st_conflict['allocation']['master_port']))
            foreign.listen(1)

            before_root = self._snapshot(self.root)
            before_tmps = {str(p): self._snapshot(p) for p in self.alloc_tmps if p.exists()}

            res_all = self._run('status', '--state-home', str(self.state_home), '--json')
            self.assertEqual(res_all.returncode, 0, res_all.stderr)
            self.assertEqual(res_all.stderr, '')
            data = json.loads(res_all.stdout)
            self.assertEqual(data['schema'], 1)
            self.assertTrue(data['ok'])
            self.assertEqual(data['filter'], 'all')
            self.assertEqual(data['summary'], {
                'total': 6,
                'shown': 6,
                'active': 1,
                'dormant': 4,
                'conflict': 1,
                'deleted': 1,
                'orphaned': 1,
                'reset': 1,
                'invalid': 0,
                'with_stale_sockets': 1,
            })

            entries = data['entries']
            # Sorted conflict -> active -> dormant.
            self.assertEqual(entries[0]['worktree'], str(wt_conflict))
            self.assertEqual(entries[0]['activity'], 'conflict')
            self.assertEqual(entries[1]['worktree'], str(wt_active))
            self.assertEqual(entries[1]['activity'], 'active')
            self.assertEqual(entries[1]['pids'], [child.pid])
            self.assertTrue(entries[1]['resources']['tcp'][0]['confirmed'])
            self.assertTrue(entries[1]['resources']['unix_sockets'][0]['confirmed'])
            self.assertTrue(entries[1]['resources']['db_locks'][0]['confirmed'])

            by_wt = {entry['worktree']: entry for entry in entries}
            self.assertEqual(by_wt[str(wt_dormant)]['activity'], 'dormant')
            self.assertEqual(by_wt[str(wt_dormant)]['resources']['stale_sockets'], [str(stale_sock)])
            self.assertTrue(stale_sock.exists())
            self.assertEqual(by_wt[str(wt_deleted)]['state'], 'deleted')
            self.assertEqual(by_wt[str(wt_deleted)]['activity'], 'dormant')
            self.assertEqual(by_wt[str(wt_orphaned)]['state'], 'orphaned')
            self.assertEqual(by_wt[str(wt_orphaned)]['activity'], 'dormant')
            self.assertEqual(by_wt[str(wt_reset)]['state'], 'reset')
            self.assertIsNone(by_wt[str(wt_reset)]['master_port'])
            self.assertIsNone(by_wt[str(wt_reset)]['broker_port'])

            # --active, --dormant, and list alias parity
            res_act = self._run('list', '--state-home', str(self.state_home), '--active', '--json')
            self.assertEqual(res_act.returncode, 0, res_act.stderr)
            act_data = json.loads(res_act.stdout)
            self.assertEqual([e['worktree'] for e in act_data['entries']], [str(wt_conflict), str(wt_active)])
            self.assertEqual(act_data['summary']['shown'], 2)
            self.assertEqual(act_data['summary']['total'], 6)

            res_dorm = self._run('status', '--state-home', str(self.state_home), '--dormant', '--json')
            self.assertEqual(res_dorm.returncode, 0, res_dorm.stderr)
            dorm_data = json.loads(res_dorm.stdout)
            self.assertEqual(dorm_data['summary']['shown'], 4)
            self.assertTrue(all(e['activity'] == 'dormant' for e in dorm_data['entries']))

            res_text = self._run('status', '--state-home', str(self.state_home))
            self.assertEqual(res_text.returncode, 0, res_text.stderr)
            self.assertIn('cub-workenv gc', res_text.stdout)
            self.assertIn(f'cub-workenv doctor --worktree {wt_conflict}', res_text.stdout)
            self.assertIn('Summary: 6 total (1 active, 4 dormant, 1 conflict;', res_text.stdout)

            # Strict read-only verification
            self.assertEqual(before_root, self._snapshot(self.root))
            after_tmps = {str(p): self._snapshot(p) for p in self.alloc_tmps if p.exists()}
            self.assertEqual(before_tmps, after_tmps)
        finally:
            foreign.close()
            child.communicate(input='\n', timeout=5)

    def test_shared_physical_db_lock_does_not_mark_dormant_workenv_active_or_conflict(self):
        wt_a, st_a = self._init_workenv('shared-a')
        wt_b, _ = self._init_workenv('shared-b')

        shared = self.root / 'shared-db'
        shared.mkdir()
        (shared / 'commondb').touch()
        active_log = shared / 'commondb_lgat'
        active_log.touch()
        row = f'commondb {shared} localhost {shared} file:{shared}\n'
        (wt_a / '.cub-workenv/databases/databases.txt').write_text(row)
        (wt_b / '.cub-workenv/databases/databases.txt').write_text(row)

        child_code = """
import fcntl, sys
f = open(sys.argv[1], 'r+')
fcntl.lockf(f, fcntl.LOCK_EX)
print('locked', flush=True)
sys.stdin.readline()
"""
        child = subprocess.Popen(
            [sys.executable, '-c', child_code, str(active_log)],
            env=self._cubrid_env(wt_a, st_a),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), 'locked')
            res = self._run('status', '--state-home', str(self.state_home), '--json')
            self.assertEqual(res.returncode, 0, res.stderr)
            by_wt = {e['worktree']: e for e in json.loads(res.stdout)['entries']}
            self.assertEqual(by_wt[str(wt_a)]['activity'], 'active')
            self.assertEqual(by_wt[str(wt_a)]['pids'], [child.pid])
            self.assertEqual(by_wt[str(wt_b)]['activity'], 'dormant')
            self.assertEqual(by_wt[str(wt_b)]['pids'], [])
            self.assertEqual(len(by_wt[str(wt_b)]['resources']['db_locks']), 1)
            self.assertEqual(by_wt[str(wt_b)]['resources']['db_locks'][0]['worktree'], str(wt_a))
            self.assertFalse(by_wt[str(wt_b)]['resources']['db_locks'][0]['confirmed'])
        finally:
            child.communicate(input='\n', timeout=5)

    def test_corrupt_registry_emits_error_and_valid_json(self):
        self.state_home.mkdir()
        (self.state_home / 'allocations.json').write_text('{corrupt')

        res_text = self._run('status', '--state-home', str(self.state_home))
        self.assertEqual(res_text.returncode, 1)
        self.assertNotIn('Traceback', res_text.stderr)
        self.assertIn('Cannot read allocation registry', res_text.stderr)

        res_json = self._run('status', '--state-home', str(self.state_home), '--json')
        self.assertEqual(res_json.returncode, 1)
        self.assertEqual(res_json.stderr, '')
        data = json.loads(res_json.stdout)
        self.assertEqual(data['schema'], 1)
        self.assertFalse(data['ok'])
        self.assertIn('Cannot read allocation registry', data['error'])

    def test_just_status_recipe(self):
        self._init_workenv('just-check')
        res = subprocess.run(
            ['just', 'status', '--state-home', str(self.state_home), '--json'],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual((data['schema'], data['ok'], data['summary']['total']), (1, True, 1))
