"""강낭콩팜 로컬 웹 서버. Python 3.9 이상, 외부 패키지 없음."""

import json
import re
import uuid
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

ROOT = "http://127.0.0.1:7579/Mobius/bean-farm"
DEVICES = ("pump", "fan", "led")
SENSOR_TARGETS = ("sensor.soil", "sensor.air", "sensor.light", "sensor.water")
COMMAND_TTL = 5
mode = "manual"
last_water = time.monotonic()
pending = {}
last_sample = None

# 저장한 설정이 없을 때 쓰는 초기값이다. 시연 당시의 토양 기준은 600 ADC였다.
DEFAULTS = dict(soilRaw=700, temperatureC=28, humidityPct=75, lightOn=8, lightOff=20)
limits = dict(
    soilRaw=(0, 1023),
    temperatureC=(0, 50),
    humidityPct=(0, 100),
    lightOn=(0, 23),
    lightOff=(0, 23),
)
rules = DEFAULTS.copy()


def validate_rules(data):
    if not isinstance(data, dict) or data.keys() != DEFAULTS.keys():
        raise ValueError("모든 기준값을 입력하세요")
    for key, (low, high) in limits.items():
        if type(data[key]) is not int or not low <= data[key] <= high:
            raise ValueError(f"{key}: {low}~{high} 사이 정수가 필요합니다")
    if data["lightOn"] == data["lightOff"]:
        raise ValueError("점등과 소등 시각을 다르게 설정하세요")
    return data


# P05 · Mobius 요청마다 개별 요청 ID를 발급한다. 리소스를 만들 때만 ty를 보낸다.
def mob(path, data=None, kind=None):
    headers = {
        "Accept": "application/json",
        "X-M2M-Origin": "SOrigin",
        "X-M2M-RI": uuid.uuid4().hex,
    }
    if kind:
        headers["Content-Type"] = f"application/json;ty={kind}"
    req = Request(
        ROOT + path, headers=headers, data=json.dumps(data).encode() if data else None
    )
    with urlopen(req, timeout=3) as response:
        return json.load(response)


def content(item):
    value = item["con"]
    value = json.loads(value) if isinstance(value, str) else value
    if not isinstance(value, dict):
        raise ValueError("Mobius 데이터 형식을 확인하세요")
    return value


# 각 컨테이너에서 가장 최근에 저장된 값 한 건을 조회한다.
def latest(container):
    try:
        item = mob("/" + container + "/la")["m2m:cin"]
    except HTTPError as exc:
        if exc.code == 404:
            return {}
        raise
    return content(item)


def session(sample):
    if not isinstance(sample, dict):
        return None
    boot = sample.get("bootId")
    simulated = sample.get("simulated")
    if isinstance(boot, str) and boot and type(simulated) is bool:
        return sample.get("device"), boot, simulated


def age_seconds(record):
    try:
        received = datetime.fromisoformat(record["receivedAt"].replace("Z", "+00:00"))
        if received.tzinfo is not None:
            return time.time() - received.timestamp()
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
        pass
    return float("inf")


# P06 · 수신 시각을 기준으로 15초가 지나거나 모의 측정이면 장치를 켜지 않는다.
def fresh(sample):
    return (
        isinstance(sample, dict)
        and sample.get("simulated") is False
        and session(sample) is not None
        and isinstance(sample.get("sensors"), dict)
        and 0 <= age_seconds(sample) < 15
    )


def session_ack(sample, ack):
    """현재 측정과 같은 장치·부팅·실측/모의 구분의 응답만 사용한다."""
    if (
        not isinstance(ack, dict)
        or not isinstance(ack.get("id"), str)
        or not ack["id"]
        or ack.get("status") not in ("applied", "rejected", "unknown")
        or not isinstance(ack.get("sensorsEnabled") or {}, dict)
    ):
        return {}
    current = session(sample)
    # 구형 v4는 ACK에 bootId가 없다. 현재 세션에서 발행한 ID로만 연결한다.
    if current is None or "bootId" not in ack:
        if not any(
            p["session"] == current and p["command"]["id"] == ack["id"]
            for p in pending.values()
        ):
            return {}
        if current is None and ack.get("origin") != "pi":
            return {}
    if current is not None:
        device, boot, simulated = current
        if (
            ack.get("bootId", boot) != boot
            or ack.get("device", device) != device
            or ack.get("simulated", simulated) is not simulated
            or (ack.get("origin") == "fake-uno" and not simulated)
        ):
            return {}
    # Pi가 전달 실패를 보고하거나 종료 ACK가 유실되면 실제 출력은 미확인이다.
    outputs = ack.get("outputs")
    if ack.get("origin") == "pi" or ack.get("status") == "unknown":
        return dict(ack, outputs=None, sensorsEnabled=None)
    if not isinstance(outputs, dict):
        return dict(ack, outputs=None)
    if outputs.get("pump") is True and not 0 <= age_seconds(ack) < 3:
        return dict(ack, outputs=dict(outputs, pump=None))
    return ack


