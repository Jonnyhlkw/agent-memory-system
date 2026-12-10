#!/usr/bin/env python3
"""mem_scan.py — 记忆冲突扫描器（借鉴 Mem0 机制，2026-12-10 合并升级）

只读扫描 MEMORY.md + scenes/*.md，输出冲突裁决清单（Markdown + JSON）。
绝不写入任何记忆文件；处置走 memory_curator 既有流程（A/B/C 三档）。

借鉴的 Mem0 机制（mem0ai/mem0，Apache-2.0，仅读源码提炼、未运行其代码）：
1. 冲突判定管线：先按实体/主题检索邻居条目，再逐对判定
   ADD/UPDATE/DELETE/NONE（DEFAULT_UPDATE_MEMORY_PROMPT），
   本脚本映射为 curator 的 A/B/C 档建议。
2. 去重：规范化文本 hash + 相似度（Mem0 用 md5 精确去重 + 实体语义去重）。
3. 加性打分：相似度 + 实体重叠 + 冲突信号，阈值先卡相似度门，
   输出 score_details 可解释（Mem0 utils/scoring.py 的 score_and_rank 模式）。
4. 过期标记：显式到期日已过但未标完结的条目单独标记
   （Mem0 expiration_date 过期默认隐藏；我们只标记不隐藏）。
5. 已标注豁免（2026-12-10）：一侧带明确失效标注（ANNOTATION_MARKERS）的冲突对
   降级为「已标注·已处置」单独列出、不计冲突（stop_vs_active 真矛盾不豁免）；
   仅 stop_vs_silent 且双方均明示现行状态的自抵消信号同样豁免。

用法：
  mem_scan.py [--memory ./MEMORY.md] [--scenes ./scenes]
              [--today YYYY-MM-DD] [--top N] [--json out.json] [--md out.md]
默认只打印 Markdown 到 stdout。
"""
import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

STOP_MARKERS = ["已停", "全停", "停更", "已停止", "已完结", "已过时", "废除", "取消",
                "不再扒", "不再盯", "不再参加", "不再生产", "不再发布", "不再推送",
                "下线", "退役", "关闭", "停用", "已删", "封存", "已过期"]
ACTIVE_MARKERS = ["运行中", "启用", "开启", "在用", "现行", "已绑", "健康", "进行中",
                  "照常", "生效", "已上线", "live", "active", "healthy"]
SUPERSEDE_MARKERS = ["取代", "改为", "换成", "新版", "已改", "改成", "切换到", "换为",
                     "升级为", "重定", "重新定"]
EXPIRY_WORDS = ["到期", "截止", "expires", "expiry", "有效期", "过期", "续期", "续费"]
# 明确失效标注（策展处置标记）：条目带此类标注视为已处置，冲突对降级豁免。
# 词表对齐 references/失效判断逻辑.md 状态后缀（·已完结/·已停止/·已过时）
# + 2026-12-10 残余标记实测（已停新注册/仅留档/已停用/存量例外）。
# 注意用「已」式完成态，避免假设语境裸词（可能被默认关闭）误伤。
ANNOTATION_MARKERS = ["已停", "已停止", "已完结", "已过时", "已关闭", "已取消",
                      "已废除", "已失效", "已作废", "已停用", "已停更", "已下线",
                      "已退役", "已过期", "已处置", "仅留档", "仅作留档",
                      "留档备查", "存量例外", "既有例外", "grandfathered"]
DONE_MARKERS = ["已完结", "已过时", "已过期", "已停止", "已续", "已处理", "已关闭", "作废", "放弃", "不再提醒",
                "关闭"] + ANNOTATION_MARKERS

