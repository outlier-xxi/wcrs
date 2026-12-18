"""Tests for the opt-in local traffic generator CLI and API workflow."""

import asyncio
import json
import os
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid7

import httpx
import pytest
import sqlalchemy as sa
from prometheus_client.parser import text_string_to_metric_families
from pydantic import SecretStr
from typer.testing import CliRunner

from src.api.app import create_app
from src.common.settings import Settings
from src.monitoring.traffic import (
    TrafficConfig,
    TrafficPhase,
    TrafficRunResult,
    app,
    build_submission_plan,
    load_reference_applications,
    run_traffic,
    scale_requested_amount,
)

SAMPLE_ROWS = [
    {
        "application_id": "RAW-0000",
        "company_name": "Company 0000 S.L.",
        "tax_id": "B92332146",
        "sector": "IT / Software",
        "region": "Catalunya",
        "incorporation_date": "2023-06-27",
        "employees": 1,
        "annual_revenue": 162074.97,
        "annual_ebitda": None,
        "requested_amount": 12964.83,
        "source_system": "legacy_crm",
        "notes": None,
    },
    {
        "application_id": "RAW-0001",
        "company_name": "Company 0001 S.L.",
        "tax_id": "A81756048",
        "sector": "Consultancy",
        "region": "Catalunya",
        "incorporation_date": "2004-10-15",
        "employees": 18,
        "annual_revenue": 2326239.02,
        "annual_ebitda": 212818.1,
        "requested_amount": 334548.78,
        "source_system": "manual_entry",
        "notes": None,
    },
    {
        "application_id": "RAW-0002",
        "company_name": "Company 0002 S.L.",
        "tax_id": "U20102761",
        "sector": "IT Services",
        "region": "Valencia",
        "incorporation_date": "2023-01-21",
        "employees": 33,
        "annual_revenue": 4855313.45,
        "annual_ebitda": None,
        "requested_amount": 617923.1,
        "source_system": "new_partner_feed",
        "notes": None,
    },
]


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> Path:
    """Write rows as JSONL to the given file path."""
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )
    return path


def test_deployment_traffic_matches_seeded_companies() -> None:
    """The dev deployment has no local data directory."""
    root = Path(__file__).resolve().parents[1]
    companies = (root / "migrations/seed_data/companies.jsonl").read_text()
    applications = load_reference_applications(root / "deploy/traffic-0.0.1.jsonl")
    assert len(applications) == 139
    assert {app.tax_id for app in applications} == {
        json.loads(line)["tax_id"] for line in companies.splitlines()
    }


def test_load_reference_applications_and_phase_scaling(tmp_path: Path) -> None:
    """Load dataset rows as exact Decimals and scale only the shifted phase."""
    dataset_path = _write_jsonl(tmp_path / "dataset.jsonl", SAMPLE_ROWS)
    apps = load_reference_applications(dataset_path)

    assert len(apps) == 3
    assert apps[0].application_id == "RAW-0000"
    assert apps[0].tax_id == "B92332146"
    assert apps[0].source_system == "legacy_crm"
    assert apps[0].requested_amount == Decimal("12964.83")
    assert apps[2].requested_amount == Decimal("617923.10")

    assert scale_requested_amount(
        Decimal("12964.83"), TrafficPhase.BASELINE, Decimal("2.5")
    ) == Decimal("12964.83")
    assert scale_requested_amount(
        Decimal("12964.83"), TrafficPhase.RECOVERY, Decimal("2.5")
    ) == Decimal("12964.83")
    assert scale_requested_amount(
        Decimal("12964.83"), TrafficPhase.SHIFTED, Decimal("2.5")
    ) == Decimal("32412.08")

    empty_path = _write_jsonl(tmp_path / "empty.jsonl", [])
    with pytest.raises(ValueError, match="empty"):
        load_reference_applications(empty_path)

    with pytest.raises(FileNotFoundError):
        load_reference_applications(tmp_path / "missing.jsonl")


