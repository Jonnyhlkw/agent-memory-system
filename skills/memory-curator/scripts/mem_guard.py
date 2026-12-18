#!/usr/bin/env python3
"""只读记忆守卫：密钥误入扫描 + 陈旧待办清单。

不输出密钥原文，只报文件:行+类型。零依赖，Python 3 标准库。
用法：mem_guard.py [文件...]，无参数默认扫 ~/MEMORY.md 与 ~/memory/scenes/*.md。
"""
import re, sys, json
from datetime import date
from pathlib import Path

SECRET = [
 (r"sk-[A-Za-z0-9]{20,}", "openai-like-key"),
 (r"gh[pousr]_[A-Za-z0-9]{20,}", "github-token"),
 (r"AKIA[0-9A-Z]{16}", "aws-key"),
 (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private-key"),
 (r"xox[baprs]-[A-Za-z0-9-]{10,}", "slack-token"),
 (r"(?i)(password|passwd|api[_-]?key|secret)\s*[:=]\s*[^\s，。；]{8,}", "credential-assignment"),
]
PENDING = re.compile(r"待|未决|等.{0,6}(确认|拍板|回复)|pending", re.I)
DATE = re.compile(r"(20\d\d)-(\d\d)-(\d\d)")
CLOSED = re.compile(r"已完成|已关闭|作废|已停|暂停|不再|关闭")

def scan(paths, today):
    hits = []
    for p in paths:
        for i, line in enumerate(Path(p).read_text(errors="ignore").splitlines(), 1):
            for pat, kind in SECRET:
                if re.search(pat, line):
                    hits.append({"file": str(p), "line": i, "kind": kind})
            if PENDING.search(line) and not CLOSED.search(line):
                ds = []
                for a, b, c in DATE.findall(line):
                    try:
                        ds.append(date(int(a), int(b), int(c)))
                    except ValueError:
                        pass
                old = [d for d in ds if (today - d).days > 30]
                if old:
                    hits.append({"file": str(p), "line": i, "kind": "stale-pending",
                                 "age_days": (today - max(old)).days})
    return hits

if __name__ == "__main__":
    paths = sys.argv[1:] or [str(Path.home()/"MEMORY.md")] + \
        [str(p) for p in sorted((Path.home()/"memory/scenes").glob("*.md"))]
    paths = [p for p in paths if Path(p).exists()]
    hits = scan(paths, date.today())
    print(json.dumps({"hits": hits, "count": len(hits)}, ensure_ascii=False, indent=1))
