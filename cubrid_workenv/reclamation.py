"""Read-only evidence for releasing records, plus explicit unbound TMP socket cleanup."""
import os
from pathlib import Path
import re
import stat


def deleted_path(path):
    """Do not confuse inaccessible or dangling-symlink ancestors with deletion."""
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return True, 'worktree deleted'
        except OSError as error:
            return False, f'path inspection uncertain: {current}: {error}'
        if stat.S_ISLNK(info.st_mode):
            return False, f'path inspection uncertain: symlink {current}'
        if not stat.S_ISDIR(info.st_mode):
            return False, f'path inspection uncertain: not a directory {current}'
    return False, 'worktree still exists (stopped allocations are retained)'


def _live_unix_socket(tmp):
    prefix = str(tmp) + '/'
    for line in Path('/proc/net/unix').read_text().splitlines()[1:]:
        fields = line.split(maxsplit=7)
        if len(fields) == 8 and (fields[7] == str(tmp) or fields[7].startswith(prefix)):
            return fields[7]
    return None


def is_known_cubrid_socket_name(name, master_port=None):
    if name.startswith('sp_') and name.endswith('.sock') and len(name) > len('sp_.sock'):
        return True
    if name.startswith('cubrid_tcp_setup_server'):
        return True
    if type(master_port) is int:
        return name == f'CUBRID{master_port}'
    return bool(re.fullmatch(r'CUBRID[0-9]+', name))


def is_known_cubrid_socket(entry, master_port=None):
    """Verify entry is a non-symlink Unix socket with a known CUBRID filename."""
    path = Path(entry)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(info.st_mode):
        return False
    return is_known_cubrid_socket_name(path.name, master_port=master_port)


def process_reason(record, ignored_ancestors=()):
    roots = [record['worktree'], record['tmp']]
    if record.get('install'):
        roots.append(record['install'])
    my_uid = os.getuid()

    def matches(value):
        value = value.removesuffix(' (deleted)')
        return any(value == root or value.startswith(root + '/') for root in roots)

    for entry in Path('/proc').iterdir():
        if not entry.name.isdecimal() or int(entry.name) == os.getpid():
            continue
        words = []
        try:
            info = entry.stat()
            # An unreaped zombie has no running code or open descriptors. Its
            # environ may return EACCES instead of disappearing from /proc.
            if (entry / 'stat').read_text().rsplit(')', 1)[1].split()[0] in ('Z', 'X'):
                continue
            command = (entry / 'cmdline').read_bytes().split(b'\0')
            words = [word.decode(errors='replace') for word in command if word]
            candidate = any(Path(word).name.startswith(('cub_', 'cubrid', 'csql', 'java'))
                            for word in words[:1])
            if int(entry.name) in ignored_ancestors and not candidate:
                continue
            if any(matches(word) for word in words):
                return f'live process PID {entry.name} references allocation paths'
            # Other users cannot enter our 0700 TMP directory, and shared TCP/SHM/UDS
            # resources are checked independently; avoid EACCES on foreign environ.
            if info.st_uid != my_uid:
                continue
            try:
                environment = (entry / 'environ').read_bytes().split(b'\0')
                for item in environment:
                    key, _, value = item.partition(b'=')
                    if key.startswith(b'CUBRID') and (matches(value.decode(errors='replace')) or
                            (key == b'CUBRID_CUBRID_PORT_ID' and record.get('master_port') is not None
                             and value == str(record['master_port']).encode())):
                        return f'live owner PID {entry.name} has allocation environment'
                for link in ('cwd', 'exe'):
                    if matches(os.readlink(entry / link)):
                        return f'live process PID {entry.name} uses allocation {link}'
            except PermissionError as error:
                if candidate:
                    return f'process inspection uncertain at PID {entry.name}: {error}'
                continue
        except (FileNotFoundError, ProcessLookupError):
            continue  # Exited process (including an already dead zombie).
        except OSError as error:
            return f'process inspection uncertain at PID {entry.name}: {error}'
    return None


def inactive_reason(record, available, occupied_keys):
    deleted, reason = deleted_path(Path(record['worktree']))
    if not deleted:
        return reason
    for field in ('master_port', 'broker_port'):
        if field not in record:
            if record.get('status') == 'reset':
                continue
            return f'incomplete allocation: missing {field}'
        if not available(record[field]):
            return f'occupied or inaccessible TCP port {record[field]} ({field})'
    for field in ('broker_master_shm_id', 'broker_appl_server_shm_id'):
        if field not in record:
            if record.get('status') == 'reset':
                continue
            return f'incomplete allocation: missing {field}'
        if record[field] in occupied_keys:
            return f'SysV shared memory remains at key {record[field]:#x} ({field}); ownership uncertain'
    try:
        # Read-only TMP inspection: block on live sockets or unknown entries,
        # while allowing known unbound CUBRID socket files without unlinking.
        tmp = Path(record['tmp'])
        if tmp.is_symlink():
            return f'socket inspection uncertain: symlink {tmp}'
        live_socket = _live_unix_socket(tmp)
        if live_socket:
            return f'live Unix socket remains at {live_socket}'
        try:
            entries = list(tmp.iterdir())
        except FileNotFoundError:
            entries = []
        master_port = record.get('master_port')
        if any(not is_known_cubrid_socket(entry, master_port=master_port) for entry in entries):
            return f'socket/TMP entries remain at {tmp}; ownership uncertain'
        return process_reason(record)
    except OSError as error:
        return f'activity inspection uncertain: {error}'


def cleanup_inactive_tmp(tmp, master_port=None, *, only_if_all_clean=False):
    """Safely unlink verified unbound CUBRID sockets in tmp and rmdir if empty."""
    path = Path(tmp)
    if not path.is_absolute() or path == Path('/') or path.resolve() != path:
        return [], False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return [], False
    removed = []
    dir_removed = False
    uid = os.getuid()
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
            return [], False
        try:
            if _live_unix_socket(path):
                return [], False
        except OSError:
            return [], False
        eligible = []
        for name in sorted(os.listdir(fd)):
            try:
                entry_info = os.lstat(name, dir_fd=fd)
            except FileNotFoundError:
                continue
            if (
                stat.S_ISLNK(entry_info.st_mode)
                or not stat.S_ISSOCK(entry_info.st_mode)
                or entry_info.st_uid != uid
                or not is_known_cubrid_socket_name(name, master_port=master_port)
            ):
                if only_if_all_clean:
                    return [], False
                continue
            eligible.append(name)
        for name in eligible:
            try:
                os.unlink(name, dir_fd=fd)
            except OSError:
                continue
            removed.append(str(path / name))
        if not os.listdir(fd):
            try:
                current = path.lstat()
                if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                    path.rmdir()
                    dir_removed = True
            except OSError:
                pass
    finally:
        os.close(fd)
    return removed, dir_removed
