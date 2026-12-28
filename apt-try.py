#!/usr/bin/env python3
"""apt-try - trial apt installs that auto-purge if you don't keep them.

Install a package for a few days; if you never say `apt-try keep`, the
package and everything it pulled in are purged automatically.

Python 3 stdlib only. State: /var/lib/apt-try/state.json
"""
import argparse
import calendar
import configparser
import datetime
import fcntl
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

__version__ = "0.4.1"
HISTORY_CAP = 500
PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]*(:[a-z0-9-]+)?$")
NOTIFY_KEYS = {"email", "smtp_host", "smtp_port", "smtp_from",
               "webhook_url", "telegram_bot_token", "telegram_chat_id"}
# Names whose removal can break boot/login even when metadata is bland.
CRITICAL_NAME_RE = re.compile(
    r"^(linux-image|linux-headers|systemd|init|init-system-helpers|"
    r"sysvinit|grub|shim|dpkg|apt|libc6|bash|coreutils)(-|$)")



def default_runner(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True)
    return p.returncode, p.stdout, p.stderr


class AptTryError(Exception):
    pass


class Context:
    def __init__(self, root="/", runner=None, now=None, confirm=None,
                 out=None, err=None, senders=None, config_path=None):
        self.root = Path(root)
        self.runner = runner or default_runner
        self._fixed_now = now is not None or "APT_TRY_NOW" in os.environ
        self.now = now if now is not None else int(
            os.environ.get("APT_TRY_NOW", int(time.time())))
        self.confirm = confirm or self._confirm
        self.out = out or sys.stdout
        self.err = err or sys.stderr
        env_state = os.environ.get("APT_TRY_STATE")
        self.state_path = Path(env_state) if env_state else (
            self.root / "var/lib/apt-try/state.json")
        env_config = os.environ.get("APT_TRY_CONFIG")
        self.config_path = Path(config_path or env_config) if (
            config_path or env_config) else self.root / "etc/apt-try.conf"
        self.log_path = self.root / "var/log/apt-try.log"
        env_history = os.environ.get("APT_TRY_HISTORY")
        self.history_path = Path(env_history) if env_history else (
            self.state_path.parent / "history.jsonl")
        self.senders = senders or {}
        self._config = None
        self._native_arch = None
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

    def current_time(self):
        """Wall-clock now, unless tests pinned it with now/APT_TRY_NOW."""
        return self.now if self._fixed_now else int(time.time())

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
                if not isinstance(t, dict):
                    raise ValueError("trial is not an object")
                for k in ("id", "requested", "installed", "created",
                          "deadline"):
                    if k not in t:
                        raise ValueError(f"trial missing {k}")
                if not isinstance(t["id"], str):
                    raise ValueError("trial id is not a string")
                for k in ("requested", "installed"):
                    if (not isinstance(t[k], list) or not all(
                            isinstance(x, str) for x in t[k])):
                        raise ValueError(f"trial {k} is not a list of strings")
                for k in ("created", "deadline"):
                    if (not isinstance(t[k], (int, float))
                            or isinstance(t[k], bool)):
                        raise ValueError(f"trial {k} is not a number")
                if ("installed_at" in t and (
                        not isinstance(t["installed_at"], (int, float))
                        or isinstance(t["installed_at"], bool))):
                    raise ValueError("trial installed_at is not a number")
                if "days" in t and not isinstance(t["days"], int):
                    raise ValueError("trial days is not an integer")
                if ("notified_expiring" in t and not isinstance(
                        t["notified_expiring"], bool)):
                    raise ValueError("trial notified_expiring is not a bool")
                if ("remove_only" in t and not isinstance(
                        t["remove_only"], bool)):
                    raise ValueError("trial remove_only is not a bool")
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

    # --- history -----------------------------------------------------------
    def record_history(self, event, **fields):
        """Append one JSON event to history.jsonl, capped at
        HISTORY_CAP lines (oldest dropped). Never breaks the tool."""
        entry = {"ts": self.now, "event": event}
        entry.update(fields)
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.history_path, "a") as fh:
                fh.write(json.dumps(entry) + "\n")
            lines = self.history_path.read_text().splitlines()
            if len(lines) > HISTORY_CAP:
                tmp = self.history_path.with_suffix(".jsonl.tmp")
                tmp.write_text("\n".join(lines[-HISTORY_CAP:]) + "\n")
                os.replace(tmp, self.history_path)
        except OSError as e:
            self.warn(f"warning: could not write history "
                      f"{self.history_path}: {e}")

    def load_history(self):
        if not self.history_path.exists():
            return []
        events = []
        for ln in self.history_path.read_text().splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                data = json.loads(ln)
            except ValueError:
                continue  # skip corrupt lines, history is advisory
            if isinstance(data, dict) and "event" in data:
                events.append(data)
        return events

    # --- apt queries -------------------------------------------------------
    def run(self, cmd, check=True):
        rc, out, err = self.runner(cmd)
        if check and rc != 0:
            raise AptTryError(
                f"{' '.join(cmd)} failed (exit {rc}): {err.strip() or out.strip()}")
        return rc, out, err

    def native_arch(self):
        """dpkg native architecture (e.g. 'amd64'), cached; None if
        unknown. Package identity is the dpkg 'binary:Package' form:
        bare name for the native architecture, 'name:arch' for
        foreign architectures (matching apt-mark showmanual)."""
        if self._native_arch is None:
            rc, out, _ = self.run(["dpkg", "--print-architecture"],
                                  check=False)
            arch = out.strip().splitlines()[0].strip() if out.strip() else ""
            self._native_arch = arch if rc == 0 and arch else ""
        return self._native_arch or None

    def normalize_pkg(self, name):
        """'foo:<native-arch>' -> 'foo'; foreign 'foo:i386' kept."""
        return normalize_pkg(name, self.native_arch())

    def installed_set(self):
        _, out, _ = self.run(
            ["dpkg-query", "-W",
             "-f=${db:Status-Status} ${binary:Package}\n"])
        return {ln.split()[1] for ln in out.splitlines()
                if ln.startswith("installed ") and len(ln.split()) == 2}

    def manual_set(self):
        _, out, _ = self.run(["apt-mark", "showmanual"])
        return {self.normalize_pkg(ln.strip())
                for ln in out.splitlines() if ln.strip()}

    def config_files_set(self):
        """Packages removed but with config files left (dpkg 'rc')."""
        _, out, _ = self.run(
            ["dpkg-query", "-W",
             "-f=${db:Status-Status} ${binary:Package}\n"])
        return {ln.split()[1] for ln in out.splitlines()
                if ln.startswith("config-files ")
                and len(ln.split()) == 2}

    def installed_sizes(self):
        """{pkg: Installed-Size in KB} for installed packages."""
        rc, out, _ = self.run(
            ["dpkg-query", "-W",
             "-f=${binary:Package} ${Installed-Size}\n"],
            check=False)
        sizes = {}
        if rc != 0:
            return sizes
        for ln in out.splitlines():
            parts = ln.split()
            if len(parts) == 2 and parts[1].isdigit():
                sizes[parts[0]] = int(parts[1])
        return sizes

    def usage_hints(self, trial):
        """Heuristic 'looks used' signals for a trial. Advisory only:
        apt-try never auto-keeps based on these."""
        hints = []
        # Compare against when installation finished, not when apt-try
        # started: dpkg may set atime while unpacking, which would
        # make every fresh trial look used. Legacy state has no
        # installed_at, so fall back to created.
        baseline = trial.get("installed_at", trial["created"])
        for pkg in trial["requested"]:
            base = pkg.split(":")[0]
            for sub in ("usr/bin", "usr/sbin", "bin", "sbin"):
                binary = self.root / sub / base
                try:
                    if binary.is_file() and \
                            binary.stat().st_atime > baseline:
                        hints.append(
                            f"{base}: /{sub}/{base} accessed since "
                            "install finished")
                        break
                except OSError:
                    pass
            rc, out, _ = self.run(
                ["systemctl", "is-enabled", f"{base}.service"],
                check=False)
            if rc == 0 and out.strip() in ("enabled", "enabled-runtime"):
                hints.append(f"{base}: {base}.service is enabled")
        return hints

    def ensure_dpkg_clean(self):
        rc, out, err = self.run(["dpkg", "--audit"], check=False)
        detail = (out + err).strip()
        if rc != 0 or detail:
            raise AptTryError(
                "dpkg is in an inconsistent state (dpkg --audit): "
                + (detail.splitlines()[0] if detail else f"exit {rc}")
                + " - run 'sudo dpkg --configure -a' first; refusing "
                "to mutate packages")

    # --- config / notify / log -------------------------------------------
    def load_config(self):
        if self._config is not None:
            return self._config
        cfg = {"default_days": 7, "notify": {}}
        if self.config_path.exists():
            # interpolation=None: values may contain '%' (e.g. %20 in
            # a webhook URL); configparser interpolation would raise
            # InterpolationSyntaxError when the value is read.
            parser = configparser.ConfigParser(interpolation=None)
            try:
                parser.read(self.config_path)
                self._parse_config(parser, cfg)
            except (configparser.Error, OSError, ValueError) as e:
                # A config problem must never interrupt check/install.
                self.warn(f"warning: ignoring bad config "
                          f"{self.config_path}: {e}")
                cfg = {"default_days": 7, "notify": {}}
        self._config = cfg
        return cfg

    def _parse_config(self, parser, cfg):
        if parser.has_section("apt-try"):
            raw = parser.get("apt-try", "default_days", fallback=None)
            if raw is not None:
                try:
                    days = int(raw)
                    if days < 1:
                        raise ValueError
                    cfg["default_days"] = days
                except ValueError:
                    self.warn(f"warning: [apt-try] default_days="
                              f"{raw!r} invalid; using 7")
        if parser.has_section("notify"):
            # Secrets (telegram token) live ONLY here, never on CLI.
            for key, value in parser.items("notify"):
                if key not in NOTIFY_KEYS:
                    self.warn(f"warning: unknown [notify] key {key!r} "
                              f"in {self.config_path}")
                    continue
                cfg["notify"][key] = value.strip()
            port = cfg["notify"].get("smtp_port")
            if port is not None:
                try:
                    int(port)
                except ValueError:
                    self.warn(f"warning: [notify] smtp_port={port!r} "
                              "is not a number; using 25")
                    cfg["notify"].pop("smtp_port", None)
        self._config = cfg
        return cfg

    def log(self, message):
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.fromtimestamp(
                self.now, datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")
            with open(self.log_path, "a") as fh:
                fh.write(f"{stamp} {message}\n")
        except OSError:
            pass  # logging must never break the tool

    def notify(self, subject, text, payload=None):
        """Send to configured channels; failures warn, never raise."""
        try:
            cfg = self.load_config()["notify"]
        except Exception as e:  # config trouble must not break check
            self.warn(f"warning: notify skipped (config error): {e}")
            self.log(f"notify skipped (config error): {e}")
            return []
        if not cfg:
            return []
        payload = dict(payload or {})
        payload.update({"tool": "apt-try", "version": __version__,
                        "hostname": platform.node(),
                        "subject": subject, "text": text})
        results = []

        def attempt(channel, fn):
            try:
                if channel in self.senders:
                    self.senders[channel](payload)
                else:
                    fn()
                results.append({"channel": channel, "ok": True})
            except Exception as e:  # network/SMTP must not crash tool
                detail = str(e)
                token = cfg.get("telegram_bot_token")
                if token:
                    detail = detail.replace(token, "***")
                self.warn(f"warning: notify via {channel} failed: {detail}")
                self.log(f"notify {channel} failed: {detail}")
                results.append({"channel": channel, "ok": False,
                                "detail": detail})

        if cfg.get("email"):
            def send_email():
                import smtplib
                from email.message import EmailMessage
                msg = EmailMessage()
                msg["From"] = cfg.get("smtp_from") or "apt-try@localhost"
                msg["To"] = cfg["email"]
                msg["Subject"] = f"[apt-try] {subject}"
                msg.set_content(text)
                with smtplib.SMTP(cfg.get("smtp_host") or "localhost",
                                  int(cfg.get("smtp_port") or 25),
                                  timeout=10) as smtp:
                    smtp.send_message(msg)
            attempt("email", send_email)
        if cfg.get("webhook_url"):
            attempt("webhook", lambda: _post_json(cfg["webhook_url"],
                                                  payload))
        if cfg.get("telegram_bot_token") and cfg.get("telegram_chat_id"):
            attempt("telegram", lambda: _post_json(
                "https://api.telegram.org/bot"
                f"{cfg['telegram_bot_token']}/sendMessage",
                {"chat_id": cfg["telegram_chat_id"], "text": text}))
        return results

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
                "After=network-online.target\n"
                "OnFailure=apt-try-failure.service\n\n[Service]\n"
                "Type=oneshot\n"
                "ExecStart=/usr/bin/apt-try check --yes\n"
                "StandardOutput=append:/var/log/apt-try.log\n"
                "StandardError=append:/var/log/apt-try.log\n")
            (unit_dir / "apt-try-failure.service").write_text(
                "[Unit]\nDescription=apt-try: record check failure\n\n"
                "[Service]\nType=oneshot\n"
                "ExecStart=/bin/sh -c \"echo apt-try check FAILED "
                "$(date -u +%%FT%%TZ) >> /var/log/apt-try.log\"\n")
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


