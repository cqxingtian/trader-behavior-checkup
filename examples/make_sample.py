# -*- coding: utf-8 -*-
"""造一份假数据，用来演示和自检。不包含任何真人成交记录。

    python -X utf8 examples/make_sample.py

会生成：
    examples/sample/trades_sample.csv
    examples/sample/bars/{BTC,ETH,SOL}_USDT_SWAP_4H.json

假数据的构造方式：先random walk出三条4小时K线，再从K线里抽进场点、按固定根数离场，
盈亏由价差算出来，所以"成交记录"和"K线"天然对得上，机械持有对照才有意义。
"""
import csv
import json
import os
import random

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "sample")
COINS = {"BTC": 60000.0, "ETH": 3000.0, "SOL": 150.0}
START = 1735689600000          # 2025-01-01 00:00 UTC
STEP = 4 * 3600 * 1000         # 4 小时
N_BARS = 1080                  # 半年
SIZE = {"BTC": 0.01, "ETH": 0.2, "SOL": 4.0}


def make_bars(seed_price, rng, drift=0.00035, vol=0.011):
    bars, px = [], seed_price
    for i in range(N_BARS):
        px *= (1.0 + rng.gauss(drift, vol))
        hi = px * (1.0 + abs(rng.gauss(0, vol * 0.6)))
        lo = px * (1.0 - abs(rng.gauss(0, vol * 0.6)))
        bars.append(dict(ts=START + i * STEP, open=round(px / (1 + rng.gauss(0, 0.002)), 4),
                         high=round(max(hi, px), 4), low=round(min(lo, px), 4),
                         close=round(px, 4), volume=round(rng.uniform(100, 900), 2)))
    return bars


def main():
    rng = random.Random(20261222)
    os.makedirs(os.path.join(OUT, "bars"), exist_ok=True)
    allbars = {}
    for c, p in COINS.items():
        bars = make_bars(p, rng)
        allbars[c] = bars
        with open(os.path.join(OUT, "bars", "%s_USDT_SWAP_4H.json" % c), "w",
                  encoding="utf-8") as f:
            json.dump({"inst": "%s-USDT-SWAP" % c, "bar": "4H", "bars": bars}, f)

    rows = []
    for _ in range(90):
        coin = rng.choice(list(COINS))
        bars = allbars[coin]
        i = rng.randrange(30, N_BARS - 20)
        hold = rng.choice([1, 2, 3, 6, 12])
        side = rng.choice(["long", "long", "short"])
        s = 1 if side == "long" else -1
        opx = bars[i]["close"] * (1 + rng.gauss(0, 0.0015))
        cpx = bars[i + hold]["close"] * (1 + rng.gauss(0, 0.0015))
        sz = SIZE[coin]
        gross = round((cpx - opx) * sz * s, 2)
        fee = round(-abs(gross) * 0.06 - 0.35, 2)     # 手续费是负数，和交易所导出一致
        rows.append(dict(
            inst="%s-USDT-SWAP" % coin, ps=side,
            open_ts=bars[i]["ts"] + rng.randrange(0, STEP // 2),
            close_ts=bars[i + hold]["ts"] - rng.randrange(0, 1800000),
            open_px=round(opx, 4), close_px=round(cpx, 4), sz=sz,
            pnl=gross, fee=fee))

    rows.sort(key=lambda r: r["open_ts"])
    path = os.path.join(OUT, "trades_sample.csv")
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print("生成 %d 笔假成交 → %s" % (len(rows), path))
    print("生成 3 个品种 × %d 根 4H K 线 → %s" % (N_BARS, os.path.join(OUT, "bars")))


if __name__ == "__main__":
    main()
