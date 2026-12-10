#!/usr/bin/env python3
"""mem_tool.py — 记忆系统统一入口（2026-12-10 合并升级）

一条命令跑全部记忆侦测，输出一份合并的记忆健康报告（Markdown + JSON）：
冲突五类（mem_scan）+ 过期未标 + 时序区间/热度分层/巩固簇（mem_evolve）
+ 可解释健康分 + 建议处置顺序。

设计：包装不替换——本脚本 import 同目录 mem_scan.py / mem_evolve.py 的解析与
判定逻辑（单一事实源，判定口径不变），只做共享解析、合并报告与健康分。
旧两脚本保留为兼容入口，原命令与输出不变。

只读：绝不写入任何记忆文件；处置走 memory_curator 既有流程（A/B/C 三档，
改记忆须人工裁决）。

健康分（可解释，非黑盒）：100 起扣，每类扣分单价见 WEIGHTS 常量，
报告带 score_details 明细（类别/数量/单价/小计），可经 --weights JSON 覆盖。
  冲突 A 档 -4 / B 档 -2 / C 档（重复）-1；过期未标 -3；
  时序区间已结束未标 -3 / 同日重叠异值 -2；
  降层候选 -0.5（分层债，轻扣）；巩固簇 -0.5（碎片化整理建议，精度约 4/10，轻扣）；
  升层候选不扣分（是机会不是缺陷，单列提示）；
  已标注·已处置豁免对不扣分（mem_scan 豁免判定，单列计数）。
分档：>=90 健康 / 75-89 良好 / 60-74 需整理 / <60 严重漂移。

用法：
  mem_tool.py [--memory ./MEMORY.md] [--scenes ./scenes]
              [--files f1 f2 ...] [--today YYYY-MM-DD] [--top N]
              [--weights weights.json] [--json out.json] [--md out.md]
默认只打印 Markdown 到 stdout。
"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mem_scan  # noqa: E402  兼容入口保留，判定逻辑单一事实源
import mem_evolve  # noqa: E402
import mem_semantic  # noqa: E402  语义通道（2026-12-10 持续升级）

STATE_DIR = Path(__file__).resolve().parent.parent / "state"
HISTORY_PATH = STATE_DIR / "health-history.jsonl"

WEIGHTS = {
    "conflict_a": 4.0,    # A 档冲突（有日期序证据的真冲突候选）
    "conflict_b": 2.0,    # B 档冲突（待核）
    "conflict_b_semantic": 1.0,  # 语义独有 B 档（弱证据半价，2026-12-10 持续升级）
    "conflict_c": 1.0,    # C 档（重复，待删候选）
    "expired_unmarked": 3.0,
    "temporal_ended": 3.0,   # 区间已结束未标失效（A）
    "temporal_overlap": 2.0,  # 同日区间重叠异值（B）
    "demote_candidate": 0.5,
    "consolidate_cluster": 0.5,  # 2026-12-10 由 -1 调低：簇精度约 4/10，属整理建议非漂移
    "annotated_exempt": 0.0,     # 已标注·已处置豁免对：只计数展示，不扣分
}

BANDS = [(90, "健康"), (75, "良好"), (60, "需整理"), (0, "严重漂移")]


def load_entries(memory, scenes, files):
    if files:
        paths = [Path(f) for f in files]
    else:
        paths = [Path(memory)] + sorted(Path(scenes).glob("*.md"))
    entries = []
    for p in paths:
        if p.exists():
            entries.extend(mem_scan.enrich(e) for e in mem_scan.split_long(mem_scan.parse_entries(p)))
    return paths, entries


def run_conflicts(entries, top):
    pairs, df = mem_scan.pair_candidates(entries)
    results = []
    for (i, j), shared in pairs.items():
        if entries[i]["file"] == entries[j]["file"] and entries[i]["line"] == entries[j]["line"]:
            continue
        r = mem_scan.judge_pair(entries[i], entries[j], shared, df)
        if r:
            r["channel"] = "entity"
            r["_pair"] = (i, j)
            results.append(r)
    results.sort(key=lambda r: -r["score"])
    return results[:top], len(pairs)


def merge_semantic(entity_conflicts, semantic_conflicts):
    """语义通道与实体通道并联：同条目对去重，标注 channel。

    同对双命中 → channel=both，保留实体判定（豁免/档位以实体为准，
    语义数值证据并入 numeric_conflicts）；语义独有 → channel=semantic。
    """
    def line_key(c):
        ka = (c["a"]["file"], c["a"]["line"])
        kb = (c["b"]["file"], c["b"]["line"])
        return (ka, kb) if ka <= kb else (kb, ka)

    by_pair = {}
    for c in entity_conflicts:
        by_pair[line_key(c)] = c
    merged = list(entity_conflicts)
    for sc in semantic_conflicts:
        pair = line_key(sc)
        if pair in by_pair:
            ec = by_pair[pair]
            ec["channel"] = "both"
            ec["semantic_sim"] = sc["semantic_sim"]
            ec["semantic_backend"] = sc["semantic_backend"]
            have = {(u, v) for u, v, _ in ec["numeric_conflicts"]}
            for item in sc["numeric_conflicts"]:
                if (item[0], item[1]) not in have:
                    ec["numeric_conflicts"].append(item)
            if "numeric_conflict" in sc["signals"] and "numeric_conflict" not in ec["signals"]:
                ec["signals"].append("numeric_conflict")
        else:
            merged.append(sc)
            by_pair[pair] = sc
    merged.sort(key=lambda r: -r["score"])
    return merged


def merge_clusters(entity_clusters, semantic_clusters):
    """巩固簇并联：语义簇成员集与实体簇重叠过半的并入标注，否则单列。"""
    out = []
    for c in entity_clusters:
        c.setdefault("channel", "entity")
        out.append(c)
    ent_member_sets = []
    for c in entity_clusters:
        ent_member_sets.append({(m["file"], m["line"]) for m in c["members"]})
    for sc in semantic_clusters:
        sm = {(m["file"], m["line"]) for m in sc["members"]}
        overlapped = False
        for k, em in enumerate(ent_member_sets):
            if sm and len(sm & em) >= max(1, len(sm) // 2):
                out[k]["channel"] = "both"
                overlapped = True
                break
        if not overlapped:
            out.append(sc)
    return out


def record_history(report):
    """健康分趋势：每次默认全量运行追加一行（分项扣分+条目数+语义元数据）。"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    h = report["health"]
    rec = {"date": report["today"], "score": h["score"], "band": h["band"],
           "entries": report["entries"],
           "deductions": {d["key"]: d["subtotal"] for d in h["score_details"]},
           "conflicts": report["conflicts_total"], "exempt": report["exempt_total"],
           "clusters": len(report["consolidate"]),
           "semantic_backend": report.get("semantic", {}).get("backend")}
    with HISTORY_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def trend_table(n=12):
    if not HISTORY_PATH.exists():
        return "（尚无健康历史记录，跑一次 mem_tool 后生成）"
    recs = []
    for line in HISTORY_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                recs.append(json.loads(line))
            except ValueError:
                continue
    recs = recs[-n:]
    L = ["## 健康分趋势（最近 %d 次）" % len(recs),
         "| 日期 | 健康分 | 分档 | 条目 | 冲突 | 豁免 | 簇 | 变化 |",
         "|---|---|---|---|---|---|---|---|"]
    prev = None
    for r in recs:
        delta = "" if prev is None else f"{r['score'] - prev:+.1f}"
        L.append(f"| {r['date']} | {r['score']} | {r['band']} | {r['entries']} | "
                 f"{r['conflicts']} | {r['exempt']} | {r['clusters']} | {delta} |")
        prev = r["score"]
    return "\n".join(L)


