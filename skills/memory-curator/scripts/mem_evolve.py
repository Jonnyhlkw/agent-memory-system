#!/usr/bin/env python3
"""mem_evolve.py — 记忆时序/热度/巩固侦测（借鉴多项目机制，2026-12-10 合并升级）

只读扫描 MEMORY.md + scenes/*.md，输出三类建议清单（Markdown + JSON）。
绝不写入任何记忆文件；处置走 memory_curator 既有流程（A/B/C 三档，改记忆须人工裁决）。

借鉴机制（均仅读源码提炼、未运行其代码）：
1. Graphiti（getzep/graphiti，Apache-2.0）时序边：事实带 valid_at（成真时刻）/
   invalid_at（失效时刻）/ expired_at（系统标记失效的交易时刻）三时，旧边被新事实
   invalidate 而非删除。本脚本映射：按（实体+属性）构建值时间线，推断每条的
   valid_from/valid_to，报「区间已结束未标失效」与「区间重叠异值」。
2. MemoryOS（BAI-LAB/MemoryOS，Apache-2.0）热度公式 H=α·N_visit+β·L_interaction
   +γ·R_recency（R=exp(-Δt/τ)）+ Letta/MemGPT core/archival 分层。本脚本映射：
   heat = 重要性(规矩/底线类词) + 中心性(实体图度数) + 时效衰减 + 跨文件引用；
   无访问日志，N_visit 以跨条目引用数代理（报告中明示）。输出升层（场景→核心）
   与降层（核心→场景）候选，只建议不动文件。
3. HippoRAG（OSU-NLP-Group/HippoRAG，MIT）Personalized PageRank 图邻居扩展 +
   A-MEM（agiresearch/A-mem，MIT）邻居进化（strengthen/update_neighbor）+
   LangMem consolidate + MemOS Dream motive 标签。本脚本映射：实体共现图上跑 PPR，
   按图连通+相似度聚簇，报「碎片巩固簇」并给 motive（重复碎片/同实体多文件散布/
   结论未沉淀）。

与 mem_scan.py 的分工：mem_scan 做配对冲突+单条过期；本脚本做区间/分层/簇三类
mem_scan 不覆盖的侦测。两者可并跑，清单合并裁决。

用法：
  mem_evolve.py [--memory ./MEMORY.md] [--scenes ./scenes]
                [--today YYYY-MM-DD] [--mode all|temporal|heat|consolidate]
                [--top N] [--json out.json] [--md out.md]
"""
import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mem_scan import (  # noqa: E402  复用既有解析层（只读）
    ANNOTATION_MARKERS, DATE_RE, NUM_RE, parse_entries, split_long, enrich, jaccard, tokens,
)

# 时序「旧条已标失效」判定词表：本脚本原有 + mem_scan 失效标注词表 + 裸「关闭」
# （2026-12-10 与 mem_scan 豁免口径对齐，避免已标注旧条在时序侧重复报）。
DONE_MARKERS = list(dict.fromkeys(
    ["已完结", "已过时", "已过期", "已停止", "已停", "停更", "已完结",
     "废除", "取代", "已改", "改为", "作废", "放弃", "封存", "退役", "下线",
     "关闭"] + ANNOTATION_MARKERS))
STAKES_WORDS = ["规矩", "底线", "铁律", "禁止", "绝不", "必须", "付费", "确认",
                "密码", "账号", "封号", "风险", "截止", "到期", "红线", "死线"]
RULE_WORDS = ["他定", "定：", "规矩", "以后", "一律", "默认"]


def load_entries(args):
    if args.files:
        paths = [Path(f) for f in args.files]
    else:
        paths = [Path(args.memory)] + sorted(Path(args.scenes).glob("*.md"))
    entries = []
    for p in paths:
        if p.exists():
            entries.extend(enrich(e) for e in split_long(parse_entries(p)))
    return paths, entries


def entry_date(e):
    """条目日期：取首个非未来日期（未来日期多为截止日，不作条目日期）。"""
    past = [d for d in e["dates"] if d <= date.today()]
    return past[0] if past else (e["dates"][0] if e["dates"] else None)