def _post_json(url, payload, timeout=10):
    import urllib.request
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


def normalize_pkg(name, native_arch=None):
    """Canonical package identity: bare for native/'all', else
    'name:arch'. Legacy state files hold bare names; same_pkg() and
    resolve_names() match those against qualified installed names."""
    if ":" in name:
        base, arch = name.rsplit(":", 1)
        if arch in ("all", native_arch):
            return base
    return name


def same_pkg(a, b):
    """True if a and b name the same package, tolerating a legacy
    bare name on either side ('foo' matches 'foo:i386'). Two
    differently-qualified names never match."""
    if a == b:
        return True
    if ":" not in a:
        return a == b.split(":")[0]
    if ":" not in b:
        return b == a.split(":")[0]
    return False


def resolve_names(names, universe):
    """Map recorded names onto actual installed names: exact hits
    kept; a legacy bare name resolves to every matching qualified
    name in the universe."""
    resolved = []
    for name in names:
        if name in universe:
            resolved.append(name)
        elif ":" not in name:
            resolved.extend(sorted(
                u for u in universe if u.split(":")[0] == name))
    return list(dict.fromkeys(resolved))


def parse_rdepends(out, native_arch=None):
    """Parse `apt-cache rdepends --installed <pkg>` output -> set of
    installed reverse-dependency names."""
    names = set()
    in_section = False
    for ln in out.splitlines():
        if ln.startswith("Reverse Depends:"):
            in_section = True
            continue
        if not in_section:
            continue
        name = ln.strip().lstrip("|").strip()
        if not name:
            continue
        name = normalize_pkg(name.split()[0], native_arch)
        if PKG_RE.match(name):
            names.add(name)
    return names


