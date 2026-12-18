/*
 * 강낭콩 팜 | UNO v1.1 병합본 (LCD 통신 분리 + 저수위 0.4초 디바운스 + 급수 6초 상한)
 * 핀맵: A0(토양), A1(조도), D2(DHT11), D3(수위), A4/A5(I2C LCD), D6(펌프), D7(팬), D8(LED)
 * 요구사항: Arduino UNO R3, Wire 타임아웃 지원 Arduino AVR Boards, DHT sensor library
 * 주의: 시리얼에 디버그 문구 출력 금지 (Pi에서 serial_bad_json 발생 방지)
 */

#include <Wire.h>
#include <DHT.h>
#include <string.h>
#include <stdlib.h>

// ======================== 현장 설정 (반영 완료) ========================
const bool WATER_OK_WHEN_LOW = false;          // 부표 올림 = HIGH = OK
const bool RELAY_ACTIVE_LOW  = false;          // 3채널 모두 HIGH 트리거 (HIGH = ON)
const uint8_t LCD_ADDR       = 0x27;           // LCD 안 나오면 0x3F로 변경
const unsigned long LCD_TIMEOUT_US = 3000UL;   // Wire 대기 제한 (3ms)
const unsigned long LCD_RETRY_MS   = 10000UL;  // 장애 시 LCD만 10초 후 재시도

const unsigned long TELEMETRY_INTERVAL_MS = 5000; // 5초 주기 (서버 만료 15초 미만)
const unsigned long MAX_PUMP_MS           = 6000; // 펌프 최대 급수 시간 상한 (서버와 맞출 것)
const unsigned long LOW_WATER_DEBOUNCE_MS = 400;  // 0.4초 이상 연속 저수위일 때만 차단
// =====================================================================

// 핀 정의
const int PIN_SOIL  = A0;
const int PIN_LIGHT = A1;
const int PIN_DHT   = 2;
const int PIN_WATER = 3;
const int PIN_PUMP  = 6;
const int PIN_FAN   = 7;
const int PIN_LED   = 8;

DHT dht(PIN_DHT, DHT11);

// 센서 활성화 상태 (부팅 시 전부 true)
bool enSoil  = true;
bool enAir   = true; // temperature + humidity 통합 제어 (sensor.air)
bool enLight = true;
bool enWater = true;

// 출력 상태 (부팅 시 전부 false)
bool outPump = false;
bool outFan  = false;
bool outLed  = false;

// 펌프 펄스 및 저수위 디바운스 관리
bool pumpPulseActive = false;
unsigned long pumpStartMs = 0;
unsigned long pumpDurationMs = 0;
char activePumpId[48] = "";

bool lowWaterPending = false;
unsigned long lowWaterSinceMs = 0;

// 타이머 & 시리얼 수신 버퍼 (256B 제한)
unsigned long lastTelemetryMs = 0;
char rxBuf[256];
uint16_t rxLen = 0;
bool rxOverflow = false;

// ------------------------ 하드웨어 제어 헬퍼 ------------------------
void writeRelay(int pin, bool on) {
  if (RELAY_ACTIVE_LOW) {
    digitalWrite(pin, on ? LOW : HIGH);
  } else {
    digitalWrite(pin, on ? HIGH : LOW);
  }
}

void setPump(bool on) {
  outPump = on;
  writeRelay(PIN_PUMP, on);
  if (!on) {
    lowWaterPending = false;
  }
}

void setFan(bool on) {
  outFan = on;
  writeRelay(PIN_FAN, on);
}

void setLed(bool on) {
  outLed = on;
  writeRelay(PIN_LED, on);
}

bool readWaterOk() {
  int raw = digitalRead(PIN_WATER);
  return WATER_OK_WHEN_LOW ? (raw == LOW) : (raw == HIGH);
}

// ------------------------ LCD 전용 작업 ------------------------
char lcdRows[2][17];
uint8_t lcdPos = 34;  // 한 행마다 커서 명령 1개 + 문자 16개. 34면 완료
uint8_t lcdInitStep = 0;
unsigned long lcdLastMs = 0;
unsigned long lcdWaitMs = 50;  // 전원 인가 후 최초 대기

