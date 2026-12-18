# 강낭콩팜 | 서버와 웹 대시보드

**IoT 플랫폼 · 2022136082 이동현**

[코드 보기](코드_보기.html)를 브라우저에서 열면 설치 없이 파일과 주요 함수로 이동할 수 있습니다. 표시하는 코드는 제출 시점의 사본입니다. 편집할 때는 `server`, `site`, `tools`의 파일을 사용하세요.

## 담당 업무와 코드 위치

| 개인 보고서 | 파일 | 구현 내용 |
|---|---|---|
| P05 · Mobius와 웹 API | [server/app.py](server/app.py) | `mob`와 `latest`가 oneM2M 요청을 처리합니다. `dashboard_state`는 명령 ID로 응답을 찾아 측정값과 함께 반환합니다. |
| P06 · 자동 제어 | [server/app.py](server/app.py) | `tick`에서 급수·환기·점등을 판단합니다. `fresh`와 `water_ready`는 오래된 측정이나 수위 미확인 상태에서 급수를 막습니다. |
| P07 · 대시보드 | [server/index.html](server/index.html) | `refresh`가 3초마다 상태를 조회합니다. `renderSensors`가 센서값을 표시하고 `addChart`가 하루 이력을 그립니다. |
| P07 · 학교망 접속 | [server/lan_share.py](server/lan_share.py) · [server/root_link.py](server/root_link.py) · [site/worker/index.js](site/worker/index.js) · [site/web/link.js](site/web/link.js) | Wi-Fi 주소가 바뀌면 서버가 새 주소에 서명해 등록합니다. 접속 페이지가 유효한 주소를 받아 사용자를 대시보드로 연결합니다. |
| P09 · 통합 시험 지원 | [tools/check_pi_ack.py](tools/check_pi_ack.py) | 시험 명령과 Pi가 돌려준 응답의 ID를 대조합니다. 실제 명령을 보내므로 아래 오프라인 시험에서는 실행하지 않습니다. |

Arduino UNO의 센서·릴레이 제어와 Raspberry Pi의 중계 프로그램은 각 담당 조원의 작업입니다. 이 묶음에는 서버에서 두 장치와 연동하는 부분을 담았습니다.

## 자동 급수 한 건의 처리 과정

1. Pi가 `telemetry`에 측정값을 올립니다. 서버는 수신 후 15초가 지나지 않은 실측만 자동 제어에 사용하며, 같은 부팅 세션의 같은 순번을 연속 처리하지 않습니다.
2. 토양 ADC가 기준 이상이고 수위가 충분하면 서버가 급수 가능 시점을 확인합니다. 서버 시작 후 또는 이전 급수 요청 후 60초가 지나야 2초 급수 명령을 `commands`에 기록합니다.
3. 대시보드는 서버의 요청과 `acknowledgements`에 저장된 장치 응답을 구분해 표시합니다. `pulse-end`는 해당 ID의 급수 종료 응답입니다. 응답만으로 실제 급수량을 측정할 수는 없습니다.

코드의 토양 초기값은 **700 ADC**, 최종 시연 설정은 **600 ADC**입니다. 서버를 다시 켜면 `settings`에 저장된 기준을 우선 적용합니다. 환기 기본값은 온도 28°C 이상 또는 습도 75% 이상이며, 조명은 한국 시간 08시부터 20시 전까지 켭니다.

## 장비 없이 확인하기

압축을 푼 최상위 폴더에서 다음 명령으로 기본 시험을 실행합니다.

```sh
cd server
python -B -m unittest discover -s tests -p "test_control.py" -v
```

- **기본 시험 11건**은 Python 3.9 이상 표준 라이브러리로 실행합니다. 자동 급수, 수위 보호, 측정 세션, 응답 대조를 확인합니다.
- **전체 Python 시험 24건**은 `cryptography`가 설치된 환경에서 확인할 수 있습니다. `server` 폴더에서 `python -B -m unittest discover -s tests -v`를 실행합니다. 앞의 11건을 포함합니다.
- **고정 링크 시험 24건**은 최상위 폴더에서 `node site/test_worker.mjs`로 실행합니다. 일회성 키와 메모리 저장소로 주소 등록, 유효기간, 외부 네트워크 대역 판정을 확인합니다.

제출본 확인 환경은 Python 3.12, cryptography 50.0.2, Node.js 24입니다. 모의 측정의 수신 시각은 시계의 반올림 오차를 피하기 위해 시험 시각보다 1초 앞선 시점으로 두었습니다. 위 시험은 장치나 운영 서버에 접속하지 않습니다. 보고서에 집계한 현장 시험과는 범위가 다릅니다.

## 실제 연동에 필요한 환경

- **로컬 서버**는 별도 Mobius 인스턴스와 `http://127.0.0.1:7579/Mobius/bean-farm` 애플리케이션 엔티티(AE)가 필요합니다. 이 경로를 준비하고 최상위 폴더에서 `python server/app.py`를 실행하면 컨테이너 4개를 확인하거나 만들고 수동 모드로 시작합니다. 대시보드는 `http://127.0.0.1:7580/`에서 열립니다.
- **Windows 실행기** [launcher.ps1](server/launcher.ps1)은 `BEAN_NODE`와 `BEAN_PYTHON`에 각 실행 파일의 전체 경로를, `BEAN_MOBIUS_DIR`에 `mobius.js`가 있는 폴더를 받습니다. 공유 모드의 `BEAN_LAN_PYTHON`에는 `ifaddr`, `zeroconf`, `cryptography`를 설치한 Python 실행 파일의 경로가 필요합니다. 공유 시 방화벽 규칙을 추가할 수 있고 주소 등록을 위해 외부 서비스에 접속합니다. 인증이 없는 장치 제어 포트는 신뢰할 수 있는 실습망에서만 사용합니다.
- **접속 사이트**의 실제 주소, 초대 암호문, 배포용 공개키, 개인 키, 조회 설정과 호스팅 식별자는 제외했습니다. 제출용 [build.mjs](site/build.mjs)는 `site`에서 실행하며, 별도 공개키를 설정해야 합본을 만듭니다. 사이트를 운영하려면 서버와 일치하는 배포 설정 및 `BUCKET` 저장소가 필요합니다.
- **설치 점검 도구** [check.cjs](tools/check.cjs)는 MySQL·MQTT와 Mobius의 임시 리소스 생성 및 삭제를 시험합니다. [fix_config_loader.cjs](tools/fix_config_loader.cjs)는 설정 파일의 인코딩 문제를 확인하며 `--apply` 사용 시 외부 Mobius 소스를 백업한 뒤 수정합니다. 두 도구는 별도 Mobius 설치 폴더를 인수로 받습니다.
