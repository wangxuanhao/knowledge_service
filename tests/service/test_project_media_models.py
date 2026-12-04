from contextlib import closing, contextmanager
from types import SimpleNamespace

import httpx
import pytest

from knowledge_service.integrations import image_ocr, video_asr
from knowledge_service.integrations.image_ocr import RapidOCRAdapter, image_ocr_adapter
from knowledge_service.services.image_ocr import ImageOCRService
from knowledge_service.services.source_media import media_scope, use_media_adapter
from knowledge_service.services.video_asr import VideoASRService


def profile(kind, **values):
    return SimpleNamespace(**dict({
        'id': 'example-' + kind, 'name': 'example', 'kind': kind, 'backend': 'api',
        'base_url': 'https://model.example/v1', 'model': 'test-model', 'api_key': 'test-secret',
        'protocol': 'openai-transcriptions' if kind == 'asr' else 'blocks', 'settings': {},
    }, **values))


def test_project_local_ocr_does_not_follow_the_old_environment(monkeypatch):
    monkeypatch.setenv('KG_IMAGE_OCR_BACKEND', 'remote')
    monkeypatch.setattr(image_ocr, 'version', lambda package: '1.0.0')
    adapter = image_ocr_adapter(profile('ocr', backend='local'))
    assert type(adapter) is RapidOCRAdapter
    assert adapter.configuration_fingerprint


def test_media_services_resolve_each_projects_model():
    external = {
        'ocr': profile('ocr', protocol='deepseek-chat', base_url='https://model.example/chat'),
        'asr': profile('asr'),
    }
    models = SimpleNamespace(resolve=lambda project, kind: external[kind] if project == 'external'
                             else profile(kind, backend='local'))
    image = ImageOCRService(None, None, model_profiles=models)
    video = VideoASRService(None, None, model_profiles=models)
    assert image.adapter_for('local').engine != image.adapter_for('external').engine
    assert video.adapter_for('local').engine != video.adapter_for('external').engine
    assert image.adapter_for('external').configuration_fingerprint


def test_source_operation_holds_frozen_profile_until_all_assets_finish():
    old = profile('ocr', id='old')
    new = profile('ocr', id='new')
    held = []

    @contextmanager
    def using(chosen):
        held.append(chosen.id)
        try:
            yield chosen
        finally:
            held.remove(chosen.id)

    models = SimpleNamespace(resolve=lambda project, kind: new, resolve_id=lambda identifier: old, using=using)
    factory = lambda project, chosen: SimpleNamespace(profile=chosen)
    with media_scope('p', {'ocr': 'old'}):
        with use_media_adapter('p', 'ocr', models, factory) as first:
            assert first.profile.id == 'old'
        assert held == ['old']
        with use_media_adapter('p', 'ocr', models, factory) as second:
            assert second is first
    assert held == []
    with use_media_adapter('p', 'ocr', models, factory) as next_document:
        assert next_document.profile.id == 'new'


def test_source_ingest_uses_bound_ocr_configuration(tmp_path, monkeypatch):
    from knowledge_service.models import UploadOptions
    from knowledge_service.repository import Repository
    from knowledge_service.services.model_profiles import ModelProfiles
    from knowledge_service.services.source_documents import SourceDocumentService
    from knowledge_service.services.source_ingest import prepare_source_ingest
    from source_test_images import png

    endpoint = 'https://model.example/recognize'
    calls = []

    def respond(request):
        calls.append((str(request.url), request.headers['authorization']))
        return httpx.Response(200, json={'blocks': [
            dict(text='recognized evidence', confidence=.95, x=.1, y=.1, width=.5, height=.5)]})

    monkeypatch.setattr(image_ocr, 'external_client', lambda *a, **kw:
                        httpx.Client(transport=httpx.MockTransport(respond), **kw))
    with closing(Repository(tmp_path/'media-configurations')) as repo:
        models = ModelProfiles(repo)
        project = repo.create_project('External OCR')['id']
        other = repo.create_project('Local OCR')['id']
        custom = models.create(kind='ocr', name='Fixture OCR', base_url=endpoint, model='ocr-model',
                               protocol='blocks', api_key='fixture-ocr-key')
        models.bind(project, 'ocr', custom['id'])
        sources = SourceDocumentService.for_service(SimpleNamespace(repository=repo, model_profiles=models))
        source = sources.persist(project, 'doc', b'before ![](a.png) after', 'rule.md', assets=[
            dict(kind='local', status='available', original_path='a.png', data=png())])
        _, text, _ = prepare_source_ingest(sources, project, source, UploadOptions(
            title='OCR fixture', extraction_mode='documents').model_dump(), strict_media=True)
        assert 'recognized evidence' in text
        assert calls == [(endpoint, 'Bearer fixture-ocr-key')]
        assert sources.image_ocr.adapter_for(other).engine == 'rapidocr'


def test_external_transcription_preserves_segment_time_and_sends_audio_only(monkeypatch):
    client = video_asr.ExternalASRAdapter(profile('asr'))
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={'segments': [{'start': 0.25, 'end': 1.125, 'text': ' Hello  world '}]})

    monkeypatch.setattr(video_asr, 'external_client', lambda *a, **kw:
                        httpx.Client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(video_asr, 'inspect_video', lambda *a, **kw: {'has_audio': True, 'duration_ms': 1500})
    monkeypatch.setattr(video_asr, '_extract_audio', lambda *a, **kw: a[1].write_bytes(b'test-audio'))
    result = client.recognize(b'test-video')
    request, = requests
    assert str(request.url) == 'https://model.example/v1/audio/transcriptions'
    assert request.headers['authorization'] == 'Bearer test-secret'
    assert b'verbose_json' in request.content and b'filename="audio.wav"' in request.content
    assert b'test-video' not in request.content
    assert result['duration_ms'] == 1500
    assert result['segments'] == [{'start_ms': 250, 'end_ms': 1125, 'text': 'Hello  world',
                                   'normalized_text': 'Hello world'}]


@pytest.mark.parametrize('response', [
    {'text': 'no segment timestamps'},
    {'segments': [], 'text': 'transcript missing timestamps'},
    {'segments': [{'start': 1.0, 'end': 0.5, 'text': 'backwards'}]},
    {'segments': [{'start': 0.0, 'end': 25.0, 'text': 'past the video end'}]},
    {'segments': [{'start': 0.0, 'end': 0.8, 'text': 'one'}, {'start': 0.5, 'end': 1.0, 'text': 'two'}]},
])
def test_external_transcription_rejects_unusable_evidence(response):
    with pytest.raises(video_asr.ASRError) as error:
        video_asr.ExternalASRAdapter(profile('asr')).segments(response, duration_ms=1500)
    assert error.value.code == 'asr_runtime_error'
