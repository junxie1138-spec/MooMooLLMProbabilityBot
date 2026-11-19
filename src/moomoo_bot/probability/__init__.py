"""Probability-entry primitives for the v2 migration.

Pure/data-oriented unless a module says otherwise: nothing in this package
submits an order or calls the broker directly.
"""

from .brackets import BracketError, BracketManager, PROTECTION_WARNING
from .calibration import (FitScope, calibrate, day_clustered_bootstrap, drift_report,
                          fit_weight, independent_rows, objective_report, page_hinkley,
                          refit_due, reliability, select_rows, store_fit,
                          walk_forward_skill)
from .candidates import select_candidates, select_with_coverage
from .forecaster import (ForecastError, ForecastOutcome, ForecastRequest, ForecastRunner,
                         bar_features, build_context, recent_evidence)
from .geometry import (Geometry, GeometryError, build_geometry, cost_floor_violation,
                       multi_session_atr)
from .labels import (base_rate_snapshot, horizon_recommendation, label_forecast,
                     long_bracket_outcome, measure_horizons, select_windows,
                     window_measurements, write_horizon_report)
from .parser import forecast_is_tradeable, validate_forecast
from .policy import (PolicyDecision, bracket_ev, blend_probabilities, build_proposal,
                     competition_headroom, confidence_multiplier, entry_caps_report,
                     evaluate_policy, policy_metrics, record_policy, risk_percent,
                     size_entry)

__all__ = [
    "BracketError", "BracketManager", "FitScope", "ForecastError", "ForecastOutcome",
    "ForecastRequest", "ForecastRunner", "Geometry", "GeometryError",
    "PROTECTION_WARNING", "PolicyDecision", "bar_features", "base_rate_snapshot",
    "bracket_ev", "blend_probabilities", "build_context", "build_geometry",
    "build_proposal", "calibrate", "competition_headroom", "confidence_multiplier",
    "cost_floor_violation", "day_clustered_bootstrap", "drift_report",
    "entry_caps_report", "evaluate_policy", "fit_weight", "forecast_is_tradeable",
    "horizon_recommendation", "independent_rows", "label_forecast",
    "long_bracket_outcome", "measure_horizons", "multi_session_atr",
    "objective_report", "page_hinkley", "policy_metrics", "recent_evidence",
    "record_policy", "refit_due", "reliability", "risk_percent", "select_candidates",
    "select_rows", "select_with_coverage", "select_windows", "size_entry",
    "store_fit", "validate_forecast", "walk_forward_skill", "window_measurements",
    "write_horizon_report",
]