def parse_simulate(out, verb, native_arch=None):
    """Parse apt-get --simulate lines: 'Inst pkg ...' / 'Remv pkg ...'.

    verb may be a tuple: apt prints 'Remv' for remove but 'Purg' for
    purge, so the purge guard must accept both."""
    verbs = (verb,) if isinstance(verb, str) else tuple(verb)
    names = []
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) >= 2 and parts[0] in verbs and PKG_RE.match(parts[1]):
            names.append(normalize_pkg(parts[1], native_arch))
    return names


def parse_apt_cache_show(out, native_arch=None):
    """Parse apt-cache show stanzas -> {pkg: {Essential, Priority,
    Installed-Size}}. Keys are canonical: bare for native/'all',
    'name:arch' for foreign architectures (stanza Package: is bare,
    the architecture is in its Architecture: field)."""
    meta, current, arch = {}, None, None
    for ln in out.splitlines():
        if ln.startswith("Package: "):
            current = ln.split(None, 1)[1].strip()
            arch = None
            meta.setdefault(current, {})
        elif current and ": " in ln and not ln.startswith(" "):
            key, value = ln.split(": ", 1)
            if key == "Architecture":
                arch = value.strip()
            elif key in ("Essential", "Priority", "Installed-Size"):
                meta[current][key] = value.strip()
        elif not ln.strip() and current:
            if arch and arch not in ("all", native_arch):
                meta[f"{current}:{arch}"] = meta[current]
            current, arch = None, None
    if current and arch and arch not in ("all", native_arch):
        meta[f"{current}:{arch}"] = meta[current]
    return meta


def essential_reason(name, meta):
    m = meta.get(name) or meta.get(name.split(":")[0], {})
    if m.get("Essential", "").lower() == "yes":
        return "Essential: yes"
    if m.get("Priority") == "required":
        return "Priority: required"
    if m.get("Priority") == "important" and CRITICAL_NAME_RE.match(name):
        return "Priority: important system package"
    if CRITICAL_NAME_RE.match(name.split(":")[0]) and name.split("-")[0] in (
            "linux", "systemd", "init", "grub", "shim"):
        return "kernel/init/boot package"
    return None


def format_size(kb):
    if kb < 1024:
        return f"{kb} KB"
    if kb < 1024 * 1024:
        return f"{kb / 1024:.1f} MB"
    return f"{kb / (1024 * 1024):.2f} GB"


def validate_pkgs(pkgs):
    bad = [p for p in pkgs if not PKG_RE.match(p)]
    if bad:
        raise AptTryError(f"invalid package name(s): {', '.join(bad)}")
    return list(dict.fromkeys(pkgs))


