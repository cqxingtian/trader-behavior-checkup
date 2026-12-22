# -*- coding: utf-8 -*-
"""交易者行为体检 · 计算引擎

口径固定，改口径必须升 VERSION，并同步更新 使用说明.md。
无第三方依赖，只读用户给的成交文件与本地 K 线缓存。

红线（写在代码层）：只算过去，不预测，不给建议，不出评分。
"""
import bisect
import csv
import json
import os
import statistics as st
from collections import defaultdict

VERSION = "1.0"

# 4 小时 K 线缓存目录（文件名约定：<币>_USDT_SWAP_4H.json）。
# 查找顺序：调用参数 > 环境变量 CHECKUP_BARS_DIR（多个用 os.pathsep 分隔）> 当前目录下的 ./bars
DEFAULT_BARS_DIRS = [
    d for d in (os.environ.get("CHECKUP_BARS_DIR") or "").split(os.pathsep) if d
] or [os.path.join(os.getcwd(), "bars")]

BARS_STEPS = [(1, "持 1 根", "约 4~6 小时"),
              (2, "持 2 根", "约 8~10 小时"),
              (3, "持 3 根", "约 12~14 小时"),
              (6, "持 6 根", "约 24 小时"),
              (12, "持 12 根", "约 48 小时")]

HOLD_STEPS = [4, 8, 12, 14, 24, 48]


# ---------------------------------------------------------------- 读入

def _num(x, default=None):
    if x is None or x == "":
        return default
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _pick(row, names, default=None):
    for n in names:
        if n in row and row[n] not in (None, ""):
            return row[n]
    return default


def normalize(row):
    """把各种来源的一笔成交规范成统一结构。缺关键字段返回 None。"""
    inst = _pick(row, ["inst", "symbol", "coin", "币种", "合约"])
    if not inst:
        return None
    inst = str(inst).strip()
    coin = inst.split("-")[0].upper()

    ps = str(_pick(row, ["ps", "side", "dir", "方向"], "")).strip().lower()
    if ps in ("long", "buy", "多", "买入", "1"):
        side = 1
    elif ps in ("short", "sell", "空", "卖出", "-1"):
        side = -1
    else:
        return None

    open_ts = _num(_pick(row, ["open_ts", "entry_ts", "openTime", "建仓时间"]))
    close_ts = _num(_pick(row, ["close_ts", "exit_ts", "closeTime", "平仓时间"]))
    open_px = _num(_pick(row, ["open_px", "entry_px", "openPrice", "开仓价"]))
    close_px = _num(_pick(row, ["close_px", "exit_px", "closePrice", "平仓价"]))
    if open_px is None or close_px is None:
        return None

    sz = _num(_pick(row, ["open_sz", "sz", "qty", "openSize", "数量"]), 0.0) or 0.0
    gross = _num(_pick(row, ["pnl", "gross", "profit", "毛利"]))
    fee = _num(_pick(row, ["fee", "fees", "手续费"]), 0.0) or 0.0
    net = _num(_pick(row, ["net", "净利"]))
    if gross is None and net is not None:
        gross = net - fee
    if gross is None:
        return None
    if net is None:
        net = gross + fee

    hold_h = _num(_pick(row, ["hold_h", "持有小时"]))
    if hold_h is None and open_ts and close_ts:
        hold_h = (close_ts - open_ts) / 3600000.0
    hold_h = hold_h or 0.0

    return dict(inst=inst, coin=coin, side=side, open_ts=open_ts or 0,
                close_ts=close_ts or 0, open_px=open_px, close_px=close_px,
                sz=sz, gross=gross, fee=fee, net=net, hold_h=hold_h)


def load_trades(path):
    """支持 JSON 数组 / JSON 对象(含 trades 等键) / CSV。返回按开仓时间排序的列表。"""
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        with open(path, encoding="utf-8-sig", newline="") as f:
            raw = list(csv.DictReader(f))
    else:
        obj = json.load(open(path, encoding="utf-8"))
        if isinstance(obj, dict):
            raw = None
            for k in ("trades", "rows", "data", "fills", "items"):
                if isinstance(obj.get(k), list):
                    raw = obj[k]
                    break
            if raw is None:
                raise ValueError("JSON 对象里没找到成交数组（trades/rows/data/fills）")
        else:
            raw = obj
    out = [t for t in (normalize(r) for r in raw) if t]
    out.sort(key=lambda x: x["open_ts"])
    return out


