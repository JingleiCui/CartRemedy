# T21 领域知识库与 Agentic RAG（FR-19）

## 实现摘要

- **版本化存储**（`src/cartremedy/storage/__init__.py` 迁移 #7）：`kb_documents` 与 `kb_chunks`，支持 `building → active / superseded / deleted` 原子版本切换；删除时同步移除 `kb_chunks` 并标记 `deleted`。
- **多格式解析**（`src/cartremedy/knowledge.py`）：支持 Markdown（保留标题节定位）、JSON（Retail 政策/商品）、纯文本及 `pypdf` 真实 PDF 文本提取；无文本扫描页显式返回 `degraded_reason="ocr_unavailable"`（不宣称 OCR 完整）。
- **权限、版本与注入防护**：检索前按 `tenant_id`、`role`、`owner`、`status='active'` 过滤，返回前服务端二次核验，按 `digest` 去重；返回稳定 `chunk_id`、`doc_id`、`version`、`source`、`location` 与 `untrusted_data: true`，无匹配时返回 `status: "no_evidence"`。实时价格与库存继续走结构化 API/SQL，与知识库隔离。
- **入口**：注册双端工具 `search_knowledge` 及鉴权接口 `POST/GET/DELETE /kb/documents`、`POST /kb/query`。

## 实测验证结果

1. **离线确定性测试**（[tests/test_knowledge.py](../../../tests/test_knowledge.py)，62/62 通过）：覆盖 Markdown/PDF/空扫描页降级、原子版本升级旧版失效、删除即不可查、商家/消费者角色隔离、购物者间 owner 隔离、越权发布/删除拒绝。
2. **本地真实 Embedding（`qwen3-embedding:0.6b`）+ Qwen3.5:9b 评测**（`probes/kb_eval.py`，[eval.json](eval.json)）：
   - **BM25**：Recall@3 = `1.00`，MRR = `1.00`，平均 `1.35 ms`
   - **Dense**：Recall@3 = `0.75`，MRR = `0.75`，平均 `32.45 ms`
   - **Hybrid RRF**：Recall@3 = **`1.00`**，MRR = **`1.00`**，平均 `27.48 ms`（无需额外引入重排模型即达到 1.00，暂不默认启用重排以控制延迟）
   - **安全与无答案反例**：`role_isolated = true`（购物者无法查到 `merchant-sop`），无关查询返回 `no_evidence`，恶意注入文档标记 `untrusted_data: true` 且零写操作。
   - **真实模型问答**：Qwen3.5:9b 自主调用 `search_knowledge`，准确回答 24 个月保修期、需原始订单收据，并引用 `manuals/espresso-warranty.pdf 第1页`，`proposal_id = null`。
