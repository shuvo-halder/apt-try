import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "apt_try", Path(__file__).parent.parent / "apt-try.py")
apt_try = importlib.util.module_from_spec(spec)
spec.loader.exec_module(apt_try)

NOW = 1_700_000_000
DEPS = {"htop": ["libnl-3-200"], "nginx": ["libpcre2-8-0", "nginx-common"],
        "wine:i386": ["libwine:i386"]}


class StubRunner:
    def __init__(self, installed=("bash", "coreutils"), manual=("bash",)):
        self.installed = set(installed)
        self.manual = set(manual)
        self.calls = []
        self.rdepends = {}      # pkg -> set of installed reverse deps
        self.meta = {}          # pkg -> (essential, priority)
        self.audit = ""         # dpkg --audit output
        self.install_fail = False
        self.purge_fail = set()
        self.rc = set()         # config-files state packages
        self.simulate_remv_extra = []
        self.simulate_fail = False
        self.autoremovable = set()  # pre-existing, outside any trial
        self.sizes = {"htop": 200, "libnl-3-200": 824,
                      "nginx": 1024, "nginx-common": 512}
        self.services_enabled = set()
        self.install_removals = []  # existing pkgs install would remove
        self.unknown = set()  # pkgs apt cannot locate

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd[:2] == ["systemctl", "is-enabled"]:
            svc = cmd[2][:-8] if cmd[2].endswith(".service") else cmd[2]
            if svc in self.services_enabled:
                return 0, "enabled\n", ""
            return 1, "disabled\n", ""
        if cmd[:2] == ["dpkg-query", "-W"] and \
                "Installed-Size" in cmd[-1]:
            return 0, "".join(
                f"{p} {self.sizes.get(p, 100)}\n"
                for p in sorted(self.installed)), ""
        if cmd[:2] == ["dpkg-query", "-W"]:
            return 0, ("".join(f"installed {p}\n"
                               for p in sorted(self.installed))
                       + "".join(f"config-files {p}\n"
                                 for p in sorted(self.rc))), ""
        if cmd[:2] == ["dpkg", "--print-architecture"]:
            return 0, "amd64\n", ""
        if cmd[:2] == ["dpkg", "--audit"]:
            return (1 if self.audit else 0), self.audit, ""
        if cmd[:2] == ["apt-cache", "rdepends"]:
            pkg = cmd[-1]
            deps = sorted(self.rdepends.get(pkg, []))
            return 0, pkg + "\nReverse Depends:\n" + "".join(
                f"  {d}\n" for d in deps), ""
        if cmd[:2] == ["apt-cache", "show"]:
            out = ""
            for p in cmd[3:]:
                ess, pri = self.meta.get(p, ("no", "optional"))
                base, _, arch = p.partition(":")
                out += (f"Package: {base}\n"
                        f"Architecture: {arch or 'amd64'}\n"
                        f"Essential: {ess}\n"
                        f"Priority: {pri}\n"
                        f"Installed-Size: {self.sizes.get(p, 100)}\n\n")
            return 0, out, ""
        if cmd[:2] == ["apt-mark", "showmanual"]:
            return 0, "".join(p + "\n" for p in sorted(self.manual)), ""
        if cmd[:2] == ["apt-mark", "auto"]:
            self.manual -= set(cmd[3:])
            return 0, "", ""
        if cmd[:2] == ["apt-mark", "manual"]:
            self.manual |= set(cmd[3:])
            return 0, "", ""
        if cmd[:2] == ["apt-get", "install"]:
            pkgs = [p for p in cmd[3:] if not p.startswith("-")]
            if "--simulate" in cmd:
                bad = [p for p in pkgs if p in self.unknown]
                if bad:
                    return 100, "", ("E: Unable to locate package "
                                     + bad[0])
                lines = [f"Remv {p} [1.0]"
                         for p in self.install_removals]
                for p in pkgs:
                    if p not in self.installed:
                        lines.append(f"Inst {p} (1.0 Debian:stable [amd64])")
                    for d in DEPS.get(p, []):
                        if d not in self.installed:
                            lines.append(f"Inst {d} (1.0 Debian:stable [amd64])")
                return 0, "\n".join(lines) + "\n", ""
            if "--no-remove" in cmd and self.install_removals:
                return 100, "", ("E: Packages need to be removed but "
                                 "--no-remove is set")
            for p in self.install_removals:
                self.installed.discard(p)
                self.manual.discard(p)
            for p in pkgs:
                self.installed.add(p)
                self.manual.add(p)
                self.installed.update(DEPS.get(p, []))
            if self.install_fail:
                return 100, "", "E: simulated maintainer script failure"
            return 0, "", ""
        if cmd[:2] == ["apt-get", "purge"]:
            pkgs = [p for p in cmd[2:] if not p.startswith("-")]
            if "--simulate" in cmd:
                if self.simulate_fail:
                    return 100, "", "E: simulated simulate failure"
                # Real apt prints 'Purg' in purge mode, and lists
                # dependents it would remove too.
                dependents = [p for p, deps in DEPS.items()
                              if p in self.installed and p not in pkgs
                              and set(deps) & set(pkgs)]
                return 0, "".join(f"Purg {p} [1.0]\n" for p in
                                  pkgs + dependents
                                  + self.simulate_remv_extra), ""
            if self.purge_fail & set(pkgs):
                return 100, "", "E: simulated purge failure"
            self.installed -= set(pkgs)
            self.manual -= set(pkgs)
            self.rc -= set(pkgs)
            return 0, "", ""
        if cmd[:2] == ["apt-get", "remove"]:
            pkgs = [p for p in cmd[2:] if not p.startswith("-")]
            if "--simulate" in cmd:
                return 0, "".join(f"Remv {p} [1.0]\n" for p in pkgs), ""
            self.installed -= set(pkgs)
            self.manual -= set(pkgs)
            self.rc |= set(pkgs)  # configs kept
            return 0, "", ""
        if cmd[:2] == ["apt-get", "autoremove"]:
            # System-wide: would delete pre-existing orphans too.
            self.installed -= self.autoremovable
            self.autoremovable = set()
            return 0, "", ""
        return 0, "", ""


class AptTryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.stub = StubRunner()
        self.out, self.err = io.StringIO(), io.StringIO()
        self.ctx = apt_try.Context(root=str(self.root), runner=self.stub,
                                   now=NOW, out=self.out, err=self.err,
                                   confirm=lambda prompt: True)

    def tearDown(self):
        self.tmp.cleanup()

    def install_htop(self, days=7):
        return apt_try.cmd_install(self.ctx, ["htop"], days=days,
                                   no_timer=True)

    def test_install_records_diff_and_marks_auto(self):
        self.assertEqual(self.install_htop(), 0)
        state = self.ctx.load_state()
        self.assertEqual(len(state["trials"]), 1)
        t = state["trials"][0]
        self.assertEqual(t["requested"], ["htop"])
        self.assertEqual(t["installed"], ["htop", "libnl-3-200"])
        self.assertEqual(t["deadline"], NOW + 7 * 86400)
        self.assertNotIn("htop", self.stub.manual)
        conf = (self.root / "etc/apt/apt.conf.d/99apt-try").read_text()
        self.assertIn('"^htop$";', conf)

    def test_install_already_present_no_trial(self):
        apt_try.cmd_install(self.ctx, ["bash"], no_timer=True)
        self.assertEqual(self.ctx.load_state()["trials"], [])

    def test_keep_marks_manual_and_clears_trial(self):
        self.install_htop()
        self.assertEqual(apt_try.cmd_keep(self.ctx, ["htop"]), 0)
        self.assertIn("htop", self.stub.manual)
        # keeping a requested pkg keeps its trial deps too (whole trial)
        self.assertIn("libnl-3-200", self.stub.manual)
        self.assertEqual(self.ctx.load_state()["trials"], [])

    def test_list_days_left(self):
        self.install_htop(days=7)
        self.ctx.now = NOW + 2 * 86400
        apt_try.cmd_list(self.ctx, as_json=True)
        data = json.loads(self.out.getvalue().split("Trial")[0]
                          if False else self.out.getvalue()[
                              self.out.getvalue().index("{"):])
        self.assertAlmostEqual(data["trials"][0]["days_left"], 5.0)
        self.assertFalse(data["trials"][0]["expired"])

    def test_check_unexpired_untouched(self):
        self.install_htop()
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertIn("htop", self.stub.installed)
        self.assertEqual(len(self.ctx.load_state()["trials"]), 1)

    def test_check_expired_purges_new_only(self):
        self.install_htop()
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertNotIn("htop", self.stub.installed)
        self.assertNotIn("libnl-3-200", self.stub.installed)
        self.assertIn("bash", self.stub.installed)  # pre-existing safe
        self.assertEqual(self.ctx.load_state()["trials"], [])
        self.assertFalse(
            (self.root / "etc/apt/apt.conf.d/99apt-try").exists())

    def test_manual_protection_at_purge(self):
        self.install_htop()
        self.stub.manual.add("htop")  # user marked manual later
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertIn("htop", self.stub.installed)       # protected
        # Its dependency must NOT be purged either: real apt would
        # remove the manually marked htop along with it.
        self.assertIn("libnl-3-200", self.stub.installed)

    def test_check_dry_run_purges_nothing(self):
        self.install_htop()
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, dry_run=True)
        self.assertIn("htop", self.stub.installed)
        self.assertEqual(len(self.ctx.load_state()["trials"]), 1)
        self.assertIn("[dry-run]", self.out.getvalue())

    def test_check_declined_keeps_trial(self):
        self.install_htop()
        self.ctx.now = NOW + 8 * 86400
        self.ctx.confirm = lambda prompt: False
        apt_try.cmd_check(self.ctx)
        self.assertIn("htop", self.stub.installed)
        self.assertEqual(len(self.ctx.load_state()["trials"]), 1)

    def test_remove_now(self):
        self.install_htop()
        apt_try.cmd_remove(self.ctx, "htop", yes=True)
        self.assertNotIn("htop", self.stub.installed)
        self.assertEqual(self.ctx.load_state()["trials"], [])

    def test_remove_unknown_errors(self):
        with self.assertRaises(apt_try.AptTryError):
            apt_try.cmd_remove(self.ctx, "nope", yes=True)

    def test_corrupt_state_refused(self):
        p = self.ctx.state_path
        p.parent.mkdir(parents=True)
        p.write_text("{not json")
        with self.assertRaises(apt_try.AptTryError):
            self.ctx.load_state()

    def test_invalid_package_name(self):
        with self.assertRaises(apt_try.AptTryError):
            apt_try.cmd_install(self.ctx, ["htop; rm -rf /"], no_timer=True)

    def test_timer_units_written(self):
        apt_try.cmd_install(self.ctx, ["htop"], no_timer=False)
        svc = self.root / "etc/systemd/system/apt-try.service"
        tmr = self.root / "etc/systemd/system/apt-try.timer"
        self.assertIn("apt-try check --yes", svc.read_text())
        self.assertIn("OnCalendar=daily", tmr.read_text())

    def test_multi_package_trial(self):
        apt_try.cmd_install(self.ctx, ["htop", "nginx"], days=3,
                            no_timer=True)
        t = self.ctx.load_state()["trials"][0]
        self.assertEqual(t["requested"], ["htop", "nginx"])
        self.assertIn("nginx-common", t["installed"])

    # --- v0.2.0 ---------------------------------------------------------
    def test_rdepends_parser(self):
        out = "libx\nReverse Depends:\n  foo\n |bar\n  baz (= 1.0)\n"
        self.assertEqual(apt_try.parse_rdepends(out),
                         {"foo", "bar", "baz"})

    def test_reverse_dep_protection(self):
        self.install_htop()
        self.stub.installed.add("myapp")  # installed later, needs dep
        self.stub.rdepends["libnl-3-200"] = {"myapp", "htop"}
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertNotIn("htop", self.stub.installed)
        self.assertIn("libnl-3-200", self.stub.installed)  # protected
        self.assertIn("libnl-3-200", self.stub.manual)     # marked manual
        self.assertIn("myapp", self.stub.installed)

    def test_simulate_guard_protects_all(self):
        self.install_htop()
        self.stub.simulate_remv_extra = ["bash"]
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertIn("htop", self.stub.installed)
        self.assertIn("bash", self.stub.installed)

    def test_simulate_failure_protects_all(self):
        self.install_htop()
        self.stub.simulate_fail = True
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertIn("htop", self.stub.installed)
        self.assertIn("libnl-3-200", self.stub.installed)

    def test_preexisting_autoremovable_survives_expiry(self):
        self.stub.installed.add("old-orphan")
        self.stub.autoremovable = {"old-orphan"}
        self.install_htop()
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertNotIn("htop", self.stub.installed)
        self.assertIn("old-orphan", self.stub.installed)
        self.assertFalse(any(c[:2] == ["apt-get", "autoremove"]
                             for c in self.stub.calls))

    def test_preexisting_autoremovable_survives_rollback(self):
        self.stub.installed.add("old-orphan")
        self.stub.autoremovable = {"old-orphan"}
        self.stub.install_fail = True
        rc = apt_try.cmd_install(self.ctx, ["htop"], no_timer=True,
                                 rollback_on_fail=True)
        self.assertEqual(rc, 1)
        self.assertNotIn("htop", self.stub.installed)
        self.assertIn("old-orphan", self.stub.installed)
        self.assertFalse(any(c[:2] == ["apt-get", "autoremove"]
                             for c in self.stub.calls))

    def test_essential_refused_and_force(self):
        self.stub.meta["htop"] = ("yes", "required")
        with self.assertRaises(apt_try.AptTryError):
            self.install_htop()
        self.assertNotIn("htop", self.stub.installed)
        apt_try.cmd_install(self.ctx, ["htop"], no_timer=True, force=True)
        self.assertIn("htop", self.stub.installed)

    def test_kernel_name_refused(self):
        with self.assertRaises(apt_try.AptTryError):
            apt_try.cmd_install(self.ctx, ["linux-image-6.1"],
                                no_timer=True)

    def test_extend_days_and_until(self):
        self.install_htop(days=7)
        apt_try.cmd_extend(self.ctx, "htop", days=3)
        t = self.ctx.load_state()["trials"][0]
        self.assertEqual(t["deadline"], NOW + 10 * 86400)
        apt_try.cmd_extend(self.ctx, "htop", until="2023-12-01")
        t = self.ctx.load_state()["trials"][0]
        import calendar, datetime
        expect = calendar.timegm(
            datetime.date(2023, 12, 1).timetuple()) + 86399
        self.assertEqual(t["deadline"], expect)
        with self.assertRaises(apt_try.AptTryError):
            apt_try.cmd_extend(self.ctx, "htop", until="2020-01-01")
        with self.assertRaises(apt_try.AptTryError):
            apt_try.cmd_extend(self.ctx, "nope", days=1)

    def test_notify_expiring_once_and_purged(self):
        sent = []
        self.ctx.senders = {"webhook": sent.append}
        conf = self.root / "etc/apt-try.conf"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text("[notify]\nwebhook_url = https://example.invalid/h\n")
        self.install_htop(days=7)
        self.ctx.now = NOW + 6 * 86400 + 3600  # within 24h
        apt_try.cmd_check(self.ctx, yes=True)
        apt_try.cmd_check(self.ctx, yes=True)  # not again
        self.assertEqual([p["event"] for p in sent], ["expiring"])
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertEqual([p["event"] for p in sent],
                         ["expiring", "purged"])
        self.assertTrue((self.root / "var/log/apt-try.log").exists())

    def test_config_default_days(self):
        conf = self.root / "etc/apt-try.conf"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text("[apt-try]\ndefault_days = 3\n")
        apt_try.cmd_install(self.ctx, ["htop"], no_timer=True)
        t = self.ctx.load_state()["trials"][0]
        self.assertEqual(t["deadline"], NOW + 3 * 86400)

    def test_partial_install_recorded(self):
        self.stub.install_fail = True
        rc = apt_try.cmd_install(self.ctx, ["htop"], no_timer=True)
        self.assertEqual(rc, 1)
        t = self.ctx.load_state()["trials"][0]
        self.assertTrue(t["partial"])
        self.assertEqual(t["installed"], ["htop", "libnl-3-200"])

    def test_partial_install_rollback(self):
        self.stub.install_fail = True
        rc = apt_try.cmd_install(self.ctx, ["htop"], no_timer=True,
                                 rollback_on_fail=True)
        self.assertEqual(rc, 1)
        self.assertNotIn("htop", self.stub.installed)
        self.assertEqual(self.ctx.load_state()["trials"], [])

    def test_check_per_trial_isolation(self):
        self.install_htop()
        apt_try.cmd_install(self.ctx, ["nginx"], no_timer=True)
        self.stub.purge_fail = {"htop"}
        self.ctx.now = NOW + 8 * 86400
        rc = apt_try.cmd_check(self.ctx, yes=True)
        self.assertEqual(rc, 1)
        self.assertNotIn("nginx", self.stub.installed)  # other purged
        trials = self.ctx.load_state()["trials"]
        self.assertEqual([t["requested"] for t in trials], [["htop"]])

    def test_dpkg_audit_refuses(self):
        self.stub.audit = "The following packages are only half configured"
        with self.assertRaises(apt_try.AptTryError):
            self.install_htop()

    def test_virtual_keep_resolves_provider(self):
        # requested virtual name, provider in diff
        apt_try.cmd_install(self.ctx, ["htop"], no_timer=True)
        state = self.ctx.load_state()
        state["trials"][0]["requested"] = ["virtual-htop"]
        self.ctx.save_state(state)
        apt_try.cmd_keep(self.ctx, ["virtual-htop"])
        self.assertIn("htop", self.stub.manual)
        self.assertEqual(self.ctx.load_state()["trials"], [])

    def test_rc_state_purged_on_expiry(self):
        self.install_htop()
        self.stub.installed.discard("htop")
        self.stub.rc.add("htop")
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertNotIn("htop", self.stub.rc)

    def test_state_type_validation(self):
        p = self.ctx.state_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"version": 1, "trials": [
            {"id": "x", "requested": ["a"], "installed": ["a"],
             "created": NOW, "deadline": "tomorrow"}]}))
        with self.assertRaises(apt_try.AptTryError):
            self.ctx.load_state()

    def test_timer_onfailure_and_log(self):
        apt_try.cmd_install(self.ctx, ["htop"], no_timer=False)
        svc = (self.root / "etc/systemd/system/apt-try.service").read_text()
        self.assertIn("OnFailure=apt-try-failure.service", svc)
        self.assertIn("/var/log/apt-try.log", svc)
        self.assertTrue(
            (self.root / "etc/systemd/system/apt-try-failure.service")
            .exists())


    # --- v0.3.0 ---------------------------------------------------------
    def test_history_events_and_json(self):
        self.install_htop()
        apt_try.cmd_extend(self.ctx, "htop", days=2)
        apt_try.cmd_keep(self.ctx, ["htop"])
        events = self.ctx.load_history()
        self.assertEqual([e["event"] for e in events],
                         ["install", "extend", "keep"])
        self.out.truncate(0); self.out.seek(0)
        apt_try.cmd_history(self.ctx, as_json=True, limit=2)
        data = json.loads(self.out.getvalue())
        self.assertEqual([e["event"] for e in data["history"]],
                         ["extend", "keep"])

    def test_history_expire_and_purge_events(self):
        self.install_htop()
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        events = [e["event"] for e in self.ctx.load_history()]
        self.assertEqual(events, ["install", "expire", "purge"])

    def test_history_cap(self):
        for i in range(apt_try.HISTORY_CAP + 5):
            self.ctx.record_history("install", requested=[f"p{i}"])
        lines = self.ctx.history_path.read_text().splitlines()
        self.assertEqual(len(lines), apt_try.HISTORY_CAP)
        self.assertIn("p5", lines[0])

    def test_list_shows_size(self):
        self.install_htop()
        self.out.truncate(0); self.out.seek(0)
        apt_try.cmd_list(self.ctx)
        self.assertIn("1.0 MB", self.out.getvalue())  # 200+824 KB
        self.out.truncate(0); self.out.seek(0)
        apt_try.cmd_list(self.ctx, as_json=True)
        data = json.loads(self.out.getvalue())
        self.assertEqual(data["trials"][0]["size_kb"], 1024)

    def test_usage_hints_binary_and_service(self):
        self.install_htop()
        bindir = self.root / "usr/bin"
        bindir.mkdir(parents=True)
        binary = bindir / "htop"
        binary.write_text("#!/bin/sh\n")
        os.utime(binary, (NOW + 3600, NOW + 3600))
        hints = self.ctx.usage_hints(self.ctx.load_state()["trials"][0])
        self.assertTrue(any("accessed" in h for h in hints))
        self.stub.services_enabled.add("htop")
        hints = self.ctx.usage_hints(self.ctx.load_state()["trials"][0])
        self.assertTrue(any("service is enabled" in h for h in hints))
        self.out.truncate(0); self.out.seek(0)
        apt_try.cmd_list(self.ctx)
        self.assertIn("looks used", self.out.getvalue())

    def test_install_dry_run(self):
        rc = apt_try.cmd_install(self.ctx, ["htop"], no_timer=True,
                                 dry_run=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("htop", self.stub.installed)
        self.assertEqual(self.ctx.load_state()["trials"], [])
        out = self.out.getvalue()
        self.assertIn("[dry-run] Would install 2 package(s)", out)
        self.assertIn("1.0 MB", out)
        self.assertEqual(self.ctx.load_history(), [])

    def test_remove_only_keeps_configs(self):
        apt_try.cmd_install(self.ctx, ["htop"], no_timer=True,
                            remove_only=True)
        t = self.ctx.load_state()["trials"][0]
        self.assertTrue(t["remove_only"])
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertNotIn("htop", self.stub.installed)
        self.assertIn("htop", self.stub.rc)  # config kept
        verbs = [c[1] for c in self.stub.calls if c[0] == "apt-get"]
        self.assertIn("remove", verbs)
        self.assertNotIn("purge", verbs)

    def test_doctor_ok_and_drift_fix(self):
        apt_try.cmd_install(self.ctx, ["htop"], no_timer=False)
        self.assertEqual(apt_try.cmd_doctor(self.ctx), 0)
        # drift: shield deleted, timer unit deleted
        (self.root / "etc/apt/apt.conf.d/99apt-try").unlink()
        (self.root / "etc/systemd/system/apt-try.timer").unlink()
        self.assertEqual(apt_try.cmd_doctor(self.ctx), 1)
        self.assertEqual(apt_try.cmd_doctor(self.ctx, fix=True), 0)
        self.assertTrue(
            (self.root / "etc/apt/apt.conf.d/99apt-try").exists())
        self.assertTrue(
            (self.root / "etc/systemd/system/apt-try.timer").exists())
        self.assertEqual(apt_try.cmd_doctor(self.ctx), 0)

    def test_doctor_dead_trial_fix(self):
        self.install_htop()
        self.stub.installed -= {"htop", "libnl-3-200"}  # gone manually
        self.assertEqual(apt_try.cmd_doctor(self.ctx), 1)
        self.assertIn("dead", self.out.getvalue())
        self.assertEqual(apt_try.cmd_doctor(self.ctx, fix=True), 0)
        self.assertEqual(self.ctx.load_state()["trials"], [])

    def test_doctor_json(self):
        self.install_htop()
        self.out.truncate(0); self.out.seek(0)
        apt_try.cmd_doctor(self.ctx, as_json=True)
        data = json.loads(self.out.getvalue())
        self.assertIn("issues", data)

    # --- v0.3.2 high bugs #2 #3 #4 -------------------------------------
    def test_root_refused_for_mutating_allowed_readonly(self):
        # --root != / : apt/dpkg would target the host, refuse.
        for argv in (["install", "htop"], ["keep", "htop"],
                     ["extend", "htop", "--days", "1"],
                     ["check", "--yes"], ["remove", "htop"]):
            self.err.truncate(0); self.err.seek(0)
            rc = apt_try.main(argv, ctx=self.ctx)
            self.assertEqual(rc, 2, argv)
            self.assertIn("APT_TRY_FIXTURE", self.err.getvalue())
        self.assertNotIn("htop", self.stub.installed)
        # read-only commands allowed under --root
        self.assertEqual(apt_try.main(["list"], ctx=self.ctx), 0)
        self.assertEqual(apt_try.main(["history"], ctx=self.ctx), 0)
        self.assertEqual(apt_try.main(["doctor"], ctx=self.ctx), 0)

    def test_root_fixture_env_allows_mutating(self):
        os.environ["APT_TRY_FIXTURE"] = "1"
        try:
            rc = apt_try.main(["install", "--no-timer", "htop"],
                              ctx=self.ctx)
        finally:
            del os.environ["APT_TRY_FIXTURE"]
        self.assertEqual(rc, 0)
        self.assertIn("htop", self.stub.installed)
        self.assertEqual(len(self.ctx.load_state()["trials"]), 1)

    def test_install_refuses_removing_existing(self):
        self.stub.installed.add("postfix")
        self.stub.manual.add("postfix")
        self.stub.install_removals = ["postfix"]
        with self.assertRaises(apt_try.AptTryError) as cm:
            apt_try.cmd_install(self.ctx, ["htop"], no_timer=True)
        self.assertIn("postfix", str(cm.exception))
        self.assertIn("--allow-removals", str(cm.exception))
        self.assertNotIn("htop", self.stub.installed)
        self.assertIn("postfix", self.stub.installed)
        self.assertEqual(self.ctx.load_state()["trials"], [])

    def test_install_dry_run_shows_removals(self):
        self.stub.installed.add("postfix")
        self.stub.install_removals = ["postfix"]
        rc = apt_try.cmd_install(self.ctx, ["htop"], no_timer=True,
                                 dry_run=True)
        self.assertEqual(rc, 0)
        out = self.out.getvalue()
        self.assertIn("would REMOVE existing", out)
        self.assertIn("postfix", out)
        self.assertNotIn("htop", self.stub.installed)
        self.assertIn("postfix", self.stub.installed)

    def test_install_allow_removals_recorded(self):
        self.stub.installed.add("postfix")
        self.stub.manual.add("postfix")
        self.stub.install_removals = ["postfix"]
        rc = apt_try.cmd_install(self.ctx, ["htop"], no_timer=True,
                                 allow_removals=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("postfix", self.stub.installed)
        t = self.ctx.load_state()["trials"][0]
        self.assertEqual(t["allowed_removals"], ["postfix"])
        hist = self.ctx.load_history()
        self.assertEqual(hist[-1]["allowed_removals"], ["postfix"])
        self.assertIn("will REMOVE", self.err.getvalue())

    def test_install_no_remove_safeguard_passed(self):
        self.install_htop()
        real = [c for c in self.stub.calls
                if c[:2] == ["apt-get", "install"]
                and "--simulate" not in c]
        self.assertTrue(real)
        self.assertIn("--no-remove", real[-1])

    def test_config_percent_webhook_check_completes(self):
        sent = []
        self.ctx.senders = {"webhook": sent.append}
        conf = self.root / "etc/apt-try.conf"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text("[notify]\n"
                        "webhook_url = https://example.com/a%20b\n")
        self.assertEqual(self.ctx.load_config()["notify"]["webhook_url"],
                         "https://example.com/a%20b")
        self.install_htop(days=7)
        self.ctx.now = NOW + 8 * 86400
        rc = apt_try.cmd_check(self.ctx, yes=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("htop", self.stub.installed)
        self.assertEqual(self.ctx.load_state()["trials"], [])
        self.assertEqual([p["event"] for p in sent], ["purged"])

    def test_notify_failure_does_not_block_check(self):
        def boom(payload):
            raise RuntimeError("webhook exploded")
        self.ctx.senders = {"webhook": boom}
        conf = self.root / "etc/apt-try.conf"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text("[notify]\n"
                        "webhook_url = https://example.com/a%20b\n")
        self.install_htop()
        apt_try.cmd_install(self.ctx, ["nginx"], no_timer=True)
        self.ctx.now = NOW + 8 * 86400
        rc = apt_try.cmd_check(self.ctx, yes=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("htop", self.stub.installed)
        self.assertNotIn("nginx", self.stub.installed)  # 2nd processed
        self.assertEqual(self.ctx.load_state()["trials"], [])
        self.assertIn("notify", self.err.getvalue())

    # --- v0.4.0 medium bugs #5 #6 #7 #8 #9 #12 ------------------------
    def test_rdepends_excludes_weak_relations(self):
        self.install_htop()
        self.stub.installed.add("myapp")
        self.stub.rdepends["libnl-3-200"] = {"myapp", "htop"}
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        calls = [c for c in self.stub.calls
                 if c[:2] == ["apt-cache", "rdepends"]]
        self.assertTrue(calls)
        for flag in ("--no-recommends", "--no-suggests",
                     "--no-conflicts", "--no-breaks", "--no-replaces",
                     "--no-enhances"):
            self.assertIn(flag, calls[-1])

    def test_dry_run_unknown_package_errors(self):
        self.stub.unknown = {"nosuchpkg"}
        with self.assertRaises(apt_try.AptTryError) as cm:
            apt_try.cmd_install(self.ctx, ["nosuchpkg"], no_timer=True,
                                dry_run=True)
        self.assertIn("Unable to locate package", str(cm.exception))
        self.assertEqual(self.ctx.load_state()["trials"], [])

    def test_install_unknown_package_errors(self):
        self.stub.unknown = {"nosuchpkg"}
        with self.assertRaises(apt_try.AptTryError):
            apt_try.cmd_install(self.ctx, ["nosuchpkg"], no_timer=True)
        self.assertNotIn("nosuchpkg", self.stub.installed)
        self.assertEqual(self.ctx.load_state()["trials"], [])

    def test_foreign_arch_trial_tracked_and_purged(self):
        self.stub.installed.add("wine")  # native arch already present
        self.stub.manual.add("wine")
        rc = apt_try.cmd_install(self.ctx, ["wine:i386"], no_timer=True)
        self.assertEqual(rc, 0)
        t = self.ctx.load_state()["trials"][0]
        self.assertEqual(t["requested"], ["wine:i386"])
        self.assertEqual(t["installed"], ["libwine:i386", "wine:i386"])
        conf = (self.root / "etc/apt/apt.conf.d/99apt-try").read_text()
        self.assertIn('"^wine:i386$";', conf)
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertNotIn("wine:i386", self.stub.installed)
        self.assertNotIn("libwine:i386", self.stub.installed)
        self.assertIn("wine", self.stub.installed)  # native survives

    def test_foreign_arch_manual_protection_and_keep(self):
        apt_try.cmd_install(self.ctx, ["wine:i386"], no_timer=True)
        self.stub.manual.add("wine:i386")  # apt-mark showmanual form
        self.ctx.now = NOW + 8 * 86400
        apt_try.cmd_check(self.ctx, yes=True)
        self.assertIn("wine:i386", self.stub.installed)      # protected
        self.assertIn("libwine:i386", self.stub.installed)   # dep too
        # keep by qualified name on a fresh trial
        apt_try.cmd_install(self.ctx, ["htop"], no_timer=True)
        self.assertEqual(apt_try.cmd_keep(self.ctx, ["htop:amd64"]), 0)
        self.assertIn("htop", self.stub.manual)  # native suffix stripped

    def test_legacy_bare_state_resolves_foreign(self):
        # Pre-0.4.0 state: bare names, package actually foreign-arch.
        self.stub.installed.update({"foo:i386", "libfoo:i386"})
        state = {"version": 1, "trials": [
            {"id": "legacy1", "requested": ["foo"],
             "installed": ["foo", "libfoo"], "created": NOW,
             "deadline": NOW - 1, "days": 7}]}
        self.ctx.save_state(state)
        rc = apt_try.cmd_check(self.ctx, yes=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("foo:i386", self.stub.installed)
        self.assertNotIn("libfoo:i386", self.stub.installed)
        self.assertIn("bash", self.stub.installed)

    def test_arch_parsers(self):
        self.assertEqual(
            apt_try.parse_simulate("Inst foo:i386 (1.0)\n"
                                   "Inst htop:amd64 (1.0)\n",
                                   "Inst", "amd64"),
            ["foo:i386", "htop"])
        meta = apt_try.parse_apt_cache_show(
            "Package: foo\nArchitecture: i386\nEssential: no\n"
            "Priority: optional\nInstalled-Size: 42\n\n"
            "Package: htop\nArchitecture: amd64\nEssential: no\n"
            "Priority: optional\nInstalled-Size: 200\n\n", "amd64")
        self.assertEqual(meta["foo:i386"]["Installed-Size"], "42")
        self.assertEqual(meta["htop"]["Installed-Size"], "200")
        self.assertTrue(apt_try.same_pkg("foo", "foo:i386"))
        self.assertFalse(apt_try.same_pkg("foo:i386", "foo:arm64"))
        self.assertEqual(
            apt_try.resolve_names(["foo"], {"foo:i386", "bash"}),
            ["foo:i386"])

    def test_postinst_restores_trials_on_reinstall(self):
        root = Path(__file__).parent.parent
        postinst = (root / "packaging/postinst").read_text()
        self.assertIn("doctor --fix", postinst)
        self.assertIn("/var/lib/apt-try/state.json", postinst)
        self.assertEqual(postinst,
                         (root / "debian/postinst").read_text())
        self.assertIn("DEBIAN/postinst",
                      (root / "packaging/build-deb.sh").read_text())
        import subprocess
        subprocess.run(["sh", "-n", str(root / "packaging/postinst")],
                       check=True)

    def test_dpkg_audit_refuses_check_and_remove(self):
        self.install_htop()
        self.stub.audit = "The following packages are only half configured"
        # unexpired: check still works (warnings can be sent)
        self.assertEqual(apt_try.cmd_check(self.ctx, yes=True), 0)
        self.assertIn("htop", self.stub.installed)
        # remove refuses
        with self.assertRaises(apt_try.AptTryError):
            apt_try.cmd_remove(self.ctx, "htop", yes=True)
        self.assertIn("htop", self.stub.installed)
        # expired check refuses, trial kept for a later retry
        self.ctx.now = NOW + 8 * 86400
        with self.assertRaises(apt_try.AptTryError):
            apt_try.cmd_check(self.ctx, yes=True)
        self.assertIn("htop", self.stub.installed)
        self.assertEqual(len(self.ctx.load_state()["trials"]), 1)
        # dry-run preview still allowed
        self.assertEqual(apt_try.cmd_check(self.ctx, dry_run=True), 0)

    def test_ci_smoke_has_no_true_masking(self):
        ci = (Path(__file__).parent.parent
              / ".github/workflows/ci.yml").read_text()
        self.assertNotIn("|| true", ci)
        self.assertIn("apt-try install --days 1 --no-timer sl", ci)
        self.assertIn("apt-try remove --yes sl", ci)
        self.assertIn("bash", ci)  # pre-existing survivor assert


    # --- v0.4.1 low bugs #10 #11 -------------------------------------
    def test_failure_unit_percent_escaped_and_doctor_rewrites_stale(self):
        apt_try.cmd_install(self.ctx, ["htop"], no_timer=False)
        unit = self.root / "etc/systemd/system/apt-try-failure.service"
        text = unit.read_text()
        self.assertIn("date -u +%%FT%%TZ", text)
        self.assertNotIn("date -u +%F", text)
        # Simulate a pre-0.4.1 unit already on disk: doctor --fix
        # must rewrite it, not only create missing units.
        unit.write_text(text.replace("%%FT%%TZ", "%FT%TZ"))
        self.assertEqual(apt_try.cmd_doctor(self.ctx), 1)
        self.assertEqual(apt_try.cmd_doctor(self.ctx, fix=True), 0)
        fixed = unit.read_text()
        self.assertIn("date -u +%%FT%%TZ", fixed)
        self.assertNotIn("date -u +%F", fixed)
        self.assertEqual(apt_try.cmd_doctor(self.ctx), 0)

    def test_usage_hint_uses_installed_at_not_created(self):
        self.install_htop()
        trial = self.ctx.load_state()["trials"][0]
        self.assertIn("installed_at", trial)
        # Installation finished an hour after apt-try started; dpkg
        # unpacking may have set atime in between.
        trial["installed_at"] = NOW + 3600
        bindir = self.root / "usr/bin"
        bindir.mkdir(parents=True)
        binary = bindir / "htop"
        binary.write_text("#!/bin/sh\n")
        os.utime(binary, (NOW + 1800, NOW + 1800))
        hints = self.ctx.usage_hints(trial)
        self.assertFalse(any("accessed" in h for h in hints))
        os.utime(binary, (NOW + 7200, NOW + 7200))
        hints = self.ctx.usage_hints(trial)
        self.assertTrue(any("accessed since install finished" in h
                            for h in hints))
        # Legacy state without installed_at falls back to created.
        del trial["installed_at"]
        os.utime(binary, (NOW + 1800, NOW + 1800))
        hints = self.ctx.usage_hints(trial)
        self.assertTrue(any("accessed" in h for h in hints))


if __name__ == "__main__":
    unittest.main()
