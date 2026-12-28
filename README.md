# autonomous-delivery-gate

让 AI agent 对交付质量负责，而不是让你当验收员。

## 为什么做这个

我们审计了自己 20 天的 agent 使用记录（121 个会话、915 条用户消息）：用户发了 48 次「继续」、30 次问进度、31 次催验、手动中止 110 次。问题不是模型不够强，是**没有验证机制**——agent 说做完了，人还得自己测；任务断了，没人接；上游死了，撞墙才发现。

这正是 Lauren Tan 在 agent 课程里讲的：verification 是第一技能，没有它，人就是验证器和瓶颈。Dune 的 agent-friendly 架构给出分层强制：代码结构 > 静态检查/CI 硬失败 > rules/skills 软约束。

## 三层实现

1. **Skill（软约束）** `SKILL.md`：开工写验收契约、关口清单、纠错沉淀、模型纪律。
2. **统一闸门（硬判定）** `scripts/gate2.py`：一个裁判。冻结契约、文件/cmd/http/json/file_fresh 判据、重复失败 BLOCKED 真停机、人工批准范围+过期、证据对象。旧 `gate.py`/`gate_check.py` 保留兼容。
3. **常驻保障（已完成）**：`scripts/watchdog.py` 定时任务注册表+成功标志+连败升级+自愈（示例见 `registry.example.json`）；`scripts/ledger.py` 任务台账+resume-check 恢复判断+人工推动/token 双指标。

测试：`python3 -m unittest discover -s scripts -p 'test_*.py'` 共 104 项（gate2 72 + watchdog/ledger 14 + 旧 gate 18），全过。对抗评审与处置见 `adversarial-review.md` / `adversarial-disposition.md`。

## 用法

```bash
# 任务目录写 contract.json 后冻结、执行、验证（退出码 0 才报完成，3 等人工批准，2 停机）
python3 scripts/gate2.py init <task-dir>
python3 scripts/gate2.py verify <task-dir>
# 定时任务看门狗
python3 scripts/watchdog.py registry.example.json
# 长任务台账与恢复
python3 scripts/ledger.py init <task-dir> --goal "..."
python3 scripts/ledger.py resume-check <task-dir>
```

## 效果怎么量

两个指标：**人工推动次数**（用户发「继续/怎么样了/催验」的次数）和**任务 token 消耗**。机制上线前后对比，没降就是没做好。

## 致谢

- Lauren Tan 的 agent verification 课程与 pstack 思路
- Dune 的 agent-friendly architecture 五条契约
- gate.py 的冻结契约设计来自一次双 AI 对照实验的另一方方案，经独立评审后合并

## License

MIT
