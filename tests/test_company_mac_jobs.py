import base64
import importlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.apps_mac_runner import TrialRunner
from core.company_mac_jobs import CAPTURE, RENDER, publish

mac = importlib.import_module("deploy.apps-director.mac_test")
collector = importlib.import_module("deploy.apps-director.company_mac_tick")
video = b"\x00\x00\x00\x14ftypfixture-only"


class CompanyMacTest(unittest.TestCase):
    def test_request_is_registered_before_mac_and_requires_discord(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            mailbox = path / "mailbox"
            mailbox.mkdir()
            nas = Mock()
            state = path / "capture.json"
            manifest = publish(mailbox, state, nas, CAPTURE, "C-006", b"")
            self.assertTrue(nas.request.call_args.kwargs["company"])
            self.assertIn("예상 2분", manifest["changeSummary"])
            self.assertIn("맥이 꺼져", manifest["changeSummary"])
            self.assertEqual(publish(mailbox, state, nas, CAPTURE, "C-006", b""), manifest)
            nas.request.assert_called_once()
            with self.assertRaises(ValueError):
                publish(mailbox, state, nas, RENDER, "C-006", video)
            with self.assertRaises(KeyError):
                publish(mailbox, state, nas, "run-shell", "C-006", b"")
            trial = TrialRunner("https://fixture.invalid", "mock", path / "ledger.sqlite3")
            call = lambda message: mac.mailbox_call(mailbox, message)
            apps = {CAPTURE: {}}
            self.assertEqual(mac.receive_one(manifest, {}, path, trial, call), "unregistered")
            with patch.object(trial, "post") as post, patch.object(mac, "execute_company") as run:
                post.return_value = {**manifest, "decision": "wait"}
                self.assertEqual(mac.receive_one(manifest, apps, path, trial, call), "wait")
                self.assertFalse(post.call_args.args[1]["idle"])
                post.return_value = {**manifest, "decision": "run", "authorization": "idle"}
                self.assertEqual(mac.receive_one(manifest, apps, path, trial, call), "invalid")
                run.assert_not_called()
                post.return_value.update(authorization="discord", approvedAt=manifest["expiresAt"])
                run.return_value = {"status": "passed", "passed": 1, "artifact": base64.b64encode(video).decode()}
                self.assertEqual(mac.receive_one(manifest, apps, path, trial, call), "run")
                self.assertEqual(mac.receive_one(manifest, apps, path, trial, call), "uploaded")
                run.assert_called_once()
                self.assertEqual(call({"action": "list"}), [])
                mission = path / "C-006-fixture"
                (mission / "편집").mkdir(parents=True)
                state.rename(path / f"C-006-{CAPTURE}.json")
                args = SimpleNamespace(kind=CAPTURE, mission="C-006", mission_dir=mission,
                                       state=path, mailbox=mailbox, request=False)
                self.assertEqual(collector.tick(args), "passed")
                self.assertEqual(collector.tick(args), "passed")
                self.assertEqual((mission / "편집" / "맥-촬영.mov").read_bytes(), video)

    def test_refusal_persists_without_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            mailbox = path / "mailbox"
            mailbox.mkdir()
            manifest = publish(mailbox, path / "queue.json", Mock(), RENDER, "C-005", video)
            trial = TrialRunner("https://fixture.invalid", "mock", path / "ledger.sqlite3")
            call = lambda message: mac.mailbox_call(mailbox, message)
            with patch.object(trial, "post", return_value={"decision": "hold"}), patch.object(mac, "execute_company") as run:
                self.assertEqual(mac.receive_one(manifest, {RENDER: {}}, path, trial, call), "hold")
                run.assert_not_called()
                self.assertEqual(call({"action": "list"}), [])