def test_default_submission_plan_repeats_sampling_and_retries(tmp_path: Path) -> None:
    """Plan 1,500 submissions per phase with the same Companies and retries."""
    dataset_path = _write_jsonl(tmp_path / "dataset.jsonl", SAMPLE_ROWS)
    config = TrafficConfig(dataset_path=dataset_path)
    applications = load_reference_applications(dataset_path)

    plan = build_submission_plan(applications, config)

    assert (config.rate, config.duration, config.seed) == (5.0, 900.0, 42)
    assert (config.shift_factor, config.retry_rate) == (Decimal("2.5"), 0.1)
    assert [(phase.phase, len(phase.items)) for phase in plan] == [
        (TrafficPhase.BASELINE, 1500),
        (TrafficPhase.SHIFTED, 1500),
        (TrafficPhase.RECOVERY, 1500),
    ]
    baseline, shifted, recovery = plan
    assert 0 < sum(item.retry for item in baseline.items) < len(baseline.items)
    assert baseline.items == recovery.items
    assert [(item.application, item.retry) for item in baseline.items] == [
        (item.application, item.retry) for item in shifted.items
    ]


def test_build_submission_plan_seed_reproducibility_and_phase_mix(tmp_path: Path) -> None:
    """Repeat a seed to reproduce the exact sampled sequence and company mix across phases."""
    dataset_path = _write_jsonl(tmp_path / "dataset.jsonl", SAMPLE_ROWS)
    apps = load_reference_applications(dataset_path)

    cfg1 = TrafficConfig(
        dataset_path=dataset_path,
        phase="all",
        rate=4.0,
        duration=3.0,
        seed=123,
        shift_factor=Decimal("2.5"),
        retry_rate=0.25,
    )
    cfg2 = cfg1.model_copy()
    cfg_other_seed = cfg1.model_copy(update={"seed": 999})

    plan1 = build_submission_plan(apps, cfg1)
    plan2 = build_submission_plan(apps, cfg2)
    plan_other = build_submission_plan(apps, cfg_other_seed)

    assert plan1 == plan2
    assert plan1 != plan_other
    assert [p.phase for p in plan1] == [
        TrafficPhase.BASELINE,
        TrafficPhase.SHIFTED,
        TrafficPhase.RECOVERY,
    ]

    baseline, shifted, recovery = plan1
    assert len(baseline.items) == 4
    assert len(shifted.items) == 4
    assert len(recovery.items) == 4

    # Same company mix and source systems across baseline, shifted, and recovery.
    assert [
        (item.application.tax_id, item.application.source_system, item.retry)
        for item in baseline.items
    ] == [
        (item.application.tax_id, item.application.source_system, item.retry)
        for item in shifted.items
    ] == [
        (item.application.tax_id, item.application.source_system, item.retry)
        for item in recovery.items
    ]

    for b_item, s_item, r_item in zip(
        baseline.items, shifted.items, recovery.items, strict=True
    ):
        assert b_item.requested_amount == b_item.application.requested_amount.quantize(
            Decimal("0.01")
        )
        assert r_item.requested_amount == b_item.requested_amount
        assert s_item.requested_amount == scale_requested_amount(
            b_item.application.requested_amount,
            TrafficPhase.SHIFTED,
            Decimal("2.5"),
        )

    single_cfg = cfg1.model_copy(update={"phase": "shifted", "duration": 1.0})
    single_plan = build_submission_plan(apps, single_cfg)
    assert [p.phase for p in single_plan] == [TrafficPhase.SHIFTED]
    assert len(single_plan[0].items) == 4