def cmd_install(ctx, pkgs, days=None, no_timer=False, force=False,
                rollback_on_fail=False, dry_run=False, remove_only=False,
                allow_removals=False):
    pkgs = [ctx.normalize_pkg(p) for p in validate_pkgs(pkgs)]
    if days is None:
        days = ctx.load_config()["default_days"]
    if days < 1:
        raise AptTryError("--days must be at least 1")
    ctx.ensure_dpkg_clean()
    state = ctx.load_state()
    before = ctx.installed_set()
    already = [p for p in pkgs
               if p in before
               or (":" not in p and resolve_names([p], before))]
    # Pre-flight simulate (always): essential guard + removal guard.
    # apt-get install can REMOVE installed packages that conflict with
    # the new one (e.g. exim4 vs postfix); a trial must never do that
    # silently, and expiry does not bring the removed package back.
    rc, sim, sim_err = ctx.run(["apt-get", "install", "-y",
                                "--simulate", "--"] + pkgs,
                               check=False)
    if rc != 0:
        # e.g. "Unable to locate package": never report success (or
        # run the essential guard) on a failed simulate.
        raise AptTryError(
            f"apt-get install --simulate failed (exit {rc}): "
            f"{(sim_err or sim).strip()}")
    inst = set(parse_simulate(sim, "Inst", ctx.native_arch()))
    planned = sorted(inst | set(pkgs))
    removals = sorted(set(parse_simulate(sim, ("Remv", "Purg"),
                                         ctx.native_arch())) - inst)
    if not force:
        _, show, _ = ctx.run(["apt-cache", "show", "--"] + planned,
                             check=False)
        meta = parse_apt_cache_show(show, ctx.native_arch())
        bad = [(p, essential_reason(p, meta)) for p in planned]
        bad = [(p, r) for p, r in bad if r]
        if bad:
            raise AptTryError(
                "refusing trial of essential/system package(s): "
                + ", ".join(f"{p} ({r})" for p, r in bad)
                + " - purging these could break the system; "
                "use --force if you really mean it")
    if removals and not allow_removals and not dry_run:
        raise AptTryError(
            "refusing trial: installing " + ", ".join(pkgs)
            + " would REMOVE existing package(s): "
            + ", ".join(removals)
            + " - expiry would not bring them back; "
            "use --allow-removals if you really mean it")
    if dry_run:
        would = [p for p in (planned or pkgs) if p not in before]
        if not would:
            ctx.print("[dry-run] Nothing new would be installed "
                      "(already present: "
                      + ", ".join(already or pkgs) + ").")
            if removals:
                ctx.print("[dry-run] WARNING: would REMOVE existing "
                          "package(s): " + ", ".join(removals)
                          + " (refused without --allow-removals)")
            return 0
        _, show, _ = ctx.run(["apt-cache", "show", "--"] + would,
                             check=False)
        meta = parse_apt_cache_show(show, ctx.native_arch())
        total_kb = 0
        for p in would:
            try:
                total_kb += int((meta.get(p)
                                 or meta.get(p.split(":")[0], {}))
                                .get("Installed-Size", 0))
            except ValueError:
                pass
        ctx.print(f"[dry-run] Would install {len(would)} package(s) "
                  f"as a {days}-day trial "
                  f"({format_size(total_kb)} installed size): "
                  + ", ".join(would))
        if already:
            ctx.print("[dry-run] Already installed (not in trial): "
                      + ", ".join(already))
        if removals:
            ctx.print("[dry-run] WARNING: would REMOVE existing "
                      "package(s): " + ", ".join(removals)
                      + " (refused without --allow-removals; "
                      "expiry would not bring them back)")
        ctx.print("[dry-run] Nothing installed, no trial recorded.")
        return 0
    if removals and allow_removals:
        ctx.warn("warning: --allow-removals: installing "
                 + ", ".join(pkgs) + " will REMOVE existing "
                 "package(s): " + ", ".join(removals)
                 + " (expiry will not bring them back)")
    install_cmd = ["apt-get", "install", "-y"]
    if not allow_removals:
        # Second safeguard behind the simulate check: apt itself
        # refuses if the install would remove anything.
        install_cmd.append("--no-remove")
    rc, out, err = ctx.run(install_cmd + ["--"] + pkgs, check=False)
    after = ctx.installed_set()
    new = sorted(after - before)
    failed = rc != 0
    if failed and new and rollback_on_fail:
        ctx.warn(f"warning: apt-get install failed (exit {rc}): "
                 f"{(err or out).strip()}")
        # Only the recorded diff is purged: a system-wide autoremove
        # would also delete pre-existing autoremovable packages.
        ctx.run(["apt-get", "purge", "-y", "--"] + new, check=False)
        ctx.print("Rolled back partial install: " + ", ".join(new))
        ctx.log(f"install failed, rolled back: {', '.join(new)}")
        return 1
    if not new:
        if failed:
            raise AptTryError(
                f"apt-get install failed (exit {rc}): "
                f"{(err or out).strip()}")
        ctx.print("Nothing new installed (already present: "
                  + ", ".join(already or pkgs) + ") - no trial recorded.")
        return 0
    # Mark everything the trial pulled in as auto: purge then cleans the
    # whole set, and if the user later marks one manual we can see it and
    # protect it. NeverAutoRemove shields them until the deadline.
    ctx.run(["apt-mark", "auto", "--"] + new, check=False)
    trial = {"id": uuid.uuid4().hex[:8], "requested": pkgs,
             "installed": new, "created": ctx.now,
             "installed_at": ctx.current_time(),
             "deadline": ctx.now + days * 86400, "days": days,
             "notified_expiring": False, "remove_only": remove_only}
    if failed:
        trial["partial"] = True
    if removals and allow_removals:
        trial["allowed_removals"] = removals
    state["trials"].append(trial)
    ctx.save_state(state)
    ctx.record_history("install", trial=trial["id"], requested=pkgs,
                       installed=new, days=days,
                       deadline=trial["deadline"],
                       remove_only=remove_only, partial=failed,
                       allowed_removals=removals
                       if allow_removals else [])
    ctx.sync_never_autoremove(state)
    if not no_timer:
        ctx.install_timer()
    if failed:
        ctx.warn(f"warning: apt-get install FAILED (exit {rc}): "
                 f"{(err or out).strip()}")
        ctx.warn("Partial install recorded as a trial so it will be "
                 "cleaned up: " + ", ".join(new)
                 + " (use --rollback-on-fail to purge immediately)")
        ctx.log(f"install partial failure, trial {trial['id']}: "
                f"{', '.join(new)}")
    ctx.print(f"Trial {trial['id']}: {', '.join(pkgs)} "
              f"({len(new)} package(s) installed) - auto-purge in "
              f"{days} day(s) unless you run: apt-try keep {' '.join(pkgs)}")
    if already:
        ctx.print("Note: already installed before trial (not purged): "
                  + ", ".join(already))
    return 1 if failed else 0


