import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import av  # noqa: E402
from PIL import Image  # noqa: E402

import core  # noqa: E402
import media  # noqa: E402


def voice_note() -> bytes:
    out = io.BytesIO()
    with av.open(out, "w", format="ogg") as dst:
        stream = dst.add_stream("libopus", rate=48000, layout="mono")
        frame = av.AudioFrame(format="s16", layout="mono", samples=48000)
        frame.planes[0].update(bytes(frame.planes[0].buffer_size))
        frame.sample_rate = 48000
        for packet in stream.encode(frame):
            dst.mux(packet)
        for packet in stream.encode(None):
            dst.mux(packet)
    return out.getvalue()


class MediaTests(unittest.TestCase):
    def test_extracts_common_shapes(self):
        nested = {"data": {"from": "91", "type": "audio", "media": {"url": "https://x/a.ogg"}}}
        self.assertEqual(media.extract_media(nested)["kind"], "audio")
        flat = {"from": "91", "image": {"mediaUrl": "https://x/a.jpg", "caption": "hi"}}
        self.assertEqual(media.extract_media(flat)["caption"], "hi")
        self.assertIsNone(media.extract_media({"from": "91", "message": "hello"}))

    def test_voice_note_converts_to_wav(self):
        self.assertEqual(media.to_wav(voice_note())[:4], b"RIFF")

    def test_image_is_converted(self):
        out = io.BytesIO()
        Image.new("RGB", (2000, 1000), "red").save(out, "PNG")
        self.assertTrue(media.image_data_url(out.getvalue()).startswith("data:image/jpeg;base64,"))

    def test_private_addresses_are_refused(self):
        with self.assertRaises(ValueError):
            media._check_url("https://127.0.0.1/a", "https://wagate.opendrap.website/v1")

    def test_voice_and_photo_replies(self):
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "nvapi-test"}), \
                mock.patch.object(media, "load_bytes", return_value=b"x"), \
                mock.patch.object(media, "to_wav", return_value=b"x"), \
                mock.patch.object(media, "image_data_url", return_value="data:x"), \
                mock.patch.object(media, "transcribe", return_value="what are your skills"), \
                mock.patch.object(media, "describe", return_value="Nice photo!"):
            text, result = core.media_reply("9100", {"kind": "audio", "url": "u"})
            self.assertEqual((text, result), ("what are your skills", None))
            _, result = core.media_reply("9100", {"kind": "image", "url": "u"})
            self.assertIn("Nice photo!", json.dumps(result))

    def test_failure_asks_to_type(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(core, "GROQ_API_KEY", ""):
            _, result = core.media_reply("9101", {"kind": "audio", "url": "u"})
        self.assertIn("type your message", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
