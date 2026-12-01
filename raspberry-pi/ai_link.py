#!/usr/bin/env python3
"""
AirTiming AI·서버 연결부 — collector.py 가 불러서 쓴다.

하는 일
  1) 10초마다 센서값을 팀 AI(ai/vent_ai.py 의 VentAgent)에 넣고, 판단대로 LED(창문)를 켜고 끈다.
  2) AI가 만든 서버 메시지(SAD 4.2)를 outbox(readings.db 안의 테이블)에 먼저 저장한다.
     인터넷이 되면 AWS IoT Core로 보내고, 서버가 받았다고 답한(PUBACK) 것만 지운다.
     → 인터넷이 끊겨도 쌓였다가 다시 연결되면 순서대로 보낸다.
  3) 대시보드 수동 버튼(vent/vent-01/cmd)과 설정(Device Shadow)을 받는다.
     설정: 기준 CO2·목표 CO2·예외 CO2·환기량·자동 환기 켜기/끄기·시나리오·인원 보정·run_id
  4) 1초마다 안전 규칙(최대 600초 열림, 수동 시간 끝 등) 확인, 5분마다 heartbeat,
     실외 공기 정보(에어코리아·기상청)는 별도 스레드에서 10분마다 갱신.

팀 AI 파일은 고치지 않고 그대로 쓴다. 파이에서는 ~/airtiming/ai/ 폴더에 둔다.
  vent_ai.py, ventilation_model.py, model.npz, .env(에어코리아·기상청 키)
"""

import dataclasses
import glob
import json
import logging
import os
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("collector")

# ============================================================ 설정
HOME_DIR = Path.home() / "airtiming"
AI_DIR = Path(os.environ.get("AIRTIMING_AI_DIR", Path(__file__).resolve().parent / "ai"))
CERT_DIR = HOME_DIR / "certs"
STATE_FILE = HOME_DIR / "agent_state.json"      # 재부팅 복구용 AI 상태
SETTINGS_FILE = HOME_DIR / "ai_settings.json"   # 마지막으로 적용한 대시보드 설정

ENDPOINT = "a3kpxm984jauzv-ats.iot.ap-southeast-2.amazonaws.com"
CLOUD_DEVICE = "vent-01"                        # AWS IoT 사물 이름 = MQTT client_id

HEARTBEAT_SEC = 300          # SAD: 5분마다
STATE_SAVE_SEC = 60          # AI 상태 파일 저장 간격 (SD카드 쓰기 줄이기)
OUTDOOR_POLL_SEC = 30        # 실외 정보 갱신 확인 간격 (실제 API 호출은 vent_ai 가 10분마다만)
OUTBOX_KEEP_DAYS = 7         # SAD: 최근 7일만 보관
PUBLISH_BATCH = 20           # 한 번에 보내고 PUBACK을 기다리는 개수
PUBACK_TIMEOUT_SEC = 10
ALERT_REPEAT_SEC = 600       # 자동 환기를 꺼 둔 동안 같은 '열어 주세요' 알림은 10분에 한 번만

# 대시보드 설정 이름 -> 팀 모델 Policy 이름
POLICY_KEYS = {
    "co2_threshold_ppm": "threshold_ppm",
    "target_ppm": "target_ppm",
    "co2_override_ppm": "pm_exception_co2_ppm",
    "ach_per_h": "fallback_ach",
    "g_ppm_per_min": "fallback_source_ppm_sec",   # 분당 -> 초당으로 바꿔서 넣는다
}
SETTING_KEYS = tuple(POLICY_KEYS) + ("auto_actuate", "scenario", "occupancy_set", "run_id")


def _num(v):
    """1000.0 -> 1000 (대시보드에 '1000.0'으로 보이지 않게)"""
    v = float(v)
    return int(v) if v.is_integer() else round(v, 3)


def time_synced():
    try:
        r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                           capture_output=True, text=True, timeout=3)
        out = r.stdout.strip()
        return out == "yes" if r.returncode == 0 and out else True
    except Exception:
        return True   # 확인할 수 없으면 정상으로 본다


