# Orbit AI 모델 적용 프롬프트

이 문서와 같은 ZIP 안의 `model.json`을 함께 전달하세요. Orbit으로 다시 가져올 때는 설정에서 같은 거래쌍을 선택하고 **파일 불러오기**로 ZIP 또는 JSON을 여세요.

## 다른 환경에 적용할 때 전달할 요청

첨부한 `model.json`의 단일 신경망을 아래 규격에 맞춰 내 프로젝트에서 실행할 수 있도록 구현해 주세요. v5~v8는 한 신경망의 은닉층을 공유해 1시간 뒤 가격과 비용 차감 후 매매 수익률을 각각 예측합니다. v7부터는 학습 자료가 충분하면 같은 은닉층으로 4시간 방향도 예측합니다. 현재가와 예측 금액을 함께 표시하고, 검증을 통과하기 전에는 주문을 보내지 마세요. 모델 파일은 데이터로만 읽고 API 키, 비밀번호나 거래 권한을 요구하지 마세요.

1. `format=orbit-net-1`, `version=net-1h-v8`, `market`, 입력 순서와 배열 모양을 확인하세요. 잘못된 파일, 다른 거래쌍, 유효하지 않은 숫자와 미래 시각은 거부하세요. `cutoff`는 학습 데이터의 배타적 종료 시각이며 `created`는 학습 완료 시각입니다. 둘 다 UTC 유닉스 초입니다.
2. 300초 경계 직전까지 완성된 5분봉 48개를 과거부터 순서대로 사용하세요. 실시간은 관측한 체결가의 시가·최고가·최저가·종가와 원화 누적 거래대금 증가분의 합으로 봉을 만듭니다. 최초 과거 수집분은 1분봉 종가와 원화 거래대금을 **해당 분이 끝난 시각**에 관측한 것으로 처리합니다. 코인 수량을 거래대금으로 쓰지 마세요. 각 5분 구간은 시작 이상, 종료 미만입니다. 구간 양 끝과 관측 간격에 60초를 넘는 공백이 있으면 예측을 보류하세요.
3. 아래 순서대로 14개 입력을 만들고 저장된 평균과 표준편차로 정규화하세요. 모델을 그대로 옮길 때 새 데이터로 정규화 계수를 다시 추정하지 마세요. 16개 은닉 노드와 출력층을 계산한 뒤 100으로 나누세요. 아래 돌파 조건에서만 `breakout_adjustment`를 수익률 비율 그대로 한 번 더합니다. 그 외 구간에서는 가격이 그대로일 때의 순수익률 `neutral`을 기준으로 `forecast_scale`을 적용합니다. 0.01은 1%입니다. v6부터는 돌파가 없고 순수익률 추정치가 0 이하일 때만 15분 등락과 상대 거래대금에 맞는 `trust` 계수로 중립값과의 차이를 줄이세요. 1시간 가격 출력에는 이 계수를 적용하지 않습니다.
4. 매매 출력은 1시간 이내 손절과 비용을 반영합니다. v7 이후 가격 출력은 예측 당시 가격에서 1시간 뒤부터 5분간의 평균가까지 로그 변화를 학습합니다. 1시간 실시간 적중은 해당 구간에 발행한 가격으로 한 번이라도 체결됐을 때만 인정합니다. 고가와 저가 사이에 들어간 것만으로 적중 처리하지 마세요. 가격 출력에는 손절이나 비용을 적용하지 마세요. 각 봉의 6번째 값은 코인 수량입니다. UTC 일중 누적 수량 차이 또는 과거 1분봉 거래량을 합산하고, 수량 기록이 없으면 각 관측의 원화 거래대금을 그 시점 가격으로 나눠 합산하세요. 5분봉 종가만 이용한 수량 추정은 원본과 결과가 달라질 수 있습니다.
5. `predict_up4`는 4시간 뒤 5분 동안 수집한 시세의 산술평균이 발행 당시 현재가보다 높을 가능성을 나타내는 모델 점수입니다. 0.5 이상이면 UP, 미만이면 DOWN입니다. 출력이 없으면 보류하세요. 평균과 기준가가 같으면 보합으로 표시하고 적중률 분모에만 포함합니다. 대기와 시세 누락은 제외하세요. 가격과 방향 모두 목표 시각 이상, 목표 시각에서 300초가 지난 시각 미만의 값만 사용합니다. 5분이 끝나기 전에 채점하거나 학습에 사용하지 마세요.
6. 아래 코드를 기준으로 영벡터와 동일한 봉 표본에 대한 예측 결과를 비교하는 자동 테스트를 작성하세요. 학습 기준 시각에서 5분이 지나기 전이나 2시간이 지난 뒤에는 Orbit의 신규 매수 판단에 사용하지 않습니다. 과거 파일은 오프라인 검증에 사용하세요. 데이터 누수를 피하려면 학습 이후 시세로 순차 검증하고 기존 결과와 차이를 보고하세요.