def infer_mult(trades):
    """用实际盈亏反推有效张数比例。

    原因：交易所返回的 sz 口径与实际吃到的量可能不一致（实测 OKX 部分合约差 10 倍），
    直接拿 sz 算机械收益会整体放大。这里用 pnl/(价差×sz×方向) 的中位数做比例校正。
    """
    imp = defaultdict(list)
    for t in trades:
        dp = t["close_px"] - t["open_px"]
        if abs(dp) > 1e-12 and t["sz"]:
            imp[t["coin"]].append(t["gross"] / (dp * t["sz"] * t["side"]))
    return {c: round(st.median(v), 6) for c, v in imp.items() if v}


# ---------------------------------------------------------------- 行情

class Bars:
    def __init__(self, dirs=None):
        self.dirs = [d for d in (dirs or DEFAULT_BARS_DIRS) if d]
        self._c = {}

    def get(self, coin):
        if coin in self._c:
            return self._c[coin]
        b = None
        for d in self.dirs:
            p = os.path.join(d, "%s_USDT_SWAP_4H.json" % coin)
            if not os.path.exists(p):
                continue
            try:
                obj = json.load(open(p, encoding="utf-8"))
                arr = obj.get("bars") if isinstance(obj, dict) else obj
            except Exception:
                continue
            if not arr:
                continue
            ts = [int(x["ts"]) for x in arr]
            if ts and ts[0] < 1e11:
                ts = [t * 1000 for t in ts]
            b = (ts,
                 [float(x["close"]) for x in arr],
                 [float(x.get("high", x["close"])) for x in arr],
                 [float(x.get("low", x["close"])) for x in arr])
            break
        self._c[coin] = b
        return b

    def px_after(self, coin, ts_ms, hours):
        """开仓后满 hours 小时那一根（或之后第一根）4H 的收盘价。"""
        b = self.get(coin)
        if not b or not ts_ms:
            return None
        i = bisect.bisect_left(b[0], ts_ms + int(hours * 3600 * 1000))
        if i >= len(b[0]):
            return None
        return b[1][i]

    def px_after_bars(self, coin, ts_ms, n_bars):
        """持到开仓那一根之后第 n_bars 根的收盘价（根数口径，报告一直用这个）。"""
        b = self.get(coin)
        if not b or not ts_ms:
            return None
        i0 = bisect.bisect_right(b[0], ts_ms) - 1
        j = i0 + n_bars
        if i0 < 0 or j >= len(b[0]):
            return None
        return b[1][j]


# ---------------------------------------------------------------- 指标

def summary(trades):
    n = len(trades)
    gross = sum(t["gross"] for t in trades)
    fee = sum(t["fee"] for t in trades)
    net = gross + fee
    per_g = gross / n if n else 0.0
    per_f = abs(fee) / n if n else 0.0
    ratio = (per_g / per_f) if per_f else None
    holds = sorted(t["hold_h"] for t in trades)
    return dict(
        n=n, gross=round(gross, 2), fee=round(fee, 2), net=round(net, 2),
        per_gross=round(per_g, 2), per_fee=round(per_f, 2),
        ratio=(round(ratio, 3) if ratio is not None else None),
        fee_share_of_gross=(round(abs(fee) / abs(gross), 3) if gross else None),
        hold_median_min=round(st.median(holds) * 60, 1) if holds else None,
        first_ts=min((t["open_ts"] for t in trades), default=0),
        last_ts=max((t["close_ts"] for t in trades), default=0),
        coins=len({t["coin"] for t in trades}),
    )