def find_cert(cert_dir, *patterns):
    for pat in patterns:
        files = sorted(glob.glob(str(cert_dir / pat)))
        if len(files) == 1:
            return files[0]
        if len(files) > 1:
            raise FileNotFoundError(f"{cert_dir} 에 '{pat}' 파일이 여러 개입니다")
    raise FileNotFoundError(f"{cert_dir} 에 {' 또는 '.join(patterns)} 파일이 없습니다")


# ============================================================ outbox (SQLite)
class Outbox:
    """보낼 메시지를 먼저 DB에 저장한다. PUBACK을 받은 것만 지운다."""

    def __init__(self, db_path, device_id):
        self.device_id = device_id
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS outbox (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                topic   TEXT NOT NULL,
                payload TEXT NOT NULL,
                created REAL NOT NULL
            );
        """)
        self.conn.commit()

    def put(self, msgs):
        rows = [(t, json.dumps(p, ensure_ascii=False, separators=(",", ":")), time.time())
                for t, p in msgs if t and p is not None]
        if not rows:
            return
        with self.lock:
            self.conn.executemany("INSERT INTO outbox (topic, payload, created) VALUES (?, ?, ?)", rows)
            self.conn.commit()

    def peek(self, n):
        with self.lock:
            return self.conn.execute("SELECT id, topic, payload FROM outbox ORDER BY id LIMIT ?", (n,)).fetchall()

    def delete(self, ids):
        if not ids:
            return
        with self.lock:
            self.conn.executemany("DELETE FROM outbox WHERE id = ?", [(i,) for i in ids])
            self.conn.commit()

    def size(self):
        with self.lock:
            return self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    def prune(self):
        with self.lock:
            n = self.conn.execute("DELETE FROM outbox WHERE created < ?",
                                  (time.time() - OUTBOX_KEEP_DAYS * 86400,)).rowcount
            self.conn.commit()
        if n:
            log.warning("outbox: %d일 넘은 메시지 %d건 삭제", OUTBOX_KEEP_DAYS, n)

    def window_event(self, ts, action, co2, trigger):
        """collector.py 의 window_events 테이블에도 기록 (열림/닫힘 이력)"""
        try:
            with self.lock:
                self.conn.execute(
                    "INSERT INTO window_events (device_id, ts, action, co2, trigger) VALUES (?, ?, ?, ?, ?)",
                    (self.device_id, ts, action, co2, trigger))
                self.conn.commit()
        except sqlite3.Error as e:
            log.error("window_events 저장 실패: %s", e)


# ============================================================ AWS IoT Core
class Cloud:
    """MQTT 접속·재접속, cmd/Shadow 구독, outbox 전송."""

    def __init__(self, link, endpoint, port, cert_dir):
        import paho.mqtt.client as mqtt
        self.mqtt = mqtt
        self.link = link
        self.connected = False
        self.shadow_ok = True          # 서버 정책이 Shadow를 막으면 False로 바꾸고 안 쓴다
        self._shadow_get_at = 0.0
        self._sub_mid = {}

        cert_dir = Path(cert_dir).expanduser()
        ca = find_cert(cert_dir, "AmazonRootCA1.pem")
        cert = find_cert(cert_dir, "*-certificate.pem.crt", "device.pem.crt")
        key = find_cert(cert_dir, "*-private.pem.key", "private.pem.key")
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
        ctx.load_cert_chain(certfile=cert, keyfile=key)
        if port == 443:
            ctx.set_alpn_protocols(["x-amzn-mqtt-ca"])

        dev = link.device
        self.t_cmd = f"vent/{dev}/cmd"
        sh = f"$aws/things/{dev}/shadow"
        self.t_get, self.t_update = f"{sh}/get", f"{sh}/update"
        self.t_get_ok, self.t_get_err, self.t_docs = f"{sh}/get/accepted", f"{sh}/get/rejected", f"{sh}/update/documents"

        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=dev, protocol=mqtt.MQTTv311)
        c.tls_set_context(ctx)
        c.reconnect_delay_set(min_delay=1, max_delay=60)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_subscribe = self._on_subscribe
        c.message_callback_add(self.t_cmd, self._on_cmd)
        c.message_callback_add(self.t_get_ok, self._on_shadow_get)
        c.message_callback_add(self.t_get_err, self._on_shadow_rejected)
        c.message_callback_add(self.t_docs, self._on_shadow_docs)
        self.client = c
        self.endpoint, self.port = endpoint, port

    def start(self, stop):
        # connect_async: 인터넷이 없어도 프로그램은 계속 돌고, 연결될 때까지 알아서 다시 시도한다
        self.client.connect_async(self.endpoint, self.port, keepalive=60)
        self.client.loop_start()
        threading.Thread(target=self._pump, args=(stop,), name="mqtt-pump", daemon=True).start()
        log.info("서버 연결 시도: %s:%d (%s)", self.endpoint, self.port, self.link.device)

    def stop(self):
        self.client.loop_stop()
        try:
            self.client.disconnect()
        except Exception:
            pass

    # ---------------------------------------------------- 연결
    def _on_connect(self, c, u, flags, rc, props):
        if rc.is_failure:
            log.error("서버 접속 거부: %s (인증서·사물 이름 확인)", rc)
            return
        self.connected = True
        log.info("서버 연결됨")
        _, mid = c.subscribe(self.t_cmd, qos=1)
        self._sub_mid[mid] = "cmd"
        if self.shadow_ok:
            _, mid = c.subscribe([(self.t_get_ok, 1), (self.t_get_err, 1), (self.t_docs, 1)])
            self._sub_mid[mid] = "shadow"

    def _on_disconnect(self, c, u, flags, rc, props):
        was = self.connected
        self.connected = False
        if self.shadow_ok and time.time() - self._shadow_get_at < 5:
            # Shadow 요청 직후 끊김 = 서버 정책에 Shadow 권한이 없음 -> 이번 실행 동안 Shadow 안 씀
            self.shadow_ok = False
            log.error("Shadow 요청 직후 연결이 끊겼습니다. 대시보드 설정 받기를 끕니다 "
                      "(대원에게 사물 정책에 $aws/things/%s/shadow/* 권한 추가 요청)", self.link.device)
        if was:
            log.warning("서버 연결 끊김 (%s) — 메시지는 outbox에 쌓였다가 다시 연결되면 전송", rc)

    def _on_subscribe(self, c, u, mid, rc_list, props):
        what = self._sub_mid.pop(mid, "?")
        failed = any(rc.is_failure for rc in rc_list)
        if what == "cmd" and failed:
            log.error("cmd 구독 거부 — 대시보드 수동 버튼을 받을 수 없습니다 (사물 정책 확인)")
        if what == "shadow":
            if failed:
                self.shadow_ok = False
                log.error("Shadow 구독 거부 — 대시보드 설정을 받을 수 없습니다 (사물 정책 확인)")
                return
            self._shadow_get_at = time.time()
            c.publish(self.t_get, "", qos=1)     # 현재 설정 요청 -> get/accepted 로 답이 온다

    # ---------------------------------------------------- 받기
    def _json(self, msg):
        try:
            return json.loads(msg.payload or b"{}")
        except ValueError:
            log.warning("JSON 아님: %s", msg.topic)
            return None

    def _on_cmd(self, c, u, msg):
        cmd = self._json(msg)
        if isinstance(cmd, dict):
            self.link.on_cmd(cmd)

    def _on_shadow_get(self, c, u, msg):
        doc = self._json(msg)
        if isinstance(doc, dict):
            self.link.on_shadow((doc.get("state") or {}).get("desired") or {}, doc.get("version"), from_get=True)

    def _on_shadow_rejected(self, c, u, msg):
        doc = self._json(msg) or {}
        if doc.get("code") == 404:   # 아직 Shadow 문서가 없음 = 설정 바꾼 적 없음 -> 기본값
            self.link.on_shadow({}, None, from_get=True)
        else:
            log.warning("Shadow 요청 거부: %s", doc)

    def _on_shadow_docs(self, c, u, msg):
        doc = self._json(msg)
        cur = (doc or {}).get("current") or {}
        if cur:
            self.link.on_shadow((cur.get("state") or {}).get("desired") or {}, cur.get("version"))

    def report(self, reported):
        """적용한 설정을 Shadow reported 로 알린다 (대시보드 '파이 보고값')."""
        if not (self.connected and self.shadow_ok):
            return
        body = json.dumps({"state": {"reported": reported}}, ensure_ascii=False)
        self.client.publish(self.t_update, body, qos=1)

    # ---------------------------------------------------- 보내기 (outbox -> 서버)
    def _send_batch(self):
        """outbox 앞쪽 최대 20건을 보내고 PUBACK 받은 것만 지운다. (보낸 수, 꺼낸 수)"""
        rows = self.link.outbox.peek(PUBLISH_BATCH)
        sent = []
        for oid, topic, payload in rows:
            info = self.client.publish(topic, payload, qos=1)
            if info.rc != self.mqtt.MQTT_ERR_SUCCESS:
                break
            sent.append((oid, info))
        done = []
        for oid, info in sent:
            try:
                info.wait_for_publish(timeout=PUBACK_TIMEOUT_SEC)
            except (RuntimeError, ValueError):
                break
            if not info.is_published():
                break
            done.append(oid)
        self.link.outbox.delete(done)
        return len(done), len(rows)

    def _pump(self, stop):
        last_prune = 0.0
        while not stop.is_set():
            if time.time() - last_prune > 3600:
                self.link.outbox.prune()
                last_prune = time.time()
            if not self.client.is_connected():
                stop.wait(1)
                continue
            done, total = self._send_batch()
            if total == 0:
                stop.wait(0.5)
            elif done < total:
                stop.wait(1)

    def flush(self, timeout):
        """종료 직전: 남은 메시지를 timeout 초 동안 보내 본다."""
        deadline = time.time() + timeout
        while time.time() < deadline and self.client.is_connected():
            done, total = self._send_batch()
            if total == 0 or done < total:
                break


# ============================================================ AI 연결
class AiLink:
    def __init__(self, window, db_path, local_device, get_tof_count, stop, *,
                 allow_synthetic=False, prediction_only=True, cloud=True, endpoint=ENDPOINT, port=8883,
                 cert_dir=CERT_DIR):
        sys.path.insert(0, str(AI_DIR))
        try:
            import vent_ai
        except ImportError as e:
            raise ImportError(f"{AI_DIR} 에서 팀 AI(vent_ai.py, ventilation_model.py)를 불러오지 못했습니다: {e}")
        if getattr(vent_ai, "AGENT_API_VERSION", 1) < 5:
            raise ImportError(f"{AI_DIR}/vent_ai.py 가 옛 버전입니다 (AGENT_API_VERSION 5 필요: 5분 예측·1분 확인·2000). "
                              "2026-11-30 수정본으로 바꿔 주세요")
        from ventilation_model import Policy
        if not hasattr(Policy(), "measured_open_ppm"):
            raise ImportError(f"{AI_DIR}/ventilation_model.py 가 옛 버전입니다 (판단 설정 3개 없음). "
                              "2026-11-30 수정본으로 바꿔 주세요")

        self.Policy = Policy
        self.window = window
        self.device = CLOUD_DEVICE
        self.get_tof_count = get_tof_count
        self.stop = stop
        self.lock = threading.RLock()
        self.outbox = Outbox(db_path, local_device)

        # 마지막으로 적용했던 대시보드 설정부터 복원 (재부팅해도 같은 기준으로 동작)
        saved = self._load_settings()
        policy = self._make_policy(saved)
        if policy is None:        # 저장 파일이 깨졌으면 모델 기본값
            policy = Policy()
            saved = {k: v for k, v in saved.items() if k not in POLICY_KEYS}
        self.applied = {}         # 실제로 적용 중인 설정
        self.requested = None     # 대시보드가 마지막으로 요청한 설정
        self._shadow_version = -1
        self.auto_actuate = True
        self.scenario = None
        self.occupancy_set = None

        self.outdoor = vent_ai.OutdoorClient()   # 키는 ai/.env 의 AIRKOREA_KEY / KMA_KEY
        if not self.outdoor.airkorea_key:
            log.warning("에어코리아·기상청 키가 없습니다 (%s/.env). 실외 정보가 없으면 AI는 창문을 새로 열지 않습니다.", AI_DIR)
        if prediction_only and not allow_synthetic:
            allow_synthetic = True   # 예측으로만 열려면 예측을 써야 한다 (합성 모델이어도)
        self.prediction_only = prediction_only
        self.agent = vent_ai.VentAgent(self.device, model_path=AI_DIR / "model.npz", outdoor=self.outdoor,
                                       seq=vent_ai.SeqStore(), allow_synthetic=allow_synthetic, policy=policy,
                                       prediction_only=prediction_only)
        restored = self.agent.load_state(STATE_FILE)
        self._apply(saved)
        meta = self.agent.ai.metadata
        log.info("AI 준비: 모델 %s (%s)%s, 기준 %s/%s ppm, 상태 복구 %s",
                 meta["model_version"], meta["training_source"],
                 " — 합성 모델 예측 사용(--allow-synthetic)" if allow_synthetic else "",
                 _num(policy.threshold_ppm), _num(policy.target_ppm), "됨" if restored else "없음(새로 시작)")
        if prediction_only:
            pp = self.agent.policy
            log.info("판단 방식: %d분 뒤 예측 CO2가 기준 이상인 게 %d초 연속이면 엶(넘기 %d초 전). "
                     "측정 CO2 %s ppm 이상이면 예측 없이 바로 엶. 4500ppm 보호·닫기 규칙·수동 버튼은 그대로. "
                     "시작 후 약 5분은 예측 준비 중.",
                     pp.decision_horizon_sec // 60, pp.confirm_sec, pp.lead_sec, _num(pp.measured_open_ppm))
        elif meta["training_source"] != "MEASURED" and not allow_synthetic:
            log.info("합성 데이터 모델이라 '예측해서 미리 열기'는 꺼져 있고, 현재 CO2 기준으로만 판단합니다.")

        # 서비스 시작 시 창문은 닫힘(SAD). 저장된 상태가 '열림'이면 닫혔다고 알린다.
        if self.agent.window["open"]:
            self.outbox.put([self.agent.on_actuator("CLOSED", "SAFETY")])

        self.cloud = None
        if cloud:
            try:
                self.cloud = Cloud(self, endpoint, port, cert_dir)
            except (FileNotFoundError, ssl.SSLError, ImportError) as e:
                log.error("서버 연결 없이 진행 (메시지는 outbox에 쌓아 둠): %s", e)

        self._last_hb = 0.0
        self._last_save = time.time()
        self._last_alert_at = 0.0
        self._auto_off_noted = False
        self._last_summary = None
        self._last_outdoor_err = None

    # ---------------------------------------------------- 시작/종료
    def start(self):
        threading.Thread(target=self._tick_loop, name="ai-tick", daemon=True).start()
        threading.Thread(target=self._outdoor_loop, name="outdoor", daemon=True).start()
        if self.cloud:
            self.cloud.start(self.stop)

    def shutdown(self):
        """종료할 때: 창문 닫기(SAD) + 상태 저장 + 남은 메시지 잠깐 전송 시도"""
        with self.lock:
            if self.agent.window["open"]:
                self._actuate({"action": "CLOSE", "trigger": "SAFETY"})
            self._save_state()
        if self.cloud:
            self.cloud.flush(timeout=3)
            self.cloud.stop()
        left = self.outbox.size()
        if left:
            log.info("못 보낸 메시지 %d건은 outbox에 남겨 두고 다음 실행 때 보냅니다", left)

    # ---------------------------------------------------- 10초마다 (collector.env_worker)
    def effective_occupancy(self):
        if self.occupancy_set is not None:
            return int(self.occupancy_set)
        if self.scenario and self.scenario.get("occupancy") is not None:
            return int(self.scenario["occupancy"])
        return self.get_tof_count()

    def on_env(self, row, now):
        """collector 의 측정값 1행을 AI에 넣는다. 로그에 붙일 짧은 요약을 돌려준다."""
        sensor = {"co2_ppm": row.get("co2"), "pm25_ugm3": row.get("pm25"), "temp_c": row.get("temp"),
                  "humidity_pct": row.get("rh"), "occupancy": self.effective_occupancy()}
        with self.lock:
            try:
                out = self.agent.step(sensor, now)
            except Exception as e:     # AI 오류가 나도 수집은 계속
                log.exception("AI 처리 오류: %s", e)
                return "AI 오류"
            if out is None:
                return self._last_summary
            self.outbox.put(self._filter_alerts(out["messages"], now))
            if out["command"]:
                self._actuate(out["command"], now)
            if now - self._last_save >= STATE_SAVE_SEC:
                self._save_state()
        self._last_summary = self._summary(out)
        return self._last_summary

    def _summary(self, out):
        d = out["decision"]
        reason = (d.get("reason_codes") or ["-"])[0]
        s = f"{d['action']} {reason}"
        p = out.get("prediction") or {}
        curve = (p.get("curves") or {}).get("closed") or {}
        h = getattr(self.agent.policy, "decision_horizon_sec", 900)
        if p.get("status") == "READY" and h in (curve.get("seconds") or []):
            s += f" | {h // 60}분 뒤 {curve['co2_ppm'][curve['seconds'].index(h)]:.0f}ppm"
            if curve.get("status") != "READY":
                s += " (학습 범위 밖)"
            elif d.get("confirmation_count"):
                s += f" 확인 {d['confirmation_count']}"
        elif p:
            s += f" | 예측 준비 중({len(getattr(self.agent.ai, '_history', ()))}/31)"
        if d.get("warnings"):
            s += " | 경고 " + ",".join(d["warnings"])
        return s

    def _filter_alerts(self, msgs, now):
        """자동 환기를 꺼 둔 동안 창문이 닫혀 있으면 AI가 1분마다 새 '열어 주세요'를 낸다.
        이메일·디스코드가 쏟아지지 않게 그때는 alert 를 10분에 한 번만 보낸다 (recommendation 은 그대로)."""
        out = []
        for topic, p in msgs:
            if topic.endswith("/alert"):
                if not self.auto_actuate and now - self._last_alert_at < ALERT_REPEAT_SEC:
                    continue
                self._last_alert_at = now
            out.append((topic, p))
        return out

    # ---------------------------------------------------- 1초마다
    def _tick_loop(self):
        while not self.stop.is_set():
            now = time.time()
            with self.lock:
                try:
                    c = self.agent.check(now)
                    if c and c["action"] == "CLOSE" and self.agent.window["open"]:
                        self._actuate(c, now)
                except Exception as e:
                    log.exception("안전 확인 오류: %s", e)
                if now - self._last_hb >= HEARTBEAT_SEC:
                    self._last_hb = now
                    self.outbox.put([self.agent.heartbeat(now, self.outbox.size(), time_synced())])
            self.stop.wait(1)

    def _outdoor_loop(self):
        first = True
        while not self.stop.is_set():
            try:
                errors = self.outdoor.refresh(force=first)
                if first or errors:
                    snap = self.outdoor.snapshot()
                    if first and not errors:
                        log.info("실외 정보: PM2.5 %s, 기온 %s℃, 습도 %s%% (%s)",
                                 snap.get("outdoor_pm25_ugm3"), snap.get("outdoor_temp_c"),
                                 snap.get("outdoor_humidity_pct"), snap.get("station"))
                if errors and errors != self._last_outdoor_err:
                    log.warning("실외 정보 받기 일부 실패: %s", " / ".join(errors))
                self._last_outdoor_err = errors or self._last_outdoor_err
                first = False
            except Exception as e:
                log.exception("실외 정보 갱신 오류: %s", e)
            self.stop.wait(OUTDOOR_POLL_SEC)

    # ---------------------------------------------------- 창문(LED) 움직이기
    def _actuate(self, cmd, now=None):
        now = time.time() if now is None else now
        want_open = cmd["action"] == "OPEN"
        trigger = cmd.get("trigger", "AUTO")
        if want_open and trigger == "AUTO" and not self.auto_actuate:
            if not self._auto_off_noted:
                log.info("AI가 환기를 권고했지만 대시보드에서 '자동 환기'가 꺼져 있어 LED는 그대로 둡니다")
                self._auto_off_noted = True
            return
        self._auto_off_noted = False
        if self.window is not None:
            self.window.set(want_open)
        msg = self.agent.on_actuator("OPEN" if want_open else "CLOSED", trigger, now=now,
                                     rec_id=cmd.get("rec_id"), cmd_id=cmd.get("cmd_id"), result=cmd.get("result"))
        self.outbox.put([msg])
        co2 = self.agent.last_row.co2_ppm if self.agent.last_row else None
        self.outbox.window_event(msg[1]["ts"], "open" if want_open else "close",
                                 int(co2) if co2 is not None else None, trigger)
        reason = cmd.get("reason") or ""
        log.info("창문 %s (%s%s) -> LED %s", "열림" if want_open else "닫힘", trigger,
                 f" {reason}" if reason else "", "켜짐" if want_open else "꺼짐")
        self._save_state()

    # ---------------------------------------------------- 대시보드 수동 버튼
    def on_cmd(self, cmd):
        with self.lock:
            try:
                res = self.agent.handle_cmd(cmd, time.time())
            except (ValueError, KeyError, TypeError) as e:
                log.warning("cmd 형식 오류, 무시: %s (%s)", cmd, e)
                return
            log.info("대시보드 명령 %s -> %s", cmd.get("action"), res["result"])
            self.outbox.put(res["messages"])
            if res["execute"]:
                self._actuate({**res["execute"], "trigger": "MANUAL", "cmd_id": cmd["cmd_id"], "result": "OK"})

    # ---------------------------------------------------- 출입 이벤트 (collector.tof_loop)
    def on_occupancy(self, direction, count):
        with self.lock:
            self.outbox.put([self.agent.occupancy_event(count, direction.upper(), "TOF")])

    # ---------------------------------------------------- 대시보드 설정 (Shadow)
    def on_shadow(self, desired, version, from_get=False):
        """from_get: 접속 직후 받은 전체 설정 -> 항상 reported 로 답한다.
        update/documents: desired 가 실제로 바뀌었을 때만 답한다 (내 reported 때문에 또 오는 알림과 무한 반복 방지)."""
        with self.lock:
            if version is not None and not from_get:
                if version <= self._shadow_version:
                    return
            if version is not None:
                self._shadow_version = max(self._shadow_version, version)
            changed = self._apply(desired)
            if (changed or from_get) and self.cloud:
                self.cloud.report(self._reported())

    def _make_policy(self, settings):
        """대시보드 설정 -> 팀 모델 Policy. 값이 서로 맞지 않으면 None."""
        base = self.Policy()
        ch = {}
        for k, name in POLICY_KEYS.items():
            if settings.get(k) is not None:
                v = float(settings[k])
                ch[name] = v / 60 if k == "g_ppm_per_min" else v
        th = ch.get("threshold_ppm", base.threshold_ppm)
        tg = ch.get("target_ppm", base.target_ppm)
        ch["pre_vent_min_ppm"] = max(tg, min(base.pre_vent_min_ppm, th - 1))   # 모델 규칙: 목표 <= 값 < 기준
        try:
            return dataclasses.replace(base, **ch)
        except (ValueError, TypeError):
            return None

    def _apply(self, desired):
        """설정을 적용하고, 대시보드 요청이 바뀌었으면 True.
        '요청'(requested)과 '실제 적용'(applied)을 따로 기억한다. 맞지 않는 기준값을 거부했을 때
        applied 와 비교하면 같은 요청을 매번 새 요청으로 보고 reported 를 끝없이 다시 보내게 된다."""
        want = {k: desired.get(k) for k in SETTING_KEYS if desired.get(k) is not None}
        if want == self.requested:
            return False
        self.requested = dict(want)

        pol_want = {k: want[k] for k in POLICY_KEYS if k in want}
        pol_now = {k: self.applied[k] for k in POLICY_KEYS if k in self.applied}
        if pol_want != pol_now:
            p = self._make_policy(pol_want)
            if p is None:
                log.warning("대시보드 기준값 %s 는 AI 안전 규칙과 맞지 않아 적용하지 않습니다 "
                            "(목표 < 기준 < 3000, 기준 <= 예외 < 4500 이어야 함)", pol_want)
                for k in POLICY_KEYS:          # 이전 값 유지
                    want.pop(k, None)
                    if k in pol_now:
                        want[k] = pol_now[k]
            else:
                self.agent.set_policy(p)
                log.info("설정 적용: 기준 %s / 목표 %s / 예외 %s ppm, 환기량 %s회/h",
                         _num(p.threshold_ppm), _num(p.target_ppm), _num(p.pm_exception_co2_ppm), _num(p.fallback_ach))

        auto = want.get("auto_actuate", True)
        if not isinstance(auto, bool):
            auto = str(auto).lower() == "true"
        if auto != self.auto_actuate:
            log.info("자동 환기 %s", "켜짐" if auto else "꺼짐 (AI는 권고·알림만, LED는 수동 버튼으로)")
        self.auto_actuate = auto

        scn = want.get("scenario")
        scn = scn if isinstance(scn, dict) and scn else None
        if scn != self.scenario:
            self.agent.set_scenario({"pm25": scn["pm25"], "temp": scn["temp"]} if scn else None)
            log.info("시나리오 %s", f"켜짐: 실외 PM2.5 {scn['pm25']}, 기온 {scn['temp']}℃, 인원 {scn.get('occupancy')}"
                     if scn else "해제 (실제 API 값 사용)")
        self.scenario = scn

        occ = want.get("occupancy_set")
        if occ != self.occupancy_set:
            log.info("인원 보정 %s", f"{occ}명으로 고정" if occ is not None else "해제 (센서 값 사용)")
        self.occupancy_set = occ

        run_id = str(want.get("run_id") or "NONE")
        if run_id != self.agent.msg.run_id:
            log.info("실험 회차 run_id = %s", run_id)
            self.agent.set_run_id(run_id)

        self.applied = want
        self._save_settings()
        return True

    def _reported(self):
        p = self.agent.policy
        return {
            "co2_threshold_ppm": _num(p.threshold_ppm), "target_ppm": _num(p.target_ppm),
            "co2_override_ppm": _num(p.pm_exception_co2_ppm), "ach_per_h": _num(p.fallback_ach),
            "g_ppm_per_min": _num(p.fallback_source_ppm_sec * 60), "auto_actuate": self.auto_actuate,
            "scenario": self.scenario, "occupancy_set": self.occupancy_set,
            "run_id": self.agent.msg.run_id, "model_version": self.agent.model_version,
            "decision_mode": "PREDICTION_ONLY" if self.prediction_only else "PREDICTION_AND_MEASURED",
            "decision_horizon_sec": p.decision_horizon_sec, "confirm_sec": p.confirm_sec,
            "measured_open_ppm": _num(p.measured_open_ppm) if p.measured_open_ppm else None,
        }

    # ---------------------------------------------------- 파일 저장
    def _save_state(self):
        try:
            self.agent.save_state(STATE_FILE)
            self._last_save = time.time()
        except Exception as e:
            log.error("AI 상태 저장 실패: %s", e)

    def _save_settings(self):
        try:
            tmp = SETTINGS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.applied, ensure_ascii=False))
            tmp.replace(SETTINGS_FILE)
        except Exception as e:
            log.error("설정 저장 실패: %s", e)

    @staticmethod
    def _load_settings():
        try:
            data = json.loads(SETTINGS_FILE.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
