"""Fixed-version source application service; all reads require project ownership."""
# 所有原件、阅读版本和附件读取先绑定项目及资料版本，使来源引用长期指向同一份内容。
import mimetypes
import os
import html
import hashlib
import io
import logging
import re
import time
import zipfile
from uuid import uuid4
from collections import defaultdict,deque
from urllib.parse import quote
from ..core.logging import project_operation
from ..integrations.markdown_parser import parse_html, parse_markdown
from ..integrations.document_attachments import PdfAttachments
from ..integrations.document_package import SingleDocumentPackageReader
from ..integrations.markdown_package import MarkdownPackageReader, safe_path
from ..integrations.source_object_store import source_object_store_from_environment
from ..integrations.image_ocr import OCRError as SourceOCRError
from ..repository.source_store import SourceStore
from .image_ocr import ImageOCRService
from .video_asr import VideoASRService


LOG = logging.getLogger(__name__)


class SourceDocumentUnavailable(RuntimeError):
    """Frozen source bytes are missing and cannot be reconstructed exactly."""


def _pdf_package_entry(version):
    package = version.get('parser_metadata', {}).get('provenance', {}).get('package') or {}
    if entry := package.get('entry_path'):
        return entry if entry.lower().endswith(('.md', '.html', '.htm')) else None
    if version.get('format') == 'markdown' and version.get('mime_type') in {'application/zip', 'application/x-zip-compressed'}:
        return version.get('original_name')
    return None


