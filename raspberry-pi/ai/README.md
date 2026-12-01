# 열어조 환기 AI — 외부 API + 추가 규칙 + SAD 메시지 패키지

기존 `ventilation_model.py`(예측·판단 규칙)는 그대로 두고, 새로 만든 것은 전부 `vent_ai.py` 한 파일에 넣었습니다. (2026-11-30: 판단 설정 3개만 `ventilation_model.py`에 추가, 기본값은 원래 동작 — 맨 아래 수정 기록) 붙인 것은 세 가지입니다.

1. **외부 API 수집**: 에어코리아(실외 PM2.5)와 기상청(기온·습도·강수·강수예보)을 받아 모델 입력에 넣습니다.
2. **추가 규칙**: 기존 모델에 없던 실내 PM, 습도, 실내 온도, 인원 규칙입니다(하드규칙 v3).
3. **SAD 4.2 MQTT 메시지**: 판단 결과를 서버(`cloud/`)가 받는 형식 그대로 만듭니다. telemetry, prediction, recommendation, alert, actuator, heartbeat, cmd 처리가 들어 있습니다.

```text
ai/
├─ ventilation_model.py   기존 모델 (2026-11-30 판단 설정 3개 추가, 기본값은 원래 동작. 원본은 ventilation_model.orig.py)
├─ model.npz              가중치 (지금은 합성 데이터로 학습한 시험용)
├─ vent_ai.py             ★새로 추가한 것 전부: 외부 API + 추가 규칙 + SAD 메시지 + 파이 실행 + 학습 CSV + 시험
├─ .env                   API 키 (에어코리아·기상청 같은 키) ─ 깃에 올리지 말 것(저장소가 public)
├─ requirements.txt       numpy, paho-mqtt
└─ README.md
```

## 1. 바로 해보기

```bash
pip install -r requirements.txt        # numpy, paho-mqtt
python vent_ai.py selftest             # 네트워크 없이 전체 시험 → "전부 통과: 58개"
python vent_ai.py outdoor              # .env 키로 실제 에어코리아·기상청 호출 결과 확인
python vent_ai.py demo                 # 가짜 외부 API로 20분 시뮬레이션, 나가는 MQTT 메시지 출력
python vent_ai.py run --dry-run        # 파이 실행 흐름(MQTT 없이 콘솔 출력)
python vent_ai.py run                  # 파이 실제 실행(인증서 ~/airtiming/certs)
```

## 2. 동작 흐름 (10초마다)

```text
센서(CO2·PM·온습도·인원) ─┐
외부 API 캐시(10분마다 갱신) ┼─► 기존 모델 VentilationAI.update  (예측곡선 + 기존 규칙 판단)
창문 실제 상태(액추에이터) ─┘                │
                                         ▼
                            ExtraRules.apply  (추가 규칙, 안전 판단은 손대지 않음)
                                         │
                ┌────────────────────────┼─────────────────────────┐
                ▼                        ▼                         ▼
      MQTT 메시지(SAD 4.2)     모터/LED 명령(OPEN/CLOSE)     경고 목록(warnings)
```

- 모터가 실제로 움직인 뒤 `agent.on_actuator(...)`를 호출하면 actuator 메시지가 나옵니다. 창문 상태도 이때 갱신되어 다음 판단에 들어갑니다. 권고만 받고 창문 상태를 바꾸지 않는다는 기존 모델의 원칙을 그대로 지킵니다.
- `agent.check()`는 1초마다 불러도 됩니다. 최대 600초, 환기 예산 종료, 수동 시간 종료를 센서 주기 사이에도 놓치지 않습니다.

## 3. 외부 API

