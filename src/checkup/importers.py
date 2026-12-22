# -*- coding: utf-8 -*-
"""成交记录导入器：把交易所导出的原始明细，转成引擎认的「一笔完整持仓」。

为什么需要这一层：
    交易所导出的不是「一笔完整持仓」，而是**逐笔成交**（fills）。
    一笔买单可能拆成 7 次成交，平仓又是另外几次。引擎的机械持有对照、
    持仓时长分桶都要「开仓时间 / 开仓价 / 平仓时间 / 平仓价」，
    所以必须先用先进先出把成交配对成持仓。

支持：
    币安 U 本位合约成交明细（Trade History）、币安现货成交明细
    Bybit 统一账户成交明细 / 平仓盈亏导出
    OKX 成交明细（fills）
    通用格式（任何带 品种/方向/数量/价格/时间 的 CSV）

不做：不联网、不读密钥、不改你的记录、不推测没写出来的字段。
配对不上的（只开没平的）单独计数，不硬凑。

命令行：
    python -m checkup.importers 成交.csv              # 只看配对结果
    python -m checkup.importers 成交.csv --out x.json  # 写出引擎能吃的文件
    python -m checkup.importers --template             # 生成通用模板
"""
import csv
import os
import re
import sys
from collections import defaultdict, deque
from datetime import datetime, timezone

IMPORTER_VERSION = "0.2.0"

SOURCE_LABEL = {
    "binance": "币安 · 逐笔成交（含已实现盈亏）",
    "bybit": "Bybit · 逐笔成交",
    "okx": "OKX · 逐笔成交",
    "generic": "通用格式 · 逐笔成交",
    "native": "已经是完整持仓格式，不需要配对",
}

# ---------------------------------------------------------------- 表头识别

# 每一行是「字段 → 可能出现的表头写法」，顺序即优先级（前面的先匹配）
ALIASES = {
    "inst": ["symbol", "inst", "instid", "instrument", "instrumentid", "contract",
             "合约", "品种", "交易对", "币种", "合约名称"],
    "side": ["side", "方向", "买卖", "买卖方向", "tradeside", "orderside", "buysell"],
    "qty": ["qty", "quantity", "sz", "fillsz", "size", "vol", "volume",
            "executedqty", "filledqty", "closedqty", "cumexecqty",
            "数量", "成交数量", "成交量", "成交张数", "平仓数量"],
    "px": ["price", "fillpx", "avgprice", "orderprice", "filledprice", "avgfillprice",
           "execprice", "成交价格", "价格", "成交均价", "委托价格"],
    "ts": ["time", "date", "createdtime", "tradetime", "ordertime", "timestamp", "ts",
           "filledtime", "时间", "成交时间", "创建时间", "下单时间"],
    "fee": ["fee", "fees", "commission", "手续费", "tradingfee", "手续费金额"],
    "fee_asset": ["commissionasset", "feecurrency", "feeccy", "feecoin", "手续费币种"],
    "realized": ["realizedprofit", "realizedpnl", "closedpnl", "closedprofit",
                 "profit", "pnl", "已实现盈亏", "盈亏", "收益", "平仓盈亏"],
    "order_id": ["orderno", "orderid", "订单号"],
    "trade_id": ["tradeid", "execid", "fillid", "成交编号", "成交id"],
}

QUOTE_SUFFIX = ("USDT", "USDC", "BUSD", "USD", "PERP", "SWAP")


def _norm(h):
    """表头归一：去括号内容、去非字母数字与汉字、转小写。"""
    if h is None:
        return ""
    s = re.sub(r"[（(][^）)]*[）)]", "", str(h))
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", s.lower())


def map_columns(headers):
    """把实际表头映射到字段名。返回 {字段: 原表头}。"""
    norm2raw = {}
    for h in headers:
        n = _norm(h)
        if n and n not in norm2raw:
            norm2raw[n] = h
    out = {}
    for field, names in ALIASES.items():
        for nm in names:
            nn = _norm(nm)
            if nn in norm2raw:
                out[field] = norm2raw[nn]
                break
    return out