class SourceDocumentService:
    @classmethod
    def for_service(cls, service):
        return cls(service.repository, source_object_store_from_environment(),
                   model_profiles=getattr(service, 'model_profiles', None))

    def __init__(self, repo, object_store, ocr_adapter=None, remote_image_importer=None, asr_adapter=None,
                 *, model_profiles=None):
        self.store=SourceStore(repo)
        self.object_store=object_store
        self.model_profiles=model_profiles
        self.image_ocr=ImageOCRService(self.store,object_store,ocr_adapter,model_profiles=model_profiles)
        self.video_asr=VideoASRService(self.store,object_store,asr_adapter,model_profiles=model_profiles)
        self.remote_image_importer=remote_image_importer

    def media_profile_ids(self, project_id, *, reader=None):
        if self.model_profiles is None:
            return {}
        return self.model_profiles.selected_ids(project_id, ('ocr', 'asr'), reader=reader)

    @project_operation(LOG, '持久化来源文档')
    def persist(self,project_id,document_id,data,original_name,text=None,assets=None,metadata=None,provenance=None):
        prepared=self.prepare(data,original_name,text,assets,metadata,provenance)
        return self.publish(project_id,document_id,prepared)

    def prepare(self,data,original_name,text=None,assets=None,metadata=None,provenance=None,reading_text=None):
        """Parse and fetch before opening any publication transaction."""
        version_id=str(uuid4())
        standalone_video=(provenance or {}).get('media_type')=='video'
        standalone_image=(provenance or {}).get('media_type')=='image'
        text=('' if standalone_video or standalone_image else data.decode('utf-8-sig')) if text is None else text
        reading_text='<video src="source-video"></video>' if standalone_video else '![](source-image)' if standalone_image else text if reading_text is None else reading_text
        parse_reading=parse_html if (metadata or {}).get('document_parser')=='builtin-html' else parse_markdown
        parsed=parse_reading(reading_text,version_id)
        # Attribute only unambiguous native text; repeated PDF headers must not
        # borrow the page of another occurrence merely because text is equal.
        native=defaultdict(list)
        for item in (provenance or {}).get('items',[]):
            key=' '.join(str(item.get('text','')).split())
            if key and item.get('provenance'):native[key].append(item['provenance'])
        for block in parsed['blocks']:
            candidates=native.get(' '.join(block['normalized_text'].split()),[])
            if len(candidates)==1:
                block['payload']['source_locations']=candidates[0]
                pages={location.get('page_no') for location in candidates[0] if location.get('page_no')}
                if len(pages)==1:block['payload']['page_no']=next(iter(pages))
        parsed['text']=text
        parsed['document_version_id']=version_id
        parsed['metadata']={**(metadata or {}),'provenance':provenance or {}}
        parsed['metadata']['warnings']=list(parsed['metadata'].get('warnings',[]))
        supplied=list(assets or [])
        if standalone_video or standalone_image:
            # An internal reference keeps filename URL delimiters out of media matching.
            reference='source-video' if standalone_video else 'source-image'
            supplied=[dict(asset,path=reference,url=reference,resolved_path=reference) for asset in supplied]
        refs=[];used=set()
        by_path=defaultdict(deque);first_by_path={}
        for index,asset in enumerate(supplied):
            for key in {asset.get('original_path'),asset.get('path'),asset.get('url')} - {None}:
                by_path[key].append(index);first_by_path.setdefault(key,index)
        # Merge payload bytes into parsed occurrences so line mapping and duplicate
        # image references retain article order, including two images on one line.
        for ref in parsed['images']:
            key=ref.get('path',ref['url']);queue=by_path[key]
            while queue and queue[0] in used:queue.popleft()
            index=queue.popleft() if queue else first_by_path.get(key)
            if index is not None:
                asset=supplied[index];used.add(index);refs.append({**ref,**asset,'alt':ref.get('alt') or asset.get('alt',''),'source_start_line':ref['source_start_line'],'source_end_line':ref['source_end_line']})
            else:refs.append(ref)
        refs.extend(a for i,a in enumerate(supplied) if i not in used)
        prepared=[]
        remote_cache={};total_image_bytes=0;remote_deadline=time.monotonic()+15
        for ordinal,ref in enumerate(refs):
            asset=dict(ref,id=str(uuid4()))
            is_video=asset.get('provenance',{}).get('media_type')=='video'
            asset['provenance']={**asset.get('provenance',{}),'source_image_ordinal':ordinal}
            if ordinal>=200:
                asset.pop('data',None)
                if asset['kind']!='unsafe':asset['status']='missing'
                parsed['metadata']['warnings'].append('图片数量超过文档上限：'+asset.get('original_path',asset.get('url',''))[:300])
                prepared.append(asset)
                continue
            if asset['kind']=='external':
                url=asset.get('url',asset.get('original_path',''))
                asset['provenance']={**asset.get('provenance',{}),'original_url':url}
                if is_video:
                    parsed['metadata']['warnings'].append('外部视频未固化，请在知识包中提供本地视频附件：'+url[:300])
                    prepared.append(asset)
                    continue
                enabled=os.getenv('KG_SOURCE_REMOTE_IMAGES_ENABLED','true').lower() in {'1','true','yes'}
                if enabled or self.remote_image_importer is not None:
                    from ..integrations.remote_images import RemoteImageImporter, RemoteImageError
                    if url not in remote_cache:
                        try:
                            remaining=remote_deadline-time.monotonic()
                            if len(remote_cache)>=20 or remaining<=0:raise RemoteImageError('Document remote image import limit exceeded')
                            remote_cache[url]=(self.remote_image_importer or RemoteImageImporter(timeout=min(5,remaining))).fetch(url)
                        except RemoteImageError:remote_cache[url]=None
                    imported=remote_cache[url]
                    if imported:
                        asset.update(imported,kind='local',status='available',original_path=url,
                            provenance={**asset['provenance'],**imported.get('provenance',{})})
                    else:
                        asset['status']='missing'
                        parsed['metadata']['warnings'].append('远程图片导入失败：'+url[:300])
                else:parsed['metadata']['warnings'].append('远程图片导入已关闭：'+url[:300])
            if 'data' in asset:
                mime=asset.get('mime_type') or mimetypes.guess_type(asset.get('original_path',asset.get('path','')))[0] or 'application/octet-stream'
                from ..integrations.document_media import inspect_image
                from ..integrations.video_asr import inspect_video, ASRError
                try:
                    details=inspect_video(asset['data'],mime) if is_video else inspect_image(asset['data'],None if mime=='application/octet-stream' else mime)
                    if is_video:
                        asset['provenance'].update(media_type='video',duration_ms=details['duration_ms'],has_audio=details['has_audio'])
                    total_image_bytes+=len(asset['data'])
                    if total_image_bytes>100*1024*1024:raise ValueError('Document image limit exceeded')
                    asset.update(details)
                except ImportError as exc:
                    from ..integrations.document_parser import DocumentParseError
                    raise DocumentParseError('model_unavailable','未安装文档图片解析能力，请安装文档解析依赖',503) from exc
                except (ValueError,OSError,ASRError):
                    asset.pop('data',None);asset['status']='missing'
                    parsed['metadata']['warnings'].append('图片不可用或超过限制：'+asset.get('original_path',asset.get('url',''))[:300])
            elif asset['kind']=='local': asset['status']='missing'
            prepared.append(asset)
        parsed['metadata']['warnings']=parsed['metadata']['warnings'][:100]
        markdown_name=original_name.lower().endswith(('.md','.markdown'))
        mime='application/zip' if markdown_name and data.startswith(b'PK\x03\x04') else mimetypes.guess_type(original_name)[0] or 'application/octet-stream'
        return dict(data=data,original_name=original_name,mime_type=mime,parsed=parsed,assets=prepared)

    def prepare_package(self,data,original_name,entry,root_prefix=''):
        """A new ZIP is one frozen source, with a separately addressable primary."""
        primary_path=entry.get('primary_archive_path',root_prefix+entry['path']) if 'primary_data' in entry else root_prefix+'manifest.json'
        if 'primary_data' in entry:
            primary=entry['primary_data']
            primary_name=entry['primary_filename']
        else:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                from ..integrations.markdown_package import safe_path
                info=next(info for info in archive.infolist() if safe_path(info.filename)==primary_path)
                primary=archive.read(info)
                primary_path=info.filename
            primary_name='manifest.json'
        container=dict(entry_path=primary_path,filename=primary_name,
                       mime_type=mimetypes.guess_type(primary_name)[0] or 'application/octet-stream',
                       sha256=hashlib.sha256(primary).hexdigest())
        provenance={**entry.get('provenance',{}),'package':container}
        metadata={**entry.get('parser_metadata',{}),'package_single_document':True,
                  'warnings':list(entry.get('warnings',[]))}
        if provenance.get('media_type')=='image_pages':metadata['source_format']='image_pages'
        reading=entry.get('parsed',{}).get('text')
        if reading is None and provenance.get('media_type')=='image_pages':
            reading='\n\n'.join('![]('+quote(asset.get('path',asset.get('original_path','')),safe='/')+')' for asset in entry['assets'])
        return self.prepare(data,original_name,text=entry['text'],assets=entry['assets'],metadata=metadata,
                            provenance=provenance,reading_text=reading)

    @project_operation(LOG, '发布来源文档')
    def publish(self, project_id, document_id, prepared, *, original_object=None, bind_source=None):
        """Publish the frozen source and any task binding in one transaction."""
        # GC and byte publication share this lock; network/image decoding never do.
        with self.store.publication_guard():
            assets = []
            for ref in prepared['assets']:
                asset = dict(ref)
                if 'data' in asset:
                    asset['object'] = self.object_store.put(asset.pop('data'), asset['mime_type'])
                assets.append(asset)
            # A leased batch can supply the registered object whose bytes it has verified.
            obj = original_object
            if obj is None:
                obj = self.object_store.put(prepared['data'], prepared['mime_type'])
            source = self.store.create_version(project_id, document_id, obj, prepared['original_name'], prepared['parsed'], assets)
            if bind_source is not None:
                bind_source(source['id'])
            return source

    def persist_package(self,project_id,data,original_name,document_id_factory=None):
        package=MarkdownPackageReader().read(data,original_name)
        # Each fixed Markdown has its own download name. Object bytes retain the full ZIP.
        return [self.persist(project_id,document_id_factory(entry) if document_id_factory else str(uuid4()),data,entry['path'],text=entry['text'],assets=entry['assets']) for entry in package['documents']]

    def get(self,project_id,version_id,*,chunk_version_id=None):
        with self.store.repo.independent_read_view() as reader:
            return SourceStore(reader).get_version(project_id,version_id,chunk_version_id=chunk_version_id)

    def rendered(self,project_id,version_id):
        version=self.store.get_version(project_id,version_id,include_chunks=False)
        assets=sorted(version['assets'],key=lambda a:(a.get('provenance',{}).get('source_image_ordinal',1_000_000),a.get('source_start_line') or 0,a['id']))
        # Keep same source order for multiple images on a line via stored parsed image URL.
        ordered=[]
        for block in version['blocks']:
            for ref in block['payload'].get('images',[]):
                match=next((a for a in assets if a not in ordered and {a['original_path'],a.get('resolved_path')} & {ref.get('path'),ref.get('url')}),None)
                if match: ordered.append(match)
        def replace(match):
            index=int(match.group(1))
            if index>=len(ordered): return match.group(0)
            asset=ordered[index]
            if asset.get('source_object_id'):
                url=f'/api/projects/{quote(project_id,safe="")}/source-documents/{quote(version_id,safe="")}/assets/{quote(asset["id"],safe="")}'
                if asset.get('provenance',{}).get('media_type')=='video':
                    return '<video controls preload="metadata" data-asset-id="'+html.escape(asset['id'],quote=True)+'" src="'+html.escape(url,quote=True)+'"></video>'
                width,height=asset.get('width'),asset.get('height')
                dimensions=f' width="{width}" height="{height}"' if all(type(value) is int and 0<value<=1_000_000 for value in (width,height)) else ''
                return '<img data-asset-id="'+html.escape(asset['id'],quote=True)+'" src="'+html.escape(url,quote=True)+'" alt="'+html.escape(asset['alt_text'],quote=True)+'"'+dimensions+'>'
            label='视频' if asset.get('provenance',{}).get('media_type')=='video' else '图片'
            return '<span data-asset-id="'+html.escape(asset['id'],quote=True)+'">'+('外部'+label+'，未固化' if asset['kind']=='external' else label+'缺失')+'</span>'
        rendered=re.sub(r'<span class="source-image" data-image-index="(\d+)">.*?</span>',replace,version['rendered_html'],flags=re.S)
        rendered=PdfAttachments(rendered,preserve_href=True).html
        if _pdf_package_entry(version):
            rendered='<span hidden data-package-pdf-list></span>'+rendered
        return dict(document_version_id=version_id,html=rendered,blocks=version['blocks'],assets=version['assets'])
    def source(self,project_id,version_id):
        return self._read_original(self.store.get_version_header(project_id,version_id))

    def _read_original(self, version):
        version_id=version['id']
        try:
            original=self.object_store.read(version['storage_key'])
        except FileNotFoundError as exc:
            # The database retains frozen Markdown text. Serve it only when its
            # bytes reproduce the original object's checksum, including a BOM.
            original=None
            if version['format']=='markdown':
                for encoding in ('utf-8','utf-8-sig'):
                    candidate=version['source_text'].encode(encoding)
                    if hashlib.sha256(candidate).hexdigest()==version['sha256']:
                        original=candidate
                        break
            if original is None:
                LOG.warning('Frozen source object is missing and cannot be reconstructed: version=%s sha256=%s',version_id,version['sha256'])
                raise SourceDocumentUnavailable('来源原始文件缺失，请恢复来源存储后重试') from exc
            LOG.warning('Serving checksum-verified frozen Markdown because source object is missing: version=%s sha256=%s',version_id,version['sha256'])
        container=version.get('parser_metadata',{}).get('provenance',{}).get('package')
        if container:
            try:
                with zipfile.ZipFile(io.BytesIO(original)) as archive:
                    primary=archive.read(container['entry_path'])
                if hashlib.sha256(primary).hexdigest()!=container['sha256']:
                    raise ValueError('Package primary checksum mismatch')
            except (KeyError,ValueError,RuntimeError,zipfile.BadZipFile) as exc:
                raise SourceDocumentUnavailable('资料包主文件缺失或校验失败，请恢复来源存储') from exc
            return dict(text=version['source_text'],original_name=container['filename'],
                        mime_type=container['mime_type'],data=primary,
                        package_data=original,package_mime_type='application/zip')
        if version['format']=='markdown' and original.startswith(b'PK\x03\x04'):
            # Raw reading and source download represent the selected Markdown, not binary ZIP.
            return dict(text=version['source_text'],original_name=version['original_name'],mime_type='text/markdown; charset=utf-8',data=version['source_text'].encode('utf-8'),package_data=original,package_mime_type='application/zip')
        return dict(text=version['source_text'],original_name=version['original_name'],mime_type=version['mime_type'],data=original)
    def pdf_attachments(self, project_id, version_id, attachment_id=None):
        with self.store.repo.independent_read_view() as reader:
            version = SourceStore(reader).get_version_header(project_id, version_id)
        pdfs = PdfAttachments(version['rendered_html'])
        if primary := _pdf_package_entry(version):
            try:
                source = self._read_original(version)
                data = source.get('package_data')
                if data is not None:
                    with zipfile.ZipFile(io.BytesIO(data)) as archive:
                        members, prefix = SingleDocumentPackageReader()._members(archive)
                        primary = safe_path(primary).removeprefix(prefix)
                        if attachment_id is None:
                            return dict(attachments=pdfs.describe(primary, members))
                        return pdfs.read(attachment_id, archive, primary, members)
            except (ValueError, zipfile.BadZipFile, RuntimeError) as exc:
                if attachment_id is None:
                    return dict(attachments=pdfs.describe(unavailable=True), package_unavailable=True)
                raise SourceDocumentUnavailable('资料包附件无法读取，请检查来源存储') from exc
        if attachment_id is not None:
            raise KeyError('PDF attachment is unavailable')
        return dict(attachments=pdfs.describe())

    def asset(self,project_id,version_id,asset_id):
        asset=self.store.get_asset(project_id,version_id,asset_id)
        if not asset.get('storage_key'): raise KeyError('Image is not stored locally')
        return dict(asset,data=self.object_store.read(asset['storage_key']))
    def ocr(self,project_id,version_id,asset_id):
        runs=self.store.ocr_runs(project_id,version_id,asset_id)
        run=runs[-1] if runs else None
        return dict(runs=runs,run=run,blocks=run['blocks'] if run else [])
    def asr(self,project_id,version_id,asset_id):
        runs=self.store.asr_runs(project_id,version_id,asset_id)
        run=runs[-1] if runs else None
        return dict(runs=runs,run=run or {'status':'pending'},segments=run['segments'] if run else [])
    def locate(self,project_id,version_id,chunk_version_id=None,assertion_id=None): return self.store.locate(project_id,version_id,chunk_version_id,assertion_id)

    def collect_unreferenced_objects(self):
        return self.store.collect_unreferenced_objects(self.object_store)