| 항목 | API | 사용 값 | 실패할 때 |
|---|---|---|---|
| 실외 PM2.5 | 에어코리아 `getMsrstnAcctoRltmMesureDnsty` | `pm25Value`(1시간 평균) | `-`(통신장애·점검)이면 최근 정상값. 3시간 안에 없으면 **동작구 → 관악구 → 서초구 → 영등포구** 순으로 다른 측정소 |
| 기온·습도·강수 | 기상청 초단기실황 `getUltraSrtNcst` (nx=59, ny=125 상도동) | T1H, REH, PTY | 발표 전이면 한 시간 전 자료 |
| 강수 예보 | 기상청 초단기예보 `getUltraSrtFcst` | 처음 PTY≠0 시각 → `precip_forecast_at` | 없으면 예보 규칙만 꺼짐 |
| 실외 CO2 | (공공 API 없음) | 420ppm 상수 | — |

- **키**: `ai/.env`에 이미 들어 있습니다(공공데이터포털 키 하나로 두 서비스 모두 사용). 팀 안에서는 공유해도 되지만 **깃 저장소가 public이라 `.env`는 커밋하지 마세요.** `.gitignore`에 `.env`를 넣어 두세요.
- 호출 주기는 10분입니다(`refresh_sec`). 하루 약 144회 × 3종이라 개발계정 한도 안입니다.
- 외부 정보가 **2시간 넘게 오래되면** 기존 모델 규칙대로 새로 열지 않습니다(`OUTDOOR_DATA_STALE`). 키가 없거나 인터넷이 끊겨도 프로그램은 멈추지 않고 보수적으로 동작합니다.
- **시나리오 모드**(Shadow `scenario`): `agent.set_scenario({"pm25":80,"temp":-5,"humidity":40})`를 부르면 API 대신 이 값을 쓰고 `outdoor_source="SCENARIO"`로 보냅니다. `None`을 넣으면 해제됩니다.

## 4. 기존 모델에서 그대로인 것 (숫자 변경 없음)

| 규칙 | 값 |
|---|---|
| CO2 환기 기준 / 목표 | 1,000 / 800ppm, 15분 예측이 2분 연속 1,000 이상이면 미리 환기 |
| 보호 모드 | 4,500ppm 열기, 3,000ppm 해제 |
| 최대 열림 / 재열기 대기 | 600초 / 300초 |
| 실외 PM2.5 | 35 초과 나눠서 120초, 75 초과 보류(CO2 2,000 이상이면 60초 예외) |
| 실외 기온 | 0℃ 이하 또는 33℃ 이상이면 환기 시간 절반 |
| 비·눈 | 오면 닫기·보류, 1시간 안에 예보면 미리 120초 |
| 외부 정보 오래됨 | 2시간 |
| 학습 모델 없을 때 시간 계산 | 물리식 ACH 20 |

## 5. 추가 규칙 (`vent_ai.py` 2절 `ExtraRules`)

기존 판단이 먼저입니다. 추가 규칙은 아래 원칙으로만 끼어듭니다.

- **안전 판단은 절대 뒤집지 않습니다**: 최대 600초, 비·눈, 실외 PM 매우나쁨, 외부 정보 오래됨, 입력 오류, CO2 보호, 재열기 대기.
- 추가 규칙이 창문을 **여는** 경우는 기존 모델이 "CO2는 괜찮다"(`CO2_BELOW_THRESHOLD`)고 했을 때뿐입니다.

