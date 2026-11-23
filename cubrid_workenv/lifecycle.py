"""Worktree lifecycle cleanup: garbage collection and safe teardown."""
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import stat

from .allocation import atomic_json, available, occupied_shm_keys
from .doctor import read_state
from .reclamation import deleted_path, inactive_reason
from .reset import activity_problem, owned_path

CONTROL_FILES = {'state.json', 'env.sh', 'init.lock'}
CONTROL_DIRS = {'conf', 'databases'}


def default_state_home(selected_home=None):
    if selected_home is None:
        selected_home = Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'cub-workenv'
    return selected_home.expanduser().absolute()


def live_unix_sockets():
    sockets = set()
    for line in Path('/proc/net/unix').read_text().splitlines()[1:]:
        fields = line.split(maxsplit=7)
        if len(fields) == 8:
            sockets.add(fields[7])
    return sockets


def is_cubrid_socket_name(name):
    return (
        (name.startswith('sp_') and name.endswith('.sock'))
        or name.startswith('CUBRID')
        or name.startswith('cubrid_tcp_setup_server')
    )


def _validate_record_paths(record):
    for key in ('worktree', 'tmp', 'install'):
        if not isinstance(record.get(key), str) or not Path(record[key]).is_absolute():
            return f'incomplete allocation field: {key}'
    return None


def _load_registry(registry):
    owned_path(registry)
    records = json.loads(registry.read_text())
    if not isinstance(records, list) or not all(isinstance(r, dict) and isinstance(r.get('worktree'), str) for r in records):
        raise ValueError('Invalid allocation registry')
    if len({r['worktree'] for r in records}) != len(records):
        raise ValueError('Duplicate allocation records; inspect manually')
    return records


def clean_tmp_dir(tmp_path, live_sockets=None, *, only_if_all_clean=False):
    """Unlink verified unbound CUBRID sockets in tmp_path and rmdir if empty."""
    if tmp_path.is_symlink() or not tmp_path.exists():
        return False
    try:
        info = tmp_path.lstat()
    except OSError:
        return False
    if (
        info.st_uid != os.getuid()
        or not stat.S_ISDIR(info.st_mode)
        or tmp_path.resolve() != tmp_path
    ):
        return False
    live = live_unix_sockets() if live_sockets is None else live_sockets
    prefix = str(tmp_path) + '/'
    if any(sock == str(tmp_path) or sock.startswith(prefix) for sock in live):
        return False
    try:
        entries = list(tmp_path.iterdir())
    except OSError:
        return False
    eligible = []
    all_clean = True
    for entry in entries:
        try:
            entry_info = entry.lstat()
        except OSError:
            all_clean = False
            continue
        if (
            stat.S_ISLNK(entry_info.st_mode)
            or not stat.S_ISSOCK(entry_info.st_mode)
            or entry_info.st_uid != os.getuid()
            or not is_cubrid_socket_name(entry.name)
            or str(entry) in live
        ):
            all_clean = False
            continue
        eligible.append(entry)
    if only_if_all_clean and not all_clean:
        return False
    fresh_live = live_unix_sockets()
    if any(sock == str(tmp_path) or sock.startswith(prefix) for sock in fresh_live):
        return False
    for entry in eligible:
        if str(entry) in fresh_live:
            continue
        try:
            entry.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
    try:
        if not any(tmp_path.iterdir()):
            tmp_path.rmdir()
    except OSError:
        pass
    return not tmp_path.exists()


def clean_orphan_tmp_dirs(remaining_records, tmp_base=None):
    base = tmp_base if tmp_base is not None else (Path('/tmp') / f'cwe-{os.getuid()}')
    if base.is_symlink() or not base.exists():
        return 0
    try:
        info = base.lstat()
    except OSError:
        return 0
    if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode) or base.resolve() != base:
        return 0
    referenced = {r['tmp'] for r in remaining_records if isinstance(r.get('tmp'), str)}
    live = live_unix_sockets()
    cleaned = 0
    for entry in sorted(base.iterdir()):
        if str(entry) in referenced:
            continue
        if clean_tmp_dir(entry, live, only_if_all_clean=True):
            cleaned += 1
    return cleaned


def _evaluate_gc_candidate(record):
    worktree = Path(record['worktree'])
    if not worktree.is_absolute():
        return 'invalid', 'nonabsolute worktree path'
    deleted, deleted_why = deleted_path(worktree)
    if deleted:
        field_error = _validate_record_paths(record)
        if field_error:
            return 'deleted', field_error
        try:
            why = inactive_reason(record, available, occupied_shm_keys())
        except (OSError, ValueError, TypeError, KeyError) as error:
            why = f'allocation inspection uncertain: {error}'
        return 'deleted', why
    if worktree.is_dir() and not worktree.is_symlink():
        root = worktree / '.cub-workenv'
        if root.is_symlink():
            return 'orphaned', f'symlinked control directory: {root}'
        if root.exists():
            return None, None
        field_error = _validate_record_paths(record)
        if field_error:
            return 'orphaned', field_error
        try:
            why = activity_problem(record)
        except (OSError, ValueError, TypeError, KeyError) as error:
            why = f'allocation inspection uncertain: {error}'
        return 'orphaned', why
    return 'uncertain', deleted_why


