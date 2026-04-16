#!/usr/bin/env python3
"""
Direction Engine — 从静态文档到动态势能面

=== 核心物理类比 ===

静态 direction.md 好比一个固定的重力场：球永远滚向同一个谷底。
DirectionEngine 构造一个动态势能面：

1. objective.md  — 定义谷底在哪（WHAT，不变）
2. explored.jsonl — 记录走过的路径（避免重复）
3. perturbation   — Dirichlet 噪声等价物（强制偏离训练分布）
4. evaluation     — 纯客观评估（跑测试，不靠人类美学判断）

=== 为什么去掉 HOW 不够 ===

LLM 的输出 ~ P(output | prompt, θ_pretrain)
- 保留 HOW → 输出被 prompt 约束到你的偏见
- 去掉 HOW → 输出退化到 P(output | θ_pretrain) 即训练分布的众数（大众之一手）
- 要神之一手 → 需要扰动 P 本身，让 LLM 采样到 P 的尾部

扰动方法：
  a) Anti-priors: 显式禁止高概率路径，迫使 LLM 走低概率分支
  b) Explored memory: 记录已走路径，每次迭代 prompt 不同
  c) Random constraints: 随机注入约束（类比 Dirichlet noise α=0.03）
  d) Perspective shift: 换一个"角色"看同一个问题

这四种扰动叠加 = 在 LLM 的输出分布上做重要性采样，把概率质量
从训练分布的峰值（常规解）推向尾部（非常规解）。
"""

import json
import random
import datetime
from pathlib import Path
from typing import Callable, Optional

# A KnowledgeProvider takes a query string and returns a short paragraph of
# fresh knowledge to inject as a perturbation, or None if it cannot fetch.
# Implementations live outside the engine (e.g. claw web_search, Tavily, an
# in-house RAG endpoint). The engine just calls them.
KnowledgeProvider = Callable[[str], Optional[str]]


