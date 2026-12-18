#!/usr/bin/env python3
"""강낭콩팜 &Cube 중계 (Pi): Mobius 명령 수신 -> UNO 전달 -> ACK 회신.

사용법:
  python3 pi_relay.py --mobius http://192.168.0.11:7579            # 실제 UNO(USB) 사용
  python3 pi_relay.py --mobius http://192.168.0.11:7579 --fake-uno # 가짜 UNO 모드

- 명령 수신: /commands discovery(fu=1&ty=4&cra&lim) 1초 주기. 시작 전에 있던 명령은 실행하지 않음
- UNO 없음 -> rejected/uno-unavailable, 만료 -> rejected/expired, 형식 위반 -> rejected/invalid
- 같은 id 재수신 -> UNO로 보내지 않고 기존 결과 재회신 (최근 200개)
- Pi가 직접 만든 ack에는 "origin":"pi", 가짜 UNO ack에는 "origin":"fake-uno"
- UNO가 보낸 telemetry 줄은 receivedAt을 붙여 /telemetry에 업로드
- 센서 명령: target "sensor.soil" 등, value false=측정 중지(해당 값 null) / true=재개
- --fake-telemetry N: 가짜 UNO가 N초마다 모의 측정(simulated:true) 전송
v4:
- 펌프 펄스 종료: 같은 id로 별도 ACK(reason "pulse-end", outputs.pump false). 같은 id 재수신 시 최신 ACK(최종 OFF) 재회신
- 서버 단절 중 측정·ACK를 보관(logs/outbox.jsonl)했다가 복구 후 원래 receivedAt 그대로 순서대로 재전송
v5:
- --mobius auto: 서버 주소 자동 찾기. 순서 = 마지막 성공 주소 → bean-farm.local → UDP 37579
  (bean_farm_discover.py) → 온라인 조회(online_address/bean_address.py) → --fallback 주소
- Wi-Fi IPv4가 바뀌거나 연결이 연속 2회 실패하면 다시 찾기. 실패 시 30초 → 60초 → … 최대 5분 간격
- 주소 찾기는 별도 스레드에서 실행 → 그동안에도 UNO 수신·보관함은 계속 동작
- 실제 UNO 포트를 명령이 올 때만 열던 문제 수정(이제 반복마다 연결 확인 → 측정이 바로 올라감)
표준 라이브러리만 사용. 실제 UNO 연결에는 pyserial(python3-serial)이 필요.
"""
import argparse
import glob
import json
import os
import signal
import socket
import sys
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from urllib import error, parse, request

TARGETS = ("pump", "fan", "led")
# 센서 측정 중지·재개 명령: target "sensor.<이름>", value false=중지 / true=재개
SENSOR_FIELDS = {"soil": "soilRaw", "temperature": "temperatureC", "humidity": "humidityPct",
                 "light": "lightRaw", "water": "waterOk"}
# 묶음 이름: 명령 한 건으로 여러 센서를 함께 중지·재개
SENSOR_GROUPS = {"air": ("temperature", "humidity")}
STOP = False


def now_utc():
    return datetime.now(timezone.utc)


