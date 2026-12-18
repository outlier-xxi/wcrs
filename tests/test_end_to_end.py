"""End-to-end HTTP workflow verification against PostgreSQL 18 and documentation checks."""

import asyncio
import json
import os
import re
from pathlib import Path
from uuid import UUID, uuid7

import httpx
import pytest
import sqlalchemy as sa
from prometheus_client.parser import text_string_to_metric_families
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.common.settings import Settings
from src.db.models import Model, ModelDeployment, ModelVersion
from tests.conftest import PostgresTestSettings

REPO_ROOT = Path(__file__).resolve().parent.parent
SEEDED_MODEL_VERSION_ID = "01a28607-4fe5-7155-bc94-3bc911114feb"
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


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


def _parse_metrics(body: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    """Parse Prometheus text exposition into metric_name -> [(labels, value)]."""
    parsed: dict[str, list[tuple[dict[str, str], float]]] = {}
    for family in text_string_to_metric_families(body):
        for sample in family.samples:
            parsed.setdefault(sample.name, []).append((dict(sample.labels), sample.value))
    return parsed


def _sample_value(
    metrics: dict[str, list[tuple[dict[str, str], float]]],
    name: str,
    **labels: str,
) -> float:
    """Return the sample value matching exact labels or 0.0 when absent."""
    for sample_labels, value in metrics.get(name, []):
        if sample_labels == labels:
            return value
    return 0.0


def _parse_json_lines(raw_output: str) -> list[dict[str, object]]:
    """Parse single-line JSON log records emitted on stdout."""
    records: list[dict[str, object]] = []
    for line in raw_output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        assert isinstance(parsed, dict)
        records.append(parsed)
    return records


def test_documentation_links_diagrams_and_required_coverage() -> None:
    """Verify operational, build, observability, and design docs follow repo conventions."""
    docs_to_check = [
        REPO_ROOT / "docs/operations.md",
        REPO_ROOT / "docs/build.md",
        REPO_ROOT / "docs/observability.md",
        REPO_ROOT / "DESIGN.md",
    ]
    for doc_path in docs_to_check:
        assert doc_path.is_file(), f"Missing documentation file: {doc_path}"
        content = doc_path.read_text(encoding="utf-8")
        assert "/home/" not in content
        for raw_target in _MARKDOWN_LINK_RE.findall(content):
            if raw_target.startswith(("http://", "https://", "#")):
                continue
            target_path = raw_target.split("#", 1)[0]
            if not target_path:
                continue
            resolved = (doc_path.parent / target_path).resolve()
            assert resolved.exists(), f"Broken relative link {raw_target} in {doc_path}"

    ops = (REPO_ROOT / "docs/operations.md").read_text(encoding="utf-8")
    assert "```mermaid" in ops
    for required_term in (
        "ECS on Fargate",
        "Amazon RDS for PostgreSQL",
        "ADOT",
        "Amazon Managed Service for Prometheus",
        "FireLens",
        "CloudWatch Logs",
        "Amazon Managed Grafana",
        "source_system",
        "access control",
        "/health/ready",
        "1.0",
        "2.0",
        "5.0",
        "drift",
    ):
        assert required_term in ops, f"docs/operations.md missing {required_term!r}"

    build = (REPO_ROOT / "docs/build.md").read_text(encoding="utf-8")
    assert "operations.md" in build
    assert "observability.md" in build
    assert "../DESIGN.md" in build
    assert "../compose.yaml" in build

    obs = (REPO_ROOT / "docs/observability.md").read_text(encoding="utf-8")
    assert "operations.md" in obs

    design = (REPO_ROOT / "DESIGN.md").read_text(encoding="utf-8")
    assert "```mermaid" in design
    for link_fragment in (
        "docs/build.md",
        "docs/operations.md",
        "docs/observability.md",
        "GLOSSARY.md",
        "docs/agents/tasks/service-api/spec.md",
    ):
        assert link_fragment in design, f"DESIGN.md missing link to {link_fragment}"
    assert "drift" in design.lower()


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for end-to-end HTTP integration tests",
)
@pytest.mark.anyio
async def test_end_to_end_http_workflow_observability_and_recovery(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise the complete HTTP lifecycle, metrics, logs, history immutability, and recovery."""
    app = create_app(
        _isolated_settings(isolated_postgres_database, model_recovery_interval=0.05)
    )
    all_stdout: list[str] = []

    def _drain_logs() -> list[dict[str, object]]:
        captured = capsys.readouterr()
        assert captured.err == ""
        all_stdout.append(captured.out)
        return _parse_json_lines(captured.out)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        _drain_logs()

        # 1. Operational probes & baseline active deployment.
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 200

        dep1_resp = await client.get("/api/v1/scoring/model-deployments/active")
        assert dep1_resp.status_code == 200
        dep1 = dep1_resp.json()
        dep1_id = dep1["deployment_id"]
        assert dep1["model_version"] == SEEDED_MODEL_VERSION_ID

        baseline_metrics = _parse_metrics((await client.get("/metrics")).text)
        assert baseline_metrics.get("wcrs_active_model_info") == [
            ({"model_version": SEEDED_MODEL_VERSION_ID, "deployment_id": dep1_id}, 1.0)
        ]

        # 2. Register Company and append two Company details snapshots.
        company_resp = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "b12345678",
                "name": "EndToEnd Logistics SL",
                "incorporation_date": "2018-04-10",
                "ine_community_code": "13",
                "nace_code": "K",
            },
        )
        assert company_resp.status_code == 201
        company = company_resp.json()
        company_id = company["company_id"]
        assert company["tax_id"] == "B12345678"

        snap1_resp = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "annual_ebitda": "215000.00",
                "currency": "EUR",
            },
        )
        assert snap1_resp.status_code == 201
        snap1_id = snap1_resp.json()["snapshot_id"]

        # 3. Live scoring submission (201) -> low_risk under seeded 20% ceiling.
        key1 = str(uuid7())
        sub1_body = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-E2E-001",
            "company_id": company_id,
            "requested_amount": "250000.00",
            "currency": "EUR",
            "fast_review_required": False,
            "referred_by_partner_channel": False,
        }
        sub1_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key1},
            json=sub1_body,
        )
        assert sub1_resp.status_code == 201
        sub1 = sub1_resp.json()
        sub1_req_id = sub1_resp.headers["X-Request-ID"]
        assert UUID(sub1_req_id).version == 7
        assert sub1["risk_label"] == "low_risk"
        assert sub1["risk_score"] is None
        assert sub1["model_version"] == SEEDED_MODEL_VERSION_ID

        # 4. Idempotent replay (200) -> identical prediction, distinct X-Request-ID.
        replay_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key1},
            json=sub1_body,
        )
        assert replay_resp.status_code == 200
        assert replay_resp.json() == sub1
        replay_req_id = replay_resp.headers["X-Request-ID"]
        assert replay_req_id != sub1_req_id

        # 5. Append newer snapshot and submit a Reassessment with fresh key (201).
        snap2_resp = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2026-03-01T00:00:00Z",
                "employees": 30,
                "annual_revenue": "1800000.00",
                "annual_ebitda": "260000.00",
                "currency": "EUR",
            },
        )
        assert snap2_resp.status_code == 201
        snap2_id = snap2_resp.json()["snapshot_id"]

        key2 = str(uuid7())
        sub2_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key2},
            json=sub1_body,
        )
        assert sub2_resp.status_code == 201
        sub2 = sub2_resp.json()
        sub2_req_id = sub2_resp.headers["X-Request-ID"]
        assert sub2["submission_id"] != sub1["submission_id"]
        assert sub2["result_id"] != sub1["result_id"]
        assert sub2["risk_label"] == "low_risk"
        assert sub2["model_version"] == SEEDED_MODEL_VERSION_ID

        # 6. Register candidate Model + Model version (15% ceiling) without changing active model.
        cand_model_resp = await client.post(
            "/api/v1/scoring/models",
            json={"name": f"e2e-candidate-{uuid7()}", "family": "heuristic"},
        )
        assert cand_model_resp.status_code == 201
        cand_model_id = cand_model_resp.json()["model_id"]

        cand_ver_resp = await client.post(
            "/api/v1/scoring/model-versions",
            json={
                "model_id": cand_model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": "0.0.1",
                "params": {
                    "revenue_per_employee_floor": "45000",
                    "requested_to_revenue_ceiling": "0.15",
                },
            },
        )
        assert cand_ver_resp.status_code == 201
        cand_ver_id = cand_ver_resp.json()["version_id"]
        cand_ver_req_id = cand_ver_resp.headers["X-Request-ID"]

        still_active = await client.get("/api/v1/scoring/model-deployments/active")
        assert still_active.json()["deployment_id"] == dep1_id

        # 7. Test candidate vs active via Raw prediction (POST /api/v1/scoring/predictions).
        raw_inputs = {
            "annual_revenue": "1500000.00",
            "employees": 25,
            "requested_amount": "250000.00",
            "currency": "EUR",
        }
        raw_cand_resp = await client.post(
            "/api/v1/scoring/predictions",
            json={**raw_inputs, "model_version": cand_ver_id},
        )
        assert raw_cand_resp.status_code == 200
        assert raw_cand_resp.json() == {
            "risk_label": "high_risk",
            "risk_score": None,
            "model_version": cand_ver_id,
        }

        raw_active_resp = await client.post(
            "/api/v1/scoring/predictions",
            json=raw_inputs,
        )
        assert raw_active_resp.status_code == 200
        assert raw_active_resp.json() == {
            "risk_label": "low_risk",
            "risk_score": None,
            "model_version": SEEDED_MODEL_VERSION_ID,
        }

        # 8. Activate candidate (POST /api/v1/scoring/model-deployments).
        dep2_resp = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": cand_ver_id,
                "expected_active_deployment_id": dep1_id,
            },
        )
        assert dep2_resp.status_code == 201
        dep2_id = dep2_resp.json()["deployment_id"]
        dep2_req_id = dep2_resp.headers["X-Request-ID"]

        # 9. Score new submission pinned to snap1 -> high_risk under 15% candidate.
        key3 = str(uuid7())
        sub3_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key3},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-E2E-002",
                "company_id": company_id,
                "company_details_id": snap1_id,
                "requested_amount": "250000.00",
                "currency": "EUR",
            },
        )
        assert sub3_resp.status_code == 201
        sub3 = sub3_resp.json()
        sub3_req_id = sub3_resp.headers["X-Request-ID"]
        assert sub3["risk_label"] == "high_risk"
        assert sub3["model_version"] == cand_ver_id

        # 10. Roll back to seeded version -> new deployment dep3.
        dep3_resp = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": SEEDED_MODEL_VERSION_ID,
                "expected_active_deployment_id": dep2_id,
            },
        )
        assert dep3_resp.status_code == 201
        dep3_id = dep3_resp.json()["deployment_id"]
        dep3_req_id = dep3_resp.headers["X-Request-ID"]
        assert dep3_id not in {dep1_id, dep2_id}

        # 11. Score again pinned to snap1 -> low_risk under rolled-back seeded version.
        key4 = str(uuid7())
        sub4_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key4},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-E2E-003",
                "company_id": company_id,
                "company_details_id": snap1_id,
                "requested_amount": "250000.00",
                "currency": "EUR",
            },
        )
        assert sub4_resp.status_code == 201
        sub4 = sub4_resp.json()
        sub4_req_id = sub4_resp.headers["X-Request-ID"]
        assert sub4["risk_label"] == "low_risk"
        assert sub4["model_version"] == SEEDED_MODEL_VERSION_ID

        # Replay of key1 after model changes still returns sub1 unchanged.
        replay_after_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key1},
            json=sub1_body,
        )
        assert replay_after_resp.status_code == 200
        assert replay_after_resp.json() == sub1

        # 12. Verify scoring history on Business API and Scoring API.
        biz_subs = (
            await client.get("/api/v1/business/scoring-submissions?source_system=legacy_crm")
        ).json()["items"]
        assert len(biz_subs) == 4
        subs_by_id = {item["submission_id"]: item for item in biz_subs}
        assert subs_by_id[sub1["submission_id"]]["company_details_id"] == snap1_id
        assert subs_by_id[sub2["submission_id"]]["company_details_id"] == snap2_id
        assert subs_by_id[sub3["submission_id"]]["company_details_id"] == snap1_id
        assert subs_by_id[sub4["submission_id"]]["company_details_id"] == snap1_id

        biz_results = (
            await client.get("/api/v1/business/scoring-results?source_system=legacy_crm")
        ).json()["items"]
        scoring_results = (await client.get("/api/v1/scoring/scoring-results")).json()["items"]
        assert len(biz_results) == 4
        assert len(scoring_results) == 4

        expected_results = {
            sub1["result_id"]: (dep1_id, SEEDED_MODEL_VERSION_ID, "low_risk"),
            sub2["result_id"]: (dep1_id, SEEDED_MODEL_VERSION_ID, "low_risk"),
            sub3["result_id"]: (dep2_id, cand_ver_id, "high_risk"),
            sub4["result_id"]: (dep3_id, SEEDED_MODEL_VERSION_ID, "low_risk"),
        }
        for res_list in (biz_results, scoring_results):
            by_res = {item["result_id"]: item for item in res_list}
            assert set(by_res.keys()) == set(expected_results.keys())
            for res_id, (exp_dep, exp_ver, exp_label) in expected_results.items():
                assert by_res[res_id]["model_deployment_id"] == exp_dep
                assert by_res[res_id]["model_version"] == exp_ver
                assert by_res[res_id]["risk_label"] == exp_label
                assert by_res[res_id]["status"] == "success"

        # 13. Verify Prometheus /metrics deltas and active gauge.
        metrics = _parse_metrics((await client.get("/metrics")).text)
        assert metrics.get("wcrs_active_model_info") == [
            ({"model_version": SEEDED_MODEL_VERSION_ID, "deployment_id": dep3_id}, 1.0)
        ]
        assert (
            _sample_value(
                metrics,
                "wcrs_scoring_attempts_total",
                source_system="legacy_crm",
                status="success",
            )
            == 4.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_predictions_total",
                source_system="legacy_crm",
                risk_label="low_risk",
            )
            == 3.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_predictions_total",
                source_system="legacy_crm",
                risk_label="high_risk",
            )
            == 1.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_idempotency_replays_total",
                source_system="legacy_crm",
            )
            == 2.0
        )
        assert _sample_value(metrics, "wcrs_raw_predictions_total", status="success") == 2.0
        assert (
            _sample_value(
                metrics,
                "wcrs_http_requests_total",
                method="POST",
                route="/api/v1/business/scoring-submissions",
                status_code="201",
            )
            == 4.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_http_requests_total",
                method="POST",
                route="/api/v1/business/scoring-submissions",
                status_code="200",
            )
            == 2.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_http_requests_total",
                method="POST",
                route="/api/v1/scoring/predictions",
                status_code="200",
            )
            == 2.0
        )

        # 14. Verify X-Request-ID log correlation and sensitive-data exclusion.
        records = _drain_logs()
        by_req_and_event = {
            (str(r.get("request_id")), str(r.get("event"))): r for r in records
        }

        assert (sub1_req_id, "scoring_submission_created") in by_req_and_event
        assert (sub1_req_id, "scoring_succeeded") in by_req_and_event
        assert (sub1_req_id, "http_request_completed") in by_req_and_event
        assert by_req_and_event[(sub1_req_id, "scoring_succeeded")]["result_id"] == sub1["result_id"]

        assert (replay_req_id, "idempotency_replayed") in by_req_and_event
        assert (replay_req_id, "http_request_completed") in by_req_and_event
        assert by_req_and_event[(replay_req_id, "idempotency_replayed")]["submission_id"] == sub1["submission_id"]

        assert (sub2_req_id, "scoring_submission_created") in by_req_and_event
        assert (sub3_req_id, "scoring_succeeded") in by_req_and_event
        assert (sub4_req_id, "scoring_succeeded") in by_req_and_event
        assert (cand_ver_req_id, "model_version_registered") in by_req_and_event
        assert (dep2_req_id, "model_deployed") in by_req_and_event
        assert (dep3_req_id, "model_deployed") in by_req_and_event

        # 15. Verify repeatable readiness/recovery without mutating historical predictions.
        migrator_url = isolated_postgres_database.set(
            username="wcrs_migrator",
            password=postgres_test_settings.migrator_password.get_secret_value(),
        )
        migrator_engine = create_async_engine(migrator_url)
        try:
            async with migrator_engine.begin() as mconn:
                model_pk = await mconn.scalar(
                    sa.select(Model.id).order_by(Model.id.asc()).limit(1)
                )
                seeded_pk = await mconn.scalar(
                    sa.select(ModelVersion.id).where(
                        ModelVersion.version == UUID(SEEDED_MODEL_VERSION_ID)
                    )
                )
                bad_ver_pk = (
                    await mconn.execute(
                        sa.insert(ModelVersion)
                        .values(
                            model_id=model_pk,
                            implementation="src.scoring.heuristic.HeuristicRiskModel",
                            code_version="b096312b22570259027a8ee147d312bffec8d7ca",
                            params={
                                "revenue_per_employee_floor": "40000",
                                "requested_to_revenue_ceiling": "0.20",
                            },
                            artifact_uri=None,
                            artifact_hash=b"\xff" * 32,
                            artifact_format="json",
                            training_dataset_version="0.0.1",
                        )
                        .returning(ModelVersion.id)
                    )
                ).scalar_one()

                # Cycle 1: corrupt deployment -> 503 unready -> HTTP recovery via Scoring API.
                bad_dep1_uuid = (
                    await mconn.execute(
                        sa.insert(ModelDeployment)
                        .values(
                            model_version_id=bad_ver_pk,
                            deployed_at=sa.func.clock_timestamp(),
                        )
                        .returning(ModelDeployment.uuid)
                    )
                ).scalar_one()
        finally:
            await migrator_engine.dispose()

        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 503
        assert (
            _parse_metrics((await client.get("/metrics")).text).get(
                "wcrs_active_model_info", []
            )
            == []
        )

        recover1 = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": SEEDED_MODEL_VERSION_ID,
                "expected_active_deployment_id": str(bad_dep1_uuid),
            },
        )
        assert recover1.status_code == 201
        dep4_id = recover1.json()["deployment_id"]
        assert (await client.get("/health/ready")).status_code == 200

        # Cycle 2: corrupt deployment -> 503 unready -> background loop recovery.
        async with app.state.db_engine.begin() as conn:
            await conn.execute(
                sa.insert(ModelDeployment).values(
                    model_version_id=bad_ver_pk,
                    deployed_at=sa.func.clock_timestamp(),
                )
            )
        assert (await client.get("/health/ready")).status_code == 503

        async with app.state.db_engine.begin() as conn:
            dep5_uuid = (
                await conn.execute(
                    sa.insert(ModelDeployment)
                    .values(
                        model_version_id=seeded_pk,
                        deployed_at=sa.func.clock_timestamp(),
                    )
                    .returning(ModelDeployment.uuid)
                )
            ).scalar_one()

        for _ in range(50):
            if app.state.model_ready:
                break
            await asyncio.sleep(0.03)
        else:
            pytest.fail("Background recovery loop did not restore readiness on cycle 2")

        assert (await client.get("/health/ready")).status_code == 200
        recovered_metrics = _parse_metrics((await client.get("/metrics")).text)
        assert recovered_metrics.get("wcrs_active_model_info") == [
            ({"model_version": SEEDED_MODEL_VERSION_ID, "deployment_id": str(dep5_uuid)}, 1.0)
        ]
        assert dep4_id != str(dep5_uuid)

        # Historical predictions and pinned snapshots remain identical after both recoveries.
        post_recovery_results = (
            await client.get("/api/v1/business/scoring-results?source_system=legacy_crm")
        ).json()["items"]
        assert post_recovery_results == biz_results
        post_recovery_subs = (
            await client.get("/api/v1/business/scoring-submissions?source_system=legacy_crm")
        ).json()["items"]
        assert post_recovery_subs == biz_subs

        # Ensure sensitive inputs never leaked to stdout logs.
        _drain_logs()
        combined_logs = "".join(all_stdout)
        for sensitive in (
            "B12345678",
            "EndToEnd Logistics SL",
            "1500000.00",
            "1800000.00",
            "215000.00",
            "250000.00",
            isolated_postgres_database.password or "",
        ):
            if sensitive:
                assert sensitive not in combined_logs
