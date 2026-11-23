"""Database preparation; runtime exclusion remains with native CUBRID."""
import json
import re
import stat
import subprocess
import tempfile
import os
from pathlib import Path
from .allocation import locked
from .runtime import process_environment


def create_database(state, name='testdb', location=None):
    root = Path(state['worktree']) / '.cub-workenv'
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,62}', name):
        raise ValueError('DB name must start with a letter and contain at most 63 letters, digits or underscores')
    socket_path = Path(state['allocation']['tmp']) / f'sp_{name}.sock'
    if len(os.fsencode(socket_path)) >= 108:
        raise ValueError('DB name makes the PL Unix socket path too long; choose a shorter name')
    registry = root / 'databases/databases.txt'
    if name in registrations(registry.read_bytes()):
        raise ValueError(f'Database {name} is already registered; existing storage preserved')
    receipt_path = root / f'created-{name}.json'
    if receipt_path.exists() or receipt_path.is_symlink():
        raise ValueError(f'Creation provenance already exists for {name}; inspect retained storage before reuse')
    base = location.resolve() if location else root / 'db' / name
    if any(c.isspace() for c in str(base)):
        raise ValueError('Database storage path must not contain whitespace')
    if base.exists():
        raise ValueError(f'Existing storage preserved at {base}; select a new empty location')
    paths = [base / part for part in ('data', 'log', 'lob')]
    for path in paths:
        path.mkdir(parents=True, exist_ok=False)
    command = [str(Path(state['install']) / 'bin/cubrid'), 'createdb',
               '--db-volume-size=64M', '--log-volume-size=32M',
               '-F', str(paths[0]), '-L', str(paths[1]), '-B', str(paths[2]),
               '--server-name=localhost', name, 'en_US.utf8']
    # Native createdb rewrites its registry. Give it a private registration file,
    # then append only its newly created row to the user's exact original bytes.
    before = registry.read_bytes()
    log_path = root / f'createdb-{name}.log'
    with tempfile.TemporaryDirectory(prefix='create-', dir=root) as scratch:
        temporary = Path(scratch) / 'databases.txt'
        temporary.write_bytes(b'')
        env = process_environment(state)
        env['CUBRID_DATABASES'] = scratch
        with log_path.open('w') as log:
            result = subprocess.run(command, env=env, cwd=root, stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            raise ValueError(f'createdb failed ({result.returncode}); see {log_path}; storage retained; run doctor')
        rows = [line for line in temporary.read_bytes().splitlines(keepends=True)
                if line.split() and line.split()[0] == name.encode()]
        if len(rows) != 1:
            raise ValueError(f'createdb did not register {name}; see {log_path}; storage retained')
        primary = paths[0] / name
        metadata = primary.stat()
        if registry.read_bytes() != before:
            raise ValueError(f'Registry changed during createdb; new storage retained at {base}; inspect manually')
        with registry.open('ab') as stream:
            stream.write((b'\n' if before and not before.endswith(b'\n') else b'') + rows[0])
            stream.flush()
            os.fsync(stream.fileno())
        # Provenance for optional personal lifecycle tooling. Existing/reused
        # DBs never acquire a receipt; location alone does not establish ownership.
        receipt = {'name': name, 'base': str(base),
                   'registration': rows[0].decode().split(),
                   'primary_device': metadata.st_dev, 'primary_inode': metadata.st_ino}
        with (root / f'created-{name}.json').open('x') as stream:
            json.dump(receipt, stream, indent=2)
            stream.write('\n')


def create_in_environment(args):
    root = args.worktree.resolve(strict=True) / '.cub-workenv'
    if not (root / 'state.json').is_file():
        raise ValueError('Environment is not initialized; run init first')
    with locked(root / 'init.lock'):
        state = json.loads((root / 'state.json').read_text())
        if state.get('status') != 'ready':
            raise ValueError('Incomplete environment; run doctor before creating a database')
        create_database(state, args.name, args.path)
        print(f'Created database {args.name}.')


def registrations(content):
    rows = {}
    for line in content.decode().splitlines():
        fields = line.split()
        if not fields or fields[0].startswith('#'):
            continue
        name = fields[0]
        if name in rows:
            raise ValueError(f'Duplicate existing DB registration: {name}')
        rows[name] = fields
    return rows


def existing_registry(worktree, selected):
    if selected:
        return selected.resolve(strict=True).read_bytes()
    candidates = [p for p in (worktree / 'databases.txt', worktree / 'databases/databases.txt') if p.exists()]
    if len(candidates) > 1:
        raise ValueError('Multiple existing registries; select --database-registry explicitly')
    return candidates[0].read_bytes() if candidates else b''


def prepare_databases(state, content, no_db, location):
    root = Path(state['worktree']) / '.cub-workenv'
    registry = root / 'databases/databases.txt'
    registry.write_bytes(content)
    if no_db:
        return
    rows = registrations(content)
    if 'testdb' not in rows:
        create_database(state, location=location)
        return
    fields = rows['testdb']
    if location is not None:
        raise ValueError('Existing testdb registration determines storage; omit --db-path')
    if len(fields) != 5 or fields[2] != 'localhost' or not fields[4].startswith('file:'):
        raise ValueError('Existing testdb registration is not a supported local data/log/LOB registration')
    data, log, lob = Path(fields[1]), Path(fields[3]), Path(fields[4][5:])
    if not all(p.is_absolute() and p.is_dir() for p in (data, log, lob)):
        raise ValueError('Existing testdb storage must have accessible absolute data/log/LOB directories')
    if not (data / 'testdb').is_file() or not (log / 'testdb_lgat').is_file():
        raise ValueError('Existing testdb volume or active log is missing; storage preserved')
    print('Reusing existing testdb registration without opening storage; file-format compatibility remains the user responsibility.')


def _path_missing(path):
    try:
        os.lstat(path)
        return False
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False


def _atomic_write_bytes(path, data):
    mode = stat.S_IMODE(path.stat().st_mode)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _remove_registry_rows(content, names):
    kept = []
    for line in content.splitlines(keepends=True):
        parts = line.split()
        if not parts or parts[0].startswith(b'#') or parts[0].decode() not in names:
            kept.append(line)
    return b''.join(kept)


def _active_lock_pids(active_log, locks=None):
    try:
        info = active_log.stat()
    except (FileNotFoundError, NotADirectoryError):
        return []
    if locks is None:
        locks = Path('/proc/locks').read_text().splitlines()
    from .diagnostics import lock_owners
    return sorted(set(lock_owners(locks, info)))


def _receipt_info(receipt_path, name):
    if receipt_path.is_symlink() or not receipt_path.is_file():
        return None
    try:
        data = json.loads(receipt_path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or ('name' in data and data['name'] != name):
        return None
    return data


def _receipt_primary_paths(receipt, name):
    paths = []
    reg = receipt.get('registration')
    if isinstance(reg, list) and len(reg) in (4, 5) and all(isinstance(f, str) for f in reg):
        if reg[2] != 'localhost':
            return None
        if Path(reg[1]).is_absolute():
            paths.append(Path(reg[1]) / name)
    base = receipt.get('base')
    if isinstance(base, str) and Path(base).is_absolute():
        candidate = Path(base) / 'data' / name
        if candidate not in paths:
            paths.append(candidate)
    return paths


def _receipt_active_log(receipt, name):
    reg = receipt.get('registration')
    if (isinstance(reg, list) and len(reg) in (4, 5) and all(isinstance(f, str) for f in reg)
            and reg[2] == 'localhost' and Path(reg[3]).is_absolute()):
        return Path(reg[3]) / f'{name}_lgat'
    base = receipt.get('base')
    if isinstance(base, str) and Path(base).is_absolute():
        return Path(base) / 'log' / f'{name}_lgat'
    return None


def _plan_single(root, rows, name):
    row = rows.get(name)
    receipt_path = root / f'created-{name}.json'
    has_receipt = receipt_path.exists() or receipt_path.is_symlink()
    if row is None and not has_receipt:
        raise ValueError(f'Database {name} is not registered and has no creation receipt')
    active_log = None
    if row is not None:
        if len(row) in (4, 5) and row[2] == 'localhost':
            active_log = Path(row[3]) / f'{name}_lgat'
    else:
        receipt = _receipt_info(receipt_path, name)
        if receipt is not None:
            active_log = _receipt_active_log(receipt, name)
    if active_log is not None:
        pids = _active_lock_pids(active_log)
        if pids:
            raise ValueError(
                f'Database {name} has active lock on {active_log} '
                f'(PID {", ".join(str(p) for p in pids)}); stop the database before unregistering')
    return [(name, row is not None, has_receipt, 'explicitly selected')]


def _plan_prune_missing(root, rows):
    targets = []
    for name, fields in rows.items():
        if len(fields) not in (4, 5) or fields[2] != 'localhost':
            continue
        data_dir, log_dir = Path(fields[1]), Path(fields[3])
        if not data_dir.is_absolute() or not log_dir.is_absolute():
            continue
        if _path_missing(data_dir / name) and _path_missing(log_dir / f'{name}_lgat'):
            receipt_path = root / f'created-{name}.json'
            has_receipt = receipt_path.exists() or receipt_path.is_symlink()
            targets.append((name, True, has_receipt, 'missing primary volume and active log'))
    for receipt_path in sorted(root.glob('created-*.json')):
        name = receipt_path.name[len('created-'):-len('.json')]
        if not name or name in rows:
            continue
        receipt = _receipt_info(receipt_path, name)
        if receipt is None:
            continue
        primaries = _receipt_primary_paths(receipt, name)
        if not primaries or not all(_path_missing(p) for p in primaries):
            continue
        active_log = _receipt_active_log(receipt, name)
        if active_log is not None:
            try:
                if _active_lock_pids(active_log):
                    continue
            except OSError:
                continue
        targets.append((name, False, True, 'orphan receipt with missing primary volume'))
    return targets


def unregister_in_environment(args):
    has_name = args.name is not None
    if has_name and args.prune_missing:
        raise ValueError('Specify either NAME or --prune-missing, not both')
    if not has_name and not args.prune_missing:
        raise ValueError('Specify a database NAME or --prune-missing')
    if has_name and (not args.name or any(c.isspace() for c in args.name)
                     or '/' in args.name or '\\' in args.name or '\0' in args.name):
        raise ValueError(f'Invalid database name: {args.name!r}')
    worktree = args.worktree.resolve(strict=True)
    root = worktree / '.cub-workenv'
    if root.is_symlink():
        raise ValueError('Refusing a symlinked work environment directory')
    if not (root / 'state.json').is_file():
        raise ValueError('Environment is not initialized; run init first')

    def execute():
        state = json.loads((root / 'state.json').read_text())
        if state.get('status') != 'ready':
            raise ValueError('Incomplete environment; run doctor before unregistering a database')
        registry = root / 'databases/databases.txt'
        if not registry.is_file():
            raise ValueError(f'Database registry is missing: {registry}')
        content = registry.read_bytes()
        rows = registrations(content)
        targets = _plan_single(root, rows, args.name) if has_name else _plan_prune_missing(root, rows)
        if not targets:
            print('No missing databases or orphan receipts to unregister.')
            return
        if not args.apply:
            for name, has_row, has_receipt, why in targets:
                detail = ' and '.join((['registration'] if has_row else []) + (['receipt'] if has_receipt else []))
                print(f'WOULD UNREGISTER {name}: {detail} ({why}); physical storage preserved')
            print('Preview only; use --apply to unregister. Physical storage on disk is never deleted.')
            return
        row_names = {name for name, has_row, _, _ in targets if has_row}
        if row_names:
            _atomic_write_bytes(registry, _remove_registry_rows(content, row_names))
        for name, has_row, has_receipt, why in targets:
            if has_receipt:
                (root / f'created-{name}.json').unlink()
            detail = ' and '.join((['registration'] if has_row else []) + (['receipt'] if has_receipt else []))
            print(f'UNREGISTERED {name}: {detail} ({why}); physical storage preserved')
        print('Physical storage on disk was not modified.')

    if args.apply:
        with locked(root / 'init.lock'):
            execute()
    else:
        execute()
