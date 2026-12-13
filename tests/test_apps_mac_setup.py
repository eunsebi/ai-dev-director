import importlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core import apps_mac_setup
from core.apps_mac_exchange import MacTestPending, read_json, verify_remote, write_json
from core.apps_mac_runner import TrialRunner

mac = importlib.import_module("deploy.apps-director.mac_test")
register = importlib.import_module("deploy.apps-director.register_project")

SOURCE = ["Package.swift", "Sources/*", "Tests/*"]
TEMPLATES = {"ios": {"command": ["/usr/bin/xcrun", "swift", "test"], "timeout": 600}}


class MacSetupTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name)
        self.mailbox = self.path / "mailbox"
        self.mailbox.mkdir()
        self.config = self.path / "config.json"
        write_json(self.config, {"apps": {"fixture": {"source": ["a"], "command": ["/bin/true"]}},
                                 "setup_templates": TEMPLATES})
        self.trial = TrialRunner("https://fixture.invalid", "mock", self.path / "ledger.sqlite3")
        self.call = lambda message: mac.mailbox_call(self.mailbox, message)

    def tearDown(self):
        self.temporary.cleanup()

    def publish(self):
        with self.assertRaises(apps_mac_setup.SetupPending) as pending:
            apps_mac_setup.ensure(self.mailbox, "new-app", "ios", SOURCE)
        self.assertIn("맥 사용 결재 대기 (new-app 맥 시험 설정", str(pending.exception))
        return read_json(self.mailbox / ".apps-mac-setup" / "new-app.json")

    def receive(self, manifest, reply):
        with patch.object(self.trial, "post", return_value=reply) as post:
            decision = mac.receive_one(manifest, read_json(self.config)["apps"], self.path, self.trial, self.call,
                                       (self.config, TEMPLATES))
        return decision, post

    def test_summary_states_reason_and_mac_app(self):
        text = apps_mac_setup.summary("new-app", "ios")
        self.assertTrue(text.startswith("new-app · "))
        self.assertIn("이유:", text)
        self.assertIn("사용하는 맥 앱: Xcode", text)
        self.assertLessEqual(len(text), 500)
        self.assertIn("Android Studio", apps_mac_setup.summary("new-app", "android"))
        for app, platform in (("apps-mac-setup", "ios"), ("New", "ios"), ("new-app", "web")):
            with self.assertRaises(ValueError):
                apps_mac_setup.summary(app, platform)

    def test_one_approval_adds_entry_then_tests_proceed(self):
        manifest = self.publish()
        self.assertEqual(manifest["app"], "apps-mac-setup")
        self.assertEqual(manifest["stage"], "setup")
        # The same request is reused while it waits.
        self.assertEqual(self.publish()["request"], manifest["request"])
        self.assertEqual(len(self.call({"action": "list"})), 1)
        decision, post = self.receive(manifest, {**manifest, "decision": "wait"})
        self.assertEqual(decision, "wait")
        registered = post.call_args_list[0].args
        self.assertEqual(registered[0], "request")
        self.assertEqual(registered[1]["changeSummary"], manifest["changeSummary"])
        self.assertEqual(registered[1]["sourceSha256"], manifest["sourceSha256"])
        self.assertNotIn("new-app", read_json(self.config)["apps"])
        approved = {**manifest, "decision": "run", "authorization": "discord", "approvedAt": manifest["expiresAt"]}
        self.assertEqual(self.receive(manifest, approved)[0], "run")
        entry = read_json(self.config)["apps"]["new-app"]
        self.assertEqual(entry, {"source": SOURCE, "command": ["/usr/bin/xcrun", "swift", "test"],
                                 "timeout": 600, "setup": "apps-mac-setup"})
        self.assertEqual(read_json(self.config)["apps"]["fixture"]["command"], ["/bin/true"])
        self.assertEqual(read_json(self.mailbox / manifest["request"] / "result.json")["status"], "passed")
        self.assertEqual(apps_mac_setup.ensure(self.mailbox, "new-app", "ios", SOURCE)["request"], manifest["request"])

    def test_refusal_and_operator_entry_stop_with_visible_reason(self):
        manifest = self.publish()
        self.assertEqual(self.receive(manifest, {**manifest, "decision": "hold"})[0], "hold")
        with self.assertRaises(apps_mac_setup.SetupPending) as pending:
            apps_mac_setup.ensure(self.mailbox, "new-app", "ios", SOURCE)
        self.assertIn("맥 사용 결재 거절", str(pending.exception))
        self.assertNotIn("new-app", read_json(self.config)["apps"])

        config = read_json(self.config)
        config["apps"]["other-app"] = {"source": ["x"], "command": ["/bin/echo"]}
        write_json(self.config, config)
        with self.assertRaises(apps_mac_setup.SetupPending):
            apps_mac_setup.ensure(self.mailbox, "other-app", "ios", SOURCE)
        other = read_json(self.mailbox / ".apps-mac-setup" / "other-app.json")
        approved = {**other, "decision": "run", "authorization": "discord", "approvedAt": other["expiresAt"]}
        self.assertEqual(self.receive(other, approved)[0], "run")
        self.assertEqual(read_json(self.config)["apps"]["other-app"]["command"], ["/bin/echo"])
        with self.assertRaises(apps_mac_setup.SetupPending) as pending:
            apps_mac_setup.ensure(self.mailbox, "other-app", "ios", SOURCE)
        self.assertIn("반영 실패", str(pending.exception))

    def test_mac_rejects_mismatched_description_or_missing_template(self):
        manifest = self.publish()
        forged = dict(manifest, changeSummary="new-app · run anything")
        with self.assertRaises(ValueError):
            self.receive(forged, {"decision": "wait"})
        with self.assertRaises(ValueError), patch.object(self.trial, "post") as post:
            mac.receive_one(manifest, {}, self.path, self.trial, self.call, (self.config, {"android": {}}))
        post.assert_not_called()
        self.assertEqual(mac.receive_one(manifest, {}, self.path, self.trial, self.call), "unregistered")

    def test_expired_request_is_replaced(self):
        manifest = self.publish()
        later = datetime.now(timezone.utc) + timedelta(hours=25)
        with self.assertRaises(apps_mac_setup.SetupPending):
            apps_mac_setup.ensure(self.mailbox, "new-app", "ios", SOURCE, now=later)
        renewed = read_json(self.mailbox / ".apps-mac-setup" / "new-app.json")
        self.assertNotEqual(renewed["request"], manifest["request"])
        self.assertTrue((self.mailbox / manifest["request"] / "superseded").exists())

    def test_tick_lists_setup_only_with_templates(self):
        self.publish()
        seen = []
        config = {**read_json(self.config), "state": str(self.path)}
        self.path.chmod(0o700)
        with patch.object(mac, "approval_settings", side_effect=lambda c: seen.append(1) or ("https://x", "t")), \
                patch.object(mac, "TrialRunner"), patch.object(mac, "receive_one", return_value="wait") as one:
            mac.tick({**config, "setup_templates": {}}, mailbox_transport=self.call, config_path=self.config)
            one.assert_not_called()
            mac.tick(config, mailbox_transport=self.call, config_path=self.config)
            self.assertEqual(one.call_args.args[5], (self.config, TEMPLATES))

    def test_verify_remote_waits_for_setup_of_templated_apps(self):
        projects = self.path / "projects.json"
        entry = register.with_template({"name": "new-app", "path": "/projects/new-app"})
        self.assertEqual(entry["mac_platform"], "ios")
        json.dump({"new-app": entry, "manual-app": {"name": "manual-app"}}, projects.open("w"))
        with patch("core.discord_intake.projects_file", return_value=projects):
            with self.assertRaises(MacTestPending) as pending:
                verify_remote(self.mailbox, "new-app", "baseline", self.path, entry["mac_source"], self.path)
            self.assertIn("맥 사용 결재 대기", str(pending.exception))
            with patch("core.apps_mac_exchange.publish", side_effect=ValueError("reached")):
                with self.assertRaises(MacTestPending) as pending:
                    verify_remote(self.mailbox, "manual-app", "baseline", self.path, ["a"], self.path)
            self.assertIn("ValueError", str(pending.exception))
            self.assertFalse((self.mailbox / ".apps-mac-setup" / "manual-app.json").exists())


    def test_empty_baseline_still_waits_for_setup_and_changed_source_still_runs_mac_test(self):
        projects = self.path / "projects.json"
        entry = register.with_template({"name": "new-app", "path": "/projects/new-app"})
        write_json(projects, {"new-app": entry})
        args = (self.mailbox, "new-app", "baseline", self.path, entry["mac_source"], self.path)
        with patch("core.discord_intake.projects_file", return_value=projects):
            with self.assertRaisesRegex(MacTestPending, "맥 사용 결재 대기"):
                verify_remote(*args, empty_baseline=True)
            with patch.object(apps_mac_setup, "ensure"), \
                    patch("core.apps_mac_exchange.publish", side_effect=ValueError("reached")) as publish:
                result = verify_remote(*args, empty_baseline=True)
                self.assertTrue(result["passed"])
                self.assertFalse(result["test"]["executed"])
                self.assertEqual(result["test_counts"]["total"], 0)
                publish.assert_not_called()
                with self.assertRaisesRegex(MacTestPending, "ValueError"):
                    verify_remote(self.mailbox, "new-app", "changed", *args[3:])
                publish.assert_called_once()


