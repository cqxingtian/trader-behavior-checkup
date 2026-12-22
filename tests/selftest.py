# -*- coding: utf-8 -*-
"""端到端自检：按真人路径把工具装起来用一遍。

不是单元测试。它做的是：
  1. 造一份假成交 + 假 K 线（不碰任何真人数据）
  2. 用独立代码（纯 csv 求和）另算一遍总账
  3. 真起一个 MCP 服务，用真客户端把 6 个工具逐个调一遍
  4. 核对工具吐出来的数字和第 2 步独立算的一致
  5. 核对默认状态（未授权）下归因层确实不给数字，授权后给

    python -X utf8 tests/selftest.py
退出码 0 = 全部通过。
"""
import asyncio
import csv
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
    d = os.path.join(ROOT, "examples", "sample")
    return os.path.join(d, "trades_sample.csv"), os.path.join(d, "bars")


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


async def run_round(trades, bars, paid, expect):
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
            check("六个工具齐全", len(names) == 6, str(names))
            check("工具名对得上", set(names) == {
                "checkup_scan", "checkup_score", "checkup_buckets",
                "checkup_glossary", "checkup_hold_sweep", "checkup_entry_position"}, str(names))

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


def main():
    trades, bars = build_sample()
    print("假成交：%s" % trades)
    print("假 K 线：%s" % bars)
    exp = independent_totals(trades)
    print("独立求和：毛 %s / 费 %s / 净 %s" % exp)
    check("假数据笔数够用", os.path.getsize(trades) > 1000)

    core_cli(trades, bars)
    asyncio.run(run_round(trades, bars, paid=False, expect=exp))
    asyncio.run(run_round(trades, bars, paid=True, expect=exp))

    print("\n" + "=" * 66)
    print("通过 %d 项，失败 %d 项" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项：" + "、".join(FAIL))
        return 1
    print("全流程通过：造数据 → 独立对账 → 起服务 → 列工具 → 逐个调用 → 数字对得上 → 付费墙有效")
    return 0


if __name__ == "__main__":
    sys.exit(main())
