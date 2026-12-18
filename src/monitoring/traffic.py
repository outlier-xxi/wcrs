"""Opt-in local traffic generator CLI for reproducible Business API scoring runs."""

import asyncio
import json
import random
import signal
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid7

import httpx
import typer
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.api.money import format_eur_decimal
from src.api.schemas import SourceSystem
from src.common.log import configure_logging, logger
from src.common.settings import RuntimeSettings

app = typer.Typer(add_completion=False, help="Opt-in Business API traffic generator.")

_MONEY_SCALE = Decimal("0.01")
DEFAULT_DATASET_PATH = Path("data/dataset/0.0.1/dataset.jsonl")
_DEFAULT_RATE = 5.0
_DEFAULT_DURATION = 900.0


class TrafficPhase(StrEnum):
    """Supported traffic simulation phases."""

    BASELINE = "baseline"
    SHIFTED = "shifted"
    RECOVERY = "recovery"


class PhaseMode(StrEnum):
    """CLI phase selection modes."""

    ALL = "all"
    BASELINE = "baseline"
    SHIFTED = "shifted"
    RECOVERY = "recovery"


PhaseSelection = Literal["all", "baseline", "shifted", "recovery"]


class DatasetApplication(BaseModel):
    """Subset of a Reference dataset row needed for live scoring submissions."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    application_id: str = Field(min_length=1)
    tax_id: str = Field(min_length=1)
    source_system: SourceSystem
    requested_amount: Decimal = Field(gt=0)


class TrafficConfig(BaseModel):
    """Configuration for a bounded local traffic generation run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str = Field(default="http://127.0.0.1:8000", min_length=1)
    dataset_path: Path = DEFAULT_DATASET_PATH
    phase: PhaseSelection = "all"
    rate: float = Field(default=_DEFAULT_RATE, gt=0)
    duration: float = Field(default=_DEFAULT_DURATION, gt=0)
    seed: int = 42
    shift_factor: Decimal = Field(default=Decimal("2.5"), ge=Decimal("1.0"))
    retry_rate: float = Field(default=0.1, ge=0.0, le=1.0)
    request_timeout: float = Field(default=5.0, gt=0)


class PlannedSubmission(BaseModel):
    """One deterministic sampled submission before unique IDs and keys are assigned."""

    model_config = ConfigDict(frozen=True)

    application: DatasetApplication
    requested_amount: Decimal
    retry: bool


class PlannedPhase(BaseModel):
    """Planned submission sequence for one simulation phase."""

    model_config = ConfigDict(frozen=True)

    phase: TrafficPhase
    items: list[PlannedSubmission]


class PhaseSummary(BaseModel):
    """Aggregated outcome metrics for one traffic phase."""

    model_config = ConfigDict(frozen=True)

    phase: TrafficPhase
    planned: int
    attempted: int
    successes: int
    replays: int
    errors: int
    high_risk_count: int
    high_risk_share: float | None


class TrafficRunResult(BaseModel):
    """Aggregated summary across all executed traffic phases."""

    model_config = ConfigDict(frozen=True)

    seed: int
    stopped_early: bool
    phases: list[PhaseSummary]


def load_reference_applications(dataset_path: Path) -> list[DatasetApplication]:
    """Load Reference dataset JSONL rows using exact Decimal parsing."""
    if not dataset_path.is_file():
        raise FileNotFoundError(f"Reference dataset file not found: {dataset_path}")

    applications: list[DatasetApplication] = []
    with dataset_path.open(encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped, parse_float=Decimal)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSON in dataset at line {line_number}"
                ) from exc
            applications.append(DatasetApplication.model_validate(parsed))

    if not applications:
        raise ValueError(f"Reference dataset is empty: {dataset_path}")
    return applications


def scale_requested_amount(
    amount: Decimal,
    phase: TrafficPhase,
    shift_factor: Decimal,
) -> Decimal:
    """Return original EUR amount in baseline/recovery or scaled amount in shifted."""
    if phase == TrafficPhase.SHIFTED:
        return (amount * shift_factor).quantize(_MONEY_SCALE, rounding=ROUND_HALF_UP)
    return amount.quantize(_MONEY_SCALE, rounding=ROUND_HALF_UP)


def resolve_phases(selection: PhaseSelection) -> list[TrafficPhase]:
    """Expand the selected phase option into an ordered list of phases."""
    if selection == "all":
        return [
            TrafficPhase.BASELINE,
            TrafficPhase.SHIFTED,
            TrafficPhase.RECOVERY,
        ]
    return [TrafficPhase(selection)]


