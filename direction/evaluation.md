# Evaluation Criteria

客观的、可执行的验证标准。Agent 应该在完成模块后主动运行这些检查。

## 代码质量
- 所有 .py 文件通过 `python3 -m py_compile <file>` 无语法错误
- 无未定义变量（运行不 crash）
- 每个模块有至少 3 个测试用例，`python3 -m pytest` 全部通过

## 规则引擎
- 初始局面合法走法数 = 44（红方）
- 每种棋子（车/马/炮/象/士/兵/将）都有走法测试
- 非法走法（出界、蹩马腿、塞象眼、将帅对面）都有反例测试

## 训练管线
- self-play 能完成至少一盘完整棋局（不无限循环）
- 训练 loss 随迭代下降
- 能保存和加载 checkpoint

## 整体
- `python3 train.py --demo` 可以无报错跑完
