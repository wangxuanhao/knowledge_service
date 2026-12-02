"""External OCR sends validated images and keeps their evidence on the normal upload path."""
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from io import BytesIO
from threading import Barrier
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from knowledge_service.core.net import external_client
from knowledge_service.integrations import image_ocr
from knowledge_service.services.image_ocr import ImageOCRService
from knowledge_service.services.ingest_batches import _ocr_available


@pytest.fixture
def remote_ocr(monkeypatch):
    monkeypatch.setenv('KG_IMAGE_OCR_BACKEND', 'remote')
    monkeypatch.setenv('KG_IMAGE_OCR_URL', 'https://ocr.example.test/v1/recognize/')
    for key in ('KG_IMAGE_OCR_API_KEY', 'KG_IMAGE_OCR_MODEL', 'KG_IMAGE_OCR_TIMEOUT_SECONDS', 'KG_IMAGE_OCR_PROTOCOL'):
        monkeypatch.delenv(key, raising=False)
    return lambda: ImageOCRService(None, None).adapter


def _connect(monkeypatch, handler):
    def client(timeout, **kwargs):
        return external_client(timeout, proxy=None, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(image_ocr, 'external_client', client, raising=False)


def _image(exif=None, color='white'):
    output = BytesIO()
    with Image.new('RGB', (4, 6), color) as image:
        image.save(output, format='JPEG', **({'exif': exif} if exif else {}))
    return output.getvalue()


def _block(**overrides):
    return dict(text=' usable   OCR evidence ', confidence=.91, x=.1, y=.2,
                width=.3, height=.4) | overrides


def test_remote_ocr_uses_the_configured_upload_protocol(remote_ocr, monkeypatch):
    monkeypatch.setenv('KG_IMAGE_OCR_API_KEY', 'test-key')
    monkeypatch.setenv('KG_IMAGE_OCR_MODEL', 'document-model')
    monkeypatch.setenv('KG_IMAGE_OCR_TIMEOUT_SECONDS', '30')

    def handle(request):
        assert request.method == 'POST'
        assert str(request.url) == 'https://ocr.example.test/v1/recognize/'
        assert request.headers['authorization'] == 'Bearer test-key'
        assert request.extensions['timeout']['read'] == 30
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
        )
        parts = {part.get_param('name', header='content-disposition'): part
                 for part in message.iter_parts()}
        assert parts['model'].get_payload(decode=True) == b'document-model'
        assert parts['file'].get_content_type() == 'image/png'
        with Image.open(BytesIO(parts['file'].get_payload(decode=True))) as image:
            assert image.size == (6, 4)
            assert not image.getexif()
        return httpx.Response(200, json={
            'width': 99, 'height': 999,
            'blocks': [_block(), _block(text='discarded OCR', confidence=.4, y=.1)],
        })

    _connect(monkeypatch, handle)
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = 'private metadata'

    adapter = remote_ocr()
    assert adapter.engine == 'remote'
    result = adapter.recognize(_image(exif))

    assert (result['width'], result['height']) == (6, 4)
    assert result['configuration_fingerprint'] == adapter.configuration_fingerprint
    assert result['preprocess_fingerprint'] == adapter.preprocess_fingerprint
    accepted, average = ImageOCRService(None, None, adapter=adapter).quality_check(result)
    assert average == .91
    assert accepted == [dict(_block(), normalized_text='usable OCR evidence', page_or_frame=1)]


def test_remote_ocr_is_available_from_ingest_without_a_probe(remote_ocr, monkeypatch, tmp_path):
    monkeypatch.setenv('KG_IMAGE_OCR_MODEL_ROOT', str(tmp_path / 'no-models'))
    _connect(monkeypatch, lambda request: pytest.fail('capability reads are offline'))
    assert _ocr_available()
    monkeypatch.setenv('KG_IMAGE_OCR_URL', 'https://username:secret@ocr.example.test/recognize')
    assert not _ocr_available()
    with pytest.raises(image_ocr.OCRError) as error:
        remote_ocr().recognize(_image())
    assert error.value.code == 'ocr_engine_unavailable'
    assert 'secret' not in str(error.value)


def test_remote_ocr_fingerprint_changes_with_target(remote_ocr, monkeypatch):
    adapter = remote_ocr()
    assert adapter.engine == 'remote'
    initial = adapter.configuration_fingerprint
    monkeypatch.setenv('KG_IMAGE_OCR_URL', 'https://ocr.example.test/v2/recognize')
    other_endpoint = remote_ocr().configuration_fingerprint
    assert initial != other_endpoint
    monkeypatch.setenv('KG_IMAGE_OCR_MODEL', 'new-model')
    assert other_endpoint != remote_ocr().configuration_fingerprint