def build_submission_plan(
    applications: Sequence[DatasetApplication],
    config: TrafficConfig,
) -> list[PlannedPhase]:
    """Build a deterministic per-phase submission sequence from a fixed random seed."""
    if not applications:
        raise ValueError("Cannot build a traffic plan from an empty dataset.")

    phases = resolve_phases(config.phase)
    phase_duration = config.duration / len(phases)
    per_phase_count = max(1, round(config.rate * phase_duration))

    plan: list[PlannedPhase] = []
    for phase in phases:
        # Reset per phase with the run seed so baseline, shifted, and recovery hit the same company mix.
        rng = random.Random(config.seed)
        items: list[PlannedSubmission] = []
        for _ in range(per_phase_count):
            application = rng.choice(applications)
            retry = rng.random() < config.retry_rate
            items.append(
                PlannedSubmission(
                    application=application,
                    requested_amount=scale_requested_amount(
                        application.requested_amount, phase, config.shift_factor
                    ),
                    retry=retry,
                )
            )
        plan.append(PlannedPhase(phase=phase, items=items))
    return plan


async def _wait_for_next_slot(
    delay_seconds: float,
    stop_event: asyncio.Event,
) -> bool:
    """Sleep for pacing or return True immediately if stop_event fires."""
    if delay_seconds <= 0:
        return stop_event.is_set()
    with suppress(TimeoutError):
        await asyncio.wait_for(stop_event.wait(), timeout=delay_seconds)
    return stop_event.is_set()


async def _resolve_company_id(
    client: httpx.AsyncClient,
    tax_id: str,
    cache: dict[str, UUID],
    phase: TrafficPhase,
) -> UUID | None:
    """Look up a seeded Company UUID by Tax ID and cache it for the run."""
    cached = cache.get(tax_id)
    if cached is not None:
        return cached
    try:
        response = await client.post(
            "/api/v1/business/companies/lookup",
            json={"tax_id": tax_id},
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "traffic_company_lookup_error",
            phase=phase.value,
            exception_type=type(exc).__name__,
        )
        return None

    if response.status_code != 200:
        logger.warning(
            "traffic_company_lookup_failed",
            phase=phase.value,
            status_code=response.status_code,
        )
        return None

    company_id = UUID(response.json()["company_id"])
    cache[tax_id] = company_id
    return company_id


async def _post_submission(
    client: httpx.AsyncClient,
    payload: dict[str, object],
    idempotency_key: str,
    phase: TrafficPhase,
    source_system: SourceSystem,
    *,
    is_retry: bool,
) -> tuple[int | None, dict[str, object] | None]:
    """Send one scoring submission request without logging financial inputs."""
    event_prefix = "traffic_retry" if is_retry else "traffic_submission"
    try:
        response = await client.post(
            "/api/v1/scoring/scoring-submissions",
            headers={"Idempotency-Key": idempotency_key},
            json=payload,
        )
    except httpx.HTTPError as exc:
        logger.warning(
            f"{event_prefix}_error",
            phase=phase.value,
            source_system=source_system,
            exception_type=type(exc).__name__,
        )
        return None, None

    if response.status_code in (200, 201):
        return response.status_code, response.json()

    logger.warning(
        f"{event_prefix}_failed",
        phase=phase.value,
        source_system=source_system,
        status_code=response.status_code,
    )
    return response.status_code, None


def _build_phase_summary(
    planned_phase: PlannedPhase,
    *,
    attempted: int,
    successes: int,
    replays: int,
    errors: int,
    high_risk_count: int,
) -> PhaseSummary:
    """Build and log a sanitized phase summary without financial inputs."""
    high_risk_share = (
        round(high_risk_count / successes, 6) if successes > 0 else None
    )
    summary = PhaseSummary(
        phase=planned_phase.phase,
        planned=len(planned_phase.items),
        attempted=attempted,
        successes=successes,
        replays=replays,
        errors=errors,
        high_risk_count=high_risk_count,
        high_risk_share=high_risk_share,
    )
    logger.info(
        "traffic_phase_summary",
        phase=summary.phase.value,
        planned=summary.planned,
        attempted=summary.attempted,
        successes=summary.successes,
        replays=summary.replays,
        errors=summary.errors,
        high_risk_count=summary.high_risk_count,
        high_risk_share=summary.high_risk_share,
    )
    return summary


def _record_created_submission(
    body: dict[str, object],
    *,
    phase: TrafficPhase,
    source_system: SourceSystem,
) -> int:
    """Log a 201 submission success and return 1 if high_risk else 0."""
    logger.info(
        "traffic_submission_succeeded",
        phase=phase.value,
        source_system=source_system,
        submission_id=body.get("submission_id"),
        result_id=body.get("result_id"),
        risk_label=body.get("risk_label"),
        status_code=201,
    )
    return 1 if body.get("risk_label") == "high_risk" else 0


