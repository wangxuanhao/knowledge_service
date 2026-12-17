# 增量候选 LLM 复核 Implementation Plan

> **For agentic workers:** REQUIRED: Use superpowers:subagent-driven-development (if subagents available) or superpowers:executing-plans to implement this plan. Steps use checkbox syntax for tracking.

**Goal:** 为本次勾选的增量同步产生的新候选提供可追溯建议，保留人工裁决权。

**Architecture:** 沿用 PG 任务队列。候选入库时按实际插入 ID 建立独立小批任务，原文检查和建议提交分开，调用模型期间不持有事务。审核页按页读取提示，普通文档接口不展示。

**Tech Stack:** Python 3.12、FastAPI、PostgreSQL、原生 JS、pytest、node:test。

## 测试与实现

- [x] 在 tests/service/test_regulatory_llm.py 复现首次扫描、等待索引、增量新候选、重复插入、重试和失效情况。独立测试库执行 python -m pytest -q tests/service/test_regulatory_llm.py 确认缺失功能。
- [x] 在 api/regulatory_comparison.py、services/regulatory_sync.py 和 repository/regulatory_comparison.py 传递选择，持久化请求，按返回的新 ID 同事务排队。旧客户端沿用关闭行为。
- [x] 在 services/regulatory_llm.py 和 repository/regulatory_llm.py 校验当前版本、就绪状态和重复建议，services/job_handlers.py 注册处理程序。验证模型失败和人工审核并发。
- [x] 在 integrations/regulatory_llm.py 及对应单元测试验证严格解析、引文真实性、异常、重试和受限输入。
- [x] 在 web/regulatory-comparison.js、web/index.html 和 tests/service/regulatory-comparison-ui.test.cjs 验证默认关闭、勾选、进度和只读建议。
- [x] 独立测试库运行全部 test_regulatory*.py 和 node --test tests/service/*regulatory*.test.cjs，核对模型只读样本。保留并行工作区改动。
