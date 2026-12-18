"""Tests for structured JSON logging, context correlation, and sensitive data exclusion."""

import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import UUID, uuid7

import httpx
import pytest
import sqlalchemy as sa
import structlog
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.common.log import configure_logging, logger
from src.common.settings import Settings
from src.db.models import ModelVersion
from tests.conftest import PostgresTestSettings


def _test_settings(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> Settings:
    """Build isolated settings without reading the local .env file."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-password")
    return Settings(_env_file=None, **overrides)


def _parse_json_lines(raw_output: str) -> list[dict[str, object]]:
    """Parse non-empty stdout lines as single-line JSON log records."""
    records: list[dict[str, object]] = []
    for line in raw_output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        assert isinstance(parsed, dict)
        records.append(parsed)
    return records


def test_configure_logging_emits_single_line_json_with_sanitization(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Emit single-line UTC JSON on stdout with contextvars and sanitized exceptions/fields."""
    configure_logging(
        service="wcrs-test",
        environment="staging",
        build_version="1.2.3-test",
    )
    req_id = uuid7()
    sub_id = uuid7()

    structlog.contextvars.clear_contextvars()
    try:
        structlog.contextvars.bind_contextvars(request_id=req_id)
        logger.info("unit_event", submission_id=sub_id)
        try:
            raise RuntimeError("SECRET_EXCEPTION_MESSAGE_DO_NOT_LOG")
        except RuntimeError as exc:
            logger.error("unit_error", exc_info=exc)

        logger.warning(
            "unit_sensitive_guard",
            tax_id="B98765432",
            company_name="Secret Sentinel SL",
            annual_revenue="987654.32",
            requested_amount="123456.78",
            db_password="super-secret-password",
            payload={"raw": "secret-payload-value"},
        )
    finally:
        structlog.contextvars.clear_contextvars()

    logger.info("after_clear")

    captured = capsys.readouterr()
    assert captured.err == ""
    records = _parse_json_lines(captured.out)
    assert len(records) == 4

    first = records[0]
    assert first["event"] == "unit_event"
    assert first["level"] == "info"
    assert first["service"] == "wcrs-test"
    assert first["environment"] == "staging"
    assert first["build_version"] == "1.2.3-test"
    assert first["request_id"] == str(req_id)
    assert first["submission_id"] == str(sub_id)
    assert UUID(str(first["request_id"])).version == 7
    timestamp = str(first["timestamp"])
    assert timestamp.endswith(("Z", "+00:00"))

    err_rec = records[1]
    assert err_rec["event"] == "unit_error"
    assert err_rec["level"] == "error"
    assert err_rec["exception_type"] == "RuntimeError"
    assert "exc_info" not in err_rec

    after_clear = records[3]
    assert after_clear["event"] == "after_clear"
    assert "request_id" not in after_clear

    for forbidden in (
        "SECRET_EXCEPTION_MESSAGE_DO_NOT_LOG",
        "Traceback",
        "B98765432",
        "Secret Sentinel SL",
        "987654.32",
        "123456.78",
        "super-secret-password",
        "secret-payload-value",
        "UUID(",
    ):
        assert forbidden not in captured.out
        assert forbidden not in captured.err

    # Ensure configure_logging still writes to sys.stdout dynamically across capsys.
    assert sys.stdout is not None


@pytest.mark.anyio
async def test_http_request_logging_correlation_health_exclusion_and_concurrency(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Log one http_request_completed per non-health request with isolated concurrent context."""
    settings = _test_settings(
        monkeypatch,
        service_name="wcrs-api-test",
        environment="ci",
        build_version="2.0.0",
        db_port=1,
        db_pool_timeout=0.05,
    )
    app = create_app(settings)

    @app.get("/metrics")
    async def stub_metrics() -> dict[str, str]:
        return {"metrics": "ok"}

    @app.get("/_test/slow-echo/{item_id}")
    async def slow_echo(item_id: UUID, delay: float = 0.0) -> dict[str, str]:
        await asyncio.sleep(delay)
        logger.info("handler_progress")
        return {"item_id": str(item_id)}

    @app.get("/_test/boom")
    async def boom() -> None:
        raise RuntimeError("RAW_EXCEPTION_SECRET_SHOULD_NOT_APPEAR")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        capsys.readouterr()  # Drain startup logs.

        # Successful health checks and metrics scrapes must not emit http_request_completed.
        live = await client.get("/health/live")
        assert live.status_code == 200
        metrics = await client.get("/metrics")
        assert metrics.status_code == 200

        quiet_records = _parse_json_lines(capsys.readouterr().out)
        assert [r for r in quiet_records if r.get("event") == "http_request_completed"] == []

        # Failed readiness (503) MUST emit http_request_completed.
        ready_fail = await client.get("/health/ready")
        assert ready_fail.status_code == 503
        ready_records = _parse_json_lines(capsys.readouterr().out)
        ready_completed = [
            r for r in ready_records if r.get("event") == "http_request_completed"
        ]
        assert len(ready_completed) == 1
        assert ready_completed[0]["route"] == "/health/ready"
        assert ready_completed[0]["method"] == "GET"
        assert ready_completed[0]["status_code"] == 503
        assert ready_completed[0]["request_id"] == ready_fail.headers["X-Request-ID"]

        # Concurrent requests must keep distinct request_ids without context leakage.
        id_a, id_b = uuid7(), uuid7()
        resp_a, resp_b = await asyncio.gather(
            client.get(f"/_test/slow-echo/{id_a}?delay=0.03"),
            client.get(f"/_test/slow-echo/{id_b}?delay=0.01"),
        )
        assert resp_a.status_code == 200
        assert resp_b.status_code == 200
        req_a = resp_a.headers["X-Request-ID"]
        req_b = resp_b.headers["X-Request-ID"]
        assert req_a != req_b

        concurrent_records = _parse_json_lines(capsys.readouterr().out)
        completed = [
            r for r in concurrent_records if r.get("event") == "http_request_completed"
        ]
        progress = [
            r for r in concurrent_records if r.get("event") == "handler_progress"
        ]
        assert len(completed) == 2
        assert len(progress) == 2
        assert {r["request_id"] for r in completed} == {req_a, req_b}
        assert {r["request_id"] for r in progress} == {req_a, req_b}
        for rec in completed:
            assert rec["route"] == "/_test/slow-echo/{item_id}"
            assert rec["method"] == "GET"
            assert rec["status_code"] == 200
            assert isinstance(rec["duration_ms"], int | float)
            assert float(rec["duration_ms"]) >= 0
            assert rec["service"] == "wcrs-api-test"
            assert rec["environment"] == "ci"
            assert rec["build_version"] == "2.0.0"

        # Validation error, unmatched 404, and unhandled 500 must record error_code without leaks.
        bad_val = await client.post(
            "/api/v1/business/companies/lookup",
            json={"tax_id": "B98765432", "extra_secret": "BODY_SECRET_SENTINEL"},
        )
        assert bad_val.status_code == 422

        not_found = await client.get("/does-not-exist/B98765432")
        assert not_found.status_code == 404

        crash = await client.get("/_test/boom")
        assert crash.status_code == 500

        err_captured = capsys.readouterr()
        err_records = _parse_json_lines(err_captured.out)
        err_completed = [
            r for r in err_records if r.get("event") == "http_request_completed"
        ]
        assert len(err_completed) == 3

        by_req = {r["request_id"]: r for r in err_completed}
        assert by_req[bad_val.headers["X-Request-ID"]]["error_code"] == "VALIDATION_ERROR"
        assert by_req[bad_val.headers["X-Request-ID"]]["route"] == "/api/v1/business/companies/lookup"

        assert by_req[not_found.headers["X-Request-ID"]]["status_code"] == 404
        assert by_req[not_found.headers["X-Request-ID"]]["route"] == "unmatched"
        assert by_req[not_found.headers["X-Request-ID"]]["error_code"] == "NOT_FOUND"

        assert by_req[crash.headers["X-Request-ID"]]["status_code"] == 500
        assert by_req[crash.headers["X-Request-ID"]]["error_code"] == "INTERNAL_ERROR"

        unexpected = [r for r in err_records if r.get("event") == "unexpected_error"]
        assert len(unexpected) == 1
        assert unexpected[0]["level"] == "error"
        assert unexpected[0]["exception_type"] == "RuntimeError"
        assert unexpected[0]["request_id"] == crash.headers["X-Request-ID"]

        for leaked in (
            "RAW_EXCEPTION_SECRET_SHOULD_NOT_APPEAR",
            "BODY_SECRET_SENTINEL",
            "B98765432",
            "Traceback",
            "super-secret-password",
        ):
            assert leaked not in err_captured.out
            assert leaked not in err_captured.err

    # Contextvars must be cleared after requests complete.
    assert structlog.contextvars.get_contextvars() == {}


def _isolated_settings(url: sa.URL, **overrides: object) -> Settings:
    """Build isolated app settings from a disposable PostgreSQL URL."""
    assert url.host is not None
    assert url.port is not None
    assert url.database is not None
    assert url.username is not None
    assert url.password is not None
    return Settings(
        _env_file=None,
        db_host=url.host,
        db_port=url.port,
        db_name=url.database,
        db_user=url.username,
        db_password=SecretStr(url.password),
        **overrides,
    )


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_domain_logging_events_correlation_and_sensitive_exclusion(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify all spec domain events, request correlation, and zero sensitive leaks."""
    app = create_app(_isolated_settings(isolated_postgres_database))
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"
    all_output_chunks: list[str] = []

    def _drain_records() -> list[dict[str, object]]:
        captured = capsys.readouterr()
        all_output_chunks.append(captured.out)
        all_output_chunks.append(captured.err)
        return _parse_json_lines(captured.out)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        _drain_records()  # Drain startup logs.

        # 1. Register company & snapshots with distinct sentinel values to verify zero leaks.
        company_resp = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "B98765432",
                "name": "Sensitive Company Sentinel SL",
                "ine_community_code": "13",
                "nace_code": "K",
            },
        )
        assert company_resp.status_code == 201
        company_id = company_resp.json()["company_id"]

        valid_snap = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-01-01T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "annual_ebitda": "234567.89",
                "currency": "EUR",
            },
        )
        assert valid_snap.status_code == 201
        valid_snap_id = valid_snap.json()["snapshot_id"]

        zero_snap = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-02-01T00:00:00Z",
                "employees": 10,
                "annual_revenue": "0.00",
                "annual_ebitda": "-12345.67",
                "currency": "EUR",
            },
        )
        assert zero_snap.status_code == 201
        zero_snap_id = zero_snap.json()["snapshot_id"]
        _drain_records()

        # 2. Live scoring success -> scoring_submission_created + scoring_succeeded + http_request_completed.
        idem_success = str(uuid7())
        score_body = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-LOG-001",
            "company_id": company_id,
            "requested_amount": "111222.33",
            "currency": "EUR",
            "fast_review_required": False,
            "referred_by_partner_channel": False,
            "company_details_id": valid_snap_id,
        }
        create_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": idem_success},
            json=score_body,
        )
        assert create_resp.status_code == 201
        created_data = create_resp.json()
        req_create = create_resp.headers["X-Request-ID"]
        sub_id = created_data["submission_id"]
        res_id = created_data["result_id"]

        create_records = _drain_records()
        sub_created = [
            r for r in create_records if r.get("event") == "scoring_submission_created"
        ]
        scored_ok = [r for r in create_records if r.get("event") == "scoring_succeeded"]
        http_create = [
            r for r in create_records if r.get("event") == "http_request_completed"
        ]
        assert len(sub_created) == 1
        assert sub_created[0]["level"] == "info"
        assert sub_created[0]["request_id"] == req_create
        assert sub_created[0]["source_system"] == "legacy_crm"
        assert sub_created[0]["submission_id"] == sub_id

        assert len(scored_ok) == 1
        assert scored_ok[0]["level"] == "info"
        assert scored_ok[0]["request_id"] == req_create
        assert scored_ok[0]["source_system"] == "legacy_crm"
        assert scored_ok[0]["submission_id"] == sub_id
        assert scored_ok[0]["result_id"] == res_id
        assert scored_ok[0]["model_version"] == seeded_version_id
        assert UUID(str(scored_ok[0]["model_deployment_id"])).version == 7
        assert scored_ok[0]["risk_label"] == "low_risk"
        assert isinstance(scored_ok[0]["duration_ms"], int | float)

        assert len(http_create) == 1
        assert http_create[0]["level"] == "info"
        assert http_create[0]["request_id"] == req_create
        assert http_create[0]["route"] == "/api/v1/business/scoring-submissions"
        assert http_create[0]["status_code"] == 201
        assert http_create[0]["submission_id"] == sub_id
        assert http_create[0]["result_id"] == res_id

        # 3. Retry replay -> idempotency_replayed (new request_id, same submission_id & result_id).
        replay_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": idem_success},
            json=score_body,
        )
        assert replay_resp.status_code == 200
        req_replay = replay_resp.headers["X-Request-ID"]
        assert req_replay != req_create

        replay_records = _drain_records()
        replayed = [
            r for r in replay_records if r.get("event") == "idempotency_replayed"
        ]
        http_replay = [
            r for r in replay_records if r.get("event") == "http_request_completed"
        ]
        assert len(replayed) == 1
        assert replayed[0]["level"] == "info"
        assert replayed[0]["request_id"] == req_replay
        assert replayed[0]["submission_id"] == sub_id
        assert replayed[0]["result_id"] == res_id
        assert len(http_replay) == 1
        assert http_replay[0]["request_id"] == req_replay
        assert http_replay[0]["submission_id"] == sub_id
        assert http_replay[0]["result_id"] == res_id

        # 4. Idempotency conflict -> WARNING idempotency_conflict + http_request_completed(409).
        conflict_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": idem_success},
            json={**score_body, "requested_amount": "111222.99"},
        )
        assert conflict_resp.status_code == 409
        req_conflict = conflict_resp.headers["X-Request-ID"]

        conflict_records = _drain_records()
        conflicts = [
            r for r in conflict_records if r.get("event") == "idempotency_conflict"
        ]
        http_conflict = [
            r for r in conflict_records if r.get("event") == "http_request_completed"
        ]
        assert len(conflicts) == 1
        assert conflicts[0]["level"] == "warning"
        assert conflicts[0]["request_id"] == req_conflict
        assert conflicts[0]["source_system"] == "legacy_crm"
        assert conflicts[0]["submission_id"] == sub_id
        assert len(http_conflict) == 1
        assert http_conflict[0]["error_code"] == "IDEMPOTENCY_CONFLICT"
        assert http_conflict[0]["submission_id"] == sub_id

        # 5. Scoring failures -> ERROR scoring_failed with fast_review_required=True and False.
        for fast_flag in (True, False):
            fail_resp = await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json={
                    **score_body,
                    "external_application_id": f"APP-LOG-FAIL-{fast_flag}",
                    "fast_review_required": fast_flag,
                    "company_details_id": zero_snap_id,
                },
            )
            assert fail_resp.status_code == 422
            assert fail_resp.json()["error_code"] == "MODEL_INPUT_INVALID"
            req_fail = fail_resp.headers["X-Request-ID"]

            fail_records = _drain_records()
            failed = [r for r in fail_records if r.get("event") == "scoring_failed"]
            http_fail = [
                r for r in fail_records if r.get("event") == "http_request_completed"
            ]
            assert len(failed) == 1
            assert failed[0]["level"] == "error"
            assert failed[0]["request_id"] == req_fail
            assert failed[0]["source_system"] == "legacy_crm"
            assert UUID(str(failed[0]["submission_id"])).version == 7
            assert UUID(str(failed[0]["result_id"])).version == 7
            assert failed[0]["error_code"] == "MODEL_INPUT_INVALID"
            assert failed[0]["fast_review_required"] is fast_flag
            assert isinstance(failed[0]["duration_ms"], int | float)

            assert len(http_fail) == 1
            assert http_fail[0]["error_code"] == "MODEL_INPUT_INVALID"
            assert http_fail[0]["submission_id"] == failed[0]["submission_id"]
            assert http_fail[0]["result_id"] == failed[0]["result_id"]

        # 6. Model registration & deployment -> model_version_registered & model_deployed.
        active_dep = (
            await client.get("/api/v1/scoring/model-deployments/active")
        ).json()
        model_resp = await client.post(
            "/api/v1/scoring/models",
            json={"name": f"log-model-{uuid7()}", "family": "heuristic"},
        )
        assert model_resp.status_code == 201
        model_id = model_resp.json()["model_id"]

        ver_resp = await client.post(
            "/api/v1/scoring/model-versions",
            json={
                "model_id": model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": "0.0.1",
                "params": {
                    "revenue_per_employee_floor": "45000",
                    "requested_to_revenue_ceiling": "0.18",
                },
            },
        )
        assert ver_resp.status_code == 201
        ver_id = ver_resp.json()["version_id"]

        dep_resp = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": ver_id,
                "expected_active_deployment_id": active_dep["deployment_id"],
            },
        )
        assert dep_resp.status_code == 201
        dep_id = dep_resp.json()["deployment_id"]

        reg_dep_records = _drain_records()
        ver_events = [
            r for r in reg_dep_records if r.get("event") == "model_version_registered"
        ]
        dep_events = [r for r in reg_dep_records if r.get("event") == "model_deployed"]
        assert len(ver_events) == 1
        assert ver_events[0]["level"] == "info"
        assert ver_events[0]["model_id"] == model_id
        assert ver_events[0]["model_version"] == ver_id
        assert ver_events[0]["request_id"] == ver_resp.headers["X-Request-ID"]

        assert len(dep_events) == 1
        assert dep_events[0]["level"] == "info"
        assert dep_events[0]["model_version"] == ver_id
        assert dep_events[0]["deployment_id"] == dep_id
        assert dep_events[0]["request_id"] == dep_resp.headers["X-Request-ID"]

    # 7. Model loading failure on startup -> ERROR model_loading_failed.
    assert postgres_test_settings.migrator_password is not None
    migrator_url = isolated_postgres_database.set(
        username="wcrs_migrator",
        password=postgres_test_settings.migrator_password.get_secret_value(),
    )
    migrator_engine = create_async_engine(migrator_url)
    try:
        async with migrator_engine.begin() as conn:
            await conn.execute(
                sa.update(ModelVersion)
                .where(ModelVersion.version == UUID(ver_id))
                .values(artifact_hash=b"\x00" * 32)
            )
    finally:
        await migrator_engine.dispose()

    _drain_records()
    broken_app = create_app(_isolated_settings(isolated_postgres_database))
    async with broken_app.router.lifespan_context(broken_app):
        pass

    startup_records = _drain_records()
    load_failed = [
        r for r in startup_records if r.get("event") == "model_loading_failed"
    ]
    assert len(load_failed) == 1
    assert load_failed[0]["level"] == "error"
    assert load_failed[0]["error_code"] == "MODEL_INTEGRITY_CHECK_FAILED"

    # Assert sensitive values never appeared in any captured stdout/stderr during this run.
    all_output = "".join(all_output_chunks)
    for forbidden in (
        "B98765432",
        "Sensitive Company Sentinel SL",
        "1500000.00",
        "234567.89",
        "111222.33",
        "111222.99",
        "-12345.67",
        isolated_postgres_database.password or "",
    ):
        if forbidden:
            assert forbidden not in all_output


def test_granian_access_logs_disabled_across_entrypoint_and_containers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disable Granian access logs in __main__, Dockerfile, and compose.yaml to avoid duplicate logs."""
    import src.api.__main__ as api_main

    captured_kwargs: dict[str, object] = {}

    class FakeGranian:
        def __init__(self, target: str, **kwargs: object) -> None:
            captured_kwargs["target"] = target
            captured_kwargs.update(kwargs)

        def serve(self) -> None:
            return None

    monkeypatch.setenv("DB_PASSWORD", "super-secret-password")
    monkeypatch.setattr(api_main, "Granian", FakeGranian)
    api_main.main()

    assert captured_kwargs["log_access"] is False

    repo_root = Path(__file__).resolve().parents[1]
    dockerfile_text = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    compose_text = (repo_root / "compose.yaml").read_text(encoding="utf-8")
    assert "--no-access-log" in dockerfile_text
    assert "--no-access-log" in compose_text
