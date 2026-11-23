import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
import test_cli as fixtures
CLI = fixtures.CLI


class DatabaseTest(unittest.TestCase):
    setUp = fixtures.AllocationAndPreservationTest.setUp
    tearDown = fixtures.AllocationAndPreservationTest.tearDown
    init = fixtures.AllocationAndPreservationTest.init
    def test_no_db_then_create_at_explicit_location(self):
        target = self.root / 'source'
        result = self.init(target, '--no-db', '--port-start', '44000', '--port-end', '44999')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((target / '.cub-workenv/db').exists())
        self.assertEqual((target / '.cub-workenv/databases/databases.txt').read_text(), '')
        result = subprocess.run([str(CLI), 'create-db', 'later', '--worktree', str(target),
            '--path', str(self.root / 'external')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'external/data').is_dir())
        receipt = json.loads((target / '.cub-workenv/created-later.json').read_text())
        self.assertEqual(receipt['base'], str(self.root / 'external'))
        self.assertEqual(receipt['primary_inode'], (self.root / 'external/data/later').stat().st_ino)

    def test_existing_registry_and_storage_are_preserved_and_duplicate_refused(self):
        target = self.root / 'reuse'
        storage = self.root / 'old'
        for part in ('data', 'log', 'lob'):
            (storage / part).mkdir(parents=True)
        (storage / 'data/testdb').write_text('sentinel')
        (storage / 'log/testdb_lgat').write_text('sentinel-log')
        registry = self.root / 'existing.txt'
        original = (f'# keep comment\ntestdb {storage}/data localhost {storage}/log file:{storage}/lob\n'
                    'extra /unrelated localhost /unrelated/log file:/unrelated/lob\n').encode()
        registry.write_bytes(original)
        result = self.init(target, '--database-registry', str(registry))
        self.assertEqual(result.returncode, 0, result.stderr)
        prepared = target / '.cub-workenv/databases/databases.txt'
        self.assertEqual(prepared.read_bytes(), original)
        result = subprocess.run([str(CLI), 'create-db', 'testdb', '--worktree', str(target),
                                 '--path', str(self.root / 'new')], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already registered', result.stderr)
        self.assertFalse((self.root / 'new').exists())
        self.assertEqual(prepared.read_bytes(), original)
        self.assertEqual((storage / 'data/testdb').read_text(), 'sentinel')
        self.assertFalse((target / '.cub-workenv/created-testdb.json').exists())

    def test_retained_provenance_blocks_name_reuse_before_creating_storage(self):
        target = self.root / 'provenance'
        self.assertEqual(self.init(target).returncode, 0)
        receipt = target / '.cub-workenv/created-testdb.json'
        before = receipt.read_bytes()
        registry = target / '.cub-workenv/databases/databases.txt'
        registry.write_bytes(b'')  # Model a manual registration removal.
        new_location = self.root / 'replacement'
        result = subprocess.run([str(CLI), 'create-db', 'testdb', '--worktree', str(target),
                                 '--path', str(new_location)], text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('provenance', result.stderr)
        self.assertEqual(receipt.read_bytes(), before)
        self.assertFalse(new_location.exists())

    def test_no_db_preserves_registry_bytes_even_without_storage(self):
        target = self.root / 'only-environment'
        registry = self.root / 'registry'
        content = b'# comments\r\ntestdb /missing localhost /missing file:/missing\r\n'
        registry.write_bytes(content)
        result = self.init(target, '--no-db', '--database-registry', str(registry))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((target / '.cub-workenv/databases/databases.txt').read_bytes(), content)
        self.assertFalse((target / '.cub-workenv/db').exists())

    def test_invalid_existing_registration_fails_without_ready_environment(self):
        target = self.root / 'bad'
        target.mkdir()
        content = 'testdb /missing remote-host /missing file:/missing\n'
        (target / 'databases.txt').write_text(content)
        result = self.init(target)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((target / '.cub-workenv/env.sh').exists())
        self.assertEqual((target / 'databases.txt').read_text(), content)
        self.assertEqual(json.loads((target / '.cub-workenv/state.json').read_text())['status'], 'preparing')

    def test_long_pl_socket_path_refuses_creation_before_touching_storage(self):
        target = self.root / 'socket-limit'
        self.assertEqual(self.init(target, '--no-db').returncode, 0)
        marker = target / '.cub-workenv/state.json'
        state = json.loads(marker.read_text())
        # Exercise the generated-artifact seam with a valid but long TMP path.
        original_tmp = state['allocation']['tmp']
        state['allocation']['tmp'] = original_tmp + '/long-socket-directory'
        marker.write_text(json.dumps(state))
        result = subprocess.run([str(CLI), 'create-db', 'a' * 63, '--worktree', str(target),
                                 '--path', str(self.root / 'untouched')], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'untouched').exists())

    def _snapshot(self, path):
        return {str(p): p.read_bytes() for p in sorted(path.rglob('*')) if p.is_file()}

    def test_unregister_argument_validation_and_missing_target(self):
        target = self.root / 'validate'
        self.assertEqual(self.init(target, '--no-db').returncode, 0)
        for argv in (
            ['unregister-db', '--worktree', str(target)],
            ['unregister-db', 'testdb', '--prune-missing', '--worktree', str(target)],
            ['unregister-db', 'absent', '--worktree', str(target)],
            ['unregister-db', 'bad/name', '--worktree', str(target)],
        ):
            with self.subTest(argv=argv):
                before = self._snapshot(target)
                result = subprocess.run([str(CLI), *argv], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(before, self._snapshot(target))

    def test_unregister_single_preview_and_apply_preserves_rows_comments_and_storage(self):
        target = self.root / 'single'
        registry = self.root / 'initial.txt'
        initial = b'# top comment\r\n\r\nkeep /keep/data localhost /keep/log file:/keep/lob\r\n'
        registry.write_bytes(initial)
        self.assertEqual(self.init(target, '--no-db', '--database-registry', str(registry)).returncode, 0)
        extra_storage = self.root / 'extra-storage'
        result = subprocess.run([str(CLI), 'create-db', 'extra', '--worktree', str(target),
                                 '--path', str(extra_storage)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        (extra_storage / 'log/extra_lgat').write_text('log-sentinel')
        (extra_storage / 'lob/keepme').write_text('lob-sentinel')
        (extra_storage / 'data/extra').write_text('data-sentinel')

        before_target = self._snapshot(target)
        before_storage = self._snapshot(extra_storage)
        preview = subprocess.run([str(CLI), 'unregister-db', 'extra', '--worktree', str(target)],
                                 capture_output=True, text=True)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn('WOULD UNREGISTER extra', preview.stdout)
        self.assertEqual(before_target, self._snapshot(target))
        self.assertEqual(before_storage, self._snapshot(extra_storage))

        applied = subprocess.run([str(CLI), 'unregister-db', 'extra', '--worktree', str(target), '--apply'],
                                 capture_output=True, text=True)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn('UNREGISTERED extra', applied.stdout)
        self.assertEqual((target / '.cub-workenv/databases/databases.txt').read_bytes(), initial)
        self.assertFalse((target / '.cub-workenv/created-extra.json').exists())
        self.assertEqual(before_storage, self._snapshot(extra_storage))

        again = subprocess.run([str(CLI), 'unregister-db', 'extra', '--worktree', str(target), '--apply'],
                               capture_output=True, text=True)
        self.assertNotEqual(again.returncode, 0)

    def test_unregister_refuses_active_lock_then_succeeds_after_release(self):
        target = self.root / 'locked'
        self.assertEqual(self.init(target, '--no-db').returncode, 0)
        storage = self.root / 'busy-storage'
        self.assertEqual(subprocess.run([str(CLI), 'create-db', 'busy', '--worktree', str(target),
                                         '--path', str(storage)], capture_output=True, text=True).returncode, 0)
        active = storage / 'log/busy_lgat'
        active.write_text('busy-log')
        child = subprocess.Popen(
            [sys.executable, '-u', '-c',
             'import fcntl,sys; f=open(sys.argv[1], "r+"); fcntl.lockf(f, fcntl.LOCK_EX); print("locked"); input()',
             str(active)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'locked')
            before = self._snapshot(target)
            for extra in ([], ['--apply']):
                result = subprocess.run([str(CLI), 'unregister-db', 'busy', '--worktree', str(target), *extra],
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'PID {child.pid}', result.stderr)
                self.assertEqual(before, self._snapshot(target))
        finally:
            child.communicate(input='\n', timeout=5)

        released = subprocess.run([str(CLI), 'unregister-db', 'busy', '--worktree', str(target), '--apply'],
                                  capture_output=True, text=True)
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertEqual((target / '.cub-workenv/databases/databases.txt').read_bytes(), b'')
        self.assertFalse((target / '.cub-workenv/created-busy.json').exists())
        self.assertTrue((storage / 'data/busy').exists())
        self.assertTrue(active.exists())

    def test_unregister_orphan_receipt_unblocks_create_db(self):
        target = self.root / 'orphan'
        self.assertEqual(self.init(target).returncode, 0)
        registry = target / '.cub-workenv/databases/databases.txt'
        receipt = target / '.cub-workenv/created-testdb.json'
        registry.write_bytes(b'')
        shutil.rmtree(target / '.cub-workenv/db/testdb')

        blocked = subprocess.run([str(CLI), 'create-db', 'testdb', '--worktree', str(target),
                                  '--path', str(self.root / 'recreated')], capture_output=True, text=True)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn('provenance', blocked.stderr)

        preview = subprocess.run([str(CLI), 'unregister-db', 'testdb', '--worktree', str(target)],
                                 capture_output=True, text=True)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn('WOULD UNREGISTER testdb', preview.stdout)
        self.assertTrue(receipt.exists())

        applied = subprocess.run([str(CLI), 'unregister-db', 'testdb', '--worktree', str(target), '--apply'],
                                 capture_output=True, text=True)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertFalse(receipt.exists())
        self.assertEqual(registry.read_bytes(), b'')

        recreated = subprocess.run([str(CLI), 'create-db', 'testdb', '--worktree', str(target),
                                    '--path', str(self.root / 'recreated')], capture_output=True, text=True)
        self.assertEqual(recreated.returncode, 0, recreated.stderr)
        self.assertTrue(receipt.exists())

    def test_unregister_prune_missing_preview_and_apply(self):
        target = self.root / 'prune'
        self.assertEqual(self.init(target, '--no-db').returncode, 0)
        for name in ('missing_with_receipt', 'healthy'):
            storage = self.root / f'storage-{name}'
            self.assertEqual(subprocess.run([str(CLI), 'create-db', name, '--worktree', str(target),
                                             '--path', str(storage)], capture_output=True, text=True).returncode, 0)
        (self.root / 'storage-healthy/log/healthy_lgat').write_text('healthy-log')
        shutil.rmtree(self.root / 'storage-missing_with_receipt')

        only_data = self.root / 'only-data'
        (only_data / 'data').mkdir(parents=True)
        (only_data / 'data/only_data_exists').write_text('data')
        only_log = self.root / 'only-log'
        (only_log / 'log').mkdir(parents=True)
        (only_log / 'log/only_log_exists_lgat').write_text('log')

        registry = target / '.cub-workenv/databases/databases.txt'
        created_rows = registry.read_bytes().splitlines(keepends=True)
        header = b'# header comment\r\n'
        row_missing_no_receipt = f'missing_no_receipt {self.root}/gone/data localhost {self.root}/gone/log file:{self.root}/gone/lob\r\n'.encode()
        row_only_data = f'only_data_exists {only_data}/data localhost {only_data}/log file:{only_data}/lob\r\n'.encode()
        row_only_log = f'only_log_exists {only_log}/data localhost {only_log}/log file:{only_log}/lob\r\n'.encode()
        row_remote = b'remote_db /remote/data dbhost.example /remote/log file:/remote/lob\r\n'
        expected_after = b''.join([
            header,
            created_rows[1],  # healthy
            row_only_data,
            row_only_log,
            row_remote,
        ])
        registry.write_bytes(b''.join([
            header,
            created_rows[0],  # missing_with_receipt
            created_rows[1],  # healthy
            row_missing_no_receipt,
            row_only_data,
            row_only_log,
            row_remote,
        ]))

        orphan_missing_receipt = target / '.cub-workenv/created-orphan_missing.json'
        orphan_missing_receipt.write_text(json.dumps({
            'name': 'orphan_missing',
            'base': str(self.root / 'orphan-missing-base'),
            'registration': ['orphan_missing', str(self.root / 'orphan-missing-base/data'), 'localhost',
                             str(self.root / 'orphan-missing-base/log'), f'file:{self.root}/orphan-missing-base/lob'],
        }))
        orphan_present_base = self.root / 'orphan-present-base'
        (orphan_present_base / 'data').mkdir(parents=True)
        (orphan_present_base / 'data/orphan_present').write_text('present')
        orphan_present_receipt = target / '.cub-workenv/created-orphan_present.json'
        orphan_present_receipt.write_text(json.dumps({
            'name': 'orphan_present',
            'base': str(orphan_present_base),
            'registration': ['orphan_present', str(orphan_present_base / 'data'), 'localhost',
                             str(orphan_present_base / 'log'), f'file:{orphan_present_base}/lob'],
        }))

        before = self._snapshot(target)
        preview = subprocess.run([str(CLI), 'unregister-db', '--prune-missing', '--worktree', str(target)],
                                 capture_output=True, text=True)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        for name in ('missing_with_receipt', 'missing_no_receipt', 'orphan_missing'):
            self.assertIn(f'WOULD UNREGISTER {name}', preview.stdout)
        for name in ('healthy', 'only_data_exists', 'only_log_exists', 'remote_db', 'orphan_present'):
            self.assertNotIn(name, preview.stdout)
        self.assertEqual(before, self._snapshot(target))

        applied = subprocess.run([str(CLI), 'unregister-db', '--prune-missing', '--worktree', str(target), '--apply'],
                                 capture_output=True, text=True)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(registry.read_bytes(), expected_after)
        self.assertFalse((target / '.cub-workenv/created-missing_with_receipt.json').exists())
        self.assertFalse(orphan_missing_receipt.exists())
        self.assertTrue((target / '.cub-workenv/created-healthy.json').exists())
        self.assertTrue(orphan_present_receipt.exists())
        self.assertTrue((self.root / 'storage-healthy/data/healthy').exists())
        self.assertTrue((only_data / 'data/only_data_exists').exists())
        self.assertTrue((only_log / 'log/only_log_exists_lgat').exists())
        self.assertTrue((orphan_present_base / 'data/orphan_present').exists())

        noop = subprocess.run([str(CLI), 'unregister-db', '--prune-missing', '--worktree', str(target), '--apply'],
                              capture_output=True, text=True)
        self.assertEqual(noop.returncode, 0, noop.stderr)
        self.assertIn('No missing databases', noop.stdout)
