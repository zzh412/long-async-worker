# Long Async Worker

一个长跑的开放式 agent 优化器。给它一个项目方向，它通过 OpenClaw 调用模型，连续 N 小时往这个方向迭代。

不是命令-结果型 agent，是**势能面探索器**：每次迭代的 prompt 都不一样，鼓励 agent 走非常规路径，希望涌现出"神之一手"。

---

## Quick Start

```bash
pip install -r requirements.txt

# 1. 首次：迁移 / 初始化 direction 目录
python worker.py --init-direction
vim direction/objective.md      # 写"成功是什么"，不写"怎么做"
vim direction/topic.md          # 写项目核心技术词，给 knowledge injection 用

# 2. 设环境变量（用于 knowledge injection）
export BRAVE_API_KEY="your-key"

# 3. 启动（带 supervisor，异常退出会自动重启）
./ctl.sh start

# 4. 监控
./ctl.sh log -f                 # 跟看 worklog
./ctl.sh status                 # 是否在跑、配额用了多少
tail -f .state/brave_usage.json # 这个月 brave 用了多少
tail -f direction/knowledge_cache.jsonl   # 注入了哪些论文

# 5. 停（finish 当前 iter 后退出）
./ctl.sh stop
```

---

## 架构概览

```
ctl.sh start
   └─ bash supervisor wrapper（异常退出 30s 后自动重拉）
        └─ worker.py main loop
             ├─ schedule guard（7:00-22:30）
             ├─ rate limiter（worker 占 OpenClaw quota 一半）
             ├─ 错误退避（连续 N 次 → exit 2 → supervisor 重启）
             └─ 每个 iter:
                  1. DirectionEngine.generate_prompt(iter, recent_work)
                  2. claw_ask() — subprocess + JSON 解析 + stale lock 清理
                  3. 解析 approach/outcome → record_explored
                  4. 写 worklog
```

每次 prompt 由 8 段拼成：

```
direction/objective.md      ← Objective（不变的 WHAT）
direction/constraints.md    ← Constraints
direction/evaluation.md     ← Success Criteria
direction/amendments.md     ← Amendments（review 后追加的纠错）
direction/explored.jsonl    ← Explored Paths（do NOT repeat）
sample_perturbation()       ← 25-30% 概率注入扰动 / knowledge
worklog tail (responses)    ← Recent Work
固定的 Task instructions    ← Your Task
```

---

## 三个核心组件

### 1. Direction Engine（动态势能面）

`direction_engine.py`。每次迭代生成不同的 prompt，三个机制叠加：

- **路径记忆**（`explored.jsonl`）：每次迭代记录走过的路径和结果，下次 prompt 显式说"以下路径已探索，不要重复"。等于**逐步削平已知峰值**，迫使 LLM 走低概率分支。
- **修正案**（`amendments.md`）：每 N 次迭代用强模型（Claude Opus）审查产出，追加修正案。修正案改变"势能面"形状，比如发现 agent 不写测试就追加"必须有测试"，等于在"无测试"区域抬高势能。
- **扰动 / 知识注入**（见下）：每次 prompt 随机注入一个内容块。

**direction/ 目录布局**：

| 文件 | 谁维护 | 用途 |
|---|---|---|
| `objective.md` | 人类 | 项目的 WHAT（不写 HOW） |
| `constraints.md` | 人类 | 硬约束 |
| `evaluation.md` | 人类 | 客观成功标准（agent 自己 check，不是人类 gate） |
| `topic.md` | 人类 | 项目核心技术词，给 knowledge injection 当种子 |
| `amendments.md` | 引擎自动 | 强模型审查后追加的纠错 |
| `explored.jsonl` | 引擎自动 | 路径记忆 |
| `knowledge_cache.jsonl` | 引擎自动 | 注入过的论文缓存 |
| `perturbations.txt` | （可选）人类 | 自定义文本扰动池 |

### 2. Knowledge Injection（跨域 arxiv 注入）

`knowledge.py`。每次 stimulus 触发时，按 `knowledge_perturbation.weight` 概率走 knowledge 路径：

```
direction/topic.md (项目种子词)
     ×
DONOR_DOMAINS  (27 个远距离学科：statistical physics, category theory,
              lattice gauge theory, protein folding, auction theory ...)
     ×
BRIDGE_TEMPLATES (9 个：{donor} methods applied to {topic}, ...)
     ↓
随机笛卡尔采样 → 一条跨域 query
     ↓
Brave Search (site:arxiv.org)
     ↓
提取 arxiv id → arxiv export API
     ↓
真实论文 title + abstract → 注入 prompt（无 wrapper，原文即扰动）
```

**为什么不用静态 query 池**：fixed query 池本身就是新的 attractor，每次都是"AlphaZero variants"会让 agent 停留在已知方向。组合生成的跨域 query 才能命中 LLM 训练分布的真盲区。**项目切换时只需改 `direction/topic.md`**，donor 池和 templates 是项目无关的通用资源。

**预算保护**：`BraveBudgetGuard` 跟踪 `.state/brave_usage.json`，按月滚动。超 `monthly_budget_requests` 后 provider 直接 return None，引擎回退到 text 扰动。

**Cache 三档**（`cache_ttl_seconds`）：
- `null`     → 永久（mode A，约 $0.04/月，0 多样性）
- `604800`   → 1 周（mode B，约 $1/月，平衡）
- `86400`    → 1 天（mode C，约 $5-10/月，最大多样性，**默认**）