DATE_RE = re.compile(r"(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})日?")
NUM_RE = re.compile(r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(%|Mbps|元|美元|星|个|条|天|小时|分钟|GB|MB|MiB|GiB|核|credits|积分|点|次|月|年|人|篇|张|台|线)?")
LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]{2,}")
QUOTED_RE = re.compile(r"[「『\"]([^」』\"]{2,30})[」』\"]")
CODE_RE = re.compile(r"`([^`]{2,60})`")
CJK_RE = re.compile(r"[一-鿿]")
LATIN_STOP = {"the", "and", "for", "with", "http", "https", "www", "com", "md",
              "cst", "utc", "api", "app", "pro", "max", "min", "new", "old"}


def parse_entries(path):
    entries = []
    lines = path.read_text(encoding="utf-8").splitlines()
    cur = None
    heading = ""
    for i, raw in enumerate(lines, 1):
        if raw.startswith("#"):
            heading = raw.lstrip("# ").strip()
        if raw.startswith("- "):
            if cur:
                entries.append(cur)
            cur = {"file": str(path), "line": i, "heading": heading,
                   "text": raw[2:].strip()}
        elif cur is not None and raw.strip() and (raw.startswith(" ") or raw.startswith("\t")):
            cur["text"] += " " + raw.strip()
        elif cur is not None and not raw.strip():
            entries.append(cur)
            cur = None
    if cur:
        entries.append(cur)
    return entries


def extract_dates(text):
    out = []
    for m in DATE_RE.finditer(text):
        try:
            out.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    return out


def extract_numbers(text):
    out = []
    for m in NUM_RE.finditer(text):
        val, unit = m.group(1), m.group(2) or ""
        if not unit:
            continue
        out.append((unit.lower(), float(val.replace(",", ""))))
    return out


def tokens(text):
    latin = {w.lower() for w in LATIN_RE.findall(text)} - LATIN_STOP
    cjk = CJK_RE.findall(text)
    bigrams = {"".join(p) for p in zip(cjk, cjk[1:])}
    return latin | bigrams


def entities(text):
    ents = set()
    for m in QUOTED_RE.finditer(text):
        ents.add("q:" + m.group(1).strip().lower())
    for m in CODE_RE.finditer(text):
        ents.add("c:" + m.group(1).strip().lower()[:40])
    for w in LATIN_RE.findall(text):
        lw = w.lower()
        if lw not in LATIN_STOP and len(lw) >= 3:
            ents.add("w:" + lw)
        if "." in lw:
            parts = lw.split(".")
            if len(parts) >= 2:
                ents.add("d:" + ".".join(parts[-2:]))
    return ents


def normalize(text):
    t = DATE_RE.sub("", text)
    t = re.sub(r"[\s，。、；：:,.!?！？()（）【】\[\]「」『』\"'`*_#\-—/]+", "", t)
    return t.lower()


def split_long(entries, limit=500):
    out = []
    for e in entries:
        if len(e["text"]) <= limit:
            out.append(e)
            continue
        parts = re.split(r"(?<=[。；])", e["text"])
        buf = ""
        idx = 0
        for part in parts:
            if len(buf) + len(part) > limit and buf:
                idx += 1
                out.append({**e, "text": buf, "part": idx})
                buf = part
            else:
                buf += part
        if buf.strip():
            idx += 1
            out.append({**e, "text": buf, "part": idx})
    return out


def enrich(e):
    e["dates"] = extract_dates(e["text"])
    e["numbers"] = extract_numbers(e["text"])
    e["entities"] = entities(e["text"])
    e["tokens"] = tokens(e["text"])
    e["norm"] = normalize(e["text"])
    e["hash"] = hashlib.md5(e["norm"].encode()).hexdigest()
    e["stop"] = [m for m in STOP_MARKERS if m in e["text"]]
    e["annotation"] = [m for m in ANNOTATION_MARKERS if m in e["text"]]
    e["active"] = [m for m in ACTIVE_MARKERS if m.lower() in e["text"].lower()]
    e["supersede"] = [m for m in SUPERSEDE_MARKERS if m in e["text"]]
    e["latest_date"] = e["dates"][0] if e["dates"] else None
    return e