if __name__ == "__main__":
    unittest.main()


def test_app_scope_follows_approved_sources_across_missions(tmp_path):
    import pytest
    first, second = "MSN-261214020101-1234ABCD", "MSN-261215020101-1234ABCD"
    with pytest.raises(apps_mac_setup.SetupPending):
        apps_mac_setup.ensure(tmp_path, "sample", "ios", SOURCE, mission=first)
    state = tmp_path / ".apps-mac-setup/sample-scope.json"
    manifest = read_json(state)
    assert apps_mac_setup.target(manifest, TEMPLATES) == ("sample", "ios")
    proof = {k:manifest[k] for k in ("app", "request", "sourceSha256")}
    proof.update(status="passed", approvedAt=datetime.now(timezone.utc).isoformat(), passed=1, failed=0)
    write_json(tmp_path / manifest["request"] / "result.json", proof)
    grant = apps_mac_setup.ensure(tmp_path, "sample", "ios", SOURCE,
                                  now=datetime.now(timezone.utc)+timedelta(days=2), mission=second)
    assert grant == manifest
    with pytest.raises(apps_mac_setup.SetupPending):
        apps_mac_setup.ensure(tmp_path, "sample", "ios", SOURCE+["Assets/*"], mission=second)
    assert read_json(state)["policy"] != manifest["policy"]
