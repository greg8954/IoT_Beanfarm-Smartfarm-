"""Publish only the signed, encrypted Wi-Fi address, independently of local discovery."""

import base64
import http.client
import json
import os
from pathlib import Path
import secrets
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bean_address import SERVICE, private_ipv4, topic_path

REFRESH_SECONDS = 600


def create_identity(directory):
    directory.mkdir(parents=True, exist_ok=True)
    signing_path = directory / "server-signing.key"
    config_path = directory / "pi-lookup.json"
    if not signing_path.exists():
        if config_path.exists():
            raise ValueError("서명 키 누락. 기존 서버 키를 복원하세요.")
        with signing_path.open("xb") as file:
            file.write(secrets.token_bytes(32))
    private = Ed25519PrivateKey.from_private_bytes(signing_path.read_bytes())
    public = (
        private.public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        .hex()
    )
    if not config_path.exists():
        config = {
            "topic": "bf-" + secrets.token_hex(24),
            "public": public,
            "read_key": AESGCM.generate_key(bit_length=256).hex(),
        }
        with config_path.open("x", encoding="utf-8") as file:
            json.dump(config, file)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if config["public"] != public:
        raise ValueError("서명 키와 조회 설정이 일치하지 않습니다.")
    return private, config


def encode_address(private, config, ip, now):
    context = topic_path(config).encode("ascii")
    record = json.dumps({"v": 1, "ip": private_ipv4(ip), "issued": now}).encode("ascii")
    nonce = secrets.token_bytes(12)
    cipher = AESGCM(bytes.fromhex(config["read_key"]))
    payload = nonce + cipher.encrypt(nonce, record, context)
    signature = private.sign(context + payload)
    return base64.b64encode(signature + payload).decode("ascii")


def publish(private, config, ip):
    message = encode_address(private, config, ip, int(time.time()))
    conn = http.client.HTTPSConnection(SERVICE, timeout=6)
    try:
        conn.request(
            "POST",
            topic_path(config),
            body=message,
            headers={"Content-Type": "text/plain", "X-Firebase": "no"},
        )
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        event = json.loads(response.read(8192))
        if event.get("message") != message or event.get("event") != "message":
            raise ValueError("주소 등록 응답 불일치")
    finally:
        conn.close()


def run_registry(current_interface):
    directory = Path(os.environ["LOCALAPPDATA"]) / "BeanFarm" / "registry"
    private, config = create_identity(directory)
    publish_changes(current_interface, private, config, "Online address", REFRESH_SECONDS)


def publish_changes(current_interface, private, config, label, interval):
    """One independent schedule per audience. Never log a topic, URL or key."""
    last_ip = None
    next_attempt = 0
    retry = 30
    while True:
        try:
            interface = current_interface()
            ip = str(interface.ip) if interface else None
            if ip != last_ip:
                last_ip, next_attempt, retry = ip, 0, 30
            if ip and time.monotonic() >= next_attempt:
                publish(private, config, ip)
                print(f"{label} registered: {ip} (HTTP 200)", flush=True)
                next_attempt = time.monotonic() + interval
                retry = 30
        except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
            # Avoid putting the topic or keys in console logs.
            reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            print(f"{label}: {reason}, retry in {retry}s", flush=True)
            next_attempt = time.monotonic() + retry
            retry = min(REFRESH_SECONDS, retry * 2)
        time.sleep(5)
