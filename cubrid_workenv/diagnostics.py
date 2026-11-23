"""Read-only Linux observations. No utility execution, DB opens or reservations."""
import configparser
import json
import os
from pathlib import Path
import stat

from .database import registrations


def is_known_socket_name(name, master_port=None):
    if type(master_port) is int and name == f'CUBRID{master_port}':
        return True
    if name.startswith('sp_') and name.endswith('.sock') and len(name) >= len('sp_.sock'):
        return True
    return name.startswith('cubrid_tcp_setup_server')


def live_unix_socket_map(tmp_dir, inode_to_pids=None):
    prefix = str(tmp_dir) + '/'
    live = {}
    for line in Path('/proc/net/unix').read_text().splitlines()[1:]:
        fields = line.split(maxsplit=7)
        if len(fields) == 8 and fields[7].startswith(prefix):
            pids = live.setdefault(fields[7], set())
            if inode_to_pids:
                pids.update(inode_to_pids.get(fields[6], ()))
    return live


def scan_tmp_sockets(tmp_dir, master_port, live_paths, dir_fd=None):
    names = sorted(os.listdir(dir_fd) if dir_fd is not None else os.listdir(tmp_dir))
    entries = []
    uid = os.getuid()
    for name in names:
        if not is_known_socket_name(name, master_port):
            continue
        full_path = str(Path(tmp_dir) / name)
        try:
            info = os.lstat(name, dir_fd=dir_fd) if dir_fd is not None else os.lstat(full_path)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            status = 'symlink'
        elif not stat.S_ISSOCK(info.st_mode):
            status = 'non_socket'
        elif full_path in live_paths:
            status = 'live'
        elif info.st_uid != uid:
            status = 'stale_foreign'
        else:
            status = 'stale'
        entries.append({'name': name, 'path': full_path, 'status': status})
    return entries


def settings_problems(state):
    root = Path(state['worktree']) / '.cub-workenv'
    allocation = state['allocation']
    problems = []
    if allocation.get('install') != state.get('install'):
        problems.append(f'Selected installation {state.get("install")} differs from allocation installation {allocation.get("install")}; inspect the intended preset manually')
    for filename, expected in (
        ('cubrid.conf', {('common', 'cubrid_port_id'): allocation['master_port']}),
        ('cubrid_broker.conf', {('broker', 'master_shm_id'): allocation['broker_master_shm_id'],
                               ('%workenv', 'broker_port'): allocation['broker_port'],
                               ('%workenv', 'appl_server_shm_id'): allocation['broker_appl_server_shm_id']})):
        config = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=('#', ';'))
        try:
            with (root / 'conf' / filename).open() as stream:
                config.read_file(stream)
            for (section, key), value in expected.items():
                raw = config.get(section, key, fallback='')
                try:
                    actual = int(raw, 16 if 'shm_id' in key else 10)
                except ValueError:
                    actual = None
                if actual != value:
                    problems.append(f'{filename} [{section}] {key}={raw!r} differs from allocation {value}')
            for section in config.sections():
                if filename == 'cubrid_broker.conf' and section.startswith('%') and section != '%workenv':
                    if config.get(section, 'service', fallback='on').lower() not in ('off', 'no', 'false', '0'):
                        problems.append(f'{filename} [{section}]: enabled broker uses unallocated resources; inspect its BROKER_PORT/APPL_SERVER_SHM_ID and record an explicit allocation manually')
                if filename == 'cubrid.conf' and section.startswith('@'):
                    raw = config.get(section, 'cubrid_port_id', fallback=str(allocation['master_port']))
                    if raw != str(allocation['master_port']):
                        problems.append(f'{filename} [{section}] cubrid_port_id={raw} differs from allocation {allocation["master_port"]}')
                for key, value in config.items(section):
                    if key == 'file_lock' and value.lower() in ('no', 'off', 'false', '0'):
                        problems.append(f'{filename} [{section}] file_lock={value}: native DB locking is disabled; restore file_lock=yes before shared storage use (docs/doctor.md)')
                    if filename == 'cubrid.conf' and key == 'stored_procedure_uds' and value.lower() in ('no', 'off', 'false', '0'):
                        problems.append(f'{filename} [{section}] stored_procedure_uds={value}: allocated PL socket isolation is disabled; inspect TCP configuration manually')
        except (OSError, configparser.Error) as error:
            problems.append(f'Cannot inspect {filename}: {error}')
    if os.environ.get('CUBRID_CONF_FILE') == str(root / 'conf/cubrid.conf'):
        value = os.environ.get('CUBRID_FILE_LOCK', '')
        if value.lower() in ('no', 'off', 'false', '0'):
            problems.append(f'Current selected environment CUBRID_FILE_LOCK={value}: native DB locking is disabled; correct the launch environment manually')
    return problems


