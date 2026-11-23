"""Read-only state and runtime diagnosis; never repairs or opens databases."""
import json
import os
from pathlib import Path
import stat


def read_state(worktree):
    marker = worktree / '.cub-workenv/state.json'
    try:
        state = json.loads(marker.read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f'Cannot read initialization state {marker}: {error}; run doctor and inspect manually') from error
    if not isinstance(state, dict) or state.get('schema') != 1:
        raise ValueError(f'Invalid initialization state {marker}; run doctor and inspect manually')
    return state


def ready_problems(state, worktree):
    """Cheap artifact checks only: no DB opens, hashes or host process scan."""
    problems = []
    root = worktree / '.cub-workenv'
    if state.get('worktree') != str(worktree):
        problems.append('Recorded worktree differs from current path; moving worktrees is unsupported')
    for key in ('install', 'preset', 'state_home'):
        if not isinstance(state.get(key), str) or not state[key]:
            problems.append(f'Missing or invalid state field: {key}')
    for relative in ('conf/cubrid.conf', 'databases/databases.txt', 'env.sh'):
        path = root / relative
        if not path.is_file() or not os.access(path, os.R_OK):
            problems.append(f'Missing or unreadable artifact: {path}')
        elif relative != 'databases/databases.txt' and path.stat().st_size == 0:
            problems.append(f'Empty artifact: {path}')
    install = state.get('install')
    if isinstance(install, str):
        for name in ('cubrid', 'csql'):
            path = Path(install) / 'bin' / name
            if not path.is_file() or not os.access(path, os.X_OK):
                problems.append(f'Selected installation missing executable: {path}; build/install the recorded preset')
    allocation = state.get('allocation')
    if not isinstance(allocation, dict):
        problems.append('Missing allocation in initialization state')
    else:
        tmp = allocation.get('tmp')
        if not isinstance(tmp, str) or not Path(tmp).is_dir():
            problems.append(f'Missing allocation TMP directory: {tmp}')
        home = state.get('state_home')
        if isinstance(home, str):
            path = Path(home) / 'allocations.json'
            try:
                records = json.loads(path.read_text())
                if not isinstance(records, list) or allocation not in records:
                    problems.append(f'Allocation missing or inconsistent in {path}')
            except (ValueError, OSError) as error:
                problems.append(f'Cannot read allocation record {path}: {error}')
    return problems


def empty_report(worktree, status):
    return {
        'schema': 1,
        'ok': False,
        'worktree': str(worktree),
        'status': status,
        'stage': None,
        'error': None,
        'install': None,
        'preset': None,
        'state_home': None,
        'allocation': None,
        'databases': [],
        'process_inspection': None,
        'resources': {
            'tcp': [],
            'unix_sockets': [],
            'stale_sockets': [],
            'shm': [],
            'db_locks': [],
        },
        'native_error': None,
        'problems': [],
    }