@pytest.mark.anyio
async def test_run_traffic_executes_phases_retries_and_sanitizes_logs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Execute lookup, unique IDs, UUIDv7 keys, idempotent retries, and clean phase logs."""
    dataset_path = _write_jsonl(tmp_path / "dataset.jsonl", SAMPLE_ROWS)
    company_uuids = {
        row["tax_id"]: str(uuid7()) for row in SAMPLE_ROWS
    }
    recorded_lookups: list[dict[str, object]] = []
    recorded_submissions: list[tuple[str, dict[str, object]]] = []
    idempotency_store: dict[tuple[str, str], tuple[str, dict[str, object]]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/business/companies/lookup":
            body = json.loads(request.content)
            recorded_lookups.append(body)
            tax_id = body["tax_id"]
            if tax_id not in company_uuids:
                return httpx.Response(404, json={"error_code": "COMPANY_NOT_FOUND"})
            return httpx.Response(
                200,
                json={
                    "company_id": company_uuids[tax_id],
                    "tax_id": tax_id,
                    "name": "Redacted Name SL",
                    "incorporation_date": None,
                    "ine_community_code": "13",
                    "region_name": "Madrid",
                    "nace_code": "K",
                    "sector_name": "IT",
                    "created_at": "2026-01-01T00:00:00Z",
                    "modified_at": "2026-01-01T00:00:00Z",
                },
            )
        if request.url.path == "/api/v1/scoring/scoring-submissions":
            idem_key = request.headers["Idempotency-Key"]
            assert UUID(idem_key).version == 7
            body = json.loads(request.content)
            recorded_submissions.append((idem_key, body))
            store_key = (body["source_system"], idem_key)
            if store_key in idempotency_store:
                stored_raw, stored_resp = idempotency_store[store_key]
                assert stored_raw == json.dumps(body, sort_keys=True)
                return httpx.Response(200, json=stored_resp)

            risk_label = (
                "high_risk"
                if Decimal(body["requested_amount"]) > Decimal("500000.00")
                else "low_risk"
            )
            resp_payload = {
                "submission_id": str(uuid7()),
                "result_id": str(uuid7()),
                "external_application_id": body["external_application_id"],
                "source_system": body["source_system"],
                "risk_label": risk_label,
                "risk_score": None,
                "model_version": "01a28607-4fe5-7155-bc94-3bc911114feb",
                "scored_at": "2026-01-01T00:00:00Z",
            }
            idempotency_store[store_key] = (
                json.dumps(body, sort_keys=True),
                resp_payload,
            )
            return httpx.Response(201, json=resp_payload)
        raise AssertionError(f"Unexpected path: {request.url.path}")

    cfg = TrafficConfig(
        base_url="http://testserver",
        dataset_path=dataset_path,
        phase="all",
        rate=20.0,
        duration=0.45,
        seed=7,
        shift_factor=Decimal("2.0"),
        retry_rate=1.0,
    )

    capsys.readouterr()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url=cfg.base_url,
    ) as client:
        result = await run_traffic(cfg, client=client, monotonic_clock=lambda: 0.0)

    assert result.seed == 7
    assert result.stopped_early is False
    assert [p.phase for p in result.phases] == [
        TrafficPhase.BASELINE,
        TrafficPhase.SHIFTED,
        TrafficPhase.RECOVERY,
    ]
    for phase_summary in result.phases:
        assert phase_summary.successes == 3
        assert phase_summary.replays == 3
        assert phase_summary.errors == 0
        assert phase_summary.high_risk_share == pytest.approx(
            phase_summary.high_risk_count / phase_summary.successes
        )

    # Shifted phase has >= high_risk_count than baseline because amounts doubled.
    assert result.phases[1].high_risk_count >= result.phases[0].high_risk_count
    assert result.phases[2].high_risk_count == result.phases[0].high_risk_count

    # Every new submission got a unique external_application_id and fresh UUIDv7 key;
    # retries reused the exact same key and payload.
    assert len(idempotency_store) == 9
    assert len(recorded_submissions) == 18
    external_ids = {body["external_application_id"] for _, body in recorded_submissions}
    assert len(external_ids) == 9

    # Lookup was called via POST /companies/lookup and cached per tax_id.
    assert 1 <= len(recorded_lookups) <= 3

    # Logs must be valid JSON lines with summaries and zero sensitive financial inputs.
    captured = capsys.readouterr()
    assert captured.err == ""
    records = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    summary_events = [r for r in records if r["event"] == "traffic_phase_summary"]
    assert len(summary_events) == 3
    for sensitive in (
        "B92332146",
        "A81756048",
        "U20102761",
        "12964.83",
        "334548.78",
        "617923.10",
        "162074.97",
        "2326239.02",
        "4855313.45",
        "212818.1",
        "Company 0000",
        "Redacted Name",
    ):
        assert sensitive not in captured.out


@pytest.mark.anyio
async def test_run_traffic_stops_early_and_counts_errors_safely(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Stop cleanly on stop_event and record lookup/submission errors without leaking inputs."""
    dataset_path = _write_jsonl(tmp_path / "dataset.jsonl", SAMPLE_ROWS)
    stop_event = asyncio.Event()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == "/api/v1/business/companies/lookup":
            if calls == 1:
                stop_event.set()
            return httpx.Response(404, json={"error_code": "COMPANY_NOT_FOUND"})
        raise AssertionError(f"Unexpected path: {request.url.path}")

    cfg = TrafficConfig(
        base_url="http://testserver",
        dataset_path=dataset_path,
        phase="baseline",
        rate=1.0,
        duration=10.0,
        seed=42,
        retry_rate=0.0,
    )

    capsys.readouterr()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url=cfg.base_url,
    ) as client:
        result = await run_traffic(
            cfg,
            client=client,
            stop_event=stop_event,
            monotonic_clock=lambda: 0.0,
        )

    assert result.stopped_early is True
    assert len(result.phases) == 1
    summary = result.phases[0]
    assert summary.phase == TrafficPhase.BASELINE
    assert summary.planned == 10
    assert summary.attempted == 1
    assert summary.successes == 0
    assert summary.errors == 1
    assert summary.high_risk_share is None

    captured = capsys.readouterr()
    for sensitive in ("B92332146", "A81756048", "U20102761"):
        assert sensitive not in captured.out