# 수위 측정 중지 직후에는 이전 측정값이 남아 있어도 급수를 보류한다.
def water_ready(sample, ack):
    if (sample.get("sensors") or {}).get("waterOk") is not True:
        return False
    if (ack.get("sensorsEnabled") or {}).get("water") is False:
        return False
    # 중지 명령과 다음 측정 사이에 직전의 '수위 충분' 값으로 급수하지 않는다.
    water = pending.get("sensor.water")
    if water and water["session"] == session(sample):
        cmd = water["command"]
        cutoff = datetime.fromisoformat(cmd["expiresAt"])
        if cmd["value"]:
            cutoff -= timedelta(seconds=COMMAND_TTL)
        if datetime.fromisoformat(sample["receivedAt"].replace("Z", "+00:00")) < cutoff:
            return False
    return True


# 수동 요청과 자동 판단이 공유하는 명령 발행 경로다. ON 요청에 보호 조건을 적용한다.
def command(target, value, sample, ack=None):
    global last_water
    if target not in DEVICES + SENSOR_TARGETS or type(value) is not bool:
        raise ValueError("장치 또는 명령값 오류")
    if (
        target in DEVICES
        and value
        and (not fresh(sample) or (target == "pump" and not water_ready(sample, ack or {})))
    ):
        raise ValueError("최근 실측값과 수위를 확인하세요")
    now = time.monotonic()
    if target == "pump" and value and now - last_water < 60:
        raise ValueError("급수 후 재측정 대기 중")
    msg = dict(
        v=1,
        type="command",
        id=uuid.uuid4().hex,
        target=target,
        value=value,
        durationMs=2000 if target == "pump" and value else 0,
        expiresAt=(datetime.now(timezone.utc) + timedelta(seconds=COMMAND_TTL)).isoformat(),
    )
    mob("/commands", {"m2m:cin": {"con": json.dumps(msg)}}, 4)
    pending[target] = dict(command=msg, session=session(sample), reply={})
    if target == "pump" and value:
        last_water = now
    return msg


# P05 · 명령 ID로 응답을 대조해 화면에 보낼 상태를 구성한다.
def dashboard_state():
    sample = latest("telemetry")
    newest = latest("acknowledgements")
    ack = session_ack(sample, newest)
    active = {k: p for k, p in pending.items() if p["session"] == session(sample)}
    by_id = {p["command"]["id"]: p for p in active.values()}

    def remember(raw, wanted):
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("id"), str)
            or raw["id"] not in wanted
        ):
            return
        # USB가 끊기면 Pi 세션은 먼저 바뀌고 새 측정은 오지 않는다.
        # 이 경우에도 같은 명령의 실패 사유는 표시하되 출력 판정에는 쓰지 않는다.
        failure = (
            raw.get("origin") == "pi"
            and raw.get("status") in ("rejected", "unknown")
            and raw.get("simulated") is sample.get("simulated")
        )
        if failure or session_ack(sample, raw):
            wanted[raw["id"]]["reply"] = {k: raw.get(k) for k in ("id", "status", "reason")}

    remember(newest, by_id)

    # 여러 명령이 한꺼번에 처리되면 /la에는 마지막 응답만 남는다.
    # 미확인 명령이 있을 때만 최근 CIN을 한 번에 조회하고 대상별로 보관한다.
    since = datetime.now(timezone.utc) - timedelta(seconds=30)
    missing = {}
    for i, p in by_id.items():
        cmd = p["command"]
        pulse = cmd["target"] == "pump" and cmd["value"] and p["reply"].get("reason") == "ok"
        if (
            i != ack.get("id")
            and (not p["reply"] or pulse)
            and datetime.fromisoformat(cmd["expiresAt"]) >= since
        ):
            missing[i] = p
    if missing and newest:
        cutoff = (since - timedelta(seconds=COMMAND_TTL)).strftime("%Y%m%dT%H%M%S")
        try:
            result = mob("/acknowledgements?fu=2&rcn=4&ty=4&cra=" + cutoff + "&lim=64")
            rows = result["m2m:rsp"].get("m2m:cin", [])
            for row in sorted(rows, key=lambda item: item["rn"]):
                try:
                    remember(content(row), missing)
                except (ValueError, KeyError, TypeError):
                    continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # 이력 조회가 실패해도 현재 측정과 최신 ACK를 표시한다.
    return dict(
        mode=mode,
        telemetry=sample,
        fresh=fresh(sample),
        ack=ack,
        commands={k: p["command"] for k, p in active.items()},
        replies={k: p["reply"] for k, p in active.items() if p["reply"]},
    )


