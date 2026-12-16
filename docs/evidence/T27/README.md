# T27 可信 Memory 与 Skills 经验复用（FR-25）

## 实现摘要

- **事实记忆与程序性技能分离**：
  - 事实偏好记忆（`src/cartremedy/context.py` `Memory`）：强制 `source="user"` 与 `confirmed=True`，支持 `owner`/`role`/`tenant_id` 隔离、`expires_at` TTL 过期过滤、版本更新与显式删除。
  - 验证式候选技能生命周期（`src/cartremedy/storage/__init__.py` 迁移 #9 `skill_candidates`、`src/cartremedy/skill_candidates.py`）：`extract_from_verified_trace` 仅允许从已验证/有回执的本主体轨迹提取 `draft` 候选（拒绝未验证/失败/跨主体轨迹）；必须经 `run_regression` 隔离回归通过（`regressed`）并经显式 `decide(approve=True)` 才可激活为版本化 `active` 技能（自动替代旧版）；支持 `decide(approve=False)` 拒绝与 `revoke` 一键撤回，绝不自动修改生产提示词。

## 验证结果

- **离线单元测试**（`tests/test_t27_memory_skills.py`，73/73 通过）：覆盖未确认/非用户记忆拒绝、TTL 过期、跨主体隔离、更新/删除；覆盖未验证/跨主体轨迹提取拒绝、未经回归批准拒绝、完整 `extract → regress → approve → v2 supersede → revoke` 及 `reject` 闭环。