@pytest.mark.anyio
async def test_run_traffic_transient_5xx_retry_counts_only_final_outcome(
    tmp_path: Path,
) -> None:
    """Count 1 success / 0 errors when a transient 5xx retry succeeds, and 1 error when retry fails."""
    dataset_path = _write_jsonl(tmp_path / "dataset.jsonl", SAMPLE_ROWS[:1])
    company_uuid = str(uuid7())

    async def _run_with_responses(
        responses: list[httpx.Response | Exception],
    ) -> TrafficRunResult:
        seen_keys: list[str] = []
        resp_iter = iter(responses)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/business/companies/lookup":
                return httpx.Response(200, json={"company_id": company_uuid})
            if request.url.path == "/api/v1/scoring/scoring-submissions":
                seen_keys.append(request.headers["Idempotency-Key"])
                item = next(resp_iter)
                if isinstance(item, Exception):
                    raise item
                return item
            raise AssertionError(f"Unexpected path: {request.url.path}")

        cfg = TrafficConfig(
            base_url="http://testserver",
            dataset_path=dataset_path,
            phase="baseline",
            rate=10.0,
            duration=0.1,
            seed=42,
            retry_rate=0.0,
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url=cfg.base_url,
        ) as client:
            result = await run_traffic(cfg, client=client, monotonic_clock=lambda: 0.0)
        assert len(seen_keys) == 2
        assert seen_keys[0] == seen_keys[1]
        return result

    ok_payload = {
        "submission_id": str(uuid7()),
        "result_id": str(uuid7()),
        "external_application_id": "SIM-1",
        "source_system": "legacy_crm",
        "risk_label": "low_risk",
        "risk_score": None,
        "model_version": "01a28607-4fe5-7155-bc94-3bc911114feb",
        "scored_at": "2026-01-01T00:00:00Z",
    }

    # 1. Transient 503 followed by 201 -> 1 success, 0 replays, 0 errors.
    res_503_then_201 = await _run_with_responses(
        [
            httpx.Response(503, json={"error_code": "SERVICE_UNAVAILABLE"}),
            httpx.Response(201, json=ok_payload),
        ]
    )
    s1 = res_503_then_201.phases[0]
    assert (s1.attempted, s1.successes, s1.replays, s1.errors) == (1, 1, 0, 0)

    # 2. Transient network error followed by 201 -> 1 success, 0 replays, 0 errors.
    res_err_then_201 = await _run_with_responses(
        [
            httpx.ConnectError("transient network drop"),
            httpx.Response(201, json=ok_payload),
        ]
    )
    s2 = res_err_then_201.phases[0]
    assert (s2.attempted, s2.successes, s2.replays, s2.errors) == (1, 1, 0, 0)

    # 3. Transient 503 followed by 503 -> 0 successes, 0 replays, 1 error.
    res_503_then_503 = await _run_with_responses(
        [
            httpx.Response(503, json={"error_code": "SERVICE_UNAVAILABLE"}),
            httpx.Response(503, json={"error_code": "SERVICE_UNAVAILABLE"}),
        ]
    )
    s3 = res_503_then_503.phases[0]
    assert (s3.attempted, s3.successes, s3.replays, s3.errors) == (1, 0, 0, 1)


