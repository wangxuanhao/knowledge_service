"""Bounded video transcription with local and API adapters."""
# 视频的语音识别在短生命周期离线进程中执行，调用方按超时和输入限额处理失败。
from contextlib import contextmanager
from importlib.metadata import version, PackageNotFoundError
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave

import httpx
from pydantic import BaseModel, Field, model_validator

from ..core.llm_config import validate_base_url
from ..core.net import external_client


MAX_VIDEO_BYTES = 25_000_000
MAX_VIDEO_DURATION_SECONDS = 600
_ASR_SEMAPHORE = threading.BoundedSemaphore(1)


class ASRError(RuntimeError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class ASRSegment(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str = Field(min_length=1)
    normalized_text: str = Field(min_length=1)

    @model_validator(mode='after')
    def valid_interval(self):
        if self.end_ms <= self.start_ms or not self.normalized_text.strip() or not self.text.strip():
            raise ValueError('Invalid speech interval or empty text')
        return self


def _media_command(args, timeout=30):
    try:
        return subprocess.run(args, check=True, capture_output=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ASRError('asr_engine_unavailable', '本地 FFmpeg / ffprobe 不可用') from exc
    except subprocess.TimeoutExpired as exc:
        raise ASRError('asr_timeout', '视频处理超时') from exc
    except subprocess.CalledProcessError as exc:
        raise ASRError('asr_invalid_media', '视频文件无法解析') from exc


def _extract_audio(source, audio, max_duration):
    _media_command(['ffmpeg', '-v', 'error', '-nostdin', '-protocol_whitelist', 'file,pipe',
                    '-i', str(source), '-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000',
                    '-t', str(max_duration), '-c:a', 'pcm_s16le', '-y', str(audio)], timeout=60)


def inspect_video(data, mime_type=None, *, max_bytes=MAX_VIDEO_BYTES, max_duration=MAX_VIDEO_DURATION_SECONDS):
    """Probe actual bytes without trusting a filename or allowing network protocols."""
    if not data or len(data) > max_bytes:
        raise ASRError('asr_file_too_large', '视频为空或超过 25 MB 上限')
    with tempfile.TemporaryDirectory(prefix='knowledge-video-probe-') as directory:
        path = Path(directory)/'source.media'
        path.write_bytes(data)
        output = _media_command(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                                 '-show_format', '-show_streams', '-of', 'json', str(path)])
    try:
        probe = json.loads(output.stdout)
        streams = probe.get('streams', [])
        video = next(stream for stream in streams if stream.get('codec_type') == 'video'
                     and not stream.get('disposition', {}).get('attached_pic'))
        formats = set(probe['format']['format_name'].split(','))
        if 'mp4' in formats or 'mov' in formats:
            detected = 'video/mp4'
            video_codecs, audio_codecs = {'h264'}, {'aac'}
        elif 'webm' in formats and video.get('codec_name') in {'vp8', 'vp9', 'av1'}:
            detected = 'video/webm'
            video_codecs, audio_codecs = {'vp8', 'vp9', 'av1'}, {'opus', 'vorbis'}
        else:
            raise ValueError('Unsupported video container')
        audio = [stream for stream in streams if stream.get('codec_type') == 'audio']
        if (video.get('codec_name') not in video_codecs or any(stream.get('codec_name') not in audio_codecs for stream in audio)
                or probe['format'].get('tags',{}).get('major_brand','').strip()=='qt'):
            raise ASRError('asr_unsupported_codec', '视频编码不受支持，请使用 H.264/AAC MP4 或 VP8/VP9/AV1 + Opus/Vorbis WebM')
        duration = float(probe['format'].get('duration', video.get('duration', 0)))
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError('Unknown video duration')
        if duration > max_duration:
            raise ASRError('asr_duration_exceeded', f'视频超过 {max_duration:g} 秒时长上限')
        if mime_type and mime_type not in {detected, 'application/octet-stream'}:
            raise ValueError('Video MIME mismatch')
        return dict(mime_type=detected, width=int(video['width']), height=int(video['height']),
                    duration_ms=math.ceil(duration*1000), has_audio=any(s.get('codec_type') == 'audio' for s in streams))
    except ASRError:
        raise
    except (ValueError, KeyError, StopIteration, TypeError) as exc:
        raise ASRError('asr_invalid_media', '仅支持可读取的 MP4 / WebM 视频') from exc


@contextmanager
def _machine_lock(timeout):
    """OS releases the byte lock if an application process exits unexpectedly."""
    path = Path(tempfile.gettempdir())/'knowledge-service-video-asr.lock'
    with path.open('a+b') as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b'0'); handle.flush()
        deadline = time.monotonic()+timeout
        while True:
            try:
                handle.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise ASRError('asr_busy', '视频识别任务繁忙，请稍后重试') from exc
                time.sleep(.2)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class FunASRAdapter:
    engine = 'sensevoice-fsmn'

    def __init__(self, model_root=None, vad_root=None, timeout=None):
        self.model_root = Path(model_root or os.getenv('KG_VIDEO_ASR_MODEL_ROOT', 'data/model/asr/SenseVoiceSmall')).expanduser().resolve()
        self.vad_root = Path(vad_root or os.getenv('KG_VIDEO_ASR_VAD_ROOT', 'data/model/asr/speech_fsmn_vad_zh-cn-16k-common-pytorch')).expanduser().resolve()
        self.timeout = float(timeout if timeout is not None else os.getenv('KG_VIDEO_ASR_TIMEOUT_SECONDS', '600'))
        self.max_duration = int(os.getenv('KG_VIDEO_ASR_MAX_DURATION_SECONDS', '600'))
        self.language = os.getenv('KG_VIDEO_ASR_LANGUAGE', 'zh')

    @property
    def configuration_fingerprint(self):
        identities = []
        for root in (self.model_root, self.vad_root):
            for name in ('model.pt', 'config.yaml', 'configuration.json', 'am.mvn'):
                if not (root/name).is_file() or (root/name).stat().st_size == 0:
                    raise ASRError('asr_engine_unavailable', '视频识别所需的本地 SenseVoice / FSMN-VAD 模型缺失')
            files = []
            for path in sorted(root.iterdir()):
                if path.is_file() and not path.name.startswith('.'):
                    stat = path.stat()
                    files.append((path.name, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
            identities.append((str(root), files))
        try:
            runtime = version('funasr')
        except PackageNotFoundError as exc:
            raise ASRError('asr_engine_unavailable', '本地 FunASR 运行时不可用') from exc
        if self.timeout <= 0 or not 0 < self.max_duration <= 600 or self.language not in {'zh', 'en', 'auto', 'yue', 'ja', 'ko'}:
            raise ASRError('asr_engine_unavailable', '视频识别运行参数无效')
        config = dict(models=identities, runtime=runtime, device='cpu', ncpu=2, sample_rate=16000,
                      channels=1, vad_max_segment_ms=30000, language=self.language, use_itn=True,
                      ban_emo_unk=True, batch_size_s=30, disable_update=True, disable_pbar=True,
                      trust_remote_code=False, preprocess_version='ffmpeg-pcm16-mono-v2', timeline_tail_tolerance_ms=100, max_duration=self.max_duration)
        return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()

    def available(self):
        try:
            self.configuration_fingerprint
            return bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))
        except (ASRError, OSError, ValueError):
            return False

    def recognize(self, data):
        fingerprint = self.configuration_fingerprint
        details = inspect_video(data, max_duration=self.max_duration)
        if not details['has_audio']:
            raise ASRError('asr_no_audio', '视频没有音轨，无法转写')
        if not _ASR_SEMAPHORE.acquire(timeout=self.timeout):
            raise ASRError('asr_busy', '视频识别任务繁忙，请稍后重试')
        try:
            with _machine_lock(self.timeout), tempfile.TemporaryDirectory(prefix='knowledge-video-asr-') as directory:
                root = Path(directory)
                source, audio, request, result = (root/name for name in ('source.media', 'audio.wav', 'request.json', 'result.json'))
                source.write_bytes(data)
                _extract_audio(source, audio, self.max_duration)
                request.write_text(json.dumps(dict(audio=str(audio), result=str(result), model_root=str(self.model_root),
                    vad_root=str(self.vad_root), language=self.language, configuration_fingerprint=fingerprint)), encoding='utf-8')
                env = dict(os.environ, HF_HUB_OFFLINE='1', MODELSCOPE_OFFLINE='1', TOKENIZERS_PARALLELISM='false',
                           OMP_NUM_THREADS='2', MKL_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2')
                try:
                    # FunASR emits arbitrary progress text. Only the private JSON file is a protocol.
                    with (root/'worker.log').open('wb') as log:
                        completed = subprocess.run([sys.executable, '-m', 'knowledge_service.integrations.video_asr_worker', str(request)],
                            env=env, stdout=log, stderr=subprocess.STDOUT, timeout=self.timeout, check=False,
                            cwd=str(Path(__file__).resolve().parents[2]))
                except subprocess.TimeoutExpired as exc:
                    raise ASRError('asr_timeout', '视频语音转写超时，请稍后重试') from exc
                if not result.is_file():
                    raise ASRError('asr_runtime_error', '本地视频识别进程未返回结果')
                try:
                    output = json.loads(result.read_text(encoding='utf-8'))
                    if output.get('error_code'):
                        code = output['error_code'] if output['error_code'] in {'asr_no_speech', 'asr_engine_unavailable'} else 'asr_runtime_error'
                        raise ASRError(code, '视频中没有可识别语音' if code == 'asr_no_speech' else '本地视频识别失败')
                    segments = [ASRSegment.model_validate(item).model_dump() for item in output['segments']]
                    if completed.returncode or not segments:
                        raise ValueError('Invalid worker result')
                    # AAC/Opus decoding can retain a few trailing codec samples.
                    # Accept only a small tail verified against decoded PCM, then
                    # keep every published timestamp inside the video timeline.
                    with wave.open(str(audio), 'rb') as wav:
                        audio_duration_ms = math.ceil(wav.getnframes()*1000/wav.getframerate())
                    previous_end = 0
                    for segment in segments:
                        if (segment['start_ms'] < previous_end or
                                segment['end_ms'] > audio_duration_ms or
                                segment['end_ms'] > details['duration_ms']+100):
                            raise ValueError('Invalid speech timeline')
                        previous_end = segment['end_ms']
                        segment['end_ms'] = min(segment['end_ms'], details['duration_ms'])
                    segments = [s for s in segments if s['start_ms'] < s['end_ms']]
                    if not segments:
                        raise ValueError('No speech within video timeline')
                    return dict(engine_version=output['engine_version'], duration_ms=details['duration_ms'], segments=segments,
                                normalized_text='\n'.join(s['normalized_text'] for s in segments), configuration_fingerprint=fingerprint)
                except ASRError:
                    raise
                except (ValueError, KeyError, TypeError) as exc:
                    raise ASRError('asr_runtime_error', '视频识别返回无效结果') from exc
        finally:
            _ASR_SEMAPHORE.release()


class ExternalASRAdapter:
    """Transcribe extracted audio through an OpenAI-compatible endpoint."""

    engine = 'openai-transcriptions'
    engine_version = 'verbose-json-v1'

    def __init__(self, profile):
        self.base_url = profile.base_url
        self.model = profile.model
        self._api_key = profile.api_key
        self.protocol = profile.protocol or self.engine
        self.timeout = profile.settings.get('timeout', 120)
        self.language = profile.settings.get('language')
        self.max_duration = MAX_VIDEO_DURATION_SECONDS

    @property
    def configuration_fingerprint(self):
        try:
            url = validate_base_url(self.base_url)
            if (self.protocol != self.engine or not self.model.strip()
                    or not math.isfinite(float(self.timeout)) or not 0 < float(self.timeout) <= 600
                    or any(not 33 <= ord(ch) <= 126 for ch in self._api_key)
                    or self.language is not None and self.language not in {'zh', 'en', 'ja', 'ko', 'yue'}):
                raise ValueError
        except (TypeError, ValueError):
            raise ASRError('asr_engine_unavailable', '外部 ASR 配置无效') from None
        identity = (self.engine, self.engine_version, url, self.model, self.language, 'ffmpeg-pcm16-mono-v2')
        return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()

    def available(self):
        try:
            self.configuration_fingerprint
            return bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))
        except ASRError:
            return False

    def _transcribe(self, audio, *, timeout=None):
        self.configuration_fingerprint
        headers = {'Authorization': f'Bearer {self._api_key}'} if self._api_key else {}
        fields = {'model': self.model, 'response_format': 'verbose_json',
                  'timestamp_granularities[]': 'segment'}
        if self.language:
            fields['language'] = self.language
        try:
            with external_client(float(timeout or self.timeout), follow_redirects=False) as client:
                result = client.post(self.base_url.rstrip('/') + '/audio/transcriptions',
                                     data=fields, headers=headers,
                                     files={'file': ('audio.wav', audio, 'audio/wav')})
                result.raise_for_status()
            return result.json()
        except httpx.TimeoutException:
            raise ASRError('asr_timeout', '外部 ASR 请求超时，请稍后重试') from None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            code = 'asr_provider_configuration' if status in {400, 401, 403, 404, 422} else 'asr_runtime_error'
            raise ASRError(code, f'外部 ASR 返回 HTTP {status}') from None
        except (httpx.HTTPError, ValueError):
            raise ASRError('asr_runtime_error', '外部 ASR 请求失败或未返回有效 JSON') from None

    @staticmethod
    def segments(result, duration_ms):
        try:
            segments = result['segments']
            if not isinstance(segments, list) or len(segments) > 10_000:
                raise ValueError
            if not segments and isinstance(result.get('text'), str) and result['text'].strip():
                raise ValueError
            previous_end = 0
            evidence = []
            for segment in segments:
                start, end, text = (segment[key] for key in ('start', 'end', 'text'))
                if (type(start) not in {int, float} or type(end) not in {int, float}
                        or not 0 <= start < end <= (duration_ms + 100)/1000
                        or not isinstance(text, str) or len(text) > 16_000):
                    raise ValueError
                start_ms, end_ms = round(start*1000), min(round(end*1000), duration_ms)
                if start_ms < previous_end:
                    raise ValueError
                evidence.append(ASRSegment(start_ms=start_ms, end_ms=end_ms, text=text.strip(),
                                           normalized_text=' '.join(text.split())).model_dump())
                previous_end = end_ms
            return evidence
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise ASRError('asr_runtime_error', '外部 ASR 未返回有效的分段时间戳') from None

    def recognize(self, data):
        fingerprint = self.configuration_fingerprint
        details = inspect_video(data, max_duration=self.max_duration)
        if not details['has_audio']:
            raise ASRError('asr_no_audio', '视频没有音轨，无法转写')
        with tempfile.TemporaryDirectory(prefix='knowledge-video-asr-api-') as directory:
            source, audio = Path(directory)/'source.media', Path(directory)/'audio.wav'
            source.write_bytes(data)
            _extract_audio(source, audio, self.max_duration)
            with audio.open('rb') as stream:
                result = self._transcribe(stream)
        duration = details['duration_ms']
        segments = self.segments(result, duration)
        if not segments:
            raise ASRError('asr_no_speech', '视频中没有可识别语音')
        return dict(engine_version=self.engine_version, duration_ms=duration, segments=segments,
                    normalized_text='\n'.join(segment['normalized_text'] for segment in segments),
                    configuration_fingerprint=fingerprint)

    def probe(self):
        with io.BytesIO() as audio:
            with wave.open(audio, 'wb') as wav:
                wav.setparams((1, 2, 16000, 0, 'NONE', ''))
                wav.writeframes(bytes(32000))
            evidence = self.segments(self._transcribe(audio.getvalue(), timeout=20), duration_ms=1000)
        return bool(evidence)
