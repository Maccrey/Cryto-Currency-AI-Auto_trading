"""Data-only interchange for one market's active neural regressor."""
from __future__ import annotations

from dataclasses import asdict
from io import BytesIO
import json
import math
from pathlib import Path
import time
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED
import zlib

import numpy as np

from app.ai.data import STEP, HORIZON, LOOKBACK
from app.ai.context import COLUMNS
from app.ai.model import (DIRECT_VERSION, LEGACY_VERSION, Network, PREVIOUS_VERSION, QUOTED_VERSION,
                          REFLECTION_VERSION, SUPPORTED, VERSION)
from app.ai.price import PRICE_FEATURES, readout

MAX_FILE = 128 * 1024
FORMAT = "orbit-net-1"
FEATURES = ["log_return_1", "log_return_3", "log_return_12", "log_return_48",
            "volatility_12", "volatility_47", "range_12", "location_12",
            "high_breakout", "low_breakout", "turnover_1_12", "turnover_3_48",
            "return_to_volatility", "up_ratio_12"]
SPEC = dict(format=FORMAT, version=VERSION, step=STEP, lookback=LOOKBACK, horizon=HORIZON, features=FEATURES)


def assumptions(limits, version=VERSION):
    keys = {"fee", "spread", "slippage", "stop"}
    if version != LEGACY_VERSION:
        keys.add("edge")
    return {k: v for k, v in asdict(limits).items() if k in keys}


def dump_model(model, market, limits, cutoff, created):
    if model is None:
        raise ValueError("학습과 적용이 끝난 뒤 다운로드할 수 있습니다.")
    obj = dict(**SPEC, market=market, cutoff=cutoff, created=created, assumptions=assumptions(limits),
               network=json.loads(model.dumps()), zero_prediction=float(model.predict(np.zeros(14))))
    if model.price_head is None:
        obj["version"] = PREVIOUS_VERSION
    else:
        if model.trust is None:
            obj["version"] = DIRECT_VERSION
        elif model.quote_rule is None:
            obj["version"] = REFLECTION_VERSION
        elif model.touch_head is None:
            obj["version"] = QUOTED_VERSION
        else:
            obj["context_features"] = list(COLUMNS)
        obj["price_features"] = list(PRICE_FEATURES)
        obj["zero_price_move"] = float(readout(model.price_head, model.activations(np.zeros(14))[1],
                                               np.zeros(len(PRICE_FEATURES))))
    return json.dumps(obj, allow_nan=False, separators=(",", ":")).encode()


def package(model):
    data = BytesIO()
    with ZipFile(data, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("model.json", model)
        root = Path(__file__).parent
        prompt = (root/"PROMPT.md").read_text(encoding="utf-8")
        archive.writestr("PROMPT.md", prompt.replace("# INCLUDE_READOUTS",
                                                    (root/"readouts.py").read_text(encoding="utf-8")))
    return data.getvalue()


def _unpack(data):
    if not 0 < len(data) <= MAX_FILE:
        raise ValueError
    if data.startswith(b"PK"):
        with ZipFile(BytesIO(data)) as archive:
            if sorted(archive.namelist()) != ["PROMPT.md", "model.json"]:
                raise ValueError
            for item in archive.infolist():
                if (item.file_size > MAX_FILE or item.flag_bits & 1
                        or item.compress_type not in (ZIP_DEFLATED, ZIP_STORED)):
                    raise ValueError
            # Do not extract any files or process the uploaded markdown.
            with archive.open("model.json") as source:
                data = source.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError
    return json.loads(data.decode("utf-8"))


def load_model(data, market, limits):
    try:
        obj = _unpack(data)
        if not isinstance(obj, dict) or obj.get("version") not in SUPPORTED:
            raise ValueError
        if any(obj.get(k) != v for k, v in SPEC.items() if k != "version"):
            raise ValueError
        cutoff, created = obj["cutoff"], obj["created"]
        now = time.time()
        if (type(cutoff) is not int or cutoff % STEP or not 0 < cutoff <= now - STEP
                or type(created) not in (int, float) or not cutoff <= created <= now):
            raise ValueError
        fields = obj["network"]
        required = {"mean", "scale", "weights", "bias", "output", "intercept"}
        if obj["version"] != LEGACY_VERSION:
            required.update(("breakout_adjustment", "forecast_scale", "neutral"))
        if obj["version"] == VERSION:
            if obj.get("context_features") != list(COLUMNS):
                raise ValueError
            required.add("touch_head")
            if isinstance(fields, dict) and "touch_enabled" in fields:
                required.add("touch_enabled")
            if isinstance(fields, dict) and "balance_head" in fields:
                required.add("balance_head")
        if obj["version"] in (QUOTED_VERSION, VERSION):
            required.add("quote_rule")
            if isinstance(fields, dict) and "direction_head" in fields:
                required.add("direction_head")
        if obj["version"] in (REFLECTION_VERSION, QUOTED_VERSION, VERSION):
            required.add("trust")
        if obj["version"] in (DIRECT_VERSION, REFLECTION_VERSION, QUOTED_VERSION, VERSION):
            required.add("price_head")
            if obj.get("price_features") != list(PRICE_FEATURES) or type(obj.get("zero_price_move")) not in (int, float):
                raise ValueError
        if (not isinstance(fields, dict)
                or set(fields) != required
                or type(obj["zero_prediction"]) not in (int, float)):
            raise ValueError
        for value in fields.values():
            if np.asarray(value).dtype.kind not in "iuf":
                raise ValueError
        model = Network.loads(json.dumps(fields, allow_nan=False))
        if (model.breakout_adjustment > limits.stop or np.min(model.scale) < 1e-12
                or ((model.forecast_scale != 1. or model.trust is not None)
                    and not math.isclose(model.neutral, limits.factor - 1))
                or any(np.max(np.abs(a)) > 1e6 for a in vars(model).values() if a is not None)
                or not math.isclose(float(model.predict(np.zeros(14))), obj["zero_prediction"], abs_tol=1e-12)):
            raise ValueError
        if model.price_head is not None:
            check = readout(model.price_head, model.activations(np.zeros(14))[1], np.zeros(len(PRICE_FEATURES)))
            if not math.isclose(check, obj["zero_price_move"], abs_tol=1e-12):
                raise ValueError
    except (BadZipFile, zlib.error, RuntimeError, EOFError, TypeError, ValueError, OverflowError, KeyError):
        raise ValueError("모델 형식, 버전, 학습 시각 또는 가중치를 확인하세요.") from None
    if obj.get("market") != market:
        raise ValueError("선택한 거래쌍과 모델의 거래쌍이 다릅니다.")
    if obj.get("assumptions") != assumptions(limits, obj["version"]):
        raise ValueError("모델의 거래 비용, 손절 또는 최소 예상 순수익률이 현재 설정과 다릅니다.")
    # No imported performance or account metrics are trusted.
    return model, dict(cutoff=cutoff, version=obj["version"], limits=asdict(limits), imported=True), created
