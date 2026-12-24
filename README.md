# apt-try

**Trial apt installs that auto-purge if you don't keep them.**

You install a package "just to try it". Three months later it's still
there, with all its dependencies, and you no longer remember why.
apt-try gives every trial an expiry date.

```bash
sudo apt-try install htop            # trial: 7 days
sudo apt-try install --days 3 nginx  # trial: 3 days
apt-try list                         # what's on trial, days left
sudo apt-try keep htop               # keep it permanently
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
4. On expiry, apt-try purges the recorded set and runs
   `apt-get autoremove --purge`.

## Safety rules

- **Pre-existing packages are never purged** — only the install diff
  is recorded. Installing something already present records no trial.
- **Manual mark wins**: if you `apt-mark manual <pkg>` (or
  `apt-try keep`) after the trial started, that package is protected
  at purge time and reported, never removed.
- Interactive `check`/`remove` ask before purging; the timer uses
  `--yes`. `check --dry-run` shows the purge set without touching
  anything.
- State writes are atomic; a corrupt state file stops apt-try with a
  clear error instead of guessing. A lock file prevents concurrent runs.
- Package names are validated; apt is always invoked without a shell.

## Install

From the .deb (GitHub Releases):

```bash
sudo apt install ./apt-try_0.1.0_all.deb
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

  install [--days N] [--no-timer] <pkg...>   trial install (default 7 days)
  keep <pkg...>                              keep permanently (mark manual)
  list | status                              active trials + days left
  check [--dry-run] [--yes]                  purge expired trials
  remove [--yes] <pkg>                       purge a trial now
```

Mutating commands need root; apt-try re-execs itself with `sudo` if
needed. `--root PATH` operates on a mounted rootfs/fixture (state and
timer units go under that root) — used by the tests and rescue work.
`APT_TRY_STATE` overrides the state file path.

`apt-try --json list` prints machine-readable trials.

## Limitations

- Trial granularity is the install diff: if two trials pull in the
  same dependency, purging the first may remove it while the second
  trial still lists it (apt will keep it if the second package needs
  it — the purge set is explicit, and apt resolves the rest).
- Config files of purged packages are removed (`purge`, not `remove`)
  — that is the point of a clean trial, but keep anything you edited.
- The timer is systemd-only; without systemd, add a daily cron entry:
  `apt-try check --yes`.
- Not yet exercised against real apt on a production host — the test
  suite stubs apt-get/apt-mark/dpkg-query; first real-machine run is
  the remaining validation.

## Roadmap

- `apt-try extend <pkg> --days N`
- Notification before expiry (email/webhook, like willitboot)
- DNF/Zypper sister mode (`dnf-try`) sharing the state format
- Signed APT repository (same GitHub Pages setup as willitboot)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Run tests with `make test`
(15 tests, stubbed apt — no root or network needed).

Ground rules: stdlib only, never purge anything outside the recorded
install diff, manual mark always wins, clear errors over guessing.

## Author

Shuvo Halder — https://github.com/shuvo-halder
Sister tool: [willitboot](https://github.com/shuvo-halder/willitboot)
(pre-reboot safety checker).

## License

MIT — see [LICENSE](LICENSE).
