"""열어조 환기 AI: 학습, 시계열 예측, 개폐 권고를 제공하는 단일 파일.

센서 코드: ai = VentilationAI("model.npz", device_id="lab-01")
          result = ai.update(sensor_reading)
클라우드 코드: json.dumps(result, ensure_ascii=False, allow_nan=False)

하드웨어/네트워크 I/O는 호출자가 담당한다. import 시 학습/서버 실행 없음.
Python 3.11+, NumPy. model.npz에는 가중치/메타데이터/평가가 함께 저장된다.
"""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import math
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

__all__ = ["VentilationAI", "Reading", "Policy", "Predictor", "train", "load_csv"]

SAMPLE_SECONDS = 10

HISTORY_SECONDS = 300

FEATURE_SCHEMA = "causal-lags-pm25-occupancy-v2"
TELEMETRY_SCHEMA_VERSION = 2
FEATURE_NAMES = [
    "co2", "outdoor_co2", "temperature", "humidity", "outdoor_temperature",
    "temperature_difference", "co2_recent_mean", "co2_std", "co2_change_60s",
    "co2_change_300s", "window_open_fraction", "previous_window_open",
    "co2_excess", "co2_excess_squared", "co2_excess_temperature_interaction",
] + [f"co2_relative_lag_{s}s" for s in range(300, -1, -30)] + [
    f"window_lag_{s}s" for s in range(300, 0, -30)
] + [
    "indoor_pm25", "outdoor_pm25", "pm25_indoor_outdoor_difference",
    "indoor_pm25_recent_mean", "indoor_pm25_std", "indoor_pm25_change_60s",
    "indoor_pm25_change_300s", "occupancy", "occupancy_recent_mean",
    "occupancy_mean_300s", "occupancy_change_60s", "occupancy_change_300s",
]

HORIZONS = {"closed": [60, 120, 180, 300, 600, 900],
            "open": [10, 30, 60, 90, 120, 180, 300, 450, 600]}

# 없어도 되는 입력 키. 날씨 키는 판단 규칙 전용이다.
OPTIONAL_FIELDS = ("source", "outdoor_source", "outdoor_precip_type", "precip_forecast_at")
# 센서가 한 번 값을 못 읽었을 때(None/빈 값/NaN) 직전 값으로 이어 쓸 수 있는 키와 최대 연속 횟수.
# 3회 = 30초. 그보다 길게 빠지면 지금처럼 입력을 거부한다.
FILLABLE_FIELDS = ("co2_ppm", "temp_c", "humidity_pct", "indoor_pm25_ugm3", "occupancy_count")
MAX_FILL_READINGS = 3

def timestamp(value):
    if isinstance(value, bool):
        raise ValueError("timestamp must be epoch seconds or an ISO timestamp with timezone")
    if isinstance(value, (int, float)):
        result = float(value)
    else:
        try:
            result = float(value)
        except (TypeError, ValueError):
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                raise ValueError("timestamp needs a timezone")
            result = dt.timestamp()
    if not np.isfinite(result):
        raise ValueError("non-finite timestamp")
    return result

def _is_missing(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return True
    return isinstance(value, float) and math.isnan(value)

def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")

@dataclass(frozen=True)
class Reading:
    timestamp: float
    run_id: str
    co2_ppm: float
    temp_c: float
    humidity_pct: float
    indoor_pm25_ugm3: float
    occupancy_count: int
    outdoor_co2_ppm: float
    outdoor_temp_c: float
    outdoor_pm25_ugm3: float
    window_open: bool
    window_changed_at: float
    outdoor_observed_at: float
    source: str = "MEASURED"
    outdoor_source: str = "MEASURED"
    # 기상청 초단기실황 PTY 코드. 0=없음, 1=비, 2=비/눈, 3=눈, 5=빗방울, 6=빗방울눈날림, 7=눈날림.
    # 판단 규칙에서만 쓰고 모델 특징에는 넣지 않는다(기존 model.npz 호환).
    outdoor_precip_type: int = 0
    # 기상청 초단기예보에서 처음으로 비·눈(PTY != 0)이 예보된 시각. 예보가 없으면 None.
    precip_forecast_at: float | None = None

    @property
    def precipitating(self):
        return self.outdoor_precip_type != 0

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict):
            raise ValueError("reading must be a dictionary")
        required = set(cls.__dataclass_fields__) - set(OPTIONAL_FIELDS)
        missing = required - raw.keys()
        if missing:
            raise ValueError(f"missing fields: {', '.join(sorted(missing))}")
        d = {k: raw[k] for k in cls.__dataclass_fields__ if k in raw}
        d["timestamp"] = timestamp(d["timestamp"])
        d["window_changed_at"] = timestamp(d["window_changed_at"])
        d["outdoor_observed_at"] = timestamp(d["outdoor_observed_at"])
        if d["window_changed_at"] > d["timestamp"]:
            raise ValueError("window_changed_at is in the future")
        if d["outdoor_observed_at"] > d["timestamp"]:
            raise ValueError("outdoor_observed_at is in the future")
        states = {"true": True, "false": False, "1": True, "0": False}
        value = d["window_open"]
        if str(value).lower() not in states:
            raise ValueError("window_open must be true/false or 1/0")
        d["window_open"] = states[str(value).lower()]
        for name, lo, hi in [("co2_ppm", 250, 10000), ("temp_c", -30, 60),
                             ("indoor_pm25_ugm3", 0, 2000),
                             ("humidity_pct", 0, 100), ("outdoor_co2_ppm", 250, 2000),
                             ("outdoor_temp_c", -50, 60), ("outdoor_pm25_ugm3", 0, 2000)]:
            if isinstance(d[name], bool):
                raise ValueError(f"{name} must be numeric")
            try:
                d[name] = float(d[name])
            except (ValueError, TypeError, OverflowError) as e:
                raise ValueError(f"{name} must be numeric") from e
            if not np.isfinite(d[name]) or not lo <= d[name] <= hi:
                raise ValueError(f"{name} must be finite and in [{lo}, {hi}]")
        count = d["occupancy_count"]
        if isinstance(count, bool):
            raise ValueError("occupancy_count must be a non-negative integer")
        try:
            count = float(count)
        except (ValueError, TypeError, OverflowError) as e:
            raise ValueError("occupancy_count must be a non-negative integer") from e
        if not math.isfinite(count) or count < 0 or not count.is_integer():
            raise ValueError("occupancy_count must be a non-negative integer")
        d["occupancy_count"] = int(count)
        if not isinstance(d["run_id"], str) or not d["run_id"].strip():
            raise ValueError("run_id must be a nonempty string")
        for name in ("source", "outdoor_source"):
            if d.get(name, "MEASURED") not in {"MEASURED", "SYNTHETIC", "SCENARIO"}:
                raise ValueError(f"invalid {name}")
        pty = d.get("outdoor_precip_type", 0)
        if pty in (None, ""):
            pty = 0
        if isinstance(pty, bool):
            raise ValueError("outdoor_precip_type must be a KMA PTY code 0-7")
        try:
            pty = float(pty)
        except (ValueError, TypeError, OverflowError) as e:
            raise ValueError("outdoor_precip_type must be a KMA PTY code 0-7") from e
        if not math.isfinite(pty) or not pty.is_integer() or not 0 <= pty <= 7:
            raise ValueError("outdoor_precip_type must be a KMA PTY code 0-7")
        d["outdoor_precip_type"] = int(pty)
        forecast = d.get("precip_forecast_at")
        d["precip_forecast_at"] = None if forecast in (None, "") else timestamp(forecast)
        return cls(**d)

    def to_dict(self):
        return asdict(self)

