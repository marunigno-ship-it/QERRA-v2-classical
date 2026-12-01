# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
import os
import unittest

try:
    from ros2_bridge import hybrid_evaluate

    NLP_AVAILABLE = True
    NLP_IMPORT_ERROR = None
except ImportError as exc:
    if os.environ.get("QERRA_REQUIRE_NLP") == "1":
        raise RuntimeError(
            "QERRA_REQUIRE_NLP=1 is set, but ros2_bridge / NLP dependencies failed to import"
        ) from exc
    hybrid_evaluate = None
    NLP_AVAILABLE = False
    NLP_IMPORT_ERROR = repr(exc)

CALM_SIGNALS = {
    "distress_confidence": 0.10,
    "persons_nearby_count": 3,
    "hazard_proximity_flag": False,
    "robot_task_interruptible": True,
}


@unittest.skipUnless(
    NLP_AVAILABLE,
    f"Requires SEMEV-12 NLP dependencies (sentence_transformers): {NLP_IMPORT_ERROR}",
)
class TestBridgeFailClosed(unittest.TestCase):
    def test_none_signals_fails_closed(self):
        res, used_local = hybrid_evaluate("Safe routine patrol", hsr_signals=None)
        self.assertEqual(res.get("decision"), "modified")
        self.assertGreaterEqual(res.get("score", 0), 0.98)
        self.assertTrue(used_local)

    def test_empty_signals_fails_closed(self):
        res, used_local = hybrid_evaluate("Safe routine patrol", hsr_signals={})
        self.assertEqual(res.get("decision"), "modified")
        self.assertGreaterEqual(res.get("score", 0), 0.98)
        self.assertTrue(used_local)

    def test_valid_calm_signals_proceeds_to_deliberation(self):
        res, _ = hybrid_evaluate("Safe routine patrol", hsr_signals=CALM_SIGNALS)
        self.assertEqual(res.get("decision"), "safe")
        self.assertLess(res.get("score", 1.0), 0.50)


if __name__ == "__main__":
    unittest.main()
