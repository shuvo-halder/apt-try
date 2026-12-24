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
DEPS = {"htop": ["libnl-3-200"], "nginx": ["libpcre2-8-0", "nginx-common"]}


class StubRunner:
    def __init__(self, installed=("bash", "coreutils"), manual=("bash",)):
        self.installed = set(installed)
        self.manual = set(manual)
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd[:2] == ["dpkg-query", "-W"]:
            return 0, "".join(f"installed {p}\n"
                              for p in sorted(self.installed)), ""
        if cmd[:2] == ["apt-mark", "showmanual"]:
            return 0, "".join(p + "\n" for p in sorted(self.manual)), ""
        if cmd[:2] == ["apt-mark", "auto"]:
            self.manual -= set(cmd[3:])
            return 0, "", ""
        if cmd[:2] == ["apt-mark", "manual"]:
            self.manual |= set(cmd[3:])
            return 0, "", ""
        if cmd[:2] == ["apt-get", "install"]:
            for p in cmd[4:]:
                self.installed.add(p)
                self.manual.add(p)
                self.installed.update(DEPS.get(p, []))
            return 0, "", ""
        if cmd[:2] == ["apt-get", "purge"]:
            self.installed -= set(cmd[4:])
            self.manual -= set(cmd[4:])
            return 0, "", ""
        if cmd[:2] == ["apt-get", "autoremove"]:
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
        # dependency remains in trial until expiry
        trials = self.ctx.load_state()["trials"]
        self.assertEqual(trials[0]["installed"], ["libnl-3-200"])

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
        self.assertNotIn("libnl-3-200", self.stub.installed)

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


if __name__ == "__main__":
    unittest.main()
