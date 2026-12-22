# -*- coding: utf-8 -*-
"""造三份「交易所导出格式」的假成交明细，专门用来测导入器。

    python -X utf8 examples/make_exchange_exports.py

会生成 examples/sample/exports/ 下：
    binance_trade_history.csv   币安 U 本位合约成交明细（已实现盈亏 + 正数手续费）
    bybit_trade.csv             Bybit 成交明细（负数手续费 + 平仓盈亏）
    okx_fills.csv               OKX 成交明细（毫秒时间戳）

关键设计：下面 FILLS 是写死的逐笔成交，EXPECTED 是人工按先进先出手算出来的答案。
导入器算的数必须和 EXPECTED 对上——这是能从外部核对的答案，
不是拿导入器算的结果去证明导入器。

含一个故意制造的难点：BTC 第二笔持仓的平仓拆成两次（0.006 + 0.004），
要求导入器把一笔开仓的手续费按数量摊到两段平仓上去。
"""
import csv
import datetime as dt
import os

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "sample", "exports")

# 逐笔成交。fee 一律负数（成本）。realized 只在平仓成交上有值。
FILLS = [
    # 1) BTC 多单，一次开一次平
    dict(inst="BTC-USDT-SWAP", t="2024-12-01 08:00:00", side="buy",
         px=60000.0, sz=0.01, fee=-0.30, realized=None),
    dict(inst="BTC-USDT-SWAP", t="2024-12-01 20:00:00", side="sell",
         px=61000.0, sz=0.01, fee=-0.31, realized=10.00),
    # 2) ETH 空单
    dict(inst="ETH-USDT-SWAP", t="2024-12-02 04:00:00", side="sell",
         px=3000.0, sz=0.20, fee=-0.28, realized=None),
    dict(inst="ETH-USDT-SWAP", t="2024-12-02 16:00:00", side="buy",
         px=2940.0, sz=0.20, fee=-0.28, realized=12.00),
    # 3) SOL 多单
    dict(inst="SOL-USDT-SWAP", t="2024-12-03 00:00:00", side="buy",
         px=150.0, sz=4.0, fee=-0.24, realized=None),
    dict(inst="SOL-USDT-SWAP", t="2024-12-03 12:00:00", side="sell",
         px=153.0, sz=4.0, fee=-0.25, realized=12.00),
    # 4) BTC 多单，一次开、分两次平（0.006 + 0.004）
    dict(inst="BTC-USDT-SWAP", t="2024-12-04 08:00:00", side="buy",
         px=62000.0, sz=0.01, fee=-0.30, realized=None),
    dict(inst="BTC-USDT-SWAP", t="2024-12-04 20:00:00", side="sell",
         px=60500.0, sz=0.006, fee=-0.20, realized=-9.00),
    dict(inst="BTC-USDT-SWAP", t="2024-12-05 04:00:00", side="sell",
         px=61200.0, sz=0.004, fee=-0.13, realized=-3.20),
]

# 人工手算的答案：先进先出配对后是 5 笔持仓
EXPECTED = dict(
    n=5,
    gross=round(10.00 + 12.00 + 12.00 - 9.00 - 3.20, 2),      # 21.80
    fee=round(-(0.30 + 0.31 + 0.28 + 0.28 + 0.24 + 0.25 + 0.30 + 0.20 + 0.13), 2),
    fills=len(FILLS),
)
EXPECTED["net"] = round(EXPECTED["gross"] + EXPECTED["fee"], 2)


def _ms(s):
    return int(dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
               .replace(tzinfo=dt.timezone.utc).timestamp() * 1000)


def w(path, header, rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(header)
        wr.writerows(rows)


def main():
    os.makedirs(OUT, exist_ok=True)

    # 币安：手续费是正数，已实现盈亏单独一列
    w(os.path.join(OUT, "binance_trade_history.csv"),
      ["Time", "Symbol", "Side", "Price", "Quantity", "Realized Profit",
       "Commission", "Commission Asset"],
      [[r["t"], r["inst"], r["side"].upper(), r["px"], r["sz"],
        "" if r["realized"] is None else r["realized"],
        abs(r["fee"]), "USDT"] for r in FILLS])

    # Bybit：手续费已经是负数，有平仓盈亏列
    w(os.path.join(OUT, "bybit_trade.csv"),
      ["Date", "Symbol", "Side", "Qty", "Price", "Fee", "Closed PnL"],
      [[r["t"], r["inst"], r["side"].capitalize(), r["sz"], r["px"], r["fee"],
        "" if r["realized"] is None else r["realized"]] for r in FILLS])

    # OKX：毫秒时间戳，表头是 instId / fillSz / fillPx
    w(os.path.join(OUT, "okx_fills.csv"),
      ["instId", "tradeId", "side", "fillSz", "fillPx", "fee", "ts"],
      [[r["inst"], "T%d" % i, r["side"], r["sz"], r["px"], r["fee"], _ms(r["t"])]
       for i, r in enumerate(FILLS)])

    print("生成 %d 笔成交（配对后应为 %d 笔持仓）→ %s"
          % (EXPECTED["fills"], EXPECTED["n"], OUT))
    print("手算答案：毛 %+.2f｜费 %+.2f｜净 %+.2f"
          % (EXPECTED["gross"], EXPECTED["fee"], EXPECTED["net"]))


if __name__ == "__main__":
    main()
