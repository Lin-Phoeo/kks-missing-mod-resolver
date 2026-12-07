import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kks_missing_mod_resolver.transfer_progress import TransferProgress


class TransferProgressTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.meter = TransferProgress(clock=lambda: self.now)

    def test_resume_baseline_not_included_in_speed(self):
        first = self.meter.format("下载A", 8 * 1024**2, 10 * 1024**2)
        self.assertNotIn("/s", first)
        self.now = 2
        value = self.meter.format("下载A", 9 * 1024**2, 10 * 1024**2)
        self.assertIn("512.0 KiB/s", value)
        self.assertIn("当前文件约剩 2秒", value)

    def test_unknown_length_has_no_eta(self):
        self.meter.format("下载A", 0, 0)
        self.now = 1
        value = self.meter.format("下载A", 1024, 0)
        self.assertIn("已读取 1.0 KiB", value)
        self.assertIn("1.0 KiB/s", value)
        self.assertNotIn("剩", value)

    def test_new_file_or_restart_resets_measurement(self):
        self.meter.format("下载A", 1000, 3000)
        self.now = 1
        self.assertNotIn("/s", self.meter.format("下载B", 2000, 3000))
        self.now = 2
        self.assertNotIn("/s", self.meter.format("下载B", 0, 3000))
        self.now = 3
        value = self.meter.format("下载B", 3000, 3000)
        self.assertIn("/s", value)
        self.assertNotIn("剩", value)
