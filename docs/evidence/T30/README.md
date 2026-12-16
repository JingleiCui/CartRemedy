# T30 完整项目交付与干净环境验证（FR-28）

## 干净环境可复现验证

- 执行命令：全新临时目录拷贝源码，链接锁定 Retail 上游后运行 `uv sync --locked --offline --python 3.12 && uv run --locked pytest -q && uv run --locked cartremedy --help`。
- 实测结果（[clean-environment.log](clean-environment.log)）：离线安装 48 个锁定依赖（含 `pypdf`）、构建 `cartremedy==0.1.0`、**73 项离线安全与功能回归全部通过**、CLI 入口正常。

## 开源交付边界与待授权阻塞

- **已就绪**：双端 15/15 Retail 真实模型闭环（[T28](../T28/README.md)）、T18 六旗舰 6/6（[T18](../T18/README.md)）、T19 公开独立评测（[T19](../T19/README.md)）、T29 全产品保留集配对评测（[T29](../T29/README.md)）、T21 知识库 RAG、T22 技能/DAG 规划、T23 持久化租约与启动对账、T26 隔离 Checkpoint Fork、T27 可信记忆与验证式 Skill 生命周期、完整架构与任务证据。
- **如实记录的环境阻塞**：T24（Medusa 真实后端）与 T25（PostgreSQL 多 Worker 真实进程）受限于本机未安装 PostgreSQL 且 Docker 守护进程未运行，已保留完整 Adapter/DDL/并发测试并标记 `Blocked`。
- **待权利人授权项**：自有代码许可证选择、Git push 与实际公开发布均须权利人明确授权，未授权前 T15 与 T30 保持 `Blocked`，不虚报已完成公开发布。