async def _execute_submission(
    client: httpx.AsyncClient,
    item: PlannedSubmission,
    *,
    phase: TrafficPhase,
    company_id: UUID,
    stop_event: asyncio.Event,
) -> tuple[int, int, int, int]:
    """Send one planned submission and optional retry, returning (successes, replays, errors, high_risk)."""
    idempotency_key = str(uuid7())
    payload: dict[str, object] = {
        "source_system": item.application.source_system,
        "external_application_id": f"SIM-{uuid7()}",
        "company_id": str(company_id),
        "requested_amount": format_eur_decimal(item.requested_amount),
        "currency": "EUR",
        "fast_review_required": False,
        "referred_by_partner_channel": False,
    }

    status_code, body = await _post_submission(
        client,
        payload,
        idempotency_key,
        phase,
        item.application.source_system,
        is_retry=False,
    )

    successes = 0
    replays = 0
    errors = 0
    high_risk_count = 0
    initial_succeeded = False
    is_transient = status_code is None or status_code >= 500
    will_retry = (item.retry or is_transient) and not stop_event.is_set()

    if status_code == 201 and body is not None:
        initial_succeeded = True
        successes += 1
        high_risk_count += _record_created_submission(
            body, phase=phase, source_system=item.application.source_system
        )
    elif status_code == 200:
        replays += 1
    elif not is_transient or not will_retry:
        # Defer transient error accounting until after any retry finishes.
        errors += 1

    if will_retry:
        retry_status, retry_body = await _post_submission(
            client,
            payload,
            idempotency_key,
            phase,
            item.application.source_system,
            is_retry=True,
        )
        if retry_status == 200 and retry_body is not None:
            replays += 1
            logger.info(
                "traffic_submission_replayed",
                phase=phase.value,
                source_system=item.application.source_system,
                submission_id=retry_body.get("submission_id"),
                result_id=retry_body.get("result_id"),
                status_code=200,
            )
        elif (
            retry_status == 201
            and retry_body is not None
            and not initial_succeeded
        ):
            successes += 1
            high_risk_count += _record_created_submission(
                retry_body, phase=phase, source_system=item.application.source_system
            )
        elif is_transient or errors == 0:
            errors += 1

    return successes, replays, errors, high_risk_count


async def _run_phase(
    client: httpx.AsyncClient,
    planned_phase: PlannedPhase,
    *,
    company_cache: dict[str, UUID],
    stop_event: asyncio.Event,
    monotonic_clock: Callable[[], float],
    started_at: float,
    run_deadline: float,
    interval: float,
    global_index: int,
) -> tuple[PhaseSummary, int, bool]:
    """Execute one simulation phase with pacing and return (summary, global_index, stopped_early)."""
    attempted = 0
    successes = 0
    replays = 0
    errors = 0
    high_risk_count = 0
    stopped_early = False

    for item in planned_phase.items:
        if stop_event.is_set() or monotonic_clock() >= run_deadline:
            stopped_early = True
            break

        if global_index > 0:
            target_time = min(started_at + global_index * interval, run_deadline)
            delay = target_time - monotonic_clock()
            if await _wait_for_next_slot(delay, stop_event):
                stopped_early = True
                break
            if monotonic_clock() >= run_deadline:
                stopped_early = True
                break

        global_index += 1
        attempted += 1

        company_id = await _resolve_company_id(
            client,
            item.application.tax_id,
            company_cache,
            planned_phase.phase,
        )
        if company_id is None:
            errors += 1
            continue

        item_ok, item_replays, item_errors, item_high_risk = await _execute_submission(
            client,
            item,
            phase=planned_phase.phase,
            company_id=company_id,
            stop_event=stop_event,
        )
        successes += item_ok
        replays += item_replays
        errors += item_errors
        high_risk_count += item_high_risk

    summary = _build_phase_summary(
        planned_phase,
        attempted=attempted,
        successes=successes,
        replays=replays,
        errors=errors,
        high_risk_count=high_risk_count,
    )
    return summary, global_index, stopped_early


