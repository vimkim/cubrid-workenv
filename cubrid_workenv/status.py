"""Read-only host-wide status across all allocated work environments."""
import json
import os
from pathlib import Path

from .diagnostics import database_rows, lock_owners, owner_worktree, process_snapshot, scan_tmp_sockets
from .doctor import read_state
from .lifecycle import default_state_home
from .reclamation import deleted_path

ACTIVITY_ORDER = {'conflict': 0, 'active': 1, 'dormant': 2}


def _sanitize(value):
    """Escape ASCII control characters while preserving UTF-8 and normal text."""
    if value is None:
        return '-'
    return ''.join(
        f'\\x{ord(ch):02x}' if ord(ch) < 32 or ord(ch) == 127 else ch
        for ch in str(value)
    )


def _load_records(home):
    if home.is_symlink():
        raise ValueError(f'Symlinked allocation state home: {home}')
    if not home.exists():
        return []
    if not home.is_dir():
        raise ValueError(f'Allocation state home is not a directory: {home}')
    registry = home / 'allocations.json'
    if registry.is_symlink():
        raise ValueError(f'Symlinked allocation registry: {registry}')
    if not registry.exists():
        return []
    if not registry.is_file():
        raise ValueError(f'Allocation registry is not a regular file: {registry}')
    try:
        records = json.loads(registry.read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f'Cannot read allocation registry {registry}: {error}') from error
    if not isinstance(records, list) or not all(isinstance(r, dict) and isinstance(r.get('worktree'), str) for r in records):
        raise ValueError(f'Invalid allocation registry {registry}: expected list of allocation objects')
    if len({r['worktree'] for r in records}) != len(records):
        raise ValueError(f'Duplicate worktree records in {registry}; inspect manually')
    return records


def _collect_host_snapshot(target_ports, target_shm_keys):
    processes, inaccessible = process_snapshot()
    inode_to_pids = {}
    for pid, (_env, sockets) in processes.items():
        for inode in sockets:
            inode_to_pids.setdefault(inode, set()).add(pid)

    tcp_by_port = {}
    if target_ports:
        for table in ('tcp', 'tcp6'):
            try:
                lines = (Path('/proc/net') / table).read_text().splitlines()[1:]
            except OSError:
                continue
            for line in lines:
                fields = line.split()
                if len(fields) < 10 or fields[3] == '06':
                    continue
                try:
                    port = int(fields[1].split(':')[1], 16)
                except (IndexError, ValueError):
                    continue
                if port not in target_ports:
                    continue
                entry = tcp_by_port.setdefault(port, {'protocols': set(), 'pids': set()})
                entry['protocols'].add(table)
                entry['pids'].update(inode_to_pids.get(fields[9], ()))

    unix_by_path = {}
    try:
        unix_lines = Path('/proc/net/unix').read_text().splitlines()[1:]
    except OSError:
        unix_lines = []
    for line in unix_lines:
        fields = line.split(maxsplit=7)
        if len(fields) == 8 and fields[7].startswith('/'):
            unix_by_path.setdefault(fields[7], set()).update(inode_to_pids.get(fields[6], ()))

    shm_by_key = {}
    if target_shm_keys:
        present_keys = set()
        try:
            shm_lines = Path('/proc/sysvipc/shm').read_text().splitlines()[1:]
        except OSError:
            shm_lines = []
        for line in shm_lines:
            fields = line.split()
            if not fields:
                continue
            try:
                present_keys.add(int(fields[0]))
            except ValueError:
                continue
        present = present_keys & target_shm_keys
        if present:
            shm_by_key = {key: set() for key in present}
            markers = [(key, f'/SYSV{key:08x}') for key in present]
            for pid in processes:
                try:
                    maps_text = Path(f'/proc/{pid}/maps').read_text()
                except (OSError, ValueError):
                    continue
                for key, marker in markers:
                    if marker in maps_text:
                        shm_by_key[key].add(pid)

    try:
        locks_lines = Path('/proc/locks').read_text().splitlines()
    except OSError:
        locks_lines = []

    return {
        'processes': processes,
        'inaccessible_pids': inaccessible,
        'tcp_by_port': tcp_by_port,
        'unix_by_path': unix_by_path,
        'shm_by_key': shm_by_key,
        'locks_lines': locks_lines,
    }


