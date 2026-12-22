# -*- coding: utf-8 -*-
"""交易者行为体检 · MCP 服务（本地 stdio）

启动：python -X utf8 server.py
给任何支持 MCP 的助手（Claude Desktop / Cursor / 豆包 / Codex）接上后，
助手就能直接调用"体检"工具。

分层（照 README 的定位：只称重，不给诊断）：
  本包只装「称重」五项：导入配对、数据能不能算、总账与第一屏、分币分时长、口径
  归因（机械持有对照、进场位置）只在付费的技能货架版里，不在这个开源包里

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

# mcp 2.x 把 FastMCP 改名成 MCPServer；两代都兼容，谁装了都能跑
try:
    from mcp.server.mcpserver import MCPServer as _Server
    mcp = _Server("交易行为体检")
except ImportError:
    from mcp.server.fastmcp import FastMCP as _Server
    mcp = _Server("交易行为体检")

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "config.json")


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
def checkup_glossary() -> str:
    """口径说明：每个数字是怎么算出来的、最容易误读的地方。

    拿数字之前先看这一份，否则很容易把"比值"当成"胜率"、把"净"当成"行情赚的"。
    """
    return """## 口径说明

**比值** = 单笔毛利 ÷ 单笔手续费。小于 1 表示行情给的好处不够付台费。这是全篇最硬的一个数，
因为它只依赖两个确定量：成交记录里的毛利和手续费。

**毛利** = 价格差 × 张数 × 方向，来自你自己的成交记录，不改。
**手续费** 是记录里的实际值，不按费率重算。**净** = 毛利 + 手续费（手续费是负数）。

**持仓时长**：开仓时间到平仓时间的差，来自成交记录本身。按 1 小时 / 4 小时 / 1 天分段看，
只说明钱花在了多长的持仓上，不说明该持多久。

**张数口径**：交易所返回的 sz 与实际吃到的量可能差 10 倍（不同合约面值不同）。
体检里的笔数、毛利、手续费都直接用记录里的实际值；被反推出来的张数比例只用于内部的
行情跳空检查，不参与任何盈亏计算。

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
        print("trader-behavior-checkup 0.3.0（引擎口径 %s，导入器 %s）"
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
              "本包五个工具（全部免费）：checkup_import / checkup_scan / checkup_score / "
              "checkup_buckets / checkup_glossary\n"
              "归因两项（机械持有对照、进场位置）不在这个开源包里，只在付费版。\n"
              "\n"
              "自检：python -X utf8 tests/selftest.py\n")
        return
    mcp.run()


if __name__ == "__main__":
    main()
