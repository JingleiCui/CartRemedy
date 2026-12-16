# T30 完整项目交付与干净环境最终验证（FR-28）

## 全部技术交付门已通过

- **正式 PostgreSQL 17.12 + pgvector 0.8.7 底座**（[T25](file:///Users/cuijinglei/PycharmProjects/CartRemedy/docs/evidence/T25/README.md)）：Docker Compose 隔离容器 + Alembic 迁移（21 张表）+ `PostgresStorage` 正式默认模式 + 真实 3 进程 `SKIP LOCKED` / `fencing_epoch` 多 Worker 治理。
- **知识库 pgvector + 技能编排 + 隔离 Fork/OTel + 候选 Skill 复用**（[T21](../T21/pgvector-eval.json)、[T26/T27](../T26/t26-t27-pg.json)）：全链路运行在正式 PG 17 上。
- **真实 Medusa v2.18.0 双端 E2E**（[T24](../T24/README.md)）：独立 `cartremedy_medusa` 数据库，购物结账与商家库存闭环及独立 HTTP 读回全通过。
- **正式 PG 双端 15/15 业务旅程**（[pg-journeys.json](../T28/pg-journeys.json)、[pg-f1-f3-m4.json](../T28/pg-f1-f3-m4.json)、[pg-f3.json](../T28/pg-f3.json)、[t25a-pg.json](../T25/t25a-pg.json)）：全部 15 类 Retail 场景与跨端促销→结账闭环在正式 PG 17 上通过。
- **正式 PG 保留集独立评测**（[pg-heldout-paired.json](../T29/pg-heldout-paired.json)）：P1–P4 Basic (8K) **4/4 (100%)** vs Enhanced (`full` 16K) **4/4 (100%, prompt token -15.2%)**，零 API 费用；历史 T19/T29 结果完整保留。
- **干净环境离线锁文件验证**（[clean-environment-pg.log](clean-environment-pg.log)）：全新目录 `uv sync --locked --offline --python 3.12`、**73/73 离线回归**、`alembic upgrade head` 与 `cartremedy serve --help` 全部通过。

## 唯一剩余阻塞（非技术项）

- 自有代码开源许可证确认及实际 `git commit / push / release` 公开发布授权尚未由权利人确认，故 T15 与 T30 保持 `Blocked`。
