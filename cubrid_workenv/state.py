"""Initialization lifecycle; ready is published only after native creation."""
import os
import json
from pathlib import Path
from .allocation import allocate, atomic_json, locked, update_install
from .doctor import read_state, ready_problems
from .runtime import write_environment, write_settings
from .database import prepare_databases, existing_registry


def initialize(args):
    worktree = args.worktree.resolve(strict=True)
    root = worktree / '.cub-workenv'
    if not root.exists():
        validate_install(args.install)
    root.mkdir(exist_ok=True)
    if root.is_symlink():
        raise ValueError('Refusing a symlinked work environment directory')
    with locked(root / 'init.lock'):
        marker = root / 'state.json'
        reset_state = None
        if marker.exists():
            state = read_state(worktree)
            if state.get('status') == 'ready':
                problems = ready_problems(state, worktree)
                if problems:
                    raise ValueError('Existing environment needs attention: ' + '; '.join(problems) + '; run doctor')
                print('Warning: work environment already initialized; unchanged.')
                return
            if state.get('status') == 'reset':
                from .reset import identity
                records = json.loads((args.state_home.resolve() / 'allocations.json').read_text())
                if (state.get('state_home') != str(args.state_home.resolve())
                        or state.get('install') != str(args.install.resolve())
                        or state.get('preset') != args.preset
                        or state.get('worktree') != str(worktree)
                        or state.get('allocation') not in records
                        or state['allocation'] != identity(state['allocation'])):
                    raise ValueError('Reset identity/selection differs or reset is unfinished; finish reset and use the recorded install, preset and state-home')
                reset_state = state
            else:
                raise ValueError('Incomplete initialization retained; run doctor and inspect before manual recovery')
        if reset_state is None and any(p.name != 'init.lock' for p in root.iterdir()):
            raise ValueError('Unknown existing settings or database artifacts preserved; inspect before initialization')
        if reset_state is not None:
            if args.database_registry or args.db_path:
                raise ValueError('Reset reinitialization preserves the existing database registry and paths; omit --database-registry/--db-path')
            registry = (root / 'databases/databases.txt').read_bytes()
            # Validate numeric-setting replacement before reserving any resources.
            from .runtime import reallocated_settings
            reallocated_settings(reset_state, reset_state['previous_allocation'])
        else:
            registry = existing_registry(worktree, args.database_registry)
        validate_install(args.install)
        state = {'schema': 1, 'status': 'preparing', 'worktree': str(worktree),
                 'install': str(args.install.resolve()), 'preset': args.preset,
                 'state_home': str(args.state_home.resolve())}
        if reset_state and reset_state.get('java_home'):
            state['java_home'] = reset_state['java_home']
        elif args.java_home:
            state['java_home'] = str(args.java_home.resolve(strict=True))
        state['stage'] = 'allocation'
        atomic_json(marker, state)
        try:
            state['allocation'] = allocate(worktree, args.state_home.resolve(), args.port_start, args.port_end,
                                           install=state['install'], shm_start=args.shm_start, shm_end=args.shm_end,
                                           reuse_identity=reset_state['allocation'] if reset_state else None)
            state['stage'] = 'settings'
            atomic_json(marker, state)
            if reset_state is None:
                write_settings(state)
            else:
                from .runtime import reallocated_settings
                for path, content in reallocated_settings(state, state['allocation']).items():
                    path.write_text(content)
            state['stage'] = 'database'
            atomic_json(marker, state)
            prepare_databases(state, registry, args.no_db, args.db_path)
            state['stage'] = 'environment publication'
            atomic_json(marker, state)
            write_environment(state)
            state['status'] = 'ready'
            state['stage'] = 'complete'
            atomic_json(marker, state)
        except (OSError, ValueError) as error:
            state['status'] = 'preparing'
            state['error'] = str(error)
            atomic_json(marker, state)
            raise ValueError(f'Initialization incomplete at {state["stage"]}: {error}; run doctor before manual recovery') from error
        print(f'Initialized {worktree} with {state["install"]} (preset {state["preset"]}).')
        print(f'Source {root / "env.sh"} in bash; use ordinary cubrid and csql commands.')


def switch_preset(args):
    worktree = args.worktree.resolve(strict=True)
    if not args.preset or not args.preset.strip():
        raise ValueError('Preset name must be non-empty')
    root = worktree / '.cub-workenv'
    if not root.exists():
        raise ValueError(f'Work environment is uninitialized; run cub-workenv init --worktree {worktree} first')
    if root.is_symlink():
        raise ValueError('Refusing a symlinked work environment directory')
    with locked(root / 'init.lock'):
        marker = root / 'state.json'
        if not marker.exists():
            raise ValueError('Work environment is uninitialized or incomplete; run doctor')
        state = read_state(worktree)
        status = state.get('status', 'unknown')
        if status == 'reset':
            raise ValueError('Work environment is reset; reinitialize explicitly with init before switching presets')
        if status != 'ready':
            raise ValueError(f'Work environment is not ready (status={status}); run doctor')
        problems = ready_problems(state, worktree)
        if problems:
            raise ValueError('Existing environment needs attention: ' + '; '.join(problems) + '; run doctor')
        if state['allocation'].get('install') != state['install']:
            raise ValueError('Selected installation differs from allocation installation; run doctor')
        validate_install(args.install)
        new_install = str(args.install.resolve())
        target_java_home = (str(args.java_home.resolve(strict=True))
                            if args.java_home is not None else state.get('java_home'))
        if (state['install'] == new_install
                and state['preset'] == args.preset
                and state.get('java_home') == target_java_home):
            print(f'Work environment {worktree} already uses {new_install} (preset {args.preset}); unchanged.')
            return
        from .reset import activity_problem
        reason = activity_problem(state['allocation'])
        if reason:
            raise ValueError(f'Cannot switch preset while environment is active: {reason}; stop running CUBRID services first')
        updated_allocation = update_install(worktree, Path(state['state_home']), state['allocation'], new_install)
        updated_state = dict(state, install=new_install, preset=args.preset, allocation=updated_allocation)
        if target_java_home is not None:
            updated_state['java_home'] = target_java_home
        atomic_json(marker, updated_state)
        write_environment(updated_state)
        print(f'Switched {worktree} from {state["install"]} (preset {state["preset"]}) '
              f'to {new_install} (preset {args.preset}).')
        print(f'Reload your shell (direnv reload or source {root / "env.sh"}) '
              'and verify build-version compatibility with existing databases before starting CUBRID services.')


def validate_install(install):
    if not all((install / 'bin' / name).is_file() and os.access(install / 'bin' / name, os.X_OK)
               for name in ('cubrid', 'csql')):
        raise ValueError('Selected installation is missing cubrid/csql; run just build-and-install for your preset, then run init explicitly.')
