"""Check ONNX pooling against the original Python scalar contract."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from studio.core.retrieval import WikiBootstrapBinding

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(importlib.util.find_spec("numpy"), "NumPy is optional")
class OnnxPoolingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import numpy as np
        cls.np = np
        cls.mod = WikiBootstrapBinding._load_module(ROOT)

    def pool(self, output, masks, *, mode="attention_mask_mean", scalar=False):
        provider = self.mod.OnnxSemanticProvider(Path("model"), Path("tokenizer"), pooling=mode)
        self.addCleanup(provider.close)
        provider._numpy = self.np
        provider._session = Mock()
        provider._session.get_inputs.return_value = [SimpleNamespace(name="input_ids")]
        if scalar:
            # A runtime adapter without native NumPy tensors uses the scalar fallback.
            output = SimpleNamespace(ndim=output.ndim, shape=output.shape, tolist=output.tolist)
        provider._session.run.return_value = [output]
        encodings = [
            SimpleNamespace(ids=list(range(len(mask))), attention_mask=mask, type_ids=[])
            for mask in masks
        ]
        return provider._infer_batch(encodings, len(masks[0]))

    def test_float_tensors_match_scalar_pooling_and_packed_vectors(self):
        masks = [[0, 1, 1, 1, 1], [1, 0, 1, 1, 0], [1, 1, 1]]
        values = self.np.random.default_rng(211).normal(size=(3, 5, 16))
        for dtype in ("float16", "float32", "float64"):
            for mode in ("attention_mask_mean", "cls"):
                with self.subTest(dtype=dtype, mode=mode):
                    output = values.astype(dtype)
                    actual = self.pool(output, masks, mode=mode)
                    expected = self.pool(output, masks, mode=mode, scalar=True)
                    self.assertEqual(actual, expected)
                    for a, b in zip(actual, expected):
                        self.assertEqual(self.mod.pack_vector(self.mod.normalize_vector(a)),
                                         self.mod.pack_vector(self.mod.normalize_vector(b)))

    def test_extreme_cancellation_retains_python_sum_semantics(self):
        output = self.np.array([[[1e28, 0], [1, 2], [-1e28, 3]]], dtype="float32")
        masks = [[1, 1, 1]]
        self.assertEqual(self.pool(output, masks), self.pool(output, masks, scalar=True))

    def test_wrong_width_and_empty_attention_do_not_broadcast(self):
        output = self.np.ones((1, 3, 5), dtype="float32")
        with self.assertRaisesRegex(self.mod.SemanticLaneUnavailable, "widths differ"):
            self.pool(output, [[1]])
        with self.assertRaisesRegex(self.mod.SemanticLaneUnavailable, "attended token"):
            self.pool(output, [[0, 0, 0]], mode="cls")
        self.assertEqual(self.pool(output, [[0, 0, 0]]), [[0.] * 5])

    def test_prepooled_embeddings_are_not_masked_twice(self):
        output = self.np.array([[1., 2.], [3., 4.]], dtype="float32")
        self.assertEqual(self.pool(output, [[0, 1, 0], [1, 1, 0]]), output.tolist())
