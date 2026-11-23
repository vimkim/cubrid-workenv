"""Run reset process/IPC evidence without host visibility ambiguity."""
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
    class ResetNamespaceTest(unittest.TestCase):
        def _prefix(self):
            return [
                'unshare', '--user', '--map-root-user', '--pid', '--fork', '--mount-proc', '--ipc',
                'setpriv', '--bounding-set=-all',
            ]

        def _require_namespace(self):
            probe = subprocess.run([*self._prefix(), 'true'], capture_output=True, text=True)
            if probe.returncode:
                self.skipTest('Private PID/IPC namespace unavailable: ' + probe.stderr)

        def test_public_reset_lifecycle(self):
            self._require_namespace()
            result = subprocess.run(
                [*self._prefix(), 'python3', str(Path(__file__).with_name('reset_cases.py')), '-v'],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        def test_reset_orphan_and_corrupt_cases(self):
            self._require_namespace()
            result = subprocess.run(
                [*self._prefix(), 'python3', str(Path(__file__).resolve()), '-v'],
                capture_output=True, text=True, timeout=60,
                env=dict(os.environ, CWE_IN_NAMESPACE='1'),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
else:
    sys.path.insert(0, str(CLI.parents[1]))
    from cubrid_workenv.allocation import available

    def find_port_range(width=20, start=46400):
        port = start
        while port + width - 1 <= 65000:
            if all(available(p) for p in range(port, port + width)):
                return port, port + width - 1
            port += width
        raise RuntimeError('No free contiguous port range found')

    class ResetOrphanAndCorruptCases(unittest.TestCase):
        def setUp(self):
            self.temp = tempfile.TemporaryDirectory(prefix='cwe-reset-fix-')
            self.root = Path(self.temp.name)
            self.home = self.root / 'host'
            self.port_start, self.port_end = find_port_range()

        def tearDown(self):
            registry = self.home / 'allocations.json'
            if registry.exists():
                for record in json.loads(registry.read_text()):
                    tmp = Path(record['tmp'])
                    if tmp.exists():
                        shutil.rmtree(tmp, ignore_errors=True)
            self.temp.cleanup()

        def call(self, *args, code=0):
            result = subprocess.run([str(CLI), *map(str, args)], capture_output=True, text=True)
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            return result

        def init_tree(self, name):
            tree = self.root / name
            tree.mkdir(parents=True, exist_ok=True)
            install = self.root / f'{name}-install'
            (install / 'bin').mkdir(parents=True, exist_ok=True)
            for binary in ('cubrid', 'csql'):
                path = install / 'bin' / binary
                path.write_text('#!/bin/sh\nexit 0\n')
                path.chmod(0o755)
            self.call(
                'init', '--worktree', tree, '--install', install,
                '--preset', 'debug', '--state-home', self.home, '--no-db',
                '--port-start', self.port_start, '--port-end', self.port_end,
            )
            return tree

        def records(self):
            return json.loads((self.home / 'allocations.json').read_text())

        def test_reset_all_removes_orphaned_allocation_and_resets_normal(self):
            normal = self.init_tree('normal')
            orphan = self.init_tree('orphan')
            orphan_rec = next(r for r in self.records() if r['worktree'] == str(orphan))
            shutil.rmtree(orphan / '.cub-workenv')

            preview = self.call('reset-all', '--state-home', self.home)
            expected = (
                f"{orphan}: remove orphaned allocation (missing .cub-workenv); "
                f"TCP {orphan_rec['master_port']}/{orphan_rec['broker_port']}, "
                f"SHM {orphan_rec['broker_master_shm_id']:#x}/{orphan_rec['broker_appl_server_shm_id']:#x}"
            )
            self.assertIn(expected, preview.stdout)
            self.assertEqual(len(self.records()), 2)

            applied = self.call('reset-all', '--state-home', self.home, '--apply')
            self.assertIn(expected, applied.stdout)
            self.assertIn('removed 1 orphaned allocation(s)', applied.stdout)
            remaining = self.records()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]['worktree'], str(normal))
            self.assertEqual(remaining[0]['status'], 'reset')

        def test_single_reset_removes_idle_orphan_and_blocks_busy_orphan(self):
            orphan = self.init_tree('single-orphan')
            rec = self.records()[0]
            shutil.rmtree(orphan / '.cub-workenv')

            with socket.socket() as listener:
                listener.bind(('127.0.0.1', rec['master_port']))
                listener.listen()
                blocked = self.call('reset', '--state-home', self.home, '--worktree', orphan, '--apply', code=1)
                self.assertIn('TCP', blocked.stderr)
                self.assertEqual(self.records(), [rec])

            self.call('reset', '--state-home', self.home, '--worktree', orphan, '--apply')
            self.assertEqual(self.records(), [])

        def test_reset_all_reports_all_partial_and_corrupt_worktrees_without_aborting_mid_loop(self):
            missing_state = self.init_tree('missing-state')
            missing_lock = self.init_tree('missing-lock')
            mismatch = self.init_tree('mismatch')
            (missing_state / '.cub-workenv/state.json').unlink()
            (missing_lock / '.cub-workenv/init.lock').unlink()
            state = json.loads((mismatch / '.cub-workenv/state.json').read_text())
            state['state_home'] = str(self.root / 'other-home')
            (mismatch / '.cub-workenv/state.json').write_text(json.dumps(state))
            before = (self.home / 'allocations.json').read_bytes()

            res = self.call('reset-all', '--state-home', self.home, '--apply', code=1)
            self.assertIn(str(missing_state), res.stderr)
            self.assertIn(str(missing_lock), res.stderr)
            self.assertIn(str(mismatch), res.stderr)
            self.assertEqual((self.home / 'allocations.json').read_bytes(), before)

        def test_reset_all_removes_already_reset_orphaned_allocation(self):
            orphan = self.init_tree('reset-orphan')
            self.call('reset', '--worktree', orphan, '--apply')
            shutil.rmtree(orphan / '.cub-workenv')
            applied = self.call('reset-all', '--state-home', self.home, '--apply')
            self.assertIn('remove orphaned allocation (missing .cub-workenv)', applied.stdout)
            self.assertEqual(self.records(), [])


if __name__ == '__main__':
    unittest.main()
