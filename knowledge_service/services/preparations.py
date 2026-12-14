"""Owned staging and explicit parse/publication application workflow."""
from collections import OrderedDict
from copy import deepcopy
from contextlib import nullcontext
from functools import cache
import base64
import hashlib
import html
import io
import logging
import mimetypes
import os
import posixpath
from pathlib import Path
import re
from stat import S_ISDIR, S_ISREG
from threading import Lock
import zipfile
from uuid import uuid4
from importlib.metadata import version,PackageNotFoundError

from ..core.logging import log_context, project_operation
from ..models import UploadOptions,IngestBatchSettings
from ..repository.preparation_store import PreparationStore,encoded
from ..integrations.document_package import SingleDocumentPackageReader
from ..integrations.document_attachments import PdfAttachments
from ..integrations.document_parser import HTML_EXTENSIONS
from ..integrations.markdown_parser import parse_html, parse_markdown
from ..integrations.pdf_preview import render_immutable_pdf_page

LOG = logging.getLogger(__name__)
_IMAGE_UPLOAD_MIMES = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
}


class PreparationConflict(ValueError):
    def __init__(self,message,items=None):
        super().__init__(message)
        self.items=items or []


def recognition_error(result):
    """Technical recognition failures block publication, including old caches."""
    informational = {'ocr_disabled', 'ocr_text_filtered', 'ocr_low_confidence', 'asr_no_audio', 'asr_no_speech'}
    return next((w for w in (result or {}).get('warnings', [])
        if isinstance(w, dict) and (str(w.get('code', '')).startswith(('ocr_', 'asr_'))
            or w.get('code') == 'source_asset_missing')
        and not (w.get('severity') == 'warning'
                 and (w['code'] == 'source_asset_missing' or str(w['code']).startswith('ocr_')))
        and w['code'] not in informational), None)


def validate_file(data,name):
    """Container checks only; never extract text, render pages or run models."""
    suffix=Path(name).suffix.lower()
    if suffix=='.pdf':
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
        try:
            if not data.lstrip().startswith(b'%PDF-'):raise ValueError('PDF 文件头无效')
            with io.BytesIO(data) as stream:
                document=PdfReader(stream,strict=False)
                if document.is_encrypted and not document.decrypt(''):raise ValueError('PDF 已加密，请上传可读取的原文件')
                if len(document.pages)<1:raise ValueError('PDF 没有页面')
        except PdfReadError as exc:raise ValueError('PDF 结构损坏，请检查原件') from exc
    elif suffix=='.docx':
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                reader=SingleDocumentPackageReader()
                files,_=reader._members(archive)
                if '[Content_Types].xml' not in files or 'word/document.xml' not in files:
                    raise ValueError('DOCX 缺少 Word 文档结构')
        except zipfile.BadZipFile as exc:raise ValueError('DOCX 容器损坏，请检查原件') from exc
    elif suffix in _IMAGE_UPLOAD_MIMES:
        from ..integrations.document_media import inspect_image
        try:inspect_image(data, _IMAGE_UPLOAD_MIMES[suffix])
        except (OSError,SyntaxError) as exc:raise ValueError('图片结构损坏，请检查原件') from exc
    elif suffix in ('.mp4','.webm'):
        from ..integrations.video_asr import inspect_video
        inspect_video(data,mimetypes.guess_type(name)[0])


def options(raw):
    raw=dict(raw)
    parse_config=raw.pop('parse_config',{})
    if not isinstance(parse_config,dict):raise ValueError('parse_config 必须为对象')
    if set(parse_config)-{'ocr_mode'} or parse_config.get('ocr_mode','auto') not in ('auto','disabled'):
        raise ValueError('解析配置仅支持 ocr_mode=auto/disabled')
    value=UploadOptions.model_validate(raw).model_dump()
    value['parse_config']=parse_config
    return value


