# apt-try

[![CI](https://github.com/shuvo-halder/apt-try/actions/workflows/ci.yml/badge.svg)](https://github.com/shuvo-halder/apt-try/actions/workflows/ci.yml)

**Trial apt installs that auto-purge if you don't keep them.**

You install a package "just to try it". Three months later it's still
there, with all its dependencies, and you no longer remember why.
apt-try gives every trial an expiry date.

```bash
sudo apt-try install htop            # trial: 7 days
sudo apt-try install --days 3 nginx  # trial: 3 days
apt-try list                         # what's on trial, days left
sudo apt-try keep htop               # keep it permanently
sudo apt-try extend nginx --days 7   # or: extend nginx --until 2027-01-15
sudo apt-try remove nginx            # purge it now
sudo apt-try check                   # purge expired trials (timer does this daily)
```

If the deadline passes and you never said `keep`, the package **and
everything it pulled in** are purged automatically by a daily systemd
timer.

## How it works

1. `install` snapshots the installed-package set, runs
   `apt-get install`, and diffs — so apt-try knows exactly which
   packages the trial brought in (requested + dependencies).
2. Those packages are marked `auto` (`apt-mark auto`) and recorded in
   `/var/lib/apt-try/state.json` with a deadline. An
   `APT::NeverAutoRemove` shield (`/etc/apt/apt.conf.d/99apt-try`)
   protects them from a stray `apt autoremove` before the deadline.
3. A daily systemd timer (`apt-try.timer`) runs `apt-try check --yes`.
4. On expiry, apt-try purges only the recorded set. It never runs a
   system-wide `apt-get autoremove`, so pre-existing autoremovable
   packages outside the trial are untouched.

## Sample session

```console
$ sudo apt-try install --dry-run htop
[dry-run] Would install 2 package(s) as a 7-day trial (1.0 MB installed size): htop, libnl-3-200
[dry-run] Nothing installed, no trial recorded.
$ sudo apt-try install htop
Trial a1b2c3d4: htop (2 package(s) installed) - auto-purge in 7 day(s) unless you run: apt-try keep htop
$ apt-try list
a1b2c3d4  htop  [6.9 day(s) left]  1.0 MB  on expiry: purge  packages: htop, libnl-3-200
$ sudo apt-try extend htop --days 7
Extended trial a1b2c3d4 (htop) to 2027-01-08 10:00 UTC
$ sudo apt-try keep htop
Kept (marked manual, removed from trial): htop, libnl-3-200
$ apt-try history
2026-12-24 10:00 UTC  install  htop
2026-12-24 10:01 UTC  extend   htop
2026-12-24 10:02 UTC  keep     htop
$ apt-try doctor
doctor: OK - state, shield and timer are consistent.
```

## Safety rules

- **Pre-existing packages are never purged** — only the install diff
  is recorded. Installing something already present records no trial.
- **Manual mark wins**: if you `apt-mark manual <pkg>` (or
  `apt-try keep`) after the trial started, that package is protected
  at purge time and reported, never removed.
- **Reverse-dependency guard**: before purging, apt-try checks
  `apt-cache rdepends --installed` (hard dependencies only —
  Recommends/Suggests/Conflicts/Breaks/Replaces/Enhances are
  excluded, since they do not break without the package and must
  not make a trial permanent) and an `apt-get purge --simulate`.
  A trial package needed by an installed package outside the trial
  is protected (kept + marked manual + reported) — purge never
  removes packages outside the trial set.
- **Keep keeps deps**: `apt-try keep <pkg>` keeps the whole trial
  set (dependency attribution inside one install diff is ambiguous;
  this also resolves virtual package names to their provider).
- **No silent removals**: if installing the trial would remove an
  existing conflicting package (e.g. exim4 vs postfix), the install
  is refused and the packages are listed (`--dry-run` shows them
  too). `--allow-removals` overrides, recorded in state/history;
  expiry does not bring removed packages back. Real installs also
  pass `--no-remove` to apt as a second safeguard.
- **Essential guard**: trials of `Essential: yes`, `Priority:
  required`, or kernel/init/boot packages are refused unless
  `--force`.
- **Partial installs**: if `apt-get install` fails half-way, what
  did get installed is recorded as a trial (clearly reported) so it
  still gets cleaned up — or purged immediately with
  `--rollback-on-fail`. A broken dpkg state (`dpkg --audit`) refuses
  mutating commands — including `check` with expired trials and
  `remove` (a `check` with nothing expired still sends the 24h
  expiry warnings). One failing trial never blocks other expired
  trials in `check`.
- **Foreign architectures**: packages are tracked by dpkg
  `binary:Package` identity — bare name for the native architecture,
  `name:arch` (e.g. `wine:i386`) for foreign ones — in the install
  diff, manual-mark protection, shield and purge, so a trial of
  `wine:i386` never touches native `wine`. Pre-0.4.0 state files
  with bare names are resolved against the installed set.
- **Unknown packages fail loudly**: if the pre-flight
  `apt-get install --simulate` fails (e.g. "Unable to locate
  package"), `install` and `install --dry-run` show apt's error
  and exit non-zero instead of reporting success.
- Interactive `check`/`remove` ask before purging; the timer uses
  `--yes`. `check --dry-run` shows the purge set without touching
  anything.
- State writes are atomic; a corrupt state file stops apt-try with a
  clear error instead of guessing. A lock file prevents concurrent runs.
- Package names are validated; apt is always invoked without a shell.

## Install

From the signed APT repository (Ubuntu/Debian/Kali):

```bash
curl -fsSL https://shuvo-halder.github.io/apt-try/key.gpg | sudo gpg --dearmor -o /usr/share/keyrings/apt-try.gpg
echo "deb [signed-by=/usr/share/keyrings/apt-try.gpg] https://shuvo-halder.github.io/apt-try stable main" | sudo tee /etc/apt/sources.list.d/apt-try.list
sudo apt update
sudo apt install apt-try
```

From the .deb (GitHub Releases):

```bash
sudo apt install ./apt-try_0.4.1_all.deb
```

From source:

```bash
git clone https://github.com/shuvo-halder/apt-try
cd apt-try && sudo make install
```

Requires Python ≥ 3.8 (stdlib only, no dependencies), apt/dpkg.
Ubuntu/Debian/Kali and derivatives.

## Usage

```
apt-try [--root PATH] [--json] <command>

  install [--days N] [--no-timer] [--force] [--rollback-on-fail]
          [--dry-run] [--remove-only] [--allow-removals] <pkg...>
  keep <pkg...>                              keep permanently (mark manual)
  extend [--days N | --until YYYY-MM-DD] <pkg>
  list | status                              trials, days left, size, usage hints
  check [--dry-run] [--yes]                  purge expired trials
  remove [--yes] <pkg>                       purge a trial now
  history [-n N]                             past install/keep/extend/purge events
  doctor [--fix]                             state/shield/timer consistency check
```

Mutating commands need root; apt-try re-execs itself with `sudo` if
needed. `--root PATH` only redirects apt-try's own files (state,
shield, timer units) — apt/dpkg would still target the host, so
mutating commands (`install`/`keep`/`extend`/`check`/`remove`)
refuse `--root != /`. Read-only `list`/`history`/`doctor` may use
it; tests opt in with `APT_TRY_FIXTURE=1` (stubbed apt only).
`APT_TRY_STATE` overrides the state file path.

`apt-try --json list` prints machine-readable trials (also
`--json history`, `--json doctor`). `install --dry-run` previews the
would-install set and installed size without installing anything.
`install --remove-only` makes expiry `remove` instead of `purge`, so
config files of the trial packages are kept. `list` shows each
trial's installed size and advisory usage hints (binary accessed
since install finished, or a same-named service enabled) — hints
only, apt-try never auto-keeps. Every install/keep/extend/expire/
purge is appended to `/var/lib/apt-try/history.jsonl` (capped at 500
events); `apt-try history` shows it. `apt-try doctor` reconciles
state against installed/manual packages, the NeverAutoRemove shield
and the timer units, and `--fix` repairs shield/timer drift and
drops dead trials. Bash and zsh completions ship in `completions/`
and are installed by the .deb / `make install`.

## Configuration

`/etc/apt-try.conf` (see `packaging/apt-try.conf.example`):

```ini
[apt-try]
default_days = 7

[notify]
email = you@example.com
# webhook_url = https://example.com/hook
# telegram_bot_token = 123456:ABC-DEF
# telegram_chat_id = 123456789
```

With `[notify]` set, `check` sends a warning 24 hours before a
trial expires (once per trial) and a notice after purging, via
email (SMTP), webhook JSON POST, and/or Telegram. Notification
failures only warn — a notify/config problem never interrupts
`check`, and state is saved after each purged trial before
notifying. Config values may contain `%` (e.g. `%20` in a webhook
URL). The timer service logs to `/var/log/apt-try.log`
and has an `OnFailure=` unit that records check failures there.

## FAQ

**Two trials share a dependency — what happens?**
The reverse-dependency guard protects the shared dependency while
the other trial's package still needs it: it is kept, marked manual
and reported at purge time. The rest of the expiring trial is still
purged. Run `apt-try doctor` any time to see drift like this.

**I kept a package but its dependencies were purged?**
They were not: `apt-try keep <pkg>` keeps the whole trial set,
dependencies included, and marks them manual. Keeping a dependency
name alone keeps just that one package.

**Why was my trial refused as "essential"?**
Trials of `Essential: yes`, `Priority: required`, or kernel/init/
boot packages (linux-image, systemd, grub, ...) are refused because
purging them on expiry could break the system. `--force` overrides,
at your own risk.

**I use the package every day — will apt-try notice?**
`list` and the expiry warning show usage hints (binary accessed
since install finished, same-named service enabled), but apt-try never
auto-keeps: silence still means purge. `keep` or `extend` it.

**Config files I edited got deleted on expiry.**
Default expiry is `purge`. Use `install --remove-only` for trials
whose configs you want kept, or `keep` the package.

## Uninstall

```bash
sudo apt remove apt-try    # units + shield + logrotate removed;
                           # state/history/config/log KEPT
sudo apt purge apt-try     # also deletes state, history, config, log
```

Removing apt-try removes the NeverAutoRemove shield, so trial
packages (marked `auto`) become eligible for `apt autoremove` until
you reinstall — `apt-try keep` anything you want to keep before
removing, and avoid `autoremove` in between. On reinstall, the
package `postinst` restores the timer units, shield and logrotate
entry when trial state exists, so existing trials resume expiring
automatically (no manual `doctor --fix` needed). From source: `sudo make uninstall` (then delete
`/etc/systemd/system/apt-try.*`, `/etc/apt/apt.conf.d/99apt-try`
and `/var/lib/apt-try` manually if you want them gone).

## Limitations

- Trial granularity is the install diff: if two trials share a
  dependency, the reverse-dependency guard protects it while the
  other trial's package still needs it (kept + marked manual).
- Config files of purged packages are removed (`purge`, not `remove`)
  — that is the point of a clean trial, but keep anything you edited.
- The timer is systemd-only; without systemd, add a daily cron entry:
  `apt-try check --yes`.
- Not yet exercised against real apt on a production host — the test
  suite stubs apt-get/apt-mark/dpkg-query; first real-machine run is
  the remaining validation.

## Roadmap

- DNF/Zypper sister mode (`dnf-try`) sharing the state format
- ~~Signed APT repository~~ — done: https://shuvo-halder.github.io/apt-try/

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Run tests with `make test`
(64 tests, stubbed apt — no root or network needed).

Ground rules: stdlib only, never purge anything outside the recorded
install diff, manual mark always wins, clear errors over guessing.

## Author

Shuvo Halder — https://github.com/shuvo-halder
Sister tool: [willitboot](https://github.com/shuvo-halder/willitboot)
(pre-reboot safety checker).

## License

MIT — see [LICENSE](LICENSE).
