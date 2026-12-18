#!/usr/bin/env python3
"""강낭콩팜 Pi 첫 시험: Pi -> Mobius 모의 측정 1건 전송 점검 도구.

사용법:
    python3 tools/pi_first_check.py --mobius http://<서버IP>:7579

확인 단계:
    1 Mobius 접속   2 리소스 확인   3 시계 차이
    4 모의 측정 POST   5 최신값(/la) 대조   6 명령 discovery

결과는 logs/first_check_YYYYMMDD_HHMMSS.json 에 저장된다.
표준 라이브러리만 사용한다 (pip 설치 불필요).
"""
import argparse
import json
import os
import socket
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib import error, request

KST = timezone(timedelta(hours=9))
CONTAINERS = ["telemetry", "commands", "acknowledgements", "settings"]


def utc_iso_ms(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def call(method, url, origin, body=None, content_type=None, timeout=5):
    """oneM2M HTTP 요청. 실패해도 예외 대신 결과 dict를 돌려준다."""
    headers = {
        "Accept": "application/json",
        "X-M2M-Origin": origin,
        "X-M2M-RI": "pi-check-" + uuid.uuid4().hex[:12],
    }
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = content_type or "application/json"
    req = request.Request(url, data=data, headers=headers, method=method)
    result = {"method": method, "url": url, "request_headers": headers,
              "request_body": body, "http": None, "rsc": None,
              "date_header": None, "body": None, "error": None}
    t0 = time.time()
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            result["http"] = resp.status
            result["rsc"] = resp.headers.get("X-M2M-RSC")
            result["date_header"] = resp.headers.get("Date")
            raw = resp.read().decode("utf-8", "replace")
    except error.HTTPError as e:
        result["http"] = e.code
        result["rsc"] = e.headers.get("X-M2M-RSC") if e.headers else None
        result["date_header"] = e.headers.get("Date") if e.headers else None
        raw = e.read().decode("utf-8", "replace")
    except (error.URLError, socket.timeout, OSError) as e:
        result["error"] = "%s: %s" % (type(e).__name__, getattr(e, "reason", e))
        raw = None
    result["elapsed_ms"] = int((time.time() - t0) * 1000)
    result["local_recv_utc"] = datetime.now(timezone.utc).isoformat()
    if raw:
        try:
            result["body"] = json.loads(raw)
        except ValueError:
            result["body"] = raw[:2000]
    return result


def parse_con(con):
    if isinstance(con, str):
        try:
            return json.loads(con)
        except ValueError:
            return con
    return con


def main():
    ap = argparse.ArgumentParser(description="강낭콩팜 Pi -> Mobius 첫 시험")
    ap.add_argument("--mobius", required=True, help="예: http://10.46.118.106:7579")
    ap.add_argument("--cse", default="Mobius", help="CSE 이름 (기본 Mobius)")
    ap.add_argument("--ae", default="bean-farm", help="프로젝트 루트 (기본 bean-farm)")
    ap.add_argument("--origin", default="SOrigin", help="X-M2M-Origin (기본 SOrigin)")
    ap.add_argument("--device", default="bean-01")
    ap.add_argument("--logdir", default="logs")
    args = ap.parse_args()

    base = args.mobius.rstrip("/")
    root = "%s/%s/%s" % (base, args.cse, args.ae)
    if "127.0.0.1" in base or "localhost" in base:
        print("[경고] 127.0.0.1/localhost 는 Pi 자신입니다. 서버 PC의 IP를 넣으세요.")

    started = datetime.now(timezone.utc)
    boot_id = "pi-check-" + started.astimezone(KST).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    seq = 1
    log = {"tool": "pi_first_check.py", "version": 1,
           "started_kst": started.astimezone(KST).isoformat(timespec="seconds"),
           "host": socket.gethostname(), "mobius": base, "root": root,
           "origin": args.origin, "bootId": boot_id, "seq": seq,
           "steps": {}, "summary": {}}
    steps = log["steps"]

    def show(no, name, ok, detail):
        mark = "PASS" if ok else ("SKIP" if ok is None else "FAIL")
        print("[%d] %-14s %s  %s" % (no, name, mark, detail))

    # 1. Mobius 접속
    r = call("GET", "%s/%s" % (base, args.cse), args.origin)
    ok1 = r["http"] == 200
    csi = None
    if ok1 and isinstance(r["body"], dict):
        csi = (r["body"].get("m2m:cb") or {}).get("csi")
    steps["1_connect"] = {"ok": ok1, "csi": csi, "response": r}
    show(1, "Mobius 접속", ok1, "HTTP %s %s" % (r["http"], r["error"] or ("csi=%s" % csi)))
    if not ok1:
        print("    → 서버 IP, 같은 핫스팟 연결, Mobius 실행, 방화벽 7579를 확인하세요.")

    # 2. 리소스 확인
    res = {}
    if ok1:
        rr = call("GET", root, args.origin)
        res[args.ae] = rr["http"]
        for c in CONTAINERS:
            res[c] = call("GET", "%s/%s" % (root, c), args.origin)["http"]
        ok2 = all(v == 200 for v in res.values())
        steps["2_resources"] = {"ok": ok2, "http": res}
        show(2, "리소스 확인", ok2, " ".join("%s=%s" % kv for kv in res.items()))
        if not ok2:
            print("    → 404면 이동현 Python 서버가 bean-farm 리소스를 아직 만들지 않은 것, 4103이면 origin 권한 문제")
    else:
        ok2 = False
        steps["2_resources"] = {"ok": None, "skipped": "1단계 실패"}
        show(2, "리소스 확인", None, "1단계 실패로 건너뜀")

    # 3. 시계 차이 (서버 HTTP Date 헤더 기준, 초 단위)
    skew = None
    date_hdr = steps["1_connect"]["response"].get("date_header")
    if date_hdr:
        try:
            server_t = parsedate_to_datetime(date_hdr)
            # 요청 시점과 응답 시점의 중간값과 비교
            local_t = datetime.fromisoformat(steps["1_connect"]["response"]["local_recv_utc"])
            skew = round((local_t - server_t).total_seconds(), 1)
        except (TypeError, ValueError):
            skew = None
    ok3 = None if skew is None else abs(skew) < 5
    steps["3_clock"] = {"ok": ok3, "pi_minus_server_seconds": skew,
                        "server_date_header": date_hdr,
                        "note": "Date 헤더는 1초 단위. |차이| < 5초면 통과, 15초 이상이면 서버가 제어에서 제외"}
    show(3, "시계 차이", ok3, "Pi - 서버 = %s 초" % skew if skew is not None else "Date 헤더 없음")
    if ok3 is False:
        print("    → sudo timedatectl set-timezone Asia/Seoul; timedatectl 로 동기화 확인")

    # 4. 모의 측정 POST
    received_at = utc_iso_ms(datetime.now(timezone.utc))
    inner = {"v": 1, "type": "telemetry", "device": args.device,
             "bootId": boot_id, "seq": seq, "receivedAt": received_at,
             "simulated": True,
             "sensors": {"soilRaw": 650, "temperatureC": 24.5, "humidityPct": 48,
                         "lightRaw": 433, "waterOk": True}}
    log["receivedAt"] = received_at
    log["sent_con"] = inner
    if ok1:
        body = {"m2m:cin": {"con": json.dumps(inner, ensure_ascii=False, separators=(",", ":"))}}
        r = call("POST", "%s/telemetry" % root, args.origin, body, "application/json;ty=4")
        ok4 = r["http"] == 201
        steps["4_post"] = {"ok": ok4, "response": r}
        show(4, "모의 측정 POST", ok4, "HTTP %s rsc=%s %s" % (r["http"], r["rsc"], r["error"] or ""))
    else:
        ok4 = False
        steps["4_post"] = {"ok": None, "skipped": "1단계 실패"}
        show(4, "모의 측정 POST", None, "1단계 실패로 건너뜀")

    # 5. 최신값 대조
    if ok4:
        time.sleep(0.5)
        r = call("GET", "%s/telemetry/la" % root, args.origin)
        got = None
        if r["http"] == 200 and isinstance(r["body"], dict):
            got = parse_con((r["body"].get("m2m:cin") or {}).get("con"))
        match = isinstance(got, dict) and all(got.get(k) == inner[k] for k in
                                               ("bootId", "seq", "sensors", "simulated"))
        ok5 = r["http"] == 200 and match
        steps["5_latest"] = {"ok": ok5, "http": r["http"], "match": match,
                             "received_con": got, "response": r}
        show(5, "최신값 대조", ok5, "HTTP %s 일치=%s" % (r["http"], match))
        if r["http"] == 200 and not match:
            print("    → 다른 업로더가 동시에 보냈을 수 있습니다. 받은 bootId=%s seq=%s" %
                  ((got or {}).get("bootId") if isinstance(got, dict) else None,
                   (got or {}).get("seq") if isinstance(got, dict) else None))
    else:
        ok5 = False
        steps["5_latest"] = {"ok": None, "skipped": "4단계 실패"}
        show(5, "최신값 대조", None, "4단계 실패로 건너뜀")

    # 6. 명령 discovery
    if ok1:
        ref = datetime.now(timezone.utc)
        if date_hdr:
            try:
                ref = parsedate_to_datetime(date_hdr)
            except (TypeError, ValueError):
                pass
        cra = (ref - timedelta(seconds=60)).strftime("%Y%m%dT%H%M%S")
        url = "%s/commands?fu=1&ty=4&cra=%s&lim=50" % (root, cra)
        r = call("GET", url, args.origin)
        uril = None
        if isinstance(r["body"], dict):
            uril = r["body"].get("m2m:uril")
        ok6 = r["http"] == 200 and uril is not None
        steps["6_discovery"] = {"ok": ok6, "http": r["http"], "uri_count":
                                len(uril) if isinstance(uril, list) else None,
                                "uril": uril, "response": r}
        show(6, "discovery", ok6, "HTTP %s URI %s건 (빈 목록도 성공)" %
             (r["http"], len(uril) if isinstance(uril, list) else "?"))
        if not ok6:
            print("    → 배포 Mobius가 discovery를 지원하지 않을 수 있습니다. 로그를 그대로 회신하세요.")
    else:
        steps["6_discovery"] = {"ok": None, "skipped": "1단계 실패"}
        show(6, "discovery", None, "1단계 실패로 건너뜀")

    # 요약과 저장
    failed = [k for k, v in steps.items() if v.get("ok") is False]
    log["summary"] = {
        "실행시각_KST": log["started_kst"],
        "bootId": boot_id, "seq": seq, "receivedAt": received_at,
        "POST_HTTP": (steps["4_post"].get("response") or {}).get("http"),
        "최신값_HTTP": steps["5_latest"].get("http"),
        "식별자와_센서값_일치": steps["5_latest"].get("match"),
        "discovery_HTTP": steps["6_discovery"].get("http"),
        "시계차이_값과_단위": None if skew is None else "%s 초 (Pi - 서버)" % skew,
        "실패단계": failed,
    }
    os.makedirs(args.logdir, exist_ok=True)
    path = os.path.join(args.logdir, "first_check_%s.json" %
                        started.astimezone(KST).strftime("%Y%m%d_%H%M%S"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=2)

    print("\n----- 회신 양식 -----")
    s = log["summary"]
    for k in ["실행시각_KST", "bootId", "seq", "receivedAt", "POST_HTTP", "최신값_HTTP",
              "식별자와_센서값_일치", "discovery_HTTP", "시계차이_값과_단위"]:
        print("%s: %s" % (k, s[k]))
    print("팀원화면_모의표시와_센서값_일치:   (대시보드 확인 후 기입)")
    print("실패단계와_오류원문: %s" % (", ".join(failed) if failed else "없음"))
    print("첨부파일: %s, 대시보드 캡처 1장" % path)
    print("\n보낸 센서값: soilRaw=650 temperatureC=24.5 humidityPct=48 lightRaw=433 waterOk=true")
    print("로그 저장: %s" % path)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
