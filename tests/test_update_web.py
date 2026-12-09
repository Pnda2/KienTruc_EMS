"""Tab "Cập nhật": Core authorization (UpdateApi) and the root helper (update.apply_request)."""
import asyncio
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from zoe_ems import update  # noqa: E402
from zoe_ems.core.updateapi import UpdateApi  # noqa: E402

ROLES = {"viewer": 0, "operator": 1, "engineer": 2, "admin": 3}
SESSIONS = {"tv": ("victor", "viewer"), "te": ("alice", "engineer"), "ta": ("admin", "admin")}


def check(token, minimum):
    if token not in SESSIONS:
        raise ValueError("login required")
    name, role = SESSIONS[token]
    if ROLES[role] < ROLES[minimum]:
        raise ValueError(f"role {minimum} or higher required")
    return name, role


class UpdateApiTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        self.audits, self.idle = [], True
        self.api = UpdateApi(self.dir / "db", check, lambda kind, **f: self.audits.append((kind, f)),
                             lambda: self.idle, slots_root=self.dir / "opt", state_file=self.dir / "state.json",
                             trust=self.dir / "trust")

    def call(self, action, **request):
        return asyncio.run(self.api.handle(action, request))

    def test_roles_idle_and_single_request(self):
        self.assertIsNone(self.call("update_status", token="tv")["pending"])
        stage = {"sha256": "a" * 64, "size": 10}
        with self.assertRaisesRegex(ValueError, "admin"):
            self.call("update_stage", token="te", **stage)
        self.idle = False
        with self.assertRaisesRegex(ValueError, "stopped"):
            self.call("update_begin", token="ta")
        self.idle = True
        with self.assertRaisesRegex(ValueError, "sha256"):
            self.call("update_stage", token="ta", sha256="x", size=10)
        self.call("update_stage", token="ta", **stage)
        request = json.loads((self.dir / "db" / "update-apply" / "request.json").read_text())
        self.assertEqual((request["action"], request["sha256"], request["by"]), ("install", "a" * 64, "admin"))
        self.assertEqual(self.audits[-1][0], "update_requested")
        with self.assertRaisesRegex(ValueError, "already in progress"):
            self.call("update_stage", token="ta", **stage)
        self.assertEqual(self.call("update_status", token="tv")["pending"]["action"], "install")

    def test_rollback_needs_other_slot_and_result_audited_once(self):
        with self.assertRaisesRegex(ValueError, "no other slot"):
            self.call("update_rollback", token="ta")
        apply = self.dir / "db" / "update-apply"
        apply.mkdir(parents=True)
        (apply / "result.json").write_text(json.dumps({"ok": False, "action": "install", "message": "bad", "utc": 1}))
        self.api.poll_result()
        self.api.poll_result()
        self.assertEqual([kind for kind, _ in self.audits], ["update_result"])


class ApplyRequestTests(unittest.TestCase):
    def test_hash_mismatch_refused_and_cleaned_up(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            apply, upload = root / "apply", root / "upload.zpkg"
            apply.mkdir()
            upload.write_bytes(b"package")
            (apply / "request.json").write_text(json.dumps({"action": "install", "sha256": "0" * 64, "size": 7,
                                                            "by": "admin"}))
            result = update.apply_request(update.Slots(root / "opt", root / "state"), apply, upload, root / "trust",
                                          restart=False)
            self.assertFalse(result["ok"])
            self.assertIn("does not match", result["message"])
            self.assertFalse((apply / "request.json").exists())
            self.assertFalse(upload.exists())
            self.assertEqual(json.loads((apply / "result.json").read_text())["by"], "admin")

    def test_install_called_with_matching_upload(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            apply, upload = root / "apply", root / "upload.zpkg"
            apply.mkdir()
            upload.write_bytes(b"package")
            sha = hashlib.sha256(b"package").hexdigest()
            (apply / "request.json").write_text(json.dumps({"action": "install", "sha256": sha, "size": 7}))
            with mock.patch.object(update, "install", return_value="installed 2.0.0 in slot b") as install:
                result = update.apply_request(update.Slots(root / "opt", root / "state"), apply, upload,
                                              root / "trust", restart=False)
            self.assertTrue(result["ok"], result)
            install.assert_called_once()


if __name__ == "__main__":
    unittest.main()