def _candidate_label(kind):
    return 'deleted worktree' if kind == 'deleted' else 'missing .cub-workenv'


def gc(args, *, tmp_base=None):
    home = default_state_home(args.state_home)
    registry = home / 'allocations.json'
    lock_path = home / 'allocations.lock'
    print(f'Allocation namespace: {home}')
    if not args.apply and not registry.exists():
        if home.exists():
            owned_path(home, directory=True)
        print(f'No allocations in {home}; nothing to reclaim.')
        return
    with ExitStack() as stack:
        if args.apply:
            home.mkdir(parents=True, exist_ok=True)
        if home.exists():
            owned_path(home, directory=True)
        if lock_path.exists() or args.apply:
            if lock_path.exists():
                owned_path(lock_path)
            stream = stack.enter_context(lock_path.open('a' if args.apply else 'r+'))
            fcntl.flock(stream, fcntl.LOCK_EX)
        elif registry.exists():
            raise ValueError('Allocation registry has no lock file; inspect manually')
        records = _load_registry(registry) if registry.exists() else []
        evaluated = [(record, *_evaluate_gc_candidate(record)) for record in records]
        candidates = [(record, kind, why) for record, kind, why in evaluated if kind is not None]
        reclaimable = [(record, kind) for record, kind, why in candidates if why is None]
        kept = [(record, why) for record, _, why in candidates if why is not None]
        if not args.apply:
            for record, why in kept:
                print(f'KEEP {record["worktree"]}: {why}')
            for record, kind in reclaimable:
                print(f'WOULD RECLAIM {record["worktree"]}: idle allocation ({_candidate_label(kind)})')
            if not candidates:
                print('No stale allocations to reclaim.')
                return
            print(f'Would reclaim {len(reclaimable)}; retained {len(kept)} candidate(s).')
            print('Preview only; use --apply to reclaim idle allocations.')
            if kept:
                raise ValueError('Some stale/uncertain allocations were retained; inspect KEEP reasons.')
            return
        for record, why in kept:
            print(f'KEEP {record["worktree"]}: {why}')
        reclaimed = []
        for record, kind in reclaimable:
            new_kind, new_why = _evaluate_gc_candidate(record)
            if new_kind is None or new_why is not None:
                reason = new_why or 'worktree changed during gc'
                print(f'KEEP {record["worktree"]}: {reason}')
                kept.append((record, reason))
                continue
            reclaimed.append((record, kind))
        reclaimed_paths = {record['worktree'] for record, _ in reclaimed}
        remaining = [record for record in records if record['worktree'] not in reclaimed_paths]
        if reclaimed:
            atomic_json(registry, remaining)
            for record, kind in reclaimed:
                print(f'RECLAIMED {record["worktree"]}: idle allocation ({_candidate_label(kind)})')
        cleaned = 0
        if args.clean_tmp:
            for record, _ in reclaimed:
                tmp_value = record.get('tmp')
                if isinstance(tmp_value, str) and Path(tmp_value).is_absolute():
                    if clean_tmp_dir(Path(tmp_value), only_if_all_clean=False):
                        cleaned += 1
            cleaned += clean_orphan_tmp_dirs(remaining, tmp_base=tmp_base)
        if not candidates and not cleaned:
            print('No stale allocations to reclaim.')
        else:
            print(f'Reclaimed {len(reclaimed)}; retained {len(kept)} candidate(s).')
            if args.clean_tmp:
                print(f'Cleaned {cleaned} TMP directory(ies).')
        if kept:
            raise ValueError('Some stale/uncertain allocations were retained; inspect KEEP reasons. Other eligible entries were processed.')


def _is_known_control_file(name):
    return (
        name in CONTROL_FILES
        or (name.startswith('created-') and name.endswith('.json'))
        or (name.startswith('createdb-') and name.endswith('.log'))
    )


def validate_remove_dir(root):
    owned_path(root, directory=True)
    uid = os.getuid()
    for entry in sorted(root.iterdir()):
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != uid:
            raise ValueError(f'Refusing --remove-dir: symlinked or foreign control entry preserved: {entry}')
        if entry.name == 'db':
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f'Refusing --remove-dir: unexpected db entry in {root}')
            if any(entry.iterdir()):
                raise ValueError(f'Refusing --remove-dir: database storage preserved in {entry}')
        elif _is_known_control_file(entry.name):
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f'Refusing --remove-dir: unexpected control entry type: {entry}')
        elif entry.name in CONTROL_DIRS:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f'Refusing --remove-dir: unexpected control directory type: {entry}')
            for child in sorted(entry.iterdir()):
                child_info = child.lstat()
                if stat.S_ISLNK(child_info.st_mode) or child_info.st_uid != uid or not stat.S_ISREG(child_info.st_mode):
                    raise ValueError(f'Refusing --remove-dir: unexpected entry preserved in {entry}: {child.name}')
        else:
            raise ValueError(f'Refusing --remove-dir: unknown file or directory preserved in {root}: {entry.name}')