void queueLcd(bool airEnabled, bool dhtValid, float tempC, float humiPct) {
  char *line1 = lcdRows[0], *line2 = lcdRows[1];
  if (!airEnabled) {
    strcpy(line1, "TEMP: OFF");
    strcpy(line2, "HUMI: OFF");
  } else if (!dhtValid) {
    strcpy(line1, "TEMP: ERR");
    strcpy(line2, "HUMI: ERR");
  } else {
    char tStr[8];
    dtostrf(tempC, 4, 1, tStr);
    snprintf(line1, 17, "TEMP: %s C", tStr);
    snprintf(line2, 17, "HUMI: %d %%", (int)round(humiPct));
  }
  for (uint8_t row = 0; row < 2; ++row) {
    size_t len = strlen(lcdRows[row]);
    memset(lcdRows[row] + len, ' ', 16 - len);
    lcdRows[row][16] = '\0';
  }
  lcdPos = 0;
}

void lcdNibble(uint8_t bits) {
  Wire.write(bits);
  Wire.write((uint8_t)(bits | 0x04));
  Wire.write(bits);
}

bool lcdWrite(uint8_t value, bool data, bool singleNibble, bool idle) {
  if (digitalRead(SDA) == LOW || digitalRead(SCL) == LOW) return false;
  Wire.clearWireTimeoutFlag();
  Wire.beginTransmission(LCD_ADDR);
  const uint8_t control = data ? 0x09 : 0x08;
  if (idle) {
    Wire.write(control);
  } else {
    lcdNibble((value & 0xF0) | control);
    if (!singleNibble) lcdNibble((value << 4) | control);
  }
  uint8_t status = Wire.endTransmission();
  return status == 0 && !Wire.getWireTimeoutFlag();
}

void serviceLcd() {
  if (outPump || lcdPos >= 34 || millis() - lcdLastMs < lcdWaitMs) return;
  static const uint8_t init[] = {0, 0x30, 0x30, 0x30, 0x20, 0x28, 0x08, 0x01, 0x06, 0x0C};
  static const uint8_t waitMs[] = {5, 6, 2, 2, 2, 2, 2, 4, 2, 2};
  bool ok;
  if (lcdInitStep < sizeof(init)) {
    ok = lcdWrite(init[lcdInitStep], false, lcdInitStep <= 4, lcdInitStep == 0);
    if (ok) lcdWaitMs = waitMs[lcdInitStep++];
  } else {
    uint8_t row = lcdPos / 17, col = lcdPos % 17;
    uint8_t value = col ? lcdRows[row][col - 1] : (row ? 0xC0 : 0x80);
    ok = lcdWrite(value, col != 0, false, false);
    if (ok) {
      ++lcdPos;
      lcdWaitMs = 2;
    }
  }
  lcdLastMs = millis();
  if (!ok) {
    lcdInitStep = 0;
    lcdPos = 0;
    lcdWaitMs = LCD_RETRY_MS;
  }
}

// ------------------------ JSON 송신 헬퍼 ------------------------
void sendBoot() {
  Serial.print(F("{\"v\":1,\"type\":\"boot\"}\n"));
}

void sendAck(const char* id, const char* status, const char* reason) {
  Serial.print(F("{\"v\":1,\"type\":\"ack\",\"id\":\""));
  Serial.print(id);
  Serial.print(F("\",\"status\":\""));
  Serial.print(status);
  Serial.print(F("\",\"reason\":\""));
  Serial.print(reason);
  Serial.print(F("\",\"outputs\":{\"pump\":"));
  Serial.print(outPump ? F("true") : F("false"));
  Serial.print(F(",\"fan\":"));
  Serial.print(outFan ? F("true") : F("false"));
  Serial.print(F(",\"led\":"));
  Serial.print(outLed ? F("true") : F("false"));
  Serial.print(F("},\"sensorsEnabled\":{\"soil\":"));
  Serial.print(enSoil ? F("true") : F("false"));
  Serial.print(F(",\"temperature\":"));
  Serial.print(enAir ? F("true") : F("false"));
  Serial.print(F(",\"humidity\":"));
  Serial.print(enAir ? F("true") : F("false"));
  Serial.print(F(",\"light\":"));
  Serial.print(enLight ? F("true") : F("false"));
  Serial.print(F(",\"water\":"));
  Serial.print(enWater ? F("true") : F("false"));
  Serial.print(F("}}\n"));
}

