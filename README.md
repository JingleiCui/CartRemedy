# CartRemedy — 文档更新交接（2026-12-16）

本包仅包含 Markdown，不含代码，不修改 GitHub 仓库。唯一项目名 CartRemedy，不使用 v2 产品名称。`docs/specs/cartremedy/` 是新的唯一规格路径；若当前目录是 `docs/specs/cartremedy-v2/`，先安全重命名并同步所有引用，保留 Git 历史及用户改动。不要改上游版本、历史结果、数据 hash。

## 1. 直接替换（replace/）
基于用户此次之前上传的最新版 `spec(1).md`、`tasks(5).md`，保留原 FR-01–15、T01–T15 记录，补 FR-16/17 与 T16–T19。复制到项目相对路径。若本地比上传版本更新，先合并差异，不覆盖更新的实际证据。

| 路径 | 调整 |
|---|---|
| docs/specs/cartremedy/spec.md | 完整需求、六旗舰真实模型质量门、独立评测门 |
| docs/tasks.md | 历史任务与证据、T16–T19 详细依赖/验收/预算、T15 发布门 |

## 2. 合并增量（merge/）
GitHub 文件读取返回404，本轮未收到其余最新本地 Markdown 文件。以下增量已写好，按对应路径追加或合并进现有文档；**不要直接拿这些增量文件覆盖原文件**。相同主题旧设计以新明确决策为准，历史实测记录和当前架构不覆盖。`reference_full_drafts/` 为旧初始文档与增量的完整参考合并稿，仅供对照，不能保证包含本地新修改。

| 路径 | 调整 |
|---|---|
| docs/specs/cartremedy/clarify.md | 领域 Profile、混合 Agent/Workflow、工具默认策略、预算、质量门、测试隔离 |
| docs/specs/cartremedy/plan.md | 逐层技术方案：Runtime、Context、Tools、Skills、Planning、Memory、执行治理、诊断决策 |
| docs/evaluation.md | B0–B4 基线、失败分类、零费用运行预算、六旗舰及独立对照 |
| docs/research.md | 旗舰 Agent 源码/官方文章、具体机制与采用映射 |
| AGENTS.md | 新任务入口、渐进阅读、禁止无效重构、单一版本目录 |
| docs/implementation-guide.md | 学习及源码链路（非权威规格，后续补真实证据） |
| docs/interview.md | 基于真实问题的面试深挖（非实现任务） |
| docs/architecture.md | 仅追加计划与现状的边界，可不追加；正式实现后按代码更新实际架构 |

`constitution.md`、`product.md` 保持原业务范围与原则；根 README 暂不改写实测成绩，最终 T15 根据实际结果更新。目录改名后这些文件中如果存在旧路径引用，应同步。不要新建 CLAUDE.md 或第二份 tasks。

## 3. 交给 Coding Agent 的指令
请使用 Project Development Skill 的 Deep 路径，先核对本地 Git 状态及最新文档，安全完成唯一规格目录迁移（只改变名称和引用，不删除有效内容）。将 replace/ 的两份文件与当前文件比对后采用，将 merge/ 的同名增量合并到现有权威文档（如本地已有更新则保留实际证据，避免重复章节）。完成 Constitution→Spec→Clarify→Plan→Tasks→Analyze 的增量核查，不重新生成整套文档。阅读 AGENTS 与 T16，首先定位实际失败与上游基线，严格按 T16–T19 顺序实施。已有 T01–T14 证据有效则不重复。只依据已确认根因修改最小必要机制，参考 plan/research 中的成熟设计，不为模块名重写架构。默认 Qwen3.5:9b，本地单并发，额外 API 费用0元；禁止泄漏 benchmark 答案、测试集调参、伪造成绩和越权写入。用现有 Replay 和确定性回归降低模型调用；达到预算或停止门即记录 blocker。真实六旗舰与独立评测验收后再做 T15；许可证和公开发布另需授权。所有实际结果只更新 docs/tasks.md 及相应证据，不维护平行任务清单。

## 4. 本次未验证事项
没有访问最新仓库源码与全部本地 Markdown，没有执行模型、测试或 Benchmark。本包仅完成设计级一致性检查，不声称修复了0/10。诊断根因、实际接口、上游锁定版本以 T16 运行证据为准。
