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
from app.ai.model import Network, VERSION

MAX_FILE = 128 * 1024
FORMAT = "orbit-net-1"
FEATURES = ["log_return_1", "log_return_3", "log_return_12", "log_return_48",
            "volatility_12", "volatility_47", "range_12", "location_12",
            "high_breakout", "low_breakout", "turnover_1_12", "turnover_3_48",
            "return_to_volatility", "up_ratio_12"]
SPEC = dict(format=FORMAT, version=VERSION, step=STEP, lookback=LOOKBACK, horizon=HORIZON, features=FEATURES)


def assumptions(limits):
    return {k: v for k, v in asdict(limits).items() if k in {"fee", "spread", "slippage", "stop"}}


def dump_model(model, market, limits, cutoff, created):
    if model is None:
        raise ValueError("학습과 적용이 끝난 뒤 다운로드할 수 있습니다.")
    return json.dumps(dict(**SPEC, market=market, cutoff=cutoff, created=created,
                           assumptions=assumptions(limits), network=json.loads(model.dumps()),
                           zero_prediction=float(model.predict(np.zeros(14)))),
                      allow_nan=False, separators=(",", ":")).encode()


def package(model):
    data = BytesIO()
    with ZipFile(data, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("model.json", model)
        archive.writestr("PROMPT.md", Path(__file__).with_name("PROMPT.md").read_bytes())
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
        if not isinstance(obj, dict) or any(obj.get(k) != v for k, v in SPEC.items()):
            raise ValueError
        cutoff, created = obj["cutoff"], obj["created"]
        now = time.time()
        if (type(cutoff) is not int or cutoff % STEP or not 0 < cutoff <= now - STEP
                or type(created) not in (int, float) or not cutoff <= created <= now):
            raise ValueError
        fields = obj["network"]
        if (not isinstance(fields, dict)
                or set(fields) != {"mean", "scale", "weights", "bias", "output", "intercept"}
                or type(obj["zero_prediction"]) not in (int, float)):
            raise ValueError
        for value in fields.values():
            if np.asarray(value).dtype.kind not in "iuf":
                raise ValueError
        model = Network.loads(json.dumps(fields, allow_nan=False))
        if (np.min(model.scale) < 1e-12 or any(np.max(np.abs(a)) > 1e6 for a in vars(model).values())
                or not math.isclose(float(model.predict(np.zeros(14))), obj["zero_prediction"], abs_tol=1e-12)):
            raise ValueError
    except (BadZipFile, zlib.error, RuntimeError, EOFError, TypeError, ValueError, OverflowError, KeyError):
        raise ValueError("모델 형식, 버전, 학습 시각 또는 가중치를 확인하세요.") from None
    if obj.get("market") != market:
        raise ValueError("선택한 거래쌍과 모델의 거래쌍이 다릅니다.")
    if obj.get("assumptions") != assumptions(limits):
        raise ValueError("모델의 수수료, 스프레드, 슬리피지 또는 손절 기준이 현재 설정과 다릅니다.")
    # No imported performance or account metrics are trusted.
    return model, dict(cutoff=cutoff, version=VERSION, limits=asdict(limits), imported=True), created