## v8 체결 확률과 방향 보정

`estimate`와 `predict_up4`의 마지막 인자로 `context`를 전달하세요. `context_features`의 순서는 아래와 같습니다. 데이터를 모으지 못한 항목의 입력값은 0입니다. 과거 학습과 같은 시점의 입력이 있어야 결과가 일치합니다.

1. 최근 180일의 완성된 시간봉에서 4시간 로그 변동이 현재와 같은 장세인 표본을 고릅니다. 0.003 초과는 상승, −0.003 미만은 하락, 나머지는 횡보입니다. 각 표본 이후 4시간이 끝났을 때만 사용합니다. 1시간 뒤 로그 변동의 합과 4시간 뒤 상승·보합·하락 부호의 합을 각각 표본 수에 48을 더한 값으로 나눕니다.
2. BTC·ETH·XRP 순서로 직전 1시간 로그 수익률 3개, 이를 각 거래쌍과 대상 코인의 직전 12개 5분 로그 수익률 간 상관계수에 곱한 값 3개를 사용합니다. 자기 자신과 비교하는 값은 0입니다.
3. 직전 5분에 수집한 상위 5호가 잔량 불균형과 최근 5분 내 최대 100건의 체결량 불균형을 각각 평균합니다. 불균형은 매수에서 매도를 뺀 수량을 양쪽 수량의 합으로 나눈 값입니다.

단일 모델의 `touch_head`는 가격 후보별로 목표 구간 체결 가능성을 추정합니다. 여러 가격에 체결될 수 있어 합계가 1일 필요는 없습니다. `touch_enabled=0`이면 이전 검증에서 개선을 확인하지 못해 기존 예상 호가를 유지합니다. `balance_head`가 있으면 기존 4시간 방향 점수도 보정합니다. 체결 확률은 매매 수익 확률과 다릅니다. 검증 중인 후보와 실시간 운영 모델은 구별하며 다운로드는 현재 운영 모델만 제공합니다.

## Python과 NumPy를 이용한 기준 구현

