# Ingest Result Storage Implementation Plan

**Goal** 让新导入结果保留一份完整快照，并验证指定项目的既有数据。

**Architecture** 在尝试表维护完整快照。批次条目固定尝试号并保存列表 ID。旧值继续走内联读取分支。

**Tech stack** Python、Psycopg、PostgreSQL 18、pytest。

- [x] 记录指定项目的批次、尝试、来源和知识版本基线。
- [x] 在测试库用新回归复现成功结果重复写入。
- [x] 添加数据库兼容结构并修改完成事务和读取路径。
- [x] 在隔离库验证旧条目、成功与失败尝试、跨项目隔离、恢复和删除约束。
- [x] 独立验证历史迁移候选和回退。对比受保护项目的业务数据。