def detect_source(headers):
    """按表头特征猜来源。猜错不影响计算，只影响手续费符号和提示文字。"""
    hs = {_norm(h) for h in headers}
    joined = " ".join(hs)
    if "instid" in hs or "fillsz" in hs or "fillpx" in hs:
        return "okx"
    if "realizedprofit" in hs or "已实现盈亏" in joined:
        return "binance"
    if "commission" in hs or "commissionasset" in hs:
        return "binance"
    if "closedpnl" in hs or "closedprofit" in hs or "创建时间" in joined:
        return "bybit"
    if "createdtime" in hs:
        return "bybit"
    return "generic"


# ---------------------------------------------------------------- 字段解析

_TS_FORMATS = [
    "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M",
    "%d %b %Y %H:%M:%S", "%d %B %Y %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d",
]


def parse_ts(v):
    """转成毫秒时间戳。认数字（秒/毫秒）、ISO、常见日期串。失败返回 None。"""
    if v is None:
        return None
    s = str(v).strip().strip('"').strip("'")
    if not s:
        return None
    s = re.sub(r"\s*(UTC|GMT|\(UTC\))$", "", s, flags=re.I)
    # 纯数字
    try:
        f = float(s)
        return int(f * 1000) if f < 1e11 else int(f)
    except ValueError:
        pass
    s2 = s.replace("Z", "").replace("T", " ").strip()
    cands = [s2, s]
    for c in cands:
        for fmt in _TS_FORMATS:
            try:
                dt = datetime.strptime(c, fmt).replace(tzinfo=timezone.utc)
                return int(dt.timestamp() * 1000)
            except ValueError:
                continue
    return None


def parse_num(v):
    """转数字。认千分位逗号、货币/单位后缀、括号负数。失败返回 None。"""
    if v is None:
        return None
    s = str(v).strip().strip('"').strip("'")
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    s = re.sub(r"[,\s]", "", s)
    s = re.sub(r"(?i)(usdt|usdc|busd|usd|btc|eth|bnb|okb|%)+$", "", s)
    try:
        x = float(s)
    except ValueError:
        return None
    return -x if neg else x


_SIDE_LONG = {"buy", "b", "long", "多", "买入", "买", "开多", "1", "+1", "bid"}
_SIDE_SHORT = {"sell", "s", "short", "空", "卖出", "卖", "开空", "-1", "ask"}


def parse_side(v):
    """返回 +1（买/多）或 -1（卖/空）或 None。"""
    if v is None:
        return None
    s = str(v).strip().strip('"').lower()
    if not s:
        return None
    if s in _SIDE_LONG:
        return 1
    if s in _SIDE_SHORT:
        return -1
    for tok in re.split(r"[\s_/]+", s):
        if tok in _SIDE_LONG:
            return 1
        if tok in _SIDE_SHORT:
            return -1
    return None


def coin_of(inst):
    """BTC-USDT-SWAP / BTCUSDT / BTC/USDT:USDT → BTC"""
    s = str(inst).strip().upper()
    if "-" in s:
        return s.split("-")[0]
    for suf in QUOTE_SUFFIX:
        if s.endswith(suf) and len(s) > len(suf):
            return s[: -len(suf)]
    base = re.split(r"[/:_]", s)[0]
    return base or s


# ---------------------------------------------------------------- 读文件

