# Allocation reclamation

Assignments survive stopped work environments. Only exhaustion of the configured
TCP or SysV shared-memory pool triggers inspection of recorded worktree paths.
There is no source-root traversal. The existing host allocation flock serializes
inspection, record release and reassignment with other cooperating initializers.

A record is released only when its worktree path is absent and its ports,
shared-memory keys, TMP/socket directory and discoverable process references
show no activity. Both IPv4 and IPv6 TCP bindings count as occupancy. Existing
worktrees, symlinked or inaccessible paths, live bound Unix sockets in
`/proc/net/unix` (including unlinked paths), unknown TMP entries (such as
regular files, subdirectories, symlinks or non-matching socket names), and
occupied IPC are kept.

`/proc/net/unix` is checked before inspecting TMP entries. If no live bound
socket exists under TMP, unbound socket files verified via `lstat()` (never
following symlinks) against known CUBRID patterns (`sp_*.sock`,
`CUBRID<master_port>` or `CUBRID[0-9]+` when `master_port` is absent, and
`cubrid_tcp_setup_server*`) do not block reclamation. `inactive_reason()` stays
strictly read-only and never removes files, databases, socket files, TMP
directories or IPC segments. Explicit callers can use `cleanup_inactive_tmp()`
to verify directory ownership (`O_NOFOLLOW` and `st_uid == getuid()`), confirm
no live `/proc/net/unix` sockets exist under TMP, unlink only verified unbound
CUBRID socket files, and `rmdir()` TMP when empty.

The allocator reads Linux `/proc` command lines across all readable PIDs first.
Foreign-UID processes skip `environ`, `cwd` and `exe` reads after command-line
matching: other users cannot enter our `0700` TMP directory, and TCP port, SysV
SHM and `/proc/net/unix` checks independently guard shared host resources. For
same-UID processes, `environ` and `cwd`/`exe` paths are checked; worktree,
installation and TMP paths identify a possible owner, and `CUBRID_CUBRID_PORT_ID`
matching the recorded `master_port` also counts. A same-UID `PermissionError`
(`EACCES`, for example `PR_SET_DUMPABLE=0` system daemons such as `(sd-pam)` or
`gnome-keyring-daemon`) is skipped for non-candidate commands, while CUBRID and
Java candidates (`cub_*`, `cubrid`, `csql`, `java`) still fail closed on
`PermissionError`. A restricted `/proc` mount or invisible PID namespace cannot
establish host-wide absence: run cooperating initialization in the same host
namespace. This is a point-in-time check, not an OS reservation against later
outside use.

On exhaustion, `allocations-reclamation.json` in `--state-home` records the most
recent pass as a list of `{allocation, action, reason}` objects. The ordinary
`allocations.json` schema is unchanged. The report and stderr explain retained
owners and reclaimed records. If capacity is still insufficient, initialization
fails and names `--port-start/--port-end` and `--shm-start/--shm-end` as explicit
configuration choices. The pool never grows automatically. The preparing state
of a failed initialization remains for diagnosis and manual recovery.

Before retrying after exhaustion, follow [the pre-allocation recovery procedure](workflow.md#diagnose-and-recover-deliberately). Changing ranges alone does not clear incomplete state.

Permission uncertainty can prevent reclamation on a busy multi-user host even
when a record appears stale. Resolve visibility or inspect the report manually;
absence of the source directory alone is insufficient evidence. Reclamation
does not bypass the dedicated-installation check when a caller selects an
installation still recorded for another worktree.

## Verification

`python3 -m unittest discover -s tests -v` includes a subprocess suite using
Linux `unshare` and `setpriv` alongside unit tests in `tests/test_reclamation.py`.
The namespace suite creates a private PID/proc/IPC namespace and drops capabilities
so positive process-absence evidence and `PR_SET_DUMPABLE=0` permission denials
are reproducible without inspecting unrelated host processes. TCP, UDS and SysV
resources are real. Twelve CLI/artifact cases cover retention, delayed
reclamation, IPv6 occupancy, IPC, live and unbound sockets, unknown TMP entries
and symlinks, live owners, inaccessible paths, same-UID non-candidate vs
candidate `EACCES`, shared-memory exhaustion and concurrent allocation. Direct
unit tests cover foreign-UID `cub_master` `EACCES`, same-UID `EACCES`
distinction, socket pattern and symlink verification, read-only `inactive_reason`
behavior, and `cleanup_inactive_tmp`. The namespace wrapper reports a skip if
the required Linux namespace tools are unavailable.

The fixture executables write native-shaped database registry output only; this
suite proves allocator behavior, not CUBRID database creation or broker behavior.
Ticket 05's separate engine evidence establishes the emitted broker IPC settings.
See [recorded checks](../tests/evidence/ticket04/README.md).