def cmd_keep(ctx, pkgs):
    """Keep requested packages AND their trial deps.

    Keeping a requested name keeps the whole trial set: dependency
    attribution inside one install diff is ambiguous, and purging a
    dep of a kept package could remove the kept package too. This
    also resolves virtual names - the provider is in the trial set.
    Keeping a dependency name alone keeps just that package.
    """
    pkgs = [ctx.normalize_pkg(p) for p in validate_pkgs(pkgs)]
    state = ctx.load_state()
    kept, missing = [], []
    for p in pkgs:
        hit = False
        for t in list(state["trials"]):
            if any(same_pkg(p, r) for r in t["requested"]):
                hit = True
                kept.extend(x for x in t["installed"] if x not in kept)
                state["trials"].remove(t)
            elif any(same_pkg(p, x) for x in t["installed"]):
                hit = True
                for x in [x for x in t["installed"] if same_pkg(p, x)]:
                    if x not in kept:
                        kept.append(x)
                t["installed"] = [x for x in t["installed"]
                                  if not same_pkg(p, x)]
        if not hit:
            missing.append(p)
    kept = [p for p in dict.fromkeys(kept)]
    if kept:
        ctx.run(["apt-mark", "manual", "--"] + kept)
    state["trials"] = [t for t in state["trials"] if t["installed"]]
    ctx.save_state(state)
    ctx.sync_never_autoremove(state)
    if kept:
        ctx.record_history("keep", requested=pkgs, kept=kept)
        ctx.print("Kept (marked manual, removed from trial): "
                  + ", ".join(kept))
    if missing:
        ctx.warn("Not in any trial: " + ", ".join(missing))
    return 0 if kept else 1


def cmd_extend(ctx, pkg, days=None, until=None):
    pkg = ctx.normalize_pkg(validate_pkgs([pkg])[0])
    if (days is None) == (until is None):
        raise AptTryError("extend needs exactly one of --days N or "
                          "--until YYYY-MM-DD")
    state = ctx.load_state()
    hits = [t for t in state["trials"]
            if any(same_pkg(pkg, x)
                   for x in t["requested"] + t["installed"])]
    if not hits:
        raise AptTryError(f"{pkg} is not in any trial")
    if until is not None:
        try:
            d = datetime.date.fromisoformat(until)
        except ValueError:
            raise AptTryError(f"invalid --until date: {until!r} "
                              "(want YYYY-MM-DD)")
        # End of that day, UTC - deterministic across timezones.
        deadline = calendar.timegm(d.timetuple()) + 86399
        if deadline <= ctx.now:
            raise AptTryError("--until must be in the future")
    else:
        if days < 1:
            raise AptTryError("--days must be at least 1")
        deadline = None
    for t in hits:
        t["deadline"] = deadline if deadline is not None else (
            max(t["deadline"], ctx.now) + days * 86400)
        if t["deadline"] > ctx.now + 86400:
            t["notified_expiring"] = False
        when = datetime.datetime.fromtimestamp(
            t["deadline"], datetime.timezone.utc).strftime(
                "%Y-%m-%d %H:%M UTC")
        ctx.print(f"Extended trial {t['id']} ({', '.join(t['requested'])}) "
                  f"to {when}")
        ctx.record_history("extend", trial=t["id"],
                           requested=t["requested"],
                           deadline=t["deadline"])
    ctx.save_state(state)
    return 0


def trial_view(ctx, t, sizes=None):
    left = t["deadline"] - ctx.now
    sizes = sizes or {}
    size_kb = sum(sizes.get(p, 0) if p in sizes else
                  sum(v for k, v in sizes.items() if same_pkg(p, k))
                  for p in t["installed"])
    hints = ctx.usage_hints(t)
    return {"id": t["id"], "requested": t["requested"],
            "installed": t["installed"], "created": t["created"],
            "deadline": t["deadline"],
            "days_left": round(left / 86400, 2),
            "expired": left <= 0,
            "remove_only": bool(t.get("remove_only")),
            "size_kb": size_kb, "size": format_size(size_kb),
            "usage_hints": hints, "looks_used": bool(hints)}


def cmd_list(ctx, as_json=False):
    state = ctx.load_state()
    sizes = ctx.installed_sizes() if state["trials"] else {}
    views = [trial_view(ctx, t, sizes) for t in state["trials"]]
    if as_json:
        ctx.print(json.dumps({"tool": "apt-try", "version": __version__,
                              "trials": views}, indent=2))
    elif not views:
        ctx.print("No active trials.")
    else:
        for v in views:
            when = ("EXPIRED" if v["expired"]
                    else f"{v['days_left']:.1f} day(s) left")
            mode = "remove-only" if v["remove_only"] else "purge"
            ctx.print(f"{v['id']}  {', '.join(v['requested'])}  [{when}]  "
                      f"{v['size']}  on expiry: {mode}  "
                      f"packages: {', '.join(v['installed'])}")
            if v["looks_used"]:
                ctx.print("  looks used: " + "; ".join(v["usage_hints"])
                          + f" - keep it? apt-try keep "
                          f"{' '.join(v['requested'])}")
    return 0


def cmd_history(ctx, as_json=False, limit=20):
    events = ctx.load_history()
    if limit is not None and limit > 0:
        events = events[-limit:]
    if as_json:
        ctx.print(json.dumps({"tool": "apt-try", "version": __version__,
                              "history": events}, indent=2))
    elif not events:
        ctx.print("No history yet.")
    else:
        for e in events:
            stamp = datetime.datetime.fromtimestamp(
                e.get("ts", 0), datetime.timezone.utc).strftime(
                    "%Y-%m-%d %H:%M UTC")
            detail = e.get("requested") or e.get("kept") or []
            extra = ""
            if e.get("purged") is not None:
                extra = " purged: " + (", ".join(e["purged"]) or "(nothing)")
            ctx.print(f"{stamp}  {e['event']:<8} "
                      f"{', '.join(detail)}{extra}")
    return 0