def load_csv(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        rows = [Reading.parse(row) for row in csv.DictReader(f)]
    validate_series(rows, grouped=True)
    return rows

def save_csv(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(Reading.__dataclass_fields__))
        writer.writeheader()
        writer.writerows(r.to_dict() for r in rows)

def group_runs(rows):
    groups = {}
    for r in rows:
        groups.setdefault(r.run_id, []).append(r)
    return groups

def validate_series(rows, grouped=False, regular=False):
    if not rows:
        raise ValueError("empty telemetry")
    groups = group_runs(rows) if grouped else {rows[0].run_id: rows}
    for run, values in groups.items():
        if any(r.run_id != run for r in values):
            raise ValueError("history crosses run_id boundaries")
        for a, b in zip(values, values[1:]):
            dt = b.timestamp - a.timestamp
            if dt <= 0:
                raise ValueError("timestamps must be strictly increasing within each run")
            if regular and abs(dt - SAMPLE_SECONDS) > 0.01:
                raise ValueError("history requires uninterrupted 10-second samples")
            if a.window_open == b.window_open and a.window_changed_at != b.window_changed_at:
                raise ValueError("window_changed_at changed without a state change")
            if a.window_open != b.window_open and not a.timestamp < b.window_changed_at <= b.timestamp:
                raise ValueError("inconsistent actuator transition timestamp")

def features(history):
    """Five-minute lag vector. Only observations available at the origin are used.

    Exclude the current action from features: it is the future action hypothesis
    selected by the open/closed model. Past actions remain observed inputs.
    """
    n = HISTORY_SECONDS // SAMPLE_SECONDS + 1
    if len(history) < n:
        raise ValueError(f"need {n} readings (5 minutes at 10-second intervals)")
    h = history[-n:]
    c = np.array([r.co2_ppm for r in h])
    last = h[-1]
    lag = (c[::3] - c[-1]) / 1000
    past_actions = np.array([r.window_open for r in h[:-1]], dtype=float)
    x = [last.co2_ppm / 1000, last.outdoor_co2_ppm / 1000,
         last.temp_c / 30, last.humidity_pct / 100, last.outdoor_temp_c / 30,
         (last.temp_c - last.outdoor_temp_c) / 30,
         np.mean(c[-6:]) / 1000, np.std(c) / 1000,
         (c[-1] - c[-7]) / 1000, (c[-1] - c[0]) / 1000,
         float(np.mean(past_actions)), float(past_actions[-1])]
    # Physical starting excess helps a small regressor learn nonlinear decay.
    excess = (last.co2_ppm - last.outdoor_co2_ppm) / 1000
    x += [excess, excess ** 2, excess * abs(last.temp_c - last.outdoor_temp_c) / 30]
    # PM and occupancy are observed inputs, not additional prediction targets.
    # No future occupancy or PM values are used to construct this vector.
    pm = np.array([r.indoor_pm25_ugm3 for r in h])
    occupants = np.array([r.occupancy_count for r in h], dtype=float)
    extra = [pm[-1] / 100, last.outdoor_pm25_ugm3 / 100,
             (pm[-1] - last.outdoor_pm25_ugm3) / 100,
             np.mean(pm[-6:]) / 100, np.std(pm) / 100,
             (pm[-1] - pm[-7]) / 100, (pm[-1] - pm[0]) / 100,
             occupants[-1] / 10, np.mean(occupants[-6:]) / 10,
             np.mean(occupants) / 10, (occupants[-1] - occupants[-7]) / 10,
             (occupants[-1] - occupants[0]) / 10]
    return np.array(x + lag.tolist() + past_actions[::3].tolist() + extra, dtype=float)

@dataclass
class Dataset:
    x: np.ndarray
    y: np.ndarray
    mask: np.ndarray
    initial: np.ndarray
    trend: np.ndarray
    runs: np.ndarray

def make_dataset(rows, mode, stride=3):
    xs, ys, masks, initial, trends, ids = [], [], [], [], [], []
    horizons = HORIZONS[mode]
    n = HISTORY_SECONDS // SAMPLE_SECONDS
    for run, values in group_runs(rows).items():
        # Gaps invalidate windows, never bridge them with made-up samples.
        times = np.array([r.timestamp for r in values])
        gaps = np.r_[0, np.cumsum(np.abs(np.diff(times) - SAMPLE_SECONDS) > .01)]
        for i in range(n, len(values) - 1):
            if i % stride and values[i].window_open == values[i - 1].window_open:
                continue
            if values[i].window_open != (mode == "open") or gaps[i] != gaps[i - n]:
                continue
            x = features(values[i - n:i + 1])
            y, mask = [], []
            for seconds in horizons:
                j = i + seconds // SAMPLE_SECONDS
                valid = (j < len(values) and gaps[j] == gaps[i] and
                         all(r.window_open == (mode == "open") for r in values[i:j]))
                mask.append(valid)
                y.append((values[j].co2_ppm - values[i].co2_ppm) / 1000 if valid else 0)
            if not any(mask):
                continue
            xs.append(x); ys.append(y); masks.append(mask)
            initial.append(values[i].co2_ppm)
            trends.append((values[i].co2_ppm - values[i - 6].co2_ppm) / 60)
            ids.append(run)
    if not xs:
        raise ValueError(f"no valid {mode} training windows")
    return Dataset(np.array(xs), np.array(ys), np.array(masks, dtype=bool),
                   np.array(initial), np.array(trends), np.array(ids))


def mae_by_horizon(pred, y, mask):
    return np.array([np.mean(np.abs(pred[mask[:, j], j] - y[mask[:, j], j]))
                     if mask[:, j].any() else np.nan for j in range(y.shape[1])]) * 1000

class Regressor:
    def __init__(self, kind="ridge", alpha=10, hidden=48, seed=42):
        self.kind, self.alpha, self.hidden, self.seed = kind, alpha, hidden, seed
        self.params = {}

    def fit(self, data: Dataset, validation: Dataset, epochs=220):
        x, y, mask = data.x, data.y, data.mask
        if np.min(mask.sum(axis=0)) < 5:
            raise ValueError("each horizon needs at least 5 observed targets; collect longer/more runs")
        self.xmean = x.mean(axis=0)
        self.xscale = np.maximum(x.std(axis=0), .02)
        self.ymean = np.array([y[mask[:, j], j].mean() for j in range(y.shape[1])])
        self.yscale = np.maximum(np.array([y[mask[:, j], j].std() for j in range(y.shape[1])]), .05)
        self.xmin, self.xmax = x.min(axis=0), x.max(axis=0)
        z = (x - self.xmean) / self.xscale
        target = (y - self.ymean) / self.yscale
        if self.kind == "ridge":
            z = np.c_[z, np.ones(len(z))]
            w = []
            for j in range(y.shape[1]):
                m = mask[:, j]
                reg = np.eye(z.shape[1]) * self.alpha
                reg[-1, -1] = 0
                w.append(np.linalg.solve(z[m].T @ z[m] + reg, z[m].T @ target[m, j]))
            self.params = {"w": np.array(w).T}
            self.epochs_used = 0
            return self
        if self.kind != "mlp":
            raise ValueError("unknown regressor kind")
        rng = np.random.default_rng(self.seed)
        self.params = {"w1": rng.normal(0, 1 / np.sqrt(z.shape[1]), (z.shape[1], self.hidden)),
                       "b1": np.zeros(self.hidden),
                       "w2": rng.normal(0, .05, (self.hidden, y.shape[1])),
                       "b2": np.zeros(y.shape[1])}
        mom = {k: np.zeros_like(v) for k, v in self.params.items()}
        vel = {k: np.zeros_like(v) for k, v in self.params.items()}
        # Each horizon has equal total weight despite censored long horizons.
        horizon_weight = 1 / np.maximum(mask.mean(axis=0), .01)
        best, best_params, wait, step = float("inf"), None, 0, 0
        for epoch in range(epochs):
            for ix in np.array_split(rng.permutation(len(z)), max(1, int(np.ceil(len(z) / 128)))):
                step += 1
                p = self.params
                a = np.tanh(z[ix] @ p["w1"] + p["b1"])
                output = a @ p["w2"] + p["b2"]
                err = (output - target[ix]) * mask[ix] * horizon_weight
                grad_out = 2 * err / (len(ix) * y.shape[1])
                grad_a = (grad_out @ p["w2"].T) * (1 - a * a)
                grads = {"w2": a.T @ grad_out + .0002 * p["w2"],
                         "b2": grad_out.sum(axis=0),
                         "w1": z[ix].T @ grad_a + .0002 * p["w1"],
                         "b1": grad_a.sum(axis=0)}
                for k, g in grads.items():
                    g = np.clip(g, -5, 5)
                    mom[k] = .9 * mom[k] + .1 * g
                    vel[k] = .999 * vel[k] + .001 * g * g
                    p[k] -= .002 * (mom[k] / (1 - .9 ** step)) / (np.sqrt(vel[k] / (1 - .999 ** step)) + 1e-8)
            score = float(np.nanmean(mae_by_horizon(self.predict(validation.x), validation.y, validation.mask)))
            if score < best - .02:
                best, wait = score, 0
                best_params = {k: v.copy() for k, v in self.params.items()}
                self.epochs_used = epoch + 1
            else:
                wait += 1
            if wait >= 30:
                break
        self.params = best_params
        return self

    def predict(self, x):
        z = (np.atleast_2d(x) - self.xmean) / self.xscale
        if self.kind == "ridge":
            y = np.c_[z, np.ones(len(z))] @ self.params["w"]
        else:
            p = self.params
            y = np.tanh(z @ p["w1"] + p["b1"]) @ p["w2"] + p["b2"]
        return y * self.yscale + self.ymean

    def out_of_range(self, x):
        # A screening heuristic, not a statistical guarantee of model validity.
        margin = np.maximum((self.xmax - self.xmin) * .25, .05)
        return bool(np.any((x < self.xmin - margin) | (x > self.xmax + margin)))

    def arrays(self):
        return {**self.params, **{k: getattr(self, k) for k in
                ["xmean", "xscale", "ymean", "yscale", "xmin", "xmax"]}}


def _weights_digest(arrays):
    digest = hashlib.sha256()
    for name, array in sorted(arrays.items()):
        digest.update(name.encode("utf-8"))
        digest.update(str(array.dtype).encode("ascii"))
        digest.update(str(array.shape).encode("ascii"))
        digest.update(np.ascontiguousarray(array).tobytes())
    return digest.hexdigest()


def save_bundle(path, models, metadata):
    """가중치, 특징 규격, 학습 출처, 평가를 한 개의 NPZ에 저장한다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    arrays = {f"{mode}__{key}": value for mode, model in models.items()
              for key, value in model.arrays().items()}
    meta = {**metadata, "format_version": 2, "horizons_seconds": HORIZONS,
            "feature_schema": FEATURE_SCHEMA, "feature_names": FEATURE_NAMES,
            "feature_count": len(FEATURE_NAMES), "prediction_target": "indoor_co2_ppm",
            "models": {mode: {"kind": m.kind, "epochs_used": getattr(m, "epochs_used", 0)}
                       for mode, m in models.items()}, "weights_sha256": _weights_digest(arrays)}
    metadata_array = np.array(json.dumps(meta, ensure_ascii=False, allow_nan=False))
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as stream:
        np.savez_compressed(stream, **arrays, metadata_json=metadata_array)
    temporary.replace(path)


def load_bundle(path):
    """pickle 없이 읽고 호환성·체크섬·배열 형태를 검사한다."""
    with np.load(Path(path), allow_pickle=False) as packed:
        meta = json.loads(str(packed["metadata_json"].item()))
        arrays = {key: packed[key].copy() for key in packed.files if key != "metadata_json"}
    if (meta.get("format_version") != 2 or meta.get("horizons_seconds") != HORIZONS
            or meta.get("feature_schema") != FEATURE_SCHEMA
            or meta.get("feature_names") != FEATURE_NAMES
            or meta.get("feature_count") != len(FEATURE_NAMES)
            or meta.get("prediction_target") != "indoor_co2_ppm"
            or meta.get("sample_seconds") != SAMPLE_SECONDS
            or meta.get("history_seconds") != HISTORY_SECONDS
            or set(meta.get("models", {})) != {"closed", "open"}):
        raise ValueError("incompatible model format/feature schema; retrain with indoor_pm25_ugm3 and occupancy_count")
    if _weights_digest(arrays) != meta.get("weights_sha256"):
        raise ValueError("model checksum mismatch")
    models = {}
    for mode, spec in meta["models"].items():
        kind = spec["kind"]
        if kind not in {"ridge", "mlp"}:
            raise ValueError("unsupported model type")
        model, output_size = Regressor(kind), len(HORIZONS[mode])
        for key in ["xmean", "xscale", "ymean", "yscale", "xmin", "xmax"]:
            value = arrays[f"{mode}__{key}"]
            size = output_size if key.startswith("y") else len(FEATURE_NAMES)
            if value.shape != (size,) or not np.isfinite(value).all():
                raise ValueError(f"invalid {mode}/{key}")
            setattr(model, key, value)
        if np.any(model.xscale <= 0) or np.any(model.yscale <= 0):
            raise ValueError("invalid normalisation scales")
        keys = ["w"] if kind == "ridge" else ["w1", "b1", "w2", "b2"]
        model.params = {key: arrays[f"{mode}__{key}"] for key in keys}
        if kind == "ridge":
            shapes = {"w": (len(FEATURE_NAMES) + 1, output_size)}
        else:
            hidden = model.params["b1"].size
            shapes = {"w1": (len(FEATURE_NAMES), hidden), "b1": (hidden,),
                      "w2": (hidden, output_size), "b2": (output_size,)}
        if any(model.params[k].shape != s or not np.isfinite(model.params[k]).all()
               for k, s in shapes.items()):
            raise ValueError("invalid model weight shapes/values")
        band = np.asarray(meta["validation_abs_error_p90_ppm"][mode])
        if band.shape != (output_size,) or not np.isfinite(band).all() or np.any(band < 0):
            raise ValueError("invalid empirical error band")
        model.epochs_used = spec.get("epochs_used", 0)
        models[mode] = model
    return models, meta


def crossing_time(initial, horizons, values, target, direction):
    """First crossing, linearly interpolated between forecast grid points."""
    reached = (lambda value: value >= target) if direction == "up" else (lambda value: value <= target)
    if reached(initial):
        return 0.0
    previous_t, previous = 0, initial
    for t, value in zip(horizons, values):
        if reached(value):
            return float(previous_t + (target - previous) * (t - previous_t) / (value - previous))
        previous_t, previous = t, value
    return None

class Predictor:
    def __init__(self, model_path, threshold_ppm=1000, target_ppm=800, max_open_sec=600):
        self.models, self.metadata = load_bundle(model_path)
        self.threshold_ppm, self.target_ppm, self.max_open_sec = threshold_ppm, target_ppm, max_open_sec

    def forecast(self, history, now=None):
        started = time.perf_counter()
        base = {"model_version": self.metadata["model_version"],
                "training_source": self.metadata["training_source"],
                "status": "UNAVAILABLE", "reason_codes": [], "curves": {}}
        if not history:
            base["reason_codes"] = ["EMPTY_HISTORY"]
            return base
        try:
            rows = [Reading.parse(r.to_dict() if isinstance(r, Reading) else r) for r in history]
            # Deliberately validate all supplied records, not silently sort duplicates.
            validate_series(rows, regular=True)
            last = rows[-1]
            age = (time.time() if now is None else timestamp(now)) - last.timestamp
            if age > 30 or age < -2:
                raise ValueError("STALE_OR_FUTURE_READING")
            x = features(rows)
        except (ValueError, TypeError, KeyError, OverflowError) as e:
            base["reason_codes"] = [str(e)]
            return base
        base.update(base_ts=iso(last.timestamp), observed_co2_ppm=last.co2_ppm,
                    history_count=len(rows), status="READY")
        available_open = max(0, self.max_open_sec - (last.timestamp - last.window_changed_at)) if last.window_open else self.max_open_sec
        base["available_open_seconds"] = available_open
        for mode, model in self.models.items():
            raw = last.co2_ppm + model.predict(x)[0] * 1000
            seconds = np.array(HORIZONS[mode])
            # Long open targets were observed only before the 600 s cap. Never
            # extrapolate those heads beyond the remaining permitted episode.
            eligible = seconds <= available_open if mode == "open" else np.ones(len(seconds), dtype=bool)
            raw, seconds = raw[eligible], seconds[eligible]
            valid = np.isfinite(raw).all() and np.all(raw <= 10000)
            ood = model.out_of_range(x)
            means = np.clip(raw, last.outdoor_co2_ppm, 10000)
            errors = np.array(self.metadata["validation_abs_error_p90_ppm"][mode])[eligible]
            base["curves"][mode] = {
                "status": "READY" if valid and not ood else "OUT_OF_TRAINING_RANGE",
                "assumed_window_state": mode.upper(), "seconds": seconds.tolist(),
                "co2_ppm": np.round(means, 1).tolist(),
                "lower_ppm": np.round(np.maximum(last.outdoor_co2_ppm, means - errors), 1).tolist(),
                "upper_ppm": np.round(means + errors, 1).tolist(),
                "band_type": "VALIDATION_ABSOLUTE_ERROR_P90_NOT_GUARANTEED",
            }
        closed, opened = base["curves"]["closed"], base["curves"]["open"]
        base["threshold_eta_sec"] = crossing_time(last.co2_ppm, closed["seconds"], closed["co2_ppm"], self.threshold_ppm, "up") if closed["status"] == "READY" else None
        base["target_eta_sec"] = crossing_time(last.co2_ppm, opened["seconds"], opened["co2_ppm"], self.target_ppm, "down") if opened["status"] == "READY" else None
        base["target_status"] = ("ALREADY_AT_TARGET" if last.co2_ppm <= self.target_ppm
                                  else "PREDICTED_WITHIN_AVAILABLE_HORIZON" if base["target_eta_sec"] is not None
                                  else "NOT_REACHED_WITHIN_HORIZON" if opened["status"] == "READY" else "UNAVAILABLE")
        base["inference_ms"] = round((time.perf_counter() - started) * 1000, 3)
        base["assumption"] = self.metadata["assumption"]
        return base


@dataclass(frozen=True)
class Policy:
    threshold_ppm: float = 1000
    target_ppm: float = 800
    protection_on_ppm: float = 4500
    protection_off_ppm: float = 3000
    max_open_sec: int = 600
    cooldown_sec: int = 300
    lead_sec: int = 60
    fallback_ach: float = 20
    fallback_source_ppm_sec: float = 0
    # 외부 미세먼지(PM2.5, µg/m³). 환경부 예보 등급: 36~75 나쁨, 76 이상 매우나쁨.
    pm_close_ugm3: float = 75        # 초과하면 바로 닫고 새로 열지 않음
    pm_split_ugm3: float = 35        # 초과하면 열더라도 최대 pm_split_open_sec
    pm_split_open_sec: int = 120
    pm_exception_co2_ppm: float = 2000   # 매우나쁨이어도 이 이상이면 짧게 연다
    pm_exception_open_sec: int = 60
    # 비·눈 예보 전 미리 환기
    pre_vent_window_sec: int = 3600  # 예보 시각 1시간 전부터
    pre_vent_open_sec: int = 120     # 한 번, 짧게
    pre_vent_min_ppm: float = 800    # 실내 CO2가 이 값보다 높을 때만
    # [추가 2026-11-30 윤호] 판단 방식 조정. 기본값은 원래 동작과 같다.
    decision_horizon_sec: int = 900  # 예측 판단에 쓰는 닫힌 곡선 지점(초). 900 = 15분 뒤 (원래)
    confirm_sec: int = 0             # 0 = 원래 방식(1분마다 확인해 2번 연속). 60 = 10초마다 확인해 1분(6번) 연속
    measured_open_ppm: float = 0     # 0 = 원래 방식(측정 CO2 >= threshold_ppm 이면 엶). 숫자 = 측정값으로 여는 절대 기준

    def __post_init__(self):
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in asdict(self).values()):
            raise ValueError("policy values must be finite numbers")
        if not 250 < self.target_ppm < self.threshold_ppm < self.protection_off_ppm < self.protection_on_ppm <= 10000:
            raise ValueError("invalid CO2 threshold order")
        if not 0 < self.pm_split_ugm3 < self.pm_close_ugm3 <= 2000:
            raise ValueError("invalid PM2.5 threshold order")
        if not self.threshold_ppm <= self.pm_exception_co2_ppm < self.protection_on_ppm:
            raise ValueError("invalid PM exception CO2 level")
        if not 10 <= self.pm_exception_open_sec <= self.pm_split_open_sec <= self.max_open_sec:
            raise ValueError("invalid PM opening limits")
        if not 600 <= self.pre_vent_window_sec <= 21600 or not 10 <= self.pre_vent_open_sec <= self.max_open_sec:
            raise ValueError("invalid pre-ventilation settings")
        if not self.target_ppm <= self.pre_vent_min_ppm < self.threshold_ppm:
            raise ValueError("pre_vent_min_ppm must be between target_ppm and threshold_ppm")
        if not 10 <= self.max_open_sec <= 600 or self.cooldown_sec < 300 or not 0 <= self.lead_sec <= 900:
            raise ValueError("invalid timing limits")
        if self.fallback_ach <= 0 or self.fallback_source_ppm_sec < 0:
            raise ValueError("invalid physical fallback settings")
        if self.decision_horizon_sec not in HORIZONS["closed"]:
            raise ValueError(f"decision_horizon_sec must be one of {HORIZONS['closed']}")
        if self.confirm_sec != 0 and not 10 <= self.confirm_sec <= 600:
            raise ValueError("confirm_sec must be 0 or 10..600")
        if self.measured_open_ppm != 0 and not 250 < self.measured_open_ppm <= self.protection_on_ppm:
            raise ValueError("measured_open_ppm must be 0 or within (250, protection_on_ppm]")

def horizon_ppm(curve, horizon_sec):
    """닫힌 곡선에서 horizon_sec 지점의 예측값 (없으면 그 이전 마지막 지점). 900이면 원래처럼 마지막 값."""
    seconds, values = curve["seconds"], curve["co2_ppm"]
    if horizon_sec in seconds:
        return values[seconds.index(horizon_sec)]
    before = [v for t, v in zip(seconds, values) if t <= horizon_sec]
    return before[-1] if before else values[0]


def physics_duration(co2, outside, target=800, ach=20, source_ppm_sec=0):
    if ach <= 0 or source_ppm_sec < 0:
        raise ValueError("ACH must be positive and source must be nonnegative")
    if co2 <= target:
        return 0.0
    equilibrium = outside + source_ppm_sec * 3600 / ach
    if target <= equilibrium:
        return None
    return math.log((co2 - equilibrium) / (target - equilibrium)) * 3600 / ach

class Controller:
    def __init__(self, policy=None, allow_synthetic_model=False):
        self.policy = policy or Policy()
        self.allow_synthetic_model = allow_synthetic_model
        self.protection = False
        self.streak = 0
        self.last_minute = None
        self.high_since = None   # [추가 2026-11-30] confirm_sec 방식: 예측이 기준 이상이 된 첫 측정 시각
        self.high_last = None    # [추가 2026-11-30] 예측이 기준 이상이었던 마지막 측정 시각
        self.open_deadline = None
        self.open_origin = None
        self.pending_duration = None
        self.pending_at = None
        self.last_ts = None
        self.last_decision = None

    def decide(self, reading: Reading, prediction, now=None):
        r, p = reading, self.policy
        try:
            r = Reading.parse(reading.to_dict())
        except (ValueError, TypeError, OverflowError):
            return self._result("CLOSE" if reading.window_open else "HOLD", "INVALID_SENSOR_INPUT", reading)
        now = r.timestamp if now is None else now
        if self.last_ts is not None and r.timestamp < self.last_ts:
            return self._result("CLOSE" if r.window_open else "HOLD", "OUT_OF_ORDER_READING", r)
        # Stale checks run even for an otherwise duplicate observation.
        if now - r.timestamp > 30 or now < r.timestamp - 2:
            return self._result("CLOSE" if r.window_open else "HOLD", "STALE_OR_FUTURE_READING", r)
        if self.last_ts == r.timestamp:
            return self.last_decision
        self.last_ts = r.timestamp
        result = self._decide(r, prediction)
        self.last_decision = result
        return result

    def _result(self, action, reason, r, **extra):
        return {"action": action, "reason_codes": [reason], "start_at": None,
                "duration_sec": None, "target_ppm": self.policy.target_ppm,
                "protection_active": self.protection, "confirmation_count": self.streak,
                "policy_version": "ventilation-v2-weather", **extra}

    def _decide(self, r, forecast):
        p = self.policy
        elapsed = r.timestamp - r.window_changed_at
        if r.co2_ppm >= p.protection_on_ppm:
            self.protection = True
        elif r.co2_ppm <= p.protection_off_ppm:
            self.protection = False
        if not r.window_open:
            self.open_deadline = None
            self.open_origin = None
        if r.window_open and elapsed >= p.max_open_sec:
            return self._result("CLOSE", "MAXIMUM_OPEN_TIME", r)
        curves = forecast.get("curves", {})
        source_ok = forecast.get("training_source") == "MEASURED" or self.allow_synthetic_model
        ready = forecast.get("status") == "READY" and source_ok
        closed_ready = ready and curves.get("closed", {}).get("status") == "READY"
        opened_ready = ready and curves.get("open", {}).get("status") == "READY"
        high_prediction = closed_ready and horizon_ppm(curves["closed"], p.decision_horizon_sec) >= p.threshold_ppm
        if p.confirm_sec:
            # [추가 2026-11-30] 10초마다 확인: 예측이 confirm_sec 동안 끊김 없이 기준 이상이면 확인
            if not high_prediction:
                self.high_since, self.high_last, self.streak = None, None, 0
            else:
                if self.high_last is None or r.timestamp - self.high_last > SAMPLE_SECONDS + .01:
                    self.high_since = r.timestamp      # 처음이거나 중간에 끊김 -> 다시 셈
                self.high_last = r.timestamp
                self.streak = int(round((r.timestamp - self.high_since) / SAMPLE_SECONDS)) + 1
            confirmed = self.streak >= max(1, round(p.confirm_sec / SAMPLE_SECONDS))
        else:
            minute = int(r.timestamp // 60)
            if minute != self.last_minute:
                adjacent = self.last_minute is not None and minute == self.last_minute + 1
                self.streak = ((self.streak + 1) if adjacent else 1) if high_prediction else 0
                self.last_minute = minute
            elif not high_prediction:
                self.streak = 0
            confirmed = self.streak >= 2
        if r.window_open and r.co2_ppm <= p.target_ppm:
            return self._result("CLOSE", "TARGET_REACHED", r)
        outdoor_fresh = r.timestamp - r.outdoor_observed_at <= 7200
        pm = r.outdoor_pm25_ugm3
        # ② 비·눈이 오면 바로 닫고 새로 열지 않는다. CO2 보호 모드(4,500ppm)만 예외.
        if outdoor_fresh and r.precipitating and not self.protection:
            return self._result("CLOSE" if r.window_open else "HOLD", "PRECIPITATION", r,
                                precip_type=r.outdoor_precip_type)
        # ② 미세먼지 매우나쁨: 바로 닫는다. CO2가 예외 기준 이상일 때만 짧게 허용.
        if outdoor_fresh and pm > p.pm_close_ugm3 and not self.protection:
            if r.co2_ppm < p.pm_exception_co2_ppm:
                return self._result("CLOSE" if r.window_open else "HOLD", "OUTDOOR_PM_VERY_HIGH", r,
                                    warning=True)
            if r.window_open and elapsed >= p.pm_exception_open_sec:
                return self._result("CLOSE", "OUTDOOR_PM_VERY_HIGH", r, warning=True)
        # The actuator-reported transition time anchors cooldown across restarts.
        if not r.window_open and elapsed < p.cooldown_sec:
            return self._result("HOLD", "REOPEN_COOLDOWN", r,
                                retry_after_sec=math.ceil(p.cooldown_sec - elapsed))
        if self.protection:
            if r.window_open:
                self.open_deadline = r.window_changed_at + p.max_open_sec
                self.open_origin = r.window_changed_at
                return self._result("KEEP_OPEN", "PROTECTION_CO2", r,
                                    remaining_sec=math.ceil(self.open_deadline - r.timestamp),
                                    target_ppm=p.protection_off_ppm)
            self.pending_duration, self.pending_at = p.max_open_sec, r.timestamp
            return self._result("OPEN", "PROTECTION_CO2", r, duration_sec=p.max_open_sec,
                                start_at=iso(r.timestamp), target_ppm=p.protection_off_ppm)
        measured_level = p.measured_open_ppm or p.threshold_ppm
        need = r.window_open or r.co2_ppm >= measured_level or confirmed
        # ④ 1시간 안에 비·눈 예보: 지금 날씨가 괜찮고 CO2가 조금이라도 높으면 미리 한 번 짧게 연다.
        # "한 번": 예보 1시간 구간이 시작된 뒤 창문을 연 적이 없을 때만(window_changed_at으로 판단).
        if (not need and not r.window_open and outdoor_fresh and r.precip_forecast_at is not None
                and 0 < r.precip_forecast_at - r.timestamp <= p.pre_vent_window_sec
                and r.window_changed_at < r.precip_forecast_at - p.pre_vent_window_sec
                and pm <= p.pm_split_ugm3 and r.co2_ppm > p.pre_vent_min_ppm):
            duration = p.pre_vent_open_sec
            if r.outdoor_temp_c <= 0 or r.outdoor_temp_c >= 33:
                duration = max(10, duration // 2)
            self.pending_duration, self.pending_at = duration, r.timestamp
            return self._result("OPEN", "PRE_VENTILATION_BEFORE_PRECIPITATION", r,
                                start_at=iso(r.timestamp), duration_sec=duration,
                                precip_forecast_at=iso(r.precip_forecast_at))
        if not need:
            return self._result("HOLD", "CO2_BELOW_THRESHOLD" if closed_ready else "MEASURED_RULE_FALLBACK", r)
        if not outdoor_fresh:
            return self._result("CLOSE" if r.window_open else "HOLD", "OUTDOOR_DATA_STALE", r)
        # Scheduled duration is intentionally null until opening is actually due.
        if not r.window_open and r.co2_ppm < p.threshold_ppm and confirmed:
            eta = forecast.get("threshold_eta_sec")
            if eta is None:
                return self._result("HOLD", "NO_THRESHOLD_CROSSING", r)
            if eta > p.lead_sec:
                return self._result("SCHEDULED", "PREDICTED_THRESHOLD_CROSSING", r,
                                    start_at=iso(r.timestamp + eta - p.lead_sec),
                                    duration_status="RECALCULATE_AT_OPEN")
        estimate = forecast.get("target_eta_sec") if opened_ready else None
        method = "LEARNED_OPEN_CURVE" if opened_ready else "PHYSICS_FALLBACK"
        if not opened_ready:
            estimate = physics_duration(r.co2_ppm, r.outdoor_co2_ppm, p.target_ppm,
                                        p.fallback_ach, p.fallback_source_ppm_sec)
        warning = estimate is None or estimate > p.max_open_sec
        duration = p.max_open_sec if estimate is None else min(p.max_open_sec, max(10, math.ceil(estimate)))
        if pm > p.pm_close_ugm3:
            duration = min(duration, p.pm_exception_open_sec)
            reason = "CO2_2000_PM_EXCEPTION"
        elif pm > p.pm_split_ugm3:
            duration = min(duration, p.pm_split_open_sec)
            reason = "SPLIT_VENTILATION"
        else:
            reason = "VENTILATION_REQUIRED"
        if r.outdoor_temp_c <= 0 or r.outdoor_temp_c >= 33:
            duration = max(10, duration // 2)
        if r.window_open:
            if self.open_origin != r.window_changed_at:
                # Prefer the pre-opening approved budget, expiring after 30 s.
                budget = (self.pending_duration if self.pending_at is not None and
                          0 <= r.window_changed_at - self.pending_at <= 30 else duration)
                self.open_deadline = r.window_changed_at + budget
                self.open_origin = r.window_changed_at
                self.pending_duration = self.pending_at = None
            # Replanning may shorten a deadline; it cannot extend the initial budget.
            self.open_deadline = min(self.open_deadline, r.timestamp + duration,
                                     r.window_changed_at + p.max_open_sec)
            # New PM/temperature restrictions limit the whole opening episode.
            environmental_cap = (p.pm_exception_open_sec if pm > p.pm_close_ugm3
                                 else p.pm_split_open_sec if pm > p.pm_split_ugm3 else p.max_open_sec)
            if r.outdoor_temp_c <= 0 or r.outdoor_temp_c >= 33:
                environmental_cap = max(10, environmental_cap // 2)
            self.open_deadline = min(self.open_deadline, r.window_changed_at + environmental_cap)
            if r.timestamp >= self.open_deadline:
                return self._result("CLOSE", "OPEN_BUDGET_FINISHED", r, warning=warning)
            return self._result("KEEP_OPEN", reason, r, remaining_sec=math.ceil(self.open_deadline - r.timestamp),
                                duration_method=method, target_may_not_be_reached=warning)
        self.pending_duration, self.pending_at = duration, r.timestamp
        return self._result("OPEN", reason, r, start_at=iso(r.timestamp), duration_sec=duration,
                            duration_method=method, target_may_not_be_reached=warning)


def event_metrics(model, rows, mode):
    """Crossing times against the dense 10-second trace, on complete episodes only."""
    horizon = HORIZONS[mode][-1]
    count = horizon // SAMPLE_SECONDS
    target, direction = (1000, "up") if mode == "closed" else (800, "down")
    truth_events = predicted_events = hits = complete = 0
    errors = []
    for values in group_runs(rows).values():
        for i in range(30, len(values) - count):
            if i % 6 and values[i].window_open == values[i-1].window_open:
                continue
            future = values[i:i+count+1]
            if any(r.window_open != (mode == "open") for r in future[:-1]):
                continue
            if any(abs(b.timestamp-a.timestamp-SAMPLE_SECONDS) > .01 for a,b in zip(values[i-30:i+count], values[i-29:i+count+1])):
                continue
            initial = values[i].co2_ppm
            if (mode == "closed" and initial >= target) or (mode == "open" and initial <= target):
                continue
            actual = crossing_time(initial, list(range(10, horizon+1, 10)),
                                   [r.co2_ppm for r in future[1:]], target, direction)
            means = np.maximum(values[i].outdoor_co2_ppm, initial + model.predict(features(values[i-30:i+1]))[0] * 1000)
            predicted = crossing_time(initial, HORIZONS[mode], means, target, direction)
            complete += 1
            truth_events += actual is not None
            predicted_events += predicted is not None
            if actual is not None and predicted is not None:
                hits += 1
                errors.append(abs(actual-predicted))
    return {"complete_observation_windows": complete, "actual_crossings": truth_events,
            "predicted_crossings": predicted_events, "matched_crossings": hits,
            "missed_crossings": truth_events-hits, "false_crossings": predicted_events-hits,
            "crossing_time_mae_sec_on_matched_events": float(np.mean(errors)) if errors else None,
            "note": "Only uninterrupted full-horizon windows; incomplete/censored windows excluded. Timing MAE alone excludes missed events; inspect counts too."}

def score(model, data, mode):
    if model == "persistence":
        prediction = np.zeros_like(data.y)
    elif model == "trend":
        prediction = data.trend[:, None] * np.array(HORIZONS[mode])[None, :] / 1000
    else:
        prediction = model.predict(data.x)
    errors = mae_by_horizon(prediction, data.y, data.mask)
    return {"mean_horizon_mae_ppm": float(np.nanmean(errors)),
            "mae_ppm": {str(h): float(v) if np.isfinite(v) else None for h, v in zip(HORIZONS[mode], errors)},
            "observed_target_counts": {str(h): int(v) for h, v in zip(HORIZONS[mode], data.mask.sum(axis=0))}}

def train(rows, output, epochs=220, include_mlp=True):
    rows = [Reading.parse(r.to_dict() if isinstance(r, Reading) else r) for r in rows]
    validate_series(rows, grouped=True)
    grouped = group_runs(rows)
    runs = sorted(grouped, key=lambda run: grouped[run][0].timestamp)
    if len(runs) < 9:
        raise ValueError("need at least 9 independent experiment runs; split is chronological by run")
    a, b = int(len(runs) * .6), int(len(runs) * .8)
    split_ids = {"train": runs[:a], "validation": runs[a:b], "test": runs[b:]}
    subsets = {name: [row for run in ids for row in grouped[run]] for name, ids in split_ids.items()}
    sources = sorted({r.source for r in rows})
    source = "MEASURED" if sources == ["MEASURED"] else "SYNTHETIC_OR_MIXED"
    report = {"evaluation_scope": source, "row_count": len(rows), "split_runs": split_ids,
              "feature_schema": FEATURE_SCHEMA, "feature_count": len(FEATURE_NAMES),
              "prediction_target": "indoor_co2_ppm",
              "selection": "validation mean of per-horizon MAE; test never selects the model",
              "limitations": ["Synthetic scores are not measured-world accuracy.",
                              "No automatic motor or cloud deployment.",
                              "Missing future targets after action changes are censored, not labelled as 600 seconds.",
                              "PM/occupancy features do not guarantee improved measured-world CO2 forecasts.",
                              "Future occupant arrivals/departures are not forecast."],
              "models": {}}
    models, bands = {}, {}
    start = time.perf_counter()
    for mode in HORIZONS:
        sets = {name: make_dataset(values, mode) for name, values in subsets.items()}
        for name, d in sets.items():
            if np.min(d.mask.sum(axis=0)) < 3:
                raise ValueError(f"{name}/{mode}: insufficient observed targets at some horizons")
        candidates = {f"ridge_alpha_{alpha}": Regressor("ridge", alpha=alpha) for alpha in (1, 10, 100)}
        if include_mlp:
            candidates["temporal_mlp_48"] = Regressor("mlp")
        validation_scores = {}
        for name, candidate in candidates.items():
            candidate.fit(sets["train"], sets["validation"], epochs=epochs)
            validation_scores[name] = score(candidate, sets["validation"], mode)
            print(f"{mode}/{name}: validation MAE {validation_scores[name]['mean_horizon_mae_ppm']:.1f} ppm", flush=True)
        selected = min(validation_scores, key=lambda key: validation_scores[key]["mean_horizon_mae_ppm"])
        models[mode] = candidates[selected]
        v = sets["validation"]
        residual = np.abs(models[mode].predict(v.x) - v.y) * 1000
        bands[mode] = [float(np.quantile(residual[v.mask[:, j], j], .9)) for j in range(v.y.shape[1])]
        test = sets["test"]
        test_results = {name: score(model, test, mode) for name, model in
                        {"persistence": "persistence", "linear_trend": "trend", **candidates}.items()}
        report["models"][mode] = {"selected": selected, "validation": validation_scores, "test": test_results,
                                  "selected_test_event_metrics": event_metrics(models[mode], subsets["test"], mode),
                                  "validation_abs_error_p90_ppm": bands[mode],
                                  "error_band_note": "Empirical validation residual band; not a guaranteed confidence interval.",
                                  "windows": {name: len(d.x) for name, d in sets.items()}}
    report["training_seconds"] = round(time.perf_counter() - start, 3)
    version = datetime.now(timezone.utc).strftime("yeoreojo-%Y%m%dT%H%M%SZ")
    metadata = {"model_version": version, "training_source": source, "sources": sources,
                "sample_seconds": SAMPLE_SECONDS, "history_seconds": HISTORY_SECONDS,
                "feature_schema": FEATURE_SCHEMA, "validation_abs_error_p90_ppm": bands,
                "split_runs": split_ids,
                "assumption": "The chosen future window state and outdoor conditions remain constant. Future occupancy changes are not supplied or forecast; predictions update from observed occupancy.",
                "deployment_status": "EXPERIMENTAL"}
    metadata["evaluation"] = report
    save_bundle(output, models, metadata)
    return report


def evolve(co2, outdoor_co2, source_ppm_sec, ach, seconds):
    k = ach / 3600
    equilibrium = outdoor_co2 + source_ppm_sec / k
    return equilibrium + (co2 - equilibrium) * math.exp(-k * seconds)

def generate_runs(count=48, seed=2026):
    """Independent randomised experiments, including non-reaching open episodes.

    The open command lasts 600 s. Long targets exist only at the opening origin;
    shorter observed targets remain usable later in the same episode.
    """
    rng = np.random.default_rng(seed)
    rows = []
    for run in range(count):
        start = 1767225600 + run * 86400
        out_co2 = rng.uniform(390, 460)
        out_temp = rng.uniform(-4, 36)
        temp = rng.uniform(19, 28)
        humidity = rng.uniform(30, 70)
        co2 = rng.uniform(450, 950)
        # Demonstration assumptions, not calibrated room/person parameters.
        occupants = int(rng.integers(0, 9))
        next_occupancy_change = int(rng.integers(60, 151))
        per_person_source = rng.uniform(.08, .14)
        background_source = rng.uniform(.01, .05)
        # The same box geometry; changing thermal gradient changes exchange.
        ach_open = 11 + .7 * abs(temp - out_temp)
        ach_closed = .4
        changed_at, was_open = start, False
        pm = float(rng.choice([10, 25, 50, 90]))
        indoor_pm = rng.uniform(3, 100)
        dust_source = rng.uniform(.002, .06)
        phase_offset = rng.uniform(0, 6)
        for index in range(720):
            ts = start + index * SAMPLE_SECONDS
            if index == next_occupancy_change:
                occupants = int(rng.integers(0, 9))
                next_occupancy_change += int(rng.integers(60, 151))
            phase = index % 240
            is_open = phase >= 180  # 30 min closed + 10 min open, three repeats
            if is_open != was_open:
                changed_at = ts
            rows.append(Reading(
                timestamp=ts, run_id=f"synthetic-{run:03d}",
                co2_ppm=round(co2 + rng.normal(0, 3), 3), temp_c=round(temp, 3),
                humidity_pct=round(humidity, 3),
                indoor_pm25_ugm3=round(max(0, indoor_pm + rng.normal(0, .5)), 3),
                occupancy_count=occupants, outdoor_co2_ppm=round(out_co2, 3),
                outdoor_temp_c=round(out_temp, 3), outdoor_pm25_ugm3=pm,
                window_open=is_open, window_changed_at=changed_at, outdoor_observed_at=ts,
                source="SYNTHETIC", outdoor_source="SCENARIO"))
            emission = background_source + per_person_source * occupants * (1 + .12 * math.sin(index / 100 + phase_offset))
            ach = ach_open if is_open else ach_closed
            co2 = evolve(co2, out_co2, emission, ach, SAMPLE_SECONDS)
            # Separate PM mixing/deposition process: PM does not create CO2.
            removal_ach = ach + .6
            effective_outdoor_pm = pm * .85 * ach / removal_ach
            indoor_pm = evolve(indoor_pm, effective_outdoor_pm, dust_source + .001 * occupants,
                               removal_ach, SAMPLE_SECONDS)
            was_open = is_open
    return rows


class VentilationAI:
    """센서·클라우드 통합 진입점. 장치 하나마다 인스턴스를 하나 유지한다.

    update(reading) -> JSON 직렬화 가능한 측정/예측/권고 묶음.
    입력은 '관측된 창문 상태'여야 하며 OPEN 권고를 받은 것만으로 바꾸지 않는다.
    모터·MQTT·AWS·파일 저장은 호출자에서 담당한다. 이 클래스는 I/O를 실행하지 않는다.
    """
    def __init__(self, model_path=None, device_id="lab-01", policy=None, allow_synthetic=False):
        if not isinstance(device_id, str) or not device_id.strip():
            raise ValueError("device_id must be nonempty")
        self.device_id = device_id
        self.policy = policy or Policy()
        self._lock = threading.RLock()
        self._history = deque(maxlen=HISTORY_SECONDS // SAMPLE_SECONDS + 1)
        self._last_result = None
        self._fill_counts = {name: 0 for name in FILLABLE_FIELDS}
        self.controller = Controller(self.policy, allow_synthetic_model=allow_synthetic)
        path = Path(model_path) if model_path else Path(__file__).with_name("model.npz")
        self.predictor = Predictor(path, self.policy.threshold_ppm, self.policy.target_ppm, self.policy.max_open_sec)

    @property
    def metadata(self):
        """클라우드에서 기록할 모델 버전/학습 출처/평가 정보의 복사본."""
        with self._lock:
            return copy.deepcopy(self.predictor.metadata)

    def predict(self, history, now=None):
        """과거 기록을 한 번에 입력하는 상태 없는 예측. 실시간 now 기본값은 현재 UTC."""
        with self._lock:
            return self.predictor.forecast(history, now=now)

    def update(self, reading, now=None):
        """10초마다 관측 기록 하나를 전달한다. 잘못된 입력은 상태 변경 전에 거부한다.

        합성 모델의 권고 활용은 allow_synthetic=True인 실험 모드에서만 허용한다.
        센서가 끊겼다면 호출자는 check_health() 또는 하드웨어 watchdog을 실행해야 한다.
        """
        with self._lock:
            raw, filled = self._fill_missing(reading.to_dict() if isinstance(reading, Reading) else reading)
        row = Reading.parse(raw)
        current = time.time() if now is None else timestamp(now)
        if not -2 <= current - row.timestamp <= 30:
            raise ValueError("STALE_OR_FUTURE_READING")
        with self._lock:
            self._commit_fill_counts(filled)
            if self._history:
                previous = self._history[-1]
                if row.timestamp < previous.timestamp:
                    raise ValueError("OUT_OF_ORDER_READING")
                if row.timestamp == previous.timestamp:
                    if row != previous:
                        raise ValueError("CONFLICTING_DUPLICATE_READING")
                    if self._last_result is not None:
                        result = copy.deepcopy(self._last_result)
                        health = self.check_health(current)
                        if health is not None:
                            result["recommendation"] = health
                        return result
                else:
                    if row.run_id == previous.run_id:
                        validate_series([previous, row])
                    if row.run_id != previous.run_id or abs(row.timestamp - previous.timestamp - SAMPLE_SECONDS) > .01:
                        self._history.clear()
                        self.controller.streak = 0
                        self.controller.last_minute = None
                    self._history.append(row)
            else:
                self._history.append(row)
            forecast = self.predictor.forecast(list(self._history), now=current)
            decision = self.controller.decide(row, forecast, now=current)
            result = {"schema_version": TELEMETRY_SCHEMA_VERSION, "device_id": self.device_id,
                      "event_id": f"{self.device_id}:{iso(row.timestamp)}",
                      "observed_at": iso(row.timestamp), "recommendation_expires_at": iso(row.timestamp + 30),
                      "model_version": self.predictor.metadata["model_version"],
                      "model_training_source": self.predictor.metadata["training_source"],
                      "telemetry": row.to_dict(), "filled_fields": filled,
                      "prediction": forecast, "recommendation": decision,
                      "actuator_command_sent": False}
            self._last_result = copy.deepcopy(result)
            return result

    def _fill_missing(self, raw):
        """센서가 한 번 값을 못 읽은 항목(None, 빈 문자열, NaN)을 직전 측정값으로 채운다.

        같은 회차의 바로 앞(10초 전) 기록이 있을 때만, 항목마다 최대 MAX_FILL_READINGS회 연속.
        채운 항목 이름 목록을 함께 돌려주며, 결과의 filled_fields로 클라우드에 기록된다.
        조건을 벗어나면 채우지 않고 그대로 두어 Reading.parse가 거부하게 한다.
        """
        if not isinstance(raw, dict):
            return raw, []
        missing = [name for name in FILLABLE_FIELDS if _is_missing(raw.get(name, None))]
        if not missing or not self._history:
            return raw, []
        previous = self._history[-1]
        try:
            ts = timestamp(raw.get("timestamp"))
        except (ValueError, TypeError):
            return raw, []
        if raw.get("run_id") != previous.run_id or abs(ts - previous.timestamp - SAMPLE_SECONDS) > .01:
            return raw, []
        if any(self._fill_counts[name] >= MAX_FILL_READINGS for name in missing):
            return raw, []
        raw = dict(raw)
        for name in missing:
            raw[name] = getattr(previous, name)
        return raw, missing

    def _commit_fill_counts(self, filled):
        for name in FILLABLE_FIELDS:
            self._fill_counts[name] = self._fill_counts[name] + 1 if name in filled else 0

    def check_health(self, now=None):
        """센서 읽기가 없는 동안에도 호출한다. 문제가 없으면 None을 반환한다.

        CLOSE도 권고일 뿐 실제 모터를 작동시키지 않는다. 모터 자체의 600초 제한은
        AI 프로세스 중단에도 작동하도록 별도 구현해야 한다.
        """
        current = time.time() if now is None else timestamp(now)
        with self._lock:
            if not self._history:
                return {"action": "HOLD", "reason_codes": ["NO_READING"]}
            row = self._history[-1]
            reason = None
            if row.window_open and current - row.window_changed_at >= self.policy.max_open_sec:
                reason = "MAXIMUM_OPEN_TIME"
            elif row.window_open and self.controller.open_deadline is not None and current >= self.controller.open_deadline:
                reason = "OPEN_BUDGET_FINISHED"
            elif not -2 <= current - row.timestamp <= 30:
                reason = "STALE_OR_FUTURE_READING"
            if reason:
                self.controller.streak = 0
                self.controller.last_minute = None
                return {"action": "CLOSE" if row.window_open else "HOLD", "reason_codes": [reason]}
            return None

    def state_dict(self):
        """재부팅 복구용 상태. 호출자가 로컬 파일/SQLite에 저장한다."""
        with self._lock:
            control = {k: v for k, v in vars(self.controller).items()
                       if k not in {"policy", "allow_synthetic_model"}}
            return copy.deepcopy({"schema_version": TELEMETRY_SCHEMA_VERSION, "device_id": self.device_id,
                                  "allow_synthetic": self.controller.allow_synthetic_model,
                                  "model_version": self.predictor.metadata["model_version"],
                                  "policy": asdict(self.policy), "history": [r.to_dict() for r in self._history],
                                  "controller": control, "last_result": self._last_result})

    def load_state_dict(self, state):
        """동일 장치의 신뢰할 수 있는 로컬 상태만 복원한다. 외부 명령 입력으로 사용하지 않는다."""
        state = copy.deepcopy(state)
        if (state.get("schema_version") != TELEMETRY_SCHEMA_VERSION or state.get("device_id") != self.device_id
                or state.get("policy") != asdict(self.policy)
                or state.get("allow_synthetic") != self.controller.allow_synthetic_model):
            raise ValueError("state schema/device/policy mismatch")
        rows = [Reading.parse(r) for r in state["history"]]
        if len(rows) > self._history.maxlen:
            raise ValueError("state history too long")
        if rows:
            validate_series(rows, regular=True)
        control = state["controller"]
        expected = set(vars(self.controller)) - {"policy", "allow_synthetic_model"}
        if set(control) != expected or not isinstance(control["protection"], bool):
            raise ValueError("invalid controller state")
        for k, value in control.items():
            if k not in {"protection", "last_decision"} and value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError("non-finite controller state")
        if not isinstance(control["streak"], int) or control["streak"] < 0:
            raise ValueError("invalid confirmation count")
        if control["open_deadline"] is not None:
            if control["open_origin"] is None or control["open_deadline"] > control["open_origin"] + self.policy.max_open_sec:
                raise ValueError("invalid open deadline")
        if control["pending_duration"] is not None and not 10 <= control["pending_duration"] <= self.policy.max_open_sec:
            raise ValueError("invalid pending duration")
        if control["last_ts"] is not None and (not rows or control["last_ts"] != rows[-1].timestamp):
            raise ValueError("controller/history timestamp mismatch")
        last_result = state["last_result"]
        if last_result is not None and (not rows or last_result.get("device_id") != self.device_id
                                       or last_result.get("telemetry") != rows[-1].to_dict()):
            raise ValueError("invalid cached result")
        with self._lock:
            self._history = deque(rows, maxlen=self._history.maxlen)
            vars(self.controller).update(control)
            self._last_result = last_result
            if state["model_version"] != self.predictor.metadata["model_version"]:
                self._reset_prediction_confirmation()

    def _reset_prediction_confirmation(self):
        self.controller.streak = 0
        self.controller.last_minute = None
        self.controller.high_since = None
        self.controller.high_last = None
        self.controller.last_ts = None
        self.controller.last_decision = None
        self._last_result = None

    def reload_model(self, model_path):
        """클라우드 코드가 인증·다운로드한 후보 모델을 검증한 후 원자적으로 교체한다.

        후보가 잘못되면 기존 모델을 유지한다. 개방 시간 제한과 보호 상태는 보존한다.
        """
        candidate = Predictor(model_path, self.policy.threshold_ppm, self.policy.target_ppm, self.policy.max_open_sec)
        with self._lock:
            self.predictor = candidate
            self._reset_prediction_confirmation()
        return self.metadata["model_version"]


def _main():
    parser = argparse.ArgumentParser(description="열어조 단일 파일 AI 모델")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("demo", "info", "predict", "train"):
        child = sub.add_parser(command)
        child.add_argument("--model", default=str(Path(__file__).with_name("model.npz")))
        if command in {"predict", "train"}:
            child.add_argument("--csv", required=True)
        if command == "train":
            child.add_argument("--epochs", type=int, default=220)
            child.add_argument("--report", help="선택 사항: 평가 JSON을 별도 파일로 저장")
    simulator = sub.add_parser("simulate")
    simulator.add_argument("--output", default="synthetic.csv")
    simulator.add_argument("--runs", type=int, default=48)
    args = parser.parse_args()
    if args.command == "simulate":
        if args.runs < 1:
            parser.error("--runs must be positive")
        rows = generate_runs(args.runs)
        save_csv(args.output, rows)
        print(f"SYNTHETIC: {len(rows)} readings -> {args.output}")
        return
    if args.command == "train":
        if args.epochs < 1:
            parser.error("--epochs must be positive")
        result = train(load_csv(args.csv), args.model, epochs=args.epochs)
        if args.report:
            Path(args.report).write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    elif args.command == "info":
        _, result = load_bundle(args.model)
    else:
        ai = VentilationAI(args.model, allow_synthetic=args.command == "demo")
        if args.command == "demo":
            rows = generate_runs(1, seed=2070)[100:161]
        else:
            rows = list(group_runs(load_csv(args.csv)).values())[-1]
        for row in rows:
            result = ai.update(row, now=row.timestamp)
        result["execution_mode"] = "SYNTHETIC_DEMO" if args.command == "demo" else "OFFLINE_REPLAY"
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    _main()
