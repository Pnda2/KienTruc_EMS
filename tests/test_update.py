"""M6: signed package verification and A/B slot switching (no restart)."""
import json
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import make_package  # noqa: E402
from zoe_ems import update  # noqa: E402


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        make_package.keygen(self.dir / "keys")
        self.trust = self.dir / "trust"
        self.trust.mkdir()
        public = self.dir / "keys" / "zoe-sign.pub.pem"
        self.kid = update.key_id(public)
        shutil.copy(public, self.trust / f"{self.kid}.pem")
        self.package = make_package.build("2.0.0", self.dir / "keys" / "zoe-sign.pem", self.dir / "dist")

    @unittest.skipUnless(sys.platform.startswith("linux"), "slots use symlinks (gateway is Linux)")
    def test_valid_package_unpacks_and_switches_slots(self):
        root = self.dir / "opt"
        (root / "zoe_ems").mkdir(parents=True)
        (root / "zoe_ems" / "old.py").write_text("x = 1\n")
        slots = update.Slots(root, self.dir / "state")
        original = update.require_idle
        update.require_idle = lambda: None
        self.addCleanup(setattr, update, "require_idle", original)
        message = update.install(self.package, slots, self.trust, restart=False)
        self.assertIn("slot b", message)
        self.assertEqual(slots.active(), "b")
        self.assertEqual(slots.version("a"), "legacy")
        self.assertTrue((root / "zoe_ems" / "core" / "arbiter.py").exists())
        self.assertIn("slot a", update.rollback(slots, restart=False))
        self.assertEqual(slots.active(), "a")
        self.assertTrue((root / "zoe_ems" / "old.py").exists())

    def test_refuses_untrusted_revoked_tampered_and_old(self):
        with self.assertRaisesRegex(update.UpdateError, "not newer"):
            update.read_package(self.package, self.trust, "2.0.0")
        (self.trust / "revoked").write_text(self.kid + "\n")
        with self.assertRaisesRegex(update.UpdateError, "revoked"):
            update.read_package(self.package, self.trust, None)
        (self.trust / "revoked").unlink()
        empty = self.dir / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(update.UpdateError, "not trusted"):
            update.read_package(self.package, empty, None)
        tampered = self.dir / "tampered.zpkg"
        with tarfile.open(self.package) as source, tarfile.open(tampered, "w") as target:
            for member in source.getmembers():
                data = source.extractfile(member).read()
                if member.name == "manifest.json":
                    manifest = json.loads(data)
                    manifest["version"] = "9.9.9"
                    data = json.dumps(manifest).encode()
                    member.size = len(data)
                import io
                target.addfile(member, io.BytesIO(data))
        with self.assertRaisesRegex(update.UpdateError, "bad signature"):
            update.read_package(tampered, self.trust, None)


if __name__ == "__main__":
    unittest.main()
