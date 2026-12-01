"""Automatic project search indexes with a shared manual recovery endpoint."""


def install(app, service):
    @app.get('/api/projects/{p}/indexes/status')
    def status(p: str, include_counts: bool = True):
        return service.data.projection_status(p, service.projection_sync, include_counts=include_counts)

    @app.post('/api/projects/{p}/indexes/rebuild', status_code=202)
    def rebuild(p: str):
        service.data.get_project(p)
        return app.state.jobs.enqueue_index(p)
