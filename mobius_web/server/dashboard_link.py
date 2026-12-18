"""A signed address feed for the dashboard. No Pi lookup secrets leave this PC."""

import argparse
import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from registry_publish import publish_changes

PAGE = "https://bean-farm.example.invalid/"  # 제출본의 예시 주소
REFRESH = 1200  # 72 heartbeats/day in addition to the 144 Pi heartbeats


def web_identity(seed):
    """Domain separation keeps both the signing key and topic distinct from the Pi."""
    if len(seed) != 32:
        raise ValueError("Invalid server identity")
    signing = hmac.digest(seed, b"bean-dashboard-v1/sign", "sha256")
    token = hmac.digest(seed, b"bean-dashboard-v1/link", "sha256")[:16]
    fragment = base64.urlsafe_b64encode(token).decode("ascii").rstrip("=")
    private = Ed25519PrivateKey.from_private_bytes(signing)
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    config = {
        "topic": "bf-"
        + hashlib.sha256(b"bean-web-topic:" + fragment.encode()).hexdigest()[:48],
        "read_key": hashlib.sha256(b"bean-web-read:" + fragment.encode()).hexdigest(),
        "public": public,
    }
    return private, config, PAGE + "#" + fragment


def installation_seed():
    root = Path(os.environ["LOCALAPPDATA"]) / "BeanFarm" / "registry"
    return (root / "server-signing.key").read_bytes()


def identity():
    return web_identity(installation_seed())


def share_url(seed):
    # A separate share capability, never the old topic, read key or Pi credentials.
    if len(seed) != 32:
        raise ValueError("Invalid server identity")
    invitation = hmac.digest(seed, b"bean-dashboard-v2/invitation", "sha256")[:16]
    return PAGE + "?join=" + invitation.hex()


def invitation_box(seed):
    # Build-time only. Reuses the existing dashboard feed, including all v1 QR codes.
    key = bytes.fromhex(share_url(seed).split("=")[1])
    code = web_identity(seed)[2].split("#")[1].encode("ascii")
    iv = secrets.token_bytes(12)
    return base64.b64encode(iv + AESGCM(key).encrypt(iv, code, b"bean-invite-v2")).decode(
        "ascii"
    )


def run(current_interface):
    private, config, _ = identity()
    publish_changes(current_interface, private, config, "Dashboard address", REFRESH)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("show", choices=["public-key", "link", "invitation-box", "legacy-link"])
    args = parser.parse_args()
    if args.show == "link":
        print(PAGE)
        raise SystemExit(0)
    seed = installation_seed()
    if args.show == "public-key":
        print(web_identity(seed)[1]["public"])
    elif args.show == "invitation-box":
        print(invitation_box(seed))
    else:
        print(share_url(seed))