def _inspect_worktree_state(record):
    worktree = Path(record['worktree'])
    if not worktree.is_absolute():
        return 'invalid', None, None, 'non-absolute worktree path'
    deleted, deleted_why = deleted_path(worktree)
    if deleted:
        return 'deleted', None, None, None
    if worktree.is_symlink() or not worktree.is_dir():
        return 'invalid', None, None, deleted_why
    root = worktree / '.cub-workenv'
    if root.is_symlink():
        return 'invalid', None, None, f'symlinked control directory: {root}'
    if not root.exists():
        return 'orphaned', None, None, None
    if not root.is_dir():
        return 'invalid', None, None, f'control path is not a directory: {root}'
    try:
        state = read_state(worktree)
    except ValueError as error:
        return 'invalid', None, None, str(error)
    if state.get('worktree') != str(worktree):
        return 'invalid', state.get('preset'), state.get('stage'), 'recorded worktree differs from allocation path'
    return state.get('status', 'unknown'), state.get('preset'), state.get('stage'), None


def _evaluate_record(record, records, snapshot):
    worktree_str = record['worktree']
    worktree = Path(worktree_str)
    wt_state, preset, stage, state_error = _inspect_worktree_state(record)

    master_port = record.get('master_port') if type(record.get('master_port')) is int else None
    broker_port = record.get('broker_port') if type(record.get('broker_port')) is int else None
    shm_master = record.get('broker_master_shm_id') if type(record.get('broker_master_shm_id')) is int else None
    shm_app = record.get('broker_appl_server_shm_id') if type(record.get('broker_appl_server_shm_id')) is int else None

    def owner_entries(pids):
        owners = [{'pid': pid, 'worktree': owner_worktree(pid, snapshot['processes'], records)} for pid in sorted(pids)]
        confirmed = bool(owners) and all(o['worktree'] == worktree_str for o in owners)
        return owners, confirmed

    tcp = []
    for role, port in (('master', master_port), ('broker', broker_port)):
        if port is not None and port in snapshot['tcp_by_port']:
            info = snapshot['tcp_by_port'][port]
            owners, confirmed = owner_entries(info['pids'])
            tcp.append({
                'port': port,
                'role': role,
                'protocols': sorted(info['protocols']),
                'owners': owners,
                'confirmed': confirmed,
            })

    unix_sockets = []
    stale_sockets = []
    tmp_raw = record.get('tmp')
    tmp = Path(tmp_raw) if isinstance(tmp_raw, str) and Path(tmp_raw).is_absolute() else None
    if tmp is not None:
        prefix = str(tmp) + '/'
        live_paths = set()
        for sock_path in sorted(p for p in snapshot['unix_by_path'] if p == str(tmp) or p.startswith(prefix)):
            live_paths.add(sock_path)
            owners, confirmed = owner_entries(snapshot['unix_by_path'][sock_path])
            unix_sockets.append({
                'path': sock_path,
                'owners': owners,
                'confirmed': confirmed,
            })
        if not tmp.is_symlink() and tmp.is_dir():
            try:
                for entry in scan_tmp_sockets(tmp, master_port, live_paths):
                    if entry['status'] in ('stale', 'stale_foreign'):
                        stale_sockets.append(entry['path'])
            except OSError:
                pass

    shm = []
    for role, key in (('broker_master', shm_master), ('broker_appl_server', shm_app)):
        if key is not None and key in snapshot['shm_by_key']:
            owners, confirmed = owner_entries(snapshot['shm_by_key'][key])
            shm.append({
                'key': key,
                'key_hex': f'{key:#x}',
                'role': role,
                'owners': owners,
                'confirmed': confirmed,
            })

    db_locks = []
    registry_path = worktree / '.cub-workenv/databases/databases.txt'
    if wt_state not in ('deleted', 'orphaned') and registry_path.is_file():
        try:
            rows = database_rows(worktree)
        except (OSError, ValueError):
            rows = {}
        for name, fields in rows.items():
            if len(fields) not in (4, 5) or fields[2] != 'localhost':
                continue
            active_log = Path(fields[3]) / (name + '_lgat')
            try:
                stat_info = active_log.stat()
            except OSError:
                continue
            for pid in lock_owners(snapshot['locks_lines'], stat_info):
                owner = owner_worktree(pid, snapshot['processes'], records, active_log)
                db_locks.append({
                    'database': name,
                    'pid': pid,
                    'worktree': owner,
                    'path': str(active_log),
                    'confirmed': owner == worktree_str,
                })

    # Shared physical DBs may legitimately be locked by another confirmed workenv;
    # keep those entries in db_locks for visibility without marking this stopped
    # workenv active or conflicted.
    own_db_locks = [item for item in db_locks if item['worktree'] == worktree_str]
    unknown_db_locks = [item for item in db_locks if item['worktree'] is None]
    has_conflict = any(not item['confirmed'] for item in (*tcp, *unix_sockets, *shm)) or bool(unknown_db_locks)
    has_live = bool(tcp or unix_sockets or shm or own_db_locks or unknown_db_locks)
    activity = 'conflict' if has_conflict else ('active' if has_live else 'dormant')

    pids = sorted(
        {owner['pid'] for item in (*tcp, *unix_sockets, *shm) for owner in item['owners']}
        | {item['pid'] for item in (*own_db_locks, *unknown_db_locks)}
    )

    return {
        'worktree': worktree_str,
        'activity': activity,
        'state': wt_state,
        'preset': preset,
        'stage': stage,
        'state_error': state_error,
        'install': record.get('install'),
        'tmp': tmp_raw,
        'master_port': master_port,
        'broker_port': broker_port,
        'broker_master_shm_id': shm_master,
        'broker_appl_server_shm_id': shm_app,
        'pids': pids,
        'resources': {
            'tcp': tcp,
            'unix_sockets': unix_sockets,
            'stale_sockets': stale_sockets,
            'shm': shm,
            'db_locks': db_locks,
        },
    }


