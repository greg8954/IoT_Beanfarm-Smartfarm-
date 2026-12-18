#!/usr/bin/env python3
"""UNO 시리얼 시험 도구 (Pi에서 실행)

  python3 uno_test.py probe              # UNO와 직접 대화: 측정 줄 보기 + 명령 3개 보내 ACK 확인
  python3 uno_test.py send pump true 2000 --ae bean-farm-v4-test
                                         # 격리 명령함에 명령 1건 등록(중계기가 받아 UNO로 전달)
"""
import argparse
import glob
import json
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone


def probe(port):
    try:
        import serial
    except ImportError:
        sys.exit("pyserial 없음: sudo apt install -y python3-serial")
    ports = [port] if port != "auto" else sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))
    if not ports:
        sys.exit("UNO 포트를 찾지 못함: USB 연결과 ls /dev/ttyACM* 확인")
    print("포트:", ports[0])
    s = serial.Serial(ports[0], 9600, timeout=0.2)
    time.sleep(2.5)  # 포트를 열면 UNO가 리셋됨

    def read_for(sec):
        end = time.time() + sec
        while time.time() < end:
            line = s.readline().decode("utf-8", "replace").strip()
            if line:
                try:
                    json.loads(line)
                    print("  UNO >", line)
                except ValueError:
                    print("  UNO > (JSON 아님)", line)

    print("[1] 측정 수신 6초")
    read_for(6)
    tests = [("pump", True, 1500), ("fan", True, 0), ("sensor.air", False, 0)]
    for i, (t, v, d) in enumerate(tests, 2):
        cmd = {"v": 1, "type": "command", "id": uuid.uuid4().hex, "target": t, "value": v, "durationMs": d}
        line = json.dumps(cmd, separators=(",", ":"))
        print("[%d] Pi  >" % i, line)
        s.write((line + "\n").encode())
        read_for(3)
    # 원상 복구
    for t, v in (("fan", False), ("sensor.air", True)):
        cmd = {"v": 1, "type": "command", "id": uuid.uuid4().hex, "target": t, "value": v, "durationMs": 0}
        s.write((json.dumps(cmd, separators=(",", ":")) + "\n").encode())
    read_for(1)
    s.close()
    print("끝")


def send(target, value, dur, mobius, ae, origin):
    cid = "pi-self-" + uuid.uuid4().hex[:12]
    con = {"v": 1, "type": "command", "id": cid, "target": target, "value": value,
           "durationMs": dur,
           "expiresAt": (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()}
    body = json.dumps({"m2m:cin": {"con": json.dumps(con, separators=(",", ":"))}}).encode()
    url = "%s/Mobius/%s/commands" % (mobius.rstrip("/"), ae)
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Accept": "application/json", "X-M2M-Origin": origin, "X-M2M-RI": cid,
        "Content-Type": "application/json;ty=4"})
    with urllib.request.urlopen(req, timeout=5) as r:
        print("명령 등록 HTTP", r.status, "id =", cid)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe"); p.add_argument("--port", default="auto")
    q = sub.add_parser("send")
    q.add_argument("target"); q.add_argument("value", choices=["true", "false"])
    q.add_argument("durationMs", type=int, nargs="?", default=0)
    q.add_argument("--mobius", default="http://bean-farm.local:7579")
    q.add_argument("--ae", default="bean-farm-v4-test")
    q.add_argument("--origin", default="SOrigin")
    a = ap.parse_args()
    if a.cmd == "probe":
        probe(a.port)
    else:
        if a.ae == "bean-farm":
            sys.exit("운영 경로에는 보내지 않습니다. --ae 격리 경로를 쓰세요.")
        send(a.target, a.value == "true", a.durationMs, a.mobius, a.ae, a.origin)
