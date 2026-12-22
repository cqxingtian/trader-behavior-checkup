# -*- coding: utf-8 -*-
"""端到端自检：按真人路径把工具装起来用一遍。

不是单元测试。它做的是：
  1. 造一份假成交 + 假 K 线（不碰任何真人数据）
  2. 用独立代码（纯 csv 求和）另算一遍总账
  3. 造三份「交易所导出格式」的假明细，让导入器还原同一组手算答案
  4. 真起一个 MCP 服务，用真客户端把 7 个工具逐个调一遍
  5. 核对工具吐出来的数字和第 2 步独立算的一致
  6. 核对默认状态（未授权）下归因层确实不给数字，授权后给

    python -X utf8 tests/selftest.py
退出码 0 = 全部通过。
"""
import asyncio
import csv
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "src")
PY = sys.executable

from mcp import ClientSession, StdioServerParameters          # noqa: E402
from mcp.client.stdio import stdio_client                     # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  [通过] " if cond else "  [失败] ") + name
          + (("  " + detail) if detail and not cond else ""))


def text_of(res):
    return "\n".join(getattr(c, "text", "") for c in (getattr(res, "content", []) or []))


def money(x):
    return "%+.2f" % x


def build_sample():
    subprocess.run([PY, "-X", "utf8", os.path.join(ROOT, "examples", "make_sample.py")],
                   check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
    subprocess.run([PY, "-X", "utf8", os.path.join(ROOT, "examples", "make_exchange_exports.py")],
                   check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
    d = os.path.join(ROOT, "examples", "sample")
    return (os.path.join(d, "trades_sample.csv"), os.path.join(d, "bars"),
            os.path.join(d, "exports"))


def independent_totals(path):
    """不 import 引擎，纯 csv 求和，用来对账。"""
    gross = fee = 0.0
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            gross += float(r["pnl"])
            fee += float(r["fee"])
    return round(gross, 2), round(fee, 2), round(gross + fee, 2)


async def call(sess, name, args):
    return text_of(await sess.call_tool(name, args))


async def run_round(trades, bars, paid, expect, exports=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["CHECKUP_PAID"] = "1" if paid else "0"
    params = StdioServerParameters(command=PY, args=["-X", "utf8", "-m", "checkup"], env=env)
    base = dict(trades_path=trades, bars_dir=bars, exclude="")

    print("\n" + "=" * 66)
    print("轮次：%s" % ("归因层已授权" if paid else "默认状态（未授权）"))
    print("=" * 66)

    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as sess:
            await sess.initialize()
            names = sorted(t.name for t in (await sess.list_tools()).tools)
            print("  挂上的工具：" + "、".join(names))
            check("七个工具齐全", len(names) == 7, str(names))
            check("工具名对得上", set(names) == {
                "checkup_import", "checkup_scan", "checkup_score", "checkup_buckets",
                "checkup_glossary", "checkup_hold_sweep", "checkup_entry_position"}, str(names))

            if exports:
                raw = os.path.join(exports, "binance_trade_history.csv")
                dst = os.path.join(exports, "mcp_imported.json")
                s = await call(sess, "checkup_import", {"raw_path": raw, "out_path": dst})
                check("导入工具认得出币安明细",
                      "配对成完整持仓：%d 笔" % IMPORT_ANSWER["n"] in s, s[:300])
                check("导入工具写出了文件", os.path.exists(dst), s[:300])
                if os.path.exists(dst):
                    s2 = await call(sess, "checkup_score", dict(base, trades_path=dst))
                    check("导入结果能直接跑第一屏",
                          money(IMPORT_ANSWER["net"]) in s2, s2[:300])

            s = await call(sess, "checkup_scan", base)
            check("数据体检跑通", "笔数" in s and "引擎版本" in s, s[:200])
            check("体检认得出有行情", "缺行情：无" in s, s[:400])

            s = await call(sess, "checkup_score", base)
            check("第一屏出比值", "比值" in s, s[:300])
            check("总账与独立求和一致（毛/费/净）",
                  all(money(v) in s for v in expect), "期望 %s，实得 %s" % (expect, s[:400]))
            check("第一屏不带建议词", "建议你" not in s and "你应该" not in s)

            s = await call(sess, "checkup_buckets", base)
            check("分桶三张表都在", s.count("###") >= 3, str(s.count("###")))
            check("分桶给出多空两侧", "多" in s and "空" in s)

            s = await call(sess, "checkup_glossary", {})
            check("口径说明能读", "持 N 根" in s)

            s = await call(sess, "checkup_hold_sweep", dict(base, mode="bars"))
            if paid:
                check("授权后机械持有出数字", "机械净" in s and "最好的一档" in s, s[:300])
                check("机械对照给出 5 档", s.count("持 ") >= 5, s[:200])
            else:
                check("未授权时归因层不给数字", "机械净" not in s and "归因层" in s, s[:200])

            s = await call(sess, "checkup_entry_position", base)
            if paid:
                check("授权后进场位置出中位", "中位" in s, s[:300])
            else:
                check("未授权时进场位置不给数字", "中位" not in s and "归因层" in s, s[:200])


def core_cli(trades, bars):
    """引擎单独当命令行用，也要能跑。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    p = subprocess.run([PY, "-X", "utf8", "-m", "checkup.core", trades, "--bars-dir", bars],
                       capture_output=True, text=True, env=env, cwd=ROOT)
    out = (p.stdout or "") + (p.stderr or "")
    check("引擎命令行能单独跑", p.returncode == 0 and "净" in out, out[-400:])


# 手算答案（与 examples/make_exchange_exports.py 里的 EXPECTED 独立写一遍，
# 故意不从那个模块 import，避免"用自己证明自己"）
IMPORT_ANSWER = dict(n=5, gross=21.80, fee=-2.29, net=19.51, fills=9)


def _env():
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run(args, **kw):
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("env", _env())
    kw.setdefault("cwd", ROOT)
    return subprocess.run([PY, "-X", "utf8"] + args, **kw)


def check_importers(exports):
    """导入器：三份交易所格式 → 必须都还原成同一组已知答案。"""
    print("\n" + "=" * 66)
    print("导入器：三份交易所导出格式，还原同一组手算答案")
    print("=" * 66)
    print("  手算答案：%d 笔持仓 / 毛 %+.2f / 费 %+.2f / 净 %+.2f"
          % (IMPORT_ANSWER["n"], IMPORT_ANSWER["gross"],
             IMPORT_ANSWER["fee"], IMPORT_ANSWER["net"]))

    outs = {}
    for fname in ("binance_trade_history.csv", "bybit_trade.csv", "okx_fills.csv"):
        src = os.path.join(exports, fname)
        dst = os.path.join(exports, fname.replace(".csv", ".trades.json"))
        p = _run(["-m", "checkup.importers", src, "--out", dst])
        out = (p.stdout or "") + (p.stderr or "")
        tag = fname.split("_")[0]
        check("%s 认出格式并配对成功" % tag,
              p.returncode == 0 and "配对成完整持仓：%d 笔" % IMPORT_ANSWER["n"] in out, out[-500:])
        check("%s 对账无异常" % tag,
              "对账差" not in out, out[-400:])
        if not os.path.exists(dst):
            check("%s 写出了结果文件" % tag, False, out[-300:])
            continue
        rows = json.load(open(dst, encoding="utf-8"))
        g = round(sum(r["pnl"] for r in rows), 2)
        f = round(sum(r["fee"] for r in rows), 2)
        check("%s 笔数对得上" % tag, len(rows) == IMPORT_ANSWER["n"], str(len(rows)))
        check("%s 毛/费/净与手算一致" % tag,
              (g, f, round(g + f, 2)) == (IMPORT_ANSWER["gross"], IMPORT_ANSWER["fee"],
                                          IMPORT_ANSWER["net"]),
              "实得 %s / %s / %s" % (g, f, round(g + f, 2)))
        eth = [r for r in rows if r["inst"].startswith("ETH")]
        check("%s 空单方向是对的" % tag, bool(eth) and eth[0]["side"] == -1, str(eth[:1]))
        splits = [r for r in rows if r["inst"].startswith("BTC") and r["open_px"] == 62000.0]
        check("%s 一笔开仓拆成两段平仓" % tag, len(splits) == 2, str(len(splits)))
        if len(splits) == 2:
            check("%s 开仓手续费按数量摊到两段" % tag,
                  abs((splits[0]["fee"] + splits[1]["fee"]) - (-0.30 - 0.20 - 0.13)) < 0.011,
                  str([s["fee"] for s in splits]))
        outs[fname] = dst

    # Bybit 另一种表头：价格列叫 Order Price
    src = os.path.join(exports, "bybit_trade.csv")
    alt = os.path.join(exports, "bybit_orderprice.csv")
    with open(src, encoding="utf-8-sig", newline="") as f:
        rd = list(csv.reader(f))
    rd[0] = ["Order Price" if h == "Price" else h for h in rd[0]]
    with open(alt, "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rd)
    dst = os.path.join(exports, "bybit_orderprice.trades.json")
    p = _run(["-m", "checkup.importers", alt, "--out", dst])
    out = (p.stdout or "") + (p.stderr or "")
    rows = json.load(open(dst, encoding="utf-8")) if os.path.exists(dst) else []
    g = round(sum(r["pnl"] for r in rows), 2)
    check("表头写 Order Price 也认", len(rows) == IMPORT_ANSWER["n"], out[-400:])
    check("Order Price 表头毛/费一致", g == IMPORT_ANSWER["gross"], str(g))

    # 通用模板：自己生成、自己再读回来
    tpl = os.path.join(exports, "template_generic.csv")
    p = _run(["-m", "checkup.importers", "--template", "--out", tpl])
    check("模板能生成", p.returncode == 0 and os.path.exists(tpl), (p.stdout or "")[-300:])
    if os.path.exists(tpl):
        dst = os.path.join(exports, "template_generic.trades.json")
        p = _run(["-m", "checkup.importers", tpl, "--out", dst])
        out = (p.stdout or "") + (p.stderr or "")
        ok = p.returncode == 0 and os.path.exists(dst)
        rows = json.load(open(dst, encoding="utf-8")) if ok else []
        g = round(sum(r["pnl"] for r in rows), 2)
        check("模板文件能被自己读回来", ok and len(rows) == 2, out[-400:])
        check("模板示例毛利算对（24.00）", g == 24.0, str(g))

    # 给引擎用：拿导入出来的文件跑一遍总账
    if "binance_trade_history.csv" in outs:
        p = _run(["-m", "checkup.core", outs["binance_trade_history.csv"]])
        out = (p.stdout or "") + (p.stderr or "")
        check("导入结果能直接喂给引擎",
              p.returncode == 0 and "净 %+.2f" % IMPORT_ANSWER["net"] in out, out[-400:])
    return outs


def main():
    trades, bars, exports = build_sample()
    print("假成交：%s" % trades)
    print("假 K 线：%s" % bars)
    print("交易所格式样本：%s" % exports)
    exp = independent_totals(trades)
    print("独立求和：毛 %s / 费 %s / 净 %s" % exp)
    check("假数据笔数够用", os.path.getsize(trades) > 1000)

    core_cli(trades, bars)
    check_importers(exports)
    asyncio.run(run_round(trades, bars, paid=False, expect=exp, exports=exports))
    asyncio.run(run_round(trades, bars, paid=True, expect=exp))

    print("\n" + "=" * 66)
    print("通过 %d 项，失败 %d 项" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项：" + "、".join(FAIL))
        return 1
    print("全流程通过：造数据 → 独立对账 → 导入器还原手算答案 → 起服务 → 列工具 → 逐个调用 → 数字对得上 → 付费墙有效")
    return 0


if __name__ == "__main__":
    sys.exit(main())