def remove_control_dir(root):
    validate_remove_dir(root)
    for name in sorted(CONTROL_DIRS):
        subdir = root / name
        if subdir.exists():
            for child in list(subdir.iterdir()):
                child.unlink()
            subdir.rmdir()
    db_dir = root / 'db'
    if db_dir.exists():
        db_dir.rmdir()
    for entry in list(root.iterdir()):
        if entry.name != 'init.lock':
            entry.unlink()
    init_lock = root / 'init.lock'
    if init_lock.exists():
        init_lock.unlink()
    root.rmdir()


def deinit(args):
    worktree = args.worktree.resolve(strict=True)
    root = worktree / '.cub-workenv'
    if root.is_symlink():
        raise ValueError(f'Symlinked control path: {root}')
    selected_home = args.state_home
    marker = root / 'state.json'
    state = None
    if selected_home is None and (marker.exists() or marker.is_symlink()):
        owned_path(root, directory=True)
        owned_path(marker)
        state = read_state(worktree)
        if not isinstance(state.get('state_home'), str):
            raise ValueError('Missing recorded allocation namespace; specify --state-home after inspection')
        selected_home = Path(state['state_home'])
    home = default_state_home(selected_home)
    registry = home / 'allocations.json'
    lock_path = home / 'allocations.lock'
    if not registry.exists() and not root.exists():
        print(f'No allocation or .cub-workenv found for {worktree}; nothing to deinit.')
        return
    with ExitStack() as stack:
        if home.exists():
            owned_path(home, directory=True)
        if registry.exists():
            if lock_path.exists():
                owned_path(lock_path)
                stream = stack.enter_context(lock_path.open('r+'))
            elif args.apply:
                stream = stack.enter_context(lock_path.open('a'))
            else:
                raise ValueError('Allocation registry has no lock file; inspect manually')
            fcntl.flock(stream, fcntl.LOCK_EX)
            records = _load_registry(registry)
        else:
            records = []
        record = next((r for r in records if r['worktree'] == str(worktree)), None)
        if record is None and not root.exists():
            print(f'No allocation or .cub-workenv found for {worktree}; nothing to deinit.')
            return
        if root.exists():
            owned_path(root, directory=True)
            init_lock = root / 'init.lock'
            if init_lock.exists() or init_lock.is_symlink():
                owned_path(init_lock)
                worktree_lock = stack.enter_context(init_lock.open('r+'))
                try:
                    fcntl.flock(worktree_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise ValueError(f'Initializer/database operation active in {worktree}; retry later') from error
            if state is None and (marker.exists() or marker.is_symlink()):
                owned_path(marker)
                state = read_state(worktree)
            if state is not None:
                if state.get('worktree') != str(worktree):
                    raise ValueError(f'State identity mismatch: {worktree}')
                if record is not None and state.get('state_home') and state.get('state_home') != str(home):
                    raise ValueError(f'State namespace mismatch: {worktree}')
        target_record = None
        if record is not None:
            field_error = _validate_record_paths(record)
            if field_error:
                raise ValueError(f'Deinit blocked for {worktree}: {field_error}')
            target_record = record
        elif state is not None and isinstance(state.get('allocation'), dict):
            field_error = _validate_record_paths(state['allocation'])
            if field_error:
                raise ValueError(f'Deinit blocked for {worktree}: {field_error}')
            target_record = state['allocation']
        if target_record is not None:
            why = activity_problem(target_record)
            if why:
                raise ValueError(f'Deinit blocked for {worktree}: {why}')
        if args.remove_dir and root.exists():
            validate_remove_dir(root)
        if not args.apply:
            if record is not None:
                print(f'WOULD DEINIT {worktree}: remove allocation from {registry} and clean unbound sockets/empty TMP {record["tmp"]}')
            else:
                print(f'WOULD DEINIT {worktree}: no allocation recorded in {home}')
            if args.remove_dir and root.exists():
                print(f'WOULD REMOVE {root}: verified control artifacts only')
            elif root.exists():
                print(f'KEEP {root}: preserved (pass --remove-dir to remove control artifacts)')
            print('Preview only; use --apply to deinit. No processes killed; no external databases removed.')
            return
        if target_record is not None:
            why = activity_problem(target_record)
            if why:
                raise ValueError(f'Deinit blocked for {worktree}: {why}')
        if args.remove_dir and root.exists():
            validate_remove_dir(root)
        if record is not None:
            remaining = [r for r in records if r['worktree'] != str(worktree)]
            atomic_json(registry, remaining)
            clean_tmp_dir(Path(record['tmp']), only_if_all_clean=False)
            print(f'DEINIT {worktree}: removed allocation from {registry}')
        else:
            print(f'DEINIT {worktree}: no allocation recorded in {home}')
        if args.remove_dir and root.exists():
            remove_control_dir(root)
            print(f'REMOVED {root}')