def buckets(trades):
    """分桶只报数字，不解读。按币 / 按方向 / 按持有小时。"""
    def agg(sub):
        n = len(sub)
        g = sum(t["gross"] for t in sub)
        f = sum(t["fee"] for t in sub)
        return dict(n=n, gross=round(g, 2), fee=round(f, 2), net=round(g + f, 2),
                    per_gross=round(g / n, 2) if n else 0.0,
                    per_fee=round(abs(f) / n, 2) if n else 0.0)

    by_coin = sorted(((c, agg([t for t in trades if t["coin"] == c]))
                      for c in {t["coin"] for t in trades}),
                     key=lambda x: x[1]["net"])
    by_side = []
    for sd, nm in ((1, "多"), (-1, "空")):
        sub = [t for t in trades if t["side"] == sd]
        if sub:
            by_side.append((nm, agg(sub)))
    edges = [(0, 0.5, "<30分"), (0.5, 2, "0.5-2时"), (2, 6, "2-6时"),
             (6, 24, "6-24时"), (24, 1e9, ">24时")]
    by_hold = []
    for lo, hi, nm in edges:
        sub = [t for t in trades if lo <= t["hold_h"] < hi]
        if sub:
            by_hold.append((nm, agg(sub)))
    return dict(by_coin=by_coin, by_side=by_side, by_hold=by_hold)


def hold_sweep(trades, bars, mult, mode="bars", steps=None):
    """机械持有对照：进场价、张数、方向全不动，只改平仓时点。

    mode="bars"（默认）：持到开仓之后第 N 根的收盘。报告口径，N=1/2/3/6/12。
    mode="hours"：开仓后满 N 小时的那一根收盘。用于交叉核对，不与报告直接比较。

    返回每档的：可算笔数、机械毛、同批手续费、机械净、每笔净，
    以及同一批单子"实际怎么做"的毛/净，供直接对比。
    """
    def mech_px(t, step):
        m = mult.get(t["coin"])
        if not m:
            return None
        if mode == "hours":
            return bars.px_after(t["coin"], t["open_ts"], step)
        return bars.px_after_bars(t["coin"], t["open_ts"], step)

    plan = []
    if mode == "hours":
        for h in (steps or HOLD_STEPS):
            plan.append((h, "持 %d 小时" % h, ""))
    else:
        for n, lab, eq in BARS_STEPS:
            if steps and n not in steps:
                continue
            plan.append((n, lab, eq))

    out = []
    for step, lab, eq in plan:
        sub, mech = [], 0.0
        for t in trades:
            p = mech_px(t, step)
            if p is None:
                continue
            sub.append(t)
            mech += (p - t["open_px"]) * t["sz"] * mult[t["coin"]] * t["side"]
        if not sub:
            continue
        fee = sum(t["fee"] for t in sub)
        act = sum(t["gross"] for t in sub)
        out.append(dict(label=lab, equiv=eq, step=step, n=len(sub),
                        mech_gross=round(mech, 2),
                        fee=round(fee, 2),
                        mech_net=round(mech + fee, 2),
                        actual_gross=round(act, 2),
                        actual_net=round(act + fee, 2),
                        per_trade_net=round((mech + fee) / len(sub), 2)))
    return out


def entry_position(trades, bars, window=20):
    """进场价在过去 window 根 4H K 线区间中的位置（0=最低 1=最高）。

    只回答"是不是在上沿进场"，不评价好坏。
    """
    rec = []
    for t in trades:
        b = bars.get(t["coin"])
        if not b or not t["open_ts"]:
            continue
        ts, cl, hi, lo = b
        i = bisect.bisect_right(ts, t["open_ts"]) - 1
        if i < window:
            continue
        w = slice(i - window + 1, i + 1)
        h20, l20 = max(hi[w]), min(lo[w])
        if h20 <= l20:
            continue
        rec.append((t, (t["open_px"] - l20) / (h20 - l20)))
    res = dict(n=len(rec), window=window, by_side=[])
    for sd, nm in ((1, "多"), (-1, "空")):
        v = [p for t, p in rec if t["side"] == sd]
        if not v:
            continue
        v.sort()
        res["by_side"].append(dict(
            side=nm, n=len(v), median=round(st.median(v), 3),
            mean=round(sum(v) / len(v), 3),
            upper_pct=round(100.0 * sum(1 for x in v if x > 0.7) / len(v), 1),
            lower_pct=round(100.0 * sum(1 for x in v if x < 0.3) / len(v), 1)))
    return res


