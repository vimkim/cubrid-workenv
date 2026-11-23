"""Environment loading through the public CLI and generated bash artifact."""
import json
import os
from pathlib import Path
import subprocess
import unittest
import test_cli

CLI = test_cli.CLI


class EnvironmentTest(unittest.TestCase):
    setUp = test_cli.AllocationAndPreservationTest.setUp
    tearDown = test_cli.AllocationAndPreservationTest.tearDown
    init = test_cli.AllocationAndPreservationTest.init
    require_unshare = test_cli.AllocationAndPreservationTest.require_unshare
    def test_loading_preserves_tools_and_rejects_partial_inherited_runtime(self):
        worktree = self.root / 'source'
        result = self.init(worktree)
        self.assertEqual(result.returncode, 0, result.stderr)
        artifact = worktree / '.cub-workenv/env.sh'
        env = dict(os.environ, CUBRID='/old/install', CUBRID_TMP='/old/tmp',
                   CUBRID_CUBRID_PORT_ID='12345', PATH='/tools/bin:/old/install/bin:/usr/bin:/bin',
                   LD_LIBRARY_PATH='/tools/lib:/old/install/lib', PRESET_MODE='debug')
        script = 'source "$1"; source "$1"; status=$?; /usr/bin/python3 -c "import os,json; print(json.dumps(dict(os.environ)))"; exit "$status"'
        def load():
            return subprocess.run(['bash', '-c', script, 'bash', str(artifact)], env=env,
                                  text=True, capture_output=True, cwd=worktree)
        loaded = load()
        self.assertEqual(loaded.returncode, 0, loaded.stderr)
        values = json.loads(loaded.stdout)
        self.assertIn('/tools/bin', values['PATH'])
        self.assertNotIn('/old/install/bin', values['PATH'])
        self.assertIn('/tools/lib', values['LD_LIBRARY_PATH'])
        state_path = worktree / '.cub-workenv/state.json'
        state = json.loads(state_path.read_text())
        selected_install = Path(state['install'])
        self.assertEqual(values['PATH'].split(':').count(str(selected_install / 'bin')), 1)
        self.assertEqual(values['LD_LIBRARY_PATH'].split(':').count(str(selected_install / 'lib')), 1)
        self.assertEqual(values['CUBRID_BROKER_CONF_FILE'], str(worktree / '.cub-workenv/conf/cubrid_broker.conf'))
        if state.get('java_home'):
            self.assertEqual(values['CUBRID_JAVA_HOME'], state['java_home'])
        state['status'] = 'preparing'
        state_path.write_text(json.dumps(state))
        partial = load()
        self.assertNotEqual(partial.returncode, 0)
        values = json.loads(partial.stdout)
        self.assertNotIn('CUBRID_TMP', values)
        self.assertNotIn('CUBRID_CUBRID_PORT_ID', values)
        self.assertNotIn('/old/install/bin', values['PATH'])

    def test_public_loader_matches_preset_and_install_and_cleans_on_error(self):
        worktree = self.root / 'source'
        self.assertEqual(self.init(worktree).returncode, 0)
        for extra, expected in (([], 0), (['--preset', 'release'], 1),
                                (['--install', str(self.root / 'other-install')], 1)):
            result = subprocess.run([str(CLI), 'env', '--worktree', str(worktree), *extra],
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, expected, result.stderr)
            loaded = subprocess.run(['bash', '-c', result.stdout + '\nprintf "ready=%s tmp=%s" "${CUBRID_RUNTIME_READY:-}" "${CUBRID_TMP:-}"'],
                                    env=dict(os.environ, PRESET_MODE='debug', CUBRID='/old', CUBRID_TMP='/old/tmp'),
                                    text=True, capture_output=True)
            if expected:
                self.assertIn('doctor', result.stderr)
                self.assertIn('cub-workenv switch-preset', result.stderr)
                self.assertEqual(loaded.stdout, 'ready=0 tmp=')
            else:
                self.assertIn('ready=1 tmp=', loaded.stdout)

    def test_missing_environment_emits_build_only_cleanup_without_writes(self):
        worktree = self.root / 'empty'
        worktree.mkdir()
        result = subprocess.run([str(CLI), 'env', '--worktree', str(worktree)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('init explicitly', result.stderr)
        self.assertEqual(list(worktree.iterdir()), [])

    def test_env_skips_duplicate_python_while_direct_source_enforces_guard(self):
        worktree = self.root / 'source'
        self.assertEqual(self.init(worktree).returncode, 0)
        artifact = worktree / '.cub-workenv/env.sh'
        spy_bin = self.root / 'spy-bin'
        spy_bin.mkdir()
        spy_log = self.root / 'python-calls.log'
        spy = spy_bin / 'python3'
        spy.write_text('#!/bin/sh\nprintf "called\\n" >> "$CWE_SPY_LOG"\nexec /usr/bin/python3 "$@"\n')
        spy.chmod(0o755)
        env = dict(os.environ, PATH=f'{spy_bin}:{os.environ["PATH"]}',
                   CWE_SPY_LOG=str(spy_log), PRESET_MODE='debug')

        loaded_cli = subprocess.run([str(CLI), 'env', '--worktree', str(worktree), '--preset', 'debug'],
                                    text=True, capture_output=True)
        self.assertEqual(loaded_cli.returncode, 0, loaded_cli.stderr)
        self.assertIn('_CWE_VERIFIED=', loaded_cli.stdout)

        # Using cub-workenv env skips the second python3 startup and unsets _CWE_VERIFIED.
        via_env = subprocess.run(
            ['bash', '-c', loaded_cli.stdout + '\nprintf "ready=%s leaked=%s" "${CUBRID_RUNTIME_READY:-}" "${_CWE_VERIFIED+set}${_cwe_verified+set}"'],
            env=env, text=True, capture_output=True)
        self.assertEqual(via_env.returncode, 0, via_env.stderr)
        self.assertEqual(via_env.stdout, 'ready=1 leaked=')
        self.assertFalse(spy_log.exists())

        # Direct source after env cannot reuse a stale _CWE_VERIFIED and runs python3 once.
        after_env = subprocess.run(
            ['bash', '-c', loaded_cli.stdout + '\nsource "$1"\nprintf "ready=%s" "${CUBRID_RUNTIME_READY:-}"', 'bash', str(artifact)],
            env=env, text=True, capture_output=True)
        self.assertEqual(after_env.returncode, 0, after_env.stderr)
        self.assertEqual(after_env.stdout, 'ready=1')
        self.assertEqual(spy_log.read_text().splitlines(), ['called'])

        # Mismatched PRESET_MODE still fails even when _CWE_VERIFIED matches state.json.
        bad_preset = subprocess.run(
            ['bash', '-c', loaded_cli.stdout + '\nstatus=$?\nprintf "status=%s ready=%s" "$status" "${CUBRID_RUNTIME_READY:-}"'],
            env=dict(env, PRESET_MODE='release'), text=True, capture_output=True)
        self.assertEqual(bad_preset.stdout, 'status=1 ready=0')
        self.assertEqual(len(spy_log.read_text().splitlines()), 2)

        # Failed cub-workenv env clears any stale _CWE_VERIFIED in the shell.
        failed_env = subprocess.run([str(CLI), 'env', '--worktree', str(worktree), '--preset', 'release'],
                                    text=True, capture_output=True)
        self.assertNotEqual(failed_env.returncode, 0)
        cleared = subprocess.run(
            ['bash', '-c', '_CWE_VERIFIED=stale\n' + failed_env.stdout + '\nprintf "ready=%s leaked=%s" "${CUBRID_RUNTIME_READY:-}" "${_CWE_VERIFIED+set}"'],
            text=True, capture_output=True)
        self.assertEqual(cleared.stdout, 'ready=0 leaked=')

        # Direct source without cub-workenv env runs the python3 guard and catches incomplete state.
        spy_log.unlink()
        direct = subprocess.run(
            ['bash', '-c', 'source "$1"\nprintf "ready=%s" "${CUBRID_RUNTIME_READY:-}"', 'bash', str(artifact)],
            env=env, text=True, capture_output=True)
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertEqual(direct.stdout, 'ready=1')
        self.assertEqual(spy_log.read_text().splitlines(), ['called'])

        state_path = worktree / '.cub-workenv/state.json'
        state = json.loads(state_path.read_text())
        state['status'] = 'preparing'
        state_path.write_text(json.dumps(state))
        broken = subprocess.run(
            ['bash', '-c', 'source "$1"; status=$?; printf "ready=%s" "${CUBRID_RUNTIME_READY:-}"; exit "$status"', 'bash', str(artifact)],
            env=env, text=True, capture_output=True)
        self.assertNotEqual(broken.returncode, 0)
        self.assertEqual(broken.stdout, 'ready=0')
        self.assertEqual(len(spy_log.read_text().splitlines()), 2)

    def test_env_loads_updated_selection_after_switch_preset(self):
        import shutil
        prefix = self.require_unshare()
        worktree = self.root / 'source'
        self.assertEqual(self.init(worktree).returncode, 0)
        old_state = json.loads((worktree / '.cub-workenv/state.json').read_text())
        old_install = Path(old_state['install'])
        new_install = self.root / 'release-install'
        shutil.copytree(self.install, new_install)

        switched = subprocess.run([*prefix, str(CLI), 'switch-preset', '--worktree', str(worktree),
                                   '--preset', 'release', '--install', str(new_install)],
                                  text=True, capture_output=True)
        self.assertEqual(switched.returncode, 0, switched.stderr)

        stale = subprocess.run([str(CLI), 'env', '--worktree', str(worktree),
                                '--preset', 'debug', '--install', str(old_install)],
                               text=True, capture_output=True)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn('cub-workenv switch-preset', stale.stderr)
        self.assertIn('doctor', stale.stderr)

        current = subprocess.run([str(CLI), 'env', '--worktree', str(worktree),
                                  '--preset', 'release', '--install', str(new_install)],
                                 text=True, capture_output=True)
        self.assertEqual(current.returncode, 0, current.stderr)
        env = dict(os.environ, CUBRID=str(old_install), PRESET_MODE='release',
                   PATH=f'{old_install / "bin"}:/tools/bin:/usr/bin:/bin',
                   LD_LIBRARY_PATH=f'{old_install / "lib"}:/tools/lib')
        loaded = subprocess.run(
            ['bash', '-c', current.stdout + '\n/usr/bin/python3 -c "import os,json; print(json.dumps(dict(os.environ)))"'],
            env=env, text=True, capture_output=True)
        self.assertEqual(loaded.returncode, 0, loaded.stderr)
        values = json.loads(loaded.stdout)
        self.assertEqual(values['CUBRID'], str(new_install))
        self.assertEqual(values['CUBRID_TMP'], old_state['allocation']['tmp'])
        self.assertEqual(values['CUBRID_CUBRID_PORT_ID'], str(old_state['allocation']['master_port']))
        self.assertIn(str(new_install / 'bin'), values['PATH'])
        self.assertNotIn(str(old_install / 'bin'), values['PATH'])
        self.assertIn('/tools/bin', values['PATH'])
        self.assertIn(str(new_install / 'lib'), values['LD_LIBRARY_PATH'])
        self.assertNotIn(str(old_install / 'lib'), values['LD_LIBRARY_PATH'])
        self.assertIn('/tools/lib', values['LD_LIBRARY_PATH'])
