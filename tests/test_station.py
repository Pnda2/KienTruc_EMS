"""M4: ems-station allocation."""
import unittest

from zoe_ems.station import Gateway, Share, Virtual, allocate, lease_id


def cab(name, soc, limit=30000, available=True):
    return Share(name, available, soc, 10, 90, limit, limit)


class AllocateTests(unittest.TestCase):
    def test_discharge_weighted_by_soc_headroom(self):
        plan, unmet = allocate(30000, [cab("a", 50), cab("b", 30)])  # headroom 40 : 20
        self.assertEqual(plan, {"a": 20000, "b": 10000})
        self.assertEqual(unmet, 0)

    def test_charge_goes_mostly_to_the_emptiest(self):
        plan, _ = allocate(-30000, [cab("a", 70), cab("b", 30)])  # room 20 : 60
        self.assertEqual(plan, {"a": -7500, "b": -22500})

    def test_clamp_and_redistribute(self):
        plan, unmet = allocate(50000, [cab("a", 90, 20000), cab("b", 20, 40000)])
        self.assertEqual(plan, {"a": 20000, "b": 30000})
        self.assertEqual(unmet, 0)

    def test_unavailable_empty_and_unmet(self):
        plan, unmet = allocate(70000, [cab("a", 50), cab("b", 50, available=False), cab("c", 10), cab("d", 60, 20000)])
        self.assertEqual(plan, {"a": 30000, "b": 0, "c": 0, "d": 20000})
        self.assertEqual(unmet, 20000)
        self.assertEqual(allocate(-5000, [cab("a", 95)]), ({"a": 0}, -5000))
        self.assertEqual(allocate(0, [cab("a", 50)]), ({"a": 0}, 0))

    def test_sum_is_exact_without_limits(self):
        plan, unmet = allocate(33333, [cab("a", 41), cab("b", 77), cab("c", 23)])
        self.assertLessEqual(abs(sum(plan.values()) - 33333), 2)
        self.assertEqual(unmet, 0)


class VirtualTests(unittest.IsolatedAsyncioTestCase):
    async def test_soc_integrates(self):
        cabinet = Virtual("v", 30000, soc=50, capacity_wh=2000)
        await cabinet.apply(36000, 3, 10)  # 100 Wh = 5 %
        self.assertAlmostEqual(cabinet.soc, 45.0)



class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_yields_when_another_master_holds_the_lease(self):
        sent = []
        status = {"mode": "REMOTE", "enabled": True, "lease_source": None, "lease_id": None, "soc": 50}

        async def command(action, **fields):
            sent.append(action)
            if action == "status":
                return {"ok": True, "status": dict(status)}
            if action == "grant":
                status.update(lease_source="REMOTE", lease_id=lease_id("mine"))
                return {"ok": True, "lease": "mine", "renewed": False}
            return {"ok": True}
        gateway = Gateway("tu1", "bench")
        gateway.command = command
        await gateway.refresh()
        self.assertEqual((gateway.lease, sent), ("mine", ["status", "grant"]))
        status.update(lease_id=lease_id("cloud"))  # the cloud took the REMOTE lease
        gateway.lease_renew_at = 0  # renewal due
        await gateway.refresh()
        self.assertIsNone(gateway.lease)
        self.assertIn("không cướp", gateway.note)
        self.assertEqual(sent, ["status", "grant", "status"])  # no grant: never takes it back
        self.assertFalse(gateway.share().available)


if __name__ == "__main__":
    unittest.main()