def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def expiry_flags(entries, today):
    flags = []
    for e in entries:
        if not any(w in e["text"] for w in EXPIRY_WORDS):
            continue
        past = [d for d in e["dates"] if d < today]
        if past and not any(m in e["text"] for m in DONE_MARKERS):
            exp_date = None
            for m in DATE_RE.finditer(e["text"]):
                ctx = e["text"][max(0, m.start() - 12):m.start()] + e["text"][m.end():m.end() + 8]
                if any(w in ctx for w in EXPIRY_WORDS):
                    try:
                        exp_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                    except ValueError:
                        pass
                    break
            if exp_date is not None and exp_date < today:
                flags.append({"file": e["file"], "line": e["line"],
                              "expired_on": exp_date.isoformat(),
                              "excerpt": e["text"][:160]})
    return flags


def pair_candidates(entries):
    df = Counter()
    for e in entries:
        for ent in e["entities"]:
            df[ent] += 1
    by_entity = defaultdict(list)
    for idx, e in enumerate(entries):
        for ent in e["entities"]:
            if df[ent] <= 6:
                by_entity[ent].append(idx)
    pairs = {}
    for ent, idxs in by_entity.items():
        for i in range(len(idxs)):
            for j in range(i + 1, len(idxs)):
                pairs.setdefault((idxs[i], idxs[j]), set()).add(ent)
    tok_df = Counter()
    for e in entries:
        for t in e["tokens"]:
            tok_df[t] += 1
    by_tok = defaultdict(list)
    for idx, e in enumerate(entries):
        for t in e["tokens"]:
            if tok_df[t] <= 4:
                by_tok[t].append(idx)
    for t, idxs in by_tok.items():
        for i in range(len(idxs)):
            for j in range(i + 1, len(idxs)):
                pairs.setdefault((idxs[i], idxs[j]), set())
    return pairs, df