| ID | 조건 | 동작 | reason | 근거 |
|---|---|---|---|---|
| P1 | 실내 PM2.5 ≥ 35, 실외 < 실내, 실외 ≤ 75 | 120초 환기(실외 35 초과·기온 극단이면 기존 규칙대로 줄임). 실내 25 미만이 되면 종료 | `PM_INDOOR_HIGH` | 실내공기질관리법 유지기준 35 |
| P2 | 실내 PM2.5 ≥ 50 | 경고 | warning `INDOOR_PM_HIGH` | 같은 법 50 |
| P3 | 실내 PM 높음, 실외 ≥ 실내 | 열지 않고 경고 | warning `INDOOR_PM_HIGH_OUTDOOR_WORSE` | 【팀】 |
| H2 | 습도 < 30% 또는 > 80% | 경고 | warning `HUMIDITY_LOW/HIGH` | 학교보건법 별표2 |
| H3 | 습도 > 80%, 실외 REH ≤ 실내 −10%p, 실외 PM ≤ 35 | 120초 환기, 70% 이하가 되면 종료 | `HUMIDITY_HIGH` | 같은 법 / 【팀】 10%p |
| T3 | 열려 있거나 열려는데 실내 < 18℃(실외가 더 추움) 또는 > 28℃(실외가 더 더움) | 중단·보류. CO2 2,000 이상이나 보호 모드면 예외 | `TEMP_STOP` | 학교보건법 18~28℃ |
| N3 | 닫힌 상태 상승 속도로 계산한 정상상태 CO2(ACH 20) ≥ 1,000 | 경고 "인원 대비 환기 부족" | warning `VENTILATION_INSUFFICIENT_FOR_OCCUPANCY` | 건축물 설비기준 29㎥/인·h |
| N5 | 인원 0명 + 예측만으로 연 추천(현재 CO2 < 1,000) | 취소 | `NO_OCCUPANTS` | 【팀】 |
| N8 | 인원 > 10 | 경고 | warning `OCCUPANCY_OVER_LIMIT` | 【팀】 모형 최대 |

값은 `ExtraPolicy`에서 바꿀 수 있습니다. 기존 `Policy`는 건드리지 않습니다.

## 6. MQTT 메시지 (SAD 4.2 그대로 + 추가 필드)

공통 필드: `schema_version=1, ts(UTC ms Z), msg_id="vent-01-{seq}", seq, run_id`. 값이 없는 필드는 null로 보내지 않고 **아예 뺍니다**. seq는 `~/airtiming/.vent_seq` 파일에 저장되며, 윤호 `cloud_test.py`와 같은 파일이라 번호가 이어집니다.

| 토픽 | 언제 | SAD 필드 | 추가 필드(서버는 `SELECT *`라 그대로 저장) |
|---|---|---|---|
| telemetry | 10초 | co2_ppm, pm25_ugm3, temp_c, humidity_pct, occupancy, outdoor_pm25_ugm3, outdoor_temp_c, outdoor_source(API/SCENARIO), quality | window_open, window_changed_at, outdoor_observed_at, outdoor_humidity_pct, outdoor_precip_type, outdoor_co2_ppm, outdoor_station (**실제 데이터 학습에 필요**) |
| prediction | 1분 + 인원 변화 즉시 (예측 준비 전에도) | horizons [5,10,15분], model_version | `ai.update()`의 prediction 전체: status, reason_codes, base_ts, curves(closed·open, lower/upper), observed_co2_ppm, threshold_eta_sec, target_eta_sec, inference_ms 등 |
| recommendation | 판단이 바뀔 때 | rec_id(UUID), need_vent, start_ts, duration_sec(10~600), reason_code | action, reason_codes(원래 사유), warnings, co2_ppm, model_version |
| alert | 지금 열 때 / CO2가 높은데 PM 때문에 못 열 때 | rec_id (**항상 같은 rec_id의 recommendation 바로 뒤**) | — |
| actuator | 모터 동작 후 | state, trigger(AUTO/MANUAL/SAFETY), rec_id 또는 cmd_id, result | 닫힐 때 co2_ppm_at, est_ach |
| heartbeat | 5분 | uptime_s, outbox_size, model_version, time_synced | — |
| cmd(수신) | 대시보드 버튼 | 30초 지남 EXPIRED, 같은 cmd_id DUPLICATE, ERROR 상태에서 OPEN BLOCKED → 바로 actuator로 보고. OK면 600초 동안 자동 판단이 모터를 안 움직임 | — |

- 열려 있는 동안 계속 내는 `KEEP_OPEN`은 새 추천으로 보지 않아 recommendation을 보내지 않습니다. 같은 OPEN이 반복돼도 60초 안이면 한 번만 보냅니다. 알림 메일이 쏟아지지 않습니다.
- 외부값을 아직 못 받았을 때는 telemetry에서 실외 값을 빼고 보냅니다. 자리값이 화면에 찍히지 않습니다.

