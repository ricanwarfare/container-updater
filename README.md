# Auto Docker Updater

A Bash utility that discovers Docker Compose stacks in the immediate subdirectories of `BASE_DIR`, pulls images for active services, and recreates them with a bounded health wait.

## Requirements

- Linux with Bash 4.3+, `flock` (util-linux), and standard utilities (`gzip` for compressed log rotation).
- Docker with access to its daemon, and the Compose V2 plugin supporting `up --wait --wait-timeout`.
- `curl` if failure webhooks are enabled.
- Python 3.8+ for guarded image pruning, signature verification, and regression tests.

## Setup

Place `updater.sh` in your preferred directory and make it executable:

```bash
chmod +x updater.sh
cp .env.example .env
```

For the common `$HOME/docker/<stack>` layout, the copied `.env` works as-is. Change `BASE_DIR` only when your Compose stacks live elsewhere. The script sources this file as **trusted Bash code**, so quote paths containing spaces and restrict write access. The `.env` file is untracked by Git (`.gitignore` protects it); `.env.example` provides portable defaults. Avoid committing credentials or server-specific paths.

CLI options override explicit environment variables, which override `.env`; `.env` overrides defaults:

```bash
BASE_DIR=/opt/containers DRY_RUN=true VERBOSE=true ./updater.sh
```

Relative paths resolve from the directory where the updater is invoked. Use absolute paths in cron jobs. Logs and locks are resolved before entering stack directories.

## CLI options and stack hooks

Use `--help` for all options: `--dry-run` (`-d`), `--verbose` (`-v`), `--quiet` / `--no-verbose` (`-q`), `--base-dir DIR` (`-b`), `--exclude DIRS` (`-e`), `--prune` (`-p`), `--no-prune`, `--no-autostart`, `--wait-timeout SEC`, `--stack-timeout SEC`, `--no-hooks`, `--signature-policy FILE`, `--no-signature`, `--require-signature`, `--status`, `--serve-status ADDR`, `--self-update` (`-u`), `--auto-update`, `--no-auto-update`, and `--version`.

