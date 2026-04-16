#!/usr/bin/env python3
"""
Knowledge perturbation providers — fetch high-quality external content to
inject into the direction engine as Dirichlet-noise-equivalent perturbations.

=== 设计目标 ===

direction_engine 的扰动机制原本只能注入"固定 prompt"（"think like a physicist"
等指令型约束）。这种扰动只能在已有训练分布内重新加权，不能引入训练截止之后的
新知识。

这个模块负责把扰动升级为"内容型"：从外部 API 检索一段真实存在的、高质量的
学术内容（默认偏好 arxiv 论文 abstract），原文注入到 prompt 中。LLM 看到的
不是 "think differently" 这种空指令，而是一个具体的学术信号（题目+摘要）。

=== Brave → arxiv 双层管道 ===

Brave Search 的 web 结果对相关性把控比 arxiv 自带 search API 好（Brave 排序
结合了 PageRank 和近期热度），但 Brave 返回的 description 太短（~150 字），
信号密度不够。

所以走两步：
  1. Brave Search with `site:arxiv.org` → 拿到一批 arxiv 论文 URL
  2. 提取 arxiv id → 调 arxiv export API（http://export.arxiv.org/api/query）
     拿到完整 abstract（~1500 字）+ 作者 + 发表日期

这样：搜索由 Brave 把控（相关性高、覆盖近期论文），内容由 arxiv 把控
（abstract 是论文作者自己写的、密度极高的官方摘要）。

=== 依赖 ===

只用 stdlib（urllib + xml.etree），不引入 requests/feedparser，避免给 worker
增加新的 pip 依赖。
"""

from __future__ import annotations

import datetime
import gzip
import json
import os
import random
import re
import threading
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# BraveBudgetGuard — 月度预算硬保护
# ---------------------------------------------------------------------------
#
# Brave $5/1000 requests. 用户给定 $10/月 → 2000 req/month 硬上限。
#
# 这个 guard 在外层包住所有 brave_search 调用：
#   - 每月 1 号自动滚动归零
#   - has_quota() / record() 是分离的两步，让 provider 在 brave_search()
#     抛异常时（HTTP 4xx/5xx）不消耗配额（Brave 不对失败请求计费）
#   - 状态写到 .state/brave_usage.json，进程崩溃 / 重启后预算延续
#   - 文件锁用 threading.Lock，supervisor 重启场景下也通过 atomic write 避免
#     竞态（worker 是单进程，没有真正的多进程并发问题）