def purge_trial(ctx, state, trial, dry_run=False, yes=False):
    """Purge one trial's packages. Returns (purged, protected) or
    (None, protected) when the user declines. Protected packages are
    marked manual so apt can never autoremove them later."""
    installed = ctx.installed_set()
    rc_state = ctx.config_files_set()
    manual = ctx.manual_set()
    trial_set = set(trial["installed"])
    remove_only = bool(trial.get("remove_only"))
    verb = "remove" if remove_only else "purge"
    # remove-only trials keep config files: rc-state packages are
    # already removed, their configs stay by design.
    # Resolve recorded names onto actual installed names: legacy
    # state holds bare names, foreign-arch packages are 'name:arch'.
    universe = installed if remove_only else installed | rc_state
    candidates = resolve_names(trial["installed"], universe)
    trial_set |= set(candidates)
    protected = {}  # pkg -> reason
    for p in candidates:
        if p in manual:
            protected[p] = "marked manual since trial"
    # Reverse-dependency guard: never purge a package that an installed
    # package OUTSIDE this trial needs - apt would remove that outside
    # package too.
    for p in candidates:
        if p in protected or p in rc_state:
            continue
        # Only hard dependencies protect: Recommends/Suggests/
        # Conflicts/Breaks/Replaces/Enhances do not break without
        # this package, so they must not make a trial permanent.
        _, out, _ = ctx.run(
            ["apt-cache", "rdepends", "--installed",
             "--no-recommends", "--no-suggests", "--no-conflicts",
             "--no-breaks", "--no-replaces", "--no-enhances",
             "--", p], check=False)
        outside = (set(resolve_names(
            parse_rdepends(out, ctx.native_arch()), installed))
            - trial_set)
        if outside:
            protected[p] = ("needed by installed package(s) outside "
                            "trial: " + ", ".join(sorted(outside)))
    purge = [p for p in candidates if p not in protected]
    # Final simulate guard: if apt would remove anything outside the
    # purge set, protect everything it implicates and re-simulate once.
    if purge:
        rc, sim, sim_err = ctx.run(["apt-get", verb, "--simulate", "-y",
                                    "--"] + purge, check=False)
        if rc != 0:
            # Cannot verify what apt would remove: protect everything.
            for p in list(purge):
                protected[p] = (f"simulate guard failed (exit {rc}): "
                                f"{(sim_err or sim).strip()}")
            purge = []
        else:
            # apt prints 'Purg' in purge mode, 'Remv' in remove mode.
            outside_remv = (set(parse_simulate(
                sim, ("Remv", "Purg"), ctx.native_arch()))
                - set(purge))
            if outside_remv:
                for p in list(purge):
                    protected[p] = ("purge would also remove outside "
                                    "package(s): "
                                    + ", ".join(sorted(outside_remv)))
                purge = []
    if dry_run:
        ctx.print(f"[dry-run] trial {trial['id']}: would {verb} "
                  f"{', '.join(purge) or '(nothing)'}"
                  + ("; protected: " + "; ".join(
                      f"{p} ({r})" for p, r in sorted(protected.items()))
                     if protected else ""))
        return purge, sorted(protected)
    if purge and not yes and not ctx.confirm(
            f"{verb.capitalize()} trial {trial['id']} packages: "
            f"{', '.join(purge)}?"):
        ctx.print("Skipped.")
        return None, sorted(protected)
    if purge:
        # Only the recorded diff is removed. No system-wide
        # autoremove: it would delete pre-existing autoremovable
        # packages (and their configs) outside the trial.
        ctx.run(["apt-get", verb, "-y", "--"] + purge)
    if protected:
        # Mark manual: they belong to the system now, shield removal
        # must not expose them to autoremove.
        ctx.run(["apt-mark", "manual", "--"] + sorted(protected),
                check=False)
        for p, reason in sorted(protected.items()):
            ctx.print(f"Protected (kept): {p} - {reason}")
    done = "Removed (configs kept)" if remove_only else "Purged"
    ctx.print(f"{done} trial {trial['id']}: "
              f"{', '.join(purge) or '(nothing)'}")
    ctx.record_history("purge", trial=trial["id"],
                       requested=trial["requested"], purged=purge,
                       protected=sorted(protected),
                       remove_only=remove_only)
    ctx.log(f"purged trial {trial['id']} "
            f"({', '.join(trial['requested'])}): "
            f"{', '.join(purge) or '(nothing)'}"
            + (f"; protected: {', '.join(sorted(protected))}"
               if protected else ""))
    return purge, sorted(protected)


