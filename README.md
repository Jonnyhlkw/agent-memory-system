# 记忆神器（Scene-Routed Memory）

> A file-based, scene-routed long-term memory methodology for AI assistants: a lean core file that only holds bottom lines and an index, scene files read on demand, a method ledger that promotes proven methods into skills, and two delivery gates that keep every output honest.

记忆神器：一套给 AI 助手用的长期记忆方法论——纯文件、按场景分仓、按需读取，记忆能自查内容冲突（健康分裁决），不只是查存储坏没坏。它不依赖向量数据库，不把全部记忆塞进上下文，而是把记忆当成一套有纪律的档案系统来经营——核心文件只放底线和索引，细节落到场景文件，方法攒够证据才升级成技能，每次交付先过两道关。

## 解决什么问题

AI 助手的长期记忆通常死在三个地方：

1. **记了找不到**：所有记忆堆在一个文件或一个向量库里，检索靠语义相似，召回率随规模衰减，关键规矩被淹没。
2. **记了不敢信**：新旧说法并存、过期条目不标失效，助手引用了三个月前的旧决定，自己还不知道。
3. **记了不变强**：用过的好方法散落在聊天记录里，下次照样从零摸索；纠正过一次的错误，下个月再犯。

本系统的回答：**分仓**（按场景组织，任务开始先读对应场景）、**失效纪律**（每条记忆有状态，冲突有裁决流程）、**方法账本**（方法计数攒证据，达标才升级成技能）、**交付双门**（有用性关 + 数字裁决关）。

## 核心卖点

- **核心文件永远小**：`MEMORY.md` 只放核心底线、常驻规矩和场景索引，细节全部落场景文件——每次会话只读与当前任务相关的场景，上下文成本不随记忆总量线性膨胀。
- **纠正即铁律**：用户纠正一次，记忆当场改、规矩当场立；已拍板的决定不反复重提。记忆的新鲜度靠纪律维持，不靠模型自觉。
- **方法有账本**：每个可复用方法记账计数，用满 5 次且改进过 2 次才提议升级成技能——技能库只收被真实任务验证过的方法，不堆砌。

## 架构

```mermaid
flowchart TD
    A[MEMORY.md<br/>核心事实 + 常驻规矩 + 场景索引] -->|按场景路由| B[scenes/产品.md]
    A --> C[scenes/客户.md]
    A --> D[scenes/财务.md]
    A --> E[scenes/内容.md]
    F[每日原始日志<br/>只读存档] -.核对时间戳与事实.-> A
    G[方法账本] -->|5+2 达标| H[技能库]
    I[交付双门] -->|有用性关 + 数字裁决关| J[对外交付]
```

四层分工：

| 层 | 载体 | 职责 |
|---|---|---|
| 核心层 | `MEMORY.md` | 核心事实、常驻规矩、场景索引。只放底线与索引，不堆细节 |
| 场景层 | `scenes/*.md` | 每个生活/工作场景一个文件，装该场景的现行状态与细节 |
| 原始层 | 每日日志 | 按日存档的原始记录，只读，用来核对「哪天记的、当时怎么说」 |
| 参考层 | 参考资料目录 | 纯查阅型资料（大表、清单），不进记忆、不参与冲突侦测 |

读取纪律：**每次开始新任务，先看 MEMORY.md 的场景索引，按当前任务读对应的场景文件再动手；与任务无关的场景不读。**

## 快速上手（一键配置）

```bash
git clone https://github.com/Jonnyhlkw/agent-memory-system
cd agent-memory-system
python3 memory.py init ~/memory          # 一键生成 MEMORY.md + scenes/ + 方法账本 + 纪律片段，不覆盖已有文件
python3 memory.py route ~/memory "帮我看这个月预算"   # 任务该读哪个场景
python3 memory.py add ~/memory --scene 财务 --text "云订阅续费到 2027 年 1 月"
python3 memory.py add ~/memory --scene 产品 --kind 纠正 --rule --text "发版前先跑全量测试"  # 纠正即立规
python3 memory.py search ~/memory 续费
python3 memory.py check ~/memory         # 密钥误入/陈旧待办扫描，只报位置不报原文
```

