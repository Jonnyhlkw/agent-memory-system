#!/usr/bin/env python3
"""mem_access.py — 记忆访问记录小工具（2026-12-10 持续升级）

给热度分层提供真访问数据，替代引用数代理。约定（见 SKILL.md
「访问记录约定」）：Agent 每次读取场景文件做事时，顺手记一行：

  mem_access.py log <文件> [条目锚点] [备注]

记录追加到 state/access-log.jsonl（时间/文件/锚点/备注）。
mem_evolve.heat_scan 优先用访问日志：日志记录数 >= MIN_LOG_RECORDS
时，访问分量替换部分引用分量；无日志或记录太少时回退引用代理并在
报告 note 明示。纯约定+工具，不改运行时行为，不自动记录。

  mem_access.py stats   # 汇总：总记录数、按文件计数、最近 10 条
"""
import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

STATE_DIR = Path(__file__).resolve().parent.parent / "state"
LOG_PATH = STATE_DIR / "access-log.jsonl"
MIN_LOG_RECORDS = 20


def cmd_log(args):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    rec = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"),
           "file": args.file, "anchor": args.anchor or "", "note": args.note or ""}
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"logged: {rec['file']} {rec['anchor']}")
    return 0


def load_records():
    if not LOG_PATH.exists():
        return []
    out = []
    for line in LOG_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def cmd_stats(args):
    recs = load_records()
    print(f"访问记录共 {len(recs)} 条（热度启用门槛 {MIN_LOG_RECORDS} 条）")
    by_file = Counter(r.get("file", "?") for r in recs)
    for f, c in by_file.most_common():
        print(f"  {c:>4}  {f}")
    print("最近 10 条：")
    for r in recs[-10:]:
        print(f"  {r.get('ts')} {r.get('file')} {r.get('anchor')} {r.get('note')}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("log")
    p.add_argument("file")
    p.add_argument("anchor", nargs="?", default="")
    p.add_argument("note", nargs="?", default="")
    sub.add_parser("stats")
    args = ap.parse_args()
    return cmd_log(args) if args.cmd == "log" else cmd_stats(args)


if __name__ == "__main__":
    sys.exit(main())
