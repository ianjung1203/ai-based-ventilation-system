# AirTiming 라즈베리파이 (센서 노드)

AI 기반 환기 추천 시스템의 하드웨어 파트입니다.
라즈베리파이 4에 센서 4개와 LED를 연결해 실내 공기질과 출입을 측정하고,
팀 AI 모델의 판단에 따라 창문 열림을 LED로 표시합니다. (실제 창문 모터는 범위 밖이라 LED로 대체)
측정값과 AI 판단은 AWS IoT Core로 보내고, 대시보드의 수동 버튼과 설정을 받습니다.

## 현재 상태 (2026-11-25)

| 항목 | 상태 |
| --- | --- |
| SCD41 (CO₂·온도·습도) | 동작 확인 |
| PMS5003 (PM1.0 / PM2.5 / PM10) | 동작 확인 |
| VL53L0X ×2 (출입 감지) | 동작 확인, 아크릴 상자에서 판정 검증 중 |
| LED (창문 개폐 표시) | 코드 작성 완료 |
| 통합 수집 + 로컬 저장 (SQLite) | 완료 |
| AWS IoT Core 연결 (`vent-01`) | 실제 서버 확인 완료 — heartbeat, 대시보드 수동 명령 수신·응답 |
| 팀 AI 모델 연결 (`ai_link.py`) | 코드 완료, 가짜 센서·가짜 서버로 전체 흐름 시험 완료 — 실제 파이 적용 예정 |
| 센서값·예측·권고 주기 전송 | 코드 완료 — 10초마다, 끊기면 outbox에 쌓았다가 재전송 |
| 외부 공기질·기온 (에어코리아·기상청) | 코드 완료 (팀 AI 파일에 포함) — 파이에서 API 키로 확인 예정 |
| 대시보드 설정 받기 (Device Shadow) | 코드 완료 — 서버 정책에 Shadow 권한이 있는지 확인 필요 |

## 구성

| 부품 | 연결 | 역할 |
| --- | --- | --- |
| Raspberry Pi 4 (4GB) | 호스트명 `claudeaiot` | 수집·판정·저장 |
| SCD41 | I²C bus 1, 주소 `0x62` | CO₂, 온도, 습도 |
| PMS5003 | UART `/dev/serial0` | 미세먼지 |
| VL53L0X 1번 (바깥쪽) | I²C bus 1, 주소 `0x29` | 출입 감지 |
| VL53L0X 2번 (안쪽) | I²C bus 3 (GPIO23/24), 주소 `0x29` | 출입 감지 |
| LED + 저항 220~330Ω | GPIO18 | 창문 열림 표시 |
| AWS IoT Core (ap-southeast-2) | MQTT over TLS, 포트 8883 (막히면 443) | 서버 (사물 이름 `vent-01`) |