@pytest.mark.parametrize('response', [
    httpx.Response(401, text='provider secret response'),
    httpx.Response(200, text='provider secret response'),
    httpx.Response(200, json={'blocks': {}}),
    httpx.Response(200, json={'blocks': [_block(text='provider secret response', confidence=2)]}),
    httpx.Response(200, json={'blocks': [_block(text='provider secret response', width=.95)]}),
])
def test_remote_ocr_failures_keep_provider_contents_private(remote_ocr, monkeypatch, response):
    _connect(monkeypatch, lambda request: response)
    assert remote_ocr().engine == 'remote'
    with pytest.raises(image_ocr.OCRError) as error:
        remote_ocr().recognize(_image())
    assert error.value.code == 'ocr_failed'
    assert 'provider secret response' not in str(error.value)
    assert error.value.__cause__ is None


def test_remote_ocr_rejects_invalid_image_before_request(remote_ocr, monkeypatch):
    _connect(monkeypatch, lambda request: pytest.fail('invalid images never leave the service'))
    assert remote_ocr().engine == 'remote'
    with pytest.raises(image_ocr.OCRError) as error:
        remote_ocr().recognize(b'invalid image')
    assert error.value.code == 'ocr_failed'


def test_default_ocr_adapter_is_local(monkeypatch):
    monkeypatch.delenv('KG_IMAGE_OCR_BACKEND', raising=False)
    assert isinstance(ImageOCRService(None, None).adapter, image_ocr.RapidOCRAdapter)



class _AssetStore:
    def __init__(self):
        self.runs = {}
        self.updates = []

    def get_asset(self, project, version, asset):
        return dict(status='available', kind='local', storage_key='source.png', sha256='asset-hash')

    def ocr_runs(self, project, version, asset):
        return list(self.runs.values())

    def reusable_ocr(self, project, sha256, fingerprint):
        return next((run for run in reversed(self.runs.values())
                     if run['status'] == 'completed' and run['configuration_fingerprint'] == fingerprint), None)

    def save_ocr(self, run, blocks):
        receipt = dict(run, blocks=blocks)
        self.runs[run['id']] = receipt
        return receipt

    def update_asset_ocr(self, *args):
        self.updates.append(args)


def test_external_ocr_can_process_different_images_in_parallel(remote_ocr, monkeypatch):
    monkeypatch.setenv('KNOWLEDGE_OCR_CONCURRENCY', '2')
    both_requested = Barrier(2)

    def handle(request):
        both_requested.wait(timeout=3)
        return httpx.Response(200, json={'blocks': [_block()]})

    _connect(monkeypatch, handle)
    store = _AssetStore()
    image_bytes = {'asset-1': _image(), 'asset-2': _image(color='black')}
    store.get_asset = lambda project, version, asset: dict(
        status='available', kind='local', storage_key=asset, sha256=asset)
    store.ocr_runs = lambda project, version, asset: [
        run for run in store.runs.values() if run['asset_id'] == asset]
    store.reusable_ocr = lambda project, sha256, fingerprint: next(
        (run for run in store.runs.values() if run['asset_sha256'] == sha256
         and run['configuration_fingerprint'] == fingerprint), None)
    service = ImageOCRService(store, SimpleNamespace(read=image_bytes.__getitem__))

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(service.process_asset, 'project', 'version-1', 'asset-1')
        second = workers.submit(service.process_asset, 'project', 'version-2', 'asset-2')
        assert [future.result(timeout=10)['engine'] for future in (first, second)] == ['remote', 'remote']


def test_concurrent_receipts_for_the_same_image_reuse_the_remote_result(remote_ocr, monkeypatch):
    monkeypatch.setenv('KNOWLEDGE_OCR_CONCURRENCY', '2')
    both_workers = Barrier(2)
    store = _AssetStore()
    image_bytes = _image()
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={'blocks': [_block()]})

    _connect(monkeypatch, handle)
    service = ImageOCRService(store, SimpleNamespace(read=lambda key: image_bytes))
    def process(version, asset):
        both_workers.wait(timeout=3)
        return service.process_asset('project', version, asset)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(process, 'version-1', 'asset-1')
        second = workers.submit(process, 'version-2', 'asset-2')
        results = [future.result(timeout=10) for future in (first, second)]

    assert len(calls) == 1
    assert [run['document_version_id'] for run in results] == ['version-1', 'version-2']
    assert results[0]['blocks'][0]['id'] != results[1]['blocks'][0]['id']


