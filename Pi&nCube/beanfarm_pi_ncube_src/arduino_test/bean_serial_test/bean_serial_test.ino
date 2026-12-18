// 강낭콩팜 Pi 시리얼 연동 시험용 스케치 (임의 Arduino UNO/Nano, 센서·릴레이 없이)
// - 5초마다 모의 측정(telemetry, simulated:true) 전송
// - Pi가 보내는 명령 7종(sensor.soil/air/light/water, pump/fan/led) 수신 → 같은 id로 ACK
// - 펌프 ON(durationMs) 후 자동 OFF + 같은 id로 pulse-end ACK
// - 펌프 상태는 보드 내장 LED(13번)로 표시
// 규격: 9600bps 8N1, JSON 한 줄 + '\n', 한 줄 최대 255바이트
// 외부 라이브러리 필요 없음

const unsigned long TELEMETRY_MS = 5000;  // 측정 전송 주기
const long MAX_PUMP_MS = 3000;            // 펌프 펄스 상한(임시)
const uint8_t PUMP_PIN = LED_BUILTIN;     // 펌프 대신 내장 LED

bool outPump = false, outFan = false, outLed = false;
bool enSoil = true, enTemp = true, enHumi = true, enLight = true, enWater = true;

bool pulsing = false;
unsigned long pumpStart = 0;
unsigned long pumpDur = 0;
char pumpId[40] = "";

char line[256];
uint8_t len = 0;
bool overflow = false;

unsigned long lastTel = 0;
unsigned int n = 0;

// ---------- 작은 JSON 도우미 (라이브러리 없이 필요한 키만 찾기) ----------
const char* findKey(const char* key) {
  char pat[24];
  snprintf(pat, sizeof(pat), "\"%s\":", key);
  const char* p = strstr(line, pat);
  return p ? p + strlen(pat) : NULL;
}

bool findStr(const char* key, char* out, size_t outLen) {
  const char* p = findKey(key);
  if (!p || *p != '"') return false;
  p++;
  size_t i = 0;
  while (*p && *p != '"' && i < outLen - 1) out[i++] = *p++;
  out[i] = 0;
  return *p == '"';
}

bool findBool(const char* key, bool* out) {
  const char* p = findKey(key);
  if (!p) return false;
  if (strncmp(p, "true", 4) == 0) { *out = true; return true; }
  if (strncmp(p, "false", 5) == 0) { *out = false; return true; }
  return false;  // "true"(문자열) 등은 형식 오류
}

bool findLong(const char* key, long* out) {
  const char* p = findKey(key);
  if (!p || !(*p == '-' || (*p >= '0' && *p <= '9'))) return false;
  *out = atol(p);
  return true;
}

// ---------- 출력 ----------
void printBool(bool b) { Serial.print(b ? F("true") : F("false")); }

void sendAck(const char* id, const char* status, const char* reason) {
  Serial.print(F("{\"v\":1,\"type\":\"ack\",\"id\":\""));
  Serial.print(id);
  Serial.print(F("\",\"status\":\""));
  Serial.print(status);
  Serial.print(F("\",\"reason\":\""));
  Serial.print(reason);
  Serial.print(F("\",\"outputs\":{\"pump\":"));   printBool(outPump);
  Serial.print(F(",\"fan\":"));                   printBool(outFan);
  Serial.print(F(",\"led\":"));                   printBool(outLed);
  Serial.print(F("},\"sensorsEnabled\":{\"soil\":")); printBool(enSoil);
  Serial.print(F(",\"temperature\":"));           printBool(enTemp);
  Serial.print(F(",\"humidity\":"));              printBool(enHumi);
  Serial.print(F(",\"light\":"));                 printBool(enLight);
  Serial.print(F(",\"water\":"));                 printBool(enWater);
  Serial.println(F("},\"simulated\":true}"));
}

void sendTelemetry() {
  n++;
  Serial.print(F("{\"v\":1,\"type\":\"telemetry\",\"simulated\":true,\"sensors\":{\"soilRaw\":"));
  if (enSoil) Serial.print(600 + (n % 10)); else Serial.print(F("null"));
  Serial.print(F(",\"temperatureC\":"));
  if (enTemp) Serial.print(F("24.0")); else Serial.print(F("null"));
  Serial.print(F(",\"humidityPct\":"));
  if (enHumi) Serial.print(50); else Serial.print(F("null"));
  Serial.print(F(",\"lightRaw\":"));
  if (enLight) Serial.print(400 + (n % 5)); else Serial.print(F("null"));
  Serial.print(F(",\"waterOk\":"));
  if (enWater) Serial.print(F("true")); else Serial.print(F("null"));
  Serial.println(F("}}"));
}

void setPump(bool on) {
  outPump = on;
  digitalWrite(PUMP_PIN, on ? HIGH : LOW);
}

// ---------- 명령 처리 ----------
void handleLine() {
  if (!strstr(line, "\"type\":\"command\"")) return;  // 명령이 아니면 무시

  char id[40];
  if (!findStr("id", id, sizeof(id))) return;  // id가 없으면 ACK를 보낼 수 없음

  char target[20];
  bool value;
  long dur = 0;
  if (!findStr("target", target, sizeof(target)) || !findBool("value", &value)) {
    sendAck(id, "rejected", "invalid");
    return;
  }
  findLong("durationMs", &dur);

  if (strcmp(target, "pump") == 0) {
    if (value) {
      if (dur <= 0 || dur > MAX_PUMP_MS) { sendAck(id, "rejected", "over-max"); return; }
      setPump(true);
      pulsing = true;
      pumpStart = millis();
      pumpDur = (unsigned long)dur;
      strncpy(pumpId, id, sizeof(pumpId) - 1);
    } else {
      setPump(false);
      pulsing = false;  // 펄스 중 OFF → 취소(pulse-end 없음)
    }
  } else if (strcmp(target, "fan") == 0) {
    outFan = value;
  } else if (strcmp(target, "led") == 0) {
    outLed = value;
  } else if (strcmp(target, "sensor.soil") == 0) {
    enSoil = value;
  } else if (strcmp(target, "sensor.air") == 0) {
    enTemp = value; enHumi = value;
  } else if (strcmp(target, "sensor.light") == 0) {
    enLight = value;
  } else if (strcmp(target, "sensor.water") == 0) {
    enWater = value;
  } else {
    sendAck(id, "rejected", "invalid");
    return;
  }
  sendAck(id, "applied", "ok");
}

void setup() {
  Serial.begin(9600);
  pinMode(PUMP_PIN, OUTPUT);
  setPump(false);  // 부팅 시 전부 OFF
  Serial.println(F("{\"v\":1,\"type\":\"boot\",\"sketch\":\"bean-serial-test-1\"}"));
  lastTel = millis();
}

void loop() {
  // 1) 수신: 줄 단위, 255바이트 초과 줄은 버리고 다음 줄부터 복구
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n') {
      if (!overflow && len > 0) {
        line[len] = 0;
        handleLine();
      }
      len = 0;
      overflow = false;
    } else if (c != '\r') {
      if (len < sizeof(line) - 1) line[len++] = c;
      else overflow = true;
    }
  }

  // 2) 펌프 펄스 종료
  if (pulsing && millis() - pumpStart >= pumpDur) {
    pulsing = false;
    setPump(false);
    sendAck(pumpId, "applied", "pulse-end");
  }

  // 3) 주기 측정
  if (millis() - lastTel >= TELEMETRY_MS) {
    lastTel = millis();
    sendTelemetry();
  }
}