# P06 · 측정 한 건당 한 번 판단한다. 급수는 시간 간격을, 조명과 팬은 직전 출력을 확인한다.
def tick():
    global last_sample
    sample = latest("telemetry")
    if mode != "auto" or not fresh(sample):
        return
    key = (session(sample), sample.get("seq"))
    if key == last_sample:
        return
    sensors = sample.get("sensors", {})
    ack = session_ack(sample, latest("acknowledgements"))
    last_sample = key
    outputs = ack.get("outputs") or {}
    enabled = ack.get("sensorsEnabled") or {}
    # 보정 전 시험 기준. null은 측정 중지로 취급한다.
    if (
        water_ready(sample, ack)
        and enabled.get("soil") is not False
        and type(sensors.get("soilRaw")) is int
        and sensors["soilRaw"] >= rules["soilRaw"]
        and time.monotonic() - last_water >= 60
    ):
        command("pump", True, sample, ack)
    hour = (datetime.now(timezone.utc) + timedelta(hours=9)).hour
    start, end = rules["lightOn"], rules["lightOff"]
    desired = {"led": start <= hour < end if start < end else hour >= start or hour < end}
    if (
        enabled.get("temperature") is not False
        and enabled.get("humidity") is not False
        and all(type(sensors.get(k)) in (int, float) for k in ("temperatureC", "humidityPct"))
    ):
        desired["fan"] = (
            sensors["temperatureC"] >= rules["temperatureC"]
            or sensors["humidityPct"] >= rules["humidityPct"]
        )
    for device, value in desired.items():
        if outputs.get(device) is not value:
            command(device, value, sample)


# P05 · 대시보드가 사용하는 상태·설정·명령 API와 이력 조회 경로
class Handler(BaseHTTPRequestHandler):
    def reply(self, code, data, mime="application/json"):
        raw = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        try:
            history = re.fullmatch(
                r"/history/Mobius/bean-farm(/(?:telemetry|acknowledgements)(?:/[-\w]+|\?fu=1&ty=4&cra=\d{8}T\d{6}&crb=\d{8}T\d{6}&lim=1000))",
                self.path,
            )
            if history:
                return self.reply(200, mob(history.group(1)))
            if self.path == "/":
                return self.reply(
                    200, Path(__file__).with_name("index.html").read_bytes(), "text/html"
                )
            if self.path == "/api/settings":
                return self.reply(200, rules)
            if self.path == "/api/state":
                return self.reply(200, dashboard_state())
            self.reply(404, {})
        except (OSError, ValueError, KeyError) as exc:
            self.reply(503, {"error": str(exc)})

    def do_POST(self):
        global mode, last_sample
        try:
            if self.headers.get("Content-Type") != "application/json" or self.headers.get(
                "Origin"
            ) not in (None, "http://127.0.0.1:7580"):
                return self.reply(403, {})
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= 1024:
                return self.reply(400, {})
            body = json.loads(self.rfile.read(n))
            if self.path == "/api/settings":
                updated = validate_rules(body)
                mob("/settings", {"m2m:cin": {"con": json.dumps(updated)}}, 4)
                rules.update(updated)
                return self.reply(200, rules)
            if self.path == "/api/mode" and body.get("mode") in ("auto", "manual"):
                mode = body["mode"]
                last_sample = None
                return self.reply(200, {"mode": mode})
            if self.path == "/api/sensors":
                target = body["target"]
                if target not in SENSOR_TARGETS:
                    raise ValueError("센서 이름을 확인하세요")
                return self.reply(202, command(target, body["value"], latest("telemetry")))
            if self.path == "/api/commands" and mode == "manual":
                if body["target"] not in DEVICES:
                    raise ValueError("출력 장치 이름을 확인하세요")
                sample = latest("telemetry")
                ack = (
                    session_ack(sample, latest("acknowledgements"))
                    if body["target"] == "pump" and body["value"] is True
                    else None
                )
                return self.reply(202, command(body["target"], body["value"], sample, ack))
            self.reply(409, {"error": "모드와 요청을 확인하세요"})
        except (ValueError, KeyError, AttributeError) as exc:
            self.reply(400, {"error": str(exc)})
        except OSError as exc:
            self.reply(503, {"error": str(exc)})


if __name__ == "__main__":
    mob("")
    for name in ("telemetry", "commands", "acknowledgements", "settings"):
        try:
            mob("", {"m2m:cnt": {"rn": name}}, 3)
        except HTTPError as exc:
            if exc.code != 409:
                raise
            mob("/" + name)["m2m:cnt"]
    saved = latest("settings")
    if saved:
        rules.update(validate_rules(saved))
    server = HTTPServer(("127.0.0.1", 7580), Handler)
    server.timeout = 1
    print("http://127.0.0.1:7580", flush=True)
    while True:
        server.handle_request()
        if mode == "auto":
            try:
                tick()
            except (OSError, ValueError, KeyError) as exc:
                print(exc, flush=True)
