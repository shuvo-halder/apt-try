# Contributing to apt-try

Thanks for helping! apt-try is a single-file Python 3 (stdlib only)
tool. No dependencies, no build step.

## Setup & tests

```bash
git clone https://github.com/shuvo-halder/apt-try
cd apt-try
make test        # stubbed apt-get/apt-mark/dpkg-query, no root needed
make deb         # build dist/apt-try_0.3.0_all.deb
```

## Ground rules

- **Stdlib only.** No pip dependencies, ever.
- **Never purge outside the recorded install diff.** Pre-existing
  packages and anything marked manual since the trial started are
  untouchable.
- **Clear errors over guessing.** Corrupt state, lock contention, apt
  failures: stop and say why.
- **No shell.** apt/dpkg are invoked as argv lists; package names are
  validated.
- Every behavior change needs a test (healthy + broken + edge).

## Code layout

`apt-try.py` — `Context` (root/state/runner/clock injection for
tests), state load/save (atomic), apt queries, `cmd_*` functions,
argparse CLI. Tests stub the runner, so they never touch real apt.

## Testing notes

- The stub runner in `tests/test_apt_try.py` fakes
  apt-get/apt-mark/dpkg-query/apt-cache/systemctl; add stub behavior
  there rather than shelling out.
- Safety changes (purge set, guards, keep semantics) need a test
  proving nothing outside the trial set is removed.
- Packaging changes: build the .deb and inspect it
  (`dpkg-deb -I/-c dist/*.deb`, maintainer scripts with
  `dpkg-deb --ctrl-tarfile`). Completions must pass `bash -n` /
  `zsh -n`.
- README, man page and `debian/changelog` move with behavior changes;
  version lives in `apt-try.py`, `Makefile`, `packaging/build-deb.sh`,
  the man page header and the changelog.

## Pull requests

- One change per PR, clear commit message (`feat:`/`fix:`/`docs:`).
- `make test` green, README/man updated if behavior changed.
- Describe how you tested on a real machine if you did.
