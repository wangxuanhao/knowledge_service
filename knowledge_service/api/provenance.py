"""Read the immutable provenance captured for one offered answer citation."""
# 引用读接口沿答案生成时固定的来源链路读取，旧答案可以继续定位当时引用的资料。
import re

from fastapi.responses import JSONResponse

from ..services.provenance import ProvenanceService


# 引用编号形如 E1、U1、R1 或 F1，后面的数字从 1 开始。在查账本前先拒绝不符合格式的引用。
_CITATION = re.compile(r'[EURF][1-9][0-9]*\Z')


# 答案不存在和所选引用不存在有独立的错误码，便于客户端判断应提示答案丢失还是只找不到该条证据。
def _not_found(subject):
    detail = ('未找到该项目的答案。' if subject == 'answer' else '未找到该答案的证据引用。')
    return JSONResponse(status_code=404, content={
        'code': f'provenance_{subject}_not_found', 'detail': detail})


def install(app, service):
    # 用户点开答案中的引用时，按项目、答案活动 ID 和引用编号读取当时保存的证据链。
    # 证据链串起答案、检索运行、被提供的材料、记录版本与原始资料位置。知识后续修订时仍按答案绑定的版本核对。
    # 先核对活动属于本项目且类型是答案，再核对引用编号和当时提供的证据清单，防止从无关活动解析引用。
    @app.get('/api/projects/{p}/answers/{answer_id}/evidence/{citation}/provenance')
    def answer_evidence_provenance(p: str, answer_id: str, citation: str):
        try:
            answer = service.data.get_provenance_activity(p, answer_id)
        except KeyError:
            return _not_found('answer')
        if answer['kind'] != 'answer':
            return _not_found('answer')
        if not _CITATION.fullmatch(citation):
            return _not_found('citation')
        try:
            return ProvenanceService(service.data).trace_answer_evidence(p, answer_id, citation)
        except KeyError:
            return _not_found('citation')