async def run_traffic(
    config: TrafficConfig,
    *,
    client: httpx.AsyncClient | None = None,
    stop_event: asyncio.Event | None = None,
    monotonic_clock: Callable[[], float] = time.monotonic,
) -> TrafficRunResult:
    """Execute a bounded, reproducible traffic simulation against the Business API."""
    applications = load_reference_applications(config.dataset_path)
    plan = build_submission_plan(applications, config)
    active_stop = stop_event or asyncio.Event()
    interval = 1.0 / config.rate
    started_at = monotonic_clock()
    run_deadline = started_at + config.duration
    company_cache: dict[str, UUID] = {}
    phase_summaries: list[PhaseSummary] = []
    stopped_early = False
    global_index = 0

    logger.info(
        "traffic_run_started",
        phase_mode=config.phase,
        rate=config.rate,
        duration=config.duration,
        seed=config.seed,
        retry_rate=config.retry_rate,
        dataset_rows=len(applications),
    )

    owns_client = client is None
    active_client = client or httpx.AsyncClient(
        base_url=config.base_url.rstrip("/"),
        timeout=config.request_timeout,
    )
    try:
        for planned_phase in plan:
            summary, global_index, stopped_early = await _run_phase(
                active_client,
                planned_phase,
                company_cache=company_cache,
                stop_event=active_stop,
                monotonic_clock=monotonic_clock,
                started_at=started_at,
                run_deadline=run_deadline,
                interval=interval,
                global_index=global_index,
            )
            phase_summaries.append(summary)
            if stopped_early:
                break
    finally:
        if owns_client:
            await active_client.aclose()

    logger.info(
        "traffic_run_completed",
        seed=config.seed,
        stopped_early=stopped_early,
        total_successes=sum(p.successes for p in phase_summaries),
        total_replays=sum(p.replays for p in phase_summaries),
        total_errors=sum(p.errors for p in phase_summaries),
    )
    return TrafficRunResult(
        seed=config.seed,
        stopped_early=stopped_early,
        phases=phase_summaries,
    )


async def _run_with_signals(config: TrafficConfig, *, repeat: bool) -> None:
    """Run sequential cycles until interrupted, preserving pacing across cycles."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop_event.set)
            installed.append(sig)
    try:
        while not stop_event.is_set():
            deadline = time.monotonic() + config.duration
            await run_traffic(config, stop_event=stop_event)
            if not repeat:
                break
            # The last submission starts one interval before the cycle ends.
            await _wait_for_next_slot(deadline - time.monotonic(), stop_event)
    finally:
        for sig in installed:
            with suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)


@app.command()
def main(
    base_url: Annotated[
        str,
        typer.Option(
            envvar="WCRS_API_BASE_URL",
            help="Base URL of the running Business API.",
        ),
    ] = "http://127.0.0.1:8000",
    dataset_path: Annotated[
        Path,
        typer.Option(help="Path to the Reference dataset JSONL file."),
    ] = DEFAULT_DATASET_PATH,
    phase: Annotated[
        PhaseMode,
        typer.Option(help="Traffic phase to execute: all, baseline, shifted, or recovery."),
    ] = PhaseMode.ALL,
    rate: Annotated[
        float,
        typer.Option(help="New submissions per second (> 0)."),
    ] = _DEFAULT_RATE,
    duration: Annotated[
        float,
        typer.Option(help="Duration of each cycle in seconds (> 0)."),
    ] = _DEFAULT_DURATION,
    repeat: Annotated[
        bool, typer.Option("--repeat", help="Repeat the selected phases until stopped.")
    ] = False,
    seed: Annotated[
        int,
        typer.Option(help="Random seed for reproducible sampling and retries."),
    ] = 42,
    shift_factor: Annotated[
        str,
        typer.Option(help="Multiplier for requested_amount during the shifted phase (>= 1.0)."),
    ] = "2.5",
    retry_rate: Annotated[
        float,
        typer.Option(help="Fraction of submissions retried with identical payload and key [0, 1]."),
    ] = 0.1,
    request_timeout: Annotated[
        float,
        typer.Option(help="Per-request HTTP timeout in seconds (> 0)."),
    ] = 5.0,
) -> None:
    """Run reproducible scoring traffic against the Business API."""
    runtime = RuntimeSettings()
    configure_logging(
        service="wcrs-traffic",
        environment=runtime.environment,
        build_version=runtime.build_version,
    )
    if not dataset_path.is_file():
        raise typer.BadParameter(
            f"Reference dataset file not found: {dataset_path}",
            param_hint="--dataset-path",
        )
    try:
        parsed_shift = Decimal(shift_factor)
    except InvalidOperation as exc:
        raise typer.BadParameter(
            "Must be a valid decimal number.",
            param_hint="--shift-factor",
        ) from exc
    if not parsed_shift.is_finite():
        raise typer.BadParameter(
            "Must be a finite decimal number.",
            param_hint="--shift-factor",
        )

    try:
        config = TrafficConfig(
            base_url=base_url,
            dataset_path=dataset_path,
            phase=phase.value,
            rate=rate,
            duration=duration,
            seed=seed,
            shift_factor=parsed_shift,
            retry_rate=retry_rate,
            request_timeout=request_timeout,
        )
    except ValidationError as exc:
        raise typer.BadParameter(str(exc)) from exc

    asyncio.run(_run_with_signals(config, repeat=repeat))


if __name__ == "__main__":
    app()