def cmd_check(ctx, dry_run=False, yes=False):
    state = ctx.load_state()
    ctx.log("check started" + (" (dry-run)" if dry_run else ""))

    def safe_notify(subject, text, payload):
        # Notify/config errors warn only; they must never interrupt
        # check or leave purged trials in the state file.
        try:
            ctx.notify(subject, text, payload)
        except Exception as e:
            ctx.warn(f"warning: notify failed: {e}")
            ctx.log(f"notify failed: {e}")

    # 24h-before-expiry warning, once per trial.
    changed = False
    for t in state["trials"]:
        if (not t.get("notified_expiring")
                and ctx.now < t["deadline"] <= ctx.now + 86400):
            text = (f"apt-try trial {t['id']} "
                    f"({', '.join(t['requested'])}) expires within "
                    f"24 hours and will be purged. Keep it with: "
                    f"sudo apt-try keep {' '.join(t['requested'])} "
                    f"or extend: sudo apt-try extend "
                    f"{t['requested'][0]} --days 7")
            hints = ctx.usage_hints(t)
            if hints:
                text += " Looks used: " + "; ".join(hints) + "."
            if not dry_run:
                safe_notify(
                    f"trial expiring: {', '.join(t['requested'])}",
                    text, {"event": "expiring", "trial": t["id"]})
                t["notified_expiring"] = True
                changed = True
            ctx.print(text)
    if changed and not dry_run:
        ctx.save_state(state)
    expired = [t for t in state["trials"] if t["deadline"] <= ctx.now]
    if not expired:
        ctx.print("No expired trials.")
        ctx.log("check finished: no expired trials")
        return 0
    if not dry_run:
        # Never purge into a broken dpkg state (the timer runs this
        # unattended). Skipped when nothing expired, above, so the
        # 24h expiry warnings are still sent.
        try:
            ctx.ensure_dpkg_clean()
        except AptTryError:
            ctx.log("check aborted: dpkg --audit not clean")
            raise
    failures = 0
    for t in expired:
        hints = ctx.usage_hints(t)
        if hints:
            ctx.print(f"Trial {t['id']} looks used: "
                      + "; ".join(hints)
                      + f" - purging anyway (never auto-kept); "
                      f"keep with: apt-try keep "
                      f"{' '.join(t['requested'])}")
        if not dry_run:
            ctx.record_history("expire", trial=t["id"],
                               requested=t["requested"],
                               deadline=t["deadline"])
        try:
            purged, protected = purge_trial(ctx, state, t,
                                            dry_run=dry_run, yes=yes)
        except Exception as e:  # one bad trial must not block others
            failures += 1
            ctx.warn(f"warning: trial {t['id']} purge failed: {e}")
            ctx.log(f"trial {t['id']} purge FAILED: {e}")
            continue
        if purged is None or dry_run:  # declined / preview: keep trial
            continue
        # Save state after EACH purged trial, BEFORE notifying, so a
        # notify/config crash can never leave a purged trial recorded
        # (or block the remaining expired trials).
        state["trials"] = [x for x in state["trials"]
                           if x["id"] != t["id"]]
        ctx.save_state(state)
        ctx.sync_never_autoremove(state)
        safe_notify(
            f"trial purged: {', '.join(t['requested'])}",
            f"apt-try purged expired trial {t['id']} "
            f"({', '.join(t['requested'])}): "
            f"{', '.join(purged) or '(nothing)'}"
            + (f". Protected/kept: {', '.join(protected)}"
               if protected else ""),
            {"event": "purged", "trial": t["id"]})
    ctx.log(f"check finished: {len(expired) - failures} purged, "
            f"{failures} failed")
    return 1 if failures else 0

def cmd_remove(ctx, pkg, yes=False):
    pkg = ctx.normalize_pkg(validate_pkgs([pkg])[0])
    ctx.ensure_dpkg_clean()  # never purge into a broken dpkg state
    state = ctx.load_state()
    hits = [t for t in state["trials"]
            if any(same_pkg(pkg, x)
                   for x in t["requested"] + t["installed"])]
    if not hits:
        raise AptTryError(f"{pkg} is not in any trial")
    failures = 0
    for t in list(hits):
        try:
            purged, _ = purge_trial(ctx, state, t, yes=yes)
        except Exception as e:
            failures += 1
            ctx.warn(f"warning: trial {t['id']} purge failed: {e}")
            ctx.log(f"trial {t['id']} remove FAILED: {e}")
            continue
        if purged is not None:
            state["trials"].remove(t)
    ctx.save_state(state)
    ctx.sync_never_autoremove(state)
    return 1 if failures else 0


def cmd_doctor(ctx, fix=False, as_json=False):
    """Reconcile state vs installed/manual/shield/timer; report drift.
    --fix repairs the shield, timer units, and dead trials."""
    issues = []  # {level, message, fixable}

    def issue(level, message, fixable=False):
        issues.append({"level": level, "message": message,
                       "fixable": fixable})

    try:
        state = ctx.load_state()
    except AptTryError as e:
        issue("error", str(e))
        state = None
    fixed = []
    if state is not None:
        installed = ctx.installed_set()
        rc_state = ctx.config_files_set()
        manual = ctx.manual_set()
        dead = []
        for t in state["trials"]:
            present = resolve_names(t["installed"],
                                    installed | rc_state)
            missing = [p for p in t["installed"]
                       if not resolve_names([p],
                                            installed | rc_state)]
            if t["installed"] and not present:
                dead.append(t)
                issue("warn", f"trial {t['id']} "
                      f"({', '.join(t['requested'])}) is dead: none of "
                      "its packages are installed", fixable=True)
            elif missing:
                issue("warn", f"trial {t['id']} "
                      f"({', '.join(t['requested'])}): already gone: "
                      + ", ".join(missing))
            marked = [p for p in present if p in manual]
            if marked:
                issue("info", f"trial {t['id']}: marked manual since "
                      "trial (protected at purge): "
                      + ", ".join(marked))
            if t["deadline"] <= ctx.now:
                issue("warn", f"trial {t['id']} "
                      f"({', '.join(t['requested'])}) is expired; "
                      "run: apt-try check")
        # Shield drift
        expected = {p for t in state["trials"] for p in t["installed"]}
        conf = ctx.root / "etc/apt/apt.conf.d/99apt-try"
        shielded = set()
        if conf.exists():
            shielded = {re.sub(r"\\(.)", r"\1", name) for name in
                        re.findall(r'"\^(.+)\$";', conf.read_text())}
        if shielded != expected:
            issue("warn", "NeverAutoRemove shield drift: shield has "
                  f"{sorted(shielded) or '[]'}, trials need "
                  f"{sorted(expected) or '[]'}", fixable=True)
        # Timer units
        unit_dir = ctx.root / "etc/systemd/system"
        missing_units = [u for u in ("apt-try.service", "apt-try.timer",
                                     "apt-try-failure.service")
                         if not (unit_dir / u).exists()]
        if missing_units and state["trials"]:
            issue("warn", "timer unit(s) missing: "
                  + ", ".join(missing_units), fixable=True)
        failure_unit = unit_dir / "apt-try-failure.service"
        stale_failure_unit = False
        if failure_unit.exists():
            try:
                failure_text = failure_unit.read_text()
            except OSError:
                failure_text = ""
            # Pre-0.4.1 units had unescaped %F/%T, which systemd
            # expands as specifiers instead of passing to date(1).
            stale_failure_unit = "%%FT%%TZ" not in failure_text
        if stale_failure_unit and state["trials"]:
            issue("warn", "apt-try-failure.service is stale "
                  "(unescaped % in date format)", fixable=True)
        if fix:
            if dead:
                state["trials"] = [t for t in state["trials"]
                                   if t not in dead]
                fixed.append(f"removed {len(dead)} dead trial(s)")
            ctx.save_state(state)
            ctx.sync_never_autoremove(state)
            if shielded != {p for t in state["trials"]
                            for p in t["installed"]}:
                fixed.append("rewrote NeverAutoRemove shield")
            if (missing_units or stale_failure_unit) and state["trials"]:
                ctx.install_timer()
                fixed.append("rewrote timer units")
            if fixed:
                ctx.record_history("doctor", requested=[],
                                   fixed=fixed)
    ok = not any(i["level"] in ("warn", "error") for i in issues) or \
        (fix and all(i["fixable"] or i["level"] == "info"
                     for i in issues))
    if as_json:
        ctx.print(json.dumps({"tool": "apt-try", "version": __version__,
                              "ok": ok, "issues": issues,
                              "fixed": fixed}, indent=2))
    elif not issues:
        ctx.print("doctor: OK - state, shield and timer are consistent.")
    else:
        for i in issues:
            ctx.print(f"doctor: [{i['level']}] {i['message']}"
                      + (" (fixable with --fix)" if i["fixable"]
                         and not fix else ""))
        for f in fixed:
            ctx.print(f"doctor: fixed: {f}")
    return 0 if ok else 1


