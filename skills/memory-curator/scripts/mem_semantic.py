#!/usr/bin/env python3
"""mem_semantic.py — 记忆语义侦测层（2026-12-10 持续升级）

给 mem_tool 的冲突/巩固侦测补语义通道，专抓「换说法」的同义冲突
（如「备份保留 3 天」vs「备份留一周」），
实体共现法对这类对子无共享实体、必然漏报。

两条后端（先实测再定，见 UPGRADE2 报告）：
  tfidf   纯 stdlib：中文数字归一（成/百分之/中文数词→阿拉伯数字）+
          别名归一（如 US→美国 等，词表可自定）后，字符 2-3 gram TF-IDF 余弦。
          零依赖、确定性、离线。默认后端。
  embed   可选：fastembed + bge-small-zh-v1.5（512 维），需独立 venv
          以该 venv 的 python 运行 mem_tool 并传 --semantic embed。
          不可用时自动回退 tfidf 并在报告注明实际后端。

判定不靠相似度单打：候选对（余弦达阈值）再过数值属性判定——
归一后提取（属性上下文, 比较符, 数值, 单位），同属性异值 → numeric_conflict；
同值高相似 → duplicate 候选；同值中相似（同义复述）不判冲突。
语义通道与实体通道并联，mem_tool 合并时标注 channel=entity/semantic/both。

向量缓存：state/semantic-cache-*.json，按条目 hash（mem_scan enrich 的
norm md5）缓存 TF-IDF 词频 / 嵌入向量，hash 不变不重算（增量更新）。
缓存只存数值向量，不存原文。

只读记忆：本模块不写任何记忆文件；缓存文件在技能 state/ 下。
"""
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date as _date
from pathlib import Path

# ---------- 中文数字与别名归一 ----------
CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9}
CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}

ALIASES = [
    (r"\bsg\b", "新加坡"),
    (r"singapore", "新加坡"),
    (r"\bkr\b", "韩国"),
    (r"\bus\b", "美国"),
    (r"\bgb\b", "英国"),
    (r"\bjp\b", "日本"),
    (r"gpt", "chatgpt"),
    (r"电子邮箱", "邮箱"),
    (r"块钱", "元"),
    (r"至少|不低于|不少于|起码", ">="),
    (r"至多|不超过|不高于|最多", "<="),
    (r"≥", ">="),
    (r"≤", "<="),
    (r"％", "%"),
]


def _cn_number(s):
    """中文数词串 → 数值（支持 十/百/千/万 组合与小数点）。失败返回 None。"""
    if not s:
        return None
    if "点" in s:
        ip, _, fp = s.partition("点")
        iv = _cn_number(ip) if ip else 0
        if iv is None or not fp or any(c not in CN_DIGITS for c in fp):
            return None
        return iv + sum(CN_DIGITS[c] * 10 ** (-i - 1) for i, c in enumerate(fp))
    total, section, last = 0, 0, 0
    for c in s:
        if c in CN_DIGITS:
            last = CN_DIGITS[c]
            section = last
        elif c in CN_UNITS:
            u = CN_UNITS[c]
            if u == 10000:
                total = (total + section) * u
                section, last = 0, 0
            else:
                total += (last if last else 1) * u
                section, last = 0, 0
        else:
            return None
    return total + section


def normalize_semantic(text):
    """语义归一：全角数字、中文数词/成/百分之、别名、比较符 → 统一形式。"""
    t = text.lower()
    t = t.translate(str.maketrans("０１２３４５６７８９．％", "0123456789.%"))

    def _pct(m):
        v = _cn_number(m.group(1))
        return f"{v:g}%" if v is not None else m.group(0)
    t = re.sub(r"百分之([零一二两三四五六七八九十百点]+)", _pct, t)

    def _cheng(m):
        v = _cn_number(m.group(1))
        if v is None:
            return m.group(0)
        tail = m.group(2)
        tv = CN_DIGITS.get(tail, 0) if tail else 0
        return f"{v * 10 + tv:g}%"
    t = re.sub(r"([一二两三四五六七八九])成([一二三四五六七八九])?", _cheng, t)

    def _num_unit(m):
        v = _cn_number(m.group(1))
        return f"{v:g}{m.group(2)}" if v is not None else m.group(0)
    t = re.sub(r"([零一二两三四五六七八九十百千万点]+)(元|个|条|次|天|周|月|年|倍|分钟|秒|小时|人|台|张|份|块|兆)",
               _num_unit, t)
    for pat, rep in ALIASES:
        t = re.sub(pat, rep, t)
    t = re.sub(r"(\d+(?:\.\d+)?)兆", r"\1mb", t)
    t = re.sub(r"(\d+(?:\.\d+)?)周", lambda m: f"{float(m.group(1)) * 7:g}天", t)
    return t


