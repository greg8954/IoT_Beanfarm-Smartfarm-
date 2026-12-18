"""Unit tests with a synthetic site, ephemeral signing key and simulated clock."""

import base64
from contextlib import redirect_stdout
import io
import ipaddress
import json
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import root_link as root


class RootLinkTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.start_patch(root.dashboard_link, "PAGE", "https://farm.example.test/")
        self.identity = self.start_patch(
            root.dashboard_link, "identity", return_value=(self.key, {}, "mock")
        )
        self.https = self.start_patch(root.http.client, "HTTPSConnection")
        self.conn = self.https.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"ok":true}'

    def start_patch(self, obj, name, *args, **kwargs):
        p = patch.object(obj, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_signed_post_contract(self):
        with patch.object(root.time, "time", return_value=1800000000.75):
            root.publish(self.key, "192.168.21.3")
        self.https.assert_called_once_with("farm.example.test", None, timeout=5)
        args, kwargs = self.conn.request.call_args
        self.assertEqual(args, ("POST", "/api/lan"))
        self.assertEqual(kwargs["headers"], {"Content-Type": "application/json"})
        message = json.loads(kwargs["body"])
        self.assertEqual(set(message), {"payload", "signature"})
        self.assertEqual(message["payload"], "bean-lan-v1|192.168.21.3|1800000000")
        signature = base64.b64decode(message["signature"], validate=True)
        self.key.public_key().verify(signature, message["payload"].encode("ascii"))
        self.conn.close.assert_called_once()

    def test_invalid_targets_never_connect(self):
        for ip in (
            "127.0.0.1",
            "169.254.5.9",
            "172.32.1.2",
            "203.0.113.4",
            "::1",
            "10.0.0.1|0",
        ):
            with self.assertRaises(ValueError):
                root.publish(self.key, ip)
        with patch.object(root.dashboard_link, "PAGE", "http://farm.example.test/"):
            with self.assertRaises(ValueError):
                root.publish(self.key, "10.30.2.1")
        self.https.assert_not_called()

    def test_reject_bad_status_or_ack(self):
        for status, data in [
            (201, b'{"ok":true}'),
            (302, b'{"ok":true}'),
            (503, b""),
            (200, b'{"ok":1}'),
            (200, b'{"ok":false}'),
            (200, b"{}"),
            (200, b"not json"),
            (200, b"null"),
            (200, b'{"ok":true,"x":1}'),
            (200, b'{"ok":true}' + b" " * 4096),
        ]:
            self.response.status, self.response.read.return_value = status, data
            self.conn.close.reset_mock()
            with self.assertRaises((RuntimeError, ValueError)):
                root.publish(self.key, "172.18.3.4")
            self.conn.close.assert_called_once()

    def test_disconnect_closes_request(self):
        self.conn.request.side_effect = OSError("mock disconnect")
        with self.assertRaises(OSError):
            root.publish(self.key, "10.0.0.7")
        self.conn.close.assert_called_once()

    def simulate(self, ticks, address, failures=()):
        timeline = iter(ticks)
        now = next(timeline)
        attempts = []
        logs = io.StringIO()

        def current():
            ip = address(now)
            return ipaddress.IPv4Interface(ip) if ip else None

        def tick(delay):
            nonlocal now
            self.assertEqual(delay, 5)
            now = next(timeline)

        def send(key, ip):
            self.assertIs(key, self.key)
            attempts.append((now, ip))
            if now in failures:
                raise OSError("mock-secret " + ip)

        with (
            patch.object(root, "publish", send),
            patch.object(root.time, "sleep", tick),
            patch.object(root.time, "monotonic", lambda: now),
            redirect_stdout(logs),
            self.assertRaises(StopIteration),
        ):
            root.run(current)
        self.assertNotIn("mock-secret", logs.getvalue())
        for _, ip in attempts:
            self.assertNotIn(ip, logs.getvalue())
        return attempts, logs.getvalue().splitlines()

    def test_heartbeat_change_disconnect_and_reconnect(self):
        first, second = "172.17.1.2", "10.30.9.2"

        def address(t):
            if t in (0, 135):
                return None
            return first if t < 130 else second

        attempts, _ = self.simulate(range(0, 146, 5), address)
        self.assertEqual(attempts, [(5, first), (125, first), (130, second), (140, second)])
        self.identity.assert_called_once_with()

    def test_failure_backoff_cap_and_recovery(self):
        attempts, logs = self.simulate(
            range(0, 311, 5), lambda t: "10.20.30.4", failures=(0, 10, 30, 70, 130)
        )
        self.assertEqual([t for t, _ in attempts], [0, 10, 30, 70, 130, 190, 310])
        self.assertEqual(len(logs), 2)

    def test_change_interrupts_backoff(self):
        attempts, _ = self.simulate(
            range(0, 26, 5),
            lambda t: "10.0.0.1" if t < 15 else "10.0.0.2",
            failures=(0, 10, 15),
        )
        self.assertEqual([t for t, _ in attempts], [0, 10, 15, 25])

    def test_missing_key_retries_without_logging_it(self):
        self.identity.side_effect = [FileNotFoundError("mock-secret"), (self.key, {}, "mock")]
        attempts, _ = self.simulate(range(0, 16, 5), lambda t: "192.168.2.6")
        self.assertEqual(attempts, [(10, "192.168.2.6")])


if __name__ == "__main__":
    unittest.main()
