"""Read the project's signed Wi-Fi address and verify the selected Mobius AE."""

import argparse
import base64
import binascii
import http.client
import ipaddress
import json
from pathlib import Path
import re
import secrets
import time

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SERVICE = "ntfy.sh"
TTL = 900
DEFAULT_CONFIG = Path(__file__).with_name("pi-lookup.json")
NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def private_ipv4(ip):
    address = ipaddress.IPv4Address(ip)
    if not any(address in network for network in NETWORKS):
        raise ValueError("허용되지 않은 서버 주소")
    return str(address)


def topic_path(config):
    topic = config["topic"]
    if not re.fullmatch(r"bf-[0-9a-f]{48}", topic):
        raise ValueError("주소 조회 설정 오류")
    return "/" + topic


def select_address(messages, config, now):
    context = topic_path(config).encode("ascii")
    public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(config["public"]))
    cipher = AESGCM(bytes.fromhex(config["read_key"]))
    newest = None
    for message in messages:
        if not isinstance(message, str) or len(message) > 512:
            continue
        try:
            raw = base64.b64decode(message, validate=True)
            # Signature covers the nonce and ciphertext, bound to this topic.
            public.verify(raw[:64], context + raw[64:])
            record = json.loads(cipher.decrypt(raw[64:76], raw[76:], context))
            stamp = record["issued"]
            if record["v"] != 1 or type(stamp) is not int or not 0 <= now - stamp < TTL:
                continue
            ip = private_ipv4(record["ip"])
            if newest is None or stamp >= newest[0]:
                newest = stamp, ip
        except (InvalidSignature, InvalidTag, ValueError, TypeError, KeyError, binascii.Error):
            continue
    if newest is None:
        raise ValueError(
            "유효한 주소 없음. 서버 공유 상태, 설정 파일과 양쪽 시각을 확인하세요."
        )
    return newest[1]


def lookup(config_path=DEFAULT_CONFIG):
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    conn = http.client.HTTPSConnection(SERVICE, timeout=6)
    try:
        conn.request(
            "GET",
            topic_path(config) + "/json?poll=1&since=20m",
            headers={"Cache-Control": "no-cache"},
        )
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"온라인 주소 조회 HTTP {response.status}")
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError("주소 응답 크기 초과")
    finally:
        conn.close()
    messages = []
    for line in body.splitlines():
        if line.strip():
            event = json.loads(line)
            if event.get("event") == "message":
                messages.append(event.get("message"))
    return select_address(messages, config, int(time.time()))


def discover(ae="bean-farm", config_path=DEFAULT_CONFIG):
    if ae not in ("bean-farm", "bean-farm-v4-test"):
        raise ValueError("AE 이름 확인 필요")
    ip = lookup(config_path)
    for name in ("telemetry", "commands", "acknowledgements"):
        conn = http.client.HTTPConnection(ip, 7579, timeout=3)
        try:
            headers = {
                "Accept": "application/json",
                "X-M2M-Origin": "SOrigin",
                "X-M2M-RI": secrets.token_hex(16),
            }
            conn.request("GET", f"/Mobius/{ae}/{name}", headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Mobius {name} HTTP {response.status}")
            if json.loads(response.read(65536))["m2m:cnt"]["rn"] != name:
                raise ValueError(f"Mobius {name} 이름 불일치")
        except OSError as exc:
            raise RuntimeError(f"주소 확인 완료, Mobius {ip}:7579 연결 실패 ({exc})") from exc
        finally:
            conn.close()
    return f"http://{ip}:7579"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--ae", choices=["bean-farm", "bean-farm-v4-test"], default="bean-farm")
    args = parser.parse_args()
    try:
        print(discover(args.ae, args.config))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        http.client.HTTPException,
    ) as exc:
        parser.exit(1, f"탐색 실패: {exc}\n")
