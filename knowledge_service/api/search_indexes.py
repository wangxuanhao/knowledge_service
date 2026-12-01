"""Automatic project search indexes with a shared manual recovery endpoint."""


# 自动维护与手动恢复共用项目索引状态，页面可以用同一套状态展示进度。
def install(app, service):
    # 用于显示项目检索索引是否可用、是否在构建，以及索引处理到哪个项目变更。
    # 状态结合项目和 Milvus 的进度、后台任务、模型标识等判断。轮询可传 include_counts=false，避免每次重算索引明细。
    @app.get('/api/projects/{p}/indexes/status')
    def status(p: str, include_counts: bool = True):
        return service.data.projection_status(p, service.projection_sync, include_counts=include_counts)

    # 当索引需要人工恢复或重建时提交后台任务。返回 202 和任务信息，界面再用状态接口查看构建结果。
    # 同一项目已有排队、运行或等待重试的任务时复用现有任务，避免人工触发与自动维护并行重建索引。
    @app.post('/api/projects/{p}/indexes/rebuild', status_code=202)
    def rebuild(p: str):
        service.data.get_project(p)
        return app.state.jobs.enqueue_index(p)