def collect_diagnosis(args):
    try:
        worktree = args.worktree.resolve(strict=True)
    except OSError as error:
        report = empty_report(args.worktree, 'missing')
        report['problems'].append(str(error))
        return report
    root = worktree / '.cub-workenv'
    if not root.exists():
        report = empty_report(worktree, 'uninitialized')
        report['problems'].append('Work environment is uninitialized; build/install then run init explicitly')
        return report
    if root.is_symlink():
        report = empty_report(worktree, 'invalid')
        report['problems'].append(f'Symlinked work environment directory {root}; inspect manually')
        return report
    try:
        state = read_state(worktree)
    except ValueError as error:
        report = empty_report(worktree, 'invalid')
        report['problems'].append(str(error))
        return report
    report = empty_report(worktree, state.get('status', 'unknown'))
    report['stage'] = state.get('stage')
    report['error'] = state.get('error')
    report['install'] = state.get('install')
    report['preset'] = state.get('preset')
    report['state_home'] = state.get('state_home')
    report['allocation'] = state.get('allocation') if isinstance(state.get('allocation'), dict) else None
    if report['status'] == 'reset':
        report['problems'].append('Numeric resources reset; explicitly init with the recorded install/preset/state-home, then reload the environment')
        return report
    problems = ready_problems(state, worktree)
    if report['status'] != 'ready':
        problems.append('Incomplete initialization; manual recovery required')
    if args.install and str(args.install.resolve()) != state.get('install'):
        problems.append(f'Expected installation {args.install.resolve()} differs from recorded {state.get("install")}; select the recorded installation or plan a manual preset transition')
    if args.preset and args.preset != state.get('preset'):
        problems.append(f'Expected preset {args.preset} differs from recorded {state.get("preset")}; no automatic preset transition')
    records, processes = [], {}
    from .diagnostics import settings_problems, registry_problems, resource_observations, explain_native_error
    if isinstance(state.get('allocation'), dict):
        try:
            problems.extend(settings_problems(state))
            rows, databases, db_problems = registry_problems(worktree)
            report['databases'] = databases
            problems.extend(db_problems)
            records, processes, observations, resource_problems = resource_observations(state, rows)
            report['process_inspection'] = observations['process_inspection']
            report['resources'] = observations['resources']
            problems.extend(resource_problems)
        except (KeyError, TypeError) as error:
            problems.append(f'Malformed allocation/state: {error}; inspect state.json manually')
    if args.native_error_file:
        try:
            report['native_error'] = explain_native_error(args.native_error_file, records, processes)
        except OSError as error:
            problems.append(f'Cannot read native error file {args.native_error_file}: {error}')
    report['problems'] = problems
    report['ok'] = (report['status'] == 'ready' and not problems)
    return report


def _format_owners(owners):
    return ', '.join(f'PID {o["pid"]} worktree={o["worktree"] or "unconfirmed"}' for o in owners) or 'PID/worktree unconfirmed'


def render_text(report):
    if report['status'] in ('missing', 'uninitialized', 'invalid'):
        raise ValueError(report['problems'][0])
    print(f"Worktree: {report['worktree']}\nState: {report['status']}")
    if report['status'] == 'reset':
        print(f"Preserved TMP: {(report['allocation'] or {}).get('tmp')}")
        raise ValueError(report['problems'][0])
    if report['status'] != 'ready':
        root = Path(report['worktree']) / '.cub-workenv'
        print(f"Last stage: {report['stage'] or 'unknown'}")
        if report['error']:
            print(f"Last error: {report['error']}")
        print(f'Inspect {root / "state.json"}, {root / "createdb-testdb.log"}, and recorded allocation before manual recovery.')
        print('Preserve DB files and settings; confirm the initializing process has stopped. No retry, deletion or rollback performed.')
    print(f"Selected installation: {report['install']} (preset {report['preset']})")
    for db in report['databases']:
        if db['malformed']:
            continue
        if not db['verified']:
            print(f"DB {db['name']}: remote host or non-file LOB; physical storage not verified")
        else:
            lob = db['lob'] if db['lob'] is not None else 'not registered'
            print(f"DB {db['name']}: data={db['data']} log={db['log']} LOB={lob} (registration inspection only)")
    if report['process_inspection'] is not None:
        print(f"Process inspection: {report['process_inspection']['inaccessible_pids']} inaccessible PIDs; absent owner evidence is not proof of inactivity")
    resources = report['resources']
    for entry in resources['tcp']:
        print(f"TCP {entry['port']}: occupied; {_format_owners(entry['owners'])}")
    for entry in resources['unix_sockets']:
        print(f"Unix socket {entry['path']}: occupied; {_format_owners(entry['owners'])}")
    for path in resources['stale_sockets']:
        print(f'Stale Unix socket: {path} (unbound)')
    if resources['stale_sockets']:
        print(f"Hint: run 'cub-workenv clean-sockets --worktree {report['worktree']}' to preview stale Unix socket cleanup (pass --apply to remove).")
    for entry in resources['shm']:
        print(f"SysV shared memory {entry['key_hex']}: occupied; {_format_owners(entry['owners'])}")
    for entry in resources['db_locks']:
        print(f"DB {entry['database']}: native active-log lock PID {entry['pid']}, worktree={entry['worktree'] or 'unconfirmed'}, path={entry['path']}; another independent opener must wait for normal release")
    if report['native_error']:
        ne = report['native_error']
        print(f"Native error from {ne['path']} (preserved):")
        text = ne['text']
        print(text, end='' if text.endswith('\n') else '\n')
        for owner in ne['confirmed_owners']:
            print(f"Native owner confirmed now: PID {owner['pid']}, worktree={owner['worktree']}, active log={owner['active_log']}")
        if not ne['confirmed']:
            print('Native owner worktree unconfirmed: historical PID/host information is not sufficient; inspect on the named host. No takeover performed.')
    if report['problems']:
        raise ValueError('\n'.join(report['problems']) + '\nInspect and correct manually; no changes performed.')
    print('Ready: inspected settings, registration paths, allocation and live resources. No changes performed; no database opened.')


