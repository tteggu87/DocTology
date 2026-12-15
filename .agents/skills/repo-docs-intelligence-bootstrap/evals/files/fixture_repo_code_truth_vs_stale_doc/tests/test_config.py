import unittest

from src.config import Config


class ConfigTests(unittest.TestCase):
    def test_default_port(self) -> None:
        self.assertEqual(Config().port, 8080)

    def test_strict_mode_is_enabled_by_default(self) -> None:
        self.assertIs(Config().strict_mode, True)
