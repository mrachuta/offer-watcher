"""LiteLLM OpenAI-compatible client (httpx), image packing and Pillow resizing."""
import base64
import io
import json
import re
from dataclasses import dataclass, field


class LLMError(RuntimeError):
    kind = 'llm_error'

    def __init__(self, message, *, status=None, retry_after=None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(message)


class LLMRateLimited(LLMError):
    kind = 'rate_limited'


class LLMBadResponse(LLMError):
    kind = 'bad_response'


@dataclass(frozen=True)
class LLMResponse:
    text: str
    parsed: dict | None
    prompt_tokens: int | None
    completion_tokens: int | None
    model: str
    raw: dict = field(default_factory=dict)


def resize_jpeg(image_bytes: bytes, *, max_side: int = 1024, quality: int = 82) -> bytes:
    """Pillow <=1024px RGB JPEG resizing; returns original bytes if Pillow is absent."""
    try:
        from PIL import Image
    except ImportError:
        return image_bytes
    with Image.open(io.BytesIO(image_bytes)) as image:
        image = image.convert('RGB')
        image.thumbnail((max_side, max_side))
        output = io.BytesIO()
        image.save(output, format='JPEG', quality=quality, optimize=True)
        return output.getvalue()


def encode_image(image_bytes: bytes, *, max_side: int = 1024) -> str:
    """Base64 data URI for an OpenAI-style image_url content part."""
    jpeg = resize_jpeg(image_bytes, max_side=max_side)
    return 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode('ascii')


def pack_image_batches(items, max_images_per_offer: int, max_images_per_request: int):
    """Pack whole items into requests so no request exceeds max_images_per_request.

    The per-offer image count is capped at ``min(max_images_per_offer,
    max_images_per_request)`` (items with more images are copied with the capped
    tuple) and an item's images are never split across requests.  Batch
    boundaries only fall between items, so every request stays within budget.
    """
    if max_images_per_offer < 1 or max_images_per_request < 1:
        raise ValueError('image budgets must be positive')
    cap = min(max_images_per_offer, max_images_per_request)
    batches, current, used = [], [], 0
    for raw in items:
        images = tuple(getattr(raw, 'images', ()) or ())
        item = raw if len(images) <= cap else _with_images(raw, images[:cap])
        count = min(len(images), cap)
        if current and used + count > max_images_per_request:
            batches.append(current)
            current, used = [], 0
        current.append(item)
        used += count
    if current:
        batches.append(current)
    return batches


def _with_images(item, images):
    """Return a shallow copy of ``item`` with ``images`` replaced by ``images``."""
    import copy
    from dataclasses import is_dataclass, replace
    if is_dataclass(item) and not isinstance(item, type):
        return replace(item, images=images)
    clone = copy.copy(item)
    clone.images = images
    return clone


def verify_option(ca_bundle_path: str | None):
    """httpx ``verify`` value: the CA file only when it actually exists on disk."""
    import os
    if ca_bundle_path and os.path.isfile(ca_bundle_path):
        return ca_bundle_path
    return True


def _extract_json(text: str) -> dict | None:
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    fence = re.match(r'^```(?:json)?\s*(.*?)\s*```$', cleaned, re.S)
    if fence:
        cleaned = fence.group(1)
    try:
        value = json.loads(cleaned)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    start = cleaned.find('{')
    if start == -1:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(cleaned[start:])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class LiteLLMClient:
    """Calls ``{base_url}/chat/completions`` with a bearer key and optional CA bundle."""

    def __init__(self, base_url: str, api_key: str | None = None, *, timeout: float = 120,
                 ca_bundle_path: str | None = None, client=None):
        self.base_url = (base_url or '').rstrip('/')
        self.api_key = api_key
        self.timeout = timeout
        self.ca_bundle_path = ca_bundle_path
        self._client = client

    def _http(self):
        if self._client is None:
            import httpx
            self._client = httpx.Client(verify=verify_option(self.ca_bundle_path),
                                        timeout=self.timeout)
        return self._client

    def close(self):
        if self._client is not None:
            close = getattr(self._client, 'close', None)
            if callable(close):
                close()
            self._client = None

    def chat(self, model: str, messages: list[dict], *, max_tokens: int | None = None,
             temperature: float = 0.0, timeout: float | None = None) -> LLMResponse:
        if not self.base_url:
            raise LLMError('LiteLLM base_url is not configured')
        headers = {'Content-Type': 'application/json'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        payload = {'model': model, 'messages': messages, 'temperature': temperature}
        if max_tokens is not None:
            payload['max_tokens'] = max_tokens
        url = self.base_url + '/chat/completions'
        try:
            response = self._http().post(url, headers=headers, json=payload,
                                         timeout=timeout or self.timeout)
        except Exception as exc:
            raise LLMError(f'LiteLLM transport failed: {type(exc).__name__}') from exc
        if response.status_code == 429:
            retry_after = _retry_after(response.headers.get('retry-after'))
            raise LLMRateLimited('LiteLLM returned HTTP 429', status=429, retry_after=retry_after)
        if response.status_code >= 400:
            raise LLMError(f'LiteLLM returned HTTP {response.status_code}',
                           status=response.status_code)
        try:
            body = response.json()
            choice = body['choices'][0]
            text = choice['message'].get('content') or ''
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMBadResponse('LiteLLM response is not a chat completion') from exc
        if isinstance(text, list):  # some providers return content parts
            text = ''.join(str(part.get('text', '')) for part in text if isinstance(part, dict))
        usage = body.get('usage') or {}
        return LLMResponse(
            text=text, parsed=_extract_json(text),
            prompt_tokens=usage.get('prompt_tokens'), completion_tokens=usage.get('completion_tokens'),
            model=body.get('model') or model, raw=body)


def _retry_after(value):
    if value is None:
        return None
    try:
        seconds = int(str(value).strip())
        return seconds if seconds >= 0 else None
    except ValueError:
        return None