def num_attrs(entry):
    out = []
    for m in NUM_RE.finditer(entry["text"]):
        if not m.group(2):
            continue
        pre = entry["text"][max(0, m.start() - 8):m.start()]
        out.append((m.group(2).lower(), float(m.group(1).replace(",", "")), tokens(pre)))
    return out


# ---------- 1. 时序有效期（Graphiti 三时映射） ----------
def temporal_scan(entries, today):
    """按（共享实体+同属性数值）建时间线，推断 valid 区间。"""
    # 收集 (entity, unit, attr_tokens) -> [(date, value, entry)]
    timelines = defaultdict(list)
    df = Counter()
    for e in entries:
        for ent in e["entities"]:
            df[ent] += 1
    for idx, e in enumerate(entries):
        d = entry_date(e)
        if d is None:
            continue
        strong = [s for s in e["entities"]
                   if s.startswith(("q:", "c:", "d:")) or df.get(s, 99) <= 4]
        for unit, val, attr in num_attrs(e):
            attr_key = frozenset(a for a in attr if len(a) >= 1)
            for ent in strong:
                timelines[(ent, unit, attr_key)].append((d, val, idx))
    findings = []
    seen_pairs = set()
    for (ent, unit, attr_key), items in timelines.items():
        # 同日同值去重
        uniq = {}
        for d, v, idx in items:
            uniq.setdefault((d, v), idx)
        seq = sorted((d, v, idx) for (d, v), idx in uniq.items())
        if len({v for _, v, _ in seq}) < 2:
            continue  # 值未变，无时序问题
        # 构建区间：每个值 valid_from=其日期，valid_to=下一异值日期
        for i in range(len(seq) - 1):
            d0, v0, i0 = seq[i]
            d1, v1, i1 = seq[i + 1]
            if v0 == v1:
                continue
            key = tuple(sorted((i0, i1)))
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            older, newer = entries[i0], entries[i1]
            if older["file"] == newer["file"] and older["line"] == newer["line"]:
                continue  # 同一条目拆分片内的多值是变更叙述，不是区间冲突
            older_done = any(m in older["text"] for m in DONE_MARKERS)
            same_day = d0 == d1
            if same_day:
                kind = "interval_overlap"
                suggestion = (f"同日（{d0}）同属性两值 {v0}{unit} vs {v1}{unit}，"
                              "区间重叠，须人工裁决哪个现行")
                grade = "B"
            elif older_done:
                continue  # 旧值已标失效，时序干净
            else:
                kind = "interval_ended_unmarked"
                suggestion = (f"旧值 {v0}{unit} 的有效期应止于 {d1}（被 {v1}{unit} 取代），"
                              f"建议给旧条标 ·已过时 并注 valid {d0}→{d1}；新条 valid_from={d1}")
                grade = "A"
            findings.append({
                "kind": kind, "grade": grade,
                "entity": ent, "unit": unit,
                "valid_from": d0.isoformat(), "valid_to": d1.isoformat(),
                "old_value": v0, "new_value": v1,
                "suggestion": suggestion,
                "older": {"file": older["file"], "line": older["line"],
                          "excerpt": older["text"][:180]},
                "newer": {"file": newer["file"], "line": newer["line"],
                          "excerpt": newer["text"][:180]},
            })
    findings.sort(key=lambda f: (f["grade"], f["valid_to"]))
    return findings


# ---------- 2. 热度分层（MemoryOS heat + Letta core/archival 映射） ----------
ACCESS_LOG_PATH = Path(__file__).resolve().parent.parent / "state" / "access-log.jsonl"
MIN_LOG_RECORDS = 20


def _load_access_counts(entries):
    """访问日志 → 每条目访问计数（文件匹配 + 锚点子串匹配条目文本）。

    返回 (counts, n_records)。日志缺失/太少时 counts 全零、由调用方回退代理。
    """
    counts = [0] * len(entries)
    if not ACCESS_LOG_PATH.exists():
        return counts, 0
    recs = []
    for line in ACCESS_LOG_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                recs.append(json.loads(line))
            except ValueError:
                continue
    if len(recs) < MIN_LOG_RECORDS:
        return counts, len(recs)
    by_file = defaultdict(list)
    for idx, e in enumerate(entries):
        by_file[Path(e["file"]).name].append(idx)
    for r in recs:
        fname = Path(r.get("file", "")).name
        anchor = (r.get("anchor") or "").strip()
        for idx in by_file.get(fname, []):
            if not anchor or anchor in entries[idx]["text"]:
                counts[idx] += 1
    return counts, len(recs)


