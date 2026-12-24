#!/usr/bin/env python3
"""apt-try - trial apt installs that auto-purge if you don't keep them.

Install a package for a few days; if you never say `apt-try keep`, the
package and everything it pulled in are purged automatically.

Python 3 stdlib only. State: /var/lib/apt-try/state.json
"""
import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

__version__ = "0.1.0"
PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]*(:[a-z0-9-]+)?$")


def default_runner(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True)
    return p.returncode, p.stdout, p.stderr


class AptTryError(Exception):
    pass


class Context:
    def __init__(self, root="/", runner=None, now=None, confirm=None,
                 out=None, err=None):
        self.root = Path(root)
        self.runner = runner or default_runner
        self.now = now if now is not None else int(
            os.environ.get("APT_TRY_NOW", int(time.time())))
        self.confirm = confirm or self._confirm
        self.out = out or sys.stdout
        self.err = err or sys.stderr
        env_state = os.environ.get("APT_TRY_STATE")
        self.state_path = Path(env_state) if env_state else (
            self.root / "var/lib/apt-try/state.json")
        self._lock_fd = None

    def _confirm(self, prompt):
        try:
            return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    def print(self, *a):
        print(*a, file=self.out)

    def warn(self, *a):
        print(*a, file=self.err)

    # --- locking / state -------------------------------------------------
    def lock(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_fd = open(self.state_path.parent / ".lock", "w")
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AptTryError("another apt-try process is running (lock held)")

    def load_state(self):
        if not self.state_path.exists():
            return {"version": 1, "trials": []}
        try:
            data = json.loads(self.state_path.read_text())
            if not isinstance(data, dict) or not isinstance(
                    data.get("trials"), list):
                raise ValueError("bad shape")
            for t in data["trials"]:
                for k in ("id", "requested", "installed", "created",
                          "deadline"):
                    if k not in t:
                        raise ValueError(f"trial missing {k}")
            return data
        except (ValueError, OSError) as e:
            raise AptTryError(
                f"state file {self.state_path} is corrupt ({e}); "
                "fix or remove it manually - refusing to guess")

    def save_state(self, state):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        os.replace(tmp, self.state_path)  # atomic

    # --- apt queries -------------------------------------------------------
    def run(self, cmd, check=True):
        rc, out, err = self.runner(cmd)
        if check and rc != 0:
            raise AptTryError(
                f"{' '.join(cmd)} failed (exit {rc}): {err.strip() or out.strip()}")
        return rc, out, err

    def installed_set(self):
        _, out, _ = self.run(
            ["dpkg-query", "-W", "-f=${db:Status-Status} ${Package}\n"])
        return {ln.split()[1] for ln in out.splitlines()
                if ln.startswith("installed ") and len(ln.split()) == 2}

    def manual_set(self):
        _, out, _ = self.run(["apt-mark", "showmanual"])
        return {ln.strip() for ln in out.splitlines() if ln.strip()}

    # --- autoremove protection ---------------------------------------------
    def sync_never_autoremove(self, state):
        """Trial pkgs are marked auto (so purge cleans deps and a later
        manual mark is detectable); protect them from a stray
        `apt autoremove` before their deadline via NeverAutoRemove."""
        pkgs = sorted({p for t in state["trials"] for p in t["installed"]})
        conf = self.root / "etc/apt/apt.conf.d/99apt-try"
        try:
            if not pkgs:
                if conf.exists():
                    conf.unlink()
                return
            conf.parent.mkdir(parents=True, exist_ok=True)
            lines = ["// Managed by apt-try - trial packages, do not edit.",
                     "APT::NeverAutoRemove {"]
            lines += [f'  "^{re.escape(p)}$";' for p in pkgs]
            lines.append("};")
            conf.write_text("\n".join(lines) + "\n")
        except OSError as e:
            self.warn(f"warning: could not write {conf}: {e}")

    def install_timer(self):
        unit_dir = self.root / "etc/systemd/system"
        try:
            unit_dir.mkdir(parents=True, exist_ok=True)
            (unit_dir / "apt-try.service").write_text(
                "[Unit]\nDescription=apt-try: purge expired trial packages\n"
                "After=network-online.target\n\n[Service]\nType=oneshot\n"
                "ExecStart=/usr/bin/apt-try check --yes\n")
            (unit_dir / "apt-try.timer").write_text(
                "[Unit]\nDescription=Daily apt-try expiry check\n\n[Timer]\n"
                "OnCalendar=daily\nRandomizedDelaySec=1h\nPersistent=true\n\n"
                "[Install]\nWantedBy=timers.target\n")
        except OSError as e:
            self.warn(f"warning: could not install systemd timer: {e}")
            return False
        if str(self.root) == "/" and shutil.which("systemctl"):
            rc, _, err = self.runner(["systemctl", "daemon-reload"])
            rc2, _, err2 = self.runner(
                ["systemctl", "enable", "--now", "apt-try.timer"])
            if rc or rc2:
                self.warn("warning: timer units written but systemctl "
                          f"enable failed: {(err2 or err).strip()}")
                return False
            return True
        self.warn("note: timer units written; enable with: "
                  "systemctl enable --now apt-try.timer "
                  "(or add a daily cron: apt-try check --yes)")
        return False


def validate_pkgs(pkgs):
    bad = [p for p in pkgs if not PKG_RE.match(p)]
    if bad:
        raise AptTryError(f"invalid package name(s): {', '.join(bad)}")
    return list(dict.fromkeys(pkgs))


def cmd_install(ctx, pkgs, days=7, no_timer=False):
    pkgs = validate_pkgs(pkgs)
    if days < 1:
        raise AptTryError("--days must be at least 1")
    state = ctx.load_state()
    before = ctx.installed_set()
    already = [p for p in pkgs if p in before]
    ctx.run(["apt-get", "install", "-y", "--"] + pkgs)
    after = ctx.installed_set()
    new = sorted(after - before)
    if not new:
        ctx.print("Nothing new installed (already present: "
                  + ", ".join(already or pkgs) + ") - no trial recorded.")
        return 0
    # Mark everything the trial pulled in as auto: purge then cleans the
    # whole set, and if the user later marks one manual we can see it and
    # protect it. NeverAutoRemove shields them until the deadline.
    ctx.run(["apt-mark", "auto", "--"] + new)
    trial = {"id": uuid.uuid4().hex[:8], "requested": pkgs,
             "installed": new, "created": ctx.now,
             "deadline": ctx.now + days * 86400, "days": days}
    state["trials"].append(trial)
    ctx.save_state(state)
    ctx.sync_never_autoremove(state)
    if not no_timer:
        ctx.install_timer()
    ctx.print(f"Trial {trial['id']}: {', '.join(pkgs)} "
              f"({len(new)} package(s) installed) - auto-purge in "
              f"{days} day(s) unless you run: apt-try keep {' '.join(pkgs)}")
    if already:
        ctx.print("Note: already installed before trial (not purged): "
                  + ", ".join(already))
    return 0


def cmd_keep(ctx, pkgs):
    pkgs = validate_pkgs(pkgs)
    state = ctx.load_state()
    kept, missing = [], []
    for p in pkgs:
        hit = False
        for t in state["trials"]:
            if p in t["requested"] or p in t["installed"]:
                hit = True
                t["requested"] = [x for x in t["requested"] if x != p]
                t["installed"] = [x for x in t["installed"] if x != p]
        (kept if hit else missing).append(p)
    if kept:
        ctx.run(["apt-mark", "manual", "--"] + kept)
    state["trials"] = [t for t in state["trials"] if t["installed"]]
    ctx.save_state(state)
    ctx.sync_never_autoremove(state)
    if kept:
        ctx.print("Kept (marked manual, removed from trial): "
                  + ", ".join(kept))
    if missing:
        ctx.warn("Not in any trial: " + ", ".join(missing))
    return 0 if kept else 1


def trial_view(ctx, t):
    left = t["deadline"] - ctx.now
    return {"id": t["id"], "requested": t["requested"],
            "installed": t["installed"], "created": t["created"],
            "deadline": t["deadline"],
            "days_left": round(left / 86400, 2),
            "expired": left <= 0}


def cmd_list(ctx, as_json=False):
    state = ctx.load_state()
    views = [trial_view(ctx, t) for t in state["trials"]]
    if as_json:
        ctx.print(json.dumps({"tool": "apt-try", "version": __version__,
                              "trials": views}, indent=2))
    elif not views:
        ctx.print("No active trials.")
    else:
        for v in views:
            when = ("EXPIRED" if v["expired"]
                    else f"{v['days_left']:.1f} day(s) left")
            ctx.print(f"{v['id']}  {', '.join(v['requested'])}  [{when}]  "
                      f"packages: {', '.join(v['installed'])}")
    return 0


def purge_trial(ctx, state, trial, dry_run=False, yes=False):
    """Purge one trial's packages. Returns (purged, protected)."""
    installed = ctx.installed_set()
    manual = ctx.manual_set()
    candidates = [p for p in trial["installed"] if p in installed]
    # Safety: anything the user marked manual since the trial started is
    # theirs now - never purge it. Pre-existing packages were never in
    # trial["installed"] to begin with.
    protected = [p for p in candidates if p in manual]
    purge = [p for p in candidates if p not in manual]
    if dry_run:
        ctx.print(f"[dry-run] trial {trial['id']}: would purge "
                  f"{', '.join(purge) or '(nothing)'}"
                  + (f"; protected (manual): {', '.join(protected)}"
                     if protected else ""))
        return purge, protected
    if purge and not yes and not ctx.confirm(
            f"Purge trial {trial['id']} packages: {', '.join(purge)}?"):
        ctx.print("Skipped.")
        return None, protected
    if purge:
        ctx.run(["apt-get", "purge", "-y", "--"] + purge)
        ctx.run(["apt-get", "autoremove", "--purge", "-y"])
    if protected:
        ctx.print("Protected (marked manual since trial, kept): "
                  + ", ".join(protected))
    ctx.print(f"Purged trial {trial['id']}: {', '.join(purge) or '(nothing)'}")
    return purge, protected


def cmd_check(ctx, dry_run=False, yes=False):
    state = ctx.load_state()
    expired = [t for t in state["trials"] if t["deadline"] <= ctx.now]
    if not expired:
        ctx.print("No expired trials.")
        return 0
    remaining = []
    for t in state["trials"]:
        if t not in expired:
            remaining.append(t)
            continue
        purged, _ = purge_trial(ctx, state, t, dry_run=dry_run, yes=yes)
        if purged is None:  # user declined
            remaining.append(t)
    if not dry_run:
        state["trials"] = remaining
        ctx.save_state(state)
        ctx.sync_never_autoremove(state)
    return 0


def cmd_remove(ctx, pkg, yes=False):
    pkg = validate_pkgs([pkg])[0]
    state = ctx.load_state()
    hits = [t for t in state["trials"]
            if pkg in t["requested"] or pkg in t["installed"]]
    if not hits:
        raise AptTryError(f"{pkg} is not in any trial")
    for t in hits:
        purged, _ = purge_trial(ctx, state, t, yes=yes)
        if purged is not None:
            state["trials"].remove(t)
    ctx.save_state(state)
    ctx.sync_never_autoremove(state)
    return 0


def main(argv=None, ctx=None):
    ap = argparse.ArgumentParser(
        prog="apt-try",
        description="Trial apt installs that auto-purge if you don't keep them.")
    ap.add_argument("--version", action="version",
                    version=f"apt-try {__version__}")
    ap.add_argument("--root", default="/", metavar="PATH",
                    help="operate on a mounted rootfs / fixture instead of /")
    ap.add_argument("--json", action="store_true", help="JSON output (list/status)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("install", help="install packages as a trial")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--no-timer", action="store_true")
    p.add_argument("pkgs", nargs="+")
    p = sub.add_parser("keep", help="keep trial packages permanently")
    p.add_argument("pkgs", nargs="+")
    sub.add_parser("list", help="list active trials")
    sub.add_parser("status", help="same as list")
    p = sub.add_parser("check", help="purge expired trials (timer runs this)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", action="store_true")
    p = sub.add_parser("remove", help="purge a trial now")
    p.add_argument("--yes", action="store_true")
    p.add_argument("pkg")
    args = ap.parse_args(argv)

    ctx = ctx or Context(root=args.root)
    mutating = args.cmd in ("install", "keep", "check", "remove")
    if (mutating and str(ctx.root) == "/" and os.geteuid() != 0
            and not os.environ.get("APT_TRY_STATE")):
        if shutil.which("sudo") and not os.environ.get("APT_TRY_NO_SUDO"):
            os.execvp("sudo", ["sudo", sys.argv[0]] + sys.argv[1:])
        print("apt-try: root required (run with sudo)", file=sys.stderr)
        return 2
    try:
        if mutating:
            ctx.lock()
        if args.cmd == "install":
            return cmd_install(ctx, args.pkgs, days=args.days,
                               no_timer=args.no_timer)
        if args.cmd == "keep":
            return cmd_keep(ctx, args.pkgs)
        if args.cmd in ("list", "status"):
            return cmd_list(ctx, as_json=args.json)
        if args.cmd == "check":
            return cmd_check(ctx, dry_run=args.dry_run, yes=args.yes)
        if args.cmd == "remove":
            return cmd_remove(ctx, args.pkg, yes=args.yes)
    except AptTryError as e:
        print(f"apt-try: error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
