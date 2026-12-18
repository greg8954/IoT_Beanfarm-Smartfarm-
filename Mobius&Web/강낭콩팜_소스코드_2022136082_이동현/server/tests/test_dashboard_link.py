"""Offline checks for the fixed URL. Uses disposable signing keys only."""

import hashlib
import base64
import ipaddress
import secrets
import unittest
from unittest.mock import patch

from bean_address import select_address
import dashboard_link
import registry_publish as registry


class DashboardLinkTests(unittest.TestCase):
    def test_query_invitation_preserves_v1_feed(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.exceptions import InvalidTag

        seed = secrets.token_bytes(32)
        legacy = dashboard_link.web_identity(seed)[2].split("#")[1]
        invitation = dashboard_link.share_url(seed)
        self.assertEqual(invitation, dashboard_link.share_url(seed))
        self.assertNotIn("#", invitation)
        self.assertNotIn(legacy, invitation)
        key = bytes.fromhex(invitation.split("?join=")[1])
        wrapped = base64.b64decode(dashboard_link.invitation_box(seed))
        self.assertEqual(
            AESGCM(key).decrypt(wrapped[:12], wrapped[12:], b"bean-invite-v2").decode(), legacy
        )
        with self.assertRaises(InvalidTag):
            AESGCM(bytes(16)).decrypt(wrapped[:12], wrapped[12:], b"bean-invite-v2")

    def test_same_link_survives_address_changes_and_restart(self):
        seed = secrets.token_bytes(32)
        key, config, first = dashboard_link.web_identity(seed)
        key2, config2, second = dashboard_link.web_identity(seed)
        self.assertEqual(first, second)
        self.assertEqual(config, config2)
        self.assertRegex(first.split("#")[1], r"^[a-zA-Z0-9_-]{22}$")
        old = registry.encode_address(key, config, "172.20.10.25", 1100)
        new = registry.encode_address(key2, config2, "192.168.12.7", 1105)
        self.assertEqual(select_address([old, new, old], config, 1110), "192.168.12.7")

    def test_installations_are_isolated(self):
        key, config, _ = dashboard_link.web_identity(secrets.token_bytes(32))
        _, other, _ = dashboard_link.web_identity(secrets.token_bytes(32))
        first = registry.encode_address(key, config, "10.1.2.3", 1200)
        with self.assertRaises(ValueError):
            select_address([first], other, 1201)
        with self.assertRaises(ValueError):
            registry.encode_address(key, config, "127.0.0.1", 1200)

    def test_browser_parameters(self):
        seed = secrets.token_bytes(32)
        _, config, link = dashboard_link.web_identity(seed)
        fragment = link.split("#")[1].encode("ascii")
        self.assertEqual(
            config["topic"],
            "bf-" + hashlib.sha256(b"bean-web-topic:" + fragment).hexdigest()[:48],
        )
        self.assertEqual(
            config["read_key"], hashlib.sha256(b"bean-web-read:" + fragment).hexdigest()
        )
        self.assertNotIn(seed.hex(), link)
        with self.assertRaises(ValueError):
            dashboard_link.web_identity(b"")

    def test_publish_on_dhcp_change_and_reconnect(self):
        timeline = iter([0, 5, 1199, 1200, 1205, 1210, 1215, 1240, 1245])
        now = next(timeline)
        attempts = []

        def tick(_):
            nonlocal now
            now = next(timeline)

        def current():
            if now == 1210:
                return None
            return ipaddress.IPv4Interface("172.20.10.25/24" if now < 1205 else "10.0.0.8/24")

        def send(_private, _config, ip):
            attempts.append((now, ip))
            if now == 1215:
                raise OSError("simulated disconnect")

        with (
            patch.object(registry, "publish", send),
            patch.object(registry.time, "sleep", tick),
            patch.object(registry.time, "monotonic", lambda: now),
            self.assertRaises(StopIteration),
        ):
            registry.publish_changes(current, None, {}, "MOCK", dashboard_link.REFRESH)
        self.assertEqual(
            attempts,
            [
                (0, "172.20.10.25"),
                (1200, "172.20.10.25"),
                (1205, "10.0.0.8"),
                (1215, "10.0.0.8"),
                (1245, "10.0.0.8"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