```python
import json
import math
from pathlib import Path
import numpy as np

# INCLUDE_READOUTS

PRICE_FEATURES = ["gap", "upper_wick", "lower_wick", "return_30m", "acceleration_15m",
                  "relative_volume_5m", "relative_volume_15m", "volume_pressure_1h",
                  "volume_return_15m", "vwap_1h", "vwap_5m"]

def read_model(path, market):
    m = json.loads(Path(path).read_text(encoding="utf-8"))
    if m["version"] not in ("net-1h-v4", "net-1h-v5", "net-1h-v6", "net-1h-v7", "net-1h-v8"):
        raise ValueError("incompatible version")
    if (m["format"], m["market"], m["step"], m["lookback"], m["horizon"]) != (
        "orbit-net-1", market, 300, 48, 3600
    ):
        raise ValueError("incompatible model")
    shapes = dict(mean=(14,), scale=(14,), weights=(14, 16), bias=(16,), output=(16,), intercept=())
    shapes.update(breakout_adjustment=(), forecast_scale=(), neutral=())
    if m["version"] in ("net-1h-v5", "net-1h-v6", "net-1h-v7", "net-1h-v8"):
        if m["price_features"] != PRICE_FEATURES:
            raise ValueError("wrong price input order")
        shapes["price_head"] = (3, 28)
    if m["version"] in ("net-1h-v6", "net-1h-v7", "net-1h-v8"):
        shapes["trust"] = (4,)
    if m["version"] == "net-1h-v8":
        shapes["touch_head"] = (TOUCH_WIDTH,)
        if "touch_enabled" in m["network"]:
            shapes["touch_enabled"] = ()
        if "balance_head" in m["network"]:
            shapes["balance_head"] = (BALANCE_WIDTH,)
    if m["version"] in ("net-1h-v7", "net-1h-v8"):
        shapes["quote_rule"] = ()
        if "direction_head" in m["network"]:
            shapes["direction_head"] = (28,)
    params = {k: np.asarray(m["network"][k], dtype=float) for k in shapes}
    if any(p.shape != shapes[k] or not np.isfinite(p).all() for k, p in params.items()):
        raise ValueError("invalid tensor")
    if "touch_head" in params and np.abs(params["touch_head"]).sum() > 100:
        raise ValueError("invalid touch head")
    if params.get("touch_enabled", 1) not in (0, 1):
        raise ValueError("invalid touch decision")
    if "balance_head" in params and ("direction_head" not in params or np.abs(params["balance_head"]).sum() > 16):
        raise ValueError("invalid balance head")
    if "direction_head" in params and np.abs(params["direction_head"]).sum() > 16:
        raise ValueError("invalid direction head")
    if "quote_rule" in params and float(params["quote_rule"]) not in (0, 1, 5, 10, 25, 50, 100):
        raise ValueError("invalid price rule")
    if "trust" in params and np.any((params["trust"] < .5) | (params["trust"] > 1.)):
        raise ValueError("invalid trust")
    if np.any(params["scale"] <= 0):
        raise ValueError("invalid scale")
    if not 0 <= params["breakout_adjustment"] <= min(.01, m["assumptions"]["stop"]):
        raise ValueError("invalid adjustment")
    if not .5 <= params["forecast_scale"] <= 1.5 or not -1 < params["neutral"] <= 0:
        raise ValueError("invalid calibration")
    if not math.isclose(predict(params, np.zeros(14)), m["zero_prediction"], abs_tol=1e-12):
        raise ValueError("prediction mismatch")
    if "price_head" in params:
        h = params["price_head"]
        if (np.any(h[1] < 1e-6) or h[0,-1] != 0 or h[1,-1] != 1 or np.abs(h[2]).sum() > 1
                or not math.isclose(move(params, np.zeros(14), np.zeros(11)),
                                    m["zero_price_move"], abs_tol=1e-12)):
            raise ValueError("invalid price head")
    return m, params

def features(bars):
    a = np.asarray(bars, dtype=float)
    if a.shape not in ((48, 5), (48, 6)) or not np.isfinite(a).all() or (a[:, :4] <= 0).any() or (a[:, 4:] < 0).any():
        raise ValueError("expected 48 complete OHLC and KRW turnover rows")
    o, h, l, c, v = a[:, :5].T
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
    net = float(p["neutral"] + p["forecast_scale"] * (net - p["neutral"]))
    if "trust" in p and net <= 0:
        key = int(x[1] > 0) + 2 * int(x[10] > 0)
        net += (p["trust"][key] - 1.) * (net - p["neutral"])
    return float(net)

def price_inputs(bars, spot):
    o, h, l, c, v, q = np.asarray(bars, dtype=float).T
    r3, r6 = np.log(c[-1] / o[[-3, -6]])
    total = q[-12:].sum()
    rel = np.log((q[-3:].mean()+1e-9)/(q.mean()+1e-9))
    pressure = (q[-12:] * np.sign(c[-12:] - o[-12:])).sum() / (total+1e-9)
    def vwap(n):
        value, qty = v[-n:].sum(), q[-n:].sum()
        return value/qty if value > 0 and qty > 0 else c[-1]
    return np.array([
        np.log(spot/c[-1]), (h[-1]-max(o[-1], c[-1]))/c[-1], (min(o[-1], c[-1])-l[-1])/c[-1],
        r6, 2*r3-r6, np.log((q[-1]+1e-9)/(total/12+1e-9)), rel, pressure, r3*rel,
        np.log(vwap(12)/spot), np.log(vwap(1)/spot),
    ])

def move(p, x, extra):
    a = np.clip((x - p["mean"]) / p["scale"], -4, 4)
    hidden = np.tanh(a @ p["weights"] + p["bias"])
    mean, scale, weights = p["price_head"]
    z = np.clip((np.r_[hidden, extra]-mean[:-1])/scale[:-1], -4, 4)
    return weights[-1] + z @ weights[:-1] + .25*extra[-1] - .35*extra[0]

def predict_up4(p, bars, price, context=None):
    if "direction_head" not in p:
        return None
    a = np.clip((features(bars) - p["mean"]) / p["scale"], -4, 4)
    hidden = np.tanh(a @ p["weights"] + p["bias"])
    mean, scale, _ = p["price_head"]
    z = np.clip((np.r_[hidden, price_inputs(bars, price)]-mean[:-1])/scale[:-1], -4, 4)
    weights = p["direction_head"]
    score = float(1 / (1 + np.exp(-np.clip(z @ weights[:-1] + weights[-1], -20, 20))))
    if "balance_head" not in p:
        return score
    x, extra = features(bars), price_inputs(bars, price)
    raw = price * math.exp(move(p, x, extra))
    return adaptive_forecast(p["touch_head"], p["balance_head"], x, extra, raw,
                             price, krw_quote(raw), score, context)[1]

def krw_quote(value, multiple=1):
    tier = int(np.searchsorted([5000, 10000, 50000, 100000, 500000, 1000000], value, side="right"))
    unit = [1, 5, 10, 50, 100, 500, 1000][tier]
    step = unit * multiple
    return math.floor(value / step + .5) * step or math.floor(value / unit + .5) * unit

def estimate(m, p, bars, price, context=None):
    x = features(bars)
    net = predict(p, x)
    if "price_head" in p:
        extra = price_inputs(bars, price)
        raw = price * math.exp(move(p, x, extra))
        original = raw
        rule = int(p.get("quote_rule", 1))
        if rule == 0:
            raw *= math.exp(-extra[0] - (.25*extra[-1] - .35*extra[0]))
        level = krw_quote(raw, rule or 1) if math.isfinite(raw) and raw >= .5 else None
        if "touch_head" in p and p.get("touch_enabled", 1) and level is not None:
            ranked, _ = adaptive_forecast(p["touch_head"], None, x, extra, original, price, level, None, context)
            level = ranked[0][0]
        return net, level
    # v4 only

    costs = m["assumptions"]
    fee = costs["fee"]
    drag = (costs["spread"] / 2 + costs["slippage"]) / 10000
    factor = (1 - drag) * (1 - fee) / ((1 + drag) * (1 + fee))
    implied = price * (1 + net) / factor
    return net, krw_quote(implied) if math.isfinite(implied) and implied >= .5 else None
```

