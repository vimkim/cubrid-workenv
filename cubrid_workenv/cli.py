"""Public command line boundary."""
import argparse
import os
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(
        prog='cub-workenv',
        description='Prepare a built host worktree explicitly; use ordinary cubrid/csql after loading its environment.',
        epilog='Doctor is read-only. Native DB locking has bounded normal-path verification; init is not a sandbox. '
               'See docs/workflow.md for manual recovery, external DB lifetime and build-version compatibility.')
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', help='explicitly prepare a selected installation and testdb')
    init.add_argument('--worktree', type=Path, default=Path.cwd())
    init.add_argument('--install', type=Path, required=True)
    init.add_argument('--preset', required=True)
    init.add_argument('--state-home', type=Path, default=Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'cub-workenv')
    init.add_argument('--port-start', type=int, default=41000)
    init.add_argument('--port-end', type=int, default=41999)
    doctor = commands.add_parser('doctor', help='inspect initialization without changing it')
    doctor.add_argument('--worktree', type=Path, default=Path.cwd())
    doctor.add_argument('--install', type=Path, help='expected selected installation')
    doctor.add_argument('--preset', help='expected selected preset')
    doctor.add_argument('--native-error-file', type=Path, help='preserve and explain an existing native error; never reproduce it')
    doctor.add_argument('--json', action='store_true', help='emit structured schema-1 JSON diagnosis on stdout')
    clean = commands.add_parser('clean-sockets', help='preview or remove unbound stale Unix sockets in allocation TMP')
    clean.add_argument('--worktree', type=Path, default=Path.cwd())
    clean.add_argument('--apply', action='store_true', help='unlink verified unbound user-owned stale socket files')
    init.add_argument('--shm-start', type=lambda value: int(value, 0), default=0x62000000)
    init.add_argument('--shm-end', type=lambda value: int(value, 0), default=0x6200ffff)
    init.add_argument('--java-home', type=Path, default=Path(os.environ['JAVA_HOME']) if os.environ.get('JAVA_HOME') else None,
                      help='JDK for PL (defaults to JAVA_HOME; otherwise uses CUBRID build default)')
    init.add_argument('--database-registry', type=Path, help='copy existing local DB registrations; never copy another instance settings')
    init.add_argument('--no-db', action='store_true', help='prepare only; create a database later with create-db')
    init.add_argument('--db-path', type=Path)
    create = commands.add_parser('create-db', help='create an additional database without replacing existing storage')
    create.add_argument('name')
    create.add_argument('--worktree', type=Path, default=Path.cwd())
    create.add_argument('--path', type=Path)
    unregister = commands.add_parser(
        'unregister-db',
        help='remove database registry row and creation receipt without deleting physical storage (preview by default)')
    unregister.add_argument('name', nargs='?', help='database name to unregister (mutually exclusive with --prune-missing)')
    unregister.add_argument('--worktree', type=Path, default=Path.cwd())
    unregister.add_argument('--prune-missing', action='store_true',
                            help='unregister local DBs whose primary volume and active log are both missing, plus stale orphan receipts')
    unregister.add_argument('--apply', action='store_true', help='apply unregistration (preview by default)')
    env = commands.add_parser('env', help='emit bash cleanup and load a completed environment without diagnosis')
    env.add_argument('--worktree', type=Path, default=Path.cwd())
    env.add_argument('--preset')
    env.add_argument('--install', type=Path)
    switch = commands.add_parser('switch-preset', help='switch a ready worktree to another dedicated installation and preset')
    switch.add_argument('--worktree', type=Path, default=Path.cwd())
    switch.add_argument('--preset', required=True)
    switch.add_argument('--install', type=Path, required=True)
    switch.add_argument('--java-home', type=Path, default=None,
                        help='JDK for PL (defaults to preserving the recorded java_home)')
    for command in ('reset', 'reset-all'):
        reset = commands.add_parser(command, help='release numeric resources; preserve paths, databases and logs (preview by default)')
        reset.add_argument('--state-home', type=Path, help='allocation namespace (reset defaults to recorded namespace; reset-all to the host default)')
        reset.add_argument('--apply', action='store_true', help='apply the reset after inactivity checks')
        if command == 'reset':
            reset.add_argument('--worktree', type=Path, default=Path.cwd())
    prune = commands.add_parser('prune', help='prune missing linked Git worktrees and their idle allocations (preview by default)')
    prune.add_argument('--worktree', type=Path, default=Path.cwd(), help='repository worktree root to inspect')
    prune.add_argument('--state-home', type=Path, help='allocation namespace; defaults to current worktree selection or host default')
    prune.add_argument('--apply', action='store_true', help='remove eligible stale registrations and release their allocations')
    gc = commands.add_parser('gc', help='reclaim deleted or orphaned allocations across the allocation registry (preview by default)')
    gc.add_argument('--state-home', type=Path, help='allocation namespace; defaults to host default')
    gc.add_argument('--apply', action='store_true', help='reclaim eligible allocations from allocations.json')
    gc.add_argument('--clean-tmp', action='store_true', help='with --apply, remove verified unbound CUBRID sockets and empty TMP directories')
    deinit = commands.add_parser('deinit', help='safely deinitialize one worktree allocation before deletion or re-init (preview by default)')
    deinit.add_argument('--worktree', type=Path, default=Path.cwd(), help='worktree to deinitialize')
    deinit.add_argument('--state-home', type=Path, help='allocation namespace; defaults to recorded state-home or host default')
    deinit.add_argument('--apply', action='store_true', help='remove the allocation record and clean unbound TMP sockets')
    deinit.add_argument('--remove-dir', action='store_true', help='with --apply, remove .cub-workenv when free of DB files and unknown entries')
    status = commands.add_parser(
        'status',
        aliases=['list'],
        help='show active and dormant status for all allocated workenvs in the host namespace',
    )
    status.add_argument('--state-home', type=Path, help='allocation namespace; defaults to host default')
    status_filter = status.add_mutually_exclusive_group()
    status_filter.add_argument('--active', action='store_true', help='show only active and conflicted workenvs')
    status_filter.add_argument('--dormant', action='store_true', help='show only dormant workenvs')
    status.add_argument('--json', action='store_true', help='emit structured schema-1 JSON status on stdout')
    args = parser.parse_args()
    try:
        if args.command == 'prune':
            from .prune import prune
            prune(args)
        elif args.command == 'gc':
            from .lifecycle import gc
            gc(args)
        elif args.command == 'deinit':
            from .lifecycle import deinit
            deinit(args)
        elif args.command in ('status', 'list'):
            from .status import status
            return status(args)
        elif args.command in ('reset', 'reset-all'):
            from .reset import reset
            reset(args)
        elif args.command == 'env':
            from .loading import emit
            emit(args)
        elif args.command == 'switch-preset':
            from .state import switch_preset
            switch_preset(args)
        elif args.command == 'doctor':
            from .doctor import diagnose
            return diagnose(args)
        elif args.command == 'clean-sockets':
            from .doctor import clean_sockets
            return clean_sockets(args)
        elif args.command == 'create-db':
            from .database import create_in_environment
            create_in_environment(args)
        elif args.command == 'unregister-db':
            from .database import unregister_in_environment
            unregister_in_environment(args)
        else:
            from .state import initialize
            initialize(args)
        return 0
    except (ValueError, OSError) as error:
        print(f'cub-workenv: {error}', file=sys.stderr)
        return 1