# ---------- 数值属性提取（归一后） ----------
NUM_ATTR_RE = re.compile(r"(>=|<=|>|<)?\s*(\d+(?:\.\d+)?)\s*(%|元|个|条|次|天|月|年|倍|分钟|秒|小时|人|台|张|份|mb|gb|mbps|ms)?")
ATTR_STOP = set("的了是在和与及或为以到从被把让对中上下前后里外时后前已不有无这那其之也都就还又再很更最")


def _attr_tokens(pre_text):
    toks = set()
    for w in re.findall(r"[a-z][a-z0-9_-]{1,}", pre_text):
        toks.add(w)
    cjk = re.findall(r"[一-鿿]", pre_text)
    for i in range(len(cjk) - 1):
        toks.add(cjk[i] + cjk[i + 1])
    return {t for t in toks if t not in ATTR_STOP}


DATE_STRIP_RE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}:\d{2}(:\d{2})?|\d{4}年\d{1,2}月\d{1,2}日?")
SUBJECT_WORDS = ["新加坡", "韩国", "日本", "美国", "德国", "荷兰", "英国", "法国",
                 "土耳其", "台湾", "香港", "中国", "加拿大", "澳大利亚", "印度"]


def strip_dates(norm_text):
    return DATE_STRIP_RE.sub(" ", norm_text)


def subjects_of(norm_text):
    subs = {w for w in SUBJECT_WORDS if w in norm_text}
    subs |= {w for w in re.findall(r"[a-z][a-z0-9_-]{1,}", norm_text)}
    return subs


EMAIL_URL_RE = re.compile(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+|https?://\S+|\b[a-z]+\d[a-z0-9._\-]*\b|\b\d+[a-z][a-z0-9._\-]*\b")


def num_attrs_semantic(norm_text):
    norm_text = EMAIL_URL_RE.sub(" ", strip_dates(norm_text))
    out = []
    for m in NUM_ATTR_RE.finditer(norm_text):
        if not m.group(2):
            continue
        pre = norm_text[max(0, m.start() - 14):m.start()]
        out.append({"cmp": m.group(1) or "=", "value": float(m.group(2)),
                    "unit": (m.group(3) or "").lower(), "attr": _attr_tokens(pre),
                    "pre": norm_text[max(0, m.start() - 40):m.start()]})
    return out


# ---------- TF-IDF 后端（纯 stdlib） ----------
def _ngrams(norm_text):
    t = re.sub(r"[\s，。、；：:,.!?！？()（）【】\[\]「」『』\"'`*_#\-—/<>]+", "", norm_text)
    t = re.sub(r"\d{4}-\d{2}-\d{2}", "", t)
    grams = Counter()
    for n in (2, 3):
        for i in range(len(t) - n + 1):
            grams[t[i:i + n]] += 1
    for w in re.findall(r"[a-z][a-z0-9_-]{2,}", norm_text):
        grams["w:" + w] += 2
    return grams


class TfidfBackend:
    name = "tfidf"

    def __init__(self, cache_path=None):
        self.cache_path = Path(cache_path) if cache_path else None
        self.cache = {}
        if self.cache_path and self.cache_path.exists():
            try:
                self.cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.cache = {}
        self.cache_dirty = False
        self.cache_hits = 0
        self.cache_misses = 0

    def vectors(self, entries):
        raw = []
        for e in entries:
            h = e["hash"]
            if h in self.cache:
                self.cache_hits += 1
                raw.append(Counter(self.cache[h]))
            else:
                self.cache_misses += 1
                g = _ngrams(normalize_semantic(e["text"]))
                self.cache[h] = dict(g)
                self.cache_dirty = True
                raw.append(g)
        df = Counter()
        for g in raw:
            for k in g:
                df[k] += 1
        n = max(len(raw), 1)
        vecs = []
        for g in raw:
            v = {}
            for k, c in g.items():
                idf = math.log((n + 1) / (df[k] + 1)) + 1.0
                v[k] = (1.0 + math.log(c)) * idf
            norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
            vecs.append({k: x / norm for k, x in v.items()})
        return vecs

    def save_cache(self):
        if self.cache_path and self.cache_dirty:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self.cache, ensure_ascii=False),
                                       encoding="utf-8")

    @staticmethod
    def cosine(va, vb):
        if len(va) > len(vb):
            va, vb = vb, va
        return sum(x * vb.get(k, 0.0) for k, x in va.items())