def database_rows(worktree):
    return registrations((Path(worktree) / '.cub-workenv/databases/databases.txt').read_bytes())


def registry_problems(worktree):
    problems = []
    databases = []
    try:
        rows = database_rows(worktree)
    except (OSError, ValueError) as error:
        return {}, [], [f'Cannot inspect DB registry: {error}']
    for name, fields in rows.items():
        if len(fields) not in (4, 5):
            problems.append(f'DB {name}: malformed registry row; expected name/data/host/log with optional LOB')
            databases.append({'name': name, 'host': None, 'data': None, 'log': None, 'lob': None, 'verified': False, 'malformed': True})
            continue
        # Remote and non-file LOB registrations are valid CUBRID extensions;
        # report our inspection boundary, never declare their storage corrupt.
        if fields[2] != 'localhost' or (len(fields) == 5 and not fields[4].startswith('file:')):
            databases.append({
                'name': name,
                'host': fields[2],
                'data': fields[1],
                'log': fields[3],
                'lob': fields[4] if len(fields) == 5 else None,
                'verified': False,
                'malformed': False,
            })
            continue
        paths = [Path(fields[1]), Path(fields[3])]
        if len(fields) == 5:
            paths.append(Path(fields[4][5:]))
        for path in paths:
            if not path.is_absolute() or not path.is_dir():
                problems.append(f'DB {name}: missing or inaccessible absolute storage directory {path}')
        for path in (paths[0] / name, paths[1] / (name + '_lgat')):
            if not path.is_file():
                problems.append(f'DB {name}: missing physical volume or active log {path}; preserve storage and inspect registration manually')
        databases.append({
            'name': name,
            'host': 'localhost',
            'data': str(paths[0]),
            'log': str(paths[1]),
            'lob': str(paths[2]) if len(paths) == 3 else None,
            'verified': True,
            'malformed': False,
        })
    return rows, databases, problems


def process_snapshot():
    processes = {}
    inaccessible = 0
    for directory in Path('/proc').glob('[0-9]*'):
        try:
            env = dict(item.split(b'=', 1) for item in (directory / 'environ').read_bytes().split(b'\0') if b'=' in item)
            sockets = set()
            for fd in (directory / 'fd').iterdir():
                try:
                    target = os.readlink(fd)
                    if target.startswith('socket:['):
                        sockets.add(target[8:-1])
                except FileNotFoundError:
                    pass
            processes[int(directory.name)] = (env, sockets)
        except (FileNotFoundError, ProcessLookupError):
            pass
        except PermissionError:
            inaccessible += 1
    return processes, inaccessible


def owner_worktree(pid, processes, records, active_log=None):
    """Require exact instance environment, and DB inode when attributing a DB."""
    if pid not in processes:
        return None
    env = processes[pid][0]
    matches = []
    for record in records:
        try:
            root = Path(record['worktree']) / '.cub-workenv'
            expected = {'CUBRID': record['install'], 'CUBRID_CONF_FILE': str(root / 'conf/cubrid.conf'),
                        'CUBRID_DATABASES': str(root / 'databases'), 'CUBRID_TMP': record['tmp'],
                        'CUBRID_CUBRID_PORT_ID': str(record['master_port'])}
            if not all(env.get(key.encode()) == str(value).encode() for key, value in expected.items()):
                continue
            if active_log is not None:
                rows = database_rows(record['worktree'])
                if not any(len(fields) in (4, 5) and fields[2] == 'localhost' and (Path(fields[3]) / (name + '_lgat')).samefile(active_log)
                           for name, fields in rows.items()):
                    continue
            matches.append(record['worktree'])
        except (OSError, ValueError, KeyError):
            continue
    return matches[0] if len(matches) == 1 else None


