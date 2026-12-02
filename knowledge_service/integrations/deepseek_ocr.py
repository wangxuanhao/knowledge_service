"""DeepSeek-OCR chat protocol with position-grounded Markdown evidence."""
# 针对 DeepSeek-OCR 的响应协议提取 Markdown 与定位框，交回通用 OCR 流程保存证据。
import base64
import json
import re

from .image_ocr import OcrBlock, RemoteOCRAdapter

_GROUNDING_PROMPT = '<|grounding|>Convert the document to markdown.'
_MAX_CONTENT_CHARS = 512_000
_MAX_BLOCKS = 2_048
_MAX_BOXES_PER_BLOCK = 32
_GROUNDING_HEADER = re.compile(
    r'<\|ref\|>([A-Za-z][A-Za-z0-9 _-]{0,63})<\|/ref\|>\s*'
    r'<\|det\|>([^<]{1,4096})<\|/det\|>'
)
_IMAGE_MARKDOWN = re.compile(r'!\[[^\]\r\n]*\]\([^\r\n]+\)')


def _grounded_bounds(encoded_boxes):
    rectangles = json.loads(encoded_boxes)
    if not isinstance(rectangles, list) or not 1 <= len(rectangles) <= _MAX_BOXES_PER_BLOCK:
        raise ValueError('Invalid OCR rectangle list')
    for rectangle in rectangles:
        if (not isinstance(rectangle, list) or len(rectangle) != 4
                or any(type(value) is not int or not 0 <= value <= 1000 for value in rectangle)
                or rectangle[0] >= rectangle[2] or rectangle[1] >= rectangle[3]):
            raise ValueError('Invalid OCR rectangle')
    # One text block shares all rectangles. Use their envelope for the source highlight.
    left = min(rect[0] for rect in rectangles) / 1000
    top = min(rect[1] for rect in rectangles) / 1000
    right = max(rect[2] for rect in rectangles) / 1000
    bottom = max(rect[3] for rect in rectangles) / 1000
    return dict(x=left, y=top, width=right - left, height=bottom - top)


class DeepSeekOCRAdapter(RemoteOCRAdapter):
    engine = 'deepseek-ocr'
    engine_version = 'deepseek-chat-v1'
    protocol = 'deepseek-chat'
    default_model = 'deepseek-ai/DeepSeek-OCR'
    requires_api_key = True
    grounded_unscored = True

    def _request(self, client, headers, payload):
        encoded = base64.b64encode(payload).decode('ascii')
        return client.post(self._url, headers=headers, json={
            'model': self._model,
            'messages': [{
                'role': 'user',
                'content': [
                    {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{encoded}'}},
                    {'type': 'text', 'text': _GROUNDING_PROMPT},
                ],
            }],
        })

    @staticmethod
    def _parse_response(result):
        choices = result.get('choices') if isinstance(result, dict) else None
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ValueError('Invalid OCR chat choice')
        choice = choices[0]
        message = choice.get('message')
        if choice.get('finish_reason') != 'stop' or not isinstance(message, dict):
            raise ValueError('Incomplete OCR chat response')
        content = message.get('content')
        if (not isinstance(content, str) or not 0 < len(content) <= _MAX_CONTENT_CHARS
                or any(ord(char) < 32 and char not in '\t\n\r' for char in content)):
            raise ValueError('Invalid OCR chat content')
        headers = list(_GROUNDING_HEADER.finditer(content))
        if not 1 <= len(headers) <= _MAX_BLOCKS or content[:headers[0].start()].strip():
            raise ValueError('Missing OCR grounding')

        blocks = []
        for index, header in enumerate(headers):
            next_header = headers[index + 1].start() if index + 1 < len(headers) else len(content)
            text = content[header.end():next_header].strip()
            if '<|' in text or '|>' in text:
                raise ValueError('Invalid OCR grounding marker')
            bounds = _grounded_bounds(header[2])
            if header[1].lower() == 'image' and (not text or _IMAGE_MARKDOWN.fullmatch(text)):
                continue
            blocks.append(OcrBlock(text=text, normalized_text=text.replace('\r\n', '\n').replace('\r', '\n'),
                                   confidence=None, **bounds))
        return blocks