@pytest.fixture
def local_recognition(monkeypatch):
    monkeypatch.setenv('KG_IMAGE_OCR_DEVICE', 'cpu')
    monkeypatch.setenv('KG_IMAGE_OCR_LANGUAGES', 'ch,en')
    monkeypatch.delenv('KG_IMAGE_OCR_CONFIG', raising=False)
    monkeypatch.setattr(image_ocr, 'version', lambda name: '3.9.3' if name == 'rapidocr' else '1.20.2')
    block = _block(text='local evidence', normalized_text='local evidence', confidence=.97, x=.15)
    calls = []

    def infer(adapter, image, region, deadline):
        calls.append((image.size, region))
        return [dict(block, page_or_frame=1)], list(image.size)

    monkeypatch.setattr(image_ocr.RapidOCRAdapter, '_infer_crop', infer)
    return block, calls


def _process_remote_asset():
    store = _AssetStore()
    objects = SimpleNamespace(read=lambda _: _image())
    return store, ImageOCRService(store, objects)


@pytest.mark.parametrize('failure', ['http', 'timeout', 'malformed', 'confidence', 'configuration'])
def test_ocr_preparation_uses_local_evidence_after_external_failure(
    remote_ocr, local_recognition, monkeypatch, failure,
):
    if failure == 'configuration':
        monkeypatch.setenv('KG_IMAGE_OCR_URL', 'invalid-url')

    def handle(request):
        if failure == 'http':
            return httpx.Response(503, text='remote response privacy')
        if failure == 'timeout':
            raise httpx.ReadTimeout('remote response privacy', request=request)
        if failure == 'malformed':
            return httpx.Response(200, json={'blocks': [_block(width=4)]})
        if failure == 'confidence':
            return httpx.Response(200, json={'blocks': [_block(confidence=.3)]})
        pytest.fail('invalid remote configuration cannot start a provider request')

    _connect(monkeypatch, handle)
    block, local_calls = local_recognition
    store, service = _process_remote_asset()
    result = service.process_asset('project', 'version', 'asset')

    assert len(local_calls) == 1
    assert result['status'] == 'completed'
    assert result['engine'] == 'rapidocr'
    assert result['normalized_text'] == 'local evidence'
    assert result['average_confidence'] == .97
    assert result['blocks'][0]['x'] == block['x']
    tile = result['processing_details']['tiles'][0]
    assert result['configuration_fingerprint'] == service.fingerprint(tile['configuration_fingerprint'])
    assert result['preprocess_fingerprint'] == tile['preprocess_fingerprint']
    assert result['processing_details']['fallback'] == {
        'engine': 'remote',
        'error_code': {'confidence': 'ocr_low_confidence', 'configuration': 'ocr_engine_unavailable'}
        .get(failure, 'ocr_failed'),
    }
    assert store.updates[-1][-3:] == ('completed', 4, 6)


def test_local_fallback_keeps_existing_confidence_rules(remote_ocr, local_recognition, monkeypatch):
    _connect(monkeypatch, lambda request: httpx.Response(503))
    block, _ = local_recognition
    block['confidence'] = .4
    store, service = _process_remote_asset()

    with pytest.raises(image_ocr.OCRError) as error:
        service.process_asset('project', 'version', 'asset')

    assert error.value.code == 'ocr_low_confidence'
    result = store.ocr_runs('project', 'version', 'asset')[-1]
    assert result['engine'] == 'rapidocr'
    assert result['blocks'] == []
    assert result['status'] == 'failed'
    assert result['processing_details']['fallback']['engine'] == 'remote'


def test_remote_can_recover_after_fallback_result(remote_ocr, local_recognition, monkeypatch):
    responses = iter([httpx.Response(503), httpx.Response(200, json={'blocks': [_block()]})])
    _connect(monkeypatch, lambda request: next(responses))
    _, service = _process_remote_asset()

    local = service.process_asset('project', 'version', 'asset')
    remote = service.process_asset('project', 'version', 'asset')

    assert local['engine'] == 'rapidocr'
    assert remote['engine'] == 'remote'
    assert local['configuration_fingerprint'] != remote['configuration_fingerprint']
    assert remote['normalized_text'] == 'usable OCR evidence'



def _chat_reply(content, finish_reason='stop'):
    return {'choices': [{'finish_reason': finish_reason, 'message': {'content': content}}]}


def _grounded(label, coordinates, text=''):
    return f'<|ref|>{label}<|/ref|><|det|>{json.dumps(coordinates)}<|/det|>\n{text}'


@pytest.fixture
def deepseek_ocr(remote_ocr, monkeypatch):
    monkeypatch.setenv('KG_IMAGE_OCR_PROTOCOL', 'deepseek-chat')
    monkeypatch.setenv('KG_IMAGE_OCR_URL', 'https://api.siliconflow.cn/v1/chat/completions')
    monkeypatch.setenv('KG_IMAGE_OCR_API_KEY', 'test-key')
    monkeypatch.setenv('KG_IMAGE_OCR_MODEL', 'deepseek-ai/DeepSeek-OCR')
    return remote_ocr


