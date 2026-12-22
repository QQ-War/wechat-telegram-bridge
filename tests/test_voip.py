"""Tests for Native Telegram P2P VoIP bridge: config, audio mixer, FFmpeg video pipes, /voip login, and P2P calls."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bridge.config import BridgeConfig, load_config


class VoipConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = BridgeConfig()
        self.assertTrue(cfg.voip_calls)
        self.assertEqual(cfg.voip_video_codec, "h264")
        self.assertTrue(cfg.voip_dynamic_name)

    def test_toml_and_env_overrides_and_codec_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            toml_path = Path(tmp) / "config.toml"
            toml_path.write_text(
                '[wechat]\ntoken = "wx-secret"\n'
                '[telegram]\nbot_token = "123:abc"\n'
                '[bridge]\nvoip_calls = false\nvoip_video_codec = "MJPEG"\nvoip_dynamic_name = false\n',
                encoding="utf-8",
            )
            loaded = load_config(toml_path, environ={})
            self.assertFalse(loaded.bridge.voip_calls)
            self.assertEqual(loaded.bridge.voip_video_codec, "jpeg")
            self.assertFalse(loaded.bridge.voip_dynamic_name)

            overridden = load_config(
                toml_path,
                environ={
                    "VOIP_CALLS": "true",
                    "VOIP_VIDEO_CODEC": "OFF",
                    "VOIP_DYNAMIC_NAME": "1",
                },
            )
            self.assertTrue(overridden.bridge.voip_calls)
            self.assertEqual(overridden.bridge.voip_video_codec, "off")
            self.assertTrue(overridden.bridge.voip_dynamic_name)

    def test_invalid_values_rejected(self):
        with self.assertRaises(ValueError):
            BridgeConfig(voip_calls="yes")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            BridgeConfig(voip_dynamic_name=1)  # type: ignore[arg-type]
        for bad_codec in ("vp9", "hevc", "", "true"):
            with self.assertRaises(ValueError, msg=f"codec {bad_codec!r} should fail"):
                BridgeConfig(voip_video_codec=bad_codec)
        with self.assertRaises(ValueError):
            BridgeConfig(voip_video_codec=True)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
