## Quality Sprint：从旗舰架构到实际调用链
学习时以最新源码、实际 trace 和 plan 的 Quality 章节为准，不把候选设计当成实现。对每个模块按「上游机制 → 本仓库实际入口 → 输入输出 → 边界 → 真实失败 → 实验」讲解。

| 技术 | 必须讲透的核心问题 | 代码/证据入口 |
|---|---|---|
| Runtime | 为什么保存 assistant tool_calls，如何关联结果，等待用户与终止区别，如何限制 model/tool/step budget | architecture.md 中 runtime/loop.py，T05/T16 |
| Profile / Skills | 模型如何获得业务前置知识，Skill 与工具/程序规则的区别，用户与商家权限如何限制 | plan §11、实际 registry/skills、T17 |
| Tool orchestration | 为什么先 profile-scoped full tools，动态发现何时有效，schema/参数/empty/error/unknown 怎样处理 | plan §12、T16/T17 trace |
| Context | 区分模型消息、Task State 与真实 Business State；关键约束保护、按需证据、工具组归档与实际 token | plan §10/12、ContextManifest、T17 |
| RAG | 语义与结构化检索何时使用，实时业务事实为何不用向量库，RRF 与 ACL/version filter | T07、实际 retrieval 与扩展 E6 |
| Planning | 何时显式目标/条件分支，状态变化为何只局部重规划，为什么不默认多 Planner | plan §13、T18 F3/F6 |
| Governance | proposal digest、principal、version、审批、事务 receipt、未知写对账，为什么不能让模型自行批准 | governance.py、T11/T18 |
| Eval | 0/10 的证据、B0–B4 如何隔离变量、custom-local 与官方 leaderboard 的区别、成功任务 token 的分母 | T14/T16/T19 |

完整业务链以 F1–F6 真模型轨迹为学习材料；Coding Agent 在验收后仅补实际函数、路径、实测结果和根因，不预写虚构技术成果。
