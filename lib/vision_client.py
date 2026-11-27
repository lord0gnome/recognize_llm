"""Client for a local llama.cpp (OpenAI-compatible) vision endpoint."""

from __future__ import annotations

import base64
import json
import re
import socket
from dataclasses import dataclass, field

import httpx

from settings import Settings

# TCP keepalive: detect half-open connections (e.g. llama.cpp restart) within ~80s
# Without this, a zombie socket with no data arriving will hang indefinitely —
# httpx's read_timeout only fires between received bytes, not on a silent dead connection.
_SOCKET_OPTIONS = [
    (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
] + [
    (socket.IPPROTO_TCP, getattr(socket, attr), val)
    for attr, val in [("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 5)]
    if hasattr(socket, attr)
]


@dataclass
class Caption:
    description: str = ""
    tags: list[str] = field(default_factory=list)


class VisionError(RuntimeError):
    """Raised when the vision endpoint fails or returns unusable output."""


class VisionUnavailable(VisionError):
    """The vision backend is down (connection refused/timeout or 5xx).

    An infrastructure outage, not a problem with the job: the worker requeues the
    job without burning an attempt and pauses the queue until the backend answers.
    """


def models_url(chat_url: str) -> str:
    """The `/models` listing next to a chat-completions URL."""
    base = chat_url.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    return base + "/models"


READY, GPU_BUSY, DOWN = "ready", "gpu_busy", "down"


def backend_state(settings: Settings) -> str:
    """Is the model loaded and answering right now? Never wakes the GPU broker.

    On apoc the LLM sits behind the token-logger GPU gate (:11434). While the GPU broker has
    given the card to another tenant (ComfyUI, the audio studio) or the model is still loading,
    the gate answers 503 to everything except generations, and only a generation makes it ask
    the broker for the card. So this GET on `/models` is the cheap "is it ours?" probe:

    * 503: GPU_BUSY (the gate is holding the fort; a routine hand-over, not an outage)
    * transport error, 502, 504: DOWN
    * anything else (200, or 404 from a bare llama.cpp without `/v1/models`, 401): READY
    """
    headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
    try:
        r = httpx.get(models_url(settings.chat_url), headers=headers, timeout=5)
    except httpx.HTTPError:
        return DOWN
    if r.status_code == 503:
        return GPU_BUSY
    return DOWN if r.status_code in (502, 504) else READY


def backend_ready(settings: Settings) -> bool:
    return backend_state(settings) == READY


def _timed_out(settings: Settings, e: Exception, what: str) -> VisionError:
    """A read timeout is a job failure, unless the gate was holding the request because the GPU
    broker had the card elsewhere (the gate holds a generation for up to its GPU_WAIT_MAX, longer
    than request_timeout). Then it is an outage: requeue without burning an attempt."""
    if not backend_ready(settings):
        return VisionUnavailable(f"{what} {settings.chat_url} timed out while the model was off "
                                 f"the GPU (broker hand-over): {e}")
    return VisionError(f"{what} request to {settings.chat_url} timed out: {e}")


def _data_url(image: bytes, mimetype: str) -> str:
    mt = mimetype if (mimetype or "").startswith("image/") else "image/jpeg"
    return f"data:{mt};base64,{base64.b64encode(image).decode('ascii')}"


def _extract_json(content: str) -> dict:
    """Parse the model's reply as JSON, tolerating stray prose, markdown fences, or truncation."""
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", content, re.DOTALL)
    candidate = match.group(0) if match else content
    if match:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass
    # Try repairing common max_tokens truncation: content cut mid-string in tags array
    for suffix in ('"]}', ']}', '}'):
        try:
            return json.loads(candidate + suffix)
        except json.JSONDecodeError:
            pass
    raise VisionError(f"Model did not return parseable JSON: {content[:200]!r}")


def _normalize_tags(raw, max_tags: int) -> list[str]:
    if isinstance(raw, str):
        raw = re.split(r"[,;\n]", raw)
    tags: list[str] = []
    seen: set[str] = set()
    for item in raw or []:
        tag = str(item).strip().lower().strip("#.")
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
        if len(tags) >= max_tags:
            break
    return tags


def chat_json(settings: Settings, prompt: str, *, max_tokens: int = 3000) -> dict:
    """Text-only chat completion returning parsed JSON (no image) — same endpoint, model and
    error taxonomy as captioning. Used by tag consolidation."""
    payload = {
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    if settings.llama_model:
        payload["model"] = settings.llama_model
    headers = {"Content-Type": "application/json"}
    if settings.api_key:
        headers["Authorization"] = f"Bearer {settings.api_key}"

    transport = httpx.HTTPTransport(socket_options=_SOCKET_OPTIONS)
    # Non-streaming generation of a few thousand tokens yields zero bytes until it completes;
    # a long vocabulary chunk can legitimately exceed the caption timeout.
    timeout = max(settings.request_timeout, 600)
    try:
        with httpx.Client(transport=transport, timeout=timeout) as client:
            resp = client.post(settings.chat_url, json=payload, headers=headers)
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (502, 503, 504):
            raise VisionUnavailable(f"LLM backend {settings.chat_url} down: HTTP {e.response.status_code}") from e
        raise VisionError(f"Chat request to {settings.chat_url} failed: {e}") from e
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise VisionUnavailable(f"LLM backend {settings.chat_url} unreachable: {e}") from e
    except httpx.TimeoutException as e:
        raise _timed_out(settings, e, "Chat") from e
    except httpx.HTTPError as e:
        raise VisionError(f"Chat request to {settings.chat_url} failed: {e}") from e

    try:
        content = resp.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, ValueError) as e:
        raise VisionError(f"Malformed chat completion response: {e}") from e
    return _extract_json(content)


class VisionClient:
    def __init__(self, settings: Settings):
        self._s = settings

    def caption(self, image: bytes, mimetype: str, is_video: bool = False, location: str = "") -> Caption:
        from settings import DEFAULT_VIDEO_PROMPT_PREFIX
        prompt = (DEFAULT_VIDEO_PROMPT_PREFIX + self._s.prompt) if is_video else self._s.prompt
        if location:
            prompt += (
                "\n\nLocation context from the photo's GPS metadata: " + location + ". "
                "Use it to identify the specific place, landmark, or city: name it in the "
                "description when it is consistent with what the image shows, and include "
                "relevant place tags. Do not contradict clearly visible evidence."
            )
        payload = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": _data_url(image, "image/jpeg")}},
                    ],
                }
            ],
            "temperature": 0.2,
            "max_tokens": self._s.max_tokens,
            "response_format": {"type": "json_object"},
        }
        if self._s.llama_model:
            payload["model"] = self._s.llama_model

        headers = {"Content-Type": "application/json"}
        if self._s.api_key:
            headers["Authorization"] = f"Bearer {self._s.api_key}"

        transport = httpx.HTTPTransport(socket_options=_SOCKET_OPTIONS)
        try:
            with httpx.Client(transport=transport, timeout=self._s.request_timeout) as client:
                resp = client.post(self._s.chat_url, json=payload, headers=headers)
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (502, 503, 504):
                raise VisionUnavailable(f"Vision backend {self._s.chat_url} down: HTTP {e.response.status_code}") from e
            raise VisionError(f"Vision request to {self._s.chat_url} failed: {e}") from e
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            # Can't even reach the server — never this job's fault. Read/write timeouts on an
            # established connection stay job failures (a pathological input must burn attempts).
            raise VisionUnavailable(f"Vision backend {self._s.chat_url} unreachable: {e}") from e
        except httpx.TimeoutException as e:
            raise _timed_out(self._s, e, "Vision") from e
        except httpx.HTTPError as e:
            raise VisionError(f"Vision request to {self._s.chat_url} failed: {e}") from e

        try:
            content = resp.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as e:
            raise VisionError(f"Unexpected vision response shape: {e}") from e

        data = _extract_json(content)
        return Caption(
            description=str(data.get("description", "")).strip(),
            tags=_normalize_tags(data.get("tags"), self._s.max_tags),
        )