def test_cli_repeat_waits_between_cycles_and_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeat a single phase and honor shutdown during the inter-cycle wait."""
    dataset_path = _write_jsonl(tmp_path / "dataset.jsonl", SAMPLE_ROWS)
    phases: list[str] = []

    async def fake_run(
        config: TrafficConfig, *, stop_event: asyncio.Event
    ) -> TrafficRunResult:
        phases.append(config.phase)
        assert len(phases) <= 2
        return TrafficRunResult(seed=config.seed, stopped_early=False, phases=[])

    async def fake_wait(delay: float, stop_event: asyncio.Event) -> bool:
        assert 0 < delay <= 900
        if len(phases) == 2:
            stop_event.set()
        return stop_event.is_set()

    monkeypatch.setattr("src.monitoring.traffic.run_traffic", fake_run)
    monkeypatch.setattr("src.monitoring.traffic._wait_for_next_slot", fake_wait)
    result = CliRunner().invoke(
        app, ["--dataset-path", str(dataset_path), "--phase", "baseline", "--repeat"]
    )
    assert result.exit_code == 0, result.output
    assert phases == ["baseline", "baseline"]


def test_cli_defaults_overrides_and_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use demo defaults when options are omitted and accept explicit smoke test settings."""
    dataset_path = _write_jsonl(tmp_path / "dataset.jsonl", SAMPLE_ROWS)
    seen_configs: list[TrafficConfig] = []

    async def fake_run(
        config: TrafficConfig, *, stop_event: asyncio.Event | None = None
    ) -> TrafficRunResult:
        seen_configs.append(config)
        return TrafficRunResult(seed=config.seed, stopped_early=False, phases=[])

    monkeypatch.delenv("WCRS_API_BASE_URL", raising=False)
    monkeypatch.setattr("src.monitoring.traffic.run_traffic", fake_run)

    runner = CliRunner()
    default_run = runner.invoke(app, ["--dataset-path", str(dataset_path)])
    assert default_run.exit_code == 0, default_run.output
    assert seen_configs == [
        TrafficConfig(
            dataset_path=dataset_path,
            phase="all",
            rate=5.0,
            duration=900.0,
            seed=42,
            shift_factor=Decimal("2.5"),
            retry_rate=0.1,
        )
    ]
    seen_configs.clear()

    result = runner.invoke(
        app,
        [
            "--base-url",
            "http://127.0.0.1:8260",
            "--dataset-path",
            str(dataset_path),
            "--phase",
            "shifted",
            "--rate",
            "2",
            "--duration",
            "30",
            "--seed",
            "77",
            "--shift-factor",
            "3.0",
            "--retry-rate",
            "0.25",
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(seen_configs) == 1
    assert seen_configs[0] == TrafficConfig(
        base_url="http://127.0.0.1:8260",
        dataset_path=dataset_path,
        phase="shifted",
        rate=2.0,
        duration=30.0,
        seed=77,
        shift_factor=Decimal("3.0"),
        retry_rate=0.25,
    )

    bad_rate = runner.invoke(
        app, ["--dataset-path", str(dataset_path), "--rate", "0"]
    )
    assert bad_rate.exit_code == 2

    bad_shift = runner.invoke(
        app, ["--dataset-path", str(dataset_path), "--shift-factor", "0.5"]
    )
    assert bad_shift.exit_code == 2

    missing_dataset = runner.invoke(
        app, ["--dataset-path", str(tmp_path / "nope.jsonl")]
    )
    assert missing_dataset.exit_code == 2


def _isolated_settings(url: sa.URL) -> Settings:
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
        model_recovery_interval=0.05,
    )


async def _fetch_all_submissions(
    client: httpx.AsyncClient,
) -> list[dict[str, object]]:
    """Fetch all scoring submissions across the three seeded source systems."""
    items: list[dict[str, object]] = []
    for source_system in ("legacy_crm", "manual_entry", "new_partner_feed"):
        resp = await client.get(
            "/api/v1/scoring/scoring-submissions",
            params={"source_system": source_system, "limit": 100},
        )
        assert resp.status_code == 200
        items.extend(resp.json()["items"])
    items.sort(key=lambda item: (str(item["created_at"]), str(item["submission_id"])))
    return items


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for end-to-end traffic generator verification",
)
@pytest.mark.anyio
async def test_traffic_generator_end_to_end_reproducibility_and_idempotency(
    isolated_postgres_database: sa.URL,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify seed reproducibility, phase scaling, and no duplicate retry successes via API."""
    dataset_path = _write_jsonl(tmp_path / "dataset.jsonl", SAMPLE_ROWS)
    app_instance = create_app(_isolated_settings(isolated_postgres_database))
    cfg = TrafficConfig(
        base_url="http://testserver",
        dataset_path=dataset_path,
        phase="all",
        rate=30.0,
        duration=0.3,
        seed=7,
        shift_factor=Decimal("3.0"),
        retry_rate=1.0,
    )

    async with (
        app_instance.router.lifespan_context(app_instance),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_instance),
            base_url="http://testserver",
        ) as client,
    ):
        capsys.readouterr()
        run1 = await run_traffic(cfg, client=client, monotonic_clock=lambda: 0.0)
        assert [p.successes for p in run1.phases] == [3, 3, 3]
        assert [p.replays for p in run1.phases] == [3, 3, 3]
        assert [p.errors for p in run1.phases] == [0, 0, 0]
        assert [p.high_risk_count for p in run1.phases] == [0, 3, 0]
        assert [p.high_risk_share for p in run1.phases] == [0.0, 1.0, 0.0]

        subs_after_run1 = await _fetch_all_submissions(client)
        assert len(subs_after_run1) == 9

        # Repeat with the exact same seed and verify identical input sequence and new IDs.
        run2 = await run_traffic(cfg, client=client, monotonic_clock=lambda: 0.0)
        assert run2.phases == run1.phases

        subs_after_run2 = await _fetch_all_submissions(client)
        assert len(subs_after_run2) == 18

        run1_ids = {s["submission_id"] for s in subs_after_run1}
        run1_seq = [
            (s["company_id"], s["source_system"], s["requested_amount"])
            for s in subs_after_run1
        ]
        run2_subs = [s for s in subs_after_run2 if s["submission_id"] not in run1_ids]
        run2_seq = [
            (s["company_id"], s["source_system"], s["requested_amount"])
            for s in run2_subs
        ]
        assert run2_seq == run1_seq
        assert len({s["external_application_id"] for s in subs_after_run2}) == 18
        assert len({s["idempotency_key"] for s in subs_after_run2}) == 18

        # Confirm scoring results match unique submissions (no duplicate successes from retries).
        results_resp = await client.get(
            "/api/v1/scoring/scoring-results", params={"limit": 100}
        )
        assert results_resp.status_code == 200
        assert len(results_resp.json()["items"]) == 18

        # Confirm Prometheus replay and attempt counters match.
        metrics_text = (await client.get("/metrics")).text
        replays_total = 0.0
        attempts_total = 0.0
        for family in text_string_to_metric_families(metrics_text):
            for sample in family.samples:
                if sample.name == "wcrs_idempotency_replays_total":
                    replays_total += sample.value
                elif (
                    sample.name == "wcrs_scoring_attempts_total"
                    and sample.labels.get("status") == "success"
                ):
                    attempts_total += sample.value
        assert attempts_total == 18.0
        assert replays_total == 18.0

    captured = capsys.readouterr()
    assert captured.err == ""
    for sensitive in (
        "B92332146",
        "A81756048",
        "U20102761",
        "12964.83",
        "334548.78",
        "617923.10",
        "38894.49",
        "1003646.34",
        "1853769.30",
        "162074.97",
        "2326239.02",
        "4855313.45",
        "Company 0000",
        isolated_postgres_database.password or "",
    ):
        if sensitive:
            assert sensitive not in captured.out