def _parser_runtime():
    root=Path(__file__).resolve().parents[1]
    code=['integrations/document_parser.py','integrations/document_package.py','integrations/image_ocr.py',
          'integrations/video_asr.py','services/source_ingest.py','services/image_ocr.py','services/video_asr.py',
          'services/source_documents.py','services/source_media.py','integrations/markdown_parser.py',
          'integrations/document_media.py','integrations/pdf_text_layer.py']
    versions={path:hashlib.sha256((root/path).read_bytes()).hexdigest() for path in code}
    legacy_media_keys = {'KG_IMAGE_OCR_BACKEND', 'KG_IMAGE_OCR_PROTOCOL', 'KG_IMAGE_OCR_URL',
                         'KG_IMAGE_OCR_MODEL', 'KG_IMAGE_OCR_API_KEY'}
    model_config={key:value for key,value in os.environ.items()
        if key not in legacy_media_keys and key.startswith(
            ('KG_DOCUMENT_','KG_OCR_','KG_IMAGE_OCR_','KG_VIDEO_ASR_','KG_SOURCE_REMOTE_'))}
    model_config.setdefault('KG_DOCUMENT_ARTIFACTS_PATH',str(root.parent/'data/model/document-parser/docling'))
    model_config.setdefault('KG_IMAGE_OCR_MODEL_ROOT','data/model/ocr/pp-ocr-v6-small')
    model_config.setdefault('KG_VIDEO_ASR_MODEL_ROOT','data/model/asr/SenseVoiceSmall')
    model_config.setdefault('KG_VIDEO_ASR_VAD_ROOT','data/model/asr/speech_fsmn_vad_zh-cn-16k-common-pytorch')
    for key,value in list(model_config.items()):
        if key.endswith(('_PATH','_DIR','_ROOT','_CONFIG')):
            path=Path(value).expanduser()
            if key=='KG_DOCUMENT_ARTIFACTS_PATH' and not path.is_absolute():path=root.parent/path
            model_config[key]=str(path.resolve())
    runtime={}
    for package in ('docling','docling-core','rapidocr','onnxruntime','funasr','torch','semantica','pypdfium2'):
        try:runtime[package]=version(package)
        except PackageNotFoundError:runtime[package]=None
    # An unchanged model directory string must not hide replaced model artifacts.
    artifacts={}
    for key,value in model_config.items():
        if key.endswith(('_PATH','_DIR','_ROOT','_CONFIG')):
            path=Path(value)
            try:
                info = path.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if S_ISREG(info.st_mode):
                artifacts[key] = (info.st_size, info.st_mtime_ns)
            elif S_ISDIR(info.st_mode):
                model_files = []
                extensions = {'.onnx', '.json', '.yaml', '.yml', '.pt', '.pth', '.bin', '.txt', '.safetensors'}
                for child in sorted(path.rglob('*')):
                    if child.suffix.lower() not in extensions:
                        continue
                    try:
                        entry = child.stat()
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    if S_ISREG(entry.st_mode):
                        model_files.append((str(child.relative_to(path)), entry.st_size, entry.st_mtime_ns))
                artifacts[key] = model_files
    model_config.pop('KG_DOCUMENT_OCR_MODE',None)
    return versions, model_config, runtime, artifacts


def fingerprint(digest, name, config, parser_runtime=None, *, media_profile_ids=None):
    """Business metadata and chunk settings never enter the parse identity."""
    versions, model_config, runtime, artifacts = (parser_runtime or _parser_runtime)()
    effective_config={'ocr_mode':config.get('ocr_mode',os.getenv('KG_DOCUMENT_OCR_MODE','auto'))}
    if media_profile_ids:
        effective_config['media_profiles'] = media_profile_ids
    return hashlib.sha256(encoded([digest,Path(name).suffix.lower(),effective_config,versions,model_config,runtime,artifacts]).encode()).hexdigest()


def chunk_version(item):
    code=hashlib.sha256((Path(__file__).parent/'chunking.py').read_bytes()).hexdigest()
    return hashlib.sha256(encoded([item['parser_fingerprint'],{key:item['options'][key] for key in ('chunk_size','chunk_overlap','chunk_strategy')},code]).encode()).hexdigest()


def apply_fields(original,fields,mode='overwrite'):
    result=deepcopy(original)
    for key,value in fields.items():
        if key=='applicability':
            if value is None:
                if mode=='overwrite':
                    result[key]=None
                    result.setdefault('metadata',{}).pop('applicability',None)
                continue
            if not isinstance(value,dict):raise ValueError('applicability 必须为对象')
            scope=deepcopy(result.get(key) or {})
            for dimension,setting in value.items():
                current=scope.get(dimension)
                if mode=='overwrite' or not current or current.get('mode')=='unknown':
                    scope[dimension]=deepcopy(setting)
            result[key]=scope
        elif key=='metadata':
            if not isinstance(value,dict):raise ValueError('metadata 必须为对象')
            metadata=deepcopy(result.get(key) or {})
            for name,setting in value.items():
                if mode=='overwrite' or metadata.get(name) in (None,'',{},[]):metadata[name]=deepcopy(setting)
            result[key]=metadata
        elif mode=='overwrite' or result.get(key) in (None,'',{},[]):result[key]=deepcopy(value)
    return result