def test_deepseek_chat_keeps_grounded_text_without_inventing_confidence(deepseek_ocr, monkeypatch):
    content = '\n'.join([
        _grounded('title', [[35, 180, 550, 380]], '知识平台 OCR 测试'),
        _grounded('text', [[100, 550, 450, 800], [500, 550, 1000, 800]], '多区域来源文字'),
    ])

    def handle(request):
        assert request.method == 'POST'
        assert str(request.url) == 'https://api.siliconflow.cn/v1/chat/completions'
        assert request.headers['authorization'] == 'Bearer test-key'
        body = json.loads(request.content)
        assert body['model'] == 'deepseek-ai/DeepSeek-OCR'
        message, = body['messages']
        assert message['role'] == 'user'
        image_part, text_part = message['content']
        assert image_part['type'] == 'image_url'
        data_uri = image_part['image_url']['url']
        prefix, encoded = data_uri.split(',', 1)
        assert prefix == 'data:image/png;base64'
        with Image.open(BytesIO(base64.b64decode(encoded, validate=True))) as image:
            assert image.size == (4, 6)
        assert text_part == {'type': 'text', 'text': '<|grounding|>Convert the document to markdown.'}
        return httpx.Response(200, json=_chat_reply(content))

    _connect(monkeypatch, handle)
    _, service = _process_remote_asset()
    assert service.adapter.engine == 'deepseek-ocr'
    run = service.process_asset('project', 'version', 'asset')

    assert run['engine'] == 'deepseek-ocr'
    assert run['status'] == 'completed'
    assert run['average_confidence'] is None
    assert [block['normalized_text'] for block in run['blocks']] == ['知识平台 OCR 测试', '多区域来源文字']
    assert all(block['confidence'] is None for block in run['blocks'])
    assert [run['blocks'][0][key] for key in ('x', 'y', 'width', 'height')] == pytest.approx((.035, .18, .515, .2))
    assert [run['blocks'][1][key] for key in ('x', 'y', 'width', 'height')] == pytest.approx((.1, .55, .9, .25))
    quality = run['processing_details']['quality']
    assert quality['version'] == 'grounded-unscored-v1'
    assert quality['confidence_source'] == 'not_reported'
    assert quality['low_confidence_ratio'] is None
    assert quality['review_recommended'] is True


@pytest.mark.parametrize('reply', [
    _chat_reply(_grounded('text', [[0, 10, 200, 100]], 'valid region'), finish_reason='length'),
    _chat_reply('ungrounded response'),
    _chat_reply('unexpected prefix\n' + _grounded('text', [[0, 10, 200, 100]], 'valid region')),
    _chat_reply(_grounded('text', [[0, 10, 200, 100]], 'valid region\n<|ref|>truncated')),
    _chat_reply(_grounded('text', [[0, 10, 1200, 100]], 'coordinates outside image')),
    _chat_reply(_grounded('text', [[200, 10, 200, 100]], 'empty region')),
    _chat_reply(_grounded('text', [[False, 10, 200, 100]], 'wrong coordinates')),
    _chat_reply(_grounded('text', [[0, 10, 200, 100]], '')),
])
def test_deepseek_rejects_incomplete_or_invalid_grounding(deepseek_ocr, local_recognition, monkeypatch, reply):
    _connect(monkeypatch, lambda request: httpx.Response(200, json=reply))
    _, service = _process_remote_asset()
    assert service.adapter.engine == 'deepseek-ocr'

    run = service.process_asset('project', 'version', 'asset')

    assert run['engine'] == 'rapidocr'
    assert run['blocks'][0]['confidence'] == .97
    assert run['processing_details']['fallback']['engine'] == 'deepseek-ocr'


def test_deepseek_unscored_text_still_requires_minimum_content(deepseek_ocr, local_recognition, monkeypatch):
    reply = _chat_reply(_grounded('title', [[0, 0, 1000, 1000]], 'a'))
    _connect(monkeypatch, lambda request: httpx.Response(200, json=reply))
    _, service = _process_remote_asset()

    run = service.process_asset('project', 'version', 'asset')

    assert run['engine'] == 'rapidocr'
    assert run['processing_details']['fallback']['error_code'] == 'ocr_low_confidence'


def test_scored_protocol_rejects_explicitly_missing_confidence(remote_ocr, monkeypatch):
    _connect(monkeypatch, lambda request: httpx.Response(200, json={'blocks': [_block(confidence=None)]}))
    with pytest.raises(image_ocr.OCRError) as error:
        remote_ocr().recognize(_image())
    assert error.value.code == 'ocr_failed'