纯 Python 标准库零依赖，全部命令支持 `--json`（失败也回可解析 JSON）。把生成的 `~/memory/AGENTS-memory.md` 粘进助手的约定文件即完成接入。测试：`python3 -m unittest discover -s tests`。

手动配置（等价）：

1. 复制 `templates/` 到你的记忆目录：
   - `templates/MEMORY.md` → 记忆根目录的 `MEMORY.md`
   - `templates/scene.md` → `scenes/` 下按场景改名复制
   - `templates/method-ledger.md` → 方法账本
   - `templates/conventions.md` → 助手的工作约定文件（如 `AGENTS.md`）
2. 把 `MEMORY.md` 的场景索引改成你自己的场景划分（3–6 个起步够了）。
3. 照着 `examples/` 里虚构用户「小林」的完整示例填第一批记忆，体会条目格式与失效标注。
4. 日常使用只守三条：新事先进流水账或对应场景；用户纠正当场改记忆；每周跑一次整理（可用 `skills/memory-curator/` 的扫描工具出健康报告）。

## 与常见方案的区别

| | 本系统 | 向量库记忆 | 全量塞上下文 |
|---|---|---|---|
| 组织方式 | 按场景分仓，索引路由 | 向量相似度检索 | 全部记忆拼进提示词 |
| 读取成本 | 只读相关场景，与总量无关 | 检索便宜但召回不可控 | 随总量线性膨胀 |
| 新旧冲突 | 失效标注 + 裁决流程，现行只留一份 | 新旧条目可能同时被召回 | 模型自己猜哪条算数 |
| 可审计性 | 纯文本，人可直接读改、可用 git 版本管理 | 黑盒，需工具才能查 | 可见但不可维护 |
| 适用规模 | 个人到小团队的长期助手 | 大规模非结构化语料 | 记忆很少的短期场景 |

一句话：向量库解决「存得下」，本系统解决「找得准、信得过、越用越强」。

## 目录导览

- `docs/01-分仓架构.md` — 四层架构、路由表与读写规矩
- `docs/02-写入纪律.md` — 记什么、不记什么、纠正即铁律、失效处理
- `docs/03-方法账本与技能升级.md` — 5+2 规矩、计数格式、升级与回滚
- `docs/04-交付双门.md` — 有用性关与数字裁决关的执行清单
- `docs/05-密钥扫描与压缩轮换.md` — mem_guard 密钥/陈旧待办扫描、压缩 5 预警 8 轮换
- `memory.py` — 可运行入口：init 一键配置 / route 场景路由 / add 记事与纠正立规 / search / check / stats
- `tests/` — memory.py 单元测试（临时目录真跑）
- `templates/` — 可直接复制使用的空模板（带注释）
- `examples/` — 虚构用户「小林」的完整示例（人物与数据全部虚构）
- `skills/memory-curator/` — 配套的记忆整理技能：冲突扫描、演化侦测、健康分报告（纯 Python 标准库，离线运行）

## 配套工具

`skills/memory-curator/` 是一套可直接运行的侦测工具（Python 3 标准库，零依赖、离线）：

```bash
cd <你的记忆目录>
python3 <仓库路径>/skills/memory-curator/scripts/mem_tool.py --today 2026-01-15
```

它扫描 `MEMORY.md` + `scenes/*.md`，输出冲突、过期、时序、升降层、巩固簇的裁决清单与可解释健康分。工具只侦测、不改记忆——处置永远经人工裁决。详见该目录的 `SKILL.md`。

## 许可

MIT。方法论与模板可自由使用、改编；示例中的人物与数据均为虚构。

---

## 作者

**[@Jonnyhlkw](https://x.com/Jonnyhlkw)（X）**