def health_score(conflicts, expired, temporal, heat, clusters, weights):
    grades = {"A": 0, "B": 0, "C": 0}
    sem_b = 0
    exempt_n = 0
    for c in conflicts:
        if c.get("exempt"):
            exempt_n += 1
        elif c["grade"] == "B" and c.get("channel") == "semantic":
            sem_b += 1
        else:
            grades[c["grade"]] = grades.get(c["grade"], 0) + 1
    t_ended = sum(1 for f in temporal if f["kind"] == "interval_ended_unmarked")
    t_overlap = sum(1 for f in temporal if f["kind"] == "interval_overlap")
    lines = [
        ("conflict_a", "冲突 A 档", grades.get("A", 0)),
        ("conflict_b", "冲突 B 档", grades.get("B", 0)),
        ("conflict_b_semantic", "冲突 B 档（语义独有·弱证据）", sem_b),
        ("conflict_c", "冲突 C 档（重复）", grades.get("C", 0)),
        ("annotated_exempt", "已标注·已处置（豁免）", exempt_n),
        ("expired_unmarked", "过期未标", len(expired)),
        ("temporal_ended", "时序区间已结束未标", t_ended),
        ("temporal_overlap", "时序同日重叠异值", t_overlap),
        ("demote_candidate", "降层候选（分层债）", len(heat["demote_candidates"])),
        ("consolidate_cluster", "巩固簇（碎片化）", len(clusters)),
    ]
    details = []
    total_deduct = 0.0
    for key, label, count in lines:
        unit = weights[key]
        subtotal = round(unit * count, 2)
        total_deduct += subtotal
        details.append({"key": key, "label": label, "count": count,
                        "unit": unit, "subtotal": subtotal})
    score = max(0.0, round(100.0 - total_deduct, 2))
    band = next(name for floor, name in BANDS if score >= floor)
    return {"score": score, "band": band, "base": 100.0,
            "total_deduction": round(total_deduct, 2),
            "weights": weights, "score_details": details,
            "promote_candidates_not_deducted": len(heat["promote_candidates"])}


