# Changelog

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
