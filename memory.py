#!/usr/bin/env python3
"""记忆神器可运行入口：纯 Python 标准库，零依赖，离线。

一键配置:
    python3 memory.py init ~/memory
日常:
    python3 memory.py route  ~/memory "帮我看这个月预算"
    python3 memory.py add    ~/memory --scene 财务 --text "订阅已续费到 2027-01"
    python3 memory.py add    ~/memory --scene 产品 --kind 纠正 --rule --text "发版前先跑全量测试"
    python3 memory.py search ~/memory "续费"
    python3 memory.py check  ~/memory
    python3 memory.py stats  ~/memory
所有命令支持 --json，失败也输出可解析 JSON（ok:false）。
"""
import argparse, json, os, re, sys
from datetime import date, datetime, timedelta
from pathlib import Path

DEFAULT_SCENES = {
    "产品": ("产品现行状态、版本、路线图、已拍板决定", "做产品决策、写需求、排版本时", "产品 版本 需求 路线图 发版 功能"),
    "客户": ("客户名单、沟通状态、承诺与期限", "跟进客户、回复消息、汇报进度时", "客户 沟通 承诺 合同 跟进"),
    "财务": ("收入支出、预算、订阅与到期日", "做预算、查账、续费决策时", "财务 预算 账 订阅 续费 收入 支出 钱"),
    "内容": ("内容选题、发布节奏、已验证写法", "写文案、排内容计划时", "内容 文案 选题 发布 帖子 视频"),
}
SECRET_PATTERNS = [
    ("api-key", re.compile(r"\b(?:sk|pk)-[A-Za-z0-9_\-]{16,}\b")),
    ("github-token", re.compile(r"\b(?:ghp|gho|github_pat)_[A-Za-z0-9_]{16,}\b")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{20,}\b")),
    ("credential-assign", re.compile(r"(?i)\b(?:password|passwd|api[_-]?key|secret|token)\s*[:=]\s*[^\s`'\"]{8,}")),
]
STALE_WORDS = ("待确认", "未决", "pending", "TODO", "待办")


def emit(obj, as_json, human):
    print(json.dumps(obj, ensure_ascii=False, indent=2) if as_json else human)
    return 0 if obj.get("ok", True) else 1


def scene_template(name, what, when):
    return (f"# {name}\n\n何时读：{when}\n装什么：{what}\n\n"
            "## 现行状态\n\n## 决定与规矩\n\n## 事项（进行中）\n\n## 历史条目\n")


def cmd_init(a):
    root = Path(a.dir).expanduser()
    scenes = [s.strip() for s in a.scenes.split(",") if s.strip()] if a.scenes else list(DEFAULT_SCENES)
    created, skipped = [], []
    def write(p, text):
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and not a.force:
            skipped.append(str(p)); return
        p.write_text(text, encoding="utf-8"); created.append(str(p))
    rows = []
    for name in scenes:
        what, when, kw = DEFAULT_SCENES.get(name, (f"{name}相关现行状态与决定", f"处理{name}相关任务时", name))
        rows.append(f"| {name} | `scenes/{name}.md` | {what} | {when} |")
        write(root / "scenes" / f"{name}.md", scene_template(name, what, when))
    write(root / "MEMORY.md",
          "# MEMORY\n\n## 核心事实\n\n- <用户称呼与基本信息>\n\n## 常驻规矩\n\n"
          "- 记忆按场景读：开始新任务先看场景索引，读命中的场景文件再动手；无关场景不读。\n"
          "- 纠正即铁律：用户纠正一次，当场改记忆并变成规矩；已拍板的决定不反复重提。\n"
          "- 凭据只记「存在 + 位置」，永不记值。\n\n## 场景索引\n\n"
          "| 场景 | 文件 | 装什么 | 何时读 |\n|---|---|---|---|\n" + "\n".join(rows) +
          "\n\n## 流水账（未归类，新事在前）\n\n（暂无）\n")
    write(root / "方法账本.md", "# 方法账本\n\n| 方法 | 使用次数 | 改进次数 | 状态 |\n|---|---|---|---|\n")
    write(root / "AGENTS-memory.md",
          "# 记忆纪律（粘进你的 AGENTS.md / 系统提示）\n\n"
          "1. 每次新任务先读 MEMORY.md 场景索引，按任务只读命中的 scenes/*.md，无关场景不读。\n"
          "2. 新事实写进对应场景（带日期）；用户纠正当场改旧条目并立规矩，不新旧并存。\n"
          "3. 密钥永不进记忆，只记存在与位置；每周跑 `python3 memory.py check <记忆目录>`。\n"
          "4. 已拍板决定不反复重提；失效条目标 ·已过时/·已完结 并注明现行说法。\n")
    cfg = {"version": 1, "scenes": {n: {"file": f"scenes/{n}.md",
           "keywords": DEFAULT_SCENES.get(n, ("", "", n))[2].split()} for n in scenes}}
    write(root / ".memory.json", json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    (root / "daily").mkdir(parents=True, exist_ok=True)
    obj = {"ok": True, "dir": str(root), "created": created, "skipped_existing": skipped,
           "next": "把 AGENTS-memory.md 粘进助手约定文件，填 MEMORY.md 核心事实即可开用"}
    return emit(obj, a.json, f"已配置 {root}\n新建 {len(created)} 个文件，跳过已存在 {len(skipped)} 个\n下一步：{obj['next']}")


def load_cfg(root):
    p = root / ".memory.json"
    if p.exists():
        try: return json.loads(p.read_text(encoding="utf-8"))
        except Exception: pass
    return {"scenes": {p.stem: {"file": f"scenes/{p.stem}.md", "keywords": [p.stem]}
                        for p in sorted((root / "scenes").glob("*.md"))}}


def tokens(text):
    text = text.lower()
    words = re.findall(r"[a-z0-9_]+", text)
    han = re.findall(r"[\u4e00-\u9fff]", text)
    return set(words) | set(han) | {"".join(han[i:i+2]) for i in range(len(han) - 1)}


def cmd_route(a):
    root = Path(a.dir).expanduser(); cfg = load_cfg(root)
    qt = tokens(a.task); scored = []
    for name, meta in cfg.get("scenes", {}).items():
        kw = set(meta.get("keywords", [])) | {name}
        score = sum(2 if k in a.task else 0 for k in kw) + len(qt & tokens(" ".join(kw)))
        scored.append({"scene": name, "file": meta["file"], "score": score})
    scored.sort(key=lambda x: -x["score"])
    hit = [s for s in scored if s["score"] > 0][:2]
    obj = {"ok": True, "read_first": "MEMORY.md", "scenes": hit,
           "note": "只读命中场景；无命中只读 MEMORY.md 流水账" if not hit else "先读 MEMORY.md 索引，再读命中场景"}
    human = "先读 MEMORY.md" + ("，再读：" + "、".join(s["file"] for s in hit) if hit else "（无场景命中）")
    return emit(obj, a.json, human)


def cmd_add(a):
    root = Path(a.dir).expanduser()
    cfg = load_cfg(root)
    if a.scene not in cfg.get("scenes", {}):
        return emit({"ok": False, "error": f"未知场景 {a.scene}，现有：{list(cfg.get('scenes', {}))}"}, a.json, "未知场景")
    if any(p.search(a.text) for _, p in SECRET_PATTERNS):
        return emit({"ok": False, "error": "疑似密钥，拒绝写入记忆（只记存在与位置）"}, a.json, "疑似密钥，拒绝写入")
    stamp = datetime.now().strftime("%Y.%m.%d %H:%M")
    section = {"状态": "## 现行状态", "决定": "## 决定与规矩", "纠正": "## 决定与规矩", "事项": "## 事项（进行中）"}[a.kind]
    p = root / cfg["scenes"][a.scene]["file"]
    text = p.read_text(encoding="utf-8") if p.exists() else scene_template(a.scene, "", "")
    line = f"- {stamp} {'纠正：' if a.kind == '纠正' else ''}{a.text}\n"
    text = text.replace(section + "\n", section + "\n\n" + line, 1) if section in text else text + f"\n{section}\n\n{line}"
    p.write_text(text, encoding="utf-8")
    ruled = False
    if a.rule:
        m = root / "MEMORY.md"; mt = m.read_text(encoding="utf-8")
        if a.text not in mt:
            mt = mt.replace("## 常驻规矩\n", f"## 常驻规矩\n\n- {a.text}（{stamp} 纠正立规）\n", 1)
            m.write_text(mt, encoding="utf-8"); ruled = True
    obj = {"ok": True, "file": str(p), "line": line.strip(), "rule_added": ruled}
    return emit(obj, a.json, f"已记入 {p}：{line.strip()}" + ("，并立为常驻规矩" if ruled else ""))


def iter_files(root):
    for p in [root / "MEMORY.md", root / "方法账本.md", *sorted((root / "scenes").glob("*.md"))]:
        if p.exists(): yield p


def cmd_search(a):
    root = Path(a.dir).expanduser(); qt = tokens(a.query); hits = []
    for p in iter_files(root):
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            s = len(qt & tokens(line)) + (3 if a.query in line else 0)
            if s: hits.append({"file": str(p.relative_to(root)), "line": i, "score": s, "text": line.strip()[:200]})
    hits.sort(key=lambda h: -h["score"]); hits = hits[:a.limit]
    obj = {"ok": True, "query": a.query, "hits": hits}
    return emit(obj, a.json, "\n".join(f"{h['file']}:{h['line']} {h['text']}" for h in hits) or "无命中")


def cmd_check(a):
    root = Path(a.dir).expanduser(); secrets, stale, missing = [], [], []
    cutoff = date.today() - timedelta(days=30)
    for p in iter_files(root):
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for kind, pat in SECRET_PATTERNS:
                if pat.search(line):
                    secrets.append({"file": str(p.relative_to(root)), "line": i, "type": kind})
            m = re.search(r"(20\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})", line)
            if m and any(w in line for w in STALE_WORDS):
                try:
                    if date(*map(int, m.groups())) < cutoff and "已完结" not in line:
                        stale.append({"file": str(p.relative_to(root)), "line": i, "text": line.strip()[:160]})
                except ValueError: pass
    cfg = load_cfg(root)
    for name, meta in cfg.get("scenes", {}).items():
        if not (root / meta["file"]).exists(): missing.append(meta["file"])
    obj = {"ok": not secrets, "secrets": secrets, "stale_pending": stale, "missing_scenes": missing,
           "note": "密钥只报位置不报原文；发现真密钥先轮换再删原文"}
    human = (f"密钥命中 {len(secrets)}（只报位置）、陈旧待办 {len(stale)}、缺失场景 {len(missing)}")
    return emit(obj, a.json, human)


def cmd_stats(a):
    root = Path(a.dir).expanduser(); files = list(iter_files(root))
    obj = {"ok": True, "files": len(files),
           "lines": sum(len(p.read_text(encoding='utf-8', errors='ignore').splitlines()) for p in files),
           "scenes": list(load_cfg(root).get("scenes", {}))}
    return emit(obj, a.json, f"{obj['files']} 个文件，{obj['lines']} 行，场景：{'、'.join(obj['scenes'])}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="记忆神器：分仓记忆一键配置与日常工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    def add(name, fn):
        p = sub.add_parser(name); p.add_argument("dir"); p.add_argument("--json", action="store_true"); p.set_defaults(fn=fn); return p
    p = add("init", cmd_init); p.add_argument("--scenes", default=""); p.add_argument("--force", action="store_true")
    p = add("route", cmd_route); p.add_argument("task")
    p = add("add", cmd_add); p.add_argument("--scene", required=True); p.add_argument("--text", required=True)
    p.add_argument("--kind", choices=["状态", "决定", "纠正", "事项"], default="状态"); p.add_argument("--rule", action="store_true")
    p = add("search", cmd_search); p.add_argument("query"); p.add_argument("--limit", type=int, default=10)
    add("check", cmd_check); add("stats", cmd_stats)
    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except Exception as e:  # 失败也给可解析结果
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False) if getattr(a, "json", False) else f"失败：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
