// bean_uno_test.ino  - 강낭콩팜 Pi 시리얼 연동 시험용 UNO 스케치
// 실제 센서·릴레이 없이 Pi 중계기(pi_relay.py)와의 USB 규격만 시험한다.
// - 9600bps, JSON 한 줄 + '\n'
// - 5초마다 telemetry (토양·조도는 A0·A1 실제 읽기, 온습도·수위는 고정값), "simulated":true
// - command 수신 → 같은 id로 ack (outputs 3개 + sensorsEnabled 5개)
// - 펌프 ON(durationMs) 후 자동 OFF → 같은 id로 pulse-end ack
// - 펌프 상태를 보드 내장 LED(D13)로 표시
// 실물 스케치가 아니다. 아두이노 담당 스케치가 오면 교체한다.

const unsigned long TELEMETRY_MS = 5000;
const long MAX_PUMP_MS = 3000;
const int PIN_PUMP = 6, PIN_FAN = 7, PIN_LED = 8, PIN_VIS = 13;
const int BUF_LEN = 256;

char buf[BUF_LEN];
int len = 0;
bool overflow = false;

bool outPump = false, outFan = false, outLed = false;
bool enSoil = true, enTemp = true, enHumi = true, enLight = true, enWater = true;

unsigned long lastTel = 0;
unsigned long pumpOffAt = 0;
bool pulsing = false;
char pumpId[40] = "";

void applyOutputs() {
  digitalWrite(PIN_PUMP, outPump ? HIGH : LOW);
  digitalWrite(PIN_FAN, outFan ? HIGH : LOW);
  digitalWrite(PIN_LED, outLed ? HIGH : LOW);
  digitalWrite(PIN_VIS, outPump ? HIGH : LOW);
}

// buf 안에서 key 바로 뒤의 문자열 값을 out에 복사 (key 예: "\"id\":\"")
bool getStr(const char* key, char* out, int outLen) {
  const char* p = strstr(buf, key);
  if (!p) return false;
  p += strlen(key);
  int i = 0;
  while (*p && *p != '"' && i < outLen - 1) out[i++] = *p++;
  out[i] = 0;
  return *p == '"';
}

bool getBool(const char* key, bool* out) {
  const char* p = strstr(buf, key);
  if (!p) return false;
  p += strlen(key);
  while (*p == ' ') p++;
  if (strncmp(p, "true", 4) == 0) { *out = true; return true; }
  if (strncmp(p, "false", 5) == 0) { *out = false; return true; }
  return false;
}

bool getLong(const char* key, long* out) {
  const char* p = strstr(buf, key);
  if (!p) return false;
  p += strlen(key);
  while (*p == ' ') p++;
  if (!(isdigit(*p) || *p == '-')) return false;
  *out = atol(p);
  return true;
}

void printBool(bool b) { Serial.print(b ? F("true") : F("false")); }

void sendAck(const char* id, const char* status, const char* reason) {
  Serial.print(F("{\"v\":1,\"type\":\"ack\",\"id\":\""));
  Serial.print(id);
  Serial.print(F("\",\"status\":\""));
  Serial.print(status);
  Serial.print(F("\",\"reason\":\""));
  Serial.print(reason);
  Serial.print(F("\",\"outputs\":{\"pump\":")); printBool(outPump);
  Serial.print(F(",\"fan\":")); printBool(outFan);
  Serial.print(F(",\"led\":")); printBool(outLed);
  Serial.print(F("},\"sensorsEnabled\":{\"soil\":")); printBool(enSoil);
  Serial.print(F(",\"temperature\":")); printBool(enTemp);
  Serial.print(F(",\"humidity\":")); printBool(enHumi);
  Serial.print(F(",\"light\":")); printBool(enLight);
  Serial.print(F(",\"water\":")); printBool(enWater);
  Serial.println(F("}}"));
}

void sendTelemetry() {
  Serial.print(F("{\"v\":1,\"type\":\"telemetry\",\"simulated\":true,\"sensors\":{\"soilRaw\":"));
  if (enSoil) Serial.print(analogRead(A0)); else Serial.print(F("null"));
  Serial.print(F(",\"temperatureC\":"));
  if (enTemp) Serial.print(24.5, 1); else Serial.print(F("null"));
  Serial.print(F(",\"humidityPct\":"));
  if (enHumi) Serial.print(48); else Serial.print(F("null"));
  Serial.print(F(",\"lightRaw\":"));
  if (enLight) Serial.print(analogRead(A1)); else Serial.print(F("null"));
  Serial.print(F(",\"waterOk\":"));
  if (enWater) Serial.print(F("true")); else Serial.print(F("null"));
  Serial.println(F("}}"));
}

void handleLine() {
  char type[16], id[40], target[20];
  bool value;
  long dur = 0;

  if (!getStr("\"type\":\"", type, sizeof(type)) || strcmp(type, "command") != 0) return;
  if (!getStr("\"id\":\"", id, sizeof(id))) return;  // id가 없으면 ack 불가
  if (!getStr("\"target\":\"", target, sizeof(target)) || !getBool("\"value\":", &value)) {
    sendAck(id, "rejected", "invalid");
    return;
  }
  getLong("\"durationMs\":", &dur);

  if (strcmp(target, "pump") == 0) {
    if (value && dur > MAX_PUMP_MS) { sendAck(id, "rejected", "over-max"); return; }
    outPump = value;
    if (value && dur > 0) {
      pulsing = true;
      pumpOffAt = millis() + (unsigned long)dur;
      strncpy(pumpId, id, sizeof(pumpId) - 1);
      pumpId[sizeof(pumpId) - 1] = 0;
    } else {
      pulsing = false;  // OFF 명령이면 펄스 취소
    }
  } else if (strcmp(target, "fan") == 0) {
    outFan = value;
  } else if (strcmp(target, "led") == 0) {
    outLed = value;
  } else if (strcmp(target, "sensor.soil") == 0) {
    enSoil = value;
  } else if (strcmp(target, "sensor.air") == 0) {
    enTemp = value; enHumi = value;
  } else if (strcmp(target, "sensor.temperature") == 0) {
    enTemp = value;
  } else if (strcmp(target, "sensor.humidity") == 0) {
    enHumi = value;
  } else if (strcmp(target, "sensor.light") == 0) {
    enLight = value;
  } else if (strcmp(target, "sensor.water") == 0) {
    enWater = value;
  } else {
    sendAck(id, "rejected", "invalid");
    return;
  }
  applyOutputs();
  sendAck(id, "applied", "ok");
}

void setup() {
  Serial.begin(9600);
  pinMode(PIN_PUMP, OUTPUT);
  pinMode(PIN_FAN, OUTPUT);
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_VIS, OUTPUT);
  applyOutputs();  // 부팅 시 전부 OFF
  Serial.println(F("{\"v\":1,\"type\":\"boot\"}"));
}

void loop() {
  // 1) 수신: 줄 단위, 길이 초과 줄은 버리고 다음 줄부터 복구
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') {
      if (!overflow && len > 0) { buf[len] = 0; handleLine(); }
      len = 0;
      overflow = false;
    } else if (c != '\r') {
      if (len < BUF_LEN - 1) buf[len++] = c;
      else overflow = true;
    }
  }

  // 2) 펌프 펄스 종료
  if (pulsing && (long)(millis() - pumpOffAt) >= 0) {
    pulsing = false;
    outPump = false;
    applyOutputs();
    sendAck(pumpId, "applied", "pulse-end");
  }

  // 3) 주기 측정
  if (millis() - lastTel >= TELEMETRY_MS) {
    lastTel = millis();
    sendTelemetry();
  }
}
