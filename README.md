<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/hero-light.svg">
    <img src="./assets/readme/hero-light.svg" width="100%" alt="cubrid-workenv: dedicated host environments for each CUBRID source worktree">
  </picture>
</p>

<p align="center"><strong>English</strong> · <a href="./README.ko.md">한국어</a></p>

`cubrid-workenv` prepares a dedicated CUBRID host environment for each source worktree so parallel worktrees do not collide on ports, shared-memory keys, Unix sockets, or database registries. After initialization, you run ordinary `cubrid` and `csql` commands.

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/how-it-works-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/how-it-works-light.svg">
    <img src="./assets/readme/how-it-works-light.svg" width="100%" alt="Workflow showing cub-workenv init allocating ports, SHM keys, and short TMP socket paths, generating .cub-workenv settings and env.sh, and supporting read-only doctor/status and preview-first reset/prune/gc">
  </picture>
</p>

One-time `cub-workenv init` locks the shared host allocation registry (default `${XDG_STATE_HOME:-$HOME/.local/state}/cub-workenv`), assigns unique master/broker ports, broker SysV shared-memory keys, and a short `/tmp/cwe-<uid>/<hash>` socket directory, then writes `.cub-workenv/` configuration, `env.sh`, and `testdb` (unless `--no-db` is set). Everyday `source .cub-workenv/env.sh` clears inherited `CUBRID*` overrides and loads one matching selection without running full diagnosis. Read-only `doctor` and `status` inspect live state; cleanup commands (`unregister-db`, `clean-sockets`, `reset`, `reset-all`, `prune`, `gc`, `deinit`) preview by default and change state only with `--apply`.

## Quickstart

