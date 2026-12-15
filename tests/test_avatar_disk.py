import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge.webapp.avatar_cache import AvatarDiskCache


class AvatarDiskTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "avatars"
        self.cache = AvatarDiskCache(self.path, 1)

    def test_restart_and_expiry(self):
        key = self.cache.key("account", "user")
        other = self.cache.key("other", "user")
        with patch("bridge.webapp.avatar_cache.time.time", return_value=1000):
            self.cache.put(key, b"image", "image/jpeg", 100)
            self.cache.put("missing", None, None, 50)
        reopened = AvatarDiskCache(self.path, 1)
        with patch("bridge.webapp.avatar_cache.time.time", return_value=1040):
            self.assertEqual(reopened.get(key), (b"image", "image/jpeg", 1100))
            self.assertIsNone(reopened.get(other))
            self.assertEqual(reopened.get("missing"), (None, None, 1050))
        with patch("bridge.webapp.avatar_cache.time.time", return_value=1051):
            self.assertIsNone(reopened.get("missing"))
        with patch("bridge.webapp.avatar_cache.time.time", return_value=1101):
            self.assertIsNone(reopened.get(key))

    def test_capacity_and_recent_access(self):
        for i in range(45):
            self.cache.put(str(i), b"x" * 40000, "image/jpeg", 600)
            self.assertIsNotNone(self.cache.get("0"))
            self.assertLessEqual(self.cache.path.stat().st_size, 1024 * 1024)
        self.assertIsNone(self.cache.get("1"))
        self.assertIsNotNone(self.cache.get("44"))

    def test_disk_unavailable(self):
        self.path.touch()
        with self.assertLogs("bridge.webapp.avatar_cache", "WARNING"):
            self.assertIsNone(self.cache.get("unknown"))
        self.cache.put("unknown", b"x", "image/jpeg", 60)
