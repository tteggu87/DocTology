import unittest

from src.math_utils import clamp_percent


class ClampPercentTests(unittest.TestCase):
    def test_clamps_negative_value_to_zero(self) -> None:
        self.assertEqual(clamp_percent(-1), 0)

    def test_preserves_interior_value(self) -> None:
        self.assertEqual(clamp_percent(42), 42)