def heat_scan(entries, today, top=15):
    # 实体度数（图中心性代理）与跨文件引用
    ent_entries = defaultdict(set)
    for idx, e in enumerate(entries):
        for ent in e["entities"]:
            ent_entries[ent].add(idx)
    access_counts, n_access_recs = _load_access_counts(entries)
    use_access = n_access_recs >= MIN_LOG_RECORDS
    max_access = max(access_counts) if access_counts else 0
    heats = []
    for idx, e in enumerate(entries):
        d = entry_date(e)
        age_days = (today - d).days if d else 365
        recency = math.exp(-max(age_days, 0) / 30.0)  # τ=30 天（MemoryOS exp 衰减映射）
        centrality = sum(len(ent_entries[ent]) - 1 for ent in e["entities"])
        centrality = min(centrality, 30) / 30.0
        cross_file = max(len({entries[j]["file"] for ent in e["entities"]
                          for j in ent_entries[ent]}) - 1, 0)
        cross_file = min(cross_file, 5) / 5.0
        stakes = min(sum(1 for w in STAKES_WORDS if w in e["text"]), 4) / 4.0
        rule = 1.0 if any(w in e["text"] for w in RULE_WORDS) else 0.0
        done = any(m in e["text"] for m in DONE_MARKERS)
        # H = α·引用/访问 + β·重要性 + γ·时效（MemoryOS α/β/γ 结构，权重按本系统标定）
        # 访问日志达标时：α 分量 = 0.20·真访问 + 0.10·引用中心性；否则全引用代理
        access = (access_counts[idx] / max_access) if (use_access and max_access) else 0.0
        if use_access:
            heat = 0.20 * access + 0.10 * centrality + 0.15 * cross_file + 0.25 * stakes + 0.10 * rule + 0.20 * recency
        else:
            heat = 0.30 * centrality + 0.15 * cross_file + 0.25 * stakes + 0.10 * rule + 0.20 * recency
        if done:
            heat *= 0.3  # 已失效条目热度打折（MemOS Dream decay 映射）
        heats.append({
            "heat": round(heat, 3),
            "details": {"access": round(access, 3), "access_count": access_counts[idx],
                        "centrality": round(centrality, 3), "cross_file": round(cross_file, 3),
                        "stakes": round(stakes, 3), "rule": rule,
                        "recency": round(recency, 3), "age_days": age_days, "done": done},
            "file": e["file"], "line": e["line"], "heading": e.get("heading", ""),
            "in_core": Path(e["file"]).name == "MEMORY.md",
            "excerpt": e["text"][:160],
        })
    heats.sort(key=lambda h: -h["heat"])
    # 阈值门：升层只报真热（>=0.30），降层只报真冷（<=0.25），中间带不打扰裁决
    promote = [h for h in heats if not h["in_core"] and not h["details"]["done"]
               and h["heat"] >= 0.30][:top]
    demote = sorted([h for h in heats if h["in_core"] and h["heat"] <= 0.25
                     and h["details"]["rule"] == 0 and h["details"]["stakes"] < 0.5
                     and "场景索引" not in h.get("heading", "")
                     and "常驻规矩" not in h.get("heading", "")
                     and not h["excerpt"].lstrip().startswith("`")],
                    key=lambda h: h["heat"])[:top]
    if use_access:
        note = (f"访问日志 {n_access_recs} 条已达标：N_visit 用真访问计数（mem_access.py 记录，"
                f"权重 0.20）+引用中心性（0.10）；热度只作分层建议，升降层须人工裁决")
    else:
        note = (f"访问日志 {n_access_recs} 条未达 {MIN_LOG_RECORDS} 条门槛：N_visit 仍以实体跨条目"
                f"引用数代理（真访问数据积累中，见 mem_access.py）；热度只作分层建议，升降层须人工裁决")
    return {"top_hot": heats[:top], "promote_candidates": promote,
            "demote_candidates": demote, "access_records": n_access_recs,
            "access_source": "log" if use_access else "citation_proxy",
            "note": note}


