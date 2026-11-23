"""Prune metadata/resources under controlled Linux process visibility."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / 'bin/cub-workenv'


if os.environ.get('CWE_IN_NAMESPACE') != '1':
    class PruneNamespaceTest(unittest.TestCase):
        def _prefix(self):
            return [
                'unshare', '--user', '--map-root-user', '--pid', '--fork', '--mount-proc', '--ipc',
                'setpriv', '--bounding-set=-all',
            ]

        def _require_namespace(self):
            probe = subprocess.run([*self._prefix(), 'true'], capture_output=True, text=True)
            if probe.returncode:
                self.skipTest('Private PID/IPC namespace unavailable: ' + probe.stderr)

        def test_public_prune_lifecycle(self):
            self._require_namespace()
            result = subprocess.run(
                [*self._prefix(), 'python3', str(Path(__file__).with_name('prune_cases.py')), '-v'],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        def test_prune_gc_hint_cases(self):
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

    def find_port_range(width=20, start=46600):
        port = start
        while port + width - 1 <= 65000:
            if all(available(p) for p in range(port, port + width)):
                return port, port + width - 1
            port += width
        raise RuntimeError('No free contiguous port range found')

    class PruneGcHintCases(unittest.TestCase):
        def setUp(self):
            self.temp = tempfile.TemporaryDirectory(prefix='cwe-prune-hint-')
            self.root = Path(self.temp.name)
            self.repo = self.root / 'repo'
            self.repo.mkdir()
            self.home = self.root / 'host'
            self.port_start, self.port_end = find_port_range()
            self.git('init', '-q')
            self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-qm', 'fixture')

        def tearDown(self):
            registry = self.home / 'allocations.json'
            if registry.exists():
                for record in json.loads(registry.read_text()):
                    tmp = Path(record['tmp'])
                    if tmp.exists():
                        shutil.rmtree(tmp, ignore_errors=True)
            self.temp.cleanup()

        def git(self, *args):
            return subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True, text=True).stdout

        def init_tree(self, tree):
            install = self.root / f'{tree.name}-install'
            (install / 'bin').mkdir(parents=True, exist_ok=True)
            for binary in ('cubrid', 'csql'):
                path = install / 'bin' / binary
                path.write_text('#!/bin/sh\nexit 0\n')
                path.chmod(0o755)
            p = subprocess.run(
                [
                    str(CLI), 'init', '--worktree', str(tree), '--install', str(install),
                    '--preset', 'debug', '--no-db', '--state-home', str(self.home),
                    '--port-start', str(self.port_start), '--port-end', str(self.port_end),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(p.returncode, 0, p.stderr)

        def prune(self, apply=False):
            args = [str(CLI), 'prune', '--worktree', str(self.repo), '--state-home', str(self.home)]
            if apply:
                args.append('--apply')
            p = subprocess.run(args, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            return p

        def test_prints_single_gc_note_for_unregistered_deleted_worktrees_without_candidates(self):
            linked = self.root / 'linked-removed'
            self.git('worktree', 'add', '-qb', 'b1', str(linked))
            self.init_tree(linked)
            self.git('worktree', 'remove', '--force', str(linked))

            other = self.root / 'other-deleted'
            other.mkdir()
            self.init_tree(other)
            shutil.rmtree(other)

            res = self.prune()
            self.assertIn('No missing linked worktrees to prune.', res.stdout)
            notes = [line for line in res.stdout.splitlines() if 'cub-workenv gc' in line]
            self.assertEqual(len(notes), 1, res.stdout)
            self.assertIn('2 deleted worktree allocation(s)', notes[0])

        def test_prints_single_gc_note_alongside_missing_linked_worktree_and_omits_when_clean(self):
            missing_linked = self.root / 'missing-linked'
            self.git('worktree', 'add', '-qb', 'b2', str(missing_linked))
            self.init_tree(missing_linked)
            shutil.rmtree(missing_linked)

            out_of_repo = self.root / 'out-of-repo'
            out_of_repo.mkdir()
            self.init_tree(out_of_repo)
            shutil.rmtree(out_of_repo)

            res = self.prune(apply=True)
            self.assertIn(f'PRUNED {missing_linked}', res.stdout)
            notes = [line for line in res.stdout.splitlines() if 'cub-workenv gc' in line]
            self.assertEqual(len(notes), 1, res.stdout)
            self.assertIn('1 deleted worktree allocation(s)', notes[0])

            subprocess.run([str(CLI), 'gc', '--state-home', str(self.home), '--apply'], check=True, capture_output=True)
            clean = self.prune()
            self.assertNotIn('cub-workenv gc', clean.stdout)


if __name__ == '__main__':
    unittest.main()