def diagnose(args):
    report = collect_diagnosis(args)
    if getattr(args, 'json', False):
        print(json.dumps(report, indent=2))
        return 0 if report['ok'] else 1
    render_text(report)
    return 0


def clean_sockets(args):
    from .diagnostics import live_unix_socket_map, scan_tmp_sockets
    worktree = args.worktree.resolve(strict=True)
    root = worktree / '.cub-workenv'
    if not root.exists():
        raise ValueError('Work environment is uninitialized; build/install then run init explicitly')
    if root.is_symlink():
        raise ValueError(f'Symlinked work environment directory {root}; inspect manually')
    state = read_state(worktree)
    if state.get('worktree') != str(worktree):
        raise ValueError('Recorded worktree differs from current path; moving worktrees is unsupported')
    allocation = state.get('allocation')
    if not isinstance(allocation, dict) or not isinstance(allocation.get('tmp'), str) or not Path(allocation['tmp']).is_absolute():
        raise ValueError('Missing or invalid allocation TMP directory in state.json; inspect manually')
    master_port = allocation.get('master_port')
    if type(master_port) is not int:
        prev = state.get('previous_allocation')
        master_port = prev.get('master_port') if isinstance(prev, dict) else None
    if type(master_port) is not int:
        master_port = None
    tmp = Path(allocation['tmp'])
    if not tmp.exists() and not tmp.is_symlink():
        print(f'TMP directory does not exist: {tmp}; nothing to clean.')
        return 0
    if tmp.is_symlink() or tmp.resolve() != tmp:
        raise ValueError(f'Refusing symlinked or non-canonical TMP directory: {tmp}')
    try:
        dir_fd = os.open(str(tmp), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise ValueError(f'Cannot open allocation TMP directory {tmp}: {error}') from error
    try:
        dir_info = os.fstat(dir_fd)
        uid = os.getuid()
        if not stat.S_ISDIR(dir_info.st_mode) or dir_info.st_uid != uid:
            raise ValueError(f'Refusing TMP directory with unexpected ownership or type: {tmp}')
        live_paths = set(live_unix_socket_map(tmp))
        entries = scan_tmp_sockets(tmp, master_port, live_paths, dir_fd=dir_fd)
        skip_reasons = {
            'live': 'live bound socket',
            'symlink': 'symlink refused',
            'non_socket': 'not a socket',
            'stale_foreign': 'owned by another user',
        }
        for entry in entries:
            if entry['status'] != 'stale':
                print(f"SKIP {entry['path']}: {skip_reasons[entry['status']]}")
        candidates = [entry for entry in entries if entry['status'] == 'stale']
        if not args.apply:
            for entry in candidates:
                print(f"WOULD REMOVE {entry['path']}")
            if candidates:
                print(f'Would remove {len(candidates)} stale Unix socket(s); preview only, use --apply to remove.')
            else:
                print(f'No stale Unix sockets to remove in {tmp}.')
            return 0
        live_paths = set(live_unix_socket_map(tmp))
        removed = 0
        for entry in candidates:
            try:
                info = os.lstat(entry['name'], dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != uid or entry['path'] in live_paths:
                print(f"SKIP {entry['path']}: changed before removal")
                continue
            os.unlink(entry['name'], dir_fd=dir_fd)
            removed += 1
            print(f"REMOVED {entry['path']}")
        if candidates:
            print(f'Removed {removed} stale Unix socket(s) in {tmp}.')
        else:
            print(f'No stale Unix sockets to remove in {tmp}.')
        return 0
    finally:
        os.close(dir_fd)
