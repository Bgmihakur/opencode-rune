"""ATH-ELIA-ECON-01 inference telemetry, pricing registry, economics simulator and analysis."""
from __future__ import annotations

from pathlib import Path

ECON_SCHEMA_VERSION = "athelia.econ.v1"
ANALYSIS_SCHEMA = "athelia.econ.analysis.v1"
REQUEST_SCHEMA = "athelia.econ.request_telemetry.v1"
TOOL_SCHEMA = "athelia.econ.tool_telemetry.v1"
TASK_SCHEMA = "athelia.econ.task_telemetry.v1"
SIM_SCHEMA = "athelia.econ.simulation.v1"

ECON_DATA_ROOT = Path(__file__).resolve().parents[2] / "economics"
LAB_MOCK_REGISTRY_PATH = ECON_DATA_ROOT / "pricing" / "lab-mock-synthetic-v1.json"
SYNTHETIC_TEST_REGISTRY_PATH = ECON_DATA_ROOT / "pricing" / "synthetic-test-v1.json"
SYNTHETIC_SCENARIO_PATH = ECON_DATA_ROOT / "scenarios" / "synthetic-subscription-scenarios-v1.json"