Requires **Linux, Python 3.10+, and Bash** with [uv](https://docs.astral.sh/uv/) installed. Build and install CUBRID into a dedicated directory first (`--preset` only records your build label). Run `just --choose` to browse repo recipes, or install and initialize:

```sh
just sync
cub-workenv init --worktree /path/to/source \
  --install /path/to/dedicated/install --preset debug_gcc
source /path/to/source/.cub-workenv/env.sh
```

Then use ordinary native commands:

```sh
cubrid server start testdb
csql -C -u dba -c 'select 42;' testdb
cubrid server stop testdb
```

`just install` is an alias for `just sync` (which runs `uv tool install --reinstall .` and replaces only a legacy launcher symlink from this checkout). Add `~/.local/bin` to `PATH` if needed, or set `CUB_WORKENV_BIN_DIR` / `UV_TOOL_BIN_DIR`. You can also invoke `bin/cub-workenv` directly. PL uses the installation's default Java unless `--java-home` or `JAVA_HOME` selects a compatible JDK at initialization.

## Verification

<p align="center">
  <img src="./assets/readme/worktrees.svg" width="100%" alt="Two worktrees with dedicated installations and separate physical databases named testdb: A reads 111 and B reads 222.">
</p>

In the [recorded coexistence check](tests/evidence/ticket09-coexistence/results.json) (CUBRID `11.5.0.2635-30043f4`, commit `30043f492225c8350aa15455dc329c87227b5fdf`, Java 8 on Linux), worktree A read `111` and worktree B read `222` from separate same-named `testdb` databases via csql and JDBC. Worktree B kept serving after A's server and broker stopped. See the [verification report](docs/evidence/ticket09-workflow.md).

| Evaluated behavior | Recorded observation |
| --- | --- |
| Independent environments | csql, JDBC, and PL remained usable in B after A's server and broker stopped. [Coexistence evidence](tests/evidence/ticket09-coexistence/results.json) |
| Environment selection | A-to-B switching selected the intended instance; repeated entry skipped initialization and full diagnosis. [Loader evidence](docs/evidence/ticket07-environment.md) |
| Shared physical storage | Competing server and standalone opens were rejected; normal shutdown allowed sequential reuse. [Native evidence](tests/evidence/ticket09-shared/results.json) |
| Read-only diagnosis | Protected artifact hashes, live PIDs, and socket metadata stayed unchanged. [Doctor evidence](tests/evidence/ticket09-doctor/results.json) |
| Database lifetime | External data, log, and LOB storage survived worktree removal. [Lifetime evidence](tests/evidence/ticket09-lifetime/results.json) |

These records cover those specific revisions, not every later build. The source-build `ctest` run reported **No tests were found**, and several CLI suites stub native utilities.

## Commands

| Command | Purpose |
| --- | --- |
| `init` | [Prepare an environment](docs/workflow.md#first-use); `--no-db` defers `testdb` creation. |
| `create-db NAME` | [Add a database](docs/database-selection.md); `--path` selects external storage. |
| `unregister-db` | [Preview removing a DB registration and receipt](docs/database-selection.md) without deleting storage; `--prune-missing` cleans missing local DBs. |
| `env` | [Emit Bash](docs/workflow.md#first-use) to load a ready environment and verify expected selections. |
| `switch-preset` | [Switch an idle ready worktree](docs/workflow.md#first-use) to another dedicated installation and preset. |
| `status` (`list`) | [Summarize active and dormant workenvs](docs/doctor.md#host-wide-status-status) across `allocations.json` without changing state (`--active`, `--dormant`, `--json`, or `just status`). |
| `doctor` | [Inspect selection, storage, and ownership](docs/doctor.md) without changing state (`--json` emits schema-1 JSON). |
| `clean-sockets` | [Preview removing unbound stale CUBRID sockets](docs/doctor.md) in the worktree's TMP directory. |
| `reset` / `reset-all` | [Preview releasing ports and SHM assignments](docs/reset.md) for reinitialization. |
| `prune` | [Preview removing missing linked worktree registrations](docs/prune.md) and their idle allocations. |
| `gc` | [Preview reclaiming deleted or orphaned allocations](docs/prune.md) across `allocations.json`; `--clean-tmp` removes unbound sockets and empty TMP directories. |
| `deinit` | [Preview tearing down one worktree's allocation](docs/reset.md) (`--remove-dir` removes empty `.cub-workenv` control files). |

```sh
cub-workenv create-db example --worktree /path/to/source
cub-workenv doctor --worktree /path/to/source \
  --install /path/to/dedicated/install --preset debug_gcc
```

Mutating cleanup commands apply changes only with `--apply`, after inactivity and lock checks. They never stop processes or delete physical database storage.

## Why this exists

Git separates source files across worktrees, but CUBRID host runtime resources still share the OS: master and broker ports, broker shared-memory keys, database registries, master/PL Unix socket paths, and installation-local PL info files. Inherited shell variables can silently point worktree B's commands at worktree A's running server. The [source investigation](docs/handoff-instance-isolation.md) maps those conflicts, and the [design interview](.scratch/workenv/design-interview.md#existing-tooling-facts) records why the previous direnv loader became slow on routine shell entry.

| Approach | Trade-off |
| --- | --- |
| Run one environment at a time | Stop and switch between runs; long tests block other work. |
| Configure each host manually | Coordinate installations, registries, ports, IPC keys, and sockets per worktree. |
| Use separate containers | Separate namespaces, but manage mounts and storage through a container workflow. |

`cubrid-workenv` automates coordinated host configuration while keeping native `cubrid` and `csql` commands and separating one-time setup from lightweight shell entry. See the [complete workflow](docs/workflow.md) for pool ranges, storage defaults, direnv integration, and manual recovery.

## Scope and limitations

- **Cooperative host configuration.** Cooperating workenvs must share the same allocation namespace. Stopped workenvs keep assignments; allocation checks current occupancy during init and is not a lasting OS reservation or sandbox.
- **Partial diagnostic visibility.** Permissions, PID reuse, and namespace boundaries limit ownership inspection. `doctor` is not an atomic snapshot or runtime lease.
- **Bounded native-locking evidence.** Sequential independent opens worked with native locking enabled; simultaneous first-opener races, disabled locking, crash recovery, and network filesystems remain unverified.
- **Service and JDK scope.** Covers a server, one `workenv` broker, and PL over Unix sockets on Linux. Java 21 failed PL startup in an earlier experiment. HA, CUBRID Manager, and container execution (`cubrid-box`) are out of scope.
- **Manual recovery and finite pools.** Failed init retains stage, allocation, logs, and DB artifacts with no automatic repair or backup. Worktree relocation/renaming is unsupported, and Unix socket paths have length limits. See [reclamation](docs/allocation-reclamation.md) and [worktree removal](docs/database-lifetime.md).
- **Host-specific entry timings.** Recorded entry timings are observations, not an SLA. See [timings and limits](docs/evidence/ticket07-environment.md#timings-and-limits).

## Development and license

Run the CLI test suite:

```sh
python3 -m unittest discover -s tests -v
```

Key docs: [workflow](docs/workflow.md), [database selection](docs/database-selection.md), [doctor](docs/doctor.md), [reset](docs/reset.md), [prune](docs/prune.md), [allocation reclamation](docs/allocation-reclamation.md), [native locking experiment](experiments/native-db-exclusion/README.md), [specification](.scratch/workenv/spec.md), and [handoff](HANDOFF.md).

Proposed follow-ups (not implemented): benchmark ready-environment loading across retained worktree counts, and expand failure/recovery fixtures for interrupted init and simultaneous first openers.

No `LICENSE` file is included in this repository.