A `.updaterignore` file inside a stack directory excludes it from updates and autostart. With `RUN_HOOKS=true` (default), trusted `pre-update.sh` and `post-update.sh` files run inside each active stack (executed directly if marked executable, or via Bash otherwise). Context variables `STACK_NAME`, `STACK_DIR`, and `ACTIVE_SERVICES` are exported for hook scripts. A failed pre-hook skips its update; a failed post-hook marks the run failed. Dry runs only log hooks and end with an explicit `[DRY RUN] Inspection finished` status, never `Global Update finished`. Disable them with `--no-hooks` or `RUN_HOOKS=false`.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `BASE_DIR` | `$HOME/docker` | Parent of stack directories |
| `EXCLUDE_DIRS` | empty | Colon-separated folder names to skip, including autostart |
| `DOCKER_BIN` | autodetected | Docker executable path (autodetects `docker` in `PATH` or Synology/system candidate paths) |
| `SELF_UPDATE` | `false` | Check for and apply updates from GitHub releases before stack updates |
| `GITHUB_REPO` | `ricanwarfare/container-updater` | GitHub repository to check for releases |
| `LOG_FILE` | `$BASE_DIR/container-updater/updater.log` | Append-only run log |
| `LOCK_FILE` | `$BASE_DIR/container-updater/updater.lock` | Persistent file used for a kernel lock |
| `DRY_RUN` | `false` | Inspect and log proposed actions without Docker mutations or webhooks |
| `VERBOSE` | `true` | Print log messages to standard output in addition to the log file |
| `PRUNE_IMAGES` | `false` | Enable guarded host-wide image retention after successful updates |
| `AUTOSTART` | `false` | Recover explicitly labelled exited containers in included stacks |
| `AUTOSTART_RETRY_DELAY` | `10` | Seconds before one retry of failed starts |
| `PULL_RETRIES` | `3` | Maximum pull attempts, at least 1 |
| `PULL_RETRY_DELAYS` | `15 45 120` | Space-separated backoff in seconds per failed pull attempt; the final value repeats. `0` disables the delay |
| `COMPOSE_PARALLEL_LIMIT` | `1` | Positive concurrency limit exported to Compose; `1` serializes Compose operations |
| `WAIT_TIMEOUT` | `300` | Maximum seconds for Compose's running/healthy wait, at least 1 |
| `STACK_TIMEOUT` | `1800` | Hard cap in seconds on each stack's Docker calls (pull / up / inspect / start); `0` disables |
| `LOCK_STALE_SECONDS` | `0` | Log the lock's age when a competing run has held it this long; `0` disables |
| `LOG_MAX_SIZE_KB` | `0` | Rotate above this size at startup; 0 disables rotation; retain five compressed archives |
| `NOTIFY_FAILURE_WEBHOOK` | empty | Optional failure notification endpoint |
| `NOTIFY_SUCCESS_WEBHOOK` | empty | Optional successful-run summary endpoint |
| `RUN_HOOKS` | `true` | Run trusted pre/post-update scripts |
| `COMPOSE_WAIT_TIMEOUT` | unset | Legacy alias used when `WAIT_TIMEOUT` is unset |
| `SIGNATURE_POLICY_FILE` | empty | cosign verification policy file; empty disables verification |
| `SIGNATURE_REQUIRE` | `false` | Refuse images not matched by any rule (requires a policy file) |
| `COSIGN_BIN` | autodetected | cosign executable used for verification |
| `STATUS_FILE` | next to `LOG_FILE` (`updater.status.json`) | Atomic JSON summary of the last non-dry run |
| `METRICS_FILE` | next to `LOG_FILE` (`updater.metrics.prom`) | Prometheus textfile metrics for the last non-dry run |
| `STATUS_TOKEN` | empty | Optional bearer token for `--serve-status` `/status` and `/metrics` |

Booleans accept exactly `true` or `false`. `--wait-timeout 0` or a zero timeout setting selects the bounded 300-second default. Numeric settings accept nonnegative integers of up to nine digits, with no leading zeros; `COMPOSE_PARALLEL_LIMIT` must be positive. Dry runs still create logs and acquire locks, and may rotate an existing log.

## Update behavior