class BraveBudgetGuard:
    """
    Per-month rolling counter for Brave Search API spend.

    Public API:
        has_quota() -> bool   — 还能不能再发一次请求
        record()    -> None   — 在一次成功的 brave_search() 之后调用
        snapshot()  -> dict   — 当前状态（用于日志/调试）
    """

    def __init__(self, state_file: Path, monthly_cap: int):
        self.state_file = Path(state_file)
        self.monthly_cap = max(0, int(monthly_cap))
        self._lock = threading.Lock()
        self.state_file.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _current_month() -> str:
        return datetime.datetime.now().strftime("%Y-%m")

    def _load(self) -> dict:
        if not self.state_file.exists():
            return {"month": self._current_month(), "requests": 0}
        try:
            data = json.loads(self.state_file.read_text())
        except (json.JSONDecodeError, OSError):
            return {"month": self._current_month(), "requests": 0}
        # Auto-rollover: if month changed, reset.
        if data.get("month") != self._current_month():
            return {"month": self._current_month(), "requests": 0}
        # Defensive: keep numeric
        data["requests"] = int(data.get("requests", 0))
        return data

    def _save(self, data: dict) -> None:
        # Atomic write via tmp + rename
        tmp = self.state_file.with_suffix(self.state_file.suffix + ".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.state_file)

    def has_quota(self) -> bool:
        if self.monthly_cap <= 0:
            return False
        with self._lock:
            data = self._load()
            return data["requests"] < self.monthly_cap

    def record(self) -> None:
        with self._lock:
            data = self._load()
            data["requests"] += 1
            self._save(data)

    def snapshot(self) -> dict:
        with self._lock:
            data = self._load()
            data["cap"] = self.monthly_cap
            data["remaining"] = max(0, self.monthly_cap - data["requests"])
            return data


# ---------------------------------------------------------------------------
# 跨域 query 生成器（项目相关 × 远距离领域）
# ---------------------------------------------------------------------------
#
# 用户的核心需求："不一定是象棋项目，希望根据项目检索跨域扰动"。
#
# 设计思路：
#   - 每个项目在 direction/topic.md 写下自己的几个核心技术词汇（topic）
#   - 这里 ship 一个**通用 donor 域名池**（statistical physics、category theory
#     等）+ **bridge 模板**（"X applied to Y"、"Y from X perspective"...）
#   - sample_cross_domain_query(topics) 在三者之间做笛卡尔随机采样，每次生成
#     一个全新 query，从不重复
#
# 为什么不用 LLM 生成 query：
#   - LLM 生成会引入额外延迟 + cost
#   - LLM 生成出的 query 也是 LLM 训练分布的众数，恰恰违背了"跨域"目标
#   - 模板 + donor 池的组合空间已经够大（5 topics × 27 donors × 8 templates =
#     1080 unique queries），且每个组合都是用户**事先无法预料**的方向
#
# 这就是 Move 37 的机制：用机械的、非智能的扰动机制，在人类（和 LLM）的先验
# 概率为零的区域采样。智能的判断留给 agent 自己。

DONOR_DOMAINS = [
    # Physics
    "statistical physics", "lattice gauge theory", "renormalization group",
    "spin glass", "percolation theory", "molecular dynamics",
    "thermodynamics", "quantum annealing",
    # Math / formal
    "topology", "category theory", "algebraic geometry",
    "graph theory", "information theory",
    # Bio / cog
    "evolutionary biology", "neuroscience", "protein folding",
    "swarm intelligence",
    # Engineering / CS
    "compiler optimization", "distributed consensus",
    "automated theorem proving", "control theory",
    "signal processing", "compressed sensing", "online algorithms",
    "queueing theory", "differential privacy",
    # Econ / social
    "mechanism design", "auction theory", "operations research",
]

BRIDGE_TEMPLATES = [
    "{donor} methods applied to {topic}",
    "{topic} from a {donor} perspective",
    "what does {donor} teach about {topic}",
    "rare {donor} techniques for {topic}",
    "{topic} as a {donor} problem",
    "non-obvious {donor} ideas in {topic}",
    "{donor} inspired {topic}",
    "{topic} {donor} hybrid",
    "unconventional {donor} approaches to {topic}",
]


def generate_cross_domain_query(topics: list[str]) -> Optional[str]:
    """
    Build a single fresh cross-domain query by random sampling:
        topic ∈ topics × donor ∈ DONOR_DOMAINS × template ∈ BRIDGE_TEMPLATES

    Returns None if topics is empty.

    The combination space is intentionally large (~thousands of unique
    queries) so that with TTL caching most fresh draws are NEW queries the
    Brave→arxiv pipeline has not seen before.
    """
    if not topics:
        return None
    topic = random.choice(topics).strip()
    if not topic:
        return None
    donor = random.choice(DONOR_DOMAINS)
    template = random.choice(BRIDGE_TEMPLATES)
    return template.format(topic=topic, donor=donor)


# ---------------------------------------------------------------------------
# Brave Search API
# ---------------------------------------------------------------------------

BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
BRAVE_USER_AGENT = "long-async-worker/1.0 (knowledge perturbation)"


class BraveSearchError(RuntimeError):
    pass


def brave_search(
    query: str,
    api_key: str,
    count: int = 10,
    timeout: float = 15.0,
) -> list[dict]:
    """
    Call the Brave Search Web API and return the raw `web.results` list.

    Each item is a dict with at least: title, url, description.
    Raises BraveSearchError on auth/network/parsing failures so the caller
    can fall back to text perturbations.
    """
    if not api_key:
        raise BraveSearchError("BRAVE_API_KEY not set")

    qs = urllib.parse.urlencode({
        "q": query,
        "count": max(1, min(count, 20)),
    })
    req = urllib.request.Request(
        f"{BRAVE_ENDPOINT}?{qs}",
        headers={
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": BRAVE_USER_AGENT,
            "X-Subscription-Token": api_key,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            data = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            pass
        raise BraveSearchError(f"HTTP {e.code}: {body}") from e
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        raise BraveSearchError(f"{type(e).__name__}: {e}") from e

    web = data.get("web") or {}
    results = web.get("results") or []
    if not isinstance(results, list):
        return []
    return results


# ---------------------------------------------------------------------------
# arxiv id extraction
# ---------------------------------------------------------------------------

# New-style ids (post-2007): YYMM.NNNNN with optional version (v1, v2, ...)
# Examples: 2401.12345, 0704.0001, 1706.03762v5
_ARXIV_NEW_RE = re.compile(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b")

# Legacy ids: archive[.subarchive]/YYMMNNN  e.g. hep-th/9901001, math.AG/0510001
_ARXIV_LEGACY_RE = re.compile(r"\b([a-z][a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?\b")


def extract_arxiv_id(url_or_text: str) -> Optional[str]:
    """
    Pull a canonical arxiv id out of a URL or arbitrary text.

    Returns the id WITHOUT the version suffix (e.g. "1706.03762" not
    "1706.03762v5") so cache lookups are stable across paper revisions.
    """
    if not url_or_text:
        return None

    # We only care about strings that look arxiv-ish to avoid grabbing
    # random YYMM.NNNNN-like substrings from unrelated URLs.
    if "arxiv" not in url_or_text.lower():
        return None

    m = _ARXIV_NEW_RE.search(url_or_text)
    if m:
        return m.group(1)

    m = _ARXIV_LEGACY_RE.search(url_or_text)
    if m:
        return m.group(1)

    return None


# ---------------------------------------------------------------------------
# arxiv export API → real abstract
# ---------------------------------------------------------------------------

ARXIV_EXPORT_ENDPOINT = "http://export.arxiv.org/api/query"
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


def fetch_arxiv_metadata(arxiv_id: str, timeout: float = 15.0) -> Optional[dict]:
    """
    Fetch the canonical title/abstract/authors for an arxiv id.

    Returns None on any failure (network, parse, empty result) — callers
    should treat this as "no knowledge available, fall back".
    """
    if not arxiv_id:
        return None

    qs = urllib.parse.urlencode({"id_list": arxiv_id})
    req = urllib.request.Request(
        f"{ARXIV_EXPORT_ENDPOINT}?{qs}",
        headers={"User-Agent": BRAVE_USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_bytes = resp.read()
    except (urllib.error.URLError, OSError):
        return None

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return None

    entry = root.find("atom:entry", _ATOM_NS)
    if entry is None:
        return None

    def _text(node, path) -> str:
        el = node.find(path, _ATOM_NS)
        if el is None or el.text is None:
            return ""
        return " ".join(el.text.split())  # collapse internal whitespace

    title = _text(entry, "atom:title")
    summary = _text(entry, "atom:summary")
    published = _text(entry, "atom:published")[:10]  # YYYY-MM-DD

    authors = []
    for a in entry.findall("atom:author", _ATOM_NS):
        name = a.find("atom:name", _ATOM_NS)
        if name is not None and name.text:
            authors.append(name.text.strip())

    if not (title and summary):
        return None

    return {
        "arxiv_id": arxiv_id,
        "title": title,
        "summary": summary,
        "authors": authors,
        "published": published,
        "url": f"https://arxiv.org/abs/{arxiv_id}",
    }


def format_arxiv_perturbation(meta: dict) -> str:
    """
    Format arxiv metadata as the perturbation content that will be injected
    into the direction prompt verbatim.

    Deliberately minimal — no instruction wrapper, no "consider this and
    decide". The LLM sees the raw paper and is expected to incorporate it
    organically into its next move. The whole point of this perturbation
    type is that the *content itself* is the signal.
    """
    authors = meta.get("authors") or []
    if len(authors) > 4:
        author_str = ", ".join(authors[:4]) + f", +{len(authors) - 4} more"
    else:
        author_str = ", ".join(authors)

    lines = [
        f"[arxiv:{meta['arxiv_id']}] {meta['title']}",
    ]
    if author_str:
        lines.append(f"Authors: {author_str}")
    if meta.get("published"):
        lines.append(f"Published: {meta['published']}")
    lines.append(f"URL: {meta['url']}")
    lines.append("")
    lines.append(meta["summary"])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Provider: callable that fits direction_engine.KnowledgeProvider
# ---------------------------------------------------------------------------

class BraveArxivProvider:
    """
    A KnowledgeProvider that turns a query into the title+abstract of a
    relevant arxiv paper.

    Pipeline:
        query → Brave Search (with site:arxiv.org bias)
              → first arxiv URL in results
              → arxiv export API → real abstract
              → format_arxiv_perturbation()

    The whole thing returns None if any step fails so the engine can
    cleanly fall back to a static text perturbation.

    Diversification: Brave returns up to `count` results, we randomly pick
    among the first `pick_top_n` arxiv results so consecutive runs of the
    same query don't always inject the exact same paper. Cache layer in
    direction_engine still keys on the *query*, so a query is fetched once
    and then reused — diversification matters mostly when the cache is cold.
    """

    def __init__(
        self,
        api_key: str,
        count: int = 10,
        pick_top_n: int = 3,
        site_filter: str = "site:arxiv.org",
        timeout: float = 15.0,
        budget_guard: Optional[BraveBudgetGuard] = None,
    ):
        self.api_key = api_key
        self.count = count
        self.pick_top_n = max(1, pick_top_n)
        self.site_filter = site_filter
        self.timeout = timeout
        self.budget_guard = budget_guard

    def __call__(self, query: str) -> Optional[str]:
        # Hard budget check before spending any HTTP call
        if self.budget_guard is not None and not self.budget_guard.has_quota():
            snap = self.budget_guard.snapshot()
            print(f"[knowledge/budget] monthly cap reached "
                  f"({snap['requests']}/{snap['cap']}), skipping brave call")
            return None

        # Append site filter so Brave biases toward arxiv.
        full_query = f"{query} {self.site_filter}".strip() if self.site_filter else query

        try:
            results = brave_search(
                full_query,
                api_key=self.api_key,
                count=self.count,
                timeout=self.timeout,
            )
        except BraveSearchError as e:
            # Brave does NOT charge for failed (non-200) requests, so don't
            # consume budget here.
            print(f"[knowledge/brave] search failed: {e}")
            return None

        # Successful HTTP call → record budget consumption
        if self.budget_guard is not None:
            self.budget_guard.record()

        # Collect arxiv ids from result URLs (in order, deduped)
        arxiv_ids: list[str] = []
        seen = set()
        for r in results:
            if not isinstance(r, dict):
                continue
            url = r.get("url") or ""
            aid = extract_arxiv_id(url)
            if aid and aid not in seen:
                arxiv_ids.append(aid)
                seen.add(aid)

        if not arxiv_ids:
            print(f"[knowledge/brave] no arxiv results for query={query!r}")
            return None

        # Pick among the top N for diversification
        candidates = arxiv_ids[: self.pick_top_n]
        chosen = random.choice(candidates)

        meta = fetch_arxiv_metadata(chosen, timeout=self.timeout)
        if meta is None:
            print(f"[knowledge/arxiv] metadata fetch failed for {chosen}")
            return None

        return format_arxiv_perturbation(meta)


def build_provider_from_env(
    knowledge_cfg: dict,
    budget_guard: Optional[BraveBudgetGuard] = None,
) -> Optional[BraveArxivProvider]:
    """
    Construct a BraveArxivProvider from config + BRAVE_API_KEY env var.
    Returns None if the API key is missing (caller should log + disable).
    """
    api_key = os.environ.get("BRAVE_API_KEY", "").strip()
    if not api_key:
        return None
    return BraveArxivProvider(
        api_key=api_key,
        count=int(knowledge_cfg.get("brave_count", 10)),
        pick_top_n=int(knowledge_cfg.get("brave_pick_top_n", 3)),
        site_filter=knowledge_cfg.get("brave_site_filter", "site:arxiv.org"),
        timeout=float(knowledge_cfg.get("timeout", 15)),
        budget_guard=budget_guard,
    )


if __name__ == "__main__":
    # Manual smoke test: hit the real APIs once.
    # Usage:
    #   BRAVE_API_KEY=xxx python knowledge.py "AlphaZero MCTS variants"
    import sys

    q = " ".join(sys.argv[1:]) or "AlphaZero MCTS rollout policy improvements"
    provider = build_provider_from_env({"timeout": 20})
    if provider is None:
        print("BRAVE_API_KEY not set; cannot smoke test")
        sys.exit(1)
    out = provider(q)
    if out is None:
        print("(provider returned None)")
        sys.exit(1)
    print(out)
