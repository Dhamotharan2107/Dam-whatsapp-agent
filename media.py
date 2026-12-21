"""Voice notes and images, handled by NVIDIA's Nemotron Omni model."""

import base64
import io
import ipaddress
import os
import socket
from typing import Any, Dict, Optional
from urllib.parse import urljoin, urlparse

import requests

MEDIA_MODEL = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
MAX_BYTES = 8 * 1024 * 1024
MAX_AUDIO_SECONDS = 120


def extract_media(data: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Find an image or voice note in a webhook payload, else ``None``."""
    source = data
    for key in ("data", "payload"):
        if isinstance(data.get(key), dict):
            source = data[key]
            break
    message = source.get("message") if isinstance(source.get("message"), dict) else {}
    candidates = []
    for holder in (source, message):
        for key in ("media", "image", "audio", "voice"):
            if isinstance(holder.get(key), dict):
                candidates.append((holder[key], "" if key == "media" else key, holder))
        candidates.append((holder, "", holder))

    for item, hint, holder in candidates:
        def first(*names: str) -> str:
            return next((item[n] for n in names if isinstance(item.get(n), str) and item[n]), "")

        url = first("url", "mediaUrl", "media_url", "downloadUrl", "link")
        b64 = first("base64", "data")
        if not url and not b64:
            continue
        mime = first("mimetype", "mimeType", "mime_type", "contentType").lower()
        label = f"{hint} {item.get('type', '')} {holder.get('type', '')} {mime}".lower()
        if "image" in label:
            kind = "image"
        elif any(word in label for word in ("audio", "voice", "ptt")):
            kind = "audio"
        else:
            continue
        caption = item.get("caption") or holder.get("caption") or ""
        return {"kind": kind, "url": url, "base64": b64, "caption": str(caption)}
    return None


def _check_url(url: str, gateway: str) -> None:
    """Refuse addresses that could reach private or internal services."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("media URL must be https")
    if parsed.netloc == urlparse(gateway).netloc:
        return
    for info in socket.getaddrinfo(parsed.hostname, 443):
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise ValueError("media URL points to a private address")


def load_bytes(media: Dict[str, str], gateway: str, token: str) -> bytes:
    if media.get("base64"):
        raw = base64.b64decode(media["base64"].split(",")[-1])
        if len(raw) > MAX_BYTES:
            raise ValueError("file is too large")
        return raw
    url = urljoin(gateway.rstrip("/") + "/", media["url"])
    for _ in range(4):
        _check_url(url, gateway)
        # The WaGate token is only ever sent to WaGate itself.
        same = urlparse(url).netloc == urlparse(gateway).netloc
        headers = {"Authorization": f"Bearer {token}"} if same and token else {}
        with requests.get(url, headers=headers, timeout=20, stream=True, allow_redirects=False) as r:
            if r.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, r.headers["Location"])
                continue
            r.raise_for_status()
            raw = b""
            for chunk in r.iter_content(65536):
                raw += chunk
                if len(raw) > MAX_BYTES:
                    raise ValueError("file is too large")
            return raw
    raise ValueError("too many redirects")


def to_wav(raw: bytes) -> bytes:
    """Convert a WhatsApp voice note (OGG/Opus) to 16 kHz mono WAV."""
    import av

    output = io.BytesIO()
    with av.open(io.BytesIO(raw)) as src, av.open(output, "w", format="wav") as dst:
        stream = dst.add_stream("pcm_s16le", rate=16000, layout="mono")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
        samples = 0
        for frame in src.decode(audio=0):
            for piece in resampler.resample(frame):
                samples += piece.samples
                if samples > MAX_AUDIO_SECONDS * 16000:
                    raise ValueError("voice note is too long")
                dst.mux(stream.encode(piece))
        for piece in resampler.resample(None):
            dst.mux(stream.encode(piece))
        dst.mux(stream.encode(None))
    return output.getvalue()


def image_data_url(raw: bytes) -> str:
    """Shrink a photo and return it as a base64 JPEG data URL."""
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(raw)) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((1024, 1024))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


def _ask(url: str, key: str, messages: list, temperature: float) -> str:
    r = requests.post(
        url,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={
            "model": os.environ.get("NVIDIA_MEDIA_MODEL", "").strip() or MEDIA_MODEL,
            "messages": messages,
            "max_tokens": 600,
            "temperature": temperature,
            "stream": False,
            "chat_template_kwargs": {"enable_thinking": False},
        },
        timeout=40,
    )
    r.raise_for_status()
    return (r.json()["choices"][0]["message"]["content"] or "").strip()


def transcribe(url: str, key: str, wav: bytes) -> str:
    audio = {"data": base64.b64encode(wav).decode(), "format": "wav"}
    return _ask(url, key, [{"role": "user", "content": [
        {"type": "input_audio", "input_audio": audio},
        {"type": "text", "text": "Transcribe the spoken words exactly. Reply with the transcript only."},
    ]}], 0)


def describe(url: str, key: str, system: str, image_url: str, question: str) -> str:
    return _ask(url, key, [
        {"role": "system", "content": system},
        {"role": "user", "content": [
            {"type": "text", "text": question or "The customer sent this photo. Respond helpfully."},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]},
    ], 0.3)