### reason_code 매핑 (정훈님 notify `REASON_TEXT`에 추가할 것)

| 기존 모델/추가 규칙 사유 | reason_code |
|---|---|
| VENTILATION_REQUIRED, PREDICTED_THRESHOLD_CROSSING | `CO2_HIGH` (목표 도달 불가 예측이면 `UNREACHABLE`) |
| SPLIT_VENTILATION | `PM_BAD_SPLIT` |
| OUTDOOR_PM_VERY_HIGH | `PM_VERY_BAD_HOLD` |
| CO2_2000_PM_EXCEPTION | `CO2_OVERRIDE` |
| PROTECTION_CO2 | `PROTECT_OPEN` |
| **새 코드** | `PM_INDOOR_HIGH` 실내 미세먼지가 높아서 환기해요 · `HUMIDITY_HIGH` 실내 습도가 높아서 환기해요 · `TEMP_STOP` 실내 온도가 범위를 벗어나 환기를 멈춰요 · `NO_OCCUPANTS` 사람이 없어서 예측 환기를 취소했어요 · `PRE_VENTILATION_BEFORE_PRECIPITATION` 곧 비·눈 예보가 있어 미리 짧게 환기해요 |
| 그 외(HOLD/CLOSE 사유) | 원래 이름 그대로(`TARGET_REACHED`, `REOPEN_COOLDOWN`, `PRECIPITATION`, `OUTDOOR_DATA_STALE` 등, need_vent=false) |

문구 원문은 `vent_ai.py`의 `NEW_REASON_TEXT`에 있습니다. 추가하지 않아도 서버는 코드 이름을 그대로 보여 줘서 깨지지 않습니다.

## 7. 파이 연결 (윤호 `raspberry-pi/collector.py` 기준)

`python vent_ai.py run`이 완성된 실행 예시입니다(`vent_ai.py` 6절). 접속 방식은 `tools/cloud_test.py`와 같습니다(인증서 `~/airtiming/certs`, 8883). `collector.py`에는 두 군데만 바꾸면 됩니다.

```python
from vent_ai import VentAgent, OutdoorClient, SeqStore

agent = VentAgent("vent-01", outdoor=OutdoorClient(), seq=SeqStore())

# env_worker 안, 기존 window.update(row["co2"]) (1500/1000 단순 규칙) 대신
out = agent.step({"co2_ppm": row["co2"], "pm25_ugm3": row["pm25"], "temp_c": row["temp"],
                  "humidity_pct": row["rh"], "occupancy": row["occupancy"]})
if out:
    for topic, payload in out["messages"]:
        outbox.put(topic, payload)                    # → MQTT QoS1
    if out["command"]:
        window._set(out["command"]["action"] == "OPEN")  # LED
        outbox.put(*agent.on_actuator("OPEN" if window.is_open else "CLOSED", out["command"]["trigger"]))
```

- 외부 API 갱신은 `outdoor.refresh()`를 루프에서 부르면 됩니다. 10분 간격은 내부에서 지킵니다.
- 재부팅 대비로 `agent.save_state(path)`와 `agent.load_state(path)`를 씁니다.
- **지금 `model.npz`는 합성 데이터 모델**이라 기존 안전장치 때문에 예측 기반 추천이 꺼지고 "현재 CO2 기준"으로만 판단합니다. 예측까지 쓰려면 실험 중에만 `allow_synthetic=True`(`python vent_ai.py run --allow-synthetic`)를 켜세요. 실제 데이터로 학습하면 이 옵션 없이 켜집니다.

## 8. 실제 데이터로 학습하기

기존 학습 코드(`ventilation_model.py train`)를 그대로 씁니다. 실측 데이터로 학습하려면 조건이 있습니다.

