# autonomous-delivery-gate

让 AI agent 对交付质量负责，而不是让你当验收员。

## 为什么做这个

我们审计了自己 20 天的 agent 使用记录（121 个会话、915 条用户消息）：用户发了 48 次「继续」、30 次问进度、31 次催验、手动中止 110 次。问题不是模型不够强，是**没有验证机制**——agent 说做完了，人还得自己测；任务断了，没人接；上游死了，撞墙才发现。

这正是 Lauren Tan 在 agent 课程里讲的：verification 是第一技能，没有它，人就是验证器和瓶颈。Dune 的 agent-friendly 架构给出分层强制：代码结构 > 静态检查/CI 硬失败 > rules/skills 软约束。

## 三层实现

1. **Skill（软约束）** `SKILL.md`：开工写验收契约、关口清单、纠错沉淀、模型纪律。
2. **检查程序（硬闸门）** `scripts/`：
   - `gate.py`：冻结契约闸门（契约哈希、证据指纹、连败停机、人工关口），文件类交付用。
   - `gate_check.py`：命令/HTTP/JSON/文件检查，FAIL 退出码 1，服务/部署类交付用。
   - 报完成前必须跑，不过闸不许报完成——程序判，不是 agent 自评。
3. **常驻层（建设中）**：任务台账+恢复控制器、定时任务注册表+独立看门狗。

## 用法

文件类交付：
```bash
python3 scripts/gate.py --help
python3 scripts/test_gate.py   # 回归测试
```

服务类交付：写一份契约 JSON（checks 清单，每条机器可判），然后：
```bash
python3 scripts/gate_check.py contract.json
# 全部 PASS 退出码 0；任一 FAIL 退出码 1，不得报完成
```

## 效果怎么量

两个指标：**人工推动次数**（用户发「继续/怎么样了/催验」的次数）和**任务 token 消耗**。机制上线前后对比，没降就是没做好。

## 致谢

- Lauren Tan 的 agent verification 课程与 pstack 思路
- Dune 的 agent-friendly architecture 五条契约
- gate.py 的冻结契约设计来自一次双 AI 对照实验的另一方方案，经独立评审后合并

## License

MIT
