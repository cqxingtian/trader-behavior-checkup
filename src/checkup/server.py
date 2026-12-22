# -*- coding: utf-8 -*-
"""交易者行为体检 · MCP 服务（本地 stdio）

启动：python -X utf8 server.py
给任何支持 MCP 的助手（Claude Desktop / Cursor / 豆包 / Codex）接上后，
助手就能直接调用"体检"工具。

分层（照 README 的定位：只称重，不给诊断）：
  免费层 = 称重：总账、单笔赚多少花多少、分币分时长、数据能不能算
  付费层 = 归因：机械持有对照（走太早值多少钱）、进场位置（追不追高）

红线：只算过去，不预测，不给交易建议，不出总分。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:                                  # 作为包导入时走相对导入
    from . import core, importers
except ImportError:                   # 单文件直接运行时走同目录导入
    import core
    import importers

try:                                  # 收款闸只在托管版里装；开源包没有这个模块
    import paygate as pg
    GATE = pg.PayGate()
except Exception:
    pg = None
    GATE = None

# mcp 2.x 把 FastMCP 改名成 MCPServer；两代都兼容，谁装了都能跑
try:
    from mcp.server.mcpserver import MCPServer as _Server
    mcp = _Server("交易行为体检")
except ImportError:
    from mcp.server.fastmcp import FastMCP as _Server
    mcp = _Server("交易行为体检")

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "config.json")


# ------------------------------------------------------------ 付费闸

def _paid_unlocked():
    """归因层授权：环境变量 CHECKUP_PAID=1，或同目录 config.json 的 paid_unlocked。"""
    if os.environ.get("CHECKUP_PAID") == "1":
        return True
    try:
        cfg = json.load(open(CONFIG, encoding="utf-8"))
        return bool(cfg.get("paid_unlocked"))
    except Exception:
        return False


def _gate(tool, payment):
    """付费工具的准入门。返回 None 表示放行，返回字符串表示要把这段话回给调用方。"""
    if _paid_unlocked():
        return None
    if GATE is None:
        return ("这一项属于归因层（付费），开源包里默认不开。\n"
                "免费层四项（体检/第一屏/分桶/口径）随时可用；归因层需要授权，"
                "设置环境变量 CHECKUP_PAID=1 后重启服务，或使用托管版按次付费。\n"
                "刻意如此：称重免费，诊断收费。")
    ok, reason, receipt = GATE.consume(tool, payment)
    if ok:
        return None
    if reason:
        return ("这一项没有放行：%s\n\n"
                "付款要求（把付款凭证填进本工具的 payment 参数再调一次）：\n%s"
                % (reason, json.dumps(GATE.challenge(tool), ensure_ascii=False, indent=2)))
    return ("这一项属于归因层（付费），要先付 USDC 才能算。\n"
            "单价 %s USDC，付到 %s（%s 上的 USDC）。\n"
            "付款要求原文：\n%s"
            % ("%.2f" % (GATE.price(tool) / 10 ** pg.DECIMALS),
               GATE.cfg["pay_to"], GATE.cfg["network"],
               json.dumps(GATE.challenge(tool), ensure_ascii=False, indent=2)))


def _receipt_line(tool):
    """算完之后附一行收据（只在托管版按次付费时出现）。"""
    if _paid_unlocked() or GATE is None:
        return ""
    s = GATE.stats()
    return ("\n\n---\n本次为按次付费调用：%s，单价 %.2f USDC。累计 %d 笔。"
            % (tool, GATE.price(tool) / 10 ** pg.DECIMALS, s["笔数"]))



# ------------------------------------------------------------ 公共

def _load(trades_path, bars_dir, exclude):
    trades = core.load_trades(trades_path)
    ex = {x.strip().upper() for x in (exclude or "").split(",") if x.strip()}
    if ex:
        trades = [t for t in trades if t["coin"] not in ex]
    dirs = [bars_dir] if bars_dir else None
    bars = core.Bars(dirs)
    mult = core.infer_mult(trades)
    return trades, bars, mult


def _money(x):
    return ("%+.2f" % x) if isinstance(x, (int, float)) else "-"


# ------------------------------------------------------------ 工具

@mcp.tool()
def checkup_scan(trades_path: str, bars_dir: str = "", exclude: str = "") -> str:
    """数据体检：先确认这份成交记录能不能算。

    trades_path: 成交文件路径（JSON 数组或 CSV）。
    bars_dir: 4 小时 K 线缓存目录，缺省用 CHECKUP_BARS_DIR 或当前目录下的 ./bars；没有行情也能算总账，只是做不了持有对照。
    exclude: 要排除的品种，逗号分隔（股票代币行情不可信，建议隔离后再看结论）。

    返回：笔数、品种数、时间跨度、缺行情的品种、行情跳空异常的品种。
    """
    trades, bars, mult = _load(trades_path, bars_dir, exclude)
    sc = core.scan(trades, bars, mult)
    s = core.summary(trades)
    lines = [
        "## 数据体检",
        "- 引擎版本：%s" % sc["version"],
        "- 笔数：%d｜品种：%d｜时间：%s → %s"
        % (s["n"], s["coins"],
           _ts(s["first_ts"]), _ts(s["last_ts"])),
        "- 已有行情：%d 个品种｜缺行情：%s"
        % (s["coins"] - len(sc["missing_bars"]), "、".join(sc["missing_bars"]) or "无"),
    ]
    if sc["unreliable"]["unreliable"]:
        lines.append("- **行情跳空异常（机械对照不可信，建议用 exclude 隔离）：%s**"
                     % "、".join("%s（%d 次超 30%%，最大 %.0f%%）"
                                 % (x["coin"], x["jumps"], x["worst_pct"])
                                 for x in sc["unreliable"]["unreliable"]))
    else:
        lines.append("- 行情跳空检查：成交区间内没有异常跳空")
    lines.append("- 张数口径：用实际盈亏反推出每品种的有效张数比例，避免交易所张数口径不一致")
    return "\n".join(lines)


@mcp.tool()
def checkup_import(raw_path: str, exchange: str = "auto", out_path: str = "") -> str:
    """把交易所导出的原始成交明细，转成后面几个工具能吃的文件。

    raw_path: 交易所导出的文件（CSV / TSV / JSON）。币安 U 本位合约成交明细、
              币安现货成交明细、Bybit 成交明细、OKX 成交明细都能直接认。
    exchange: auto（默认，按表头自己判断）/ binance / bybit / okx / generic。
    out_path: 配对结果写到哪。留空则写在原文件旁边，名字加 .trades.json。

    为什么要有这一步：交易所导出的是逐笔成交，不是完整持仓。一笔买单可能拆成
    好几次成交，平仓又是另外几次。这里按先进先出把它们配对成"开了又平了"的
    一笔笔持仓，后面的持仓时长、离场对照才算得准。

    认不出表头时，返回会给出通用模板的生成方法。
    """
    if out_path == "":
        base = os.path.splitext(raw_path)[0]
        out_path = base + ".trades.json"
    try:
        rep = importers.import_file(raw_path, exchange, out_path)
    except FileNotFoundError:
        return "读不到这个文件：%s\n检查路径，或者先用 python -m checkup.importers --template 生成模板。" % raw_path
    except (ValueError, KeyError) as e:
        return "导入失败：%s" % e
    return importers.report_text(rep)


@mcp.tool()
def checkup_score(trades_path: str, bars_dir: str = "", exclude: str = "") -> str:
    """第一屏：你每笔赚多少、花多少、比值是多少。

    trades_path: 成交文件路径。bars_dir / exclude 同 checkup_scan。

    返回总账（毛/费/净）、单笔毛利、单笔手续费、比值、手续费占毛利比重、持仓时长中位数。
    只报数字，不评价，不给建议。
    """
    trades, bars, mult = _load(trades_path, bars_dir, exclude)
    s = core.summary(trades)
    ratio = s["ratio"]
    head = ("你每笔赚 %.2f，花 %.2f，比值 %s。" % (s["per_gross"], s["per_fee"], ratio)
            if ratio is not None else "这份记录里没有手续费，算不出比值。")
    lines = ["## 第一屏", "**%s**" % head, "",
             "| 项目 | 数值 |", "|---|---|",
             "| 笔数 | %d |" % s["n"],
             "| 毛利（价格差） | %s U |" % _money(s["gross"]),
             "| 手续费 | %s U |" % _money(s["fee"]),
             "| 净 | %s U |" % _money(s["net"]),
             "| 单笔毛利 | %s U |" % _money(s["per_gross"]),
             "| 单笔手续费 | %.2f U |" % s["per_fee"],
             "| 比值（毛利÷手续费） | %s |" % ratio,
             "| 手续费占毛利 | %s |" % (("%.0f%%" % (100 * s["fee_share_of_gross"]))
                                       if s["fee_share_of_gross"] is not None else "-"),
             "| 持仓中位数 | %.0f 分钟 |" % (s["hold_median_min"] or 0),
             "",
             "比值小于 1 的意思是：行情给你的好处，不够付交易所的费用。这条只描述过去，不预测下一笔。"]
    return "\n".join(lines)


@mcp.tool()
def checkup_buckets(trades_path: str, bars_dir: str = "", exclude: str = "",
                    top: int = 8) -> str:
    """分桶数字：按品种、按多空、按持仓时长，各自赚了多少、花了多少。

    top: 品种表最多显示几只（按净额从差到好）。

    只给数字，不做归因，不下结论。
    """
    trades, bars, mult = _load(trades_path, bars_dir, exclude)
    b = core.buckets(trades)
    lines = ["## 分桶（只给数字）", "", "### 按品种（净额从差到好）",
             "| 品种 | 笔数 | 毛利 | 手续费 | 净 | 单笔毛 | 单笔费 |", "|---|---|---|---|---|---|---|"]
    for c, v in b["by_coin"][:max(1, top)]:
        lines.append("| %s | %d | %s | %s | %s | %s | %.2f |"
                     % (c, v["n"], _money(v["gross"]), _money(v["fee"]), _money(v["net"]),
                        _money(v["per_gross"]), v["per_fee"]))
    lines += ["", "### 按方向", "| 方向 | 笔数 | 毛利 | 手续费 | 净 | 单笔毛 |", "|---|---|---|---|---|---|"]
    for nm, v in b["by_side"]:
        lines.append("| %s | %d | %s | %s | %s | %s |"
                     % (nm, v["n"], _money(v["gross"]), _money(v["fee"]),
                        _money(v["net"]), _money(v["per_gross"])))
    lines += ["", "### 按持仓时长", "| 区间 | 笔数 | 毛利 | 手续费 | 净 | 单笔毛 | 单笔费 |",
              "|---|---|---|---|---|---|---|"]
    for nm, v in b["by_hold"]:
        lines.append("| %s | %d | %s | %s | %s | %s | %.2f |"
                     % (nm, v["n"], _money(v["gross"]), _money(v["fee"]), _money(v["net"]),
                        _money(v["per_gross"]), v["per_fee"]))
    return "\n".join(lines)


@mcp.tool()
def checkup_hold_sweep(trades_path: str, bars_dir: str = "", exclude: str = "",
                       mode: str = "bars", payment: str = "") -> str:
    """【归因·付费层】机械持有对照：进场价、张数、方向全不动，只把所有单子的平仓时点统一换掉。

    mode="bars"：持到开仓那根之后第 1/2/3/6/12 根 4 小时 K 线的收盘（报告口径，默认）。
    mode="hours"：持满 4/8/12/24/48 小时后的第一根收盘（交叉核对用）。

    这一项回答的是：同一个人、同样的进场，只是"什么时候走"换掉，结果会差多少。
    属于归因层（付费）：开源包默认不开，托管版按次收费，不填 payment 会返回付款要求。
    """
    blocked = _gate("checkup_hold_sweep", payment)
    if blocked:
        return blocked
    trades, bars, mult = _load(trades_path, bars_dir, exclude)
    rows = core.hold_sweep(trades, bars, mult, mode=mode)
    if not rows:
        return "算不出来：缺 4 小时行情缓存，或所有品种都推不出张数口径。先跑 checkup_scan 看缺什么。"
    lines = ["## 机械持有对照（进场不动，只改离场）", "",
             "| 离场规则 | 相当于 | 笔数 | 机械毛 | 手续费 | 机械净 | 每笔净 |",
             "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append("| %s | %s | %d | %s | %s | %s | %s |"
                     % (r["label"], r["equiv"] or "-", r["n"], _money(r["mech_gross"]),
                        _money(r["fee"]), _money(r["mech_net"]), _money(r["per_trade_net"])))
    best = max(rows, key=lambda r: r["mech_net"])
    actual = rows[0]["actual_net"]
    lines += ["",
              "同一批单子实际怎么做：净 %s U。" % _money(actual),
              "最好的一档是 %s（%s）：净 %s U，比实际%s %s U。"
              % (best["label"], best["equiv"] or "", _money(best["mech_net"]),
                 "少亏" if best["mech_net"] > actual else "多亏",
                 "%.2f" % abs(best["mech_net"] - actual)),
              "",
              "这是「出场时点」单一变量的影响，不含滑点、不含盘中止损（4 小时 K 线看不到根内先后）。"]
    return "\n".join(lines) + _receipt_line("checkup_hold_sweep")


@mcp.tool()
def checkup_entry_position(trades_path: str, bars_dir: str = "", exclude: str = "",
                           window: int = 20, payment: str = "") -> str:
    """【归因·付费层】进场位置：你的开仓价落在过去 window 根 4 小时 K 线区间的哪一段。

    0 = 区间最低，1 = 区间最高。多单偏 1、空单偏 0 叫追；中位在 0.5 附近说明进场位置随机。

    只回答"是不是追"，不评价好坏，不给建议。属于归因层（付费）。
    """
    blocked = _gate("checkup_entry_position", payment)
    if blocked:
        return blocked
    trades, bars, mult = _load(trades_path, bars_dir, exclude)
    e = core.entry_position(trades, bars, window)
    if not e["by_side"]:
        return "算不出来：缺 4 小时行情缓存。先跑 checkup_scan。"
    lines = ["## 进场位置（过去 %d 根 4 小时区间，0=最低 1=最高）" % e["window"], "",
             "| 方向 | 笔数 | 中位 | 均值 | 落在上沿(>0.7) | 落在下沿(<0.3) |",
             "|---|---|---|---|---|---|"]
    for r in e["by_side"]:
        lines.append("| %s | %d | %.2f | %.2f | %.1f%% | %.1f%% |"
                     % (r["side"], r["n"], r["median"], r["mean"], r["upper_pct"], r["lower_pct"]))
    lines += ["", "多单中位越接近 1 = 越追高；空单中位越接近 0 = 越追空。"
                  "中位 ≈ 0.5 就是均匀进场，谈不上追。"]
    return "\n".join(lines) + _receipt_line("checkup_entry_position")


@mcp.tool()
def checkup_glossary() -> str:
    """口径说明：每个数字是怎么算出来的、最容易误读的地方。

    拿数字之前先看这一份，否则很容易把"机械持有"当成"如果当时那样做就能赚"。
    """
    return """## 口径说明

