"""Failures the ERP reports to callers."""

from __future__ import annotations


class ErpError(Exception):
    """Base class. ``status_code`` is the HTTP status used by the REST API."""

    status_code = 500


class NotFoundError(ErpError):
    """The record does not exist in this session."""

    status_code = 404


class IllegalStateError(ErpError):
    """The record exists, but its state does not allow the operation."""

    status_code = 409


class InvalidInputError(ErpError):
    """The arguments are malformed."""

    status_code = 422
