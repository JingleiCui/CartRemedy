# T25 PostgreSQL 正式存储与多 Worker 执行治理（Completed）

## T25-A：PostgreSQL 17.12 + pgvector 0.8.7 正式数据底座

- **隔离环境**：[docker-compose.yml](../../../docker-compose.yml)（`pgvector/pgvector:pg17`，端口 `127.0.0.1:55432`，独立库 `cartremedy` 与 `cartremedy_medusa`），Alembic 迁移 [0001_initial_pg.py](../../../alembic/versions/0001_initial_pg.py) 创建全部 21 张正式表。
- **正式接入**：[postgres.py](../../../src/cartremedy/storage/postgres.py) 实现完整 `PostgresStorage`（SQLAlchemy 2 连接池、`SET TRANSACTION READ ONLY`、完整 Storage 契约）；[cli.py](../../../src/cartremedy/cli.py) 默认 `--storage postgres`（不可达即拒绝启动，不静默回退），SQLite 仅显式 `--storage lite`。
- **真实 PG 验收**（[t25a-pg.json](t25a-pg.json)）：Alembic 升降级重建、`fail_closed: true`、`cas_blocked: true`、事务回滚，以及 Qwen3.5:9b 在正式 PG 上的 **F2 结账** 与 **F5 补货** 闭环均通过，独立读回 3 笔回执与 54 条事件。

## T25-B：真实多进程 Multi-Worker 竞争、续租、Fencing 与效果事务

- **实现**：[durable.py](../../../src/cartremedy/durable.py) 新增 `PgJobQueue`，基于 PG `NOW()` 时钟、`FOR UPDATE SKIP LOCKED`、单调 `fencing_epoch`、过期禁止续租及同事务 `effect + receipt + outbox` 原子提交。
- **真实 3 进程 PG 验收**（[t25b-multiworker.json](t25b-multiworker.json)）：
  - `proc-A` 与 `proc-B` 并发竞争同一 `task_jobs` 行，仅 `proc-A` 领取成功（`epoch=1`），`proc-B` 跳过。
  - 2s 租约过期后 `proc-C` 接管（`epoch=2`，`heartbeat=true`），原子提交 `AR-1002` 补货 +4、1 条回执、1 条 outbox。
  - `proc-A` 延迟醒来尝试以旧 `epoch=1` 写入 +99 库存被 `Conflict("fenced_worker")` 拦截，库存保持 `4`；`waiting_approval` 任务保持暂停不被领取；过期崩溃任务经 `requeue_expired_running` 自动重排并由新 Worker 领取。

## 2026-12-20 L0 只读快照

- 同环境停在 L0，未加载 27B：[rt04-p01-snapshot-1797764100](production/rt04-p01-snapshot-1797764100/snapshot.public.json)
- 历史 27B 8K 空载失败仍保留：[rt04-p03-clean-27b-1797754697](production/rt04-p03-clean-27b-1797754697/)
- 用户重启后 L0 通过新环境门：[rt04-l0-20261220-195545](production/rt04-l0-20261220-195545/snapshot.public.json)
- 重启后 27B 8K L1 空载压力 2 停止：[rt04-l1-20261220-195553](production/rt04-l1-20261220-195553/summary.public.json)