# ---------- 嵌入后端（可选 fastembed） ----------
class EmbedBackend:
    name = "embed"

    def __init__(self, cache_path=None, model_name="BAAI/bge-small-zh-v1.5",
                 model_cache=None):
        from fastembed import TextEmbedding  # 延迟导入，缺失时由调用方回退
        self.model = TextEmbedding(model_name=model_name,
                                   cache_dir=str(model_cache) if model_cache else None)
        self.cache_path = Path(cache_path) if cache_path else None
        self.cache = {}
        if self.cache_path and self.cache_path.exists():
            try:
                self.cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.cache = {}
        self.cache_dirty = False
        self.cache_hits = 0
        self.cache_misses = 0

    def vectors(self, entries):
        vecs = [None] * len(entries)
        todo_idx, todo_texts = [], []
        for i, e in enumerate(entries):
            h = e["hash"]
            if h in self.cache:
                self.cache_hits += 1
                vecs[i] = self.cache[h]
            else:
                self.cache_misses += 1
                todo_idx.append(i)
                todo_texts.append(normalize_semantic(e["text"])[:1000])
        if todo_texts:
            for i, v in zip(todo_idx, self.model.embed(todo_texts)):
                vl = [round(float(x), 6) for x in v]
                vecs[i] = vl
                self.cache[entries[i]["hash"]] = vl
            self.cache_dirty = True
        return vecs

    def save_cache(self):
        if self.cache_path and self.cache_dirty:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self.cache), encoding="utf-8")

    @staticmethod
    def cosine(va, vb):
        d = sum(x * y for x, y in zip(va, vb))
        na = math.sqrt(sum(x * x for x in va)) or 1.0
        nb = math.sqrt(sum(y * y for y in vb)) or 1.0
        return d / (na * nb)


def make_backend(kind="tfidf", state_dir=None):
    state_dir = Path(state_dir) if state_dir else Path(__file__).resolve().parent.parent / "state"
    if kind == "embed":
        try:
            return EmbedBackend(cache_path=state_dir / "semantic-cache-embed.json",
                                model_cache=state_dir / "embed-models")
        except Exception:
            pass  # 回退 tfidf，调用方在报告中注明实际后端
    return TfidfBackend(cache_path=state_dir / "semantic-cache-tfidf.json")