def detect_unreliable(trades, bars, jump=0.30, min_hits=3):
    """行情可信度检查：只看成交区间内，单根 4H 涨跌超过 jump 的次数过多的品种。

    股票代币（SPCX/SNDK/MU 这类）在 4H 周期上常有 50% 以上跳空，机械对照不可信，
    必须单独隔离。用全历史判会把早年上市初期的真实暴涨暴跌也算进来（FIL 2020 年），
    所以窗口从第一笔开仓到最后平仓。
    """
    if not trades:
        return dict(unreliable=[], reliable=[])
    lo_ts = min(t["open_ts"] for t in trades)
    hi_ts = max(t["close_ts"] for t in trades)
    bad, ok = [], []
    for c in sorted({t["coin"] for t in trades}):
        b = bars.get(c)
        if not b:
            continue
        ts, cl = b[0], b[1]
        hits, worst = 0, 0.0
        for i in range(1, len(cl)):
            if not (lo_ts <= ts[i] <= hi_ts) or not cl[i - 1]:
                continue
            r = abs(cl[i] / cl[i - 1] - 1)
            worst = max(worst, r)
            if r > jump:
                hits += 1
        (bad if hits >= min_hits else ok).append(
            dict(coin=c, jumps=hits, worst_pct=round(worst * 100, 1)))
    return dict(unreliable=bad, reliable=ok)


def scan(trades, bars, mult):
    """数据体检：能不能算、缺什么。"""
    missing_bars = sorted({t["coin"] for t in trades if not bars.get(t["coin"])})
    no_mult = sorted({t["coin"] for t in trades if not mult.get(t["coin"])})
    return dict(
        version=VERSION, n=len(trades), coins=len({t["coin"] for t in trades}),
        missing_bars=missing_bars, no_mult=no_mult,
        bars_dirs=[d for d in bars.dirs],
        unreliable=detect_unreliable(trades, bars),
    )


# ---------------------------------------------------------------- 命令行自检

def _cli(argv):
    import argparse
    ap = argparse.ArgumentParser(description="交易者行为体检引擎（命令行自检用）")
    ap.add_argument("trades")
    ap.add_argument("--bars-dir", action="append", default=None)
    ap.add_argument("--exclude", default="", help="排除的品种，逗号分隔")
    ap.add_argument("--mode", default="bars", choices=["bars", "hours"],
                    help="持有对照口径：bars=持 N 根（报告口径），hours=持 N 小时")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    trades = load_trades(a.trades)
    ex = {x.strip().upper() for x in a.exclude.split(",") if x.strip()}
    if ex:
        trades = [t for t in trades if t["coin"] not in ex]
    bars = Bars(a.bars_dir)
    mult = infer_mult(trades)

    res = dict(scan=scan(trades, bars, mult),
               summary=summary(trades),
               buckets=buckets(trades),
               hold_sweep=hold_sweep(trades, bars, mult, mode=a.mode),
               entry=entry_position(trades, bars))
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0

    s = res["summary"]
    print("全样本 %d 笔｜毛 %+.2f｜费 %+.2f｜净 %+.2f" % (s["n"], s["gross"], s["fee"], s["net"]))
    print("单笔：赚 %.2f / 费 %.2f / 比值 %s｜持仓中位 %.0f 分钟"
          % (s["per_gross"], s["per_fee"], s["ratio"], s["hold_median_min"] or 0))
    print()
    print("机械持有对照（同进场点，只改平仓时点；口径=%s）"
          % ("根数" if a.mode == "bars" else "小时"))
    for r in res["hold_sweep"]:
        print("  %-9s %-12s %4d 笔  机械毛 %+9.2f  费 %+8.2f  净 %+9.2f  每笔 %+7.2f"
              % (r["label"], r["equiv"], r["n"], r["mech_gross"], r["fee"], r["mech_net"],
                 r["per_trade_net"]))
    print()
    print("进场位置（前 20 根 4H 区间）")
    for r in res["entry"]["by_side"]:
        print("  %s单 %3d 笔 中位 %.2f 上沿(>0.7) %.1f%% 下沿(<0.3) %.1f%%"
              % (r["side"], r["n"], r["median"], r["upper_pct"], r["lower_pct"]))
    print()
    print("行情不可信（已隔离）:", [x["coin"] for x in res["scan"]["unreliable"]["unreliable"]] or "无")
    print("缺行情:", res["scan"]["missing_bars"] or "无")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_cli(sys.argv[1:]))
