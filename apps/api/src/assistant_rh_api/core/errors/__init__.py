"""Stable public error imports; domain modules define each class exactly once."""

from assistant_rh_api.core.errors.access import (
    AdminForbidden,
    InvalidCredentials,
    LoginRateLimited,
    MinistryConfigurationError,
    MinistryForbidden,
    ModelNotFound,
    ReportingQueryInvalid,
)
from assistant_rh_api.core.errors.base import ApplicationError
from assistant_rh_api.core.errors.feedback import FeedbackInvalid, FeedbackNotFound, IndividualIdentityRequired
from assistant_rh_api.core.errors.inference import InferenceFailure
from assistant_rh_api.core.errors.rag import ClassificationFailure, RAGConfigurationError
from assistant_rh_api.core.errors.storage import DatabaseConfigurationError, DatabaseConflict, DatabaseFailure, DatabaseUnavailable

__all__ = [
    "AdminForbidden",
    "ApplicationError",
    "ClassificationFailure",
    "DatabaseConfigurationError",
    "DatabaseConflict",
    "DatabaseFailure",
    "DatabaseUnavailable",
    "FeedbackInvalid",
    "FeedbackNotFound",
    "IndividualIdentityRequired",
    "InferenceFailure",
    "InvalidCredentials",
    "LoginRateLimited",
    "MinistryConfigurationError",
    "MinistryForbidden",
    "ModelNotFound",
    "RAGConfigurationError",
    "ReportingQueryInvalid",
]
