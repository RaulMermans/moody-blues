"""Composable scenario validation, coverage tracking, procedural generation, and world execution.

All scenario generation here is deterministic, seeded, and non-LLM. Generated specs are validated
before execution and never modify or bypass the independent Truth Oracle or Protocol Oracle.
"""

from __future__ import annotations

from moody_blues.scenarios.coverage import CoverageReport, ScenarioCoverageTracker, semantic_key
from moody_blues.scenarios.generator import (
    GENERATOR_ID,
    GENERATOR_VERSION,
    GeneratedSuite,
    GenerationStrategy,
    GeneratorConfig,
    generate_scenarios,
)
from moody_blues.scenarios.validator import (
    ScenarioValidationError,
    ScenarioValidationReport,
    ValidationIssue,
    validate_scenario_spec,
)

__all__ = [
    "GENERATOR_ID",
    "GENERATOR_VERSION",
    "CoverageReport",
    "GeneratedSuite",
    "GenerationStrategy",
    "GeneratorConfig",
    "ScenarioCoverageTracker",
    "ScenarioValidationError",
    "ScenarioValidationReport",
    "ValidationIssue",
    "generate_scenarios",
    "semantic_key",
    "validate_scenario_spec",
]
