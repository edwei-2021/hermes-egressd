#!/usr/bin/env python3
"""L0-2 發布閘（12-18 外部覆核；12-20 隨 E9/E10 補測同步 8→10）：
E1–E10 必須被收集、必須真跑、必須全過。

CI 裡 `pytest -q` 對缺依賴的 browser 測是靜默 skip——一致性不等於驗證過。
本腳本把「有證據」變成硬斷言：
  --collect  <collect-only -q 輸出>：10 支全被收集
  --junit    <pytest junit-xml>：   10 支全執行、零 skip、零 failure
任何缺件非零 exit，CI 紅。
"""
import argparse
import sys
import xml.etree.ElementTree as ET

EXPECT = [f"test_e{i}_" for i in range(1, 11)]


def check_collect(path: str) -> None:
    text = open(path, encoding="utf-8").read()
    missing = [e for e in EXPECT if e not in text]
    if missing:
        sys.exit(f"FAIL 未被收集（testpaths/檔名/mark 跑掉了？）: {missing}")
    if "10 tests collected" not in text:
        sys.exit("FAIL 收集數不是 10——測例被增刪必須同步修發布閘:\n" + text)
    print("COLLECT_OK: E1–E10 10/10 全被收集")


def check_junit(path: str) -> None:
    root = ET.parse(path).getroot()
    cases = list(root.iter("testcase"))
    problems = []
    for expect in EXPECT:
        matched = [c for c in cases if c.get("name", "").startswith(expect)]
        if len(matched) != 1:
            problems.append(f"{expect}: 執行紀錄 {len(matched)} 筆（需恰 1）")
            continue
        c = matched[0]
        for bad in ("skipped", "failure", "error"):
            if c.find(bad) is not None:
                problems.append(f"{c.get('name')}: {bad}")
    extra = [c.get("name") for c in cases
             if not any(c.get("name", "").startswith(e) for e in EXPECT)]
    if extra:
        problems.append(f"非 E1–E10 測例混入 browser job: {extra}")
    if problems:
        sys.exit("FAIL 瀏覽器驗收證據不足:\n  " + "\n  ".join(problems))
    print("EVIDENCE_OK: E1–E10 10/10 真跑全過、零 skip")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--collect")
    g.add_argument("--junit")
    a = ap.parse_args()
    check_collect(a.collect) if a.collect else check_junit(a.junit)