def judge_pair(a, b, shared, df):
    sim = jaccard(a["tokens"], b["tokens"])
    norm_sim = jaccard(set(a["norm"]), set(b["norm"])) if a["norm"] and b["norm"] else 0.0
    strong = [s for s in shared if s.startswith(("q:", "c:", "d:")) or df.get(s, 99) <= 3]
    if sim < 0.12 and not strong and norm_sim < 0.85:
        return None
    signals = []
    if a["hash"] == b["hash"] or norm_sim >= 0.88:
        signals.append("duplicate")
    def num_attrs(entry):
        out = []
        for m in NUM_RE.finditer(entry["text"]):
            if not m.group(2):
                continue
            pre = entry["text"][max(0, m.start() - 8):m.start()]
            toks = tokens(pre)
            # 属性 = 窗口内全部 token（匹配时取交集），但要求交集含非泛用 token
            out.append((m.group(2).lower(), float(m.group(1).replace(",", "")), toks))
        return out
    num_conf = []
    for ua, va, ta in num_attrs(a):
        for ub, vb, tb in num_attrs(b):
            shared_attr = (ta & tb) - {"元", "个", "条", "次", "月", "年", "日"}
            if ua == ub and va != vb and (len(shared_attr) >= 1 or sim >= 0.3):
                num_conf.append((ua, va, [vb]))
    if num_conf and (strong or sim >= 0.2):
        signals.append("numeric_conflict")
    # 包含度重复：小条目 token 几乎全在大条目里（同事实复述）
    small, big = (a["tokens"], b["tokens"]) if len(a["tokens"]) <= len(b["tokens"]) else (b["tokens"], a["tokens"])
    containment = len(small & big) / len(small) if small else 0.0
    if containment >= 0.8 and len(small) >= 8 and not num_conf:
        signals.append("duplicate")
    def marker_near_entity(entry, markers, shared_ents):
        text_l = entry["text"].lower()
        spans = []
        for ent in shared_ents:
            key = ent.split(":", 1)[-1]
            pos = text_l.find(key)
            while pos != -1:
                spans.append((max(0, pos - 40), pos + len(key) + 40))
                pos = text_l.find(key, pos + 1)
        if not spans:
            return False
        for mk in markers:
            pos = text_l.find(mk.lower())
            while pos != -1:
                if any(lo <= pos <= hi for lo, hi in spans):
                    return True
                pos = text_l.find(mk.lower(), pos + 1)
        return False
    stop_active_hit = False
    stop_silent_hit = False
    for ent in shared:
        a_se = marker_near_entity(a, a["stop"], [ent]) if a["stop"] else False
        b_se = marker_near_entity(b, b["stop"], [ent]) if b["stop"] else False
        a_ae = marker_near_entity(a, a["active"], [ent]) if a["active"] else False
        b_ae = marker_near_entity(b, b["active"], [ent]) if b["active"] else False
        if (a_se and b_ae) or (b_se and a_ae):
            stop_active_hit = True
        if (a_se and not b_se) or (b_se and not a_se):
            stop_silent_hit = True
    if stop_active_hit:
        signals.append("stop_vs_active")
    elif stop_silent_hit and strong and sim >= 0.05:
        signals.append("stop_vs_silent")
    PENDING = ["待确认", "未回报", "待回", "尚未", "未确认", "待定", "待他确认", "未生效"]
    CONFIRMED = ["确认生效", "已开通", "已生效", "已确认", "已完成", "验证生效", "已验"]
    a_pend = any(m in a["text"] for m in PENDING)
    b_pend = any(m in b["text"] for m in PENDING)
    a_conf = any(m in a["text"] for m in CONFIRMED)
    b_conf = any(m in b["text"] for m in CONFIRMED)
    if (a_pend and b_conf) or (b_pend and a_conf):
        if strong and sim >= 0.08:
            signals.append("status_conflict")
    def expiry_dates(entry):
        out = []
        for m in DATE_RE.finditer(entry["text"]):
            ctx = entry["text"][max(0, m.start() - 12):m.start()]
            if any(w in ctx for w in EXPIRY_WORDS):
                try:
                    out.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
                except ValueError:
                    pass
        return out
    ea, eb = expiry_dates(a), expiry_dates(b)
    if ea and eb and set(ea) != set(eb) and strong:
        signals.append("expiry_conflict")
    sup_near = (marker_near_entity(a, a["supersede"], shared) if a["supersede"] else False) or \
               (marker_near_entity(b, b["supersede"], shared) if b["supersede"] else False)
    if (a["supersede"] or b["supersede"]) and sim >= 0.15 and (sup_near or sim >= 0.3):
        signals.append("supersede_coexist")
    if not signals:
        return None
    if "duplicate" not in signals:
        near_signals = {"stop_vs_silent", "stop_vs_active", "status_conflict"}
        if set(signals) <= near_signals:
            if not (sim >= 0.05 and strong):
                return None
        elif not (sim >= 0.08 and (strong or sim >= 0.25)):
            return None
    entity_boost = min(0.5, 0.15 * len(strong))
    signal_boost = min(0.5, 0.2 * len(signals))
    max_possible = 1.0 + 0.5 + 0.5
    score = min((sim + entity_boost + signal_boost) / max_possible, 1.0)
    da, db = a["latest_date"], b["latest_date"]
    if "status_conflict" in signals and a["dates"] and b["dates"]:
        da, db = max(a["dates"]), max(b["dates"])
    signals = list(dict.fromkeys(signals))
    if "duplicate" in signals:
        verdict, grade = "NONE→C档待删候选（重复，删除等确认）", "C"
    elif da and db and da != db and max(da, db) > date.today():
        verdict, grade = "B档待核：较新日期是未来截止日而非条目日期，日期序不可靠，等确认", "B"
    elif da and db and da != db:
        newer, older = (a, b) if da > db else (b, a)
        verdict = (f"UPDATE→A档候选：{newer['file'].split('/')[-1]}:{newer['line']}"
                   f"（{max(da, db)}）暂定现行，旧条标·已过时并注明取代关系")
        grade = "A"
    elif a["supersede"] or b["supersede"]:
        verdict, grade = "UPDATE→A档候选：含取代语的一条为现行，另一条标·已过时（须人工核对取代指向）", "A"
    else:
        verdict, grade = "B档待核：冲突无日期序证据，不自动判，等确认", "B"
    # 已标注豁免（2026-12-10）：一侧带明确失效标注 → 已处置，降级不计冲突。
    # stop_vs_active 的细化：标注侧不晚于现行主张侧 = 旧处置+新现行（取代一致）
    # 才豁免；标注侧更新（停用主张后于现行主张）= 现行条目已陈旧，真矛盾保留。
    # 另：信号仅停用类且双方均明示现行状态时，停用词为假设/附带语境，
    # 双方口径一致，同样豁免（假设语境停用词误报教训）。
    def markers_near(entry, markers, window=120):
        if not markers:
            return []
        text_l = entry["text"].lower()
        spans = []
        for ent in shared:
            key = ent.split(":", 1)[-1]
            pos = text_l.find(key)
            while pos != -1:
                spans.append((max(0, pos - window), pos + len(key) + window))
                pos = text_l.find(key, pos + 1)
        if not spans:
            return list(markers)  # 实体未在原文定位到，退回条目级
        hit = []
        for mk in markers:
            pos = text_l.find(mk.lower())
            while pos != -1:
                if any(lo <= pos <= hi for lo, hi in spans):
                    hit.append(mk)
                    break
                pos = text_l.find(mk.lower(), pos + 1)
        return hit
    ann_a = markers_near(a, a["annotation"])
    ann_b = markers_near(b, b["annotation"])
    act_a = markers_near(a, a["active"])
    act_b = markers_near(b, b["active"])
    exempt, exempt_reason = False, None
    if set(signals) <= {"stop_vs_silent", "stop_vs_active"} and act_a and act_b:
        exempt, exempt_reason = True, "both_affirm_active"
    elif ann_a or ann_b:
        if "stop_vs_active" not in signals:
            exempt, exempt_reason = True, "annotated"
        else:
            ann_dates = [d for d, ann in ((da, ann_a), (db, ann_b)) if ann]
            act_dates = [d for d, act, ann in ((da, act_a, ann_a), (db, act_b, ann_b))
                         if act and not ann]
            if ann_dates and act_dates and \
                    all(x and y and x <= y for x in ann_dates for y in act_dates):
                exempt, exempt_reason = True, "annotated"
    result = {
        "score": round(score, 3),
        "score_details": {"similarity": round(sim, 3), "norm_similarity": round(norm_sim, 3),
                          "entity_boost": round(entity_boost, 3),
                          "signal_boost": round(signal_boost, 3),
                          "shared_entities": sorted(shared)[:8]},
        "signals": signals,
        "numeric_conflicts": [(u, v, vs) for u, v, vs in num_conf],
        "grade": grade, "verdict": verdict,
        "a": {"file": a["file"], "line": a["line"], "date": str(da) if da else None,
              "excerpt": a["text"][:200]},
        "b": {"file": b["file"], "line": b["line"], "date": str(db) if db else None,
              "excerpt": b["text"][:200]},
        "exempt": exempt,
    }
    if exempt:
        result["grade_raw"] = grade
        result["verdict_raw"] = verdict
        result["grade"] = "已标注"
        result["exempt_reason"] = exempt_reason
        result["annotation_markers"] = {"a": ann_a, "b": ann_b}
        if exempt_reason == "annotated":
            sides = []
            if ann_a:
                sides.append("A侧标注 " + "/".join(sorted(set(ann_a), key=len, reverse=True)[:3]))
            if ann_b:
                sides.append("B侧标注 " + "/".join(sorted(set(ann_b), key=len, reverse=True)[:3]))
            result["verdict"] = "已标注·已处置（豁免，不计冲突扣分）：" + "；".join(sides)
        else:
            result["verdict"] = ("已标注·已处置（豁免，不计冲突扣分）：双方均明示现行状态，"
                                 "停用词为假设/附带语境，口径一致")
    return result