# ---------- 3. 巩固簇（HippoRAG PPR + A-MEM 邻居进化映射） ----------
def build_graph(entries):
    """实体共现图：节点=条目，边=共享强实体（权重=共享数）。"""
    df = Counter()
    for e in entries:
        for ent in e["entities"]:
            df[ent] += 1
    adj = defaultdict(dict)
    by_ent = defaultdict(list)
    for idx, e in enumerate(entries):
        if "场景索引" in e.get("heading", "") or e["text"].lstrip().startswith("`"):
            continue  # 路由索引行不是记忆事实，不建边
        if len(e["text"]) < 60 and re.match(r"^[^【]{0,24}\d+\s*[：:]", e["text"]):
            continue  # 枚举列表行（如「巴巴多斯 1：…」）共享实体是数据非主题，不成簇
        for ent in e["entities"]:
            # 引号/代码实体是主题级，容忍高频；普通词/域名实体 >4 条即泛用，不建边
            limit = 12 if ent.startswith(("q:", "c:")) else 4
            if df[ent] <= limit:
                by_ent[ent].append(idx)
    for ent, idxs in by_ent.items():
        for i in range(len(idxs)):
            for j in range(i + 1, len(idxs)):
                a, b = idxs[i], idxs[j]
                adj[a][b] = adj[a].get(b, 0) + 1
                adj[b][a] = adj[b].get(a, 0) + 1
    return adj


def ppr(adj, seeds, alpha=0.85, iters=30):
    """Personalized PageRank（HippoRAG graph_search 映射，纯 python 实现）。"""
    n = max(adj.keys()) + 1 if adj else 0
    if n == 0:
        return {}
    rank = {i: 0.0 for i in range(n)}
    restart = {s: 1.0 / len(seeds) for s in seeds if s < n}
    for s, v in restart.items():
        rank[s] = v
    for _ in range(iters):
        new = {i: (1 - alpha) * restart.get(i, 0.0) for i in range(n)}
        for u, nbrs in adj.items():
            if rank[u] == 0 or not nbrs:
                continue
            total_w = sum(nbrs.values())
            for v, w in nbrs.items():
                new[v] += alpha * rank[u] * w / total_w
        rank = new
    return rank


def consolidate_scan(entries, top=12):
    adj = build_graph(entries)
    # 连通分量（弱连通）作簇候选，再用 PPR 邻居强度过滤
    visited = set()
    clusters = []
    for start in list(adj.keys()):
        if start in visited:
            continue
        stack, comp = [start], []
        while stack:
            u = stack.pop()
            if u in visited:
                continue
            visited.add(u)
            comp.append(u)
            stack.extend(adj[u].keys())
        if len(comp) < 3:
            continue
        # 大分量用 PPR 种子邻域切分（HippoRAG 映射）：种子+PPR 前 12 邻居成簇，余下继续切
        subcomps = []
        if len(comp) > 20:
            remaining = set(comp)
            while len(remaining) >= 3:
                seed0 = max(remaining, key=lambda i: sum(adj[i].values()))
                ranks0 = ppr(adj, [seed0])
                neigh = sorted(remaining, key=lambda i: -ranks0.get(i, 0))[:12]
                if len(neigh) < 3:
                    break
                subcomps.append(neigh)
                remaining -= set(neigh)
        else:
            subcomps = [comp]
        for comp in subcomps:
            files = {entries[i]["file"] for i in comp}
            ent_count = Counter()
            for i in comp:
                for ent in entries[i]["entities"]:
                    ent_count[ent] += 1
            shared = [ent for ent, c in ent_count.items() if c >= 2]
            if not shared:
                continue
            seed = max(comp, key=lambda i: sum(adj[i].values()))
            ranks = ppr(adj, [seed])
            possible = len(comp) * (len(comp) - 1) / 2
            comp_set = set(comp)
            actual = sum(1 for i in comp for j in adj[i] if j in comp_set and i < j)
            cohesion = round(actual / possible, 3) if possible else 0.0
            ordered = sorted(comp, key=lambda i: -ranks.get(i, 0))
            consolidated = False
            for i in comp:
                for j in comp:
                    if i != j and entries[j]["tokens"]:
                        cov = len(entries[j]["tokens"] & entries[i]["tokens"]) / len(entries[j]["tokens"])
                        if cov >= 0.8 and len(entries[i]["text"]) > 300:
                            consolidated = True
            if consolidated:
                continue
            if len(files) >= 2:
                motive = "同实体多文件散布"
            elif len(comp) >= 5:
                motive = "结论未沉淀（多碎片无汇总条）"
            else:
                motive = "重复碎片"
            clusters.append({
                "size": len(comp), "files": sorted(files), "cohesion_ppr": cohesion,
                "shared_entities": shared[:6], "motive": motive,
                "suggestion": "人工裁决：合成一条结论条（保留各条 provenance 链接），或维持散布并互加引用",
                "members": [{"file": entries[i]["file"], "line": entries[i]["line"],
                             "ppr": round(ranks.get(i, 0), 4),
                             "excerpt": entries[i]["text"][:140]} for i in ordered[:8]],
            })
    clusters.sort(key=lambda c: -(c["size"] * c["cohesion_ppr"]))
    return clusters[:top]


