"""Run on the server PC after the Pi operator confirms the bridge is listening."""

import argparse
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = "http://127.0.0.1:7579/Mobius/bean-farm"
API = "http://127.0.0.1:7580/api"


def request(url, body=None):
    headers = {"Accept": "application/json", "X-M2M-Origin": "SOrigin", "X-M2M-RI": uuid4().hex}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    with urlopen(Request(url, data=data, headers=headers), timeout=4) as response:
        return json.load(response)


def content(item):
    value = item["m2m:cin"]["con"]
    return json.loads(value) if isinstance(value, str) else value


# P09 · 실제 명령을 전송한다. 공동 연동 시험용으로만 사용한다.
def run(target, value, expected):
    if request(API + "/state")["mode"] != "manual":
        raise SystemExit("먼저 웹에서 수동 모드를 선택하세요.")
    start = datetime.now(timezone.utc)
    cutoff = (start - timedelta(seconds=3)).strftime("%Y%m%dT%H%M%S")
    route = "/commands" if target == "pump" else "/sensors"
    cmd = request(API + route, {"target": target, "value": value})
    record = {
        "startedAt": start.isoformat(),
        "command": cmd,
        "expected": expected,
        "ack": None,
        "passed": False,
    }
    path = Path("pi-ack-" + cmd["id"] + ".json")
    print("command", cmd["id"], flush=True)
    try:
        deadline = time.monotonic() + 20
        seen = set()
        prefix = "Mobius/bean-farm/acknowledgements/"
        while time.monotonic() < deadline:
            found = request(ROOT + "/acknowledgements?fu=1&ty=4&cra=" + cutoff + "&lim=100")
            for ref in found["m2m:uril"]:
                ref = ref.lstrip("/")
                if ref in seen or not ref.startswith(prefix):
                    continue
                name = ref[len(prefix) :]
                if not name or not all(c.isalnum() or c in "-_" for c in name):
                    continue
                ack = content(request(ROOT + "/acknowledgements/" + name))
                seen.add(ref)
                if ack.get("id") != cmd["id"]:
                    continue
                record["ack"] = ack
                if expected == "unavailable":
                    record["passed"] = (
                        ack.get("origin") == "pi"
                        and ack.get("status") == "rejected"
                        and ack.get("reason") == "uno-unavailable"
                    )
                else:
                    record["passed"] = ack.get("status") == "applied"
                return record["passed"]
            time.sleep(0.5)
        return False
    finally:
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        print(path.resolve(), "PASS" if record["passed"] else "미통과")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("expected", choices=("unavailable", "fake-applied"))
    parser.add_argument(
        "target", choices=("pump", "sensor.soil", "sensor.air", "sensor.light", "sensor.water")
    )
    parser.add_argument("action", choices=("off", "on"))
    args = parser.parse_args()
    if args.target == "pump" and args.action == "on":
        parser.error("이 시험은 펌프 OFF만 사용합니다.")
    raise SystemExit(0 if run(args.target, args.action == "on", args.expected) else 1)
