"""Initialization lifecycle checks at the CLI/artifact boundary.

Disposable executable fixtures represent native utility success/failure, not
CUBRID engine correctness (covered by the separate real smoke suite).
"""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

CLI = Path(__file__).resolve().parents[1] / 'bin/cub-workenv'
# Native createdb publishes one row to its selected registry. Parse its actual
# public arguments so fixture paths stay aligned with disposable storage.
REGISTER_DB = r'''while [ "$#" -gt 0 ]; do
    case "$1" in
        -F) data=$2; shift 2 ;;
        -L) log=$2; shift 2 ;;
        -B) lob=$2; shift 2 ;;
        *) previous=$last; last=$1; shift ;;
    esac
done
printf '%s %s localhost %s file:%s\n' "$previous" "$data" "$log" "$lob" >> "$CUBRID_DATABASES/databases.txt"
touch "$data/$previous"
'''


class StateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cwe-state-')
        self.root = Path(self.temp.name)
        self.install = self.root / 'install'
        (self.install / 'bin').mkdir(parents=True)
        for name in ('cubrid', 'csql'):
            path = self.install / 'bin' / name
            path.write_text('#!/bin/sh\n' + (REGISTER_DB if name == 'cubrid' else '') + 'exit 0\n')
            path.chmod(0o755)
        self.worktree = self.root / 'source'
        self.worktree.mkdir()

    def tearDown(self):
        registry = self.root / 'host/allocations.json'
        if registry.exists():
            for record in json.loads(registry.read_text()):
                shutil.rmtree(record['tmp'])
        self.temp.cleanup()

    def command(self, worktree=None, *extra):
        return [str(CLI), 'init', '--worktree', str(worktree or self.worktree),
                '--install', str(self.install), '--preset', 'debug',
                '--state-home', str(self.root / 'host'), '--port-start', '43000',
                '--port-end', '43999', *extra]

    def run_init(self, *extra):
        return subprocess.run(self.command(None, *extra), text=True, capture_output=True)

    def snapshot(self):
        return {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

    def doctor(self):
        return subprocess.run([str(CLI), 'doctor', '--worktree', str(self.worktree)],
                              text=True, capture_output=True)

    def test_repeat_ignores_changed_options_but_detects_missing_artifacts(self):
        result = self.run_init()
        self.assertEqual(result.returncode, 0, result.stderr)
        before = self.snapshot()
        result = self.run_init('--install', str(self.root / 'absent'), '--preset', 'other',
                               '--state-home', str(self.root / 'other-host'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('already initialized', result.stdout)
        self.assertEqual(before, self.snapshot())
        (self.worktree / '.cub-workenv/conf/cubrid.conf').unlink()
        before = self.snapshot()
        result = self.run_init()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('doctor', result.stderr)
        self.assertEqual(before, self.snapshot())
        diagnosis = self.doctor()
        self.assertNotEqual(diagnosis.returncode, 0)
        self.assertIn('cubrid.conf', diagnosis.stdout + diagnosis.stderr)
        self.assertEqual(before, self.snapshot())

    def test_native_failure_retains_stage_and_doctor_explains_without_changes(self):
        (self.install / 'bin/cubrid').write_text('#!/bin/sh\necho native-failure-detail >&2\nexit 9\n')
        result = self.run_init()
        self.assertNotEqual(result.returncode, 0)
        state = json.loads((self.worktree / '.cub-workenv/state.json').read_text())
        self.assertEqual(state['status'], 'preparing')
        self.assertIn('database', state.get('stage', ''))
        self.assertIn('createdb failed', state.get('error', ''))
        self.assertFalse((self.worktree / '.cub-workenv/env.sh').exists())
        before = self.snapshot()
        self.assertIn('doctor', self.run_init().stderr)
        result = self.doctor()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('database', result.stdout)
        self.assertIn('createdb-testdb.log', result.stdout)
        self.assertEqual(before, self.snapshot())

    def wait_for(self, path):
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(path.exists(), f'timed out waiting for {path}')

    def test_failure_after_allocation_preserves_work_clues(self):
        import fcntl
        host = self.root / 'host'
        host.mkdir()
        with (host / 'allocations.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process = subprocess.Popen(self.command(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                self.wait_for(self.worktree / '.cub-workenv/state.json')
                (self.worktree / '.cub-workenv/conf').mkdir()
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                stdout, stderr = self.join_processes([process])[0][1:]
        self.assertNotEqual(process.returncode, 0, stdout + stderr)
        state = json.loads((self.worktree / '.cub-workenv/state.json').read_text())
        self.assertEqual(state['stage'], 'settings')
        self.assertIn('allocation', state)
        before = self.snapshot()
        self.assertNotEqual(self.run_init().returncode, 0)
        self.assertIn('settings', self.doctor().stdout)
        self.assertEqual(before, self.snapshot())

    def test_failure_after_database_does_not_publish_environment(self):
        (self.install / 'bin/cubrid').write_text('#!/bin/sh\n' + REGISTER_DB + 'mkdir env.sh\nexit 0\n')
        result = self.run_init()
        self.assertNotEqual(result.returncode, 0)
        state = json.loads((self.worktree / '.cub-workenv/state.json').read_text())
        self.assertEqual(state['status'], 'preparing')
        self.assertEqual(state['stage'], 'environment publication')
        before = self.snapshot()
        self.assertNotEqual(self.run_init().returncode, 0)
        self.assertIn('environment publication', self.doctor().stdout)
        self.assertEqual(before, self.snapshot())

    def test_terminated_initializer_leaves_incomplete_state(self):
        (self.install / 'bin/cubrid').write_text('#!/bin/sh\nkill -KILL "$PPID"\nexit 0\n')
        result = self.run_init()
        self.assertNotEqual(result.returncode, 0)
        state = json.loads((self.worktree / '.cub-workenv/state.json').read_text())
        self.assertEqual(state['status'], 'preparing')
        self.assertFalse((self.worktree / '.cub-workenv/env.sh').exists())
        before = self.snapshot()
        self.assertIn('doctor', self.run_init().stderr)
        self.assertIn('database', self.doctor().stdout)
        self.assertEqual(before, self.snapshot())

    def test_same_worktree_serializes_but_other_worktree_can_finish(self):
        # A native process waits on an owned gate. B must finish before A is
        # released; another init of A must not invoke a second native process.
        native = self.install / 'bin/cubrid'
        native.write_text('#!/bin/sh\necho call >> calls\ntouch entered\nwhile [ -f hold ]; do sleep 0.02; done\n' + REGISTER_DB + 'exit 0\n')
        # Wait on allocation so that the gate can be inserted after initialization
        # accepts the empty root, before the native command is reached.
        import fcntl
        host = self.root / 'host'
        host.mkdir()
        processes = []
        gate = self.worktree / '.cub-workenv/hold'
        try:
            with (host / 'allocations.lock').open('w') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                first = subprocess.Popen(self.command(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                processes.append(first)
                try:
                    self.wait_for(self.worktree / '.cub-workenv/state.json')
                    gate.touch()
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
            self.wait_for(self.worktree / '.cub-workenv/entered')
            repeat = subprocess.Popen(self.command(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            processes.append(repeat)
            other = self.root / 'other'
            other.mkdir()
            # Dedicated installation also keeps the test compatible with the
            # independent PL resource allocation work in ticket 05.
            other_install = self.root / 'other-install'
            shutil.copytree(self.install, other_install)
            result = subprocess.run(self.command(other, '--install', str(other_install)),
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsNone(first.poll())
            self.assertIsNone(repeat.poll())
            records = json.loads((host / 'allocations.json').read_text())
            self.assertEqual(len(records), 2)
            self.assertEqual(len({r['master_port'] for r in records}), 2)
            self.assertEqual(len({r['tmp'] for r in records}), 2)
        finally:
            gate.unlink(missing_ok=True)
            results = self.join_processes(processes)
        for returncode, stdout, stderr in results:
            self.assertEqual(returncode, 0, stdout + stderr)
        self.assertEqual((self.worktree / '.cub-workenv/calls').read_text(), 'call\n')
        self.assertIn('already initialized', stdout)

    def join_processes(self, processes):
        # Collect every child before making assertions, including on a timeout.
        results = []
        for process in processes:
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
                stderr += '\nFixture CLI timed out and was killed.'
            results.append((process.returncode, stdout, stderr))
        return results

    def test_corrupt_state_diagnosis_and_uninitialized_diagnosis_are_read_only(self):
        before = self.snapshot()
        self.assertNotEqual(self.doctor().returncode, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.run_init().returncode, 0)
        marker = self.worktree / '.cub-workenv/state.json'
        marker.write_text('{broken')
        before = self.snapshot()
        for result in (self.run_init(), self.doctor()):
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('state', result.stderr)
            self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(before, self.snapshot())

    def require_unshare(self):
        prefix = ['unshare', '--user', '--map-root-user', '--pid', '--fork', '--mount-proc', '--ipc',
                  'setpriv', '--bounding-set=-all']
        probe = subprocess.run([*prefix, 'true'], capture_output=True, text=True)
        if probe.returncode:
            self.skipTest('Private PID/IPC namespace unavailable: ' + probe.stderr.strip())
        return prefix

    def run_switch(self, preset, install, *extra, private=True):
        cmd = [str(CLI), 'switch-preset', '--worktree', str(self.worktree),
               '--preset', preset, '--install', str(install), *extra]
        if private:
            cmd = [*self.require_unshare(), *cmd]
        return subprocess.run(cmd, text=True, capture_output=True)

    def test_switch_preset_updates_selection_and_preserves_resources_and_dbs(self):
        jdk1 = self.root / 'jdk1'
        jdk2 = self.root / 'jdk2'
        jdk1.mkdir()
        jdk2.mkdir()
        self.assertEqual(self.run_init('--java-home', str(jdk1)).returncode, 0)
        (self.worktree / '.cub-workenv/db/testdb/log/testdb_lgat').touch()
        conf = self.worktree / '.cub-workenv/conf/cubrid.conf'
        conf.write_text(conf.read_text() + '# custom-tuning\n')
        before_state = json.loads((self.worktree / '.cub-workenv/state.json').read_text())
        preserved_files = {
            str(p): p.read_bytes()
            for folder in ('conf', 'databases')
            for p in (self.worktree / '.cub-workenv' / folder).rglob('*')
            if p.is_file()
        }
        release_install = self.root / 'install-release'
        shutil.copytree(self.install, release_install)

        switched = self.run_switch('release', release_install)
        self.assertEqual(switched.returncode, 0, switched.stderr)
        self.assertIn('direnv reload', switched.stdout)
        self.assertIn('env.sh', switched.stdout)
        self.assertIn('compatibility', switched.stdout)

        after_state = json.loads((self.worktree / '.cub-workenv/state.json').read_text())
        self.assertEqual(after_state['preset'], 'release')
        self.assertEqual(after_state['install'], str(release_install))
        self.assertEqual(after_state['allocation']['install'], str(release_install))
        self.assertEqual(after_state['java_home'], str(jdk1))
        for key in ('worktree', 'master_port', 'broker_port', 'broker_master_shm_id', 'broker_appl_server_shm_id', 'tmp'):
            self.assertEqual(after_state['allocation'][key], before_state['allocation'][key])
        records = json.loads((self.root / 'host/allocations.json').read_text())
        self.assertEqual(records, [after_state['allocation']])
        after_preserved = {
            str(p): p.read_bytes()
            for folder in ('conf', 'databases')
            for p in (self.worktree / '.cub-workenv' / folder).rglob('*')
            if p.is_file()
        }
        self.assertEqual(after_preserved, preserved_files)
        env_text = (self.worktree / '.cub-workenv/env.sh').read_text()
        self.assertIn(str(release_install), env_text)
        self.assertIn('release', env_text)

        doctor = subprocess.run([str(CLI), 'doctor', '--worktree', str(self.worktree),
                                 '--preset', 'release', '--install', str(release_install)],
                                text=True, capture_output=True)
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)

        updated_jdk = self.run_switch('release_jdk2', release_install, '--java-home', str(jdk2))
        self.assertEqual(updated_jdk.returncode, 0, updated_jdk.stderr)
        jdk_state = json.loads((self.worktree / '.cub-workenv/state.json').read_text())
        self.assertEqual(jdk_state['java_home'], str(jdk2))

    def test_switch_preset_is_idempotent_when_selection_matches(self):
        self.assertEqual(self.run_init().returncode, 0)
        before = self.snapshot()
        result = self.run_switch('debug', self.install / '../install', private=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('unchanged', result.stdout)
        self.assertEqual(before, self.snapshot())

    def test_switch_preset_refuses_active_port_or_process_without_changes(self):
        import socket
        prefix = self.require_unshare()
        self.assertEqual(self.run_init().returncode, 0)
        state = json.loads((self.worktree / '.cub-workenv/state.json').read_text())
        other_install = self.root / 'install-release'
        shutil.copytree(self.install, other_install)
        before = self.snapshot()

        with socket.socket() as listener:
            listener.bind(('127.0.0.1', state['allocation']['master_port']))
            listener.listen()
            blocked_port = self.run_switch('release', other_install)
            self.assertNotEqual(blocked_port.returncode, 0)
            self.assertIn('occupied or inaccessible TCP port', blocked_port.stderr)
            self.assertEqual(before, self.snapshot())

        import os
        import sys
        sibling = (
            'import os, subprocess, sys\n'
            'env = dict(os.environ, CUBRID_TMP=os.environ["TEST_TMP"], CUBRID_CUBRID_PORT_ID=os.environ["TEST_PORT"])\n'
            'proc = subprocess.Popen(["/bin/sleep", "30"], env=env)\n'
            'try:\n'
            '    res = subprocess.run([os.environ["TEST_CLI"], "switch-preset", "--worktree", os.environ["TEST_WT"], '
            '"--preset", "release", "--install", os.environ["TEST_INST"]], text=True, capture_output=True)\n'
            '    sys.stdout.write(res.stdout)\n'
            '    sys.stderr.write(res.stderr)\n'
            '    sys.exit(res.returncode)\n'
            'finally:\n'
            '    proc.terminate()\n'
            '    proc.wait(timeout=5)\n'
        )
        child_env = dict(
            os.environ,
            TEST_TMP=state['allocation']['tmp'],
            TEST_PORT=str(state['allocation']['master_port']),
            TEST_CLI=str(CLI),
            TEST_WT=str(self.worktree),
            TEST_INST=str(other_install),
        )
        blocked_proc = subprocess.run(
            [*prefix, sys.executable, '-c', sibling],
            env=child_env, cwd='/', text=True, capture_output=True)
        self.assertNotEqual(blocked_proc.returncode, 0)
        self.assertIn('live owner PID', blocked_proc.stderr)
        self.assertEqual(before, self.snapshot())

    def test_switch_preset_refuses_invalid_install_uninitialized_or_incomplete_state(self):
        uninit = self.run_switch('release', self.install, private=False)
        self.assertNotEqual(uninit.returncode, 0)
        self.assertIn('uninitialized', uninit.stderr)
        self.assertFalse((self.worktree / '.cub-workenv').exists())

        self.assertEqual(self.run_init().returncode, 0)
        bad_install = self.root / 'bad-install'
        (bad_install / 'bin').mkdir(parents=True)
        before = self.snapshot()
        bad = self.run_switch('release', bad_install, private=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('cubrid/csql', bad.stderr)
        self.assertEqual(before, self.snapshot())

        marker = self.worktree / '.cub-workenv/state.json'
        state = json.loads(marker.read_text())
        for status in ('preparing', 'reset'):
            marker.write_text(json.dumps(dict(state, status=status)))
            before = self.snapshot()
            res = self.run_switch('release', self.install, private=False)
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(before, self.snapshot())


if __name__ == '__main__':
    unittest.main()
