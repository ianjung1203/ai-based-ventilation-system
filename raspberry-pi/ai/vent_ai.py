"""열어조 환기 AI — 기존 모델(ventilation_model.py) + 외부 API + 추가 규칙 + SAD MQTT 메시지, 한 파일.

ventilation_model.py 는 원본 그대로 두고 import 만 한다. 필요한 파일은 3개:
    ventilation_model.py (기존 모델, 수정 없음) / model.npz (가중치) / vent_ai.py (이 파일)   + .env (API 키)

명령
    python vent_ai.py selftest              네트워크 없이 전체 시험
    python vent_ai.py outdoor               .env 키로 에어코리아·기상청 실제 호출 확인
    python vent_ai.py demo                  가짜 외부 API로 20분 시뮬레이션(MQTT 메시지 출력)
    python vent_ai.py run [--dry-run]       파이 실행(인증서 ~/airtiming/certs, cmd 구독, LED)
    python vent_ai.py run --collect         학습 데이터 수집 모드(30분 닫힘 + 10분 열림)
    python vent_ai.py export ./raw real.csv S3 telemetry → 학습 CSV

코드에서 쓸 때
    agent = VentAgent("vent-01", outdoor=OutdoorClient(), seq=SeqStore())
    out = agent.step({"co2_ppm":..,"pm25_ugm3":..,"temp_c":..,"humidity_pct":..,"occupancy":..})
    out["messages"] → MQTT 발행, out["command"] → 모터/LED, 동작 후 agent.on_actuator(...) 발행

구성(아래 순서): 1 외부 API / 2 추가 규칙 / 3 SAD 메시지 / 4 VentAgent / 5 학습 CSV / 6 파이 실행 / 7 시험 / 8 명령줄

수정 기록
  2026-11-25 윤호 (파이 연결하며 발견, 판단 규칙·숫자는 그대로)
    - VentAgent._window_at: 10초 안에 창문이 열렸다 닫히면 이후 입력이 계속 거부되어 AI가 멈추던 문제
    - VentAgent.set_policy 추가: 실행 중 기준값 변경(대시보드 Shadow 설정)
    - VentAgent.step: 시나리오 모드 telemetry 의 outdoor_observed_at 이 ts 보다 늦던 문제
    - selftest 에 위 3가지 시험 추가
    - prediction 메시지: 요약(horizons)만 보내던 것을 ai.update() 의 prediction 전체 + horizons 로 (팀 요청),
      예측 준비 전(status != READY)에도 1분마다 보냄
    - 예측 전용 열기(prediction_only): 여는 판단을 AI 예측으로만 (측정값 기준 열기 끔, 닫기·안전 규칙은 그대로)
  2026-11-30 윤호
    - 예측 전용: 5분 뒤 예측(decision_horizon_sec=300), 1분 연속 확인(confirm_sec=60), 측정 CO2 2000 이상이면 바로
      (measured_open_ppm=2000). 이를 위해 ventilation_model.Policy 에 이 3개 설정을 추가(기본값은 원래 동작)
    - 학습 범위 밖 예측이면 이유를 PREDICTION_OUT_OF_RANGE 로 구분
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import dataclasses
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ventilation_model import (VentilationAI, Policy, Reading, SAMPLE_SECONDS, iso, save_csv,
                               validate_series)


# ======================================================================
# 1. 외부 공기 정보 (에어코리아 PM2.5 + 기상청)
# ======================================================================
# 외부 공기 정보 수집기 (에어코리아 PM2.5 + 기상청 초단기실황/예보).
#
# - 표준 라이브러리(urllib)만 사용한다. 파이에 추가 설치 없음.
# - API 키는 코드에 넣지 않는다. .env 또는 환경변수 AIRKOREA_KEY / KMA_KEY 에서 읽는다.
#   (공공데이터포털 키 하나로 두 서비스 모두 쓸 수 있으므로 같은 값이어도 된다.)
# - 호출 실패·측정소 통신장애("-")에도 멈추지 않는다. 마지막으로 받은 값을 계속 쓰고,
#   오래되면(관측 시각이 2시간 넘게 지나면) 기존 모델이 알아서 OUTDOOR_DATA_STALE 로 보수적으로 판단한다.
# - ventilation_model.Reading 이 요구하는 외부 필드를 그대로 만들어 준다.

KST = timezone(timedelta(hours=9))

AIRKOREA_URL = "https://apis.data.go.kr/B552584/ArpltnInforInqireSvc/getMsrstnAcctoRltmMesureDnsty"
KMA_NCST_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
KMA_FCST_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtFcst"

# 기본 위치: 숭실대(동작구 상도동). 측정소가 통신장애면 다음 측정소로 넘어간다.
DEFAULT_STATIONS = ("동작구", "관악구", "서초구", "영등포구")
DEFAULT_NX, DEFAULT_NY = 59, 125

# 실외 CO2는 공공 API가 없어서 대기 평균값을 상수로 쓴다(모델 입력 필수 항목).
OUTDOOR_CO2_PPM = 420.0

# 아직 한 번도 못 받았을 때 쓰는 자리값. observed_at=0 이라서 모델은 "오래된 외부 정보"로 본다.
PLACEHOLDER = {"outdoor_pm25_ugm3": 15.0, "outdoor_temp_c": 15.0, "outdoor_humidity_pct": None,
               "outdoor_precip_type": 0, "precip_forecast_at": None}


# ───────── .env ─────────
def load_env(path: str | os.PathLike | None = None) -> dict:
    """아주 단순한 .env 읽기(KEY=VALUE). 이미 있는 환경변수는 덮어쓰지 않는다."""
    candidates = [Path(path)] if path else [Path.cwd() / ".env", Path(__file__).resolve().parent / ".env",
                                             Path(__file__).resolve().parent.parent / ".env"]
    loaded = {}
    for p in candidates:
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            loaded[k] = v
            os.environ.setdefault(k, v)
        break
    return loaded


# ───────── 응답 해석(네트워크 없이 테스트 가능) ─────────
def _num(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None  # NaN 제외


def _items(payload: dict) -> list:
    body = (payload or {}).get("response", {}).get("body", {})
    items = body.get("items", [])
    if isinstance(items, dict):  # 기상청은 {"item": [...]}
        items = items.get("item", [])
    return items if isinstance(items, list) else []


def _header_ok(payload: dict) -> tuple[bool, str]:
    header = (payload or {}).get("response", {}).get("header", {})
    code = str(header.get("resultCode", ""))
    return code in ("00", "0"), f"{code} {header.get('resultMsg', '')}".strip()


def parse_airkorea_time(text: str) -> float:
    """'2026-11-24 23:00' 또는 '2026-11-24 24:00'(=다음날 00시) → UTC epoch."""
    date, hm = text.strip().split(" ")
    hour, minute = (int(x) for x in hm.split(":"))
    base = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=KST)
    return (base + timedelta(hours=hour, minutes=minute)).timestamp()


def parse_airkorea(payload: dict) -> dict | None:
    """가장 최근의 '정상' PM2.5 값. '-'(통신장애·점검)이거나 flag가 있으면 건너뛴다."""
    ok, msg = _header_ok(payload)
    if not ok:
        raise ValueError(f"AIRKOREA {msg}")
    best = None
    for it in _items(payload):
        value = _num(it.get("pm25Value"))
        if value is None or it.get("pm25Flag"):
            continue
        try:
            ts = parse_airkorea_time(it.get("dataTime", ""))
        except (ValueError, AttributeError):
            continue
        if best is None or ts > best["observed_at"]:
            best = {"outdoor_pm25_ugm3": value, "observed_at": ts, "data_time": it.get("dataTime"),
                    "pm25_grade": it.get("pm25Grade1h") or it.get("pm25Grade")}
    return best


def _kma_ts(date: str, hhmm: str) -> float:
    return datetime.strptime(date + hhmm, "%Y%m%d%H%M").replace(tzinfo=KST).timestamp()


def parse_kma_ncst(payload: dict) -> dict | None:
    """초단기실황: T1H(기온), REH(습도), PTY(강수형태)."""
    ok, msg = _header_ok(payload)
    if not ok:
        raise ValueError(f"KMA_NCST {msg}")
    values, observed = {}, None
    for it in _items(payload):
        cat, v = it.get("category"), _num(it.get("obsrValue"))
        if cat in ("T1H", "REH", "PTY", "RN1", "WSD") and v is not None and abs(v) < 900:  # -998.9 = 결측
            values[cat] = v
            observed = _kma_ts(it["baseDate"], it["baseTime"])
    if "T1H" not in values:
        return None
    return {"outdoor_temp_c": values["T1H"], "outdoor_humidity_pct": values.get("REH"),
            "outdoor_precip_type": int(values.get("PTY", 0)), "wind_ms": values.get("WSD"),
            "rain_mm": values.get("RN1"), "observed_at": observed}


def parse_kma_fcst(payload: dict, after_ts: float) -> float | None:
    """초단기예보(6시간)에서 처음으로 비·눈(PTY != 0)이 예보된 시각. 없으면 None."""
    ok, msg = _header_ok(payload)
    if not ok:
        raise ValueError(f"KMA_FCST {msg}")
    times = []
    for it in _items(payload):
        if it.get("category") != "PTY":
            continue
        v = _num(it.get("fcstValue"))
        if v:
            ts = _kma_ts(it["fcstDate"], it["fcstTime"])
            if ts > after_ts:
                times.append(ts)
    return min(times) if times else None


def kma_base(now_ts: float, kind: str) -> tuple[str, str]:
    """기상청 발표 시각. 실황은 매시 정각 자료가 약 40분 뒤, 예보는 매시 30분 자료가 약 45분 뒤 나온다."""
    t = datetime.fromtimestamp(now_ts, KST)
    if kind == "ncst":
        t = (t - timedelta(minutes=40)).replace(minute=0, second=0, microsecond=0)
    else:
        t = (t - timedelta(minutes=45)).replace(minute=30, second=0, microsecond=0)
    return t.strftime("%Y%m%d"), t.strftime("%H%M")


# ───────── 수집기 ─────────
def _http_get_json(url: str, params: dict, timeout: float = 10.0) -> dict:
    query = urllib.parse.urlencode(params, safe="%")
    req = urllib.request.Request(f"{url}?{query}", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:  # 키 오류면 XML 오류 메시지가 온다
        raise ValueError(f"not JSON (키 등록/인코딩 확인): {text[:120]}") from e


class OutdoorClient:
    """refresh()를 주기적으로(기본 10분) 부르고, snapshot()으로 최신 값을 꺼내 쓴다.

    fetch 인자로 가짜 함수를 넣으면 네트워크 없이 시험할 수 있다: fetch(url, params) -> dict
    """

    def __init__(self, airkorea_key: str | None = None, kma_key: str | None = None,
                 stations=DEFAULT_STATIONS, nx: int = DEFAULT_NX, ny: int = DEFAULT_NY,
                 refresh_sec: int = 600, fetch=None, clock=time.time):
        if airkorea_key is None or kma_key is None:
            load_env()
        self.airkorea_key = airkorea_key or os.environ.get("AIRKOREA_KEY", "")
        self.kma_key = kma_key or os.environ.get("KMA_KEY", "") or self.airkorea_key
        self.stations, self.nx, self.ny = tuple(stations), nx, ny
        self.refresh_sec = refresh_sec
        self._fetch = fetch or _http_get_json
        self._clock = clock
        self._lock = threading.Lock()
        self._pm = None        # {"outdoor_pm25_ugm3", "observed_at", "station", ...}
        self._weather = None   # {"outdoor_temp_c", "outdoor_humidity_pct", "outdoor_precip_type", "observed_at"}
        self._precip_forecast_at = None
        self._scenario = None
        self._last_refresh = 0.0
        self.errors: list[str] = []

    # 시나리오 모드(SAD Shadow scenario): API 대신 이 값을 쓴다. None 이면 해제.
    def set_scenario(self, scenario: dict | None):
        with self._lock:
            self._scenario = dict(scenario) if scenario else None

    def refresh(self, force: bool = False) -> list[str]:
        now = self._clock()
        if not force and now - self._last_refresh < self.refresh_sec:
            return []
        self._last_refresh = now
        errors = []
        if not self.airkorea_key:
            errors.append("AIRKOREA_KEY 없음(.env 확인)")
        else:
            pm = None
            for station in self.stations:
                try:
                    pm = parse_airkorea(self._fetch(AIRKOREA_URL, {
                        "serviceKey": self.airkorea_key, "returnType": "json", "numOfRows": 6, "pageNo": 1,
                        "stationName": station, "dataTerm": "DAILY", "ver": "1.0"}))
                except Exception as e:  # noqa: BLE001 - 다음 측정소로 넘어간다
                    errors.append(f"AIRKOREA[{station}] {e}")
                    continue
                if pm and now - pm["observed_at"] <= 3 * 3600:
                    pm["station"] = station
                    break
                errors.append(f"AIRKOREA[{station}] 최근 3시간 정상값 없음(통신장애·점검)")
                pm = None
            if pm:
                with self._lock:
                    self._pm = pm
        if not self.kma_key:
            errors.append("KMA_KEY 없음(.env 확인)")
        else:
            for back in (0, 3600):  # 발표 전이면(NO_DATA) 한 시간 전 자료
                try:
                    d, t = kma_base(now - back, "ncst")
                    w = parse_kma_ncst(self._fetch(KMA_NCST_URL, {
                        "serviceKey": self.kma_key, "dataType": "JSON", "numOfRows": 20, "pageNo": 1,
                        "base_date": d, "base_time": t, "nx": self.nx, "ny": self.ny}))
                except Exception as e:  # noqa: BLE001
                    errors.append(f"KMA_NCST {e}")
                    continue
                if w:
                    with self._lock:
                        self._weather = w
                    break
            try:
                d, t = kma_base(now, "fcst")
                f = parse_kma_fcst(self._fetch(KMA_FCST_URL, {
                    "serviceKey": self.kma_key, "dataType": "JSON", "numOfRows": 60, "pageNo": 1,
                    "base_date": d, "base_time": t, "nx": self.nx, "ny": self.ny}), after_ts=now)
                with self._lock:
                    self._precip_forecast_at = f
            except Exception as e:  # noqa: BLE001 - 예보는 없어도 판단 가능
                errors.append(f"KMA_FCST {e}")
        self.errors = errors
        return errors

    def snapshot(self, now: float | None = None) -> dict:
        """모델 입력용 외부 필드 + 메시지용 부가 정보."""
        now = self._clock() if now is None else now
        with self._lock:
            if self._scenario:
                s = self._scenario
                return {"outdoor_pm25_ugm3": float(s.get("pm25", s.get("outdoor_pm25_ugm3", 15))),
                        "outdoor_temp_c": float(s.get("temp", s.get("outdoor_temp_c", 15))),
                        "outdoor_humidity_pct": s.get("humidity", s.get("outdoor_humidity_pct")),
                        "outdoor_precip_type": int(s.get("precip_type", 0)),
                        "precip_forecast_at": s.get("precip_forecast_at"),
                        "outdoor_co2_ppm": OUTDOOR_CO2_PPM, "outdoor_observed_at": now,
                        "outdoor_source": "SCENARIO", "station": None}
            out = dict(PLACEHOLDER)
            observed = []
            if self._pm:
                out["outdoor_pm25_ugm3"] = self._pm["outdoor_pm25_ugm3"]
                observed.append(self._pm["observed_at"])
            if self._weather:
                for k in ("outdoor_temp_c", "outdoor_humidity_pct", "outdoor_precip_type"):
                    if self._weather.get(k) is not None:
                        out[k] = self._weather[k]
                observed.append(self._weather["observed_at"])
            fc = self._precip_forecast_at
            out["precip_forecast_at"] = fc if fc and fc > now else None
            # 둘 다 있어야 '신선'. 하나라도 없으면 0 → 모델이 오래된 정보로 처리(보수적).
            out["outdoor_observed_at"] = min(min(observed), now) if len(observed) == 2 else 0.0
            out["outdoor_co2_ppm"] = OUTDOOR_CO2_PPM
            out["outdoor_source"] = "API"
            out["station"] = self._pm.get("station") if self._pm else None
            return out

# ======================================================================
# 2. 추가 규칙 (기존 판단의 후처리)
# ======================================================================
# 기존 모델(ventilation_model.py)에 없는 규칙만 덧붙이는 후처리 계층.
#
# 원칙
# - 기존 Controller의 판단·숫자(0℃/33℃, 외부정보 2시간, ACH 20, PM 35/75, CO2 1000/800/2000/4500 등)는
#   절대 바꾸지 않는다. 기존 결정을 입력으로 받아 "추가 규칙"만 적용한다.
# - 안전 쪽 결정(최대 600초, 비·눈, 외부 PM 매우나쁨, 외부정보 오래됨, 입력 오류, CO2 보호모드)은 절대 뒤집지 않는다.
# - 추가 규칙이 창문을 '여는' 경우는 기존 모델이 "CO2는 괜찮다(HOLD CO2_BELOW_THRESHOLD)"고 한 때뿐이다.
#
# 추가 규칙 (하드규칙 v3 문서 번호)
#   P1/P2  실내 PM2.5 ≥ 35 이고 실외가 더 깨끗하면 환기(PM_INDOOR_HIGH), ≥ 50 이면 경고
#   H2/H3  습도 30~80% 밖이면 경고, > 80% 이고 실외(기상청 REH)가 더 건조·실외 PM 양호면 환기(HUMIDITY_HIGH)
#   T3     환기 중 실내 온도 18℃ 미만(바깥이 더 추움)/28℃ 초과(바깥이 더 더움)면 중단(TEMP_STOP)
#   N3     인원 대비 환기 부족 경고(정상상태 CO2 ≥ 1000)
#   N5     인원 0명이면 '예측만으로' 여는 추천은 취소(NO_OCCUPANTS), 현재 CO2 ≥ 1000이면 그대로
#   N8     인원 10명 초과 경고

# 기존 모델이 내는 '안전' 사유: 추가 규칙이 덮어쓰지 않는다.
SAFETY_REASONS = {
    "MAXIMUM_OPEN_TIME", "PRECIPITATION", "OUTDOOR_PM_VERY_HIGH", "OUTDOOR_DATA_STALE",
    "INVALID_SENSOR_INPUT", "OUT_OF_ORDER_READING", "STALE_OR_FUTURE_READING", "PROTECTION_CO2",
    "REOPEN_COOLDOWN", "CO2_2000_PM_EXCEPTION", "NO_READING",
}
# 추가 규칙이 창문을 새로 열어도 되는 기존 결정(= CO2 기준으로는 열 필요 없음)
CO2_OK_REASONS = {"CO2_BELOW_THRESHOLD", "MEASURED_RULE_FALLBACK"}
# 기존 모델이 CO2 '예측'만으로 여는 경우(현재 CO2 < 1000)
PREDICTION_DRIVEN = {"PREDICTED_THRESHOLD_CROSSING", "VENTILATION_REQUIRED", "SPLIT_VENTILATION"}


@dataclass(frozen=True)
class ExtraPolicy:
    # 실내 PM2.5 (실내공기질 관리법 시행규칙 유지기준)
    indoor_pm_vent_ugm3: float = 35
    indoor_pm_warn_ugm3: float = 50
    indoor_pm_done_ugm3: float = 25      # 【팀】 이 아래로 내려가면 PM 환기 종료
    # 습도 (학교보건법 시행규칙 별표2)
    humidity_low_pct: float = 30
    humidity_high_pct: float = 80
    humidity_done_pct: float = 70        # 【팀】 이 아래로 내려가면 습도 환기 종료
    humidity_outdoor_margin_pct: float = 10  # 【팀】 실외가 이만큼 이상 건조할 때만
    # 실내 온도 (학교보건법 시행규칙 별표2)
    indoor_temp_low_c: float = 18
    indoor_temp_high_c: float = 28
    # 재실 인원 (건축물의 설비기준 별표1의6 / 【팀】 모형 최대 10명)
    max_occupancy: int = 10
    # 추가 규칙 환기 1회 시간: 기존 모델의 '나눠서 환기' 120초와 같게
    extra_open_sec: int = 120


class ExtraRules:
    def __init__(self, base_policy: Policy | None = None, extra: ExtraPolicy | None = None):
        self.p = base_policy or Policy()
        self.x = extra or ExtraPolicy()
        self.episode = None  # {"reason", "origin", "deadline"} 추가 규칙으로 연 환기
        self._outdoor_rh = None
        self._pending = None  # OPEN을 권고했지만 아직 창문이 열렸다는 보고 전

    # ── 상태 저장/복구(재부팅) ──
    def state_dict(self):
        return {"episode": self.episode, "pending": self._pending}

    def load_state_dict(self, state):
        self.episode = state.get("episode")
        self._pending = state.get("pending")

    # ── 본체 ──
    def apply(self, reading: Reading, decision: dict, forecast: dict, outdoor_humidity_pct=None,
              history=None) -> dict:
        r, p, x = reading, self.p, self.x
        self._outdoor_rh = outdoor_humidity_pct
        d = dict(decision)
        d["reason_codes"] = list(decision.get("reason_codes", []))
        base_reason = d["reason_codes"][0] if d["reason_codes"] else ""
        warnings = []
        outdoor_fresh = r.timestamp - r.outdoor_observed_at <= 7200

        # 경고(동작은 바꾸지 않음)
        if r.indoor_pm25_ugm3 >= x.indoor_pm_warn_ugm3:
            warnings.append("INDOOR_PM_HIGH")
        if r.humidity_pct < x.humidity_low_pct:
            warnings.append("HUMIDITY_LOW")
        elif r.humidity_pct > x.humidity_high_pct:
            warnings.append("HUMIDITY_HIGH")
        if r.occupancy_count > x.max_occupancy:
            warnings.append("OCCUPANCY_OVER_LIMIT")
        css = self.steady_state_co2(r, history)
        if r.occupancy_count > 0 and css is not None and css >= p.threshold_ppm:
            warnings.append("VENTILATION_INSUFFICIENT_FOR_OCCUPANCY")  # 인원 대비 환기 부족(N3)
        if r.indoor_pm25_ugm3 >= x.indoor_pm_vent_ugm3 and r.outdoor_pm25_ugm3 >= r.indoor_pm25_ugm3:
            warnings.append("INDOOR_PM_HIGH_OUTDOOR_WORSE")  # P3: 열어도 소용없음

        # 창문이 실제로 열렸으면 대기 중이던 추가 환기를 에피소드로 확정
        if not r.window_open:
            if self.episode is not None:
                self.episode = None
        elif self._pending and self.episode is None and 0 <= r.window_changed_at - self._pending["at"] <= 30:
            self.episode = {"reason": self._pending["reason"], "origin": r.window_changed_at,
                            "deadline": r.window_changed_at + self._pending["duration"]}
        if self._pending and r.timestamp - self._pending["at"] > 30:
            self._pending = None

        d = self._extra_open(r, d, base_reason, outdoor_fresh)
        d = self._temperature_stop(r, d)
        d = self._no_occupants(r, d)

        if css is not None:
            d["steady_state_co2_ppm"] = round(css, 1)
        d["warnings"] = sorted(set(d.get("warnings", []) + warnings))
        d["extra_rules_version"] = "extra-v1"
        return d

    # P1·H3: CO2는 괜찮은데 실내 PM/습도 때문에 여는 환기
    def _extra_open(self, r, d, base_reason, outdoor_fresh):
        p, x = self.p, self.x
        action = d["action"]
        # 1) 진행 중인 추가 환기 에피소드 관리
        if self.episode and r.window_open:
            if base_reason in SAFETY_REASONS or action in ("KEEP_OPEN", "OPEN"):
                # 안전 사유 또는 기존 모델이 CO2 때문에 계속 열자고 함 → 기존 결정 그대로
                if base_reason in SAFETY_REASONS:
                    self.episode = None
                return d
            still = self._still_needed(self.episode["reason"], r)
            if still and r.timestamp < self.episode["deadline"] and outdoor_fresh:
                return self._as(d, "KEEP_OPEN", self.episode["reason"], base_reason,
                                remaining_sec=math.ceil(self.episode["deadline"] - r.timestamp))
            reason = "EXTRA_VENTILATION_DONE" if not still else "OPEN_BUDGET_FINISHED"
            self.episode = None
            return self._as(d, "CLOSE", reason, base_reason)

        # 2) 새로 열지 판단: 기존 모델이 "CO2 때문에 열 필요 없음"이라고 했고 창문이 닫혀 있을 때만
        if r.window_open or action != "HOLD" or base_reason not in CO2_OK_REASONS or not outdoor_fresh:
            return d
        reason = None
        if (r.indoor_pm25_ugm3 >= x.indoor_pm_vent_ugm3
                and r.outdoor_pm25_ugm3 < r.indoor_pm25_ugm3
                and r.outdoor_pm25_ugm3 <= p.pm_close_ugm3):
            reason = "PM_INDOOR_HIGH"
        elif self._humid_vent_ok(r, self._outdoor_rh):
            reason = "HUMIDITY_HIGH"
        if reason is None:
            return d
        duration = x.extra_open_sec
        if r.outdoor_pm25_ugm3 > p.pm_split_ugm3:  # 기존 '나눠서 환기' 한도와 같게
            duration = min(duration, p.pm_split_open_sec)
        if r.outdoor_temp_c <= 0 or r.outdoor_temp_c >= 33:  # 기존 모델과 같은 기온 반감 규칙
            duration = max(10, duration // 2)
        self._pending = {"reason": reason, "duration": duration, "at": r.timestamp}
        return self._as(d, "OPEN", reason, base_reason, start_at=iso(r.timestamp), duration_sec=duration)

    def _humid_vent_ok(self, r, outdoor_rh):
        x = self.x
        return (outdoor_rh is not None and r.humidity_pct > x.humidity_high_pct
                and outdoor_rh <= r.humidity_pct - x.humidity_outdoor_margin_pct
                and r.outdoor_pm25_ugm3 <= self.p.pm_split_ugm3)

    def _still_needed(self, reason, r):
        if reason == "PM_INDOOR_HIGH":
            return r.indoor_pm25_ugm3 > self.x.indoor_pm_done_ugm3 and r.outdoor_pm25_ugm3 < r.indoor_pm25_ugm3
        if reason == "HUMIDITY_HIGH":
            return r.humidity_pct > self.x.humidity_done_pct
        return False

    # T3: 환기 중/환기 시작 전 실내 온도 범위 이탈 → 중단 (CO2 2000 이상·보호모드는 예외)
    def _temperature_stop(self, r, d):
        p, x = self.p, self.x
        if d["action"] not in ("OPEN", "KEEP_OPEN", "SCHEDULED"):
            return d
        if d.get("protection_active") or r.co2_ppm >= p.pm_exception_co2_ppm:
            return d
        too_cold = r.temp_c < x.indoor_temp_low_c and r.outdoor_temp_c < r.temp_c
        too_hot = r.temp_c > x.indoor_temp_high_c and r.outdoor_temp_c > r.temp_c
        if not (too_cold or too_hot):
            return d
        self.episode = None
        self._pending = None
        base = d["reason_codes"][0] if d["reason_codes"] else ""
        return self._as(d, "CLOSE" if r.window_open else "HOLD", "TEMP_STOP", base)

    # N5: 인원 0명이면 '예측만으로' 여는 추천 취소
    def _no_occupants(self, r, d):
        if r.occupancy_count != 0 or r.window_open or r.co2_ppm >= self.p.threshold_ppm:
            return d
        base = d["reason_codes"][0] if d["reason_codes"] else ""
        if d["action"] in ("OPEN", "SCHEDULED") and base in PREDICTION_DRIVEN:
            return self._as(d, "HOLD", "NO_OCCUPANTS", base)
        return d

    # N3: 닫힌 상태 최근 기울기로 정상상태 CO2 = C_out + S / ACH (ACH는 기존 fallback 20 그대로)
    def steady_state_co2(self, r, history):
        if not history or len(history) < 7:
            return None
        rows = [h for h in history if not h.window_open][-31:]
        if len(rows) < 7 or rows[-1].timestamp != r.timestamp:
            return None
        dt = rows[-1].timestamp - rows[0].timestamp
        if dt <= 0:
            return None
        slope = (rows[-1].co2_ppm - rows[0].co2_ppm) / dt  # ppm/s
        leak = 0.4 / 3600 * max(0.0, r.co2_ppm - r.outdoor_co2_ppm)  # 닫힘 누기(모델 합성 가정 0.4/h)
        source = max(0.0, slope + leak)
        return r.outdoor_co2_ppm + source * 3600 / self.p.fallback_ach

    @staticmethod
    def _as(d, action, reason, base_reason, **extra):
        out = dict(d)
        out.update(action=action, reason_codes=[reason] + ([base_reason] if base_reason and base_reason != reason else []),
                   start_at=extra.pop("start_at", None), duration_sec=extra.pop("duration_sec", None))
        out.update(extra)
        out["overridden_by"] = "extra_rules"
        return out

    def describe(self):
        return asdict(self.x)

# ======================================================================
# 3. SAD 4.2 MQTT 메시지
# ======================================================================
# SAD 4.2 MQTT 메시지 만들기 (서버 cloud/ 와 fake_pi.py 형식에 맞춤).
#
# 공통 필드: schema_version=1, ts(UTC ISO 밀리초 Z), msg_id="{device}-{seq}", seq(재시작해도 이어지는 증가 번호), run_id
# 규칙: 값이 없는 필드는 null 대신 아예 뺀다(특히 actuator의 cmd_id·rec_id).
# 토픽: vent/{device_id}/{telemetry|heartbeat|occupancy|prediction|recommendation|alert|actuator}

SCHEMA_VERSION = 1

# 기존 모델 사유 → SAD reason_code (서버 notify REASON_TEXT 와 같은 이름)
REASON_MAP = {
    "VENTILATION_REQUIRED": "CO2_HIGH",
    "PREDICTED_THRESHOLD_CROSSING": "CO2_HIGH",
    "SPLIT_VENTILATION": "PM_BAD_SPLIT",
    "OUTDOOR_PM_VERY_HIGH": "PM_VERY_BAD_HOLD",
    "CO2_2000_PM_EXCEPTION": "CO2_OVERRIDE",
    "PROTECTION_CO2": "PROTECT_OPEN",
}
# 대시보드/알림 문구 제안(정훈 notify REASON_TEXT 에 추가하면 됨)
NEW_REASON_TEXT = {
    "PM_INDOOR_HIGH": "실내 미세먼지가 높아서 환기해요",
    "HUMIDITY_HIGH": "실내 습도가 높아서 환기해요",
    "TEMP_STOP": "실내 온도가 범위를 벗어나 환기를 멈춰요",
    "NO_OCCUPANTS": "사람이 없어서 예측 환기를 취소했어요",
    "PRE_VENTILATION_BEFORE_PRECIPITATION": "곧 비·눈 예보가 있어 미리 짧게 환기해요",
    "PRECIPITATION": "비·눈이 와서 환기를 미뤄요",
    "OUTDOOR_DATA_STALE": "바깥 공기 정보가 오래돼서 환기를 미뤄요",
    "PREDICTION_UNAVAILABLE": "AI 예측이 아직 준비되지 않아 환기를 미뤄요",
    "PREDICTION_NOT_CONFIRMED": "AI 예측으로는 아직 환기가 필요하지 않아요",
    "PREDICTION_OUT_OF_RANGE": "AI가 배운 범위를 벗어난 상황이라 예측을 쓰지 않아요",
}
NEED_VENT_ACTIONS = {"OPEN", "KEEP_OPEN", "SCHEDULED"}


def iso_ms(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{int(round((ts % 1) * 1000)) % 1000:03d}Z"


def parse_iso(text: str) -> float:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()


def drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


ENVELOPE_KEYS = {"schema_version", "ts", "msg_id", "seq", "run_id"}


def _jsonable(v):
    """서버로 보낼 수 있는 값으로: numpy 숫자 -> 파이썬 숫자, NaN·무한대 -> None, 튜플 -> 리스트."""
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if hasattr(v, "item") and not isinstance(v, (str, bytes)):
        try:
            v = v.item()
        except (TypeError, ValueError):
            pass
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def sad_reason(decision: dict) -> str:
    codes = decision.get("reason_codes") or [""]
    code = REASON_MAP.get(codes[0], codes[0])
    # 열어도 목표(800ppm)까지 못 내린다는 예측이면 SAD의 UNREACHABLE
    if code == "CO2_HIGH" and decision.get("target_may_not_be_reached"):
        return "UNREACHABLE"
    return code


class SeqStore:
    """재시작해도 이어지는 seq. 윤호 cloud_test.py 와 같은 파일 형식(숫자 하나)이라 같은 파일을 이어 쓸 수 있다.
    기본 경로: ~/airtiming/.vent_seq"""

    def __init__(self, path: str | os.PathLike = Path.home() / "airtiming" / ".vent_seq"):
        self.path = Path(path)
        self._lock = threading.Lock()
        try:
            text = self.path.read_text().strip()
            self._seq = int(json.loads(text)["seq"]) if text.startswith("{") else int(text)
        except (OSError, ValueError, KeyError, TypeError):
            self._seq = 0

    def next(self) -> int:
        with self._lock:
            self._seq += 1
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(str(self._seq))
            os.replace(tmp, self.path)
            return self._seq


class MemorySeq:
    def __init__(self, start=0):
        self._seq = start

    def next(self):
        self._seq += 1
        return self._seq


class MessageBuilder:
    def __init__(self, device_id: str = "vent-01", seq=None, run_id: str = "NONE"):
        self.device_id = device_id
        self.seq = seq or MemorySeq()
        self.run_id = run_id or "NONE"

    def topic(self, name: str) -> str:
        return f"vent/{self.device_id}/{name}"

    def _base(self, ts: float) -> dict:
        n = self.seq.next()
        return {"schema_version": SCHEMA_VERSION, "ts": iso_ms(ts), "msg_id": f"{self.device_id}-{n}",
                "seq": n, "run_id": self.run_id}

    def _msg(self, name, ts, body):
        payload = self._base(ts)
        payload.update(drop_none(body))
        return (self.topic(name), payload)

    # ① telemetry
    def telemetry(self, ts, sensor: dict, outdoor: dict, window_open: bool, window_changed_at: float,
                  quality: str = "OK"):
        observed = outdoor.get("outdoor_observed_at") or None
        real = observed is not None  # 외부값을 아직 못 받았으면 자리값(15/15)을 화면에 보내지 않는다
        return self._msg("telemetry", ts, {
            "co2_ppm": sensor.get("co2_ppm"), "pm25_ugm3": sensor.get("pm25_ugm3"),
            "temp_c": sensor.get("temp_c"), "humidity_pct": sensor.get("humidity_pct"),
            "occupancy": sensor.get("occupancy"),
            "outdoor_pm25_ugm3": outdoor.get("outdoor_pm25_ugm3") if real else None,
            "outdoor_temp_c": outdoor.get("outdoor_temp_c") if real else None,
            "outdoor_source": outdoor.get("outdoor_source", "API"), "quality": quality,
            # ↓ SAD 기본 필드 외 추가: 실제 데이터 학습(python vent_ai.py export)에 필요
            "window_open": bool(window_open), "window_changed_at": iso_ms(window_changed_at),
            "outdoor_observed_at": iso_ms(observed) if observed else None,
            "outdoor_humidity_pct": outdoor.get("outdoor_humidity_pct"),
            "outdoor_precip_type": outdoor.get("outdoor_precip_type"),
            "outdoor_co2_ppm": outdoor.get("outdoor_co2_ppm"),
            "outdoor_station": outdoor.get("station"),
        })

    # ② heartbeat
    def heartbeat(self, ts, uptime_s: int, outbox_size: int, model_version: str, time_synced: bool = True):
        return self._msg("heartbeat", ts, {"uptime_s": int(uptime_s), "outbox_size": int(outbox_size),
                                           "model_version": model_version, "time_synced": bool(time_synced)})

    # ③ occupancy
    def occupancy(self, ts, count: int, direction: str | None = None, source: str = "TOF"):
        return self._msg("occupancy", ts, {"direction": direction, "count": int(count), "source": source})

    # ④ prediction : ai.update() 의 prediction 전체 + SAD 4.2 horizons(닫힌 곡선 300/600/900초 → 5/10/15분)
    # [수정 2026-11-25 윤호] 팀 요청으로 예측 결과(status, base_ts, curves, threshold_eta_sec, inference_ms ...)를
    # 그대로 싣는다. 예측이 아직 준비 안 됐을 때(status != READY)도 보내서 화면이 '준비 중'을 표시할 수 있게 한다.
    def prediction(self, ts, forecast: dict, model_version: str):
        body = {k: v for k, v in _jsonable(forecast or {}).items() if k not in ENVELOPE_KEYS}
        body.setdefault("model_version", model_version)
        curve = (forecast.get("curves") or {}).get("closed") or {}
        if forecast.get("status") == "READY" and curve.get("seconds"):
            by_sec = dict(zip(curve["seconds"], curve["co2_ppm"]))
            horizons = [{"min": s // 60, "co2_ppm": round(float(by_sec[s]), 1)} for s in (300, 600, 900) if s in by_sec]
            if horizons:
                body["horizons"] = horizons
        return self._msg("prediction", ts, body)

    # ⑤ recommendation
    def recommendation(self, ts, decision: dict, rec_id: str | None = None, co2_ppm=None, model_version=None):
        rec_id = rec_id or str(uuid.uuid4())
        need = decision.get("action") in NEED_VENT_ACTIONS
        start = decision.get("start_at")
        duration = decision.get("duration_sec")
        if need and duration is not None:
            duration = int(min(600, max(10, round(duration))))
        body = {
            "rec_id": rec_id, "need_vent": need,
            "start_ts": iso_ms(parse_iso(start)) if (need and start) else (iso_ms(ts) if need else None),
            "duration_sec": duration if need else None,
            "reason_code": sad_reason(decision),
            # ↓ 추가 정보(서버는 SELECT * 로 그대로 저장)
            "action": decision.get("action"), "reason_codes": decision.get("reason_codes"),
            "warnings": decision.get("warnings") or None, "co2_ppm": co2_ppm,
            "model_version": model_version, "policy_version": decision.get("policy_version"),
        }
        return rec_id, self._msg("recommendation", ts, body)

    # ⑥ alert : 반드시 같은 rec_id 의 recommendation 다음에
    def alert(self, ts, rec_id: str):
        return self._msg("alert", ts, {"rec_id": rec_id})

    # ⑦ actuator
    def actuator(self, ts, state: str, trigger: str, rec_id=None, cmd_id=None, result=None,
                 co2_ppm_at=None, est_ach=None):
        assert state in ("OPEN", "CLOSED", "ERROR") and trigger in ("AUTO", "MANUAL", "SAFETY")
        assert result in (None, "OK", "EXPIRED", "DUPLICATE", "BLOCKED")
        return self._msg("actuator", ts, {"state": state, "trigger": trigger, "rec_id": rec_id, "cmd_id": cmd_id,
                                          "result": result, "co2_ppm_at": co2_ppm_at, "est_ach": est_ach})


class CmdValidator:
    """⑧ cmd 검사(SAD 4.3.1): 30초 지난 명령 EXPIRED, 최근 100개와 같은 cmd_id DUPLICATE, ERROR 상태에서 OPEN BLOCKED."""

    def __init__(self, ttl_sec: int = 30, remember: int = 100):
        self.ttl, self.remember = ttl_sec, remember
        self.recent: list[str] = []

    def check(self, cmd: dict, now: float, actuator_state: str = "CLOSED") -> str:
        cmd_id = cmd.get("cmd_id")
        if not cmd_id or cmd.get("action") not in ("OPEN", "CLOSE"):
            raise ValueError("bad cmd")
        if cmd_id in self.recent:
            return "DUPLICATE"
        self.recent = (self.recent + [cmd_id])[-self.remember:]
        try:
            issued = parse_iso(cmd.get("issued_ts") or cmd.get("ts"))
        except (TypeError, ValueError):
            return "EXPIRED"
        if now - issued > self.ttl:
            return "EXPIRED"
        if actuator_state == "ERROR" and cmd["action"] == "OPEN":
            return "BLOCKED"
        return "OK"

# ======================================================================
# 4. VentAgent (파이 진입점)
# ======================================================================
AGENT_API_VERSION = 5   # 2: set_policy, 10초 안 열림·닫힘 수정 / 3: prediction 전체 전송 / 4: 예측 전용 열기
                        # 5: 예측 전용 = 5분 뒤 예측·1분 연속 확인·측정 절대 기준 2000 (ventilation_model Policy 사용)

# 예측 전용 모드에서 기존 모델이 여는 사유 중 허용하는 것 (예측 확인, 측정 절대 기준, 보호)
CO2_OPEN_REASONS = {"VENTILATION_REQUIRED", "SPLIT_VENTILATION", "CO2_2000_PM_EXCEPTION"}
PREDICTION_ONLY_OPEN_REASONS = CO2_OPEN_REASONS | {"PREDICTED_THRESHOLD_CROSSING", "PROTECTION_CO2"}
# 예측 전용 모드의 판단 숫자 (2026-11-30 팀 결정): 5분 뒤 예측, 1분(6번) 연속 확인, 측정 CO2 2000 이상이면 바로
PREDICTION_ONLY_DEFAULTS = {"decision_horizon_sec": 300, "confirm_sec": 60, "measured_open_ppm": 2000}
MANUAL_HOLD_SEC = 600   # SAD 4.3.1: 수동 명령 후 600초 동안 자동 판단은 모터를 안 움직임
PREDICTION_EVERY_SEC = 60


class VentAgent:
    def __init__(self, device_id="vent-01", model_path=None, outdoor: OutdoorClient | None = None,
                 seq=None, run_id="NONE", allow_synthetic=False, policy: Policy | None = None,
                 extra_policy: ExtraPolicy | None = None, now=None, collect: tuple[int, int] | None = None,
                 prediction_only: bool = False):
        """collect=(닫힘초, 열림초) 이면 '학습 데이터 수집 모드': AI 판단 대신 정해진 주기로 여닫는다
        (기본 권장 (1800, 600) = 30분 닫힘 + 10분 열림, 기존 모델 합성데이터와 같은 실험 구조).
        AI 예측·추천 메시지는 그대로 계산·발행하되, 알림(alert)은 보내지 않는다."""
        now = time.time() if now is None else now
        self.collect = collect
        self.collect_start = now
        self.policy = policy or Policy()
        self.ai = VentilationAI(model_path, device_id, self.policy, allow_synthetic)
        self.rules = ExtraRules(self.policy, extra_policy)
        self.outdoor = outdoor
        self.msg = MessageBuilder(device_id, seq or MemorySeq(), run_id)
        self.cmds = CmdValidator()
        self.started = now
        # 창문(플랩) 실제 상태. 서비스 시작 시 닫는 것이 SAD 규칙 → 닫힘, 쿨다운은 없는 것으로 시작
        self.window = {"open": False, "changed_at": now - self.policy.cooldown_sec - SAMPLE_SECONDS,
                       "prev_open": False, "prev_changed_at": now - self.policy.cooldown_sec - 2 * SAMPLE_SECONDS}
        self.actuator_state = "CLOSED"
        self.manual_until = 0.0
        self.manual_close_at = None
        self.last_slot = None
        self.last_prediction_at = 0.0
        self.last_occupancy = None
        self.last_rec = None        # {"rec_id","sig","action","at"}
        self.last_auto_rec_id = None
        self.open_co2 = None        # (ts, co2) 열린 순간 → 닫힐 때 est_ach 계산
        self.last_row = None
        self.prediction_only = False
        self.prediction_only_params = {}
        if prediction_only:
            self.set_prediction_only(True)

    # ───────── 설정(Shadow) ─────────
    @property
    def model_version(self):
        return self.ai.metadata["model_version"]

    def set_run_id(self, run_id: str | None):
        self.msg.run_id = run_id or "NONE"

    def set_scenario(self, scenario: dict | None):
        if self.outdoor:
            self.outdoor.set_scenario(scenario)

    def set_policy(self, policy: Policy):
        """[추가 2026-11-25 윤호] 실행 중 기준값 바꾸기(대시보드 Shadow 설정: 기준·목표·예외 CO2 등).
        policy 는 Policy(...) 로 만든 것 — 값이 서로 맞지 않으면 Policy 를 만들 때 ValueError 가 난다.
        예측·기본 판단·추가 규칙이 모두 같은 기준을 보도록 한 번에 바꾼다. 기록(history)은 유지한다."""
        if not isinstance(policy, Policy):
            raise TypeError("policy must be ventilation_model.Policy")
        if self.prediction_only:   # 예측 전용 숫자는 대시보드 기준을 바꿔도 유지
            policy = dataclasses.replace(policy, **self.prediction_only_params)
        with self.ai._lock:
            self.policy = policy
            self.ai.policy = policy
            self.ai.controller.policy = policy
            pr = self.ai.predictor
            pr.threshold_ppm, pr.target_ppm, pr.max_open_sec = policy.threshold_ppm, policy.target_ppm, policy.max_open_sec
            self.rules.p = policy

    def set_prediction_only(self, on: bool, **params):
        """[추가 2026-11-25, 수정 2026-11-30 윤호] 예측 전용 열기. 켜면 창문을 '여는' 판단은
        - AI 예측: 닫힌 상태 예측의 decision_horizon_sec(기본 300초=5분) 지점이 기준 이상인 것이
          confirm_sec(기본 60초=10초마다 6번) 동안 끊김 없이 이어지면, 넘을 예상 시각 lead_sec(60초) 전에 연다
        - 측정 절대 기준: 지금 CO2 >= measured_open_ppm(기본 2000)이면 예측 없이 바로 연다
          (입김처럼 갑자기 오르면 AI가 배운 범위를 벗어나 예측을 못 쓰기 때문)
        - 4500ppm 보호 열기, 대시보드 수동 버튼은 그대로
        - 막음: 측정 CO2 >= 기준(threshold)만으로 여는 것, 실내 미세먼지·습도(추가 규칙), 비 예보 전 미리 열기
        - 닫는 규칙·비·미세먼지 보류·재열기 대기·최대 600초는 그대로
        숫자는 ventilation_model.Policy 의 decision_horizon_sec / confirm_sec / measured_open_ppm 으로 들어간다."""
        self.prediction_only = bool(on)
        self.prediction_only_params = {**PREDICTION_ONLY_DEFAULTS, **params} if on else {}
        base = self.policy if on else dataclasses.replace(
            self.policy, decision_horizon_sec=900, confirm_sec=0, measured_open_ppm=0)
        self.set_policy(base)

    def prediction_state(self, forecast):
        """READY / OUT_OF_RANGE(학습 범위 밖) / UNAVAILABLE(준비 전·합성 모델 사용 안 함 등)"""
        forecast = forecast or {}
        closed = (forecast.get("curves") or {}).get("closed") or {}
        source_ok = forecast.get("training_source") == "MEASURED" or self.ai.controller.allow_synthetic_model
        if forecast.get("status") != "READY" or not source_ok:
            return "UNAVAILABLE"
        if closed.get("status") == "OUT_OF_TRAINING_RANGE":
            return "OUT_OF_RANGE"
        return "READY" if closed.get("status") == "READY" else "UNAVAILABLE"

    def _apply_prediction_only(self, d, r, forecast):
        reason = (d.get("reason_codes") or [""])[0]
        state = self.prediction_state(forecast)
        why = {"UNAVAILABLE": "PREDICTION_UNAVAILABLE", "OUT_OF_RANGE": "PREDICTION_OUT_OF_RANGE"}.get(
            state, "PREDICTION_NOT_CONFIRMED")
        if r.window_open:
            return d
        if d["action"] in ("OPEN", "SCHEDULED"):
            if reason in PREDICTION_ONLY_OPEN_REASONS:
                return d                           # 기존 모델이 예측 확인·측정 절대 기준·보호로 연 것
            out = dict(d)                          # 추가 규칙(실내 PM·습도), 비 예보 전 미리 열기 -> 막음
            out.update(action="HOLD", start_at=None, duration_sec=None, overridden_by="prediction_only",
                       reason_codes=[why] + [c for c in d.get("reason_codes", []) if c])
            self.rules._pending = None
            return out
        if d["action"] == "HOLD" and reason in ("CO2_BELOW_THRESHOLD", "MEASURED_RULE_FALLBACK"):
            if state == "READY" and r.co2_ppm < self.policy.threshold_ppm:
                return d                           # 예측상 아직 필요 없음 (이름 그대로)
            out = dict(d)
            out["reason_codes"] = [why] + [c for c in d.get("reason_codes", []) if c]
            return out
        return d

    # ───────── 10초마다 ─────────
    def step(self, sensor: dict, now: float | None = None) -> dict | None:
        """sensor: co2_ppm, pm25_ugm3, temp_c, humidity_pct, occupancy (+ quality 선택). 같은 10초 칸이면 None."""
        now = time.time() if now is None else now
        slot = math.floor(now / SAMPLE_SECONDS) * SAMPLE_SECONDS
        if slot == self.last_slot:
            return None
        self.last_slot = slot
        messages, command = [], None

        out = self.outdoor.snapshot(now) if self.outdoor else dict(
            PLACEHOLDER, outdoor_co2_ppm=OUTDOOR_CO2_PPM, outdoor_observed_at=0.0, outdoor_source="API", station=None)
        # [수정 2026-11-25 윤호] 시나리오 모드는 관측 시각이 now 라서 telemetry ts(10초 칸 시작)보다 늦다.
        # 그대로 보내면 학습 CSV 변환(export) 때 "outdoor_observed_at is in the future"로 그 행이 빠진다.
        if out.get("outdoor_observed_at"):
            out["outdoor_observed_at"] = min(out["outdoor_observed_at"], slot)
        w_open, w_changed = self._window_at(slot)
        quality = sensor.get("quality") or self._quality(sensor)
        messages.append(self.msg.telemetry(slot, sensor, out, w_open, w_changed, quality))

        raw = {"timestamp": slot, "run_id": self.msg.run_id,
               "co2_ppm": sensor.get("co2_ppm"), "temp_c": sensor.get("temp_c"),
               "humidity_pct": sensor.get("humidity_pct"), "indoor_pm25_ugm3": sensor.get("pm25_ugm3"),
               "occupancy_count": sensor.get("occupancy", 0),
               "outdoor_co2_ppm": out["outdoor_co2_ppm"], "outdoor_temp_c": out["outdoor_temp_c"],
               "outdoor_pm25_ugm3": out["outdoor_pm25_ugm3"],
               "window_open": w_open, "window_changed_at": w_changed,
               "outdoor_observed_at": min(out["outdoor_observed_at"] or 0.0, slot),
               "source": "MEASURED", "outdoor_source": "SCENARIO" if out["outdoor_source"] == "SCENARIO" else "MEASURED",
               "outdoor_precip_type": out.get("outdoor_precip_type") or 0,
               "precip_forecast_at": out.get("precip_forecast_at")}
        try:
            result = self.ai.update(raw, now=now)
        except ValueError as e:
            # 입력 거부(센서 30초 넘게 결측 등): 열려 있으면 닫는 쪽으로
            decision = {"action": "CLOSE" if w_open else "HOLD", "reason_codes": ["INVALID_SENSOR_INPUT"],
                        "error": str(e), "start_at": None, "duration_sec": None}
            return {"decision": decision, "messages": messages, "command": self._command(decision, now),
                    "prediction": None}

        row = Reading.parse(result["telemetry"])
        self.last_row = row
        forecast = result["prediction"]
        decision = self.rules.apply(row, result["recommendation"], forecast,
                                    outdoor_humidity_pct=out.get("outdoor_humidity_pct"),
                                    history=list(self.ai._history))
        if self.prediction_only:
            decision = self._apply_prediction_only(decision, row, forecast)

        # ④ prediction: 1분마다 + 인원 변화 시 즉시(N1)
        occ_changed = self.last_occupancy is not None and row.occupancy_count != self.last_occupancy
        self.last_occupancy = row.occupancy_count
        # [수정 2026-11-25 윤호] now 대신 10초 칸(slot)으로 비교: 실행 시각이 몇 ms만 흔들려도 60초가 70초로 밀리던 것
        if slot - self.last_prediction_at >= PREDICTION_EVERY_SEC or occ_changed:
            m = self.msg.prediction(slot, forecast, self.model_version)
            if m:
                messages.append(m)
                self.last_prediction_at = slot

        # ⑤ recommendation (+ ⑥ alert)
        messages += self._recommendation_messages(slot, decision, row)
        command = self._command(decision, now)
        return {"decision": decision, "prediction": forecast, "messages": messages, "command": command,
                "filled_fields": result.get("filled_fields")}

    # 센서 읽기 사이에도 1~2초마다 불러도 됨: 최대 개방·예산 종료·수동 시간 종료를 놓치지 않게
    def check(self, now: float | None = None) -> dict | None:
        now = time.time() if now is None else now
        if self.manual_close_at and now >= self.manual_close_at and self.window["open"]:
            self.manual_close_at = None
            return {"action": "CLOSE", "trigger": "MANUAL", "reason": "MANUAL_DURATION_DONE"}
        health = self.ai.check_health(now)
        if health and health["action"] == "CLOSE":
            trig = "SAFETY" if health["reason_codes"][0] == "MAXIMUM_OPEN_TIME" else "AUTO"
            if trig == "SAFETY" or now >= self.manual_until:
                return {"action": "CLOSE", "trigger": trig, "reason": health["reason_codes"][0]}
        ep = self.rules.episode
        if ep and self.window["open"] and now >= ep["deadline"] and now >= self.manual_until:
            return {"action": "CLOSE", "trigger": "AUTO", "reason": "OPEN_BUDGET_FINISHED"}
        return None

    # ───────── 모터가 실제로 움직인 뒤 호출 ─────────
    def on_actuator(self, state: str, trigger: str = "AUTO", now: float | None = None, rec_id=None,
                    cmd_id=None, result=None):
        now = time.time() if now is None else now
        self.actuator_state = state
        is_open = state == "OPEN"
        extra = {}
        if state in ("OPEN", "CLOSED") and is_open != self.window["open"]:
            self.window = {"open": is_open, "changed_at": now,
                           "prev_open": self.window["open"], "prev_changed_at": self.window["changed_at"]}
            co2 = self.last_row.co2_ppm if self.last_row else None
            if is_open:
                self.open_co2 = (now, co2) if co2 else None
            else:
                extra["co2_ppm_at"] = co2
                extra["est_ach"] = self._est_ach(now, co2)
                self.open_co2 = None
        if trigger == "AUTO" and rec_id is None:
            rec_id = self.last_auto_rec_id
        return self.msg.actuator(now, state, trigger, rec_id=rec_id if trigger != "MANUAL" else None,
                                 cmd_id=cmd_id, result=result, **extra)

    # ───────── ⑧ cmd 수신 ─────────
    def handle_cmd(self, cmd: dict, now: float | None = None) -> dict:
        """반환: {"result", "execute": {"action","duration_sec"} 또는 None, "messages": [...]}
        OK면 모터를 움직인 뒤 on_actuator(state, "MANUAL", cmd_id=..., result="OK") 결과를 발행한다.
        OK가 아니면 messages(actuator 결과 보고)를 바로 발행한다."""
        now = time.time() if now is None else now
        result = self.cmds.check(cmd, now, self.actuator_state)
        if result != "OK":
            state = self.actuator_state if self.actuator_state in ("OPEN", "CLOSED", "ERROR") else "CLOSED"
            return {"result": result, "execute": None,
                    "messages": [self.msg.actuator(now, state, "MANUAL", cmd_id=cmd["cmd_id"], result=result)]}
        self.manual_until = now + MANUAL_HOLD_SEC
        if cmd["action"] == "OPEN":
            dur = int(min(600, max(10, cmd.get("duration_sec") or 120)))
            self.manual_close_at = now + dur
            return {"result": "OK", "execute": {"action": "OPEN", "duration_sec": dur}, "messages": []}
        self.manual_close_at = None
        return {"result": "OK", "execute": {"action": "CLOSE", "duration_sec": 0}, "messages": []}

    def heartbeat(self, now=None, outbox_size=0, time_synced=True):
        now = time.time() if now is None else now
        return self.msg.heartbeat(now, now - self.started, outbox_size, self.model_version, time_synced)

    def occupancy_event(self, count, direction=None, source="TOF", now=None):
        return self.msg.occupancy(time.time() if now is None else now, count, direction, source)

    # ───────── 상태 저장(재부팅 복구) ─────────
    def save_state(self, path):
        state = {"ai": self.ai.state_dict(), "rules": self.rules.state_dict(), "window": self.window,
                 "actuator_state": self.actuator_state, "manual_until": self.manual_until,
                 "last_rec": self.last_rec, "run_id": self.msg.run_id}
        tmp = Path(path).with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(path)

    def load_state(self, path):
        try:
            state = json.loads(Path(path).read_text())
            self.ai.load_state_dict(state["ai"])
            self.rules.load_state_dict(state["rules"])
            self.window, self.actuator_state = state["window"], state["actuator_state"]
            self.manual_until, self.last_rec = state["manual_until"], state["last_rec"]
            self.msg.run_id = state.get("run_id", "NONE")
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False  # 상태가 깨졌으면 새로 시작(보수적)

    # ───────── 내부 ─────────
    def _window_at(self, slot):
        w = self.window
        if w["changed_at"] <= slot:
            is_open, changed = w["open"], w["changed_at"]
        else:
            is_open, changed = w["prev_open"], min(w["prev_changed_at"], slot)
        # [수정 2026-11-25 윤호] 두 측정 사이(10초 안)에 열렸다 닫히면(또는 반대) 상태는 직전 기록과 같은데
        # 바뀐 시각만 달라진다. 기존 모델은 이를 입력 오류로 거부하고, 직전 기록이 그대로 남아 있어서
        # 그 뒤 모든 입력을 계속 거부한다(AI가 멈춤). 10초 미만의 깜빡임은 모델이 본 시각으로 맞춰 없던 일로 한다.
        hist = self.ai._history
        if hist and hist[-1].window_open == is_open and hist[-1].window_changed_at != changed:
            changed = hist[-1].window_changed_at
        return is_open, changed

    @staticmethod
    def _quality(s):
        co2, pm = s.get("co2_ppm"), s.get("pm25_ugm3")
        if co2 is None or pm is None:
            return "SENSOR_ERROR"
        if not 400 <= co2 <= 5000 or not 0 <= pm <= 500:
            return "SATURATED"
        return "OK"

    def _est_ach(self, now, co2_end):
        if not self.open_co2 or co2_end is None or not self.last_row:
            return None
        t0, c0 = self.open_co2
        out = self.last_row.outdoor_co2_ppm
        dt = now - t0
        if dt < 20 or c0 - out <= 5 or co2_end - out <= 1 or co2_end >= c0:
            return None
        return round(math.log((c0 - out) / (co2_end - out)) / dt * 3600, 1)

    def _recommendation_messages(self, ts, d, row):
        action = d["action"]
        code = sad_reason(d)
        if action == "KEEP_OPEN":
            return []  # 진행 중인 환기의 연속: 새 추천 아님
        last = self.last_rec or {}
        if action == "OPEN":
            # 창문이 아직 안 열렸는데 같은 OPEN이 10초마다 반복되는 것은 같은 추천
            if last.get("action") == "OPEN" and last.get("code") == code and ts - last.get("at", 0) <= 60:
                return []
        elif action == "SCHEDULED":
            same = last.get("action") == "SCHEDULED" and abs(parse_iso(d["start_at"]) - last.get("start", 0)) <= 120
            if same:
                return []
        else:  # HOLD / CLOSE → need_vent=false, 사유가 바뀔 때만
            if last.get("action") in ("HOLD", "CLOSE") and last.get("code") == code:
                return []
        rec_id, m = self.msg.recommendation(ts, d, co2_ppm=row.co2_ppm, model_version=self.model_version)
        self.last_rec = {"rec_id": rec_id, "action": action if action in ("OPEN", "SCHEDULED") else "HOLD",
                         "code": code, "at": ts, "start": parse_iso(d["start_at"]) if d.get("start_at") else ts}
        out = [m]
        if self.collect:
            return out  # 수집 모드: 메일·디스코드 알림 안 보냄
        # ⑥ alert: 지금 열어야 할 때, 또는 CO2가 높은데 외부 미세먼지로 못 열 때
        if action == "OPEN" or (code == "PM_VERY_BAD_HOLD" and row.co2_ppm >= self.policy.threshold_ppm):
            out.append(self.msg.alert(ts, rec_id))
        if action == "OPEN":
            self.last_auto_rec_id = rec_id
        return out

    def _command(self, d, now):
        if self.collect:
            return self._collect_command(d, now)
        action = d["action"]
        reason = (d.get("reason_codes") or [""])[0]
        safety = reason in ("PROTECTION_CO2", "MAXIMUM_OPEN_TIME")
        if now < self.manual_until and not safety:
            return None  # 수동 유지 중에는 자동이 모터를 안 움직임
        if action == "OPEN" and not self.window["open"]:
            return {"action": "OPEN", "duration_sec": d.get("duration_sec"),
                    "trigger": "SAFETY" if safety else "AUTO", "rec_id": self.last_auto_rec_id}
        if action == "CLOSE" and self.window["open"]:
            return {"action": "CLOSE", "trigger": "SAFETY" if safety else "AUTO", "rec_id": self.last_auto_rec_id}
        return None


    def _collect_command(self, d, now):
        closed, opened = self.collect
        reason = (d.get("reason_codes") or [""])[0]
        if reason == "PROTECTION_CO2" and not self.window["open"]:
            return {"action": "OPEN", "duration_sec": 600, "trigger": "SAFETY"}
        want_open = (now - self.collect_start) % (closed + opened) >= closed
        if want_open and not self.window["open"] and now >= self.manual_until:
            return {"action": "OPEN", "duration_sec": opened, "trigger": "AUTO"}
        if not want_open and self.window["open"] and now >= self.manual_until and reason != "PROTECTION_CO2":
            return {"action": "CLOSE", "trigger": "AUTO"}
        return None

# ======================================================================
# 5. 학습 CSV 만들기 (S3 telemetry → CSV)
# ======================================================================
# S3에 쌓인 실제 telemetry(JSON) → 모델 학습용 CSV.
#
# 1) 받기:   aws s3 sync s3://vent-data-272734468248/raw/vent-01/ ./raw --exclude "*" --include "*/telemetry/*"
# 2) 변환:   python vent_ai.py export ./raw real.csv
# 3) 학습:   python ventilation_model.py train --csv real.csv --model model.npz --report report.json
#            (회차가 9개 이상이어야 함. 전부 실제 측정이면 training_source=MEASURED 가 되어
#             allow_synthetic 없이도 예측 기반 추천이 켜진다.)
#
# 규칙
# - quality 가 OK 인 행만 사용(SAD: OK 아닌 행은 학습 제외).
# - 학습 필드(window_open, window_changed_at, outdoor_observed_at)가 없는 옛 메시지는 건너뜀.
# - run_id 가 NONE 이면 10초 간격이 끊기는 곳마다, 그리고 2시간(720행)마다 회차를 나눔(auto-시작시각).
# - 같은 시각 중복(QoS1 재전송)은 하나만 남김.

def load_telemetry(root: Path):
    rows = {}
    for f in root.rglob("*.json"):
        if "telemetry" not in f.parts and "telemetry" not in f.name:
            continue
        try:
            m = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if m.get("quality", "OK") != "OK":
            continue
        try:
            raw = {
                "timestamp": m["ts"], "run_id": m.get("run_id") or "NONE",
                "co2_ppm": m["co2_ppm"], "temp_c": m["temp_c"], "humidity_pct": m["humidity_pct"],
                "indoor_pm25_ugm3": m["pm25_ugm3"], "occupancy_count": m.get("occupancy", 0),
                "outdoor_co2_ppm": m.get("outdoor_co2_ppm", 420.0), "outdoor_temp_c": m["outdoor_temp_c"],
                "outdoor_pm25_ugm3": m["outdoor_pm25_ugm3"],
                "window_open": m["window_open"], "window_changed_at": m["window_changed_at"],
                "outdoor_observed_at": m["outdoor_observed_at"],
                "source": "MEASURED",
                "outdoor_source": "SCENARIO" if m.get("outdoor_source") == "SCENARIO" else "MEASURED",
                "outdoor_precip_type": m.get("outdoor_precip_type", 0),
            }
            r = Reading.parse(raw)
        except (KeyError, ValueError, TypeError):
            continue
        rows[(r.run_id, r.timestamp)] = r
    return sorted(rows.values(), key=lambda r: r.timestamp)


def split_runs(rows, min_rows, chunk_rows=720):
    runs, cur = [], []
    for r in rows:
        if cur and (r.run_id != cur[-1].run_id or abs(r.timestamp - cur[-1].timestamp - SAMPLE_SECONDS) > .01):
            runs.append(cur)
            cur = []
        cur.append(r)
    if cur:
        runs.append(cur)
    # run_id=NONE 로 길게 이어진 구간은 chunk_rows(기본 720행=2시간)씩 잘라 독립 회차로 쓴다
    cut = []
    for seg in runs:
        if seg[0].run_id == "NONE" and chunk_rows and len(seg) > chunk_rows:
            cut += [seg[i:i + chunk_rows] for i in range(0, len(seg), chunk_rows)]
        else:
            cut.append(seg)
    runs = cut
    out = []
    for seg in runs:
        if len(seg) < min_rows:
            continue
        name = seg[0].run_id if seg[0].run_id != "NONE" else "auto"
        name = f"{name}-{iso(seg[0].timestamp)}"
        # 회차 첫 행보다 앞선 상태 변화 시각은 그대로 둬도 됨(<= timestamp)
        seg = [Reading(**{**r.to_dict(), "run_id": name}) for r in seg]
        try:
            validate_series(seg, regular=True)
        except ValueError as e:
            print(f"  건너뜀 {name}: {e}", file=sys.stderr)
            continue
        out.append(seg)
    return out


def export_main(a):
    rows = load_telemetry(Path(a.raw_dir))
    runs = split_runs(rows, a.min_rows, a.chunk_rows)
    flat = [r for seg in runs for r in seg]
    if not flat:
        print("쓸 수 있는 행이 없습니다(필드·quality 확인).")
        return 1
    save_csv(a.output_csv, flat)
    opens = sum(1 for seg in runs if any(r.window_open for r in seg))
    print(f"{len(flat)}행, 회차 {len(runs)}개(열림 포함 {opens}개) → {a.output_csv}")
    if len(runs) < 9:
        print("주의: 학습에는 회차 9개 이상 필요")
    return 0

# ======================================================================
# 6. 파이 실행 (MQTT 접속 · cmd 구독 · LED)
# ======================================================================
# 라즈베리파이 연결 예시 (윤호 collector.py / tools/cloud_test.py 와 같은 접속 방식).
#
# 실행:  python vent_ai.py run            # 실제 MQTT 접속 (인증서 ~/airtiming/certs, .env 에 API 키)
#        python vent_ai.py run --dry-run  # MQTT 없이 콘솔에만 출력
#
# collector.py 에 붙일 때 바꿀 곳은 두 군데뿐이다.
#   1) env_worker 의 `window.update(row["co2"])`(1500/1000 단순 규칙) 대신 `agent.step(...)` 결과의 command 로 LED를 켜고 끈다.
#   2) step 이 돌려준 messages 를 MQTT(가능하면 outbox 경유)로 발행한다.
# read_sensors() 와 Led 는 이 파일에서 가짜로 만든 것이니 collector.py 의 실제 센서 코드로 바꾸면 된다.

ENDPOINT = "a3kpxm984jauzv-ats.iot.ap-southeast-2.amazonaws.com"
DEVICE = "vent-01"
CERT_DIR = Path.home() / "airtiming" / "certs"
STATE_FILE = Path.home() / "airtiming" / "agent_state.json"


class Led:  # 실제: collector.py 의 Window(LED_PIN) 사용
    def __init__(self):
        self.on = False

    def set(self, on: bool):
        self.on = on
        print("   LED", "켜짐(열림)" if on else "꺼짐(닫힘)")


def read_sensors(state):  # 실제: SCD41 / PMS5003 / ToF 값
    state["co2"] += -25 if state["open"] else random.uniform(2, 6)
    return {"co2_ppm": round(state["co2"], 1), "pm25_ugm3": 12.0, "temp_c": 22.5, "humidity_pct": 45.0,
            "occupancy": 3}


def mqtt_connect(dry_run):
    if dry_run:
        return None
    import paho.mqtt.client as mqtt
    ca = next(CERT_DIR.glob("AmazonRootCA1*.pem"))
    cert = next(CERT_DIR.glob("*certificate.pem.crt"))
    key = next(CERT_DIR.glob("*private.pem.key"))
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(ca))
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=DEVICE, protocol=mqtt.MQTTv311)
    c.tls_set_context(ctx)
    c.connect(ENDPOINT, 8883, keepalive=60)
    c.loop_start()
    return c


def run_main(args):
    load_env()

    outdoor = OutdoorClient()  # 키는 .env 의 AIRKOREA_KEY / KMA_KEY
    agent = VentAgent(DEVICE, outdoor=outdoor, seq=SeqStore(), allow_synthetic=args.allow_synthetic,
                      collect=(1800, 600) if args.collect else None)
    agent.load_state(STATE_FILE)
    led, sim = Led(), {"co2": 850.0, "open": False}
    client = mqtt_connect(args.dry_run)
    lock = threading.Lock()

    def publish(msgs):
        for topic, payload in msgs:
            body = json.dumps(payload, ensure_ascii=False)
            if client:
                client.publish(topic, body, qos=1)  # 실제로는 SQLite outbox 에 먼저 넣고 PUBACK 후 삭제
            print(topic, body[:160])

    def move(cmd, now):
        """모터(LED) 동작 후 actuator 메시지 발행."""
        is_open = cmd["action"] == "OPEN"
        led.set(is_open)
        sim["open"] = is_open
        publish([agent.on_actuator("OPEN" if is_open else "CLOSED", cmd.get("trigger", "AUTO"), now=time.time(),
                                   cmd_id=cmd.get("cmd_id"), result="OK" if cmd.get("cmd_id") else None)])

    def on_cmd(_c, _u, msg):  # ⑧ 대시보드 수동 버튼
        try:
            cmd = json.loads(msg.payload)
        except ValueError:
            return
        with lock:
            res = agent.handle_cmd(cmd, time.time())
            publish(res["messages"])
            if res["execute"]:
                move({**res["execute"], "trigger": "MANUAL", "cmd_id": cmd["cmd_id"]}, time.time())

    if client:
        client.subscribe(f"vent/{DEVICE}/cmd", qos=1)
        client.message_callback_add(f"vent/{DEVICE}/cmd", on_cmd)

    last_hb, last_sensor = 0.0, 0.0
    try:
        while True:
            now = time.time()
            with lock:
                outdoor.refresh()                      # 10분마다만 실제 호출(내부에서 간격 확인)
                if now - last_hb >= 300:               # ② heartbeat 5분
                    publish([agent.heartbeat(now)])
                    last_hb = now
                if now - last_sensor >= 10:            # ① 10초마다 센서 → AI
                    last_sensor = now
                    out = agent.step(read_sensors(sim), now)
                    if out:
                        publish(out["messages"])
                        d = out["decision"]
                        print(f"   판단: {d['action']} {d['reason_codes']} 경고={d.get('warnings')}")
                        if out["command"]:
                            move(out["command"], now)
                        agent.save_state(STATE_FILE)
                close = agent.check(now)              # 최대 600초·예산 종료·수동 시간 종료
                if close:
                    move(close, now)
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        if sim["open"]:
            move({"action": "CLOSE", "trigger": "SAFETY"}, time.time())  # 종료 시 항상 닫기(SAD)
        if client:
            client.loop_stop()
            client.disconnect()

# ======================================================================
# 7. 시험 (네트워크 없이)
# ======================================================================
ORIGINAL_SHA256 = "29dde9e2560901450af1deb60dcffd15343173608fa9782622954224a8539f8f"   # 팀원 원본
MODEL_SHA256 = "52eb361dec0f7b2c89fabfe5bcba8c8146975e12523eeef6ea49699fff764cfc"   # 2026-11-30 수정본 (Policy 3개 추가, 기본값은 원래 동작)

COMMON = {"schema_version", "ts", "msg_id", "seq", "run_id"}
REQUIRED = {
    "telemetry": {"co2_ppm", "pm25_ugm3", "temp_c", "humidity_pct", "occupancy", "outdoor_pm25_ugm3",
                  "outdoor_temp_c", "outdoor_source", "quality"},
    "heartbeat": {"uptime_s", "outbox_size", "model_version", "time_synced"},
    "occupancy": {"count", "source"},
    "prediction": {"status", "model_version"},
    "recommendation": {"rec_id", "need_vent", "reason_code"},
    "alert": {"rec_id"},
    "actuator": {"state", "trigger"},
}
passed = []


def check(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"[실패] {name} {detail}")
    passed.append(name)
    print("  ok ·", name)


def validate(topic, payload):
    kind = topic.split("/")[-1]
    need = REQUIRED[kind]
    if kind == "telemetry" and "outdoor_observed_at" not in payload:
        need = need - {"outdoor_pm25_ugm3", "outdoor_temp_c"}  # 외부값 아직 없음
    missing = (COMMON | need) - payload.keys()
    assert not missing, f"{kind} 필드 없음: {missing}"
    assert all(v is not None for v in payload.values()), f"{kind} 에 null 있음"
    assert payload["msg_id"] == f"vent-01-{payload['seq']}"
    assert payload["ts"].endswith("Z") and len(payload["ts"]) == 24
    json.dumps(payload)
    if kind == "recommendation" and payload["need_vent"] and "duration_sec" in payload:
        assert 10 <= payload["duration_sec"] <= 600
    if kind == "prediction" and payload["status"] == "READY":
        assert [h["min"] for h in payload["horizons"]] == [5, 10, 15]
        assert {"base_ts", "curves", "inference_ms"} <= payload.keys()


def make_agent(pm=12.0, temp=8.2, reh=44, pty=0, outdoor=True, now=None):
    o = None
    if outdoor:
        o = OutdoorClient("k", "k", fetch=_fake_fetch_factory(pm=pm, temp=temp, reh=reh, pty=pty))
        o.refresh(force=True)
    return VentAgent(outdoor=o, allow_synthetic=True, now=now)


def _run(agent, sensor_fn, steps, t0, act=True, log=None):
    """sensor_fn(i, agent) -> sensor dict. 모터 명령은 1초 뒤 실행된 것으로 처리."""
    outs = []
    for i in range(steps):
        t = t0 + i * 10
        out = agent.step(sensor_fn(i, agent), now=t)
        if out is None:
            continue
        msgs = list(out["messages"])
        if act and out["command"]:
            c = out["command"]
            msgs.append(agent.on_actuator("OPEN" if c["action"] == "OPEN" else "CLOSED", c["trigger"], now=t + 1))
        for topic, p in msgs:
            validate(topic, p)
            if log is not None:
                log.append((topic, p))
        outs.append(out)
    return outs


def selftest_main():
    t0 = (int(time.time()) // 10) * 10
    print("1) 기존 모델 파일 그대로인지")
    digest = hashlib.sha256((Path(__file__).resolve().with_name("ventilation_model.py")).read_bytes()).hexdigest()
    check("ventilation_model.py 2026-11-30 수정본과 동일", digest == MODEL_SHA256)
    p = Policy()
    check("추가한 판단 설정의 기본값 = 원래 동작(15분 뒤·분 단위 2번·측정값 = 기준)",
          (p.decision_horizon_sec, p.confirm_sec, p.measured_open_ppm) == (900, 0, 0))
    check("기존 숫자 유지(1000/800/4500/600/PM35·75/ACH20)",
          (p.threshold_ppm, p.target_ppm, p.protection_on_ppm, p.max_open_sec, p.pm_split_ugm3, p.pm_close_ugm3,
           p.fallback_ach) == (1000, 800, 4500, 600, 35, 75, 20))

    print("2) 외부 API 응답 해석")
    check("에어코리아 24:00 = 다음날 00:00", parse_airkorea_time("2026-11-24 24:00") ==
          parse_airkorea_time("2026-11-25 00:00"))
    ak = {"response": {"header": {"resultCode": "00"}, "body": {"items": [
        {"dataTime": "2026-11-24 23:00", "pm25Value": "-", "pm25Flag": "통신장애"},
        {"dataTime": "2026-11-24 22:00", "pm25Value": "18", "pm25Flag": None}]}}}
    check("'-'(통신장애) 건너뛰고 직전 정상값", parse_airkorea(ak)["outdoor_pm25_ugm3"] == 18.0)
    ncst = {"response": {"header": {"resultCode": "00"}, "body": {"items": {"item": [
        {"baseDate": "20261124", "baseTime": "2300", "category": "T1H", "obsrValue": "8.2"},
        {"baseDate": "20261124", "baseTime": "2300", "category": "REH", "obsrValue": "44"},
        {"baseDate": "20261124", "baseTime": "2300", "category": "PTY", "obsrValue": "0"}]}}}}
    w = parse_kma_ncst(ncst)
    check("기상청 실황 T1H·REH·PTY", (w["outdoor_temp_c"], w["outdoor_humidity_pct"], w["outdoor_precip_type"]) == (8.2, 44, 0))
    fc = {"response": {"header": {"resultCode": "00"}, "body": {"items": {"item": [
        {"category": "PTY", "fcstDate": "20261125", "fcstTime": "0100", "fcstValue": "0"},
        {"category": "PTY", "fcstDate": "20261125", "fcstTime": "0200", "fcstValue": "1"}]}}}}
    check("기상청 예보에서 첫 비 시각", iso_ms(parse_kma_fcst(fc, 0)) == "2026-11-24T17:00:00.000Z")
    o = OutdoorClient("k", "k", fetch=_fake_fetch_factory())
    o.refresh(force=True)
    snap = o.snapshot()
    check("동작구 통신장애 → 관악구로 대체", snap["station"] == "관악구", snap["station"])
    check("관측 시각이 2시간 이내(신선)", time.time() - snap["outdoor_observed_at"] <= 7200)
    check("키 없음 → 오류 메시지, 멈추지 않음",
          all("KEY" in e for e in OutdoorClient("", "", fetch=lambda u, p: {}).refresh(force=True)))

    print("3) SAD 메시지 + 기존 규칙 동작")
    log = []
    a = make_agent(now=t0)
    _run(a, lambda i, ag: {"co2_ppm": 1200 if not ag.window["open"] else 900, "pm25_ugm3": 10, "temp_c": 22,
                          "humidity_pct": 45, "occupancy": 3}, 3, t0, log=log)
    kinds = [tp.split("/")[-1] for tp, _ in log]
    check("CO2 1200 → recommendation → alert → actuator 순서",
          kinds.index("recommendation") < kinds.index("alert") < kinds.index("actuator"), kinds)
    rec = next(p for tp, p in log if tp.endswith("recommendation"))
    al = next(p for tp, p in log if tp.endswith("alert"))
    act = next(p for tp, p in log if tp.endswith("actuator"))
    check("alert·actuator rec_id = recommendation rec_id", rec["rec_id"] == al["rec_id"] == act["rec_id"])
    check("reason_code CO2_HIGH, need_vent true", (rec["reason_code"], rec["need_vent"]) == ("CO2_HIGH", True))
    check("seq 증가·msg_id 형식", [p["seq"] for _, p in log] == sorted(p["seq"] for _, p in log))
    check("actuator에 cmd_id 없음(null 아님)", "cmd_id" not in act)

    log = []
    a = make_agent(pm=90, now=t0)
    outs = _run(a, lambda i, ag: {"co2_ppm": 1200, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45,
                                 "occupancy": 3}, 2, t0, log=log)
    rec = next(p for tp, p in log if tp.endswith("recommendation"))
    check("실외 PM 90 → PM_VERY_BAD_HOLD + 알림", rec["reason_code"] == "PM_VERY_BAD_HOLD"
          and any(tp.endswith("alert") for tp, _ in log))
    a = make_agent(pm=50, now=t0)
    outs = _run(a, lambda i, ag: {"co2_ppm": 1200, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45,
                                 "occupancy": 3}, 1, t0)
    d = outs[0]["decision"]
    check("실외 PM 50 → 나눠서 환기 120초(PM_BAD_SPLIT)", d["action"] == "OPEN" and d["duration_sec"] <= 120)
    a = make_agent(pm=12, temp=-5, now=t0)
    d = _run(a, lambda i, ag: {"co2_ppm": 1200, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45,
                              "occupancy": 3}, 1, t0)[0]["decision"]
    check("실외 -5℃ → 환기 시간 절반(기존 0℃ 규칙)", d["action"] == "OPEN" and d["duration_sec"] <= 300)
    a = make_agent(pty=1, now=t0)
    d = _run(a, lambda i, ag: {"co2_ppm": 1200, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45,
                              "occupancy": 3}, 1, t0)[0]["decision"]
    check("비(PTY=1) → HOLD PRECIPITATION", d["reason_codes"][0] == "PRECIPITATION")
    a = make_agent(outdoor=False, now=t0)
    d = _run(a, lambda i, ag: {"co2_ppm": 1200, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45,
                              "occupancy": 3}, 1, t0)[0]["decision"]
    check("외부 API 없음 → HOLD OUTDOOR_DATA_STALE(보수적)", d["reason_codes"][0] == "OUTDOOR_DATA_STALE")
    a = make_agent(pm=90, now=t0)
    d = _run(a, lambda i, ag: {"co2_ppm": 4600, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45,
                              "occupancy": 3}, 1, t0)[0]["decision"]
    check("CO2 4600 → 보호 열기(PROTECT_OPEN), PM 매우나쁨이어도", d["reason_codes"][0] == "PROTECTION_CO2")

    print("4) 추가 규칙")
    a = make_agent(now=t0)
    pm_seq = iter([40, 40, 38, 33, 28, 24, 22, 20, 20, 20])
    outs = _run(a, lambda i, ag: {"co2_ppm": 600, "pm25_ugm3": next(pm_seq), "temp_c": 22, "humidity_pct": 45,
                                 "occupancy": 2}, 10, t0)
    acts = [(o["decision"]["action"], o["decision"]["reason_codes"][0]) for o in outs]
    check("실내 PM 40 + 실외 12 → OPEN PM_INDOOR_HIGH", acts[0] == ("OPEN", "PM_INDOOR_HIGH"), acts[:2])
    check("열린 동안 KEEP_OPEN 유지(기존 TARGET_REACHED 닫기 대신)", ("KEEP_OPEN", "PM_INDOOR_HIGH") in acts)
    check("실내 PM 25 미만 → CLOSE", ("CLOSE", "EXTRA_VENTILATION_DONE") in acts, acts)

    a = make_agent(pm=12, reh=44, now=t0)
    d = _run(a, lambda i, ag: {"co2_ppm": 600, "pm25_ugm3": 8, "temp_c": 22, "humidity_pct": 86,
                              "occupancy": 2}, 1, t0)[0]["decision"]
    check("습도 86% + 실외 44% → OPEN HUMIDITY_HIGH", (d["action"], d["reason_codes"][0]) == ("OPEN", "HUMIDITY_HIGH"))
    check("습도 80% 초과 경고", "HUMIDITY_HIGH" in d["warnings"])
    a = make_agent(pm=12, reh=90, now=t0)
    d = _run(a, lambda i, ag: {"co2_ppm": 600, "pm25_ugm3": 8, "temp_c": 22, "humidity_pct": 86,
                              "occupancy": 2}, 1, t0)[0]["decision"]
    check("실외가 더 습하면 열지 않음", d["action"] == "HOLD")

    a = make_agent(pm=12, temp=5, now=t0)
    d = _run(a, lambda i, ag: {"co2_ppm": 1200, "pm25_ugm3": 8, "temp_c": 17, "humidity_pct": 45,
                              "occupancy": 2}, 1, t0)[0]["decision"]
    check("실내 17℃·실외 5℃ → TEMP_STOP", d["reason_codes"][0] == "TEMP_STOP" and d["action"] == "HOLD")
    a = make_agent(pm=12, temp=5, now=t0)
    d = _run(a, lambda i, ag: {"co2_ppm": 2100, "pm25_ugm3": 8, "temp_c": 17, "humidity_pct": 45,
                              "occupancy": 2}, 1, t0)[0]["decision"]
    check("CO2 2000 이상이면 온도 중단 예외", d["action"] == "OPEN")

    r = Reading.parse({"timestamp": t0, "run_id": "NONE", "co2_ppm": 900, "temp_c": 22, "humidity_pct": 45,
                       "indoor_pm25_ugm3": 8, "occupancy_count": 0, "outdoor_co2_ppm": 420,
                       "outdoor_temp_c": 10, "outdoor_pm25_ugm3": 10, "window_open": False,
                       "window_changed_at": t0 - 3600, "outdoor_observed_at": t0 - 600})
    base = {"action": "SCHEDULED", "reason_codes": ["PREDICTED_THRESHOLD_CROSSING"], "start_at": iso_ms(t0 + 300),
            "duration_sec": None}
    d = ExtraRules().apply(r, base, {})
    check("인원 0명 + 예측 환기 → 취소(NO_OCCUPANTS)", (d["action"], d["reason_codes"][0]) == ("HOLD", "NO_OCCUPANTS"))
    d = ExtraRules().apply(r.__class__(**{**r.to_dict(), "co2_ppm": 1100.0}),
                           {"action": "OPEN", "reason_codes": ["VENTILATION_REQUIRED"], "duration_sec": 100}, {})
    check("인원 0명이어도 CO2 1000 이상이면 그대로 환기", d["action"] == "OPEN")
    d = ExtraRules().apply(r.__class__(**{**r.to_dict(), "occupancy_count": 12}),
                           {"action": "HOLD", "reason_codes": ["CO2_BELOW_THRESHOLD"]}, {})
    check("인원 10명 초과 경고", "OCCUPANCY_OVER_LIMIT" in d["warnings"])
    a = make_agent(now=t0)
    outs = _run(a, lambda i, ag: {"co2_ppm": 600 + i * 40, "pm25_ugm3": 8, "temp_c": 22, "humidity_pct": 45,
                                 "occupancy": 6}, 9, t0, act=False)
    check("빠른 상승 → 인원 대비 환기 부족 경고(N3)",
          "VENTILATION_INSUFFICIENT_FOR_OCCUPANCY" in outs[-1]["decision"]["warnings"])

    print("5) 수동 명령(cmd)")
    v = CmdValidator()
    now = time.time()
    ok = {"cmd_id": "c1", "action": "OPEN", "duration_sec": 60, "issued_ts": iso_ms(now)}
    check("정상 → OK", v.check(ok, now) == "OK")
    check("같은 cmd_id → DUPLICATE", v.check(ok, now) == "DUPLICATE")
    check("30초 지남 → EXPIRED", v.check({**ok, "cmd_id": "c2", "issued_ts": iso_ms(now - 31)}, now) == "EXPIRED")
    check("ERROR 상태에서 OPEN → BLOCKED", v.check({**ok, "cmd_id": "c3"}, now, "ERROR") == "BLOCKED")
    a = make_agent(now=t0)
    res = a.handle_cmd({"cmd_id": "m1", "action": "OPEN", "duration_sec": 60, "issued_ts": iso_ms(t0)}, now=t0)
    tp, p = a.on_actuator("OPEN", "MANUAL", now=t0 + 1, cmd_id="m1", result="OK")
    validate(tp, p)
    check("수동 OPEN → actuator MANUAL OK (rec_id 없음)", res["result"] == "OK" and p["result"] == "OK"
          and "rec_id" not in p)
    check("수동 시간 끝나면 닫기 신호", (a.check(now=t0 + 62) or {}).get("action") == "CLOSE")
    res = a.handle_cmd({"cmd_id": "m1", "action": "OPEN", "duration_sec": 60, "issued_ts": iso_ms(t0)}, now=t0 + 2)
    validate(*res["messages"][0])
    check("중복 명령도 바로 actuator 결과 보고", res["messages"][0][1]["result"] == "DUPLICATE")

    print("6) heartbeat·occupancy")
    a = make_agent(now=t0)
    validate(*a.heartbeat(now=t0 + 300))
    validate(*a.occupancy_event(3, "IN", now=t0))
    check("heartbeat·occupancy 형식", True)

    print("7) 2026-11-25 수정분")
    import dataclasses
    a = make_agent(now=t0)
    sensor = lambda i, ag: {"co2_ppm": 800 + i, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45, "occupancy": 2}
    _run(a, sensor, 5, t0)
    a.on_actuator("OPEN", "MANUAL", now=t0 + 43)
    a.on_actuator("CLOSED", "MANUAL", now=t0 + 46)          # 10초 안에 열었다 닫기
    outs = _run(a, lambda i, ag: sensor(i + 5, ag), 4, t0 + 50)
    reasons = [o["decision"]["reason_codes"][0] for o in outs]
    check("10초 안에 열었다 닫아도 AI가 멈추지 않음", "INVALID_SENSOR_INPUT" not in reasons, str(reasons))

    a = make_agent(now=t0)
    _run(a, lambda i, ag: {"co2_ppm": 1200, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45, "occupancy": 2}, 2, t0,
         act=False)   # 기준 1000이면 1200에서 열자고 함(창문은 그대로 둠)
    a.set_policy(dataclasses.replace(Policy(), threshold_ppm=1500, target_ppm=1000, pre_vent_min_ppm=1000))
    outs = _run(a, lambda i, ag: {"co2_ppm": 1200, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45, "occupancy": 2},
                2, t0 + 20, act=False)
    check("set_policy: 기준 1500이면 CO2 1200에서 열지 않음", outs[-1]["decision"]["action"] == "HOLD",
          str(outs[-1]["decision"]["reason_codes"]))
    check("set_policy: 예측·판단·추가 규칙이 같은 기준",
          a.ai.controller.policy.threshold_ppm == a.ai.predictor.threshold_ppm == a.rules.p.threshold_ppm == 1500)
    try:
        a.set_policy(dataclasses.replace(Policy(), threshold_ppm=3500))
        bad = False
    except ValueError:
        bad = True
    check("잘못된 기준(3500)은 Policy 만들 때 거부", bad)

    a = make_agent(now=t0)
    a.set_scenario({"pm25": 20, "temp": 5})
    out = a.step({"co2_ppm": 800, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45, "occupancy": 2}, now=t0 + 1.5)
    tele = out["messages"][0][1]
    check("시나리오 모드 telemetry 관측 시각 <= ts", parse_iso(tele["outdoor_observed_at"]) <= parse_iso(tele["ts"]))

    log = []
    a = make_agent(now=t0)
    _run(a, lambda i, ag: {"co2_ppm": 700 + 4 * i, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45, "occupancy": 2},
         40, t0, log=log)
    preds = [p for t, p in log if t.endswith("/prediction")]
    check("prediction: 준비 전에도 status 와 함께 보냄", preds and preds[0]["status"] != "READY", preds[0].get("status"))
    ready = [p for p in preds if p["status"] == "READY"]
    check("prediction: READY 면 예측 전체(curves 닫힘·열림, base_ts, inference_ms) + horizons",
          ready and {"closed", "open"} <= ready[-1]["curves"].keys() and len(ready[-1]["horizons"]) == 3)
    check("prediction: 앞부분 5개(schema_version, ts, msg_id, seq, run_id) 포함",
          all(ENVELOPE_KEYS <= p.keys() for p in preds) and len({p["seq"] for p in preds}) == len(preds))

    print("8) 예측 전용 열기 (5분 뒤 예측·1분 연속·측정 2000)")
    def flat(v, pm=10):
        return lambda i, ag: {"co2_ppm": v, "pm25_ugm3": pm, "temp_c": 22, "humidity_pct": 45, "occupancy": 2}
    a = make_agent(now=t0)
    a.set_prediction_only(True)
    check("예측 전용 숫자 적용(300초·60초·2000)", (a.policy.decision_horizon_sec, a.policy.confirm_sec,
          a.policy.measured_open_ppm) == (300, 60, 2000) and a.ai.controller.policy is a.policy)
    outs = _run(a, flat(1600), 3, t0)
    check("예측 전용: 측정 CO2가 기준(1000) 이상·2000 미만이면 예측 전엔 열지 않음",
          all(o["decision"]["action"] == "HOLD" and o["command"] is None for o in outs)
          and outs[-1]["decision"]["reason_codes"][0] == "PREDICTION_UNAVAILABLE")
    a = make_agent(now=t0)
    a.set_prediction_only(True)
    outs = _run(a, flat(2100), 2, t0)
    check("예측 전용: 측정 CO2 2000 이상이면 예측 없이도 엶", outs[0]["command"] and outs[0]["command"]["action"] == "OPEN",
          str(outs[0]["decision"]["reason_codes"]))
    a = make_agent(now=t0)
    a.set_prediction_only(True)
    first = None
    for i in range(80):
        co2 = 700 + 4 * i
        out = a.step({"co2_ppm": co2, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45, "occupancy": 2}, now=t0 + 10 * i)
        d = out["decision"]
        if d["action"] in ("SCHEDULED", "OPEN"):
            first = (i, co2, d)
            break
    check("예측 전용: 5분 뒤 예측이 1분(6번) 연속 기준 이상일 때 처음 예약·열기",
          first is not None and first[2].get("confirmation_count", 0) >= 6 and first[1] < a.policy.threshold_ppm,
          str(first and (first[1], first[2]["action"], first[2].get("confirmation_count"))))
    a = make_agent(now=t0)
    a.set_prediction_only(True)
    outs = _run(a, lambda i, ag: {"co2_ppm": 700 + 25 * i, "pm25_ugm3": 10, "temp_c": 22, "humidity_pct": 45,
                                  "occupancy": 2}, 33, t0, act=False)
    check("예측 전용: 1분에 150ppm씩 오르면 학습 범위 밖 -> PREDICTION_OUT_OF_RANGE",
          outs[-1]["decision"]["reason_codes"][0] == "PREDICTION_OUT_OF_RANGE", str(outs[-1]["decision"]["reason_codes"]))
    a = make_agent(now=t0)
    a.set_prediction_only(True)
    a.set_policy(dataclasses.replace(Policy(), threshold_ppm=1500, target_ppm=800, pre_vent_min_ppm=800))
    check("예측 전용: 대시보드 기준을 바꿔도 5분·1분·2000 유지",
          (a.policy.threshold_ppm, a.policy.decision_horizon_sec, a.policy.measured_open_ppm) == (1500, 300, 2000))
    a = make_agent(now=t0)
    a.set_prediction_only(True)
    outs = _run(a, flat(600, pm=60), 3, t0)
    check("예측 전용: 실내 미세먼지 규칙으로는 열지 않음", all(o["command"] is None for o in outs),
          str([o["decision"]["reason_codes"] for o in outs]))
    a = make_agent(now=t0)
    a.set_prediction_only(True)
    outs = _run(a, flat(4600), 1, t0)
    check("예측 전용: 4500ppm 보호 열기는 그대로", outs[0]["decision"]["reason_codes"][0] == "PROTECTION_CO2"
          and outs[0]["command"] and outs[0]["command"]["action"] == "OPEN")
    a.set_prediction_only(False)
    check("예측 전용 끄면 원래 숫자(900·0·0)로", (a.policy.decision_horizon_sec, a.policy.confirm_sec,
          a.policy.measured_open_ppm) == (900, 0, 0))

    print(f"\n전부 통과: {len(passed)}개")
    return 0

# ======================================================================
# 8. 명령줄
# ======================================================================
def _fake_fetch_factory(pm=12.0, temp=8.2, reh=44, pty=0, station_down=("동작구",)):
    """가짜 공공데이터 응답(실제 응답 구조 그대로). 동작구는 '통신장애'로 '-'를 돌려준다."""

    def fetch(url, params):
        now = datetime.now(KST)
        if url == AIRKOREA_URL:
            hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
            down = params["stationName"] in station_down
            return {"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL_CODE"}, "body": {"items": [
                {"dataTime": hour.strftime("%Y-%m-%d %H:%M"), "pm25Value": "-" if down else str(pm),
                 "pm25Flag": "통신장애" if down else None, "stationName": params["stationName"]}]}}}
        d, t = params["base_date"], params["base_time"]
        if url == KMA_NCST_URL:
            items = [{"baseDate": d, "baseTime": t, "category": c, "nx": 59, "ny": 125, "obsrValue": str(v)}
                     for c, v in (("T1H", temp), ("REH", reh), ("PTY", pty), ("RN1", 0), ("WSD", 1.2))]
        else:
            items = [{"baseDate": d, "baseTime": t, "category": "PTY", "fcstDate": d,
                      "fcstTime": f"{(int(t[:2]) + k) % 24:02d}00", "fcstValue": "0", "nx": 59, "ny": 125}
                     for k in range(1, 7)]
        return {"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
                             "body": {"items": {"item": items}}}}
    return fetch


def _demo(args):
    outdoor = OutdoorClient("dummy", "dummy", fetch=_fake_fetch_factory(pm=args.pm, temp=args.temp))
    outdoor.refresh(force=True)
    agent = VentAgent(model_path=args.model, outdoor=outdoor, allow_synthetic=True)
    now = time.time()
    co2, occ = args.co2, args.occupancy
    for i in range(args.minutes * 6):
        t = now + i * SAMPLE_SECONDS
        out = agent.step({"co2_ppm": round(co2, 1), "pm25_ugm3": args.indoor_pm, "temp_c": 22.5,
                          "humidity_pct": 48, "occupancy": occ}, now=t)
        if not out:
            continue
        for topic, payload in out["messages"]:
            if not topic.endswith("telemetry") or args.verbose:
                print(topic, json.dumps(payload, ensure_ascii=False))
        cmd = out["command"]
        if cmd:
            print("  → 모터:", cmd)
            topic, payload = agent.on_actuator("OPEN" if cmd["action"] == "OPEN" else "CLOSED", cmd["trigger"], now=t + 1)
            print(topic, json.dumps(payload, ensure_ascii=False))
        # 아주 단순한 방 모형: 닫히면 인원만큼 증가, 열리면 감소
        co2 = co2 - (co2 - 420) * 0.06 if agent.window["open"] else co2 + 2.2 * occ
    print("\n모델:", agent.model_version, "/ 학습 출처:", agent.ai.metadata["training_source"])


def _outdoor(args):
    c = OutdoorClient(nx=args.nx, ny=args.ny)
    if not c.airkorea_key:
        print("키가 없습니다. ai/.env 에 AIRKOREA_KEY=... KMA_KEY=... 를 넣으세요.")
        return 1
    errs = c.refresh(force=True)
    snap = c.snapshot()
    for k in ("outdoor_observed_at", "precip_forecast_at"):
        if snap.get(k):
            snap[k + "_iso"] = iso_ms(snap[k])
    print(json.dumps(snap, ensure_ascii=False, indent=2))
    for e in errs:
        print("경고:", e)
    return 0


def _main(argv=None):
    ap = argparse.ArgumentParser(description="열어조 환기 AI (기존 모델 + 외부 API + 추가 규칙 + SAD 메시지)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo")
    d.add_argument("--model")
    d.add_argument("--minutes", type=int, default=20)
    d.add_argument("--co2", type=float, default=850)
    d.add_argument("--occupancy", type=int, default=4)
    d.add_argument("--pm", type=float, default=12, help="실외 PM2.5")
    d.add_argument("--temp", type=float, default=8.2, help="실외 기온")
    d.add_argument("--indoor-pm", type=float, default=10)
    d.add_argument("-v", "--verbose", action="store_true")
    o = sub.add_parser("outdoor")
    o.add_argument("--nx", type=int, default=59)
    o.add_argument("--ny", type=int, default=125)
    sub.add_parser("selftest")
    r = sub.add_parser("run", help="파이에서 실제 실행(MQTT 접속, 센서→AI→메시지)")
    r.add_argument("--dry-run", action="store_true", help="MQTT 없이 콘솔에만 출력")
    r.add_argument("--collect", action="store_true", help="학습 데이터 수집 모드(30분 닫힘 + 10분 열림 반복)")
    r.add_argument("--allow-synthetic", action="store_true",
                   help="합성 데이터 모델로도 예측 기반 추천 사용(실험용). 실제 학습 모델이면 필요 없음")
    e = sub.add_parser("export", help="S3 telemetry JSON 폴더 → 학습 CSV")
    e.add_argument("raw_dir")
    e.add_argument("output_csv")
    e.add_argument("--min-rows", type=int, default=150, help="회차 최소 길이(기본 150행=25분)")
    e.add_argument("--chunk-rows", type=int, default=720, help="run_id=NONE 긴 구간을 자르는 길이(기본 2시간)")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        return run_main(a)
    if a.cmd == "export":
        return export_main(a)
    if a.cmd == "demo":
        return _demo(a)
    if a.cmd == "outdoor":
        return _outdoor(a)
    return selftest_main()


if __name__ == "__main__":
    sys.exit(_main() or 0)
