"""应用状态与统一业务门面。"""

from __future__ import annotations

from goh_mm.application.facade import (
    FacadeError,
    FacadeProfileError,
    FacadeSafetyError,
    FacadeValidationError,
    StaleStateError,
    WorkbenchFacade,
)
from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    ActiveValidation,
    CatalogueState,
    ConflictState,
    ConflictSummary,
    DependencyPlan,
    IndexState,
    RefreshResult,
    SaveOrderDraftResult,
    SnapshotPreview,
    ValidationIssue,
    WorkbenchDiagnostic,
    WorkbenchState,
)

__all__ = [
    "ActiveEntry",
    "ActiveState",
    "ActiveValidation",
    "CatalogueState",
    "ConflictState",
    "ConflictSummary",
    "DependencyPlan",
    "FacadeError",
    "FacadeProfileError",
    "FacadeSafetyError",
    "FacadeValidationError",
    "IndexState",
    "RefreshResult",
    "SaveOrderDraftResult",
    "SnapshotPreview",
    "StaleStateError",
    "ValidationIssue",
    "WorkbenchDiagnostic",
    "WorkbenchFacade",
    "WorkbenchState",
]