def _empty_summary():
    return {
        'total': 0,
        'shown': 0,
        'active': 0,
        'dormant': 0,
        'conflict': 0,
        'deleted': 0,
        'orphaned': 0,
        'reset': 0,
        'invalid': 0,
        'with_stale_sockets': 0,
    }


def collect_status(args):
    home = default_state_home(getattr(args, 'state_home', None))
    if getattr(args, 'active', False):
        filter_name = 'active'
    elif getattr(args, 'dormant', False):
        filter_name = 'dormant'
    else:
        filter_name = 'all'

    records = _load_records(home)
    target_ports = {
        record[key]
        for record in records
        for key in ('master_port', 'broker_port')
        if type(record.get(key)) is int
    }
    target_shm_keys = {
        record[key]
        for record in records
        for key in ('broker_master_shm_id', 'broker_appl_server_shm_id')
        if type(record.get(key)) is int
    }
    snapshot = _collect_host_snapshot(target_ports, target_shm_keys)
    entries = [_evaluate_record(record, records, snapshot) for record in records]
    entries.sort(key=lambda e: (
        ACTIVITY_ORDER[e['activity']],
        e['master_port'] if type(e['master_port']) is int else 10**9,
        e['worktree'],
    ))

    summary = _empty_summary()
    summary['total'] = len(entries)
    for entry in entries:
        summary[entry['activity']] += 1
        if entry['state'] in ('deleted', 'orphaned', 'reset', 'invalid'):
            summary[entry['state']] += 1
        if entry['resources']['stale_sockets']:
            summary['with_stale_sockets'] += 1

    if filter_name == 'active':
        filtered = [e for e in entries if e['activity'] in ('active', 'conflict')]
    elif filter_name == 'dormant':
        filtered = [e for e in entries if e['activity'] == 'dormant']
    else:
        filtered = entries
    summary['shown'] = len(filtered)

    return {
        'schema': 1,
        'ok': True,
        'state_home': str(home),
        'filter': filter_name,
        'process_inspection': {'inaccessible_pids': snapshot['inaccessible_pids']},
        'summary': summary,
        'entries': filtered,
        'error': None,
    }