void sendTelemetry() {
  int soilRaw  = enSoil  ? analogRead(PIN_SOIL)  : -1;
  int lightRaw = enLight ? analogRead(PIN_LIGHT) : -1;

  float tempC = NAN, humiPct = NAN;
  bool dhtValid = false;
  if (enAir) {
    tempC   = dht.readTemperature();
    humiPct = dht.readHumidity();
    if (!isnan(tempC) && !isnan(humiPct) && humiPct >= 0.0 && humiPct <= 100.0) {
      dhtValid = true;
    }
  }

  bool waterOk = enWater ? readWaterOk() : false;

  Serial.print(F("{\"v\":1,\"type\":\"telemetry\",\"sensors\":{\"soilRaw\":"));
  if (enSoil) Serial.print(soilRaw); else Serial.print(F("null"));

  Serial.print(F(",\"temperatureC\":"));
  if (enAir && dhtValid) Serial.print(tempC, 1); else Serial.print(F("null"));

  Serial.print(F(",\"humidityPct\":"));
  if (enAir && dhtValid) Serial.print((int)round(humiPct)); else Serial.print(F("null"));

  Serial.print(F(",\"lightRaw\":"));
  if (enLight) Serial.print(lightRaw); else Serial.print(F("null"));

  Serial.print(F(",\"waterOk\":"));
  if (enWater) Serial.print(waterOk ? F("true") : F("false")); else Serial.print(F("null"));

  Serial.print(F("}}\n"));
  queueLcd(enAir, dhtValid, tempC, humiPct);
}

// ------------------------ 경량 JSON 파싱 헬퍼 ------------------------
const char* findJsonValue(const char* json, const char* key) {
  char pat[24];
  snprintf(pat, sizeof(pat), "\"%s\"", key);
  const char* p = strstr(json, pat);
  if (!p) return NULL;
  p += strlen(pat);
  while (*p == ' ' || *p == '\t') p++;
  if (*p != ':') return NULL;
  p++;
  while (*p == ' ' || *p == '\t') p++;
  return p;
}

bool extractJsonString(const char* json, const char* key, char* out, size_t outSize) {
  const char* p = findJsonValue(json, key);
  if (!p || *p != '"') return false;
  p++;
  size_t i = 0;
  while (*p && *p != '"' && i + 1 < outSize) {
    out[i++] = *p++;
  }
  out[i] = '\0';
  return (*p == '"');
}

bool extractJsonBool(const char* json, const char* key, bool& out) {
  const char* p = findJsonValue(json, key);
  if (!p) return false;
  if (strncmp(p, "true", 4) == 0)  { out = true;  return true; }
  if (strncmp(p, "false", 5) == 0) { out = false; return true; }
  return false;
}

bool extractJsonLong(const char* json, const char* key, long& out) {
  const char* p = findJsonValue(json, key);
  if (!p) return false;
  char* endPtr = NULL;
  long val = strtol(p, &endPtr, 10);
  if (endPtr == p) return false;
  out = val;
  return true;
}