def action_order(conflicts, expired, temporal, heat, clusters):
    """建议处置顺序：先处置有证据的真问题，再清分层债，最后评估机会项。"""
    steps = []
    a = [c for c in conflicts if c["grade"] == "A"]
    b = [c for c in conflicts if c["grade"] == "B"]
    c_ = [c for c in conflicts if c["grade"] == "C"]
    t_a = [f for f in temporal if f["kind"] == "interval_ended_unmarked"]
    t_b = [f for f in temporal if f["kind"] == "interval_overlap"]
    if a:
        steps.append(f"1. A 档冲突 {len(a)} 对：核对原文证据后按判定建议处置（旧条标 ·已过时 并注取代关系）")
    if expired:
        steps.append(f"2. 过期未标 {len(expired)} 条：标 ·已完结/·已过期 或续期后更新日期")
    if t_a:
        steps.append(f"3. 时序区间已结束未标 {len(t_a)} 处：旧条标 ·已过时 并注 valid 区间")
    if b:
        steps.append(f"4. B 档冲突 {len(b)} 对：逐对人工裁决（先核对象再核数值），裁决后升级 A 档处置或销案")
    if t_b:
        steps.append(f"5. 时序同日重叠 {len(t_b)} 处：人工裁决哪个值现行")
    if c_:
        steps.append(f"6. C 档重复 {len(c_)} 对：列待删清单，经确认后删重复条")
    if heat["demote_candidates"]:
        steps.append(f"7. 降层候选 {len(heat['demote_candidates'])} 条：评估是否沉到场景文件（只建议，搬家须确认）")
    if clusters:
        steps.append(f"8. 巩固簇 {len(clusters)} 簇：按 motive 裁决合成结论条或互加引用")
    if heat["promote_candidates"]:
        steps.append(f"9. 升层候选 {len(heat['promote_candidates'])} 条：评估场景热规矩是否进核心 MEMORY（机会项，不扣分）")
    exempt_n = sum(1 for c in conflicts if c.get("exempt"))
    if exempt_n:
        steps.append(f"附：已标注·已处置 {exempt_n} 对已豁免不计分，无需处置（复扫时自动降级）")
    if not steps:
        steps.append("无待处置项，记忆状态干净。")
    return steps


