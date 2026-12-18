"""Refresh the dashboard's short-lived LAN address at the fixed HTTPS site."""

import base64
import http.client
import json
import time
from urllib.parse import urlsplit

import dashboard_link
from bean_address import private_ipv4


def publish(private, ip):
    endpoint = urlsplit(dashboard_link.PAGE + "api/lan")
    if (
        endpoint.scheme != "https"
        or not endpoint.hostname
        or endpoint.username is not None
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("Invalid registration endpoint")
    payload = f"bean-lan-v1|{private_ipv4(ip)}|{int(time.time())}"
    signature = base64.b64encode(private.sign(payload.encode("ascii"))).decode("ascii")
    body = json.dumps(
        {"payload": payload, "signature": signature}, separators=(",", ":")
    ).encode("ascii")
    connection = http.client.HTTPSConnection(endpoint.hostname, endpoint.port, timeout=5)
    try:
        connection.request(
            "POST", endpoint.path, body=body, headers={"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("Registration refused")
        data = response.read(4097)
        if len(data) > 4096:
            raise ValueError("Oversized registration response")
        result = json.loads(data)
        if not isinstance(result, dict) or len(result) != 1 or result.get("ok") is not True:
            raise ValueError("Invalid registration response")
    finally:
        connection.close()


def run(current_interface):
    """Run on a dedicated thread, independent of the two encrypted feeds."""
    private = previous = None
    due, retry = 0, 10
    status = None
    while True:
        try:
            interface = current_interface()
            ip = str(interface.ip) if interface is not None else None
            if ip != previous:
                previous, due, retry, status = ip, 0, 10, None
            if ip and time.monotonic() >= due:
                if private is None:
                    private = dashboard_link.identity()[0]
                publish(private, ip)
                due, retry = time.monotonic() + 120, 10
                if status != "active":
                    print("Dashboard root registration active", flush=True)
                status = "active"
        except (
            OSError,
            ValueError,
            RuntimeError,
            KeyError,
            TypeError,
            http.client.HTTPException,
        ):
            # Never include exceptions, response bodies or registration details in logs.
            if status != "failed":
                print("Dashboard root registration failed, retrying", flush=True)
            status = "failed"
            due = time.monotonic() + retry
            retry = min(60, retry * 2)
        time.sleep(5)