**比值** = 单笔毛利 ÷ 单笔手续费。小于 1 表示行情给的好处不够付台费。这是全篇最硬的一个数，
因为它只依赖两个确定量：成交记录里的毛利和手续费。

**毛利** = 价格差 × 张数 × 方向，来自你自己的成交记录，不改。
**手续费** 是记录里的实际值，不按费率重算。

**机械持有对照**：进场价、张数、方向、手续费全部沿用你的真实数据，只把平仓时点统一换掉。
它回答"同样的进场，只改离场会差多少"，**不是**"如果你当时那样做就能赚"——因为真实持有过程中
你会看到浮亏浮盈、会手动干预，那部分不在数据里。4 小时 K 线看不到根内先后，也没算滑点。

**持 N 根**：持到开仓那根之后第 N 根 4 小时 K 线的收盘。开仓发生在根内，所以"持 3 根"
实际是 8~14 小时，不是正好 12 小时。这就是为什么标签写"约"。

**张数口径校正**：交易所返回的 sz 与实际吃到的量可能差 10 倍（不同合约面值不同），
所以用"实际盈亏 ÷（价差 × sz × 方向）"的中位数反推每品种的有效比例，再拿去做机械投影。
不校正会把机械收益整体放大或缩小。

**进场位置**：开仓价在过去 N 根 4 小时区间里的相对位置。它只描述进场点，不说明好坏。

