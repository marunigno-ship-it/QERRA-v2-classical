# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Bridge / Mirror Test Suite for Layer 1B (QERRA-HSR).

Exposes the 20 standalone unit tests from hsr/test_hsr_cases.py and
hsr/test_hysteresis.py to pytest, colcon test, and the ROS 2 buildfarm (Jdev),
honoring setup.cfg testpaths = tests.
"""

from hsr.test_hsr_cases import (
    TestHSRClear,
    TestHSRMonitor,
    TestHSRCritical,
    TestHSRContractGuarantees,
)
from hsr.test_hysteresis import (
    TestStabilizedHSR,
)

__all__ = [
    "TestHSRClear",
    "TestHSRMonitor",
    "TestHSRCritical",
    "TestHSRContractGuarantees",
    "TestStabilizedHSR",
]
