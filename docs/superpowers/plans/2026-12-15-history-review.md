# 历史复核调度实施计划

目标是让技术异常可以续跑，并让已审核的结果独立提交。使用 Python、已有本地模型调用和发布回执接口。

- [x] 在 tests/scripts/test_history_review.py 模拟断流、语义留审、重复结果、进程重启、版本变化和发布断线。
- [x] 在 scripts/history_review.py 实现固定队列对账、单实例锁、原子进度、限次退避和审核通过的草案提交。
- [x] 用本机项目运行器连接两份历史清单、内网模型和正式写入验证。保持新资料抽取暂停。
- [x] 离线运行新测试与原发布测试，线上只对指定 ID 观察和核验，记录未解决项。

## 本次运行与恢复

从服务仓库根目录运行。业务清单和本地适配器在本机 .temp/v24-pending-20261215 下，依赖原复核脚本和原文快照。清理临时目录前须保留这些文件。仓库中的通用模块不含项目数据或凭据。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONIOENCODING = 'utf-8'
& D:/anaconda/envs/llm_model/python.exe -u .temp/v24-pending-20261215/history40.py --watch
```

同一队列只允许一个调度器。关机后使用同一命令恢复，未配置系统开机自启。要暂停调度可在上述项目运行目录创建 pause-history 文件。要同时暂停原模型工作进程，使用 pause-model。当前已发请求可能先返回。不要重新运行最初的选样脚本。

在 bound-review/review27/history-status.json 查看进展。returned 包含有效的留审判断，missing 包含尚未轮到的候选，partial_missing 指已返回请求中缺失的决定。正常留审不会重发。每项技术补跑最多四轮，批量上限依次为 5、2、1、1。结果单独保存到对应模型目录下的 recovered 子目录。最终按数据库状态和复核结果生成 history-dispositions.json。若要排查耗尽的项，查看同级队列的 resume.json 文件。

正式写入仅认经独立核验的固定清单。本轮清单含 6 条，已通过图谱、台账与原文定位核对。其他模型建议不会自动加入这份清单。新定义另经审查、草案提交与批准后，由审核方在同目录提供 approved-release.json，固定 project、release、queues（按两份队列顺序的 pin）、candidate_ids（新定义来源）、draft_id、revision 和 validation_fingerprint。禁止从模型响应直接生成授权文件。

没有授权文件时不发版。未通过、指纹变化、校验告警均保留复核。发布中断时保留 release-checkpoint.json 以查询原请求。已审核的旧类型关系可以先写入。两份冻结队列完成对账后再尝试一次集中发版，避免运行中的模型继续使用过期定义。实际发版与断线恢复已做模拟测试，本次没有新草案可供真实发版。