호출 예시는 `m, p = read_model("model.json", "KRW-XRP")`, `net, won = estimate(m, p, bars, price)`입니다. 거래쌍 코드는 대상에 맞게 바꾸세요. `price`는 판단 시점의 현재가입니다.

v5~v8에는 시가·고가·저가·종가·원화 거래대금·코인 수량 순서의 봉 48개와 양수인 현재가를 전달하세요. 가격 출력은 직전 종가와 5분 거래량 가중평균가에 대한 보정과 학습된 잔차의 합입니다. 가중치에는 과거 검증으로 정한 보정 계수가 이미 포함됩니다. v7부터 `quote_rule`은 이미 채점한 예측으로 학습한 가격 선택 규칙입니다. 값이 1이면 가장 가까운 원화 호가, 0이면 직전 종가에 학습된 잔차를 반영한 뒤 가장 가까운 호가를 택합니다. 5·10·25·50·100이면 AI 계산값에 가장 가까운 해당 호가 배수로 맞춥니다. 이 값은 매수·매도 출력에 영향을 주지 않습니다. 이전 파일은 기본값 1을 사용합니다. 과거 검증에서는 체결 내역이 없으면 저장한 시세 표본과 일치하는지만 확인합니다. 이전 15초 기준의 실시간 기록은 별도로 보존합니다. 계산값은 별도로 보관합니다. v4는 기존 순수익률에서 가격을 환산합니다.

데모에서는 로컬에서 측정한 예측 오차를 매수 기준에 더하고, 예상 순수익률이 2%를 넘으면 주문 비중을 줄입니다. 파일을 가져온 환경의 검증 이력과 설정에 따라 매매 판단은 달라질 수 있습니다.

서버는 5분봉 48개에서 계산한 14기간 RSI, 종가 대비 ATR, ADX로 오차의 크기를 따로 학습합니다. 과거 검증을 통과한 경우에만 매수 기준의 추가 가산과 1시간 예상 범위에 각각 반영합니다. 이 보정은 가격과 순수익률 예측 자체를 변경하지 않습니다. 보정 계수는 거래쌍별 로컬 이력에 따라 다시 추정하므로 ZIP에 포함되지 않습니다. 내보낸 모델의 출력에 보조지표를 다시 더하지 마세요.

`assumptions` 중 `spread`와 `slippage`의 단위는 bp이며 `fee`, `stop`, `edge`는 비율입니다. `edge`는 학습에 사용한 최소 예상 순수익률입니다. 이전 `net-1h-v3` 파일은 Orbit으로 가져올 때 돌파 보정을 0으로 처리합니다. 파일에는 계좌, 개인 설정, 거래 내역, 원본 시세, 성과 기록과 매수·매도 비중을 정하는 주문 규칙이 들어 있지 않습니다. 예상 수익률은 수익을 보장하지 않습니다.
