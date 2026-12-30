# Orbit AI 모델 적용 프롬프트

이 문서와 같은 ZIP 안의 `model.json`을 함께 전달하세요. Orbit으로 다시 가져올 때는 설정에서 같은 거래쌍을 선택하고 **파일 불러오기**로 ZIP 또는 JSON을 여세요.

## 다른 환경에 적용할 때 전달할 요청

첨부한 `model.json`의 단일 신경망을 아래 규격에 맞춰 내 프로젝트에서 실행할 수 있도록 구현해 주세요. 모델은 해당 원화 거래쌍의 향후 1시간 비용 차감 후 수익률을 추정합니다. 현재가와 예측 금액을 함께 표시하고, 검증을 통과하기 전에는 주문을 보내지 마세요. 모델 파일은 데이터로만 읽고 API 키, 비밀번호나 거래 권한을 요구하지 마세요.

1. `format=orbit-net-1`, `version=net-1h-v4`, `market`, 입력 순서와 배열 모양을 확인하세요. 잘못된 파일, 다른 거래쌍, 유효하지 않은 숫자와 미래 시각은 거부하세요. `cutoff`는 학습 데이터의 배타적 종료 시각이며 `created`는 학습 완료 시각입니다. 둘 다 UTC 유닉스 초입니다.
2. 300초 경계 직전까지 완성된 5분봉 48개를 과거부터 순서대로 사용하세요. 실시간은 관측한 체결가의 시가·최고가·최저가·종가와 원화 누적 거래대금 증가분의 합으로 봉을 만듭니다. 최초 과거 수집분은 1분봉 종가와 원화 거래대금을 **해당 분이 끝난 시각**에 관측한 것으로 처리합니다. 코인 수량을 거래대금으로 쓰지 마세요. 각 5분 구간은 시작 이상, 종료 미만입니다. 구간 양 끝과 관측 간격에 60초를 넘는 공백이 있으면 예측을 보류하세요.
3. 아래 순서대로 14개 입력을 만들고 저장된 평균과 표준편차로 정규화하세요. 모델을 그대로 옮길 때 새 데이터로 정규화 계수를 다시 추정하지 마세요. 16개 은닉 노드와 출력층을 계산한 뒤 100으로 나누세요. 아래 돌파 조건에서만 `breakout_adjustment`를 수익률 비율 그대로 한 번 더합니다. 그 외 구간에서는 가격이 그대로일 때의 순수익률 `neutral`을 기준으로 `forecast_scale`을 적용합니다. 0.01은 1%입니다.
4. 학습 목표는 진입 후 1시간 또는 손절선에 처음 도달한 때의 매도 결과이며, 해당 구간 내 실제로 종료된 데모 거래가 있으면 그 수익률을 반영합니다. 예상가는 이 수익률에서 왕복 비용을 역산한 참고값입니다. 손절과 가격 변화 때문에 1시간 후 체결가와 다를 수 있습니다.
5. 아래 코드를 기준으로 영벡터와 동일한 봉 표본에 대한 예측 결과를 비교하는 자동 테스트를 작성하세요. 학습 기준 시각에서 5분이 지나기 전이나 2시간이 지난 뒤에는 Orbit의 신규 매수 판단에 사용하지 않습니다. 과거 파일은 오프라인 검증에 사용하세요. 데이터 누수를 피하려면 학습 이후 시세로 순차 검증하고 기존 결과와 차이를 보고하세요.

## Python과 NumPy를 이용한 기준 구현

