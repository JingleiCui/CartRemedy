# CartRemedy 完整建设计划 — 交接说明

本包根据最新上传的 tasks(9).md、architecture(3).md、T18 实测报告及此前已确认的设计编制。项目唯一名称 CartRemedy。不是代码修改，不是新的版本分支。

## 使用方式
1. `replace/docs/tasks.md` 基于最新任务表完整修改，保留 T01–T17 历史状态和实测、T18/T19/T15 阻塞事实；如本地又有新记录，先 diff 合并最新证据，不覆盖新增进度。
2. `merge/` 下对应 Markdown 是最新权威增量章节，合并到仓库同名文件，不直接覆盖整份已有文档；移除/改写与最新授权冲突的活跃开发次数限制和“只到 MVP”表述。历史 evidence 中原有次数/失败不改写。旧 QS 的开发次数规则被覆盖，但运行时与正式独立实验预算保留。
3. 已上传的 architecture 是实际现状，不替换；T18 及后续实际实现后由 Coding Agent 更新。README、implementation-guide、interview 按 T15/T30 实证更新，不提前宣传。没有 CLAUDE.md，不另建任务清单、不保留双规格目录。
4. 按 Project Development Skill Deep 增量 Analyze 核对 FR-18–28、任务依赖及安全/评测一致性，再持续执行。T18 优先；T20–T27 依赖就绪可继续，不因许可证或例行汇报停住。T19 仅在 T18 通过后运行；T15 是 MVP 里程碑；T30 是完整交付。

## 文件
- replace/docs/tasks.md
- merge/AGENTS.md
- merge/docs/constitution.md
- merge/docs/product.md
- merge/docs/research.md
- merge/docs/evaluation.md
- merge/docs/specs/cartremedy/spec.md
- merge/docs/specs/cartremedy/clarify.md
- merge/docs/specs/cartremedy/plan.md

## 约束
默认本地 Qwen3.5 9B，额外 API 0 元。本地开发测试不限固定次数，安全边界与冻结独立评测不放宽。不进行真实外部交易、未授权发布或不可逆操作。所有新增任务是计划；未核实最新仓库源码和未上传的最新文档，具体接口/版本以实际探针为准，不能将本包当作代码已完成或许可已审查。Medusa/PG 为完整建设提出的扩展默认，保留 Retail/SQLite 轻量模式；可选增强不强制。遇到真实 blocker 记录并推进其他任务，不重造商城或无界调参。
