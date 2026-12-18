import json
import unittest
from unittest.mock import patch
from datetime import datetime, timezone, timedelta
import app
from public_gateway import public_json


class Control(unittest.TestCase):
    def setUp(self):
        offline = patch.object(
            app, "urlopen", side_effect=AssertionError("network access in unit test")
        )
        offline.start()
        self.addCleanup(offline.stop)
        app.pending.clear()
        self.sample = dict(
            device="bean-01",
            simulated=False,  # 시각을 소수점 아래에서 반올림해도 미래로 판정되지 않도록 최근 측정을 1초 전으로 둔다.
            receivedAt=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
            bootId="a",
            seq=1,
            sensors=dict(waterOk=True, soilRaw=750, humidityPct=50, temperatureC=29),
        )
        self.ack = dict(
            v=1,
            type="ack",
            id="example",
            status="applied",
            reason="ok",
            origin="uno",
            receivedAt=self.sample["receivedAt"],
            bootId="a",
            simulated=False,
            outputs=dict(pump=False, fan=True, led=True),
        )
        app.last_water = -1000
        app.mode = "auto"
        app.last_sample = None

    def test_automatic_pulse_and_duplicate(self):
        with (
            patch.object(
                app,
                "latest",
                side_effect=lambda name: self.sample if name == "telemetry" else {},
            ),
            patch.object(app, "mob") as write,
        ):
            app.tick()
            count = write.call_count
            self.assertEqual(count, 3)
            app.tick()
            self.assertEqual(write.call_count, count)
            with self.assertRaises(ValueError):
                app.command("pump", True, self.sample)

    def test_manual_water_guard(self):
        for water in (False, None):
            self.sample["sensors"]["waterOk"] = water
            with self.assertRaises(ValueError):
                app.command("pump", True, self.sample)

    def test_stale_and_simulated(self):
        self.sample["simulated"] = True
        self.assertFalse(app.fresh(self.sample))
        self.sample.update(simulated=False, receivedAt="2000-01-01T00:00:00+00:00")
        self.assertFalse(app.fresh(self.sample))
        self.sample["receivedAt"] = datetime.now().isoformat()
        self.assertFalse(app.fresh(self.sample))

    def test_current_session_and_simulated_isolation(self):
        self.assertEqual(app.session_ack(self.sample, self.ack), self.ack)
        for change in (
            dict(bootId="b"),
            dict(simulated=True),
            dict(origin="fake-uno"),
            dict(device="bean-02"),
            dict(id=[]),
            dict(sensorsEnabled="bad"),
        ):
            with self.subTest(change=change):
                self.assertEqual(app.session_ack(self.sample, dict(self.ack, **change)), {})
        mock = dict(self.ack, simulated=True, origin="fake-uno")
        self.assertEqual(app.session_ack(dict(self.sample, simulated=True), mock), mock)

    def test_old_fan_on_does_not_suppress_new_command(self):
        self.sample["sensors"]["soilRaw"] = 420
        for boot, expected in [("a", False), ("b", True)]:
            self.sample["bootId"] = boot
            with (
                patch.object(app, "latest", side_effect=[self.sample, self.ack]),
                patch.object(app, "mob") as write,
            ):
                app.tick()
            targets = [
                json.loads(c.args[1]["m2m:cin"]["con"])["target"] for c in write.call_args_list
            ]
            self.assertEqual("fan" in targets, expected)

    def test_legacy_v4_must_match_pending_command_and_session(self):
        with patch.object(app, "mob"):
            cmd = app.command("sensor.air", False, self.sample)
        old = dict(self.ack, id=cmd["id"])
        del old["bootId"]
        self.assertEqual(app.session_ack(self.sample, old), old)
        self.assertFalse(app.session_ack(self.sample, dict(old, id="other")))
        self.assertFalse(app.session_ack(dict(self.sample, bootId="b"), old))
        with patch.object(app, "latest", side_effect=[dict(self.sample, bootId="b"), old]):
            state = app.dashboard_state()
        self.assertEqual((state["commands"], state["replies"], state["ack"]), ({}, {}, {}))

    def test_disconnected_pi_and_missing_pulse_end_have_no_confirmed_pump(self):
        error = dict(self.ack, origin="pi", status="rejected", reason="uno-unavailable")
        self.assertIsNone(app.session_ack(self.sample, error)["outputs"])
        old = (datetime.now(timezone.utc) - timedelta(seconds=4)).isoformat()
        pulse = dict(self.ack, receivedAt=old, outputs=dict(pump=True, fan=True, led=False))
        self.assertEqual(
            app.session_ack(self.sample, pulse)["outputs"], dict(pump=None, fan=True, led=False)
        )
        self.assertTrue(pulse["outputs"]["pump"])

    def test_usb_disconnect_shows_reason_only_for_current_request(self):
        with patch.object(app, "mob"):
            command = app.command("pump", False, self.sample)
        failure = dict(
            self.ack,
            id=command["id"],
            bootId="usb-reset",
            origin="pi",
            status="rejected",
            reason="uno-unavailable",
        )
        with patch.object(app, "latest", side_effect=[self.sample, failure]):
            state = app.dashboard_state()
        self.assertFalse(state["ack"])
        self.assertEqual(
            state["replies"]["pump"],
            {"id": command["id"], "status": "rejected", "reason": "uno-unavailable"},
        )

    def test_water_stop_blocks_pump_before_next_telemetry(self):
        with patch.object(app, "mob") as write:
            app.command("sensor.water", False, self.sample)
            with self.assertRaises(ValueError):
                app.command("pump", True, self.sample)
            self.assertEqual(write.call_count, 1)
        app.pending.clear()
        stopped = dict(self.ack, sensorsEnabled=dict(water=False))
        with self.assertRaises(ValueError):
            app.command("pump", True, self.sample, stopped)
        with (
            patch.object(app, "latest", side_effect=[self.sample, stopped]),
            patch.object(app, "mob"),
        ):
            app.tick()
        self.assertNotIn("pump", app.pending)

    def test_batched_acknowledgements_keep_id_and_pulse_end(self):
        with patch.object(app, "mob"):
            pump = app.command("pump", True, self.sample)
        pulse = dict(self.ack, id=pump["id"], outputs=dict(pump=True, fan=True, led=False))
        with patch.object(app, "latest", side_effect=[self.sample, pulse]):
            self.assertTrue(app.dashboard_state()["ack"]["outputs"]["pump"])
        with patch.object(app, "mob"):
            air = app.command("sensor.air", False, self.sample)
            led = app.command("led", False, self.sample)
        end = dict(self.ack, id=pump["id"], reason="pulse-end")
        last = dict(self.ack, id=led["id"], outputs=dict(pump=False, fan=True, led=False))
        rows = [
            dict(rn="4-05", con=dict(end, bootId="another", reason="invalid")),
            dict(rn="4-04", con=json.dumps(end)),
            dict(rn="4-03", con="not JSON"),
            dict(rn="4-02", con=dict(self.ack, id=air["id"])),
            dict(rn="4-01", con=pulse),
        ]
        with (
            patch.object(app, "latest", side_effect=[self.sample, last, self.sample, last]),
            patch.object(app, "mob", return_value={"m2m:rsp": {"m2m:cin": rows}}) as lookup,
        ):
            state = app.dashboard_state()
            self.assertEqual(state, app.dashboard_state())
            lookup.assert_called_once()
            self.assertTrue(
                lookup.call_args.args[0].startswith("/acknowledgements?fu=2&rcn=4&ty=4&cra=")
            )
        self.assertEqual(state["replies"]["pump"]["reason"], "pulse-end")
        self.assertEqual(state["replies"]["sensor.air"]["id"], air["id"])
        self.assertEqual(state["replies"]["led"]["id"], led["id"])
        self.assertEqual(state["ack"], last)
        visible = public_json("/api/state", state)
        self.assertEqual(visible["commands"]["sensor.air"]["id"], air["id"])
        self.assertNotIn("replies", visible)
        self.assertNotIn("bootId", visible["ack"])

    def test_optional_history_error_preserves_latest(self):
        with patch.object(app, "mob"):
            app.command("sensor.water", False, self.sample)
        with (
            patch.object(app, "latest", side_effect=[self.sample, self.ack]),
            patch.object(app, "mob", side_effect=OSError),
        ):
            state = app.dashboard_state()
        self.assertEqual(state["ack"], self.ack)
        self.assertEqual(state["replies"], {})


if __name__ == "__main__":
    unittest.main()
