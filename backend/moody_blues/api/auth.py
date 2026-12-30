"""Operator and least-privilege campaign reader access (server-to-server Bearer tokens).

A full enterprise identity platform is out of scope. What matters is fail-closed default access:
- With no ``operator_token`` configured, every operator route answers 403.
- With no ``operator_token`` or ``campaign_reader_token`` configured, private campaign evidence
  is inaccessible; only explicitly approved public demo evidence is readable without credentials.
- ``campaign_reader_token`` grants read-only campaign access (optionally scoped to a campaign ID
  allowlist) and can NEVER invoke operator routes or mutate state.
- Browser clients never see tokens because only server-side Next.js handlers attach them.
"""

from __future__ import annotations

import hmac
import time
from collections import deque
from threading import Lock
from typing import Literal

from fastapi import Request

from moody_blues.config import Settings
from moody_blues.contracts.common import ErrorCategory, MoodyBluesError

MAX_FAILURES = 10
WINDOW_SECONDS = 60.0
_BEARER = "bearer "

CampaignAccessRole = Literal["public_demo", "campaign_reader", "operator"]


class OperatorGate:
    def __init__(self, settings: Settings) -> None:
        token = settings.operator_token.get_secret_value() if settings.operator_token else ""
        self._token = token.encode("utf-8")
        self._failures: deque[float] = deque()
        self._lock = Lock()

    @property
    def configured(self) -> bool:
        return bool(self._token)

    def _presented(self, request: Request) -> bytes | None:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith(_BEARER):
            return None
        return header[len(_BEARER) :].encode("utf-8")

    def _throttled(self, now: float) -> bool:
        while self._failures and now - self._failures[0] > WINDOW_SECONDS:
            self._failures.popleft()
        return len(self._failures) >= MAX_FAILURES

    def is_operator(self, request: Request) -> bool:
        """For public routes that show more to an operator. Never raises, never counts a miss."""
        presented = self._presented(request)
        return (
            self.configured
            and presented is not None
            and hmac.compare_digest(presented, self._token)
        )

    def require(self, request: Request) -> None:
        if not self.configured:
            raise MoodyBluesError(ErrorCategory.FORBIDDEN, "operator access is not enabled")
        now = time.monotonic()
        with self._lock:
            if self._throttled(now):
                raise MoodyBluesError(ErrorCategory.RATE_LIMITED, "too many failed attempts")
            if self.is_operator(request):
                return
            self._failures.append(now)
        raise MoodyBluesError(ErrorCategory.UNAUTHORIZED, "operator token required")


class CampaignAccessGate:
    """Explicit fail-closed authorization for campaign read endpoints (Sprint 30 §3.3).

    Roles:
    - ``public_demo``: unauthenticated callers; may read ONLY explicitly approved public demo
      campaigns from ``public_campaigns_dir``.
    - ``campaign_reader``: external read-only consumer presenting ``campaign_reader_token``;
      may read public demos plus private campaigns permitted by ``campaign_reader_scopes``.
    - ``operator``: operator presenting ``operator_token``; may read public demos and all private
      campaigns.
    """

    def __init__(self, settings: Settings) -> None:
        op_token = settings.operator_token.get_secret_value() if settings.operator_token else ""
        rd_token = (
            settings.campaign_reader_token.get_secret_value()
            if settings.campaign_reader_token
            else ""
        )
        self._operator_token = op_token.encode("utf-8")
        self._reader_token = rd_token.encode("utf-8")
        self._reader_scopes: frozenset[str] = frozenset(settings.campaign_reader_scopes)
        self._failures: deque[float] = deque()
        self._lock = Lock()

    @property
    def private_access_configured(self) -> bool:
        return bool(self._operator_token or self._reader_token)

    def _presented(self, request: Request) -> bytes | None:
        header = request.headers.get("authorization", "")
        if not header:
            return None
        if not header.lower().startswith(_BEARER):
            return b""  # Non-bearer Authorization header is treated as invalid credentials.
        return header[len(_BEARER) :].encode("utf-8")

    def _throttled(self, now: float) -> bool:
        while self._failures and now - self._failures[0] > WINDOW_SECONDS:
            self._failures.popleft()
        return len(self._failures) >= MAX_FAILURES

    def resolve_role(self, request: Request) -> CampaignAccessRole:
        """Resolve the caller's role. Invalid presented credentials always fail closed (401)."""
        presented = self._presented(request)
        if presented is None:
            return "public_demo"
        now = time.monotonic()
        with self._lock:
            if self._throttled(now):
                raise MoodyBluesError(ErrorCategory.RATE_LIMITED, "too many failed attempts")
            if self._operator_token and hmac.compare_digest(presented, self._operator_token):
                return "operator"
            if self._reader_token and hmac.compare_digest(presented, self._reader_token):
                return "campaign_reader"
            self._failures.append(now)
        raise MoodyBluesError(
            ErrorCategory.UNAUTHORIZED,
            "invalid campaign authorization token",
        )

    def can_access_private_campaign(self, role: CampaignAccessRole, campaign_id: str) -> bool:
        if role == "operator":
            return True
        if role == "campaign_reader":
            return not self._reader_scopes or campaign_id in self._reader_scopes
        return False

    def require_private_access(self, role: CampaignAccessRole, campaign_id: str | None) -> None:
        """Fail closed when private campaign access is attempted without valid authorization."""
        if role == "operator":
            return
        if role == "campaign_reader":
            if campaign_id is None or self.can_access_private_campaign(role, campaign_id):
                return
            raise MoodyBluesError(
                ErrorCategory.FORBIDDEN,
                f"read-only credential is not scoped for campaign {campaign_id!r}",
            )
        if not self.private_access_configured:
            raise MoodyBluesError(
                ErrorCategory.FORBIDDEN,
                "private campaign access is not enabled (no reader or operator token configured)",
            )
        raise MoodyBluesError(
            ErrorCategory.UNAUTHORIZED,
            "authorization required to access private campaign evidence",
        )