**样本量**：同一个结论下面如果只有几十笔，波动就能吃掉差异。工具不设"最少多少笔"，
但你自己看的时候要盯住每一项的笔数。

**三条不做**：不预测、不给交易建议、不出总分或评级。
"""


def _ts(ms):
    if not ms:
        return "-"
    import datetime as dt
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")


def main():
    """装了包之后的入口命令：trader-checkup。

    直接跑是 stdio 服务（没有输出就是在等 JSON-RPC，属于正常）。
    加 --version / --help 时才打印信息，方便确认装没装上。
    """
    argv = sys.argv[1:]
    if any(a in ("-v", "--version") for a in argv):
        print("trader-behavior-checkup 0.2.0（引擎口径 %s，导入器 %s）"
              % (core.VERSION, importers.IMPORTER_VERSION))
        return
    if any(a in ("-h", "--help") for a in argv):
        print("交易者行为体检 · MCP stdio 服务\n"
              "\n"
              "直接运行（不带参数）就是在等 MCP 客户端发 JSON-RPC，没有输出是正常现象。\n"
              "\n"
              "接到助手里的配置：\n"
              '  {"mcpServers": {"trader-checkup": {"command": "python", "args": ["-m", "checkup"],\n'
              '    "env": {"CHECKUP_BARS_DIR": "<4 小时 K 线缓存目录，可留空>"}}}}\n'
              "\n"
              "免费层五项：checkup_import / checkup_scan / checkup_score / checkup_buckets / checkup_glossary\n"
              "归因层两项：checkup_hold_sweep / checkup_entry_position（需 CHECKUP_PAID=1）\n"
              "\n"
              "自检：python -X utf8 tests/selftest.py\n")
        return
    mcp.run()


if __name__ == "__main__":
    main()