### 3. Worker 框架（错误处理 + supervisor）

`worker.py` + `ctl.sh`：

- **stale session lock 自动清理**：启动 claw 前扫 `~/.openclaw/agents/main/sessions/<session>.jsonl.lock`，持有 PID 已死的就 unlink。
- **claw_ask 解析**：从 JSON envelope 抽 `result.payloads[*].text`，不再 fallback 到整段 stdout。
- **错误响应不烧 quota**：`ERR_LOCKED / ERR_TIMEOUT / ERR_PREFIX` sentinel 标记，错误时不 record rate limit、不前进 iter、走指数退避。
- **连续 N 次错误熔断**：超 `max_consecutive_errors` 后 `sys.exit(2)`，supervisor 30s 后重启。
- **ctl.sh supervisor wrapper**：worker 异常退出自动重启，clean exit (code 0) 时停止。

---

## ctl.sh 命令

| 命令 | 作用 |
|---|---|
| `./ctl.sh start` | 起 supervisor + worker 后台 |
| `./ctl.sh stop` | 优雅停（先停 worker 等当前 iter 完，再停 supervisor） |
| `./ctl.sh status` | 是否在跑 / 最近 worklog / rate limit |
| `./ctl.sh log` | tail 40 行 worklog |
| `./ctl.sh log -f` | follow worklog |
| `./ctl.sh restart` | stop + start |

---

## 配置（config.yaml）

关键的几个旋钮：

```yaml
rate_limit:
  max_requests_per_5h: 2250        # worker 占 OpenClaw 配额的一半
  cooldown_after_error_seconds: 60 # 出错后最少等多久再重试

schedule:
  start_hour: 7                    # 工作时间窗
  stop_hour: 22
  stop_minute: 30

worker:
  max_iterations_per_day: 200      # 硬上限
  max_consecutive_errors: 8        # 连续多少次错误后 exit 2

direction_engine:
  noise_rate: 0.30                 # 每次迭代触发 stimulus 的概率
  review_interval: 15              # 每 N 次迭代发起 review

  knowledge_perturbation:
    enabled: true
    weight: 0.70                   # stimulus 触发后走 knowledge 路径的概率
    cache_ttl_seconds: 86400       # 1 day = mode C
    monthly_budget_requests: 1900  # ≤ $9.5 / 月
    brave_pick_top_n: 3            # arxiv 结果 top N 中随机挑（多样化）
```

---

## 单次测试

```bash
# Dry-run，不真发 claw
python worker.py --dry-run --ignore-schedule --once

# 单次真实迭代
python worker.py --ignore-schedule --once

# Foreground (Ctrl+C 停)
python worker.py --ignore-schedule
```

---

## 设计原理（移自原 DEVLOG）

### 为什么需要动态 direction

`direction.md` 当成静态文本时，每次迭代 prompt 完全相同，agent 沿同一条路径走到底。没有探索，没有纠错。即使去掉所有 HOW 只留 WHAT，LLM 也会 fallback 到训练分布中最常见的方案（"大众之一手"）。

要"神之一手"，需要主动**扰动 LLM 的输出分布**。

### 三个物理类比

**1. Dirichlet Noise → Perturbation / Knowledge Injection**

AlphaGo Zero 在 MCTS 根节点叠 Dirichlet 噪声（ε=0.25, α=0.03），强制搜索探索先验概率低的分支。

Agent 等价物：每次迭代以 noise_rate 概率注入扰动，把 LLM 推离训练分布的峰值。**v3 之后扰动分两类**：
- **Text 扰动**：指令型（"用物理学家的视角思考"），改变采样温度但不引入新信息
- **Knowledge 注入**：内容型（一篇真实 arxiv 论文的 title + abstract），引入训练分布外的新信息

后者更接近 in-context RAG，但用途仍是探索而非 grounding。

**2. 路径记忆 → Explored Paths**

LLM 没有跨迭代记忆。如果不告诉它"A 方案已经试过了"，它每次都选 A（训练分布峰值）。`explored.jsonl` 累积已走路径，prompt 显式说"以下不要重复"，等于**逐步削平已知峰值**。

**3. 势能面重塑 → Amendments**

direction 定义"什么算好"（势能面的形状）。一份不变的 direction = 固定势能面 = agent 永远滚向同一个谷底。`amendments.md` 让强模型定期审查后追加修正，改变势能面形状。

### "神之一手"能否出现

单次 LLM 推理不能。但 **N 次迭代 + 路径记忆 + 跨域知识注入**有可能涌现。

AlphaGo Move 37 不是一步想出来的，是百万次自我对弈中涌现的。Long Worker 的 200 次迭代 = 200 条路径。当常规路径（A~E）被 explored paths 禁止后，LLM 被迫采样分布尾部的 F；F + 一篇范畴论应用于 MCTS 的论文 + 一条修正案 = 可能的 G。G 就是常规工程师/常规 LLM 不会走的路径。

关键条件：
- `objective.md` 只写 WHAT，不写 HOW — 不限制搜索空间
- explored paths 持续累积 — 逐步排除常规方案
- knowledge 注入是机械的 + 远距离的 — 智能判断留给 agent 自身
- evaluation 是 agent 自己 check 的，不是人类硬 gate