def iso_ms(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(s):
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        raise ValueError("시간대 없음")
    return dt


class Log:
    def __init__(self, logdir):
        os.makedirs(logdir, exist_ok=True)
        self.path = os.path.join(logdir, "relay_%s.jsonl" % datetime.now().strftime("%Y%m%d"))

    def __call__(self, event, **kw):
        rec = {"t": iso_ms(now_utc()), "event": event}
        rec.update(kw)
        line = json.dumps(rec, ensure_ascii=False)
        print(line, flush=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


class Mobius:
    def __init__(self, base, cse, ae, origin, timeout=5):
        self.base = base.rstrip("/")
        self.root = "%s/%s/%s" % (self.base, cse, ae)
        self.cse_path = "/%s/%s" % (cse, ae)
        self.cse, self.ae = cse, ae
        self.origin = origin
        self.timeout = timeout

    def set_base(self, base):
        self.base = base.rstrip("/")
        self.root = "%s/%s/%s" % (self.base, self.cse, self.ae)

    def req(self, method, url, body=None, ty=None):
        h = {"Accept": "application/json", "X-M2M-Origin": self.origin,
             "X-M2M-RI": "pi-" + uuid.uuid4().hex[:12]}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            h["Content-Type"] = "application/json" + (";ty=%d" % ty if ty else "")
        r = request.Request(url, data=data, headers=h, method=method)
        try:
            with request.urlopen(r, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                code = resp.status
        except error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            code = e.code
        try:
            return code, (json.loads(raw) if raw else None)
        except ValueError:
            return code, raw

    def resource_url(self, uri):
        """discovery가 돌려준 uri(/Mobius/bean-farm/commands/4-..., 또는 Mobius/...)를 전체 URL로."""
        if uri.startswith("http"):
            return uri
        return "%s/%s" % (self.base, uri.lstrip("/"))

    def create_cin(self, cnt, inner):
        body = {"m2m:cin": {"con": json.dumps(inner, ensure_ascii=False, separators=(",", ":"))}}
        return self.req("POST", "%s/%s" % (self.root, cnt), body, ty=4)


class Outbox:
    """Mobius에 올릴 기록(측정·ACK)을 순서대로 보관·전송. 실패하면 파일에 남겨 두고 다음 기회에 재전송.
    receivedAt 등 내용은 넣을 때 그대로 보존한다."""

    def __init__(self, path, mb, log, max_items=5000):
        self.path, self.mb, self.log, self.max = path, mb, log, max_items
        self.q = []
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            self.q.append(json.loads(line))
                        except ValueError:
                            pass
            if self.q:
                log("outbox_loaded", pending=len(self.q))
        self.down_since = None

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for it in self.q:
                f.write(json.dumps(it, ensure_ascii=False) + "\n")
        os.replace(tmp, self.path)

    def put(self, cnt, con):
        self.q.append({"cnt": cnt, "con": con, "tries": 0, "held": self.down_since is not None})
        if len(self.q) > self.max:
            drop = self.q.pop(0)
            self.log("outbox_overflow_drop", cnt=drop["cnt"], seq=drop["con"].get("seq"))
        self._save()

    def flush(self, limit=20):
        """반환: "ok"(전송 성공 또는 보낼 것 없음), "fail"(연결 실패·5xx로 보관 유지), "nobase"(서버 주소 없음)"""
        if not self.mb.base:
            return "nobase"
        sent = 0
        while self.q and sent < limit:
            it = self.q[0]
            con = it["con"]
            try:
                code, _ = self.mb.create_cin(it["cnt"], con)
            except (error.URLError, OSError) as e:
                code = None
                err = str(e)
            if code is None or (isinstance(code, int) and code >= 500):
                it["tries"] += 1
                if self.down_since is None:
                    self.down_since = iso_ms(now_utc())
                    self.log("server_unreachable", cnt=it["cnt"], http=code,
                             error=err if code is None else None, pending=len(self.q))
                self._save()
                return "fail"
            self.q.pop(0)
            sent += 1
            self._save()
            resent = it["tries"] > 0 or it.get("held", False)
            if self.down_since is not None:
                self.log("server_recovered", down_since=self.down_since, pending=len(self.q) + 1)
                self.down_since = None
            if code not in (200, 201):
                self.log("outbox_rejected_drop", cnt=it["cnt"], http=code,
                         id=con.get("id"), seq=con.get("seq"))
            elif it["cnt"] == "telemetry":
                sn = con.get("sensors") or {}
                self.log("telemetry_posted", seq=con.get("seq"), http=code, resent=resent,
                         receivedAt=con.get("receivedAt"), simulated=con.get("simulated"),
                         soilRaw=sn.get("soilRaw"), temperatureC=sn.get("temperatureC"),
                         humidityPct=sn.get("humidityPct"), lightRaw=sn.get("lightRaw"),
                         waterOk=sn.get("waterOk"), pending=len(self.q))
            else:
                self.log("ack_posted", id=con.get("id"), status=con.get("status"),
                         reason=con.get("reason"), origin=con.get("origin", "uno"),
                         outputs=con.get("outputs"), sensorsEnabled=con.get("sensorsEnabled"),
                         http=code, resent=resent, receivedAt=con.get("receivedAt"))
        return "ok"


def wlan_ip(ifname="wlan0"):
    """Wi-Fi IPv4. 인터페이스가 없으면 None."""
    try:
        import fcntl
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            addr = fcntl.ioctl(sk.fileno(), 0x8915, ifname.encode()[:15].ljust(256, b"\0"))
            return socket.inet_ntoa(addr[20:24])
    except (OSError, ImportError):
        return None


class Locator:
    """서버 주소 찾기: 마지막 성공 → bean-farm.local → UDP → 온라인 → fallback.
    각 단계는 Mobius 컨테이너 3종 GET 200·이름 일치까지 확인해야 성공."""
    NAMES = ("telemetry", "commands", "acknowledgements")

    def __init__(self, cse, ae, origin, cache_path, log, fallback=None, mdns_name="bean-farm.local"):
        self.cse, self.ae, self.origin = cse, ae, origin
        self.cache_path, self.log = cache_path, log
        self.fallback = fallback.rstrip("/") if fallback else None
        self.mdns_name = mdns_name

    def _verify(self, base, timeout=3):
        mb = Mobius(base, self.cse, self.ae, self.origin, timeout=timeout)
        for n in self.NAMES:
            code, body = mb.req("GET", "%s/%s" % (mb.root, n))
            if code != 200:
                raise RuntimeError("%s HTTP %s" % (n, code))
            if not (isinstance(body, dict) and (body.get("m2m:cnt") or {}).get("rn") == n):
                raise RuntimeError("%s 이름 불일치" % n)
        return base

    def _resolve(self, name, timeout=3):
        box = {}

        def run():
            try:
                box["ip"] = socket.getaddrinfo(name, 7579, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            except OSError as e:
                box["err"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(timeout)
        if "ip" in box:
            return box["ip"]
        raise RuntimeError("이름 조회 실패: %s" % box.get("err", "시간 초과"))

    def _read_cache(self):
        try:
            with open(self.cache_path, encoding="utf-8") as f:
                return f.read().strip() or None
        except OSError:
            return None

    def _write_cache(self, base):
        try:
            with open(self.cache_path, "w", encoding="utf-8") as f:
                f.write(base + "\n")
        except OSError:
            pass

    def step_cache(self):
        base = self._read_cache()
        if not base:
            raise RuntimeError("저장된 주소 없음")
        return self._verify(base)

    def step_mdns(self):
        return self._verify("http://%s:7579" % self._resolve(self.mdns_name))

    def step_udp(self):
        from bean_farm_discover import discover  # 같은 폴더의 서버 담당 제공 모듈
        ip = wlan_ip()
        if not ip:
            raise RuntimeError("wlan0 주소 없음")
        return self._verify(discover(ip, ae=self.ae).rstrip("/"))

    def step_online(self):
        from online_address.bean_address import discover  # 인터넷·cryptography 필요
        return self._verify(discover(ae=self.ae).rstrip("/"))

    def step_fallback(self):
        if not self.fallback:
            raise RuntimeError("지정 주소 없음")
        return self._verify(self.fallback)

    def find(self):
        """성공하면 (base, 단계 이름), 모두 실패하면 (None, None)."""
        import http.client
        steps = (("last", self.step_cache), ("mdns", self.step_mdns), ("udp", self.step_udp),
                 ("online", self.step_online), ("fallback", self.step_fallback))
        for name, fn in steps:
            t0 = time.time()
            try:
                base = fn()
            except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError,
                    http.client.HTTPException, error.URLError) as e:
                self.log("locate_step", step=name, ok=False, error=str(e)[:200],
                         ms=int((time.time() - t0) * 1000))
                continue
            self.log("locate_step", step=name, ok=True, base=base, ms=int((time.time() - t0) * 1000))
            self._write_cache(base)
            return base, name
        return None, None


def con_of(body):
    if not isinstance(body, dict):
        return None, None
    cin = body.get("m2m:cin") or {}
    con = cin.get("con")
    if isinstance(con, str):
        try:
            con = json.loads(con)
        except ValueError:
            pass
    return cin, con


def ct_minus(ct, seconds):
    return (datetime.strptime(ct, "%Y%m%dT%H%M%S") - timedelta(seconds=seconds)).strftime("%Y%m%dT%H%M%S")


class FakeUno:
    """명령을 받으면 즉시 applied ACK. 펌프는 durationMs 뒤 자동 OFF(상태만).
    telemetry_every > 0 이면 그 주기로 모의 측정을 만든다(중지된 센서는 null)."""
    name = "fake-uno"

    def __init__(self, telemetry_every=0, device="bean-01"):
        self.outputs = {"pump": False, "fan": False, "led": False}
        self.sensors_enabled = {k: True for k in SENSOR_FIELDS}
        self.pump_off_at = None
        self.pump_cmd_id = None
        self.every = telemetry_every
        self.device = device
        self.next_t = time.time() + 1 if telemetry_every > 0 else None
        self.n = 0

    def available(self):
        return True

    def _telemetry(self):
        self.n += 1
        base = {"soilRaw": 640 + (self.n % 5) * 3, "temperatureC": 24.5, "humidityPct": 48,
                "lightRaw": 433, "waterOk": True}
        sensors = {f: (base[f] if self.sensors_enabled[k] else None) for k, f in SENSOR_FIELDS.items()}
        return {"v": 1, "type": "telemetry", "device": self.device, "simulated": True,
                "sensors": sensors}

    def _ack(self, cid, reason="ok"):
        return {"v": 1, "type": "ack", "id": cid, "status": "applied", "reason": reason,
                "outputs": dict(self.outputs), "sensorsEnabled": dict(self.sensors_enabled),
                "origin": "fake-uno", "simulated": True}

    def tick(self):
        out = []
        if self.pump_off_at and time.time() >= self.pump_off_at:
            self.outputs["pump"] = False
            self.pump_off_at = None
            out.append(self._ack(self.pump_cmd_id, "pulse-end"))
            self.pump_cmd_id = None
        if self.next_t and time.time() >= self.next_t:
            self.next_t = time.time() + self.every
            out.append(self._telemetry())
        return out

    def send(self, cmd, timeout):
        self.tick()
        t = cmd["target"]
        if t.startswith("sensor."):
            for name in SENSOR_GROUPS.get(t[7:], (t[7:],)):
                self.sensors_enabled[name] = cmd["value"]
        else:
            self.outputs[t] = cmd["value"]
            if t == "pump":
                pulse = cmd["value"] and cmd["durationMs"] > 0
                self.pump_off_at = (time.time() + cmd["durationMs"] / 1000.0) if pulse else None
                self.pump_cmd_id = cmd["id"] if pulse else None  # OFF 명령이 오면 펄스 취소
        return self._ack(cmd["id"])


class SerialUno:
    """USB 시리얼 9600 8N1, 줄바꿈 JSON. 연결이 없으면 available()이 False."""
    name = "serial"

    def __init__(self, port, log):
        self.port_arg = port
        self.log = log
        self.ser = None
        self.pending = []
        self.last_try = 0
        try:
            import serial  # noqa: F401
            self.serial_mod = serial
        except ImportError:
            self.serial_mod = None
            log("serial_module_missing", hint="sudo apt install -y python3-serial")

    def _ports(self):
        if self.port_arg != "auto":
            return [self.port_arg]
        return sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))

    def available(self):
        if self.ser is not None:
            return True
        if self.serial_mod is None or time.time() - self.last_try < 2:
            return False
        self.last_try = time.time()
        for p in self._ports():
            try:
                self.ser = self.serial_mod.Serial(p, 9600, timeout=0.1)
                self.log("uno_connected", port=p)
                time.sleep(2)  # UNO 리셋 대기
                self.ser.reset_input_buffer()
                return True
            except Exception as e:  # noqa: BLE001
                self.log("uno_open_failed", port=p, error=str(e))
        return False

    def _readlines(self):
        out = []
        if self.ser is None:
            return out
        try:
            while True:
                raw = self.ser.readline()
                if not raw:
                    break
                if len(raw) > 512:
                    self.log("serial_line_too_long", length=len(raw))
                    continue
                text = raw.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    out.append(json.loads(text))
                except ValueError:
                    self.log("serial_bad_json", line=text[:200])
        except Exception as e:  # noqa: BLE001
            self.log("uno_disconnected", error=str(e))
            try:
                self.ser.close()
            except Exception:  # noqa: BLE001
                pass
            self.ser = None
        return out

    def tick(self):
        msgs = self.pending + self._readlines()
        self.pending = []
        return msgs

    def send(self, cmd, timeout):
        line = json.dumps(cmd, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            self.ser.write(line.encode("utf-8"))
        except Exception as e:  # noqa: BLE001
            self.log("uno_write_failed", error=str(e))
            self.ser = None
            return None
        end = time.time() + timeout
        while time.time() < end:
            for m in self._readlines():
                if isinstance(m, dict) and m.get("type") == "ack" and m.get("id") == cmd["id"]:
                    return m
                self.pending.append(m)
            if self.ser is None:
                return None
        return "timeout"


def validate(con):
    if not isinstance(con, dict):
        return "con이 JSON 객체가 아님"
    if con.get("type") != "command":
        return "type != command"
    if not isinstance(con.get("id"), str) or not con["id"]:
        return "id 없음"
    t = con.get("target")
    if t not in TARGETS and not (isinstance(t, str) and t.startswith("sensor.")
                                 and (t[7:] in SENSOR_FIELDS or t[7:] in SENSOR_GROUPS)):
        return "target 값 오류"
    if not isinstance(con.get("value"), bool):
        return "value가 불리언이 아님"
    d = con.get("durationMs", 0)
    if not isinstance(d, int) or isinstance(d, bool) or d < 0:
        return "durationMs 오류"
    try:
        parse_iso(str(con.get("expiresAt")))
    except (ValueError, TypeError):
        return "expiresAt 형식 오류"
    return None


def main():
    ap = argparse.ArgumentParser(description="강낭콩팜 &Cube 명령 중계")
    ap.add_argument("--mobius", required=True,
                    help="서버 주소(http://IP:7579) 또는 auto(자동 찾기)")
    ap.add_argument("--fallback", default=None, help="auto에서 모두 실패할 때 쓸 주소(선택)")
    ap.add_argument("--cse", default="Mobius")
    ap.add_argument("--ae", default="bean-farm")
    ap.add_argument("--origin", default="SOrigin")
    ap.add_argument("--fake-uno", action="store_true", help="UNO 대신 즉시 applied ACK")
    ap.add_argument("--fake-telemetry", type=float, default=0,
                    help="가짜 UNO 모의 측정 주기(초). 0이면 보내지 않음")
    ap.add_argument("--serial", default="auto", help="auto 또는 /dev/ttyACM0")
    ap.add_argument("--poll", type=float, default=1.0)
    ap.add_argument("--ack-timeout", type=float, default=2.0)
    ap.add_argument("--http-timeout", type=float, default=3.0, help="Mobius 요청 시간 제한(초)")
    ap.add_argument("--logdir", default="logs")
    a = ap.parse_args()

    log = Log(a.logdir)
    auto = a.mobius.strip().lower() == "auto"
    mb = Mobius("" if auto else a.mobius, a.cse, a.ae, a.origin, timeout=a.http_timeout)
    if auto:
        mb.base = ""
    outbox = Outbox(os.path.join(a.logdir, "outbox.jsonl"), mb, log)
    locator = Locator(a.cse, a.ae, a.origin, os.path.join(a.logdir, "last_mobius.txt"), log,
                      fallback=a.fallback) if auto else None
    uno = FakeUno(a.fake_telemetry) if a.fake_uno else SerialUno(a.serial, log)
    boot_id = "pi-%s-%s" % (datetime.now().strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6])
    seq = 0
    done = OrderedDict()   # 명령 id -> 마지막 ack
    seen = OrderedDict()   # 처리한 리소스 uri

    def on_stop(*_):
        global STOP
        STOP = True
    signal.signal(signal.SIGINT, on_stop)
    signal.signal(signal.SIGTERM, on_stop)

    log("start", mobius=a.mobius, root=(mb.root if not auto else "auto/%s/%s" % (a.cse, a.ae)),
        uno=uno.name, origin=a.origin, bootId=boot_id, logfile=log.path, wlan=wlan_ip())

    def post_ack(ack):
        ack = dict(ack)
        ack["receivedAt"] = iso_ms(now_utc())
        outbox.put("acknowledgements", ack)
        outbox.flush()
        return ack

    def pi_ack(cid, status, reason):
        return {"v": 1, "type": "ack", "id": cid, "status": status, "reason": reason,
                "outputs": None, "origin": "pi"}

    # ---- 서버 주소 상태 (auto) ----
    st = {"need": auto, "running": False, "next_try": 0.0, "backoff_i": 0,
          "fails": 0, "wlan": wlan_ip(), "wlan_checked": 0.0, "result": None}
    BACKOFF = (30, 60, 120, 240, 300)

    def locate_worker():
        base, how = locator.find()
        st["result"] = (base, how)
        st["running"] = False

    def address_tick():
        """auto 모드: 재탐색 조건 확인, 탐색 스레드 관리, 결과 반영."""
        if not auto:
            return
        now = time.time()
        if now - st["wlan_checked"] >= 5:
            st["wlan_checked"] = now
            ip = wlan_ip()
            if ip != st["wlan"]:
                log("wlan_changed", old=st["wlan"], new=ip)
                st["wlan"] = ip
                if ip:
                    st["need"], st["next_try"], st["backoff_i"] = True, 0.0, 0
        if st["result"] is not None:
            base, how = st["result"]
            st["result"] = None
            if base:
                if base != mb.base:
                    log("server_address", base=base, via=how, previous=mb.base or None)
                mb.set_base(base)
                st["need"], st["fails"], st["backoff_i"] = False, 0, 0
            else:
                wait = BACKOFF[min(st["backoff_i"], len(BACKOFF) - 1)]
                st["backoff_i"] += 1
                st["next_try"] = now + wait
                log("locate_failed", retry_s=wait)
        if st["need"] and not st["running"] and now >= st["next_try"]:
            st["running"] = True
            log("locate_start", reason=("start" if not mb.base else "reconnect"))
            threading.Thread(target=locate_worker, daemon=True).start()

    def net_result(ok):
        """연결 성공/실패 기록. auto에서 연속 2회 실패하면 재탐색."""
        if ok:
            st["fails"] = 0
            return
        st["fails"] += 1
        if auto and st["fails"] >= 2 and not st["need"]:
            log("reconnect_needed", consecutive_failures=st["fails"])
            st["need"], st["next_try"], st["backoff_i"] = True, 0.0, 0

    def serve_uno():
        """UNO 연결 확인·수신. 서버 주소가 없어도 계속 실행."""
        nonlocal seq
        if not a.fake_uno:
            uno.available()  # 포트 열기·재연결(2초 간격). v4까지는 명령이 와야 열렸음
        for m in uno.tick():
            if isinstance(m, dict) and m.get("type") == "telemetry":
                seq += 1
                m.setdefault("bootId", boot_id)
                m.setdefault("seq", seq)
                m["receivedAt"] = iso_ms(now_utc())
                m.setdefault("simulated", False)
                outbox.put("telemetry", m)
            elif isinstance(m, dict) and m.get("type") == "ack":
                latest = post_ack(m)
                if m.get("id"):
                    done[m["id"]] = latest
            elif isinstance(m, dict) and m.get("type") == "boot":
                log("uno_boot")

    # 1) 서버 주소 확보 + 리소스 확인 (그동안 UNO 수신·보관은 계속)
    while not STOP:
        address_tick()
        serve_uno()
        if mb.base and not st["running"] and not st["need"]:
            try:
                codes = {c: mb.req("GET", "%s/%s" % (mb.root, c))[0]
                         for c in ("telemetry", "commands", "acknowledgements")}
            except (error.URLError, OSError) as e:
                codes = {"error": str(e)}
            if all(v == 200 for v in codes.values()):
                log("resources_ok", http=codes, base=mb.base)
                break
            log("resources_wait", http=codes, retry_s=5)
            net_result(False)
            end = time.time() + 5
            while not STOP and time.time() < end:
                serve_uno()
                time.sleep(0.2)
        else:
            time.sleep(0.2)

    # 2) 시작 지점: 현재 최신 명령은 실행하지 않음
    last_ct = None
    if not STOP:
        code, body = mb.req("GET", "%s/commands/la" % mb.root)
        if code == 200:
            cin, _ = con_of(body)
            last_ct = cin.get("ct")
            if cin.get("ri"):
                seen[cin["ri"]] = True
            log("start_point", existing_latest_ct=last_ct, note="이 시각 이전 명령은 실행하지 않음")
        else:
            last_ct = now_utc().strftime("%Y%m%dT%H%M%S")
            log("start_point", existing_latest_ct=None, http=code, using_utc_now=last_ct)
        # 시작 시점에 조회되는 명령은 모두 '이미 있던 것'으로 표시
        q = parse.urlencode({"fu": 1, "ty": 4, "cra": ct_minus(last_ct, 1), "lim": 50})
        code, body = mb.req("GET", "%s/commands?%s" % (mb.root, q))
        pre = body.get("m2m:uril", []) if (code == 200 and isinstance(body, dict)) else []
        for u in (pre.split() if isinstance(pre, str) else pre):
            seen[u] = True
        log("discovery_check", http=code, preexisting=len(seen))

    def handle(con, ct, uri):
        err = validate(con)
        cid = con.get("id") if isinstance(con, dict) else None
        if err:
            log("command_invalid", uri=uri, ct=ct, error=err)
            if isinstance(cid, str) and cid:
                done[cid] = post_ack(pi_ack(cid, "rejected", "invalid: " + err))
            return
        log("command_received", id=cid, target=con["target"], value=con["value"],
            durationMs=con.get("durationMs", 0), expiresAt=con["expiresAt"], ct=ct)
        if cid in done:
            log("command_duplicate", id=cid, note="UNO로 보내지 않고 기존 결과 재회신")
            post_ack(done[cid])
            return
        if now_utc() >= parse_iso(con["expiresAt"]):
            done[cid] = post_ack(pi_ack(cid, "rejected", "expired"))
            return
        if not uno.available():
            done[cid] = post_ack(pi_ack(cid, "rejected", "uno-unavailable"))
            return
        if now_utc() >= parse_iso(con["expiresAt"]):  # UNO로 보내기 직전 재검사
            done[cid] = post_ack(pi_ack(cid, "rejected", "expired"))
            return
        cmd = {"v": 1, "type": "command", "id": cid, "target": con["target"],
               "value": con["value"], "durationMs": con.get("durationMs", 0)}
        res = uno.send(cmd, a.ack_timeout)
        if res is None:
            ack = pi_ack(cid, "rejected", "uno-unavailable")
        elif res == "timeout":
            ack = pi_ack(cid, "unknown", "ack-timeout")
        else:
            ack = res
        done[cid] = post_ack(ack)
        while len(done) > 200:
            done.popitem(last=False)

    # 3) 반복: UNO 수신 처리 + 명령 조회
    while not STOP:
        address_tick()
        serve_uno()
        fr = outbox.flush()
        if fr == "fail":
            net_result(False)
        if not mb.base:
            time.sleep(a.poll)
            continue
        try:
            q = parse.urlencode({"fu": 1, "ty": 4, "cra": ct_minus(last_ct, 1), "lim": 50})
            code, body = mb.req("GET", "%s/commands?%s" % (mb.root, q))
            uris = body.get("m2m:uril", []) if (code == 200 and isinstance(body, dict)) else None
            if uris is None:
                log("discovery_failed", http=code, body=str(body)[:200])
                if isinstance(code, int) and code >= 500:
                    net_result(False)
            else:
                net_result(True)
                if isinstance(uris, str):
                    uris = uris.split()
                items = []
                for u in uris:
                    if u in seen:
                        continue
                    c2, b2 = mb.req("GET", mb.resource_url(u))
                    cin, con = con_of(b2)
                    if c2 != 200:
                        log("command_fetch_failed", uri=u, http=c2)
                        continue
                    for key in (u, cin.get("ri")):
                        if key:
                            seen[key] = True
                    ct = cin.get("ct", "")
                    items.append((ct, cin.get("rn", ""), u, con))
                for ct, _, u, con in sorted(items):
                    handle(con, ct, u)
                    if ct and ct > last_ct:
                        last_ct = ct
                while len(seen) > 1000:
                    seen.popitem(last=False)
        except (error.URLError, OSError) as e:
            log("poll_error", error=str(e))
            net_result(False)
            time.sleep(2)
        except ValueError as e:
            log("poll_error", error=str(e))
            time.sleep(2)
        time.sleep(a.poll)

    log("stop")


if __name__ == "__main__":
    main()
