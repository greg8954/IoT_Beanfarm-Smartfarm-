"""Loopback origin for a named HTTPS tunnel. The tunnel preserves the public Host."""

import argparse
import json
import re
import time
from threading import Lock
from http.server import ThreadingHTTPServer
from hotspot import Gateway
from app import DEFAULTS, DEVICES, SENSOR_TARGETS


def fields(data, names, allowed):
    return {k: data[k] for k in names if k in data and allowed(data[k])}


def sample(data):
    sensors = data.get("sensors") or {}
    numeric = fields(
        sensors,
        ("soilRaw", "lightRaw", "temperatureC", "humidityPct"),
        lambda v: type(v) in (int, float) or v is None,
    )
    numeric.update(fields(sensors, ("waterOk",), lambda v: type(v) is bool or v is None))
    return {"simulated": data.get("simulated") is True, "sensors": numeric}


def ack(data):
    result = {"outputs": fields(data.get("outputs") or {}, DEVICES, lambda v: type(v) is bool)}
    if data.get("simulated") is True or data.get("origin") == "fake-uno":
        result["simulated"] = True
    if data.get("origin") == "pi":
        result["origin"] = "pi"
    if data.get("status") in ("applied", "rejected", "unknown"):
        result["status"] = data["status"]
    if re.fullmatch("[a-f0-9]{32}", str(data.get("id"))):
        result["id"] = data["id"]
    return result


def command(data):
    return {
        k: v
        for k, v in data.items()
        if (k == "id" and re.fullmatch("[a-f0-9]{32}", str(v)))
        or (k == "value" and type(v) is bool)
        or (k == "expiresAt" and re.fullmatch(r"[0-9T:.+Z-]{16,40}", str(v)))
    }


def public_json(path, data):
    if path == "/api/state":
        return dict(
            mode="auto" if data.get("mode") == "auto" else "manual",
            fresh=data.get("fresh") is True,
            telemetry=sample(data.get("telemetry") or {}),
            ack=ack(data.get("ack") or {}),
            commands={
                k: command(v)
                for k, v in (data.get("commands") or {}).items()
                if k in SENSOR_TARGETS
            },
        )
    if path == "/api/settings":
        return fields(data, DEFAULTS, lambda v: type(v) is int)
    if path == "/api/mode":
        return {"mode": "auto" if data.get("mode") == "auto" else "manual"}
    if path in ("/api/commands", "/api/sensors"):
        return command(data)
    container = path.split("/")[3].split("?")[0]
    if "m2m:uril" in data:
        prefix = "Mobius/bean-farm/" + container + "/"
        return {
            "m2m:uril": [
                v
                for v in data["m2m:uril"]
                if isinstance(v, str)
                and re.fullmatch(re.escape(prefix) + r"4-[0-9]+", v.lstrip("/"))
            ]
        }
    item = data["m2m:cin"]
    con = json.loads(item["con"]) if isinstance(item["con"], str) else item["con"]
    return {
        "m2m:cin": {
            "ct": item["ct"] if re.fullmatch(r"\d{8}T\d{6}", item["ct"]) else "",
            "con": sample(con) if container == "telemetry" else ack(con),
        }
    }


class PublicGateway(Gateway):
    server_version = "Dashboard"
    sys_version = ""
    lock = Lock()
    next_write = 0

    def allowed_host(self):
        return self.headers.get("Host", "").lower() == self.server.public_host

    def origin(self):
        return "https://" + self.server.public_host

    def do_POST(self):
        if self.allowed_host() and self.headers.get("Origin") == self.origin():
            with self.lock:
                now = time.monotonic()
                if now < self.server.next_write:
                    return self.send_error(429)
                self.server.next_write = now + 1
        super().do_POST()

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        super().end_headers()

    def response_body(self, path, status, data):
        if status >= 400:
            result = {"error": "요청 처리 실패 · 모드, 실측값과 설정 범위를 확인하세요"}
        elif path == "/":
            return data
        else:
            try:
                result = public_json(path, json.loads(data))
            except (TypeError, KeyError, ValueError, AttributeError):
                raise OSError("Invalid response")
        return json.dumps(result, ensure_ascii=False).encode()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("hostname", help="public DNS hostname, without scheme or port")
    host = parser.parse_args().hostname.lower()
    if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z0-9-]+", host):
        parser.error("Invalid hostname")
    server = ThreadingHTTPServer(("127.0.0.1", 7581), PublicGateway)
    server.public_host = host
    server.next_write = 0
    server.serve_forever()