class DirectionEngine:
    """
    动态 direction 生成器。

    每次 generate_prompt() 返回不同的 prompt，通过三种机制：
    1. 累积 explored paths（路径记忆）
    2. 概率性 perturbation（随机约束注入）
    3. 修正案追加（强模型审查后的纠错）
    """

    def __init__(
        self,
        direction_dir: Path,
        noise_rate: float = 0.25,
        knowledge_provider: Optional[KnowledgeProvider] = None,
        knowledge_weight: float = 0.0,
        knowledge_queries: Optional[list[str]] = None,
        cache_ttl_seconds: Optional[int] = None,
    ):
        """
        Args:
            direction_dir: 包含 objective.md 和 explored.jsonl 的目录
            noise_rate: 每次迭代注入扰动的概率（0~1）
                        类比 Dirichlet noise 的 ε 参数
                        AlphaGo Zero 用 ε=0.25，我们也从 0.25 开始
            knowledge_provider: 可选的外部检索回调。当一次扰动被采样且
                        random < knowledge_weight 时，调用它从外部知识源
                        （web search / RAG / arxiv 等）拉取一段新知识来作为
                        扰动内容。返回 None 时回退到静态扰动池。
            knowledge_weight: 扰动被升级为 "knowledge perturbation" 的概率
                        （0=完全静态文本，1=每次扰动都尝试拉外部知识）
            knowledge_queries: （fallback）静态查询池。当 direction/topic.md
                        存在时优先用它生成跨域 query；这个列表只在 topic.md
                        缺失时被使用。
            cache_ttl_seconds: knowledge cache 的存活时间。
                        - None / 0 → 无限缓存（一篇论文一辈子复用）
                        - 86400   → 1 天后过期，重新 fetch
                        - 604800  → 1 周后过期
                        过期 ≈ 多样性 ↑，预算消耗 ↑
        """
        self.dir = direction_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.noise_rate = noise_rate
        self.knowledge_provider = knowledge_provider
        self.knowledge_weight = knowledge_weight
        self.knowledge_queries = knowledge_queries or []
        self.cache_ttl_seconds = cache_ttl_seconds if cache_ttl_seconds and cache_ttl_seconds > 0 else None

        # 文件路径
        self.objective_file = self.dir / "objective.md"
        self.constraints_file = self.dir / "constraints.md"
        self.amendments_file = self.dir / "amendments.md"
        self.explored_file = self.dir / "explored.jsonl"
        self.perturbations_file = self.dir / "perturbations.txt"
        self.eval_file = self.dir / "evaluation.md"
        self.knowledge_cache_file = self.dir / "knowledge_cache.jsonl"
        self.topic_file = self.dir / "topic.md"

        # 最近一次 sample_perturbation 的结果（dict 或 None），由 worker 读取
        # 用于 worklog header 标注本次迭代的 stimulus 类型/来源。
        self.last_stimulus: Optional[dict] = None

    # ------------------------------------------------------------------
    # 读取各组件
    # ------------------------------------------------------------------

    def _read_file(self, path: Path, default: str = "") -> str:
        if path.exists():
            return path.read_text().strip()
        return default

    def _read_objective(self) -> str:
        """WHAT — 不变的目标定义"""
        return self._read_file(self.objective_file, "(no objective defined)")

    def _read_constraints(self) -> str:
        """硬约束 — 不可违反的边界条件"""
        return self._read_file(self.constraints_file)

    def _read_amendments(self) -> str:
        """修正案 — 由强模型审查后追加的纠错"""
        return self._read_file(self.amendments_file)

    def _read_evaluation(self) -> str:
        """评估标准 — 客观的、可执行的成功判定"""
        return self._read_file(self.eval_file)

    def _read_explored(self) -> list[dict]:
        """已探索路径 — JSONL 格式，每行一条"""
        paths = []
        if self.explored_file.exists():
            for line in self.explored_file.read_text().strip().split("\n"):
                line = line.strip()
                if line:
                    try:
                        paths.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        return paths

    def _read_topics(self) -> list[str]:
        """
        Read project-specific topic phrases from direction/topic.md.

        File format: one phrase per line, '#' for comments. These phrases
        are the seeds for cross-domain query generation — they should be
        concrete technical terms that describe what THIS project is about
        (not generic words like "AI" or "machine learning").

        Returns empty list if file missing/empty — caller should fall back
        to static knowledge_queries pool.
        """
        if not self.topic_file.exists():
            return []
        topics = []
        try:
            for raw in self.topic_file.read_text().splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                topics.append(line)
        except OSError:
            return []
        return topics

    def _read_perturbations(self) -> list[str]:
        """扰动池 — 每行一个随机约束"""
        default_perturbations = [
            "This iteration: do NOT use the most obvious/standard approach. Find an unconventional alternative and explain why it might be better.",
            "This iteration: start from the TEST/EVALUATION side first. Write how you'd verify success, then implement backward.",
            "This iteration: pretend the previous approach doesn't exist. If you had to solve this problem with a completely different paradigm, what would it be?",
            "This iteration: add a constraint that the solution must use under 100 lines of code. Radical simplicity.",
            "This iteration: think about what a physicist/mathematician would do differently from a software engineer.",
            "This iteration: what would break the current approach? Find the weakest assumption and attack it.",
            "This iteration: reverse the priority. What did previous iterations treat as least important? Make that the focus.",
            "This iteration: explain to yourself why the current direction might be fundamentally wrong. Then either fix it or double down with evidence.",
        ]
        custom = self._read_file(self.perturbations_file)
        if custom:
            return custom.split("\n") + default_perturbations
        return default_perturbations

    # ------------------------------------------------------------------
    # 扰动采样（Dirichlet noise 等价物）
    # ------------------------------------------------------------------

    def sample_perturbation(self) -> Optional[dict]:
        """
        以 noise_rate 概率采样一个扰动。返回 None 或一个 dict：
            {"kind": "text"|"knowledge", "content": str, "meta": dict}

        - kind="text": content 是一条指令型扰动（"用物理学家的视角思考"等）
        - kind="knowledge": content 是检索回来的真实学术内容（如 arxiv 论文
          的 title+abstract）。**不再加任何 wrapper prompt**——内容本身就是
          扰动信号，让 LLM 自己决定如何把它纳入决策。
          meta 里附带 query/source 等溯源信息，主要给日志和缓存用。

        类比 AlphaGo Zero 的 Dirichlet noise：
        - 在根节点的先验概率上叠加 Dir(α) 噪声
        - 这里：强制 LLM 偏离训练分布的高概率输出 — 知识扰动尤其能把
          训练截止之后的新论文/新方法注入到决策面里
        """
        if random.random() >= self.noise_rate:
            self.last_stimulus = None
            return None

        # First, decide whether this perturbation should be a knowledge one.
        # Need: provider + weight roll + EITHER topic.md OR static query pool.
        result: Optional[dict] = None
        has_query_source = bool(self._read_topics()) or bool(self.knowledge_queries)
        if (self.knowledge_provider is not None
                and self.knowledge_weight > 0
                and has_query_source
                and random.random() < self.knowledge_weight):
            result = self._sample_knowledge_perturbation()
            # if it returned None we fall through to text below

        if result is None:
            pool = self._read_perturbations()
            result = {
                "kind": "text",
                "content": random.choice(pool),
                "meta": {"source": "static_pool"},
            }

        self.last_stimulus = result
        return result

    # ------------------------------------------------------------------
    # 知识注入（外部检索）
    # ------------------------------------------------------------------

    def _build_query(self) -> Optional[str]:
        """
        Pick / construct one knowledge query.

        Strategy priority:
          1. direction/topic.md exists → cross-domain generator
             (project topics × donor domains × bridge templates)
          2. static knowledge_queries list (legacy fallback)
          3. None → caller falls back to text perturbation
        """
        topics = self._read_topics()
        if topics:
            # Lazy import to keep direction_engine self-contained
            from knowledge import generate_cross_domain_query
            return generate_cross_domain_query(topics)
        if self.knowledge_queries:
            return random.choice(self.knowledge_queries)
        return None

    def _sample_knowledge_perturbation(self) -> Optional[dict]:
        """
        Build a query, fetch a snippet via the registered provider, return
        it RAW (no instruction wrapper). Cached results respect cache_ttl_seconds.
        """
        query = self._build_query()
        if not query:
            return None

        snippet = self._lookup_knowledge_cache(query)
        from_cache = snippet is not None

        if snippet is None:
            try:
                snippet = self.knowledge_provider(query)
            except Exception as e:
                print(f"[knowledge] provider failed for query={query!r}: {e}")
                return None
            if not snippet:
                return None
            self._write_knowledge_cache(query, snippet)

        return {
            "kind": "knowledge",
            "content": snippet.strip(),
            "meta": {
                "source": "knowledge_provider",
                "query": query,
                "cached": from_cache,
            },
        }

    def _lookup_knowledge_cache(self, query: str) -> Optional[str]:
        """
        Find the latest cached snippet for `query` that is still within TTL.

        - 文件按 append-only 方式维护，同一 query 可能有多条记录（每次重新
          fetch 后会再 append）。我们扫一遍取最后一条命中的。
        - 如果 cache_ttl_seconds 为 None，永不过期；否则比对 entry.timestamp。
        """
        if not self.knowledge_cache_file.exists():
            return None

        cutoff: Optional[datetime.datetime] = None
        if self.cache_ttl_seconds is not None:
            cutoff = datetime.datetime.now() - datetime.timedelta(seconds=self.cache_ttl_seconds)

        latest_snippet: Optional[str] = None
        try:
            for line in self.knowledge_cache_file.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("query") != query:
                    continue
                if cutoff is not None:
                    ts_str = entry.get("timestamp", "")
                    try:
                        ts = datetime.datetime.fromisoformat(ts_str)
                    except ValueError:
                        continue
                    if ts < cutoff:
                        continue
                latest_snippet = entry.get("snippet")
        except OSError:
            return None
        return latest_snippet

    def _write_knowledge_cache(self, query: str, snippet: str) -> None:
        entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "query": query,
            "snippet": snippet,
        }
        with open(self.knowledge_cache_file, "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------
    # 路径记录
    # ------------------------------------------------------------------

    def record_explored(self, summary: str, outcome: str, approach: str = ""):
        """
        记录一条已探索的路径。

        Args:
            summary:  这次迭代做了什么（一句话）
            outcome:  结果如何（成功/失败/部分成功）
            approach: 采用的方法/架构（用于去重）
        """
        entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "summary": summary,
            "outcome": outcome,
            "approach": approach,
        }
        with open(self.explored_file, "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------
    # 修正案追加
    # ------------------------------------------------------------------

    def append_amendment(self, amendment: str, source: str = "human"):
        """
        追加一条修正案到 direction。

        类比：美国宪法修正案 — 原始目标不变，但追加纠错和补充。
        source: "human" 或 "review_model" (强模型自动审查)
        """
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        header = f"\n\n## Amendment (by {source}, {now})\n\n"
        with open(self.amendments_file, "a") as f:
            f.write(header + amendment + "\n")

    # ------------------------------------------------------------------
    # 核心：生成动态 prompt
    # ------------------------------------------------------------------

    def generate_prompt(self, iteration: int, recent_work: str) -> str:
        """
        每次迭代生成不同的 direction prompt。

        和静态 direction.md 的区别：
        1. explored paths 每次迭代都在增长 → prompt 每次不同
        2. perturbation 随机注入 → 概率性偏离训练分布
        3. amendments 可以在运行中追加 → direction 可以被纠正

        这三点叠加 = 每次迭代的势能面都不同 = agent 不会反复走同一条路
        """
        sections = []

        # 1. 目标（不变的 WHAT）
        objective = self._read_objective()
        sections.append(f"## Objective\n{objective}")

        # 2. 硬约束
        constraints = self._read_constraints()
        if constraints:
            sections.append(f"## Constraints\n{constraints}")

        # 3. 评估标准（客观的、可执行的）
        evaluation = self._read_evaluation()
        if evaluation:
            sections.append(f"## Success Criteria\n{evaluation}")

        # 4. 修正案
        amendments = self._read_amendments()
        if amendments:
            sections.append(f"## Amendments (corrections from review)\n{amendments}")

        # 5. 已探索路径（核心：让 LLM 知道什么已经试过了）
        explored = self._read_explored()
        if explored:
            lines = []
            for i, p in enumerate(explored[-20:], 1):  # 最近 20 条
                lines.append(f"{i}. [{p.get('outcome','?')}] {p.get('summary','?')}")
                if p.get('approach'):
                    lines.append(f"   Approach: {p['approach']}")
            sections.append(
                "## Explored Paths (do NOT repeat these)\n"
                + "\n".join(lines)
            )

        # 6. 扰动注入（Dirichlet noise）
        # text 扰动 = 一条指令型约束
        # knowledge 扰动 = 一段从外部检索回来的真实学术内容（论文 abstract 等）
        # 两种走不同的 section header，让 LLM 知道当前这块是 instruction 还是 raw signal
        perturbation = self.sample_perturbation()
        if perturbation:
            kind = perturbation.get("kind", "text")
            content = perturbation.get("content", "")
            if kind == "knowledge":
                meta = perturbation.get("meta", {})
                query_str = meta.get("query", "")
                header = f"## Injected Knowledge (iteration {iteration})"
                if query_str:
                    header += f" — query: {query_str}"
                sections.append(f"{header}\n\n{content}")
            else:
                sections.append(
                    f"## Special Constraint for Iteration {iteration}\n"
                    f"⚡ {content}"
                )

        # 7. 近期工作上下文
        if recent_work:
            sections.append(f"## Recent Work\n{recent_work}")

        # 8. 任务指令
        sections.append(
            "## Your Task\n"
            "Based on the objective, constraints, explored paths, and any special constraints:\n"
            "1. Choose a NOVEL approach that hasn't been tried in explored paths\n"
            "2. Execute it concretely (write code, run tests, produce output)\n"
            "3. Report what you did and the outcome\n\n"
            "If all obvious approaches are exhausted in explored paths, "
            "think about what UNCONVENTIONAL approach might work — "
            "something a typical engineer wouldn't try first.\n\n"
            "Respond in this format:\n"
            "**Approach:** one-line description of the method you chose\n"
            "**Action:** what you did\n"
            "**Result:** what happened (include test results if applicable)\n"
            "**Next:** what should come next\n\n"
            "If stuck: say BLOCKED: <reason>"
        )

        return "\n\n".join(sections)

    # ------------------------------------------------------------------
    # 自动审查（用强模型纠正 direction）
    # ------------------------------------------------------------------

    def generate_review_prompt(self, worklog_excerpt: str) -> str:
        """
        生成给强模型的审查 prompt。

        这个 prompt 发给 Claude Opus 等强模型，让它审查：
        1. 目标是否合理
        2. 约束是否遗漏
        3. 已探索路径是否有系统性盲点
        4. 是否需要追加修正案
        """
        objective = self._read_objective()
        constraints = self._read_constraints()
        explored = self._read_explored()
        amendments = self._read_amendments()

        explored_text = ""
        if explored:
            lines = [f"- [{p.get('outcome','?')}] {p.get('summary','?')}" for p in explored]
            explored_text = "\n".join(lines)

        return f"""You are reviewing the direction of a long-running autonomous agent.

## Current Objective
{objective}

## Current Constraints
{constraints or "(none)"}

## Current Amendments
{amendments or "(none)"}

## Explored Paths So Far
{explored_text or "(none yet)"}

## Recent Worklog
{worklog_excerpt}

## Your Review Task
Analyze the agent's work and direction. Consider:

1. **Blind spots**: What important approaches has the agent NOT tried?
2. **Systematic errors**: Are there recurring bugs or quality issues?
3. **Missing constraints**: What rules should be added to prevent observed problems?
4. **Direction drift**: Is the agent drifting from the objective?
5. **Evaluation gaps**: Are the success criteria sufficient to catch failures?

If amendments are needed, output them in this format:
AMENDMENT: <your amendment text>

If no amendments are needed, say: NO_AMENDMENT_NEEDED

Be specific and actionable. Each amendment should prevent a concrete class of errors."""


def init_direction_files(direction_dir: Path, original_direction: str = ""):
    """
    从旧的 direction.md 迁移到新的 direction engine 结构。

    旧: direction.md (一个文件包含所有内容)
    新: direction/
        ├── objective.md    (只有 WHAT)
        ├── constraints.md  (硬约束)
        ├── evaluation.md   (客观评估标准)
        ├── amendments.md   (修正案，初始为空)
        ├── explored.jsonl  (已探索路径，初始为空)
        └── perturbations.txt (自定义扰动池，可选)
    """
    direction_dir.mkdir(parents=True, exist_ok=True)

    obj = direction_dir / "objective.md"
    if not obj.exists():
        if original_direction:
            obj.write_text(
                "# Objective\n\n"
                "(Migrated from direction.md — review and remove any HOW/implementation details)\n\n"
                + original_direction
            )
        else:
            obj.write_text("# Objective\n\n(Define your WHAT here — what does success look like?)\n")

    cons = direction_dir / "constraints.md"
    if not cons.exists():
        cons.write_text(
            "# Constraints\n\n"
            "- Code must be runnable and tested\n"
            "- Each module must have principle comments explaining WHY\n"
        )

    ev = direction_dir / "evaluation.md"
    if not ev.exists():
        ev.write_text(
            "# Evaluation Criteria\n\n"
            "Define objective, measurable success criteria here.\n"
            "These should be things the agent can CHECK, not just describe.\n\n"
            "Example:\n"
            "- All tests pass: `python -m pytest tests/`\n"
            "- No undefined variables: `python -m py_compile *.py`\n"
        )

    # amendments and explored start empty
    for f in ["amendments.md", "explored.jsonl"]:
        p = direction_dir / f
        if not p.exists():
            p.write_text("")

    print(f"Direction engine initialized at {direction_dir}/")
    print(f"  objective.md    — edit this: define WHAT (remove HOW)")
    print(f"  constraints.md  — edit this: hard boundaries")
    print(f"  evaluation.md   — edit this: measurable success criteria")
    print(f"  amendments.md   — auto-managed: review corrections")
    print(f"  explored.jsonl  — auto-managed: path memory")


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "init":
        direction_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("./direction")
        original = ""
        if len(sys.argv) > 3:
            original = Path(sys.argv[3]).read_text()
        init_direction_files(direction_dir, original)
    else:
        # demo: 生成 5 次 prompt 看差异
        engine = DirectionEngine(Path("./direction"), noise_rate=0.5)
        for i in range(1, 6):
            prompt = engine.generate_prompt(i, "(recent work placeholder)")
            print(f"\n{'='*60}")
            print(f"ITERATION {i}")
            print(f"{'='*60}")
            print(prompt[:500] + "..." if len(prompt) > 500 else prompt)