def _format_live(entry):
    res = entry['resources']
    parts = []
    if res['tcp']:
        parts.append(f"tcp({len(res['tcp'])})")
    if res['unix_sockets']:
        parts.append(f"uds({len(res['unix_sockets'])})")
    if res['shm']:
        parts.append(f"shm({len(res['shm'])})")
    relevant_db = [
        d for d in res['db_locks']
        if d['worktree'] == entry['worktree'] or d['worktree'] is None
    ]
    if relevant_db:
        parts.append(f'db({len(relevant_db)})')
    if res['stale_sockets']:
        parts.append(f"stale({len(res['stale_sockets'])})")
    if entry['pids']:
        pid_text = ','.join(str(p) for p in entry['pids'][:3])
        if len(entry['pids']) > 3:
            pid_text += f',+{len(entry["pids"]) - 3}'
        parts.append(f'pids={pid_text}')
    return ' '.join(parts) if parts else '-'


def _render_text(report):
    print(f"Allocation namespace: {_sanitize(report['state_home'])}")
    entries = report['entries']
    summary = report['summary']
    if not entries:
        if summary['total'] == 0:
            print('No allocations recorded.')
        else:
            print(f"No matching workenvs (filter={report['filter']}).")
    else:
        rows = [['ACTIVITY', 'STATE', 'PRESET', 'MASTER', 'BROKER', 'LIVE', 'WORKTREE']]
        for entry in entries:
            rows.append([
                entry['activity'],
                entry['state'],
                entry['preset'],
                entry['master_port'],
                entry['broker_port'],
                _format_live(entry),
                entry['worktree'],
            ])
        sanitized = [[_sanitize(cell) for cell in row] for row in rows]
        widths = [max(len(row[i]) for row in sanitized) for i in range(len(sanitized[0]))]
        for row in sanitized:
            print('  '.join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())

    print(
        f"Summary: {summary['total']} total "
        f"({summary['active']} active, {summary['dormant']} dormant, {summary['conflict']} conflict; "
        f"deleted={summary['deleted']}, orphaned={summary['orphaned']}, "
        f"reset={summary['reset']}, invalid={summary['invalid']}, "
        f"stale_sockets={summary['with_stale_sockets']})"
    )
    inaccessible = report['process_inspection']['inaccessible_pids']
    print(f'Process inspection: {inaccessible} inaccessible PIDs; absent owner evidence is not proof of inactivity')

    if summary['deleted'] or summary['orphaned']:
        print("Hint: run 'cub-workenv gc' to preview reclaiming deleted or orphaned allocations.")
    for entry in entries:
        if entry['activity'] == 'conflict' or entry['state'] == 'invalid':
            print(f"Hint: run 'cub-workenv doctor --worktree {_sanitize(entry['worktree'])}' to inspect {entry['activity']}/{entry['state']} details.")


def status(args):
    as_json = getattr(args, 'json', False)
    try:
        report = collect_status(args)
    except ValueError as error:
        if as_json:
            home = default_state_home(getattr(args, 'state_home', None))
            filter_name = 'active' if getattr(args, 'active', False) else ('dormant' if getattr(args, 'dormant', False) else 'all')
            print(json.dumps({
                'schema': 1,
                'ok': False,
                'state_home': str(home),
                'filter': filter_name,
                'process_inspection': None,
                'summary': _empty_summary(),
                'entries': [],
                'error': str(error),
            }, indent=2))
            return 1
        raise
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        _render_text(report)
    return 0