def _pair_lines(n, c):
    lines = [f"## {n}. [{c['grade']}档] score={c['score']} 信号={','.join(c['signals'])}",
             f"- 判定建议：{c['verdict']}"]
    d = c["score_details"]
    lines.append(f"- 打分：相似度 {d['similarity']} + 实体 {d['entity_boost']} + 信号 {d['signal_boost']}"
                 f"；共同实体 {d['shared_entities']}")
    if c["numeric_conflicts"]:
        lines.append(f"- 数值冲突：{c['numeric_conflicts']}")
    lines.append(f"- A：{c['a']['file']}:{c['a']['line']}（{c['a']['date']}）{c['a']['excerpt']}")
    lines.append(f"- B：{c['b']['file']}:{c['b']['line']}（{c['b']['date']}）{c['b']['excerpt']}")
    lines.append("")
    return lines


def render_md(r):
    exempt = r.get("annotated_exempt", [])
    lines = [f"# 记忆冲突裁决清单（{r['today']}）",
             f"扫描 {len(r['scanned_files'])} 文件、{r['entries']} 条、候选对 {r['candidate_pairs_considered']}，"
             f"报冲突 {len(r['conflicts'])}、已标注豁免 {len(exempt)}、过期未标 {len(r['expired_unmarked'])}。只读扫描，未改任何记忆。",
             ""]
    for n, c in enumerate(r["conflicts"], 1):
        lines += _pair_lines(n, c)
    if exempt:
        lines.append("# 已标注·已处置（豁免，不计冲突）")
        for n, c in enumerate(exempt, 1):
            lines += _pair_lines(n, c)
    if r["expired_unmarked"]:
        lines.append("# 过期未标（到期日已过、无完结标记）")
        for f in r["expired_unmarked"]:
            lines.append(f"- {f['file']}:{f['line']} 到期 {f['expired_on']}：{f['excerpt']}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--memory", default="MEMORY.md")
    ap.add_argument("--scenes", default="scenes")
    ap.add_argument("--files", nargs="*", help="直接指定文件列表（测试用）")
    ap.add_argument("--today", default=None)
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--json", default=None)
    ap.add_argument("--md", default=None)
    args = ap.parse_args()
    today = date.fromisoformat(args.today) if args.today else date.today()
    if args.files:
        paths = [Path(f) for f in args.files]
    else:
        paths = [Path(args.memory)] + sorted(Path(args.scenes).glob("*.md"))
    entries = []
    for p in paths:
        if p.exists():
            entries.extend(enrich(e) for e in split_long(parse_entries(p)))
    pairs, df = pair_candidates(entries)
    results = []
    for (i, j), shared in pairs.items():
        if entries[i]["file"] == entries[j]["file"] and entries[i]["line"] == entries[j]["line"]:
            continue
        r = judge_pair(entries[i], entries[j], shared, df)
        if r:
            results.append(r)
    results.sort(key=lambda r: -r["score"])
    true_results = [r for r in results if not r["exempt"]][: args.top]
    exempt_results = [r for r in results if r["exempt"]][: args.top]
    expired = expiry_flags(entries, today)
    report = {
        "scanned_files": [str(p) for p in paths],
        "entries": len(entries),
        "candidate_pairs_considered": len(pairs),
        "conflicts": true_results,
        "annotated_exempt": exempt_results,
        "expired_unmarked": expired,
        "today": today.isoformat(),
    }
    md = render_md(report)
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.md:
        Path(args.md).write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
