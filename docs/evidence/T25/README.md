# T25 PostgreSQL 与多 Worker 执行治理（FR-23）— Blocked（缺少本地 PostgreSQL 服务）

## 已完成实现与并发验证

- **PostgreSQL 持久化与租约契约**（`src/cartremedy/storage/postgres.py`）：提供完整可复现 PostgreSQL DDL（`sessions`/`tasks`/`events`/`checkpoints`/`proposals`/`approvals`/`receipts`/`task_leases`）及基于 `SELECT ... FOR UPDATE` + `fencing_epoch` + `ON CONFLICT (idempotency_key) DO NOTHING` 的 `PostgresLeaseRepository`。
- **双 Worker 并发竞争验证**（`tests/test_t24_t25_backends.py` + `tests/test_t23_durable.py`，70/70 通过）：在 SQLite WAL 模式下使用真实多线程并发竞争同一任务租约，仅 1 个 Worker 获胜（`fencing_epoch=1`），租约过期接管递增 epoch，旧 Worker 写入被 `Conflict("fenced_worker")` 拒绝，SQLite 轻量模式零退化。

## 真实环境阻塞

- 探针检查结果：本机未安装 PostgreSQL（`psql`/`pg_isready`/`postgres` 未找到）且 Docker 守护进程未启动，无法执行真实 PostgreSQL 双进程多 Worker 集成测试。
- 按原则不以 SQLite 替代 PostgreSQL 真实集成验收，T25 标记 `Blocked`，保留完整 DDL/Repository 代码与并发单测，继续推进 T26/T27/T28/T29/T30。
