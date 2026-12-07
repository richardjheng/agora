"""Antigravity 模型目錄回歸測試。"""

import unittest
from unittest.mock import patch

from agoralib import models, quota


class TestAntigravityCatalog(unittest.TestCase):
    def test_catalog_does_not_guess_default_from_first_model_or_old_quota(self):
        with patch.object(models, "find_agy", return_value="mock-agy"), \
                patch.object(models, "_run", return_value="gemini-4-neon-high\tGemini 4 Neon (High)\n") as run, \
                patch.object(quota, "_read_json", return_value={"default_model": "claude-opus-5-5-high"}) as read:
            catalog = models.antigravity_catalog()
        run.assert_called_once_with(["mock-agy", "models"])
        read.assert_not_called()
        self.assertEqual(catalog["models"], [{"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"}])
        self.assertEqual(catalog["default"], {"model": None, "effort": None})