- 회차(run)가 **9개 이상** 있어야 합니다.
- 각 회차에 **닫힌 상태 15분 이상**과 **열린 상태 10분**이 들어 있어야 합니다. 자동 판단은 보통 1~2분만 열기 때문에 이 조건을 못 채웁니다.

그래서 **수집 모드**를 넣었습니다.

```bash
# 1) 수집: 30분 닫힘 + 10분 열림 반복 (AI 예측·추천 메시지는 계속 나가고, 알림 메일은 안 보냄)
python vent_ai.py run --collect
#    최소 18시간 이상 켜 두기 → 2시간(40분 × 3)마다 회차 1개로 잘려 9회 이상
#    중간에 사람 수·외부 조건을 바꿔 주면 좋음. 끊겼다 다시 켜도 그 지점에서 회차가 나뉨

# 2) S3에서 받기 (노트북)
aws s3 sync s3://vent-data-272734468248/raw/vent-01/ ./raw --exclude "*" --include "*/telemetry/*"

# 3) CSV로 변환: quality=OK만 쓰고, 끊긴 곳과 2시간마다 회차를 나눔
python vent_ai.py export ./raw real.csv

# 4) 학습: training_source=MEASURED 가 됨
python ventilation_model.py train --csv real.csv --model model.npz --report report.json

# 5) 파이에 model.npz 교체 (실행 중이면 agent.ai.reload_model("model.npz"))
```

이 절차 전체(가짜 파이 → S3 경로 형식 → CSV → 학습 → MEASURED 모델로 판단)는 컨테이너에서 끝까지 확인했습니다.

## 9. 주의·한계

- **telemetry 주기**: SAD는 열림 중 5초지만 모델이 10초 간격을 요구해서 **항상 10초**로 보냅니다. SAD 4.2에 "모델 입력 10초 고정"으로 고치는 것을 제안합니다.
- 습도 비교는 상대습도끼리 단순 비교입니다. 실내외 온도 차가 크면 오차가 있어서 10%p 여유를 뒀습니다.
- 실외 CO2는 420ppm 상수입니다.
- 실제 API 호출은 만든 환경(클라우드)에서 공공데이터포털 접속이 막혀 실행하지 못했습니다. 응답 해석은 실제 응답 형식(동작구 통신장애 `-`, `24:00` 포함)으로 시험했고, 같은 키·주소는 브라우저에서 정상 응답을 확인했습니다. 노트북이나 파이에서 `python vent_ai.py outdoor`로 한 번 확인해 주세요.
- 모터(LED) 자체의 600초 제한과 종료 시 닫기는 AI가 죽어도 동작하도록 파이 쪽에도 따로 두세요(기존 모델 설명과 같음).

## 10. 수정 기록

### 2026-11-25 윤호 (라즈베리파이 연결하며 발견)

`ventilation_model.py`와 판단 규칙·숫자는 그대로이고, `vent_ai.py`만 고쳤습니다. 원본은 `vent_ai.orig.py`로 남겨 두었습니다.

