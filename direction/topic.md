# Project Topics
#
# 这个文件是给 knowledge injection 用的"项目种子词"。
# 每行一个核心技术词汇/短语；以 # 开头的行被忽略。
#
# 用法：
#   sample_perturbation() 触发 knowledge 路径时，会从这些 topic 里随机
#   抽一个，再从 knowledge.py 的 DONOR_DOMAINS（statistical physics、
#   category theory 等 ~27 个远距离领域）和 BRIDGE_TEMPLATES 各抽一个，
#   组合成一条跨域 query 发给 Brave。
#
# 例：
#   topic = "Monte Carlo tree search"
#   donor = "lattice gauge theory"
#   template = "{donor} methods applied to {topic}"
#   → query = "lattice gauge theory methods applied to Monte Carlo tree search"
#
# 取词原则：
#   - 越具体越好（"MCTS" 比 "AI" 好；"two-player zero-sum game" 比 "game" 好）
#   - 写**项目里的核心技术名词**，不要写项目目标
#   - 通常 4-8 条就够了；空间已经被 donor × template 撑大
#
# 切项目时把这个文件换掉就行（或者每个项目自己一份 direction/）。

Monte Carlo tree search
self-play reinforcement learning
neural network policy and value head
two-player zero-sum perfect information game
AlphaZero training pipeline
Chinese chess Xiangqi engine
board game state representation
exploration exploitation tradeoff