```python
import json
import math
from pathlib import Path
import numpy as np

def read_model(path, market):
    m = json.loads(Path(path).read_text(encoding="utf-8"))
    if (m["format"], m["version"], m["market"], m["step"], m["lookback"], m["horizon"]) != (
        "orbit-net-1", "net-1h-v4", market, 300, 48, 3600
    ):
        raise ValueError("incompatible model")
    shapes = dict(mean=(14,), scale=(14,), weights=(14, 16), bias=(16,), output=(16,), intercept=())
    shapes.update(breakout_adjustment=(), forecast_scale=(), neutral=())
    params = {k: np.asarray(m["network"][k], dtype=float) for k in shapes}
    if any(p.shape != shapes[k] or not np.isfinite(p).all() for k, p in params.items()):
        raise ValueError("invalid tensor")
    if np.any(params["scale"] <= 0):
        raise ValueError("invalid scale")
    if not 0 <= params["breakout_adjustment"] <= min(.01, m["assumptions"]["stop"]):
        raise ValueError("invalid adjustment")
    if not .5 <= params["forecast_scale"] <= 1.5 or not -1 < params["neutral"] <= 0:
        raise ValueError("invalid calibration")
    if not math.isclose(predict(params, np.zeros(14)), m["zero_prediction"], abs_tol=1e-12):
        raise ValueError("prediction mismatch")
    return m, params

def features(bars):
    a = np.asarray(bars, dtype=float)
    if a.shape != (48, 5) or not np.isfinite(a).all() or (a[:, :4] <= 0).any() or (a[:, 4] < 0).any():
        raise ValueError("expected 48 complete OHLC and KRW turnover rows")
    o, h, l, c, v = a.T
    last = c[-1]
    ret = np.diff(np.log(c))
    r = np.log(last / o[[-1, -3, -12, -48]])
    lo, hi = l[-12:].min(), h[-12:].max()
    vol = ret[-12:].std()
    return np.array([
        *r, vol, ret.std(), (hi - lo) / last, (last - lo) / max(hi - lo, 1e-8),
        last / h[-13:-1].max() - 1, last / l[-13:-1].min() - 1,
        np.log1p(v[-1]) - np.log1p(v[-12:].mean()),
        np.log1p(v[-3:].mean()) - np.log1p(v.mean()),
        r[1] / max(vol, .001), (ret[-12:] > 0).mean(),
    ])

def predict(p, x):
    a = np.clip((x - p["mean"]) / p["scale"], -4, 4)
    hidden = np.tanh(a @ p["weights"] + p["bias"])
    net = float((hidden @ p["output"] + p["intercept"]) / 100)
    body = -np.expm1(-x[0])
    width = (x[9] - x[8]) / ((1 + x[8]) * (1 + x[9]))
    if x[8] > 0 and x[9] >= x[8] and x[10] > 0 and body > 0 and body + 1e-12 >= .5 * width:
        return net + float(p["breakout_adjustment"])
    return float(p["neutral"] + p["forecast_scale"] * (net - p["neutral"]))

def estimate(m, p, bars, price):
    net = predict(p, features(bars))
    costs = m["assumptions"]
    fee = costs["fee"]
    drag = (costs["spread"] / 2 + costs["slippage"]) / 10000
    factor = (1 - drag) * (1 - fee) / ((1 + drag) * (1 + fee))
    implied = price * (1 + net) / factor
    return net, math.floor(implied + .5) if math.isfinite(implied) and implied >= .5 else None
```

호출 예시는 `m, p = read_model("model.json", "KRW-XRP")`, `net, won = estimate(m, p, bars, price)`입니다. 거래쌍 코드는 대상에 맞게 바꾸세요. `price`는 판단 시점의 현재가입니다.

대시보드의 가격 예측은 이 파일의 모델 출력으로 계산합니다. 데모에서는 로컬에서 측정한 예측 오차를 매수 기준에 더하고, 예상 순수익률이 2%를 넘으면 주문 비중을 줄입니다. 파일을 가져온 환경의 검증 이력과 설정에 따라 매매 판단은 달라질 수 있습니다.

`assumptions` 중 `spread`와 `slippage`의 단위는 bp이며 `fee`, `stop`, `edge`는 비율입니다. `edge`는 학습에 사용한 최소 예상 순수익률입니다. 이전 `net-1h-v3` 파일은 Orbit으로 가져올 때 돌파 보정을 0으로 처리합니다. 파일에는 계좌, 개인 설정, 거래 내역, 원본 시세, 성과 기록과 매수·매도 비중을 정하는 주문 규칙이 들어 있지 않습니다. 예상 수익률은 수익을 보장하지 않습니다.