def lock_owners(lines, stat_info):
    """Yield holders for one inode; blocked lock requests are not owners."""
    identity = (os.major(stat_info.st_dev), os.minor(stat_info.st_dev), stat_info.st_ino)
    for line in lines:
        parts = line.split()
        if len(parts) < 6 or parts[1] == '->':
            continue
        device = parts[5].split(':')
        if len(device) == 3 and (int(device[0], 16), int(device[1], 16), int(device[2])) == identity:
            yield int(parts[4])


def resource_observations(state, rows):
    problems = []
    observations = {
        'process_inspection': None,
        'resources': {
            'tcp': [],
            'unix_sockets': [],
            'stale_sockets': [],
            'shm': [],
            'db_locks': [],
        },
    }
    allocation = state['allocation']
    path = Path(state['state_home']) / 'allocations.json'
    try:
        records = json.loads(path.read_text())
        if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
            raise ValueError('expected allocation objects')
    except (OSError, ValueError) as error:
        return [], {}, observations, [f'Cannot inspect allocation records: {error}']
    for record in records:
        if record == allocation:
            continue
        for keys in (('master_port', 'broker_port'), ('broker_master_shm_id', 'broker_appl_server_shm_id'), ('tmp',), ('install',)):
            for key in keys:
                if allocation.get(key) is not None and allocation[key] in [record.get(k) for k in keys]:
                    problems.append(f'Allocation conflict: {key}={allocation[key]} also recorded for {record.get("worktree", "unknown worktree")}')
    processes, inaccessible = process_snapshot()
    observations['process_inspection'] = {'inaccessible_pids': inaccessible}
    inode_to_pids = {}
    for pid, (env, sockets) in processes.items():
        for inode in sockets:
            inode_to_pids.setdefault(inode, set()).add(pid)
        if owner_worktree(pid, processes, records) == state['worktree']:
            value = env.get(b'CUBRID_FILE_LOCK', b'').decode(errors='replace')
            if value.lower() in ('no', 'off', 'false', '0'):
                problems.append(f'PID {pid} CUBRID_FILE_LOCK={value}: native DB locking is disabled by process environment; correct the launch environment manually before shared storage use')

    def owner_entries(pids):
        owners = [{'pid': pid, 'worktree': owner_worktree(pid, processes, records)} for pid in sorted(pids)]
        confirmed = bool(owners) and all(o['worktree'] == state['worktree'] for o in owners)
        return owners, confirmed

    try:
        for table in ('tcp', 'tcp6'):
            for line in (Path('/proc/net') / table).read_text().splitlines()[1:]:
                fields = line.split()
                port = int(fields[1].split(':')[1], 16)
                if port in (allocation['master_port'], allocation['broker_port']) and fields[3] != '06':
                    owners, confirmed = owner_entries(inode_to_pids.get(fields[9], ()))
                    observations['resources']['tcp'].append({
                        'port': port,
                        'protocol': table,
                        'owners': owners,
                        'confirmed': confirmed,
                    })
                    if not confirmed:
                        problems.append(f'TCP {port}: occupancy conflicts with allocation or owner is unconfirmed; inspect PID and resource manually')
        unix_pids = live_unix_socket_map(allocation['tmp'], inode_to_pids)
        live_paths = set(unix_pids)
        for sock_path in sorted(unix_pids):
            owners, confirmed = owner_entries(unix_pids[sock_path])
            observations['resources']['unix_sockets'].append({
                'path': sock_path,
                'owners': owners,
                'confirmed': confirmed,
            })
            if not confirmed:
                problems.append(f'Unix socket {sock_path}: occupancy conflicts with allocation or owner is unconfirmed; inspect PID and resource manually')
        tmp = Path(allocation['tmp'])
        if tmp.is_symlink():
            problems.append(f'Allocation TMP path {tmp} is a symlink; inspect manually')
        elif tmp.is_dir():
            for entry in scan_tmp_sockets(tmp, allocation['master_port'], live_paths):
                if entry['status'] == 'stale':
                    observations['resources']['stale_sockets'].append(entry['path'])
                    problems.append(f"Unix socket path {entry['path']}: stale or unconfirmed filesystem entry; inspect its owner manually or preview cleanup with cub-workenv clean-sockets")
                elif entry['status'] == 'stale_foreign':
                    observations['resources']['stale_sockets'].append(entry['path'])
                    problems.append(f"Unix socket path {entry['path']}: stale or unconfirmed filesystem entry; inspect its owner manually before any removal")
                elif entry['status'] in ('symlink', 'non_socket'):
                    problems.append(f"Unix socket path {entry['path']}: stale or unconfirmed filesystem entry; inspect its owner manually before any removal")
        for line in Path('/proc/sysvipc/shm').read_text().splitlines()[1:]:
            fields = line.split()
            if int(fields[0]) in (allocation['broker_master_shm_id'], allocation['broker_appl_server_shm_id']):
                # Creator PID is historical. Attribute only if still alive and
                # actually mapped to the segment, not merely a reused PID.
                key = int(fields[0])
                pids = set()
                for pid in processes:
                    try:
                        if f'/SYSV{key:08x}' in Path(f'/proc/{pid}/maps').read_text():
                            pids.add(pid)
                    except (OSError, ValueError):
                        pass
                owners, confirmed = owner_entries(pids)
                observations['resources']['shm'].append({
                    'key': key,
                    'key_hex': f'{key:#x}',
                    'owners': owners,
                    'confirmed': confirmed,
                })
                if not confirmed:
                    problems.append(f'SysV shared memory {key:#x}: occupancy conflicts with allocation or owner is unconfirmed; inspect PID and resource manually')
        locks = Path('/proc/locks').read_text().splitlines()
        for name, fields in rows.items():
            if len(fields) not in (4, 5) or fields[2] != 'localhost':
                continue
            active = Path(fields[3]) / (name + '_lgat')
            try:
                stat_info = active.stat()
            except OSError:
                continue
            for pid in lock_owners(locks, stat_info):
                owner = owner_worktree(pid, processes, records, active)
                observations['resources']['db_locks'].append({
                    'database': name,
                    'pid': pid,
                    'worktree': owner,
                    'path': str(active),
                })
    except (OSError, ValueError, IndexError) as error:
        problems.append(f'Cannot completely inspect live resources: {error}; inspect manually')
    return records, processes, observations, problems


def explain_native_error(path, records, processes):
    """Echo native output verbatim; historical errors alone cannot prove ownership."""
    import pwd
    import re
    import socket
    text = path.read_text(errors='replace')
    confirmed_owners = []
    for match in re.finditer(r'in use by user (\S+) on process (\d+) of host (\S+)', text):
        user, pid, host = match.groups()
        pid = int(pid)
        if host != socket.gethostname():
            continue
        try:
            if pwd.getpwuid(Path(f'/proc/{pid}').stat().st_uid).pw_name != user:
                continue
            for volume in re.findall(r'"([^"\n]+_lgat)"', text):
                active = Path(volume)
                stat_info = active.stat()
                if pid in lock_owners(Path('/proc/locks').read_text().splitlines(), stat_info):
                    owner = owner_worktree(pid, processes, records, active)
                    if owner:
                        confirmed_owners.append({'pid': pid, 'worktree': owner, 'active_log': str(active)})
        except (OSError, KeyError, ValueError):
            pass
    return {
        'path': str(path),
        'text': text,
        'confirmed_owners': confirmed_owners,
        'confirmed': bool(confirmed_owners),
    }