def render_md(r):
    L = [f"# 记忆演化侦测清单（{r['today']}）",
         f"扫描 {len(r['scanned_files'])} 文件、{r['entries']} 条。只读侦测，未改任何记忆。",
         "", "## 一、时序有效期（Graphiti 三时映射）"]
    if not r["temporal"]:
        L.append("（无）")
    for n, f in enumerate(r["temporal"], 1):
        L.append(f"### T{n}. [{f['grade']}档] {f['kind']} 实体={f['entity']}")
        L.append(f"- 区间：valid {f['valid_from']} → {f['valid_to']}；{f['old_value']}{f['unit']} → {f['new_value']}{f['unit']}")
        L.append(f"- 建议：{f['suggestion']}")
        L.append(f"- 旧：{f['older']['file']}:{f['older']['line']} {f['older']['excerpt']}")
        L.append(f"- 新：{f['newer']['file']}:{f['newer']['line']} {f['newer']['excerpt']}")
        L.append("")
    L.append("## 二、热度分层（MemoryOS heat + Letta 分层映射）")
    L.append(f"注：{r['heat']['note']}")
    L.append("### 升层候选（场景热条目，建议评估是否进核心 MEMORY）")
    for h in r["heat"]["promote_candidates"]:
        L.append(f"- heat={h['heat']} {h['file']}:{h['line']} {h['excerpt']}")
    L.append("### 降层候选（核心冷条目，建议评估是否沉到场景）")
    for h in r["heat"]["demote_candidates"]:
        L.append(f"- heat={h['heat']} {h['file']}:{h['line']} {h['excerpt']}")
    L.append("")
    L.append("## 三、巩固簇（HippoRAG PPR + A-MEM 邻居进化映射）")
    if not r["consolidate"]:
        L.append("（无）")
    for n, c in enumerate(r["consolidate"], 1):
        L.append(f"### C{n}. motive={c['motive']} size={c['size']} cohesion={c['cohesion_ppr']}")
        L.append(f"- 共享实体：{c['shared_entities']}；文件：{[Path(f).name for f in c['files']]}")
        L.append(f"- 建议：{c['suggestion']}")
        for m in c["members"]:
            L.append(f"  - {m['file']}:{m['line']} {m['excerpt']}")
        L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--memory", default="MEMORY.md")
    ap.add_argument("--scenes", default="scenes")
    ap.add_argument("--files", nargs="*")
    ap.add_argument("--today", default=None)
    ap.add_argument("--mode", default="all", choices=["all", "temporal", "heat", "consolidate"])
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--json", default=None)
    ap.add_argument("--md", default=None)
    args = ap.parse_args()
    today = date.fromisoformat(args.today) if args.today else date.today()
    paths, entries = load_entries(args)
    report = {"scanned_files": [str(p) for p in paths], "entries": len(entries),
              "today": today.isoformat(), "temporal": [], "heat": {"promote_candidates": [], "demote_candidates": [], "top_hot": [], "note": ""},
              "consolidate": []}
    if args.mode in ("all", "temporal"):
        report["temporal"] = temporal_scan(entries, today)
    if args.mode in ("all", "heat"):
        report["heat"] = heat_scan(entries, today, top=args.top)
    if args.mode in ("all", "consolidate"):
        report["consolidate"] = consolidate_scan(entries, top=args.top)
    md = render_md(report)
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.md:
        Path(args.md).write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
