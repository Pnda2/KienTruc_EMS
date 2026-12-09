"""M7: guard bench waiver and the root-only unit_failed report."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from zoe_ems.core.local import LocalApi
from zoe_ems.guard.daemon import read_waiver


class WaiverTests(unittest.TestCase):
    def write(self, **fields):
        path = Path(self.temp.name) / "w.json"
        path.write_text(json.dumps(fields))
        return path

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 86400))

    def test_valid_waiver(self):
        path = self.write(reason="bench, no DO3 wiring", host="pi", expires=self.today, by="minh")
        self.assertEqual(read_waiver(path, "pi", time.time())["reason"], "bench, no DO3 wiring")

    def test_rejected_waivers(self):
        far = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 60 * 86400))
        for fields, host in (({"reason": "x", "host": "pi", "expires": self.today}, "pi"),       # no "by"
                             ({"reason": "x", "host": "pi", "expires": self.today, "by": "m"}, "other"),
                             ({"reason": "x", "host": "pi", "expires": "2020-01-01", "by": "m"}, "pi"),
                             ({"reason": "x", "host": "pi", "expires": far, "by": "m"}, "pi"),
                             ({"reason": "x", "host": "pi", "expires": "soon", "by": "m"}, "pi")):
            with self.subTest(fields=fields, host=host):
                self.assertIsNone(read_waiver(self.write(**fields), host, time.time()))
        self.assertIsNone(read_waiver(Path(self.temp.name) / "missing.json", "pi", time.time()))


class UnitFailedTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_root_reports(self):
        audits, seen = [], []
        arbiter = SimpleNamespace(_audit=lambda kind, **d: audits.append((kind, d)))
        local = LocalApi(arbiter, lambda: {})
        local.on_unit_failed = lambda unit, result: seen.append(unit)
        with self.assertRaisesRegex(ValueError, "reserved"):
            await local.dispatch({"action": "unit_failed", "unit": "x"}, 1000)
        with self.assertRaisesRegex(ValueError, "not allowed|reserved"):
            await local.dispatch({"action": "unit_failed", "unit": "x", "origin": "cloud"}, 0)
        await local.dispatch({"action": "unit_failed", "unit": "zoe-ems-web.service", "result": "exit-code"}, 0)
        self.assertEqual(audits, [("unit_failed", {"unit": "zoe-ems-web.service", "result": "exit-code"})])
        self.assertEqual(seen, ["zoe-ems-web.service"])


if __name__ == "__main__":
    unittest.main()