def render_md(r):
    h = r["health"]
    L = [f"# 记忆健康报告（{r['today']}）",
         "",
         "## 总览",
         f"- 扫描 {len(r['scanned_files'])} 文件、{r['entries']} 条记忆（只读，未改任何记忆）",
         f"- **健康分：{h['score']} / 100（{h['band']}）**，扣分合计 {h['total_deduction']}",
         f"- 冲突 {r.get('conflicts_total', len(r['conflicts']))} 对 · 已标注豁免 {r.get('exempt_total', len(r.get('annotated_exempt', [])))} 对"
         f" · 过期未标 {len(r['expired_unmarked'])} · 时序 {len(r['temporal'])}"
         f" · 升层候选 {len(r['heat']['promote_candidates'])} · 降层候选 {len(r['heat']['demote_candidates'])}"
         f" · 巩固簇 {len(r['consolidate'])}",
         "",
         "### 健康分扣分明细（权重可经 --weights 覆盖）",
         "| 类别 | 数量 | 单价 | 小计 |",
         "|---|---|---|---|"]
    for d in h["score_details"]:
        unit_s = "0" if d["unit"] == 0 else f"-{d['unit']}"
        sub_s = "0" if d["subtotal"] == 0 else f"-{d['subtotal']}"
        L.append(f"| {d['label']} | {d['count']} | {unit_s} | {sub_s} |")
    L.append(f"| 升层候选（机会项，不扣分） | {h['promote_candidates_not_deducted']} | 0 | 0 |")
    sem = r.get("semantic", {})
    if sem:
        L.append(f"- 语义通道：后端 {sem.get('backend')}，候选对 {sem.get('candidate_pairs')}，"
                 f"语义冲突 {sem.get('semantic_conflicts', 0)} 对（与实体并联去重），"
                 f"缓存命中 {sem.get('cache_hits')}/未命中 {sem.get('cache_misses')}")
    L += ["", "## 一、冲突裁决清单"]
    if not r["conflicts"]:
        L.append("（无真冲突）")
    for n, c in enumerate(r["conflicts"], 1):
        chan = c.get("channel", "entity")
        sim_s = f" 语义相似={c['semantic_sim']}" if c.get("semantic_sim") is not None else ""
        L.append(f"### {n}. [{c['grade']}档] score={c['score']} 通道={chan}{sim_s} 信号={','.join(c['signals'])}")
        L.append(f"- 判定建议：{c['verdict']}")
        d = c["score_details"]
        L.append(f"- 打分：相似度 {d['similarity']} + 实体 {d['entity_boost']} + 信号 {d['signal_boost']}"
                 f"；共同实体 {d['shared_entities']}")
        if c["numeric_conflicts"]:
            L.append(f"- 数值冲突：{c['numeric_conflicts']}")
        L.append(f"- A：{c['a']['file']}:{c['a']['line']}（{c['a']['date']}）{c['a']['excerpt']}")
        L.append(f"- B：{c['b']['file']}:{c['b']['line']}（{c['b']['date']}）{c['b']['excerpt']}")
        L.append("")
    exempt = r.get("annotated_exempt", [])
    L.append("### 已标注·已处置（豁免，不扣分）")
    if not exempt:
        L.append("（无）")
    for n, c in enumerate(exempt, 1):
        L.append(f"#### E{n}. [原{c.get('grade_raw', '?')}档] score={c['score']} 信号={','.join(c['signals'])}")
        L.append(f"- 豁免：{c['verdict']}")
        L.append(f"- A：{c['a']['file']}:{c['a']['line']}（{c['a']['date']}）{c['a']['excerpt']}")
        L.append(f"- B：{c['b']['file']}:{c['b']['line']}（{c['b']['date']}）{c['b']['excerpt']}")
        L.append("")
    L.append("## 二、过期与时序")
    L.append("### 过期未标（到期日已过、无完结标记）")
    if not r["expired_unmarked"]:
        L.append("（无）")
    for f in r["expired_unmarked"]:
        L.append(f"- {f['file']}:{f['line']} 到期 {f['expired_on']}：{f['excerpt']}")
    L.append("")
    L.append("### 时序区间（Graphiti 三时映射）")
    if not r["temporal"]:
        L.append("（无）")
    for n, f in enumerate(r["temporal"], 1):
        L.append(f"#### T{n}. [{f['grade']}档] {f['kind']} 实体={f['entity']}")
        L.append(f"- 区间：valid {f['valid_from']} → {f['valid_to']}；{f['old_value']}{f['unit']} → {f['new_value']}{f['unit']}")
        L.append(f"- 建议：{f['suggestion']}")
        L.append(f"- 旧：{f['older']['file']}:{f['older']['line']} {f['older']['excerpt']}")
        L.append(f"- 新：{f['newer']['file']}:{f['newer']['line']} {f['newer']['excerpt']}")
        L.append("")
    L.append("## 三、升降层建议（MemoryOS heat + Letta 分层映射）")
    L.append(f"注：{r['heat']['note']}")
    L.append("### 升层候选（场景热条目，建议评估是否进核心 MEMORY）")
    if not r["heat"]["promote_candidates"]:
        L.append("（无）")
    for x in r["heat"]["promote_candidates"]:
        L.append(f"- heat={x['heat']} {x['file']}:{x['line']} {x['excerpt']}")
    L.append("### 降层候选（核心冷条目，建议评估是否沉到场景）")
    if not r["heat"]["demote_candidates"]:
        L.append("（无）")
    for x in r["heat"]["demote_candidates"]:
        L.append(f"- heat={x['heat']} {x['file']}:{x['line']} {x['excerpt']}")
    L += ["", "## 四、巩固簇（HippoRAG PPR + A-MEM 邻居进化映射）"]
    if not r["consolidate"]:
        L.append("（无）")
    for n, c in enumerate(r["consolidate"], 1):
        L.append(f"### C{n}. motive={c['motive']} size={c['size']} cohesion={c['cohesion_ppr']} 通道={c.get('channel', 'entity')}")
        L.append(f"- 共享实体：{c['shared_entities']}；文件：{[Path(f).name for f in c['files']]}")
        L.append(f"- 建议：{c['suggestion']}")
        for m in c["members"]:
            L.append(f"  - {m['file']}:{m['line']} {m['excerpt']}")
        L.append("")
    L.append("## 五、建议处置顺序")
    for s in r["action_order"]:
        L.append(f"- {s}")
    L.append("")
    L.append("处置走 memory_curator 既有流程：A 档核对原文证据后执行，B/C 档与删除类动作等确认。本报告只侦测，不改记忆。")
    if r.get("trend"):
        L += ["", r["trend"]]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--memory", default="MEMORY.md")
    ap.add_argument("--scenes", default="scenes")
    ap.add_argument("--files", nargs="*", help="直接指定文件列表（测试用）")
    ap.add_argument("--today", default=None)
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--weights", default=None, help="健康分权重 JSON 覆盖文件")
    ap.add_argument("--semantic", default="tfidf", choices=["tfidf", "embed", "off"],
                    help="语义通道后端：tfidf（默认，纯 stdlib）/ embed（可选 fastembed）/ off")
    ap.add_argument("--trend", type=int, default=0, help="报告附带最近 N 次健康分趋势（0=不附带）")
    ap.add_argument("--no-history", action="store_true", help="本次运行不写入健康历史")
    ap.add_argument("--json", default=None)
    ap.add_argument("--md", default=None)
    args = ap.parse_args()
    today = date.fromisoformat(args.today) if args.today else date.today()
    weights = dict(WEIGHTS)
    if args.weights:
        weights.update(json.loads(Path(args.weights).read_text(encoding="utf-8")))
    paths, entries = load_entries(args.memory, args.scenes, args.files)
    # 健康分按全量侦测计数（不受 --top 展示截断影响）；展示列表再切片
    entity_conflicts, n_pairs = run_conflicts(entries, 10 ** 6)
    expired = mem_scan.expiry_flags(entries, today)
    temporal = mem_evolve.temporal_scan(entries, today)
    heat_full = mem_evolve.heat_scan(entries, today, top=10 ** 6)
    entity_clusters = mem_evolve.consolidate_scan(entries, top=10 ** 6)
    semantic_meta = {}
    if args.semantic != "off":
        backend = mem_semantic.make_backend(args.semantic, state_dir=STATE_DIR)
        sem_conflicts, sem_clusters, semantic_meta = mem_semantic.semantic_scan(entries, backend=backend)
        semantic_meta["semantic_conflicts"] = len(sem_conflicts)
        semantic_meta["semantic_clusters"] = len(sem_clusters)
        conflicts_full = merge_semantic(entity_conflicts, sem_conflicts)
        clusters_full = merge_clusters(entity_clusters, sem_clusters)
    else:
        conflicts_full = entity_conflicts
        clusters_full = entity_clusters
        semantic_meta = {"backend": "off"}
    health = health_score(conflicts_full, expired, temporal, heat_full, clusters_full, weights)
    true_full = [c for c in conflicts_full if not c.get("exempt")]
    exempt_full = [c for c in conflicts_full if c.get("exempt")]
    conflicts = true_full[: args.top]
    annotated_exempt = exempt_full[: args.top]
    heat = {**heat_full,
            "promote_candidates": heat_full["promote_candidates"][: args.top],
            "demote_candidates": heat_full["demote_candidates"][: args.top],
            "top_hot": heat_full["top_hot"][: args.top]}
    clusters = clusters_full[: args.top]
    for c in conflicts_full:
        c.pop("_pair", None)
    for c in clusters_full:
        c.pop("_members", None)
    report = {
        "tool": "mem_tool", "version": "1.2",
        "semantic": semantic_meta,
        "scanned_files": [str(p) for p in paths],
        "entries": len(entries),
        "candidate_pairs_considered": n_pairs,
        "today": today.isoformat(),
        "health": health,
        "conflicts": conflicts,
        "conflicts_total": len(true_full),
        "annotated_exempt": annotated_exempt,
        "exempt_total": len(exempt_full),
        "expired_unmarked": expired,
        "temporal": temporal,
        "heat": heat,
        "consolidate": clusters,
        "action_order": action_order(conflicts_full, expired, temporal, heat_full, clusters_full),
    }
    if not args.files and not args.no_history:
        record_history(report)
    if args.trend:
        report["trend"] = trend_table(args.trend)
    md = render_md(report)
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.md:
        Path(args.md).write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
