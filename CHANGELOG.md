# Changelog

## 0.4.1 — 2026-12-28

Low-severity bug fixes:

- **#10**: `apt-try-failure.service` now escapes the percent signs
  in its `date -u +%%FT%%TZ` format, so systemd no longer expands
  `%T` as the temporary-directory specifier and the failure log
  gets a real UTC timestamp. `doctor --fix` detects and rewrites
  stale failure units already written to disk.
- **#11**: trials record `installed_at` (when installation
  finished) and “looks used” hints compare binary access time
  against it instead of the trial start, so atime set by dpkg
  while unpacking no longer makes a fresh trial look used.
  Legacy state without `installed_at` falls back to `created`.

## 0.4.0 — 2026-12-28

Medium-severity bug fixes:

- **#5**: reverse-dependency guard now passes
  `--no-recommends --no-suggests --no-conflicts --no-breaks
  --no-replaces --no-enhances` to `apt-cache rdepends` — only hard
  dependencies protect a trial package; a package that is merely
  suggested/conflicted no longer becomes permanent.
- **#6**: `install` / `install --dry-run` check the pre-flight
  simulate exit code — unknown packages show apt's "Unable to
  locate package" error and exit non-zero.
- **#7**: foreign-architecture packages are tracked by dpkg
  `binary:Package` identity (bare = native, `name:arch` = foreign)
  in the install diff, manual protection, shield, sizes and purge;
  legacy bare-name state files are resolved against the installed
  set.
- **#8**: new package `postinst` restores the timer units,
  NeverAutoRemove shield and logrotate entry on reinstall when
  trial state exists, so trials resume automatically.
- **#9**: `dpkg --audit` now also guards `check` (when trials have
  expired; expiry warnings still sent otherwise) and `remove`.
- **#12**: CI smoke test no longer hides failures with `|| true` —
  it asserts the trial package is installed/listed after install,
  gone after remove, and a pre-existing package survives.

## 0.3.2 — 2026-12-28

High-severity bug fixes:

- **#2**: `--root PATH` no longer pretends to operate on a mounted
  rootfs. Mutating commands (`install`/`keep`/`extend`/`check`/
  `remove`) refuse `--root != /` because apt/dpkg would still
  target the host; read-only `list`/`history`/`doctor` may use it,
  and tests opt in with `APT_TRY_FIXTURE=1`.
- **#3**: trial installs that would silently remove existing
  conflicting packages (e.g. exim4 vs postfix) are refused with
  the packages listed; `--dry-run` shows them, `--allow-removals`
  overrides (recorded in state/history), and real installs pass
  `--no-remove` to apt as a second safeguard.
- **#4**: `%` in `/etc/apt-try.conf` values (e.g. `%20` in a
  webhook URL) no longer crashes `check`
  (`ConfigParser(interpolation=None)`); state is saved after each
  purged trial before notifying, and notify/config errors warn
  only, never interrupting `check`.

## 0.3.1 — 2026-12-28

Critical purge-safety fixes:

- **#13**: purge simulate guard now accepts apt's `Purg` lines (it
  only looked for `Remv`, so it never triggered in purge mode) and
  protects everything if the simulate command itself fails. The
  dependency of a manually marked package is no longer purged.
- **#1**: removed the system-wide `apt-get autoremove [--purge]`
  after trial purge and `--rollback-on-fail`. Only the recorded
  install diff is removed; pre-existing autoremovable packages
  outside the trial survive.

## 0.3.0 — 2026-12-24

History command, doctor/repair, install --dry-run and --remove-only,
trial size + usage hints in list, bash/zsh completions, logrotate,
prerm/postrm cleanup, expanded README/man, issue templates.

## 0.2.0 — 2026-12-24

Purge safety guards (reverse-dependency + simulate, protected
packages marked manual), keep keeps deps, essential-package guard,
extend command, /etc/apt-try.conf with notify (email/webhook/
Telegram), partial-install recording/rollback, per-trial error
isolation, dpkg --audit pre-check.

## 0.1.0 — 2026-12-24

Initial release: trial installs with deadline, keep/list/check/
remove, manual-mark protection, NeverAutoRemove shield, systemd
timer, .deb packaging.