VL53L0X 2대는 주소가 같아서 소프트웨어 I²C 버스(bus 3)를 하나 더 만들어 분리했습니다.
자세한 배선은 [docs/SETUP.md](docs/SETUP.md#4-배선)에 있습니다.

## 폴더 구조

이 폴더는 라즈베리파이의 `~/airtiming` 폴더와 같은 구조입니다.

```
raspberry-pi/
├── collector.py                  통합 수집 스크립트 (센서 4종 + 출입 감지 + LED)
├── ai_link.py                    팀 AI 연결 + 서버 전송 (outbox) + 대시보드 명령·설정 받기
├── airtiming-collector.service   부팅 시 자동 실행 설정 (systemd)
├── requirements.txt              파이썬 라이브러리 목록
├── ai/                           팀 AI 모델 (임나경 작성, 2026-11-30 수정본) — API 키 .env는 제외
├── tools/
│   ├── scd41_test.py             SCD41 단독 테스트
│   ├── pms_test.py               PMS5003 단독 테스트
│   ├── tof2_test.py              VL53L0X 2대 동시 테스트
│   ├── led_test.py               LED 배선 확인
│   ├── calib.py                  출입 감지 기준 거리 측정
│   ├── diag.py                   출입 감지 진단 (한쪽만 반응할 때)
│   └── cloud_test.py             서버(AWS IoT Core) 연결 테스트
├── config/
│   └── boot-config.txt           /boot/firmware/config.txt에 추가할 설정
└── docs/
    ├── SETUP.md                  SD카드 굽기부터 AI 연결까지 전체 절차
    └── TROUBLESHOOTING.md        겪었던 문제와 해결법
```

팀 AI 파일(AI 담당 임나경 작성)은 `ai/` 폴더에 있습니다. 저장소에는 원본을 먼저 올리고, 다음 커밋에 아래 수정분을 올렸습니다.
API 키 파일(`ai/.env`)은 저장소에 올리지 않습니다.

파이에 연결하면서 고친 **2026-11-30 수정본**(`vent_ai.py`, `ventilation_model.py`)을 씁니다.
`ventilation_model.py`는 판단 설정 3개(`decision_horizon_sec`, `confirm_sec`, `measured_open_ppm`)만 추가했고,
기본값은 원래 동작(15분 뒤 예측, 분 단위 2번 연속, 측정값 = 기준)과 같습니다. 예측 모델 자체와 다른 숫자는 그대로입니다.
`ai_link.py`는 시작할 때 두 파일이 수정본인지(`AGENT_API_VERSION` 5 이상, `Policy.measured_open_ppm` 있음) 확인하고,
옛 버전이면 단순 모드로 돌면서 로그로 알려 줍니다.

| 수정 | 문제 |
| --- | --- |
| `VentAgent._window_at` | 10초 안에 창문이 열렸다 닫히면(대시보드 열기 → 바로 닫기 등) 이후 입력이 계속 거부되어 AI가 멈춤 |
| `VentAgent.set_policy` 추가 | 실행 중 기준값을 바꾸는 함수가 없어 대시보드 설정을 적용할 수 없었음 |
| `VentAgent.step` | 시나리오 모드 telemetry의 실외 관측 시각이 `ts`보다 늦어 학습 CSV 변환 때 빠짐 |
| `MessageBuilder.prediction` | 예측 요약만 보내던 것을 팀 요청으로 예측 결과 전체 + 요약으로 |
| `VentAgent.set_prediction_only` (추가) | 창문을 여는 판단을 AI 예측으로만 하는 모드 (아래 '창문 제어') |
| `ventilation_model.Policy`·`Controller` | 예측 지점(5분)·확인 시간(1분)·측정 절대 기준(2000)을 설정으로 바꿀 수 있게 함 |

수정분 시험 18개를 `selftest`에 추가했습니다 (`python3 vent_ai.py selftest` → 전부 통과: 58개).

```
ai/                      (파이에서는 ~/airtiming/ai/)
├── vent_ai.py           AI + 외부 API + 추가 규칙 + 서버 메시지 형식 (2026-11-30 수정본 필요)
├── ventilation_model.py 예측 모델과 기본 판단 규칙 (2026-11-30 수정본 필요)
├── model.npz            학습된 가중치
├── README.md            AI 사용법과 수정 기록
└── .env                 에어코리아·기상청 API 키 (비밀, 저장소에 없음)
```

## 빠른 시작

처음부터 세팅하려면 [docs/SETUP.md](docs/SETUP.md)를 따라가세요. 이미 세팅된 파이라면:

```bash
source ~/venv/bin/activate
python3 ~/airtiming/collector.py
```

시작 후 5초 동안은 거리센서 앞을 비워 두세요. 빈 상태의 거리를 재서 출입 판정 기준을 잡습니다.

## 동작 방식

두 가지 리듬이 동시에 돌아갑니다.

| 루프 | 주기 | 하는 일 |
| --- | --- | --- |
| 빠른 루프 (메인 스레드) | 0.05초 | VL53L0X 2대로 출입 판정 |
| 느린 루프 (별도 스레드) | 10초 | SCD41·PMS5003 측정, AI 판단, 창문(LED), DB 저장 |
| 안전 확인 (`ai_link.py`) | 1초 | 최대 열림 600초, 수동 열기 시간 끝 등 놓치지 않게 확인 |
| 서버 전송 (`ai_link.py`) | 수시 | outbox에 쌓인 메시지를 순서대로 보내고, 서버가 받으면 지움 |
| 실외 정보 (`ai_link.py`) | 10분 | 에어코리아 PM2.5, 기상청 기온·습도·비 |

느린 루프는 **시계 기준 10초 칸**(…:01, :11, :21초)에 맞춰 돕니다. AI 모델은 정확히 10초 간격 데이터를 요구하고,
한 칸이라도 빠지면 기록을 지우고 처음부터 다시 쌓습니다(예측이 약 5분 멈춤). "마지막 실행 + 10초"로 돌리면
센서 읽는 시간만큼 조금씩 밀려 칸을 건너뛰게 됩니다.

### 창문(LED) 제어 — AI 모드 (기본)

팀 AI(`ai/vent_ai.py`)가 10초마다 판단하고, `ai_link.py`가 그 결과대로 LED를 켜고 끕니다.

**여는 판단은 AI 예측 + 측정 절대 기준 2000입니다.**
- AI 예측: **5분 뒤** 예측 CO₂가 기준 이상이라는 결과가 **1분(10초마다 6번) 연속** 나오면, 기준을 넘을 것으로
  예상되는 시각 1분 전에 엽니다.
- 측정 절대 기준: 지금 측정한 CO₂가 **2000 이상**이면 예측과 상관없이 바로 엽니다. 입김처럼 갑자기 오르면 AI가 배운
  범위를 벗어나 예측을 못 쓰기 때문입니다(아래 '학습 범위').
- 측정 CO₂가 기준(대시보드 설정) 이상이라는 것만으로는 열지 않습니다.

| 여는 경우 | 예측 전용 (기본) | `--measured-rule` (예전 방식) |
| --- | --- | --- |
| AI 예측(5분 뒤)이 기준 초과를 1분 연속 확인 | 엶 | 엶 (15분 뒤·2분 연속) |
| 지금 CO₂ ≥ 2000 | 엶 | 엶 |
| 지금 CO₂ ≥ 기준, 2000 미만 | 안 엶 (`PREDICTION_NOT_CONFIRMED`) | 엶 |
| 시작 후 약 5분 등 예측을 아직 못 할 때 | 안 엶 (`PREDICTION_UNAVAILABLE`) | 지금 CO₂로 판단 |
| CO₂가 너무 빨리 올라 AI 학습 범위 밖 | 안 엶 (`PREDICTION_OUT_OF_RANGE`) | 지금 CO₂로 판단 |
| 실내 미세먼지·습도 높음, 비 예보 전 미리 | 안 엶 | 엶 |
| CO₂ 4500 ppm 보호 | 엶 | 엶 |
| 대시보드 수동 버튼 | 엶 | 엶 |

닫는 규칙(예측한 환기 시간 끝, 목표 도달, 최대 600초)과 비·미세먼지 보류는 두 방식이 같습니다.
지금 `model.npz`는 합성 데이터로 학습한 모델이지만, 예측 전용 모드에서는 이 모델의 예측을 그대로 씁니다.

**학습 범위**: 이 모델은 1분에 약 120ppm, 5분에 약 500ppm 넘게 오르는 경우나 CO₂ 약 2980 이상을 배운 적이 없어서,
그때는 예측을 판단에 쓰지 않습니다. 1분에 약 100ppm씩 오르는 시험에서는 예측 확인이 6번 중 5번까지 쌓인 뒤 범위를
벗어나, 측정 2000 기준으로 열렸습니다. 예측으로 열리는 걸 보려면 CO₂를 1분에 100ppm 이하로 천천히 올리세요
(발효병 권장). 상자에서 측정한 데이터로 다시 학습하면 이 범위가 넓어집니다.

| 항목 | 기본값 | 바꾸는 곳 |
| --- | --- | --- |
| 기준 CO₂ (예측과 비교) | 1000 ppm | 대시보드 설정 `co2_threshold_ppm` |
| 환기 목표 CO₂ | 800 ppm | 대시보드 설정 `target_ppm` |
| 최대 열림 / 다시 열기까지 대기 | 600초 / 300초 | 고정 (안전 규칙) |
| 보호 모드 | 4500 ppm이면 무조건 열기 | 고정 |
| 실외 미세먼지 | 35 초과 짧게 나눠서, 75 초과 보류 | 고정 |
| 실외 정보가 2시간 넘게 없음 | 새로 열지 않음 | API 키·인터넷 확인 |

- **LED는 신호일 뿐 실제로 환기하지 않습니다.** LED가 켜지면 사람이 뚜껑을 열고, 꺼지면 닫아야 합니다.
  안 열면 AI는 환기를 했다고 믿고, CO₂는 계속 올라갑니다. 열려 있는 시간은 보통 1~2분입니다.
- 인원이 0명이면 팀 추가 규칙(N5)이 예측만으로 여는 환기를 취소합니다(`NO_OCCUPANTS`). 출입 센서가 안 될 때는
  대시보드 실험 화면의 **인원 고정**으로 1명 이상을 넣어 두세요.
- 대시보드에서 수동으로 열거나 닫으면 그 뒤 600초 동안은 AI가 LED를 움직이지 않습니다(SAD 4.3.1).

### 창문(LED) 제어 — 단순 모드

`--no-ai`로 실행하거나 `~/airtiming/ai/`가 없으면 예전 규칙으로 돌아갑니다. 서버 전송은 하지 않습니다.

| 조건 | 동작 |
| --- | --- |
| CO₂ ≥ 1500 ppm | 창문 열림 → LED 켜짐 |
| CO₂ < 1000 ppm | 창문 닫힘 → LED 꺼짐 |
| 그 사이 | 직전 상태 유지 |

### 출입 감지

두 센서를 입구에 나란히 두고 맞은편을 겨눕니다. 손이나 사람이 지나가면 거리가 짧아지는데,
**어느 센서가 먼저 가려졌는지**로 방향을 판정합니다.

```
1번(바깥) 먼저 → 2번(안쪽)  =  들어옴
2번(안쪽) 먼저 → 1번(바깥)  =  나감
```

- 시작할 때 빈 상태 거리를 재고, 그 70% 아래로 내려가면 "가려짐"으로 봅니다.
- 양쪽이 모두 반응해야 통과로 인정합니다. 한쪽만 가렸다 치우면 무시합니다.
- 들어옴/나감을 누적해 현재 재실 인원(`occupancy`)을 추정합니다.

## 서버 연결 (AWS IoT Core)

서버(대원)와 대시보드(정훈)는 SAD 4.2의 MQTT 규약을 따릅니다. 파이는 AWS IoT 사물 `vent-01`로 접속합니다.

| 토픽 | 방향 | 언제 | 내용 |
| --- | --- | --- | --- |
| `vent/vent-01/telemetry` | 파이 → 서버 | 10초 | 센서값(`co2_ppm`, `pm25_ugm3`, `temp_c`, `humidity_pct`, `occupancy`), 실외값, 창문 상태 |
| `vent/vent-01/prediction` | 파이 → 서버 | 1분 + 인원 변화 | AI 예측 결과 전체(`status`, `base_ts`, `curves`, `threshold_eta_sec`, `inference_ms` …) + 5·10·15분 요약 `horizons`. 준비 전에도 `status`와 함께 보냄 |
| `vent/vent-01/recommendation` | 파이 → 서버 | 판단이 바뀔 때 | `need_vent`, `start_ts`, `duration_sec`, `reason_code` |
| `vent/vent-01/alert` | 파이 → 서버 | 지금 열어야 할 때 | 알림 메일·디스코드용 (`rec_id`) |
| `vent/vent-01/actuator` | 파이 → 서버 | LED가 바뀔 때, 명령 응답 | `state`, `trigger`(AUTO/MANUAL/SAFETY), `rec_id`/`cmd_id`, `result` |
| `vent/vent-01/occupancy` | 파이 → 서버 | 출입할 때 | `direction`(IN/OUT), `count` |
| `vent/vent-01/heartbeat` | 파이 → 서버 | 5분 | 상태 보고, 대시보드 온라인 표시 |
| `vent/vent-01/cmd` | 서버 → 파이 | 버튼 누를 때 | 대시보드 수동 열기/닫기 |
| `$aws/things/vent-01/shadow/...` | 양방향 | 설정 바꿀 때 | 대시보드 설정 받기, 적용한 값 보고 |

모든 메시지에는 공통으로 `schema_version`(1), `ts`(UTC), `msg_id`(`vent-01-<seq>`), `seq`, `run_id`가 붙습니다.
`seq`는 껐다 켜도 이어지도록 파이의 `~/airtiming/.vent_seq`에 저장합니다.
명령은 발행 후 30초가 지났으면 `EXPIRED`, 이미 처리한 `cmd_id`면 `DUPLICATE`로 응답합니다.

### 인터넷이 끊겼을 때

보낼 메시지는 먼저 `readings.db`의 `outbox` 테이블에 저장하고, 서버가 받았다고 답한(PUBACK) 것만 지웁니다.
인터넷이 끊겨도 수집과 AI 판단은 계속되고, 다시 연결되면 쌓인 메시지를 순서대로 보냅니다. 7일 넘은 것은 지웁니다.

### 대시보드 설정 (Device Shadow)

| 설정 | 파이에서 하는 일 |
| --- | --- |
| `co2_threshold_ppm`, `target_ppm`, `co2_override_ppm` | AI 판단 기준 변경. 목표 < 기준 < 3000, 기준 ≤ 예외 < 4500이 아니면 거부하고 이전 값 유지 |
| `ach_per_h`, `g_ppm_per_min` | 학습 모델이 없을 때 쓰는 물리식 값 |
| `auto_actuate` | 끄면 AI는 권고·알림만 보내고 LED는 수동 버튼으로만 움직임 (알림은 10분에 한 번) |
| `scenario` (`pm25`, `temp`, `occupancy`) | 실외 API 대신 이 값을 사용 (`outdoor_source=SCENARIO`), 인원도 이 값으로 |
| `occupancy_set` | 센서 대신 이 인원 수 사용 (null이면 센서 값) |
| `run_id` | 실험 회차 이름. 바뀌면 AI가 기록을 새로 쌓음 |

적용한 값은 Shadow `reported`로 보고해서 대시보드의 "파이 보고값"에 보입니다. 마지막 설정은 `~/airtiming/ai_settings.json`에
저장해서 재부팅해도 같은 기준으로 돕니다.

### 인증서

대원에게 받은 `vent-01` 인증서 3개는 **파이의 `~/airtiming/certs/`에만** 둡니다. 저장소에는 절대 넣지 않습니다(`.gitignore`에 등록).

```
AmazonRootCA1.pem
xxxx-certificate.pem.crt
xxxx-private.pem.key      <- 비밀번호와 같다. 유출되면 대원이 AWS에서 비활성화 후 재발급
```

### 연결 확인 결과 (2026-11-18, `cloud_test.py`)

`tools/cloud_test.py`로 실제 서버에 접속해 확인했습니다.

- 파이 → 서버: heartbeat 전송, 대시보드에 온라인 표시
- 서버 → 파이: 대시보드 수동 열기 명령이 **0.5초** 만에 도착(SAD 목표 3초), `actuator`로 결과 응답
- 대시보드 측정값 카드는 `telemetry`만 읽습니다. 주기 전송은 `ai_link.py`가 합니다.

### AI 연결 시험 결과 (2026-11-25, 가짜 센서 + 가짜 서버)

실제 `collector.py`·`ai_link.py`·팀 AI 파일을 그대로 돌리고, 센서와 AWS만 가짜로 바꿔 확인했습니다.

| 확인 항목 | 결과 |
| --- | --- |
| 10초 간격 | telemetry 39개 모두 정확히 10초 간격, 5분 뒤 예측 시작 |
| 대시보드 기준 변경 (1100/850) | 바로 적용, CO₂ 1100에서 열림 → 83초 뒤 닫힘, `reported` 보고 |
| 잘못된 기준 (3500) | 거부하고 이전 값 유지, 경고 1번만 |
| 수동 열기 30초 | 열림 → 30초 뒤 자동 닫힘. 같은 명령 `DUPLICATE`, 60초 지난 명령 `EXPIRED` |
| 자동 환기 끄기 | 권고는 계속, LED 그대로, 알림은 10분에 1번 |
| 서버 1분 끊김 | outbox에 쌓였다가 재연결 후 전송, 메시지 55개 빠짐·중복 없음 |
| 열린 채 종료 → 재시작 | 종료 시 닫고 `SAFETY` 보고, 재시작 때 설정·상태 복구 |
| 10초 안에 열기 → 닫기 | AI 계속 동작 (원래 `vent_ai.py`는 이때 AI가 영구히 멈춤 → 수정본에서 고침) |

## 데이터 형식 (로컬 DB)

모든 데이터는 파이의 `~/airtiming/readings.db` (SQLite)에 저장됩니다.
서버로 보낼 때는 위 표의 SAD 4.2 이름(`co2` → `co2_ppm` 등)으로 바꿔서 보냅니다.
**시각은 전부 UTC**이며 ISO 8601 형식입니다. 예: `2026-11-16T05:12:30.123Z`
센서가 실패한 필드는 `null`로 들어갑니다.

### `readings` — 10초마다 1행

| 컬럼 | 단위 | 설명 |
| --- | --- | --- |
| `device_id` | | 기기 구분 (`pi01`) |
| `ts` | UTC | 측정 시각 |
| `co2` | ppm | SCD41 |
| `temp` | °C | SCD41 |
| `rh` | % | SCD41 상대습도 |
| `pm1`, `pm25`, `pm10` | µg/m³ | PMS5003 대기환경 기준값 |
| `occupancy` | 명 | 출입 이벤트로 추정한 현재 재실 인원 |
| `window_open` | 0 / 1 | 창문(LED) 상태 |
| `synced` | 0 / 1 | 클라우드 전송 여부 (전송 기능 추가 시 사용) |

예시:

```json
{"device_id": "pi01", "ts": "2026-11-16T05:12:30.123Z", "co2": 712, "temp": 23.4, "rh": 41.2,
 "pm1": 5, "pm25": 13, "pm10": 14, "occupancy": 1, "window_open": 0}
```

### `events` — 통과할 때마다 1행

| 컬럼 | 설명 |
| --- | --- |
| `ts` | 통과가 끝난 시각 (UTC) |
| `direction` | `in` / `out` / `unknown` |
| `duration_ms` | 가려져 있던 시간 |
| `occupancy` | 이 이벤트 직후 재실 인원 |

### `window_events` — 창문이 열리거나 닫힐 때마다 1행

| 컬럼 | 설명 |
| --- | --- |
| `ts` | 바뀐 시각 (UTC) |
| `action` | `open` / `close` |
| `co2` | 그때의 CO₂ 농도 (ppm) |
| `trigger` | `AUTO`(AI) / `MANUAL`(대시보드) / `SAFETY`(안전 규칙·종료) / `RULE`(단순 모드) |

### `outbox` — 서버로 보낼 메시지

| 컬럼 | 설명 |
| --- | --- |
| `topic` | MQTT 토픽 |
| `payload` | 보낼 JSON |
| `created` | 넣은 시각 (epoch 초) |

평소에는 거의 비어 있습니다. 행이 계속 늘어나면 서버에 못 보내고 있다는 뜻입니다.

AI 상태(최근 5분 기록, 창문 상태)는 `~/airtiming/agent_state.json`에 1분마다 저장해서 재시작할 때 이어서 씁니다.

## 다음 할 일

- [ ] 아크릴 상자에서 출입 감지 정확도 검증 (`tools/calib.py`, `tools/diag.py`)
- [ ] 상자 누기율(빈 상자에서 CO₂ 자연 감소 속도) 측정
- [x] 서버 연결 확인 (heartbeat, 대시보드 수동 명령)
- [x] 센서값을 서버 형식으로 10초마다 전송, 끊기면 쌓아뒀다가 재전송 (가짜 서버로 확인)
- [x] AI 모델 연결 (CO₂ 예측, 환기 권고 → LED) (가짜 센서로 확인)
- [ ] 파이에 AI 파일·API 키 올리고 실제 센서·서버로 확인
- [ ] 대원: 사물 정책에 Shadow 권한(`$aws/things/vent-01/shadow/*`)이 있는지 확인
- [ ] 정훈: 대시보드 예측 그래프가 `horizons: [{min, co2_ppm}]`를 읽도록 수정
- [ ] AI 담당: `vent_ai.py`·`ventilation_model.py` 2026-11-30 수정본 확인하고 원본에 반영
- [ ] 실측 데이터로 모델 학습 (실험마다 `run_id`, 닫힘 15분 이상 + 열림 10분, 9회 이상)
- [ ] 뚜껑 실제 열림 감지 (리드 스위치 등) 검토

## 참고

- 설치 절차: [docs/SETUP.md](docs/SETUP.md)
- 문제 해결: [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)