# ---------- 语义候选与判定 ----------
def semantic_scan(entries, backend=None, cand_threshold=None, dup_threshold=None):
    """返回 (conflicts, clusters, meta)。

    conflicts: 与 mem_scan.judge_pair 同构的 dict 列表，额外带
      channel='semantic'、semantic_sim、semantic_backend。
    clusters: 语义近重复簇（余弦>=dup_threshold 连通分量，size>=2 且
      不含已判数值冲突对的纯复述簇），供巩固侦测并联。
    """
    backend = backend or make_backend("tfidf")
    if cand_threshold is None:
        cand_threshold = 0.30 if backend.name == "tfidf" else 0.75
    if dup_threshold is None:
        dup_threshold = 0.75 if backend.name == "tfidf" else 0.88
    vecs = backend.vectors(entries)
    norms = [normalize_semantic(e["text"]) for e in entries]
    attrs = [num_attrs_semantic(t) for t in norms]
    attr_df = Counter()
    for alist in attrs:
        seen = set()
        for na in alist:
            seen |= na["attr"]
        for t in seen:
            attr_df[t] += 1
    rare_cap = max(3, int(len(entries) * 0.02))
    n = len(entries)
    conflicts = []
    dup_edges = []
    cand_pairs = 0
    for i in range(n):
        for j in range(i + 1, n):
            a, b = entries[i], entries[j]
            if a["file"] == b["file"] and a["line"] == b["line"]:
                continue
            sim = backend.cosine(vecs[i], vecs[j])
            # 数值属性通道：同单位+属性交集+主题不冲突的异值对，即使
            # 相似度未达阈值也进候选（换说法短条目余弦偏低的补位）
            num_conf = []
            max_best = 0
            # 主题否决按属性级：比较两个数值各自上下文里的国家主题
            # （整条目级主题会被长条目的多主题污染，如一条长条目顺带提及另一主题）
            def attr_veto(na, nb):
                ci = {w for w in SUBJECT_WORDS if w in na["pre"]}
                cj = {w for w in SUBJECT_WORDS if w in nb["pre"]}
                return bool(ci and cj and not (ci & cj))
            if True:
                for na in attrs[i]:
                    cands = [nb for nb in attrs[j] if nb["unit"] == na["unit"]]
                    if not cands:
                        continue
                    cands = [nb for nb in cands if not attr_veto(na, nb)]
                    if not cands:
                        continue
                    scored = sorted(cands, key=lambda nb: -len(na["attr"] & nb["attr"]))
                    best = len(na["attr"] & scored[0]["attr"])
                    shared_attr0 = na["attr"] & scored[0]["attr"]
                    rare0 = [t for t in shared_attr0 if attr_df.get(t, 99) <= rare_cap]
                    min_best = 3 if backend.name == "embed" else 2
                    if best < min_best and not rare0:
                        continue  # 属性证据太弱（单个泛用 token），相似度再高也不判数值冲突
                    # embed 余弦整体偏高，数值判定门槛比 tfidf 高一档
                    if not na["unit"]:
                        # 无单位数字收紧：大数（ID/电话/QQ）一律跳过；
                        # 须属性交集>=2、含 latin 属性 token 或稀有 token>=2，
                        # 且相似度达候选阈值，不走 sim 兜底
                        shared_attr = na["attr"] & scored[0]["attr"]
                        latin_shared = [t for t in shared_attr if t.isascii()]
                        rare_shared = [t for t in shared_attr if attr_df.get(t, 99) <= rare_cap]
                        latin_a = {t for t in na["attr"] if t.isascii()}
                        latin_b = {t for t in scored[0]["attr"] if t.isascii()}
                        if latin_a and latin_b and not (latin_a & latin_b):
                            continue  # 双方都有 latin 属性名却不重合（如 CF vs IP2）→ 异属性
                        if (na["value"] > 1000 or best < 2 or sim < cand_threshold
                                or not (latin_shared or len(rare_shared) >= 2)):
                            continue
                    elif best == 0 and sim < cand_threshold + 0.25:
                        continue
                    elif sim < cand_threshold:
                        # 纯数值通道候选（相似度未达阈值）：属性证据须更强——
                        # 交集>=2，或含稀有属性 token（如「备份」），且 sim>=0.08；
                        # 防长条目间单个泛用 bigram 误配
                        shared_attr = na["attr"] & scored[0]["attr"]
                        rare_shared = [t for t in shared_attr if attr_df.get(t, 99) <= rare_cap]
                        if sim < 0.08 or (best < 2 and not rare_shared):
                            continue
                    if any(nb["value"] == na["value"] and len(na["attr"] & nb["attr"]) >= max(1, best - 1)
                           for nb in scored):
                        continue  # 对侧有同值且属性接近 → 该属性不冲突（如报价表多值并列）
                    nb = scored[0]
                    if nb["value"] != na["value"]:
                        num_conf.append((na["unit"] or "无单位", na["value"], [nb["value"]]))
                        max_best = max(max_best, best)
            if sim < cand_threshold and not num_conf:
                continue
            cand_pairs += 1
            if sim >= dup_threshold:
                dup_edges.append((i, j, sim))
            signals = []
            if num_conf:
                signals.append("numeric_conflict")
            elif sim >= dup_threshold:
                signals.append("duplicate")
            if not signals:
                continue
            da, db = a.get("latest_date"), b.get("latest_date")
            if "duplicate" in signals and not num_conf:
                verdict, grade = "NONE→C档待删候选（语义近重复，删除等确认）", "C"
            elif da and db and da != db:
                if max(da, db) > _date.today():
                    verdict, grade = "B档待核：语义数值冲突，较新日期是未来截止日，日期序不可靠", "B"
                elif sim >= cand_threshold or max_best >= 3:
                    newer, older = (a, b) if da > db else (b, a)
                    verdict = (f"UPDATE→A档候选（语义通道）：{newer['file'].split('/')[-1]}:{newer['line']}"
                               f"（{max(da, db)}）暂定现行，旧条标·已过时并注明取代关系")
                    grade = "A"
                else:
                    verdict, grade = "B档待核：语义数值冲突（纯数值通道弱证据），不自动判，等确认", "B"
            else:
                verdict, grade = "B档待核：语义数值冲突无日期序证据，不自动判，等确认", "B"
            score = min(0.5 + 0.5 * sim, 1.0)
            conflicts.append({
                "grade": grade, "score": round(score, 3), "signals": signals,
                "verdict": verdict,
                "score_details": {"similarity": round(sim, 3), "entity_boost": 0,
                                  "signal_boost": 0.2 * len(signals),
                                  "shared_entities": []},
                "numeric_conflicts": num_conf,
                "a": {"file": a["file"], "line": a["line"],
                      "date": str(da) if da else None, "excerpt": a["text"][:180]},
                "b": {"file": b["file"], "line": b["line"],
                      "date": str(db) if db else None, "excerpt": b["text"][:180]},
                "channel": "semantic",
                "semantic_sim": round(sim, 3),
                "semantic_backend": backend.name,
                "_pair": (i, j),
            })
    conflict_pairs = {c["_pair"] for c in conflicts if "numeric_conflict" in c["signals"]}
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j, sim in dup_edges:
        if (i, j) in conflict_pairs:
            continue
        pi, pj = find(i), find(j)
        if pi != pj:
            parent[pi] = pj
    groups = defaultdict(list)
    for i, j, sim in dup_edges:
        if (i, j) in conflict_pairs:
            continue
        groups[find(i)].append((i, j, sim))
    clusters = []
    seen_roots = set()
    for (i, j, sim) in dup_edges:
        if (i, j) in conflict_pairs:
            continue
        r = find(i)
        if r in seen_roots:
            continue
        seen_roots.add(r)
        members_idx = sorted({x for e in groups[r] for x in e[:2]})
        if len(members_idx) < 2:
            continue
        files = sorted({entries[k]["file"] for k in members_idx})
        clusters.append({
            "size": len(members_idx), "files": files,
            "cohesion_ppr": round(max(s for _, _, s in groups[r]), 3),
            "shared_entities": [f"semantic:{backend.name}"],
            "motive": "语义近重复碎片（semantic 通道）",
            "suggestion": "人工裁决：同义复述合并为一条（保留 provenance），或维持并互加引用",
            "members": [{"file": entries[k]["file"], "line": entries[k]["line"],
                         "ppr": 0.0, "excerpt": entries[k]["text"][:140]}
                        for k in members_idx[:8]],
            "channel": "semantic",
            "_members": members_idx,
        })
    backend.save_cache()
    meta = {"backend": backend.name, "cand_threshold": cand_threshold,
            "dup_threshold": dup_threshold, "candidate_pairs": cand_pairs,
            "cache_hits": backend.cache_hits, "cache_misses": backend.cache_misses}
    return conflicts, clusters, meta
