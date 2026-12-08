"""HTTP, authorization, validation, and PII-boundary tests for /v1/admin/reporting/*."""

from datetime import datetime, timezone
from uuid import UUID

import httpx
import pytest
from assistant_rh_api.core.auth import AuthContext
from assistant_rh_api.core.models.auth import Delegation
from assistant_rh_api.core.models.reporting import QuestionExportPage, QuestionExportRow, ReportingSettings
from assistant_rh_api.core.reporting import ReportingService
from assistant_rh_api.handlers.app import create_app
from assistant_rh_api.handlers.auth import resolve_bearer

from apps.api.tests.auth_fakes import Clock, Signer, delegated_service, individual_context, service

pytestmark = pytest.mark.anyio
NOW = Clock().now()


class FakeReportingStore:
    def __init__(self) -> None:
        self.settings = ReportingSettings(grist_questions_sync_enabled=True, updated_at=NOW)
        self.calls: list[tuple] = []
        self.rows: tuple[QuestionExportRow, ...] = (
            QuestionExportRow(
                ts=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
                turn_id="a" * 32,
                session_id="conv-1",
                turn_index=0,
                user_group="@conversations",
                selected_ministry="matte",
                question="Congés annuels ?",
                answer="Réponse MATTE",
                theme="conges",
                rag_version="v3",
                chunk_selection_mode="llm_selector",
                dist_after_rerank={"MATTE": 2},
                total_time_ms=850,
                feedback_id=42,
                feedback_ts=datetime(2026, 12, 1, 10, 5, tzinfo=timezone.utc),
                feedback_stars=5,
                feedback_helpful=True,
                feedback_reasons_positive="Clair",
                feedback_reasons_negative="",
                feedback_comment="Très clair",
                feedback_beta_scope="",
                feedback_error_category="",
                feedback_ai_reason="",
            ),
        )
        self.truncated = False

    async def get_settings(self) -> ReportingSettings:
        return self.settings

    async def set_questions_sync_enabled(self, enabled: bool, actor_user_id: UUID, now: datetime) -> ReportingSettings:
        self.calls.append(("set", enabled, actor_user_id, now))
        self.settings = ReportingSettings(grist_questions_sync_enabled=enabled, updated_at=now)
        return self.settings

    async def export_questions(self, *, since=None, until=None, ministry=None, limit=50_000) -> QuestionExportPage:
        self.calls.append(("export", since, until, ministry, limit))
        return QuestionExportPage(rows=self.rows, truncated=self.truncated)


def admin_context() -> AuthContext:
    return AuthContext.delegated(
        Delegation(
            UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),
            (),
            None,
            datetime(2026, 9, 9, 10, 5, tzinfo=timezone.utc),
            "conv-admin-key",
            "",
            "jti-admin-token-123456",
            scopes=("reporting_admin",),
        )
    )


async def test_reporting_endpoints_reject_group_session_and_unscoped_delegation():
    store = FakeReportingStore()
    app = create_app(reporting_service=ReportingService(store, Clock()))

    # Group B4 session cannot access admin reporting.
    group_auth = (await service().login("beta", "password", "local")).context
    app.dependency_overrides[resolve_bearer] = lambda: group_auth
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/v1/admin/reporting/settings")).status_code == 403
        assert (await client.patch("/v1/admin/reporting/settings", json={"grist_questions_sync_enabled": False})).status_code == 403
        assert (await client.get("/v1/admin/reporting/export")).status_code == 403

    # Regular chat delegation (without reporting_admin scope) cannot access admin reporting.
    app.dependency_overrides[resolve_bearer] = lambda: individual_context()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/v1/admin/reporting/settings")).status_code == 403
        assert (await client.patch("/v1/admin/reporting/settings", json={"grist_questions_sync_enabled": False})).status_code == 403
        assert (await client.get("/v1/admin/reporting/export")).status_code == 403
    assert store.calls == []


async def test_reporting_endpoints_accept_signed_reporting_admin_delegation_and_reject_replay():
    store = FakeReportingStore()
    signer = Signer()
    auth_service = delegated_service(signer)
    app = create_app(auth_service=auth_service, reporting_service=ReportingService(store, Clock()))

    token = signer.sign(signer.claims(models=[], audit_session=..., scopes=["reporting_admin"]))
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res_get = await client.get("/v1/admin/reporting/settings", headers=headers)
        assert res_get.status_code == 200
        assert res_get.headers["cache-control"] == "no-store"
        assert res_get.json()["grist_questions_sync_enabled"] is True

        # Reusing the same signed token (same jti) must be rejected by replay protection.
        assert (await client.get("/v1/admin/reporting/settings", headers=headers)).status_code == 401

        patch_token = signer.sign(signer.claims(models=[], audit_session=..., scopes=["reporting_admin"]))
        res_patch = await client.patch(
            "/v1/admin/reporting/settings",
            json={"grist_questions_sync_enabled": False},
            headers={"Authorization": f"Bearer {patch_token}"},
        )
        assert res_patch.status_code == 200
        assert res_patch.json()["grist_questions_sync_enabled"] is False

        export_token = signer.sign(signer.claims(models=[], audit_session=..., scopes=["reporting_admin"]))
        res_export = await client.get(
            "/v1/admin/reporting/export",
            params={"since": "2026-12-01T00:00:00Z", "until": "2026-12-02T00:00:00Z", "ministry": "matte"},
            headers={"Authorization": f"Bearer {export_token}"},
        )
        assert res_export.status_code == 200
        payload = res_export.json()
        assert payload["count"] == 1
        assert payload["truncated"] is False
        row = payload["rows"][0]
        assert row["turn_id"] == "a" * 32
        assert row["feedback_stars"] == 5
        assert "author_user_id" not in row and "api_session_hash" not in row


async def test_reporting_endpoints_validate_inputs():
    store = FakeReportingStore()
    app = create_app(reporting_service=ReportingService(store, Clock()))
    app.dependency_overrides[resolve_bearer] = admin_context
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.patch("/v1/admin/reporting/settings", json={"grist_questions_sync_enabled": "false"})).status_code == 422
        assert (await client.patch("/v1/admin/reporting/settings", json={"grist_questions_sync_enabled": False, "extra": 1})).status_code == 422
        assert (await client.get("/v1/admin/reporting/export", params={"ministry": "unknown"})).status_code == 422
        assert (
            await client.get(
                "/v1/admin/reporting/export",
                params={"since": "2026-12-03T00:00:00Z", "until": "2026-12-01T00:00:00Z"},
            )
        ).status_code == 422
        assert (
            await client.get(
                "/v1/admin/reporting/export",
                params={"since": "2026-12-01T00:00:00", "until": "2026-12-02T00:00:00Z"},
            )
        ).status_code == 422
        assert (await client.get("/v1/admin/reporting/export", params={"limit": 10_001})).status_code == 422
        oversized = '{"grist_questions_sync_enabled": false, "pad": "' + ("x" * 20_000) + '"}'
        assert (
            await client.patch(
                "/v1/admin/reporting/settings",
                content=oversized,
                headers={"Content-Type": "application/json"},
            )
        ).status_code == 413