// ------------------------ 명령 처리 ------------------------
void handleJsonLine(const char* line) {
  char typeBuf[16] = "";
  if (!extractJsonString(line, "type", typeBuf, sizeof(typeBuf))) return;
  if (strcmp(typeBuf, "command") != 0) return;

  char idBuf[48] = "";
  char targetBuf[20] = "";
  bool valBool = false;
  long durationMs = 0;

  if (!extractJsonString(line, "id", idBuf, sizeof(idBuf))) return;
  if (!extractJsonString(line, "target", targetBuf, sizeof(targetBuf))) {
    sendAck(idBuf, "rejected", "bad-target");
    return;
  }
  if (!extractJsonBool(line, "value", valBool)) {
    sendAck(idBuf, "rejected", "bad-value");
    return;
  }
  extractJsonLong(line, "durationMs", durationMs);

  // 1) 센서 4종 제어
  if (strcmp(targetBuf, "sensor.soil") == 0) {
    enSoil = valBool;
    sendAck(idBuf, "applied", "ok");
  } else if (strcmp(targetBuf, "sensor.air") == 0) {
    enAir = valBool;
    sendAck(idBuf, "applied", "ok");
    if (!enAir) queueLcd(false, false, NAN, NAN);
  } else if (strcmp(targetBuf, "sensor.light") == 0) {
    enLight = valBool;
    sendAck(idBuf, "applied", "ok");
  } else if (strcmp(targetBuf, "sensor.water") == 0) {
    enWater = valBool;
    sendAck(idBuf, "applied", "ok");
  }
  // 2) 펌프 제어 (저수위 차단 + 최대 펄스 보호)
  else if (strcmp(targetBuf, "pump") == 0) {
    if (valBool) {
      if (!enWater || !readWaterOk()) {
        sendAck(idBuf, "rejected", "low-water");
        return;
      }
      if (durationMs <= 0 || durationMs > (long)MAX_PUMP_MS) {
        sendAck(idBuf, "rejected", "over-max");
        return;
      }
      lowWaterPending = false;
      setPump(true);
      pumpPulseActive = true;
      pumpStartMs = millis();
      pumpDurationMs = (unsigned long)durationMs;
      strncpy(activePumpId, idBuf, sizeof(activePumpId) - 1);
      activePumpId[sizeof(activePumpId) - 1] = '\0';
      sendAck(idBuf, "applied", "ok");
    } else {
      setPump(false);
      pumpPulseActive = false;
      activePumpId[0] = '\0';
      sendAck(idBuf, "applied", "ok");
    }
  }
  // 3) 팬 제어
  else if (strcmp(targetBuf, "fan") == 0) {
    setFan(valBool);
    sendAck(idBuf, "applied", "ok");
  }
  // 4) LED 제어
  else if (strcmp(targetBuf, "led") == 0) {
    setLed(valBool);
    sendAck(idBuf, "applied", "ok");
  }
  else {
    sendAck(idBuf, "rejected", "bad-target");
  }
}

// ------------------------ setup & loop ------------------------
void setup() {
  writeRelay(PIN_PUMP, false); pinMode(PIN_PUMP, OUTPUT);
  writeRelay(PIN_FAN,  false); pinMode(PIN_FAN,  OUTPUT);
  writeRelay(PIN_LED,  false); pinMode(PIN_LED,  OUTPUT);

  pinMode(PIN_WATER, INPUT_PULLUP);
  Serial.begin(9600);
  dht.begin();

  sendBoot();
  Wire.begin();
  Wire.setWireTimeout(LCD_TIMEOUT_US, true);
  lcdLastMs = millis();
  lastTelemetryMs = millis() - TELEMETRY_INTERVAL_MS;
}

void loop() {
  // 1) 시리얼 논블로킹 수신
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n') {
      if (!rxOverflow && rxLen > 0) {
        rxBuf[rxLen] = '\0';
        handleJsonLine(rxBuf);
      }
      rxLen = 0;
      rxOverflow = false;
    } else if (c != '\r') {
      if (!rxOverflow) {
        if (rxLen < sizeof(rxBuf) - 1) {
          rxBuf[rxLen++] = c;
        } else {
          rxOverflow = true;
        }
      }
    }
  }

  unsigned long now = millis();

  // 2) 펌프 가동 중 실시간 보호 감시 (저수위 0.4초 디바운스 + 펄스 시간 만료)
  if (outPump) {
    if (!enWater) {
      setPump(false);
      pumpPulseActive = false;
      if (activePumpId[0] != '\0') {
        sendAck(activePumpId, "applied", "low-water-stop");
        activePumpId[0] = '\0';
      }
    } else if (!readWaterOk()) {
      if (!lowWaterPending) {
        lowWaterPending = true;
        lowWaterSinceMs = now;
      } else if (now - lowWaterSinceMs >= LOW_WATER_DEBOUNCE_MS) {
        setPump(false);
        pumpPulseActive = false;
        if (activePumpId[0] != '\0') {
          sendAck(activePumpId, "applied", "low-water-stop");
          activePumpId[0] = '\0';
        }
      }
    } else {
      lowWaterPending = false;
    }

    if (outPump && pumpPulseActive && (now - pumpStartMs >= pumpDurationMs)) {
      setPump(false);
      pumpPulseActive = false;
      if (activePumpId[0] != '\0') {
        sendAck(activePumpId, "applied", "pulse-end");
        activePumpId[0] = '\0';
      }
    }
  }

  // 3) 5초 주기 telemetry 먼저 전송
  if (now - lastTelemetryMs >= TELEMETRY_INTERVAL_MS) {
    lastTelemetryMs = now;
    sendTelemetry();
  }

  // 4) LCD 분리 갱신 (펌프 가동 중에는 자동 지연)
  serviceLcd();
}