def read_table(path):
    """返回 (表头列表, 行列表)。CSV / TSV / JSON 数组都认。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".json", ".jsonl"):
        import json
        obj = json.load(open(path, encoding="utf-8-sig"))
        if isinstance(obj, dict):
            for k in ("fills", "trades", "rows", "data", "items", "result"):
                if isinstance(obj.get(k), list):
                    obj = obj[k]
                    break
        if not isinstance(obj, list) or not obj:
            raise ValueError("JSON 里没有读到成交数组")
        headers = []
        for r in obj:
            for k in r:
                if k not in headers:
                    headers.append(k)
        return headers, obj
    delim = "\t" if ext in (".tsv", ".txt") else ","
    with open(path, encoding="utf-8-sig", newline="") as f:
        rd = csv.DictReader(f, delimiter=delim)
        rows = [r for r in rd]
        headers = [h for h in (rd.fieldnames or []) if h]
    if not headers:
        raise ValueError("文件没有表头，读不出列名")
    return headers, rows


# ---------------------------------------------------------------- 逐笔成交

def to_fills(headers, rows, source="auto"):
    """原始行 → 规范成交列表 [{inst,coin,ts,side,px,sz,fee,fee_asset,realized}]。"""
    cols = map_columns(headers)
    need = {"inst": "品种", "side": "方向", "qty": "数量", "px": "价格", "ts": "时间"}
    missing = [lab for k, lab in need.items() if k not in cols]
    if missing:
        raise ValueError(
            "认不出这些必需的列：%s\n文件里的表头是：%s\n"
            "改用通用模板最省事：python -m checkup.importers --template"
            % ("、".join(missing), "、".join(str(h) for h in headers)))
    if source == "auto":
        source = detect_source(headers)

    # 手续费符号：币安导出的是正数(成本)，其他多为负数
    fee_mult = -1.0 if source == "binance" else 1.0

    fills, bad = [], 0
    for r in rows:
        inst = str(r.get(cols["inst"], "") or "").strip()
        side = parse_side(r.get(cols["side"]))
        qty = parse_num(r.get(cols["qty"]))
        px = parse_num(r.get(cols["px"]))
        ts = parse_ts(r.get(cols["ts"]))
        if not inst or side is None or not qty or qty <= 0 or not px or px <= 0 or not ts:
            bad += 1
            continue
        fee = parse_num(r.get(cols["fee"])) if "fee" in cols else 0.0
        fee = (fee or 0.0) * fee_mult
        realized = parse_num(r.get(cols["realized"])) if "realized" in cols else None
        asset = str(r.get(cols["fee_asset"], "") or "").strip().upper() if "fee_asset" in cols else ""
        fills.append(dict(inst=inst, coin=coin_of(inst), ts=ts, side=side,
                          px=px, sz=qty, fee=fee, fee_asset=asset,
                          realized=realized, raw=r))
    fills.sort(key=lambda x: (x["inst"], x["ts"]))
    if not fills:
        raise ValueError("一行有效的成交都没读到（品种/方向/数量/价格/时间都要有值）")
    return fills, source, bad


# ---------------------------------------------------------------- 配对

def build_trades(fills, eps=1e-10):
    """先进先出，把逐笔成交配对成完整持仓。

    规则（只说三条）：
      1. 同方向继续加仓，合成一条持仓队列；
      2. 反向成交按「先开先平」吃掉队列，一笔成交可能平掉几条持仓；
      3. 反向成交吃完了队列还有剩，剩下的直接反手开新仓（真实交易里就是这样）。

    返回 (trades, stats)。trades 是引擎认的格式。
    """
    by_inst = defaultdict(list)
    for f in fills:
        by_inst[f["inst"]].append(f)

    out = []
    leftover = 0
    leftover_sz = 0.0
    flipped = 0

    for inst, fs in by_inst.items():
        fs.sort(key=lambda x: x["ts"])
        direction = 0
        lots = deque()          # [剩余数量, 开仓价, 单位手续费, 开仓时间]
        for f in fs:
            qty, px, ts = f["sz"], f["px"], f["ts"]
            fee_unit = (f["fee"] / qty) if qty else 0.0

            if direction == 0 or f["side"] == direction:
                direction = f["side"]
                lots.append([qty, px, fee_unit, ts])
                continue

            remain = qty
            while remain > eps and lots:
                lot = lots[0]
                take = min(remain, lot[0])
                gross = (px - lot[1]) * take * direction
                fee = lot[2] * take + fee_unit * take
                out.append(dict(
                    inst=inst, coin=f["coin"], side=direction,
                    open_ts=lot[3], close_ts=ts,
                    open_px=round(lot[1], 10), close_px=round(px, 10),
                    sz=round(take, 10),
                    pnl=round(gross, 8), fee=round(fee, 8)))
                lot[0] -= take
                remain -= take
                if lot[0] <= eps:
                    lots.popleft()

            if remain > eps:                      # 反手
                direction = f["side"]
                lots.append([remain, px, fee_unit, ts])
                flipped += 1

        for lot in lots:
            leftover += 1
            leftover_sz += lot[0]

    out.sort(key=lambda t: t["open_ts"])
    for t in out:
        t["net"] = round(t["pnl"] + t["fee"], 8)
        t["hold_h"] = round((t["close_ts"] - t["open_ts"]) / 3600000.0, 4)

    stats = dict(n=len(out), leftover=leftover, leftover_sz=round(leftover_sz, 10),
                 flipped=flipped)
    return out, stats


# ---------------------------------------------------------------- 对外

def import_file(path, exchange="auto", out_path=None):
    """一个文件进来，一份配对结果出去。返回报告字典。"""
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    headers, rows = read_table(path)
    hs = {_norm(h) for h in headers}
    has_open = bool(hs & {"openpx", "开仓价", "entrypx", "建仓价"})
    has_close = bool(hs & {"closepx", "平仓价", "exitpx"})
    if has_open and has_close:
        raise ValueError(
            "这份文件已经是「完整持仓」格式（有开仓价、平仓价），不需要导入。\n"
            "直接把它交给 checkup_scan / checkup_score 就行。\n"
            "导入器是给逐笔成交明细（一次成交一行）用的。")
    fills, source, bad = to_fills(headers, rows, exchange)
    trades, stats = build_trades(fills)

    if not trades:
        raise ValueError(
            "读到 %d 笔成交，但一笔完整持仓都配不出来。\n"
            "最常见的原因：这份文件只有「平仓盈亏」这一侧（每行都带平仓盈亏、没有开仓那一行），\n"
            "配不出开仓价和持仓时长。回交易所改成导出「成交明细 / Trade History」再导入。\n"
            "另一个原因：一个周期内只有开仓没有平仓（未平仓不计入结果）。" % len(fills))

    gross = sum(t["pnl"] for t in trades)
    fee = sum(t["fee"] for t in trades)
    realized = [f["realized"] for f in fills if f["realized"] is not None]
    non_quote = sorted({f["fee_asset"] for f in fills
                        if f["fee_asset"] and f["fee_asset"] not in ("USDT", "USDC", "BUSD", "USD")})

    notes = []
    if bad:
        notes.append("%d 行缺关键字段被跳过（多为汇总行或空行）" % bad)
    if stats["leftover"]:
        notes.append("有 %d 条持仓只开没平（未平仓，没算进结果）" % stats["leftover"])
    if non_quote:
        notes.append("手续费不是稳定币计价（%s），这部分金额口径会失真，"
                     "建议回交易所按 USDT 重新导出" % "、".join(non_quote))
    if realized and stats["n"]:
        delta = sum(realized) - gross
        if abs(delta) > max(1.0, abs(gross) * 0.02):
            notes.append("对账差 %.2f：成交明细自带的已实现盈亏合计 %.2f，"
                         "配对算出的毛利合计 %.2f。常见原因：持仓跨导出区间、"
                         "资金费/理财收益混在同一列、合约是币本位" % (delta, sum(realized), gross))
    if stats["flipped"]:
        notes.append("有 %d 次反手（一笔成交先把旧仓平掉又反向开仓），已按实际拆成两段" % stats["flipped"])

    written = None
    if out_path:
        import json
        d = os.path.dirname(os.path.abspath(out_path))
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump([{k: t[k] for k in ("inst", "side", "open_ts", "close_ts",
                                          "open_px", "close_px", "sz", "pnl", "fee")}
                       for t in trades], f, ensure_ascii=False, indent=1)
        written = os.path.abspath(out_path)

    return dict(source=source, source_label=SOURCE_LABEL.get(source, source),
                fills=len(fills), trades=len(trades),
                coins=sorted({t["coin"] for t in trades}),
                first_ts=min((t["open_ts"] for t in trades), default=0),
                last_ts=max((t["close_ts"] for t in trades), default=0),
                gross=round(gross, 2), fee=round(fee, 2), net=round(gross + fee, 2),
                realized_sum=round(sum(realized), 2) if realized else None,
                stats=stats, notes=notes, out=written,
                headers=[str(h) for h in headers])


TEMPLATE_HEADER = ["inst", "side", "qty", "price", "time", "fee", "pnl"]
TEMPLATE_ROWS = [
    ["BTC-USDT-SWAP", "buy", "0.01", "60000", "2025-01-02 08:00:00", "0.30", ""],
    ["BTC-USDT-SWAP", "sell", "0.01", "61200", "2025-01-03 12:00:00", "0.31", "12.00"],
    ["ETH-USDT-SWAP", "sell", "0.20", "3000", "2025-01-04 04:00:00", "0.28", ""],
    ["ETH-USDT-SWAP", "buy", "0.20", "2940", "2025-01-04 20:00:00", "0.28", "12.00"],
]

TEMPLATE_NOTE = """# 通用成交模板 · 怎么填
#
# 一行 = 一次成交，不是一笔持仓。同方向加仓写多行，平台会自动按先进先出配对。
#
# inst   品种，写成 BTC-USDT-SWAP 或 BTCUSDT 都行
# side   buy / sell（买/卖，写 多/空 也认）
# qty    成交数量，现货是币的数量，合约是张数/币数——按你导出时的原值写
# price  成交价
# time   成交时间，北京时间或 UTC 都行，但整份文件要统一
# fee    手续费，正数=成本（-0.3 和 0.3 都认，会自动按成本算）
# pnl    可留空。留空时用「(平仓价-开仓价)×数量」自己算毛利；
#        填了只用于对账，不参与计算。
#
# 填完存成 UTF-8 的 CSV，然后：
#   python -m checkup.importers 你的文件.csv --out trades.json
"""


def write_template(path):
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(TEMPLATE_HEADER)
        w.writerows(TEMPLATE_ROWS)
    note = os.path.splitext(path)[0] + "_说明.txt"
    with open(note, "w", encoding="utf-8") as f:
        f.write(TEMPLATE_NOTE)
    return os.path.abspath(path), os.path.abspath(note)


def report_text(rep):
    def d(ms):
        if not ms:
            return "-"
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

    lines = ["## 导入结果", "",
             "- 识别为：%s" % rep["source_label"],
             "- 读到成交：%d 笔｜配对成完整持仓：%d 笔" % (rep["fills"], rep["trades"]),
             "- 品种：%s（%d 个）" % ("、".join(rep["coins"]) or "-", len(rep["coins"])),
             "- 时间：%s → %s（UTC）" % (d(rep["first_ts"]), d(rep["last_ts"])),
             "- 配对后合计：毛 %+.2f｜费 %+.2f｜净 %+.2f" % (rep["gross"], rep["fee"], rep["net"])]
    if rep["realized_sum"] is not None:
        lines.append("- 对账：成交明细自带已实现盈亏合计 %+.2f，与配对毛利差 %+.2f"
                     % (rep["realized_sum"], rep["realized_sum"] - rep["gross"]))
    if rep["notes"]:
        lines += ["", "要注意的："] + ["- " + n for n in rep["notes"]]
    if rep["out"]:
        lines += ["", "已写出：`%s`" % rep["out"],
                  "下一步用这个文件跑 checkup_scan 看能不能算，再跑 checkup_score 看第一屏。"]
    return "\n".join(lines)


# ---------------------------------------------------------------- 命令行

def _cli(argv):
    import argparse
    ap = argparse.ArgumentParser(
        description="成交记录导入器：把交易所导出的逐笔成交，配对成引擎认的完整持仓")
    ap.add_argument("path", nargs="?", help="交易所导出的成交文件（CSV/TSV/JSON）")
    ap.add_argument("--exchange", default="auto",
                    choices=["auto", "binance", "bybit", "okx", "generic"])
    ap.add_argument("--out", default=None, help="配对结果写到哪（JSON）")
    ap.add_argument("--template", action="store_true", help="生成通用成交模板")
    ap.add_argument("--version", action="store_true")
    a = ap.parse_args(argv)

    if a.version:
        print("成交导入器 %s" % IMPORTER_VERSION)
        return 0
    if a.template:
        p, note = write_template(a.out or "trades_template.csv")
        print("模板：%s" % p)
        print("说明：%s" % note)
        return 0
    if not a.path:
        ap.print_help()
        return 2

    try:
        rep = import_file(a.path, a.exchange, a.out)
    except (ValueError, FileNotFoundError) as e:
        print("导入失败：%s" % e)
        return 1
    print(report_text(rep))
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
