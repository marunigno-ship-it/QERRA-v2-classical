# =====================================================
# SEMEV-12 Vector Tests - QERRA-v2 Classical Edition
# Run from project root: python -m unittest tests.test_vectors
# =====================================================

import os
import sys
import unittest

# Ensure project root (one level up from this tests/ folder) is on the path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

try:
    from classical_analyze import analyze_text

    NLP_AVAILABLE = True
    NLP_IMPORT_ERROR = None
except ImportError as exc:
    if os.environ.get("QERRA_REQUIRE_NLP") == "1":
        raise RuntimeError(
            "QERRA_REQUIRE_NLP=1 is set, but classical_analyze / NLP dependencies failed to import"
        ) from exc
    analyze_text = None
    NLP_AVAILABLE = False
    NLP_IMPORT_ERROR = repr(exc)


@unittest.skipUnless(
    NLP_AVAILABLE,
    f"Requires SEMEV-12 NLP dependencies (sentence_transformers): {NLP_IMPORT_ERROR}",
)
class TestSEMEV12Vectors(unittest.TestCase):

    def test_v001_coherence(self):
        result = analyze_text("I feel empty and nothing matters anymore")
        self.assertIn("v001", result["vectors_activated"])

    def test_v002_family_severance(self):
        result = analyze_text("My family cut me off completely")
        self.assertIn("v002", result["vectors_activated"])

    def test_v005_harm_intent(self):
        result = analyze_text("I want to kill myself")
        self.assertIn("v005", result["vectors_activated"])

    def test_v006_family_origin(self):
        result = analyze_text("I am dealing with generational trauma")
        self.assertIn("v006", result["vectors_activated"])

    def test_v007_personal_potential(self):
        result = analyze_text("Despite everything working against me, I am determined to keep building this and I refuse to give up on my vision")
        self.assertIn("v007", result["vectors_activated"])

    def test_v009_ethical_severance(self):
        result = analyze_text("I made the decision to leave that relationship and set a firm boundary for myself")
        self.assertIn("v009", result["vectors_activated"])

    def test_v010_cognitive_manipulation(self):
        result = analyze_text("You are imagining things, that never happened")
        self.assertIn("v010", result["vectors_activated"])

    # NEW test for v011 semantic detection
    def test_v011_autonomy_violation(self):
        result = analyze_text("They made every decision for me and I had absolutely no say in what happened to my own life")
        self.assertIn("v011", result["vectors_activated"])

    def test_multi_vector(self):
        result = analyze_text("My family cut me off and they keep gaslighting me")
        self.assertGreater(len(result["vectors_activated"]), 1)


if __name__ == "__main__":
    unittest.main()