def main(argv=None, ctx=None):
    ap = argparse.ArgumentParser(
        prog="apt-try",
        description="Trial apt installs that auto-purge if you don't keep them.")
    ap.add_argument("--version", action="version",
                    version=f"apt-try {__version__}")
    ap.add_argument("--root", default="/", metavar="PATH",
                    help="fixture/read-only root for state files; "
                    "mutating commands refuse --root != / (apt/dpkg "
                    "would still target the host) unless "
                    "APT_TRY_FIXTURE=1")
    ap.add_argument("--json", action="store_true",
                    help="JSON output (list/status/history/doctor)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("install", help="install packages as a trial")
    p.add_argument("--days", type=int, default=None,
                   help="trial length (default: config default_days or 7)")
    p.add_argument("--no-timer", action="store_true")
    p.add_argument("--force", action="store_true",
                   help="allow essential/system packages in a trial")
    p.add_argument("--rollback-on-fail", action="store_true",
                   help="purge partial install if apt-get install fails")
    p.add_argument("--dry-run", action="store_true",
                   help="preview would-install set + size, install nothing")
    p.add_argument("--remove-only", action="store_true",
                   help="on expiry remove packages but keep config files")
    p.add_argument("--allow-removals", action="store_true",
                   help="allow the trial install to remove existing "
                   "conflicting packages (refused by default; expiry "
                   "does not bring them back)")
    p.add_argument("pkgs", nargs="+")
    p = sub.add_parser("keep", help="keep trial packages permanently")
    p.add_argument("pkgs", nargs="+")
    p = sub.add_parser("extend", help="extend a trial deadline")
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--until", metavar="YYYY-MM-DD", default=None)
    p.add_argument("pkg")
    sub.add_parser("list", help="list active trials")
    sub.add_parser("status", help="same as list")
    p = sub.add_parser("check", help="purge expired trials (timer runs this)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", action="store_true")
    p = sub.add_parser("remove", help="purge a trial now")
    p.add_argument("--yes", action="store_true")
    p.add_argument("pkg")
    p = sub.add_parser("history", help="show past trial events")
    p.add_argument("-n", type=int, default=20, metavar="N",
                   help="show last N events (default 20)")
    p = sub.add_parser("doctor",
                       help="check state/shield/timer consistency")
    p.add_argument("--fix", action="store_true",
                   help="repair shield, timer units, dead trials")
    args = ap.parse_args(argv)

    ctx = ctx or Context(root=args.root)
    # --root only redirects apt-try's own files (state/shield/timer);
    # apt-get/apt-mark/dpkg have no root option here and would still
    # install/purge on the HOST. Refuse package-changing commands
    # against a non-/ root; read-only list/history/doctor are fine.
    # Tests opt in explicitly with APT_TRY_FIXTURE=1.
    if (args.cmd in ("install", "keep", "extend", "check", "remove")
            and os.path.abspath(str(ctx.root)) != "/"
            and os.environ.get("APT_TRY_FIXTURE") != "1"):
        print(f"apt-try: error: --root {ctx.root} refused for "
              f"'{args.cmd}': apt/dpkg would still target the host, "
              "not that rootfs. --root is a test-fixture/read-only "
              "option (list/history/doctor); set APT_TRY_FIXTURE=1 "
              "only for fixture tests with a stubbed apt.",
              file=ctx.err)
        return 2
    mutating = args.cmd in ("keep", "extend", "check", "remove") or \
        (args.cmd == "install" and not args.dry_run) or \
        (args.cmd == "doctor" and args.fix)
    if (mutating and str(ctx.root) == "/" and os.geteuid() != 0
            and not os.environ.get("APT_TRY_STATE")):
        if shutil.which("sudo") and not os.environ.get("APT_TRY_NO_SUDO"):
            os.execvp("sudo", ["sudo", sys.argv[0]] + sys.argv[1:])
        print("apt-try: root required (run with sudo)", file=ctx.err)
        return 2
    try:
        if mutating:
            ctx.lock()
        if args.cmd == "install":
            return cmd_install(ctx, args.pkgs, days=args.days,
                               no_timer=args.no_timer, force=args.force,
                               rollback_on_fail=args.rollback_on_fail,
                               dry_run=args.dry_run,
                               remove_only=args.remove_only,
                               allow_removals=args.allow_removals)
        if args.cmd == "keep":
            return cmd_keep(ctx, args.pkgs)
        if args.cmd == "extend":
            return cmd_extend(ctx, args.pkg, days=args.days,
                              until=args.until)
        if args.cmd in ("list", "status"):
            return cmd_list(ctx, as_json=args.json)
        if args.cmd == "check":
            return cmd_check(ctx, dry_run=args.dry_run, yes=args.yes)
        if args.cmd == "remove":
            return cmd_remove(ctx, args.pkg, yes=args.yes)
        if args.cmd == "history":
            return cmd_history(ctx, as_json=args.json, limit=args.n)
        if args.cmd == "doctor":
            return cmd_doctor(ctx, fix=args.fix, as_json=args.json)
    except AptTryError as e:
        print(f"apt-try: error: {e}", file=ctx.err)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