| 곳 | 문제 | 수정 |
|---|---|---|
| `VentAgent._window_at` | 두 측정 사이(10초 안)에 창문이 열렸다 닫히면(대시보드 열기 → 바로 닫기, 열린 직후 재시작 등) 상태는 직전 기록과 같은데 바뀐 시각만 달라져서 모델이 `window_changed_at changed without a state change`로 거부. 직전 기록이 그대로 남아 **그 뒤 모든 입력이 거부되고 AI가 멈춤** | 상태가 직전 기록과 같으면 바뀐 시각도 직전 기록 값으로 맞춤 (10초 미만 깜빡임은 무시) |
| `VentAgent.set_policy` (추가) | 실행 중 기준값을 바꾸는 함수가 없어서 대시보드 설정(Shadow의 기준·목표·예외 CO2)을 적용할 수 없음 | `Policy`를 받아 예측·기본 판단·추가 규칙에 한 번에 적용. 값이 맞지 않으면 `Policy`를 만들 때 `ValueError` |
| `VentAgent.step` | 시나리오 모드의 실외 관측 시각이 `now`라서 telemetry `ts`(10초 칸 시작)보다 늦음 → `export` 때 `outdoor_observed_at is in the future`로 그 행이 빠짐 | 관측 시각을 10초 칸 시작 이하로 맞춤 |
| `VentAgent.set_prediction_only` (추가) | 창문을 여는 판단을 AI 예측으로만 하고 싶음 (팀 결정) | 켜면 기존 모델의 예측 규칙(15분 뒤 예측 ≥ 기준, 2분 연속)과 4500ppm 보호로만 엶. 지금 측정값 ≥ 기준, 실내 PM·습도 추가 규칙, 비 예보 전 미리 열기는 `HOLD`(`PREDICTION_NOT_CONFIRMED`/`PREDICTION_UNAVAILABLE`). 닫기·안전 규칙은 그대로. `VentAgent(prediction_only=True)`로도 켬 |
| `MessageBuilder.prediction` | 예측 요약(horizons)만 보내고, 준비 전에는 아예 안 보냄 | 팀 요청으로 `ai.update()`의 prediction 전체를 싣고 horizons도 유지. 준비 전에도 `status`와 함께 1분마다 보냄. numpy 숫자·NaN은 JSON에 맞게 변환(`_jsonable`) |

- `AGENT_API_VERSION` 추가 (2: 처음 세 가지, 3: prediction 전체 전송, 4: 예측 전용 열기). `raspberry-pi/ai_link.py`가 시작할 때 4 이상인지 확인합니다.
- `selftest` 7·8절에 위 수정 시험 12개를 추가했습니다(원본 40개 + 12개). 원래 코드로 같은 시험을 돌리면 첫 번째 시험에서 AI가 계속 `INVALID_SENSOR_INPUT`을 냅니다.
- 파이 실행은 `vent_ai.py run` 대신 `raspberry-pi/collector.py` + `ai_link.py`가 합니다(인터넷이 끊겨도 메시지 보관·재전송, 10초 칸 맞춤, 대시보드 설정 받기).

### 2026-11-30 윤호 (팀 결정: 예측 판단 시간 줄이기 + 측정 절대 기준)

상자 실험에서 15분 뒤·2분 연속은 너무 늦고, 입김으로 CO2가 갑자기 오르면 예측이 따라가지 못해서(학습 범위 밖) 바꿨습니다.

| 곳 | 수정 |
|---|---|
| `ventilation_model.Policy` | 설정 3개 추가: `decision_horizon_sec`(예측 판단 지점, 기본 900), `confirm_sec`(확인 시간, 기본 0 = 원래 분 단위 2번), `measured_open_ppm`(측정값으로 여는 기준, 기본 0 = threshold_ppm). **기본값이면 원래와 똑같이 동작** |
| `ventilation_model.Controller._decide` | 위 설정을 사용. `confirm_sec`가 있으면 10초마다 확인해 그 시간 동안 끊김 없이 이어져야 확인, 측정 기준은 `measured_open_ppm` |
| `vent_ai.VentAgent.set_prediction_only` | 켜면 위 설정을 300초 / 60초 / 2000ppm으로 (`PREDICTION_ONLY_DEFAULTS`). 대시보드에서 기준을 바꿔도 유지 |
| `vent_ai` 대기 사유 | 예측이 학습 범위 밖이면 `PREDICTION_OUT_OF_RANGE`로 구분 |

- 원본은 `ventilation_model.orig.py`로 남겨 두었습니다. `selftest`의 파일 확인도 수정본 기준으로 바꿨습니다(전부 통과: 58개).
- 시험 결과: 1분에 48ppm씩 천천히 오르면 예약 시점만 달라지고 실제로 여는 시점(기준 넘기 1분 전)은 같았습니다.
  1분에 약 100ppm씩 오르면 확인이 5번까지 쌓인 뒤 학습 범위를 벗어나 예측으로는 못 열고, 측정 2000 기준으로 열렸습니다.

