"""Hold project media adapter choices across one source operation."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import io

from ..integrations.image_ocr import OCRError, image_ocr_adapter
from ..integrations.video_asr import ASRError, ExternalASRAdapter, FunASRAdapter
from .llm_models import LLMKeyError


_media_scope = ContextVar('source_media_scope', default=None)


@contextmanager
def media_scope(project_id, profile_ids):
    current = _media_scope.get()
    if current is not None and current[0] == project_id:
        yield
        return
    with ExitStack() as stack:
        token = _media_scope.set((project_id, profile_ids, stack, {}))
        try:
            yield
        finally:
            _media_scope.reset(token)


@contextmanager
def _use_profile(project_id, kind, models, factory, profile_id=None):
    with ExitStack() as stack:
        try:
            profile = models.resolve_id(profile_id) if profile_id else models.resolve(project_id, kind)
            stack.enter_context(models.using(profile))
        except (KeyError, LLMKeyError):
            error = OCRError if kind == 'ocr' else ASRError
            raise error(kind + '_engine_unavailable', '项目模型配置不可用，请检查模型和密钥') from None
        yield factory(project_id, profile)


@contextmanager
def use_media_adapter(project_id, kind, models, factory):
    if models is None:
        yield factory(project_id)
        return
    scope = _media_scope.get()
    if scope is not None and scope[0] == project_id:
        _, profile_ids, stack, adapters = scope
        if kind not in adapters:
            adapters[kind] = stack.enter_context(_use_profile(project_id, kind, models, factory, profile_ids[kind]))
        yield adapters[kind]
        return
    with _use_profile(project_id, kind, models, factory) as adapter:
        yield adapter


def test_media_profile(profile):
    try:
        if profile.kind == 'asr':
            adapter = FunASRAdapter() if profile.backend == 'local' else ExternalASRAdapter(profile)
            if not adapter.available():
                return {'ok': False, 'detail': 'ASR 未就绪，请检查模型配置和 FFmpeg / ffprobe'}
            if profile.backend == 'api' and not adapter.probe():
                return {'ok': True, 'detail': 'ASR API 已响应，静音样本无转写片段'}
            return {'ok': True, 'detail': 'ASR 已就绪'}

        adapter = image_ocr_adapter(profile)
        if profile.backend == 'local':
            available = adapter.available()
            return {'ok': available, 'detail': '本地 OCR 已就绪' if available else '本地 OCR 模型或运行时未就绪'}
        from PIL import Image, ImageDraw

        with Image.new('RGB', (240, 48), 'white') as canvas, io.BytesIO() as encoded:
            ImageDraw.Draw(canvas).text((12, 14), 'OCR CONNECTION TEST 12345', fill='black')
            with canvas.resize((720, 144), resample=Image.Resampling.NEAREST) as scaled:
                scaled.save(encoded, format='PNG')
            output = adapter.recognize(encoded.getvalue())
        if not output['blocks']:
            return {'ok': False, 'detail': 'OCR API 未识别出测试文字'}
        return {'ok': True, 'detail': 'OCR API 已识别测试文字'}
    except (ASRError, OCRError) as error:
        return {'ok': False, 'detail': str(error)}
    except (ImportError, OSError, ValueError):
        return {'ok': False, 'detail': '模型检测失败，请检查模型配置和运行时'}