class Preparations:
    def __init__(self,service,uploads,sources,batches):
        self.service,self.uploads,self.sources,self.batches=service,uploads,sources,batches
        self.store=PreparationStore(service.repository)
        self._attachment_indexes=OrderedDict()
        self._attachment_indexes_lock=Lock()

    def media_profile_ids(self, project, store=None):
        if project and hasattr(self.sources, 'media_profile_ids'):
            return self.sources.media_profile_ids(project, reader=store.repo if store is not None else None)
        return {}

    def create(self,project,owner,defaults):
        self.service.data.get_project(project)
        return self.public(self.store.create(project,owner,options(defaults)))

    def list(self,project,owner):
        with self.service.repository.independent_read_view() as reader:
            reader.get_project(project)
            store = PreparationStore(reader)
            parser_runtime = cache(_parser_runtime)
            return {'items': [self.public(session, parser_runtime=parser_runtime, store=store)
                              for session in store.list(project, owner)]}

    def _get(self,project,identifier,owner):
        self.service.data.get_project(project)
        return self.store.get(project,identifier,owner)

    @staticmethod
    def item(session,identifier):
        for item in session['items']:
            if item['id']==identifier:return item
        raise KeyError('preparation item not found')

    def get(self,project,identifier,owner):
        with self.service.repository.independent_read_view() as reader:
            reader.get_project(project)
            store = PreparationStore(reader)
            return self.public(store.get(project, identifier, owner), store=store)

    def settings(self,project,identifier,owner,settings,expected_version):
        validated=IngestBatchSettings.model_validate(settings).model_dump(exclude_unset=True)
        with self.store.guard(project):
            session=self._get(project,identifier,owner)
            if expected_version!=session.get('settings_version',0):
                raise PreparationConflict('入库设置版本冲突，请刷新后修改')
            session['publication_settings']=validated
            session['settings_version']=session.get('settings_version',0)+1
            self.store.save(session)
            return self.public(session)

    def public_item(self,item,parser_runtime=None,*,task=None,store=None,media_profile_ids=None):
        store = store if store is not None else self.store
        # 对外返回条目的当前阶段和结果是否可用。内部预览快照、重放标识和原始结果缓存在这里收口，界面另走结果接口读取内容。
        private_fields = {'upload_key', 'upload_request', 'published_snapshot', 'task_id',
                          'source_result', 'cancelled_task_id'}
        value = {key: deepcopy(val) for key, val in item.items() if key not in private_fields}
        value.update(progress=None,started_at=None,heartbeat_at=None,error=item.get('error'),stage=item.get('status','staged'),result_ready=False)
        if task is None and item.get('task_id'):
            task=store.task_status(item['task_id'])
        if task is not None:
            media_profile_ids = task.get('media_profile_ids')
        elif media_profile_ids is None:
            media_profile_ids = self.media_profile_ids(item.get('project_id'), store)
        value['parse_task_id']=task['id'] if task else None
        # 只有与当前文件和解析配置对应的任务才能提供进度。取消、过期和已提交的条目保留自己的业务状态。
        if task and task['fingerprint']==item['parser_fingerprint'] and item['status'] not in ('cancelled','stale','published'):
            value.update(status='reused' if item['status']=='reused' and task['status']=='completed' else task['status'],
                stage=task['stage'],started_at=str(task['started_at']) if task.get('started_at') else None,
                heartbeat_at=str(task['heartbeat_at']) if task.get('heartbeat_at') else None,error=task.get('error'))
        if task and task.get('result') and task['fingerprint']==item['parser_fingerprint']:
            value['result_ready']=value['status'] in ('completed','reused','published')
            value['vectorization'] = deepcopy(task['result'].get('vectorization'))
            if value['vectorization'] and value['vectorization']['status']=='ready':
                from ..domain.search_projection import document_heading
                from .project_embeddings import encoder_for
                heading=document_heading(item['options'].get('title') or item['original_name'],item['original_name'])
                if (value['vectorization'].get('heading')!=heading or
                        task['result'].get('chunk_settings')!={k:item['options'][k] for k in ('chunk_size','chunk_overlap','chunk_strategy')} or
                        value['vectorization'].get('model')!=encoder_for(self.service,item['project_id']).identity):
                    value['vectorization']['status']='pending'
        value['reusable']=bool(task and task['status']=='completed' and task['fingerprint']==item['parser_fingerprint'])
        value['existing_documents']=store.existing_documents(item['project_id'],item['file_sha256']) if item.get('project_id') else []
        if item['status']=='cancelled' and item.get('cancelled_task_id'):
            cancelled=store.task_status(item['cancelled_task_id'])
            if cancelled and cancelled['status']=='cancelling':value.update(status='cancelling',stage='cancelling')
        if not task and item.get('project_id'):
            cached=store.find_task_status(item['project_id'],item['parser_fingerprint'])
            value['reusable']=bool(cached and cached['status']=='completed' and not recognition_error(cached.get('result')))
            value['existing_task_status']=cached['status'] if cached else None
        error=recognition_error(task.get('result')) if task else None
        if error:
            value.update(result_ready=False,reusable=False)
            if item['status'] not in ('cancelled','stale','published'):
                value.update(status='failed',stage='failed',error=error.get('message') or '附件识别未完成，请重试')
        # Readiness must use the same current runtime check as result(). A saved
        # completed task may belong to a parser/model version replaced since then.
        if (value['status'] not in ('published','queued','running','cancelling','cancelled')
                and (value['reusable'] or value['status'] in ('completed','reused','failed','stale'))
                and fingerprint(item['file_sha256'],item['original_name'],item['options']['parse_config'],
                                parser_runtime, media_profile_ids=media_profile_ids)!=item['parser_fingerprint']):
            value.update(status='stale',stage='stale',result_ready=False,reusable=False,
                error='解析器或模型已变化，请重新解析此文件。')
        return value

    def public(self,session,*,parser_runtime=None,store=None):
        parser_runtime = parser_runtime or cache(_parser_runtime)
        value={key:deepcopy(val) for key,val in session.items() if key not in {'operations','items'}}
        media_profile_ids = self.media_profile_ids(session['project_id'], store) if session['items'] else {}
        value['items']=[self.public_item(item, parser_runtime, store=store, media_profile_ids=media_profile_ids)
                        for item in session['items']]
        return value

    @project_operation(LOG, '上传待准备资料')
    def upload(self,project,identifier,owner,upload,raw,key):
        # Staging validates size/type and owns temporary-file cleanup on all outcomes.
        with self.service.repository.independent_read_view() as reader:
            reader.get_project(project)
            PreparationStore(reader).require(project,identifier,owner)
        staged=self.uploads.stage(upload,allow_package=True,max_bytes=self.batches.limits.max_file_bytes)
        try:
            data=staged.path.read_bytes()
            if not data:raise ValueError('文件为空')
            validate_file(data,staged.original_name)
            if staged.original_name.lower().endswith('.zip'):
                from ..integrations.document_parser import DocumentParseError
                try:SingleDocumentPackageReader().validate_upload(data)
                except (ValueError,zipfile.BadZipFile,RuntimeError) as exc:
                    raise DocumentParseError('invalid_package',str(exc)) from exc
            elif Path(staged.original_name).suffix.lower() in ('.md','.txt','.html','.htm'):
                data.decode('utf-8-sig')
            with self.store.guard(project):
                session=self.store.get(project,identifier,owner)
                merged=options({**session['defaults'],**raw})
                request=hashlib.sha256(encoded([staged.digest,staged.original_name,merged]).encode()).hexdigest()
                if key:
                    self._operation(session,'upload',key,[staged.digest,staged.original_name,merged])
                    prior=next((i for i in session['items'] if i.get('upload_key')==key),None)
                    if prior:
                        if prior['upload_request']!=request:raise PreparationConflict('上传幂等键与已有请求冲突')
                        return self.public_item(prior)
                if len(session['items'])>=self.batches.limits.max_batch_items or sum(i['size_bytes'] for i in session['items'])+staged.size>self.batches.limits.max_batch_bytes:
                    raise ValueError('超过会话文件数量或总大小上限')
                item=dict(id=uuid4().hex,project_id=project,original_name=staged.original_name,size_bytes=staged.size,file_sha256=staged.digest,
                    status='staged',options=merged,metadata_version=1,parser_fingerprint=fingerprint(
                        staged.digest,staged.original_name,merged['parse_config'],
                        media_profile_ids=self.media_profile_ids(project)),
                    batch_id=None,duplicate_of=next((i['id'] for i in session['items'] if i['file_sha256']==staged.digest),None),
                    upload_key=key,upload_request=request)
                item['chunk_version']=chunk_version(item)
                self.store.put_file(item['id'],identifier,data)
                session['items'].append(item)
                self.store.save(session)
                return self.public_item(item)
        finally:
            self.uploads.discard(staged)

    def _version(self,item,expected):
        if expected!=item['metadata_version']:
            raise PreparationConflict('配置版本冲突：'+item['id'])

    def _change(self,item,fields):
        merged=apply_fields(item['options'],fields)
        updated=options(merged)
        task = self.store.task_status(item['task_id']) if (
            item.get('task_id') and updated['parse_config'] == item['options']['parse_config']) else None
        media_profile_ids = task.get('media_profile_ids') if task else self.media_profile_ids(item.get('project_id'))
        current=fingerprint(item['file_sha256'],item['original_name'],updated['parse_config'],
                            media_profile_ids=media_profile_ids)
        old=item['parser_fingerprint']
        item['options']=updated
        item['metadata_version']+=1
        item['parser_fingerprint']=current
        item['chunk_version']=chunk_version(item)
        # 解析输入改变时把现有结果标为过期，使稍后确认不会使用旧内容。仅改业务描述字段时仍可保留相符的解析结果。
        if old!=current:
            item['status']='stale'
        # A published snapshot is immutable. A new publication needs an explicit identity decision.

    def patch(self,project,identifier,owner,item_id,fields,expected):
        with self.store.guard(project):
            session=self._get(project,identifier,owner)
            item=self.item(session,item_id)
            self._version(item,expected)
            old_task=item.get('task_id')
            self._change(item,fields)
            self.store.save(session)
            if item['status']=='stale' and old_task:
                self.store.detach(project,item)
                self.store.save(session)
            return self.public_item(item)

    def bulk(self,project,identifier,owner,ids,fields,versions,mode):
        with self.store.guard(project):
            session=self._get(project,identifier,owner)
            selected=[self.item(session,i) for i in ids]
            # 批量设置先检查全部所选条目的修订。只要有一项被修改，就返回冲突清单，用户刷新后可以按相同选择再提交。
            conflicts=[{'item_id':item['id'],'expected_version':versions.get(item['id']),'actual_version':item['metadata_version']}
                for item in selected if versions.get(item['id'])!=item['metadata_version']]
            if conflicts:raise PreparationConflict('配置版本冲突，请刷新所选文件',conflicts)
            detached=[]
            for item in selected:
                updated=apply_fields(item['options'],fields,mode)
                if updated!=item['options']:
                    self._change(item,updated)
                    if item['status']=='stale' and item.get('task_id'):detached.append(item)
            self.store.save(session)
            for item in detached:self.store.detach(project,item)
            self.store.save(session)
            return self.public(session)

    # 前端可能重发确认或解析请求。操作键用来复用原结果，并核对重发内容是否相同。
    def _operation(self,session,action,key,body):
        if not key:raise ValueError('需要 idempotency_key')
        token=action+':'+key
        # 幂等键用来识别同一次操作。摘要把会话和请求内容绑定在一起，防止客户端重用旧键时意外确认另一批条目。
        digest=hashlib.sha256(encoded([session['id'],body]).encode()).hexdigest()
        operation=self.store.db.execute('SELECT request_hash FROM preparation_operations WHERE project_id=? AND operation=? AND idempotency_key=?',
            (session['project_id'],action,key)).fetchone()
        if operation and operation['request_hash']!=digest:raise PreparationConflict('项目范围内该操作幂等键与已有请求冲突')
        if not operation:
            self.store.db.execute('INSERT INTO preparation_operations(project_id,operation,idempotency_key,session_id,request_hash) VALUES (?,?,?,?,?)',
                (session['project_id'],action,key,session['id'],digest))
        prior=session['operations'].get(token)
        if prior and prior['digest']!=digest:raise PreparationConflict('幂等键与已有操作冲突')
        return token,digest,prior

    @project_operation(LOG, '提交资料解析')
    # 开始解析时固定选中条目和配置版本，后台结果可据此判断是否还适用于当前草稿。
    def parse(self,project,identifier,owner,ids,versions,key,retry=False):
        with self.store.guard(project):
            session=self._get(project,identifier,owner)
            token,digest,prior=self._operation(session,'retry' if retry else 'parse',key,[ids,versions])
            if prior:return self.public(session)
            selected=[self.item(session,i) for i in ids]
            conflicts=[]
            for item in selected:
                if versions.get(item['id'])!=item['metadata_version']:
                    conflicts.append({'item_id':item['id'],'code':'configuration_conflict','actual_version':item['metadata_version']})
                if retry and self.public_item(item)['status'] not in ('failed','cancelled','stale'):
                    conflicts.append({'item_id':item['id'],'code':'not_retryable','message':'仅可重试失败、取消或解析结果过期的文件'})
            if conflicts:raise PreparationConflict('所选文件需要刷新或修正，本次未启动解析',conflicts)
            # 界面上的切片设置属于本会话入库设置；开始解析时必须落到每个文件，
            # 否则任务会用上传时的默认值切片，与用户选择不一致。
            configured=session.get('publication_settings') or {}
            chunk={key:configured[key] for key in ('chunk_strategy','chunk_size','chunk_overlap') if configured.get(key) is not None}
            media_profile_ids = self.media_profile_ids(project)
            for item in selected:
                chunk_fields = chunk
                if item['options'].get('metadata', {}).get('material_category') == 'regulatory':
                    chunk_fields = {**chunk, 'chunk_strategy': 'regulatory'}
                if any(item['options'].get(key) != value for key, value in chunk_fields.items()):
                    self._change(item, chunk_fields)
                # A changed parser/model runtime is a new explicit parse request.
                # 解析指纹绑定文件内容、名称与解析配置，重试可以复用有效的任务。切片版本另外用于判断预览是否仍与当前切片设置一致。
                item['parser_fingerprint']=fingerprint(item['file_sha256'],item['original_name'],item['options']['parse_config'],
                                                       media_profile_ids=media_profile_ids)
                item['chunk_version']=chunk_version(item)
                # A cancelled item can share a healthy completed task. Reset
                # only invalid cached results, never its neighbours' good work.
                cached=self.store.find_task(project,item['parser_fingerprint'])
                self.store.attach(project,item,retry=bool(cached and recognition_error(cached.get('result'))),
                                  media_profile_ids=media_profile_ids)
                item.pop('cancelled_task_id',None)
            session['operations'][token]={'digest':digest}
            self.store.save(session)
            for item in selected:
                with log_context(file_id=item['id'], task_id=item.get('task_id')):
                    LOG.info('已登记资料解析任务 · 状态=%s', item.get('status', '-'))
            return self.public(session)

    def cancel(self,project,identifier,owner,ids,remove=False):
        with self.store.guard(project):
            session=self._get(project,identifier,owner)
            selected=[self.item(session,i) for i in ids]
            for item in selected:item['status']='cancelled'
            self.store.save(session)
            for item in selected:self.store.detach(project,item)
            if remove:session['items']=[i for i in session['items'] if i['id'] not in ids]
            self.store.save(session)
            # Keep bytes while another shared task may depend on them; expiry reclaims them.
            return self.public(session)

    def result(self,project,identifier,owner,item_id,*,include_document_details=False):
        session=self._get(project,identifier,owner)
        item=self.item(session,item_id)
        task=self.store.task(item.get('task_id')) if item.get('task_id') else None
        if not task or task['status']!='completed' or task['fingerprint']!=item['parser_fingerprint'] or item['status'] in ('stale','cancelled'):
            raise PreparationConflict('解析结果尚未就绪或已过期')
        if fingerprint(item['file_sha256'],item['original_name'],item['options']['parse_config'],
                       media_profile_ids=(task.get('options') or {}).get('_media_profile_ids'))!=item['parser_fingerprint']:
            raise PreparationConflict('解析器或模型已变化，请明确重新开始解析')
        error=recognition_error(task.get('result'))
        if error:raise PreparationConflict('附件识别未完成，不能入库：'+(error.get('message') or error['code']))
        result=deepcopy(task['result'])
        result['warnings'] = [warning for warning in result.get('warnings', [])
                              if not isinstance(warning, dict) or warning.get('code') != 'ocr_low_confidence']
        item_options=item['options']
        title=item_options.get('title') or item['original_name']
        source_version_id=result['source_version_id']
        source=self.sources.get(project,source_version_id) if include_document_details else None
        # Rechunk from immutable native blocks and saved media receipts only.
        chunk_settings={k:item_options[k] for k in ('chunk_size','chunk_overlap','chunk_strategy')}
        from .source_ingest import contains_partial_image_ocr, prepare_source_ingest
        partial_ocr = contains_partial_image_ocr(result['chunks'])
        if result.get('chunk_settings')!=chunk_settings or partial_ocr:
            chunk_options={**item_options,'title':title}

            def build():
                frozen=source if source is not None else self.sources.get(project,source_version_id)
                chunks,text,warnings=prepare_source_ingest(self.sources,project,frozen,chunk_options,
                                                          cached_only=True, strict_media=True)
                combined=list(result.get('warnings',[]))
                combined.extend(w for w in warnings if w not in combined)
                return dict(chunks=chunks,text=text,warnings=combined[:100],chunk_settings=chunk_settings)

            replacement = (build() if partial_ocr else
                           self.store.rechunk_result(item['id'],source_version_id,item['chunk_version'],build))
            result.update(replacement)
            if (result.get('vectorization') or {}).get('status')=='ready':
                result['vectorization']=dict(status='pending')
        if source is not None:
            from .document_temporal import document_time_preview, source_temporal_exclusions
            first_block=next((block for block in source['blocks'] if block['normalized_text'].strip()),None)
            if first_block and first_block['type']=='heading' and first_block['payload'].get('level')==1:
                result['source_title']=first_block['normalized_text'].strip()
            excluded_ranges=()
            if item_options.get('document_time_mode')=='auto':
                excluded_ranges=source_temporal_exclusions(source,chunks=result['chunks'])
            result['title']=title
            result['document_time']=document_time_preview(
                result['text'],{**item_options,'title':title},excluded_ranges=excluded_ranges)
        result.update(parser_fingerprint=item['parser_fingerprint'],chunk_version=item['chunk_version'])
        result['parse_task_id']=task['id']
        return result

    def original(self,project,identifier,owner,item_id):
        with self.service.repository.independent_read_view() as reader:
            reader.get_project(project)
            store=PreparationStore(reader)
            item=self.item(store.get(project,identifier,owner),item_id)
            data=store.file(item_id)
        return dict(data=data,original_name=item['original_name'],mime_type=mimetypes.guess_type(item['original_name'])[0] or 'application/octet-stream')

    def preview(self,project,identifier,owner,item_id):
        original=self.original(project,identifier,owner,item_id)
        suffix=Path(original['original_name']).suffix.lower()
        data=original['data']
        package_files=None
        primary_path=''
        warnings=[]
        if suffix=='.zip':
            reader=SingleDocumentPackageReader()
            profile=reader.validate_upload(data)
            primary_path=profile['entry']
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                package_files,_=reader._members(archive)
                text=archive.read(package_files[primary_path]).decode('utf-8-sig')
        elif suffix in ('.md','.txt','.html','.htm'):text=data.decode('utf-8-sig')
        elif suffix=='.docx':
            # Word 原版式预览直接读取 OOXML，不触发解析模型与切片。
            from ..integrations.docx_preview import docx_html
            rendered=docx_html(data)
            return dict(html=rendered['html'],warnings=(rendered['warnings']+warnings)[:100])
        else:raise ValueError('该格式请打开原件预览；可下载原件核对版式')
        source_suffix=Path(primary_path).suffix.lower() if primary_path else suffix
        parse_source=parse_html if source_suffix in HTML_EXTENSIONS else parse_markdown
        parsed=parse_source(text,uuid4().hex)
        pdfs=PdfAttachments(parsed['rendered_html'])
        rendered=pdfs.html
        images=parsed.get('images',[])
        from ..integrations.document_media import inspect_image,MAX_DOCUMENT_IMAGES,MAX_DOCUMENT_IMAGE_BYTES
        from ..integrations.markdown_package import safe_path
        uris={};cache={};resource_bytes=0
        if len(images)>MAX_DOCUMENT_IMAGES:warnings.append('引用资源超过预览上限，最多展示 '+str(MAX_DOCUMENT_IMAGES)+' 项')
        with zipfile.ZipFile(io.BytesIO(data)) if package_files is not None else nullcontext(None) as archive:
            for index,ref in enumerate(images[:MAX_DOCUMENT_IMAGES]):
                label=ref.get('path') or ref.get('alt') or ref.get('url','')[:200]
                key=None
                try:
                    if ref['kind']=='base64':
                        key='inline:'+hashlib.sha256(ref['data']).hexdigest()
                        payload=ref['data'];mime=ref.get('mime_type')
                    elif ref['kind']=='local' and package_files is not None:
                        key=safe_path(posixpath.normpath(ref['path'].replace('\\','/')))
                        if key in cache:
                            uris[index]=cache[key]
                            continue
                        info=package_files.get(key)
                        if info is None:raise ValueError('资源缺失')
                        if info.file_size>self.batches.limits.max_file_bytes or resource_bytes+info.file_size>MAX_DOCUMENT_IMAGE_BYTES:
                            raise ValueError('资源超过预览容量上限')
                        payload=archive.read(info)
                        mime=mimetypes.guess_type(key)[0]
                    else:raise ValueError('资源缺失、未固化或被安全规则阻止')
                    if key in cache:
                        uris[index]=cache[key]
                        continue
                    resource_bytes+=len(payload)
                    if resource_bytes>MAX_DOCUMENT_IMAGE_BYTES:raise ValueError('资源超过预览容量上限')
                    if not mime or not mime.startswith('video/'):
                        mime=inspect_image(payload,mime if mime and mime.startswith('image/') else None)['mime_type']
                    uri='data:'+mime+';base64,'+base64.b64encode(payload).decode()
                    cache[key]=uri;uris[index]=uri
                except (ValueError,OSError,SyntaxError,zipfile.BadZipFile) as exc:
                    message=str(exc) if str(exc).startswith('资源') else '资源损坏或格式不受支持'
                    warnings.append(message+'：'+label[:200])
                    if key is not None:cache[key]=None
        def replace(match):
            index=int(match.group(1))
            uri=uris.get(index)
            if not uri:return '<span>'+html.escape('资源不可用，请查看具体警告')+'</span>'
            src=html.escape(uri,quote=True)
            if uri.startswith('data:video/'):
                return '<video controls src="'+src+'" preload="metadata" playsinline></video>'
            return '<img src="'+src+'">'
        rendered=re.sub(r'<span class="source-image" data-image-index="(\d+)">.*?</span>',replace,rendered,flags=re.S)
        result=dict(html=rendered,warnings=warnings[:100])
        attachments=pdfs.describe(primary_path,package_files)
        if attachments:
            result['attachments']=attachments
        return result

    def pdf_attachment(self, project, identifier, owner, item_id, attachment_id):
        original = self.original(project, identifier, owner, item_id)
        if Path(original['original_name']).suffix.lower() != '.zip':
            raise KeyError('PDF attachment is unavailable')
        data = original['data']
        key = hashlib.sha256(data).digest()
        with self._attachment_indexes_lock:
            index = self._attachment_indexes.get(key)
            if index is not None:
                self._attachment_indexes.move_to_end(key)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if index is None:
                reader = SingleDocumentPackageReader()
                primary = reader.validate_upload(data)['entry']
                members, _ = reader._members(archive)
                text = archive.read(members[primary]).decode('utf-8-sig')
                parse_source = parse_html if Path(primary).suffix.lower() in HTML_EXTENSIONS else parse_markdown
                pdfs = PdfAttachments(parse_source(text)['rendered_html'], include_html=False)
                # Keep only ZIP entry metadata and links for exact staged bytes.
                with self._attachment_indexes_lock:
                    self._attachment_indexes[key] = (primary, members, pdfs)
                    self._attachment_indexes.move_to_end(key)
                    if len(self._attachment_indexes) > 8:
                        self._attachment_indexes.popitem(last=False)
            else:
                primary, members, pdfs = index
            return pdfs.read(attachment_id, archive, primary, members)

    def pdf_attachment_page(self, project, identifier, owner, item_id, attachment_id, page):
        with self.service.repository.independent_read_view() as reader:
            reader.get_project(project)
            store = PreparationStore(reader)
            item = self.item(store.get(project, identifier, owner), item_id)
            if Path(item['original_name']).suffix.lower() != '.zip':
                raise KeyError('PDF attachment is unavailable')
            store.require_file(item_id, identifier)
        # Staged bytes are immutable. Each cache hit still checks ownership,
        # session expiry and the existence of that particular staged file.
        archive_attachment = ('prepared-zip', identifier, item_id, item['file_sha256'], attachment_id)
        return render_immutable_pdf_page(archive_attachment, page,
            lambda: self.pdf_attachment(project, identifier, owner, item_id, attachment_id)['data'])

    @project_operation(LOG, '发布已准备资料')
    # 提交时同时核对配置、条目和解析结果版本，以免发布用户尚未检查的新结果。
    def publish(self,project,identifier,owner,ids,versions,result_versions,settings,key,settings_version=None,independent_item_ids=None):
        independent_item_ids=independent_item_ids or []
        with self.store.guard(project):
            existing=self._get(project,identifier,owner)
            if settings_version!=existing.get('settings_version',0) and not (settings_version is None and existing.get('settings_version',0)==0):
                raise PreparationConflict('入库设置版本冲突，请刷新后确认')
            settings={**existing.get('publication_settings',{}),**settings}
            prior=existing['operations'].get('publish:'+key)
            digest=hashlib.sha256(encoded([identifier,[ids,versions,result_versions,settings,independent_item_ids]]).encode()).hexdigest()
            if prior:
                if prior['digest']!=digest:raise PreparationConflict('幂等键与已有操作冲突')
                return {**prior['response'],'session':self.public(existing)}
        # Parsing/rechunking happens before the publication transaction.
        results={i:self.result(project,identifier,owner,i) for i in ids}
        with self.store.guard(project):
            session=self._get(project,identifier,owner)
            if session.get('publication_settings')!=existing.get('publication_settings'):
                raise PreparationConflict('入库设置已变化，请刷新后确认')
            if session.get('settings_version',0)!=existing.get('settings_version',0):
                raise PreparationConflict('入库设置版本冲突，请刷新后确认')
            token,digest,prior=self._operation(session,'publish',key,[ids,versions,result_versions,settings,independent_item_ids])
            if prior:return {**prior['response'],'session':self.public(session)}
            selected=[self.item(session,i) for i in ids]
            parser_runtime=cache(_parser_runtime)
            for item in selected:
                self._version(item,versions.get(item['id']))
                task=self.store.task_status(item['task_id']) if item.get('task_id') else None
                parsed=results[item['id']]
                # 发布阶段重新核对先前读出的任务、来源与解析结果，因为用户确认期间后台可能完成一次替换，或其他操作已取消该项。
                if (not task or task['id']!=parsed['parse_task_id'] or not task.get('result')
                        or task['result']['source_version_id']!=parsed['source_version_id']
                        or not self.public_item(item,parser_runtime,task=task)['result_ready']):
                    raise PreparationConflict('所选文件已取消、正在更新或结果已变化：'+item['id'])
                if result_versions.get(item['id'])!=item['chunk_version']:raise PreparationConflict('切片版本冲突：'+item['id'])
                if results[item['id']]['chunk_version']!=item['chunk_version']:raise PreparationConflict('结果生成期间配置已变化，请刷新')
                snapshot=hashlib.sha256(encoded([item['metadata_version'],item['chunk_version'],settings]).encode()).hexdigest()
                if item.get('batch_id') and item.get('published_snapshot')!=snapshot:
                    raise PreparationConflict('该文件已入库；请从资料详情明确修订，或作为新的独立文件上传')
            pending=[i for i in selected if not i.get('batch_id')]
            seen=set()
            duplicates=[]
            for item in pending:
                existing_docs=self.store.existing_documents(project,item['file_sha256'])
                # 相同字节可能是同一资料的重复上传，也可能用户确有单独入库需要。要求显式选择独立资料，避免重复计数或静默覆盖旧资料。
                if (existing_docs or item['file_sha256'] in seen) and item['id'] not in independent_item_ids:
                    duplicates.append({'item_id':item['id'],'code':'explicit_independent_required','existing_documents':existing_docs})
                seen.add(item['file_sha256'])
            if duplicates:raise PreparationConflict('存在相同内容的已提交资料或本次重复文件，请复用已有资料，或明确选择作为独立资料入库',duplicates)
            if pending:
                batch=self.batches.create(project,IngestBatchSettings.model_validate(settings),owner)
                for item in pending:
                    config={k:v for k,v in item['options'].items() if k!='parse_config'}
                    publication_fields={'extraction_mode','ontology_id','extract_attributes','attribute_max_per_entity',
                        'attribute_max_total','relation_constraint_mode','resolve_entities','auto_merge','review_threshold','merge_threshold'}
                    config.update({k:v for k,v in settings.items() if k in publication_fields})
                    # Staged item defaults override batch settings in the worker. Copy the
                    # confirmed discovery plan into the item, including a reset to the default window.
                    if 'extraction_context' in settings:
                        config.update(extraction_context=settings['extraction_context'],
                                      extraction_window_tokens=settings.get('extraction_window_tokens'))
                    elif config.get('extraction_mode')!='discovery':
                        config.update(extraction_context='chunks',extraction_window_tokens=None)
                    UploadOptions.model_validate(config)
                    row=self.batches.store.add_item(project,batch['id'],item['original_name'],self.store.file(item['id']),item['file_sha256'],
                        'preparation:'+item['id'],self.batches.limits.max_batch_items,self.batches.limits.max_batch_bytes,options=config)
                    parsed=results[item['id']]
                    # 预览来源属于准备任务。把它克隆到真正的资料 ID 后，需同时重映射切片和附件引用，后续证据才能指向已入库的固定版本。
                    source_id,mapping=self.sources.store.clone_version(project,parsed['source_version_id'],row['document_id'],original_name=item['original_name'])
                    def remap(value):
                        if isinstance(value,str):return mapping.get(value,value)
                        if isinstance(value,list):return [remap(part) for part in value]
                        if isinstance(value,dict):return {k:remap(v) for k,v in value.items()}
                        return value
                    result=remap(parsed)
                    result['source_version_id']=source_id
                    self.batches.store.set_prepared_result(project,batch['id'],row['id'],source_id,encoded(result))
                    item.update(batch_id=batch['id'],status='published',published_snapshot=hashlib.sha256(encoded([item['metadata_version'],item['chunk_version'],settings]).encode()).hexdigest())
                self.batches.control(project,batch['id'],'start')
            batch_ids=list(dict.fromkeys(i['batch_id'] for i in selected))
            response=dict(batch_id=batch_ids[0],batch_ids=batch_ids,items=[self.public_item(i) for i in selected])
            session['operations'][token]={'digest':digest,'response':response}
            self.store.save(session)
            return {**response,'session':self.public(session)}
