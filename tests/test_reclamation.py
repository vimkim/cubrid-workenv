"""Run real process evidence in a private PID namespace, plus unit checks."""
import os
from pathlib import Path
import socket
import subprocess
import shutil
import tempfile
import unittest
from unittest.mock import patch

from cubrid_workenv.reclamation import (
    cleanup_inactive_tmp,
    inactive_reason,
    is_known_cubrid_socket,
    process_reason,
)


class ReclamationNamespaceTest(unittest.TestCase):
    def test_reclamation_public_cli_cases(self):
        if not shutil.which('unshare') or not shutil.which('setpriv'):
            self.skipTest('Linux unshare and setpriv required for isolated process evidence')
        prefix = ['unshare', '--user', '--map-root-user', '--pid', '--fork', '--mount-proc', '--ipc',
                  'setpriv', '--bounding-set=-all']
        probe = subprocess.run([*prefix, 'true'], capture_output=True, text=True)
        if probe.returncode:
            self.skipTest('Private PID/proc namespace unavailable: ' + probe.stderr.strip())
        result = subprocess.run([*prefix, 'python3', str(Path(__file__).with_name('reclamation_cases.py')), '-v'],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class ReclamationUnitTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cwe-reclaim-unit-')
        self.root = Path(self.temp.name)
        self.worktree = self.root / 'worktree'
        self.install = self.root / 'install'
        self.tmp = self.root / 'tmp'
        self.tmp.mkdir(mode=0o700)
        self.record = {
            'worktree': str(self.worktree),
            'install': str(self.install),
            'tmp': str(self.tmp),
            'master_port': 47000,
            'broker_port': 47001,
            'broker_master_shm_id': 0x62710000,
            'broker_appl_server_shm_id': 0x62710001,
        }

    def tearDown(self):
        self.temp.cleanup()

    def _make_fake_proc(self, pid, cmdline, environ_mode=0o000):
        proc = self.root / 'proc'
        proc.mkdir(exist_ok=True)
        entry = proc / str(pid)
        entry.mkdir(exist_ok=True)
        (entry / 'stat').write_text(f'{pid} (proc) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 1 0 0\n')
        (entry / 'cmdline').write_bytes(cmdline)
        env_file = entry / 'environ'
        if env_file.exists():
            env_file.chmod(0o600)
        env_file.write_bytes(b'PATH=/usr/bin\x00')
        env_file.chmod(environ_mode)
        return proc, env_file

    def _patch_proc(self, proc_dir, unix_file=None):
        real_path = Path

        def fake_path(*args, **kwargs):
            target = real_path(*args, **kwargs)
            if target == real_path('/proc'):
                return proc_dir
            if unix_file is not None and target == real_path('/proc/net/unix'):
                return unix_file
            return target

        return patch('cubrid_workenv.reclamation.Path', side_effect=fake_path)

    def test_foreign_uid_cub_master_eacces_is_skipped_and_cmdline_match_blocks(self):
        proc, env_file = self._make_fake_proc(99999, b'/other/install/bin/cub_master\x00')
        try:
            with self._patch_proc(proc), patch('cubrid_workenv.reclamation.os.getuid', return_value=os.getuid() + 1):
                self.assertIsNone(process_reason(self.record))
            (proc / '99999/cmdline').write_bytes(f"{self.install}/bin/cub_master\x00".encode())
            with self._patch_proc(proc), patch('cubrid_workenv.reclamation.os.getuid', return_value=os.getuid() + 1):
                reason = process_reason(self.record)
            self.assertIsNotNone(reason)
            self.assertIn('references allocation paths', reason)
        finally:
            env_file.chmod(0o600)

    def test_same_uid_eacces_skips_non_candidate_and_fails_closed_for_candidate(self):
        proc, env_file = self._make_fake_proc(99999, b'(sd-pam)\x00')
        try:
            with self._patch_proc(proc):
                self.assertIsNone(process_reason(self.record))
            (proc / '99999/cmdline').write_bytes(b'/usr/bin/gnome-keyring-daemon\x00--daemonize\x00')
            with self._patch_proc(proc):
                self.assertIsNone(process_reason(self.record))
            (proc / '99999/cmdline').write_bytes(b'/opt/cubrid/bin/cub_master\x00')
            with self._patch_proc(proc):
                reason = process_reason(self.record)
            self.assertIsNotNone(reason)
            self.assertIn('process inspection uncertain at PID 99999', reason)
        finally:
            env_file.chmod(0o600)

    def test_is_known_cubrid_socket_patterns_and_symlink_safety(self):
        known_names = [
            'sp_testdb.sock',
            'CUBRID47000',
            'cubrid_tcp_setup_server',
            'cubrid_tcp_setup_server_1234',
        ]
        for name in known_names:
            sock_path = self.tmp / name
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(sock_path))
            self.assertTrue(is_known_cubrid_socket(sock_path, master_port=47000), name)

        self.assertFalse(is_known_cubrid_socket(self.tmp / 'CUBRID47000', master_port=47002))
        self.assertTrue(is_known_cubrid_socket(self.tmp / 'CUBRID47000', master_port=None))

        bad_sock = self.tmp / 'CUBRIDabc'
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(bad_sock))
        self.assertFalse(is_known_cubrid_socket(bad_sock, master_port=None))

        other_sock = self.tmp / 'other.sock'
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(other_sock))
        self.assertFalse(is_known_cubrid_socket(other_sock, master_port=47000))

        reg_file = self.tmp / 'sp_regular.sock'
        reg_file.write_text('not a socket')
        self.assertFalse(is_known_cubrid_socket(reg_file, master_port=47000))

        subdir = self.tmp / 'sp_dir.sock'
        subdir.mkdir()
        self.assertFalse(is_known_cubrid_socket(subdir, master_port=47000))

        link_path = self.tmp / 'sp_link.sock'
        link_path.symlink_to(self.tmp / 'sp_testdb.sock')
        self.assertFalse(is_known_cubrid_socket(link_path, master_port=47000))

    def test_inactive_reason_handles_unbound_live_and_unknown_tmp_entries(self):
        proc = self.root / 'proc'
        proc.mkdir()
        sp_sock = self.tmp / 'sp_testdb.sock'
        cub_sock = self.tmp / 'CUBRID47000'
        with socket.socket(socket.AF_UNIX) as s1, socket.socket(socket.AF_UNIX) as s2:
            s1.bind(str(sp_sock))
            s2.bind(str(cub_sock))

        with self._patch_proc(proc):
            self.assertIsNone(inactive_reason(self.record, lambda _p: True, set()))
        self.assertTrue(sp_sock.exists())
        self.assertTrue(cub_sock.exists())

        sp_sock.unlink()
        with socket.socket(socket.AF_UNIX) as live:
            live.bind(str(sp_sock))
            with self._patch_proc(proc):
                reason = inactive_reason(self.record, lambda _p: True, set())
            self.assertIn('live Unix socket', reason)

        unknown = self.tmp / 'notes.txt'
        unknown.write_text('keep')
        with self._patch_proc(proc):
            reason = inactive_reason(self.record, lambda _p: True, set())
        self.assertIn('socket/TMP', reason)
        unknown.unlink()

        symlink = self.tmp / 'sp_symlink.sock'
        symlink.symlink_to(cub_sock)
        with self._patch_proc(proc):
            reason = inactive_reason(self.record, lambda _p: True, set())
        self.assertIn('socket/TMP', reason)

    def test_cleanup_inactive_tmp(self):
        # 1. Known unbound sockets only -> unlinks sockets and removes dir.
        s1 = self.tmp / 'sp_testdb.sock'
        s2 = self.tmp / 'CUBRID47000'
        s3 = self.tmp / 'cubrid_tcp_setup_server_1'
        for path in (s1, s2, s3):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(path))
        removed, dir_removed = cleanup_inactive_tmp(self.tmp, master_port=47000)
        self.assertEqual(removed, sorted([str(s1), str(s2), str(s3)]))
        self.assertTrue(dir_removed)
        self.assertFalse(self.tmp.exists())

        # 2. Mixed known socket + unknown file + symlink -> removes only known socket, keeps dir.
        self.tmp.mkdir(mode=0o700)
        external = self.root / 'ext.sock'
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(external))
        known = self.tmp / 'sp_one.sock'
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(known))
        unknown = self.tmp / 'extra.txt'
        unknown.write_text('keep')
        symlink = self.tmp / 'sp_link.sock'
        symlink.symlink_to(external)
        removed, dir_removed = cleanup_inactive_tmp(self.tmp, master_port=47000)
        self.assertEqual(removed, [str(known)])
        self.assertFalse(dir_removed)
        self.assertFalse(known.exists())
        self.assertTrue(unknown.exists())
        self.assertTrue(symlink.is_symlink())
        self.assertTrue(external.exists())
        unknown.unlink()
        symlink.unlink()

        # 3. Live bound socket in tmp -> refuses cleanup completely.
        stale = self.tmp / 'CUBRID47000'
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(stale))
        live_path = self.tmp / 'sp_live.sock'
        with socket.socket(socket.AF_UNIX) as live:
            live.bind(str(live_path))
            removed, dir_removed = cleanup_inactive_tmp(self.tmp, master_port=47000)
            self.assertEqual((removed, dir_removed), ([], False))
            self.assertTrue(stale.exists())
            self.assertTrue(live_path.exists())
        live_path.unlink()

        # 4. Symlink tmp -> refuses cleanup and preserves target.
        link_tmp = self.root / 'link_tmp'
        link_tmp.symlink_to(self.tmp)
        self.assertEqual(cleanup_inactive_tmp(link_tmp, master_port=47000), ([], False))
        self.assertTrue(stale.exists())
        link_tmp.unlink()

        # 5. Foreign UID tmp -> refuses cleanup.
        with patch('cubrid_workenv.reclamation.os.getuid', return_value=os.getuid() + 1):
            self.assertEqual(cleanup_inactive_tmp(self.tmp, master_port=47000), ([], False))
        self.assertTrue(stale.exists())

        # 6. Missing tmp and master_port=None fallback.
        self.assertEqual(cleanup_inactive_tmp(self.root / 'missing', master_port=47000), ([], False))
        self.assertEqual(cleanup_inactive_tmp(self.tmp, master_port=None), ([str(stale)], True))
        self.assertFalse(self.tmp.exists())