Compose operations are serialized by default to reduce concurrent registry requests. Set `COMPOSE_PARALLEL_LIMIT=2` (or another positive integer) to increase concurrency. The updater exports this value even when configured without `export` in its `.env`; an explicit caller environment value takes precedence. Failed pulls retain three attempts by default, backing off `15`, `45` then `120` seconds so a registry rate limit (for example lscr.io's `toomanyrequests`) has time to clear instead of being re-tripped by a flat short retry. `PULL_RETRY_DELAY` is deprecated and ignored; set `PULL_RETRY_DELAYS` for a custom schedule, including `"0"` to disable the delay.

The scanner recognizes `compose.yaml`, `compose.yml`, `docker-compose.yaml`, and `docker-compose.yml`. Commands run inside each stack directory, leaving filename precedence, automatic override files, and stack `.env` settings to Compose. Inherited Compose settings such as `COMPOSE_FILE` and `COMPOSE_PROJECT_NAME` still apply; avoid setting these globally unless that is intended for every stack.

Only running or restarting services are selected. Paused-only and stopped-only services are skipped. Image pulls use `--ignore-buildable` to safely skip locally-built services. Dependency ordering and network links (such as VPN sidecars) are preserved during recreation, and orphan containers are neither selected nor removed. Compose applies the current configuration as well as new images. Updates happen at **service granularity**: if a scaled service has a mix of active and stopped/paused replicas, Compose may reconcile all its replicas. Exclude such stacks if individual replica states must be preserved.

A failed pull skips recreation for that stack. Status, autostart, pull, startup, and pruning failures are logged and result in exit code 1; other stacks continue where possible. Pruning is skipped after failures. Docker/Compose preflight failures stop the run. Success, including no eligible stacks, returns 0. Interrupts use exit codes 130/143.

The health wait detects startup failures; it does not roll back updates or guarantee continued health. Services without health checks need only reach the running state. `WAIT_TIMEOUT` bounds the health wait only, not image downloads or the whole command. `STACK_TIMEOUT` additionally bounds each individual Docker call, so a Docker socket call that wedges cannot stall the run — and therefore the run lock — indefinitely; when it fires, the failure is logged with the cap that triggered it. Set `STACK_TIMEOUT` below your scheduler's interval so one stack cannot consume the whole window. Note that `STACK_TIMEOUT` requires `timeout` on `PATH`, and a stack-level cap cannot tear down a nested Compose child that ignores `SIGTERM`, which is why no whole-run timeout option is offered: a run-wide cap that cannot reliably kill its own children would only give false assurance.

### Guarded image retention (v1.2.0+)

**Check `./updater.sh --version` first.** Older releases use an unrestricted dangling-image prune. Leave `PRUNE_IMAGES=false` until the new script is installed. On the new version preview with `./updater.sh --dry-run --prune` and check the log. Set `PRUNE_IMAGES=true` in the host's `.env` to use the existing update schedule, or override it with `--no-prune`. No second cron job is needed.

- Only after at least one successful stack update and zero failures, record running images with one tag and matching registry digests. Scope is the entire Docker daemon, **not** limited by `BASE_DIR` or `EXCLUDE_DIRS`. Use one trusted local daemon and a private, persistent lock directory per installation. Do not run concurrent external image management.
- Start the 30-day clock when a previously recorded image is first observed dangling, unused by **any** container (including stopped ones), with the same tag now running on a replacement. This is observation time, not build time. Checks happen only on enabled successful runs; changes between observations cannot be detected. Untracked old images are never swept up.
- Keep at least the two most recently retired images per exact tag. Preserve tagged images, local-only builds and uncertain provenance. Pin any additional rollback with a separate tag. Before removal recheck Docker's dangling filter, container references and tags. Use full IDs with `docker image rm --no-prune`, never force, never remove volumes or prune build cache.
- The journal is `<LOCK_FILE>.images.json`, replaced atomically. First run only establishes a baseline. Losing the journal restarts tracking; malformed JSON fails the run. Dry runs preview existing candidates without writing the journal. Missing Python or failed Docker checks report failure rather than falling back to a broad prune.

### Optional autostart

Enable `AUTOSTART=true` and add this **container label** to services you want recovered:

```yaml
services:
  app:
    image: example/app:latest
    restart: unless-stopped
    labels:
      container-updater.autostart: "true"
```

The container must have the label applied by Compose and use `always` or `unless-stopped`. This opts it into being started even after a manual stop: restart policy alone cannot identify why it stopped. Only exited containers in discovered, non-excluded projects are considered. Autostart is disabled by default, a change from the previous version's global recovery behavior.

### Failure notifications

Failure payloads include `service`, `error`, and `host`, plus `text` and `content` message fields. Successful-run payloads include `status`, `updated`, `skipped`, `total`, `duration`, `host`, `text`, and `content`. Logs also summarize updated, skipped, planned, and failed operations and elapsed seconds. JSON strings are escaped, requests have a 10-second connect timeout and 30-second total timeout, and delivery failures are logged. Dry runs do not send notifications. The message fields retain the remote version’s Slack/Discord-oriented payload format; endpoint compatibility has not been verified against live services. Other providers may require an adapter.

### Synology DSM compatibility & Docker autodetection

On systems like Synology DSM, Task Scheduler executes scheduled user-defined scripts in a restricted environment with a minimal `PATH` (`/bin:/sbin:/usr/bin:/usr/sbin`). As a result, standard paths like `/usr/local/bin` and package directories are missing from the environment.

`updater.sh` automatically handles this:
1. It inspects and expands `PATH` with `/usr/local/bin`, `/usr/syno/bin`, `/var/packages/ContainerManager/target/usr/bin`, and `/var/packages/Docker/target/usr/bin` if present.
2. If `DOCKER_BIN` is not explicitly configured, it searches `PATH` and probes known candidate locations:
   - `/usr/local/bin/docker` (standard Synology symlink)
   - `/var/packages/ContainerManager/target/usr/bin/docker` (DSM 7 Container Manager)
   - `/var/packages/Docker/target/usr/bin/docker` (DSM 6 / legacy Docker package)
   - `/usr/syno/bin/docker`
   - `/snap/bin/docker`
   - `/usr/bin/docker` and `/bin/docker`
3. When resolved, the directory containing Docker is also added to `PATH` so Docker Compose plugins and companion tools are discoverable.

### Self-updating from GitHub releases

`updater.sh` can automatically check for and download new releases from GitHub:

- **Manual update**: Run `./updater.sh --self-update` (or `-u`) to check GitHub releases, download updates, verify integrity, and atomically update the script in place.
- **Scheduled updates**: Set `SELF_UPDATE=true` in `.env` or pass `--auto-update`. Before updating stacks, the script checks for a newer version tag on GitHub. If found, it updates `updater.sh` and restarts execution cleanly via `exec` under the existing process lock.
- **Verification & safety**:
  - The updater attempts to download the release asset `updater.sh` first, falling back to the raw repository script for the release tag.
  - Downloaded updates are strictly validated before replacement: verifying non-empty content, bash shebang, and bash syntax check (`bash -n`).
  - Dry runs (`-d`, `--dry-run`) report when a newer release is available without mutating the script.

### Lock migration

`flock` releases the lock automatically after the updater and its child commands exit, including crashes. The lock file remains on disk; its presence does not mean a run is active. Never delete it during a run. All invocations must use the same lock path to serialize access.

When upgrading from the previous PID/directory lock implementation, let old runs finish before launching the new version. Old `.lock.d` directories are ignored by the new version; mixed old/new script versions do not share a locking protocol.

## Image signature verification

Signature verification is opt-in and runs **after a successful pull, before recreating containers**, so an image that fails policy never replaces a running container. It uses [cosign](https://docs.sigstore.dev/cosign/) (`cosign verify`), which must be on `PATH` or pointed to by `COSIGN_BIN`. Any `enforce` rule (or `SIGNATURE_REQUIRE=true`) without cosign available aborts the run before touching Docker.

Set `SIGNATURE_POLICY_FILE` (or `--signature-policy FILE`) to a text file with one rule per line:

```
# <image-glob> <enforce|warn> <cosign verify arguments...>
ghcr.io/example/* enforce --certificate-identity-regexp ^https://github\\.com/example/.* --certificate-oidc-issuer https://token.actions.githubusercontent.com
lscr.io/linuxserver/* warn --key /etc/container-updater/cosign.pub
```

- The first rule whose glob matches the image reference applies (Bash wildcards: `*` and `?`; matching is against the image string as written in Compose).
- `enforce` fails the stack and skips its update; `warn` logs a warning and continues. Verification is run against the freshly pulled digest (`repo@sha256:...`), not the mutable tag.
- Images matching no rule are allowed unless `SIGNATURE_REQUIRE=true`, which rejects them. Locally built images without a registry digest are rejected when matched by an `enforce` rule and logged as skipped in `warn` mode. Services that define only `build:` (no `image:`) have no registry digest: `enforce`/`SIGNATURE_REQUIRE=true` fails the stack, `warn` logs and skips them.
- Arguments after the mode are split on whitespace and passed verbatim to `cosign verify`; do not use shell-style quoting or spaces inside an argument.
- A missing policy file, malformed line, or invalid mode is fatal at startup. `--no-signature` disables verification for one run.

## Status, metrics and HTTP API

Every non-dry run atomically writes two files next to `LOG_FILE` (override with `STATUS_FILE` / `METRICS_FILE`):

- `updater.status.json`: host, version, timestamp, duration, success, stack counts, failure count, signature failure count, error messages, and log path. Read it with `./updater.sh --status` (prints the JSON without touching Docker).
- `updater.metrics.prom`: Prometheus textfile metrics — `container_updater_last_run_timestamp_seconds`, `container_updater_last_run_duration_seconds`, `container_updater_last_run_success`, `container_updater_stacks_total/updated/skipped`, `container_updater_failures`, `container_updater_signature_verification_failures`, and `container_updater_info{version,host}`. Dry runs leave both files untouched.

`./updater.sh --serve-status 127.0.0.1:8090` runs a foreground read-only HTTP server: `GET /healthz` (always 200 JSON), `GET /status` (the JSON file), and `GET /metrics` (Prometheus text). It binds loopback by default; pass `HOST:PORT` for LAN access. Setting `STATUS_TOKEN` requires `Authorization: Bearer <token>` on `/status` and `/metrics`. It serves files as-is, has no TLS, and is a separate long-lived process (use a systemd unit or your process manager); the scheduled updater itself remains a one-shot run.

## Scheduling and logs

For Sundays at 3 AM:

```cron
0 3 * * 0 /absolute/path/to/updater.sh
```

Inspect `LOG_FILE` for details, or use `VERBOSE=true` interactively. Exit status can be monitored by a scheduler.

## Development & CI

Run syntax verification and the full regression test suite locally:

```bash
bash -n updater.sh
python3 -m unittest discover -s tests -v
```

Automated testing is configured via GitHub Actions in [`.github/workflows/ci.yml`](.github/workflows/ci.yml), which automatically validates Bash syntax, runs ShellCheck linting, and executes the full regression suite on every push and pull request.

## Release notes

### v1.2.0

- Image pruning now defaults off. Existing opt-ins switch to 30-day guarded retention with two rollback versions per tag; Python 3.8+ required when enabled.

### v1.1.0

- Replace the single fixed pull retry delay with a staged backoff schedule, `PULL_RETRY_DELAYS` (default `15 45 120` seconds; the final value repeats). A flat 5-second retry never outlived a registry rate-limit window: every nightly run on docker-vm and the Pi5 exhausted three attempts inside ~10 seconds against `lscr.io` (`toomanyrequests`), so stacks were reported failed while the images themselves were fine.
- `PULL_RETRY_DELAY` is deprecated: still parsed for compatibility, ignored for scheduling, and reported once on stderr when set. `PULL_RETRY_DELAYS` is validated as a non-empty list of nonnegative integers before Docker is invoked.
- Validation and retry behavior are covered by tests: default schedule, custom schedule with wraparound, caller precedence over `.env`, malformed values, and deprecation of `PULL_RETRY_DELAY`.

### v1.0.2

- List stopped containers for the autostart scan with `compose ps -q` and resolve names through `docker inspect`, instead of a Compose `--format '{{.Name}}'` template. Synology ContainerManager's Compose build (v2.20.1-6047) rejects every template field with `parsing failed` and exits 1, which aborted the scan and reported a phantom `Cannot list exited containers` failure on stacks that had updated fine.
- Add regression coverage: the test daemon now fails any templated `compose ps`, so a reintroduced template breaks the suite.

### v1.0.1

- Default to sequential Compose operations with exported, configurable `COMPOSE_PARALLEL_LIMIT=1`; reject nonpositive or malformed limits before invoking Docker.
- Increase the default pull retry delay from 5 to 60 seconds, retaining three attempts and explicit delay overrides (including `0`).
- Add regression coverage for defaults, configuration export, caller precedence, validation, and retry behavior.
