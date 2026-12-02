from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from pathlib import Path
import sqlite3
from typing import Callable, Optional

from web_listening.blocks import storage as tracking_storage
from web_listening.blocks.http_budget import (
    HttpBudgetError,
    HttpBudgetOperation,
    HttpBudgetSpec,
    default_http_budget_path,
    http_budget_delivery_stage,
    read_http_budget,
)
from web_listening.blocks.job_orchestration import _summarize_artifacts
from web_listening.models import Job


logger = logging.getLogger(__name__)


@dataclass(slots=True)
class JobArtifactEnvelopeData:
    job: Job
    artifact_path: str
    report_payload: Optional[dict[str, object]] = None
    http_budget_operation: HttpBudgetOperation | None = None


def _manifest_job_with_final_stop(db_path: str | Path, job: Job) -> Job:
    if job.job_type != "scope.manifest":
        return job
    receipt = job.artifact_summary.get("http_budget")
    if not isinstance(receipt, dict) or receipt.get("stop_reason") is not None:
        return job
    budget_id = receipt.get("budget_id")
    operation_id = receipt.get("operation_id")
    if not isinstance(budget_id, str) or not isinstance(operation_id, str):
        return job
    try:
        saved = read_http_budget(default_http_budget_path(db_path), budget_id, operation_id=operation_id)
    except (HttpBudgetError, ValueError):
        return job
    if not saved or saved[0]["stop_reason"] is None:
        return job
    # The job keeps its original balance even if other operations have used the allowance.
    summary = {**job.artifact_summary, "http_budget": {**receipt, "stop_reason": saved[0]["stop_reason"]}}
    return job.model_copy(update={"artifact_summary": summary})


def persist_manifest_job_stop(*, db_path: str | Path, job: Job) -> Job:
    """Save the final delivery stop while keeping a readable pending record if the write fails."""
    finalized = _manifest_job_with_final_stop(db_path, job)
    if finalized is not job and job.job_id is not None:
        try:
            with closing(tracking_storage.Storage(db_path)) as storage:
                storage.update_job(job.job_id, artifact_summary=finalized.artifact_summary)
        except (OSError, sqlite3.Error):
            logger.warning("Could not save HTTP allowance stop for manifest job %s", job.job_id, exc_info=True)
    return finalized


def load_job_or_raise(*, db_path: str | Path, job_id: int) -> Job:
    storage = tracking_storage.Storage(db_path)
    try:
        job = storage.get_job(job_id)
    finally:
        storage.close()
    if job is None:
        raise LookupError("Job not found")
    return _manifest_job_with_final_stop(db_path, job)


def load_job_delivery_payload_or_raise(*, db_path: str | Path, job_id: int) -> dict[str, object]:
    return load_job_or_raise(db_path=db_path, job_id=job_id).to_delivery_payload()


def load_latest_scope_report_artifact_or_raise(*, db_path: str | Path, scope_id: int) -> JobArtifactEnvelopeData:
    storage = tracking_storage.Storage(db_path)
    try:
        job = storage.get_latest_job(scope_id=scope_id, job_type="scope.report", status="completed")
    finally:
        storage.close()
    if job is None:
        raise LookupError("Completed report artifact not found")
    artifact_path = str(job.produced_artifacts.get("output_path") or "")
    if not artifact_path:
        raise LookupError("Completed report artifact path missing")
    report_payload = job.produced_artifacts.get("report_payload")
    if not isinstance(report_payload, dict):
        report_payload = None
    return JobArtifactEnvelopeData(
        job=job,
        artifact_path=artifact_path,
        report_payload=report_payload,
    )


def load_latest_scope_manifest_artifact_or_create(
    *,
    db_path: str | Path,
    scope_id: int,
    resolve_scope_path: Callable[[int], Path],
    export_manifest: Callable[..., object],
    http_budget: HttpBudgetSpec | None = None,
) -> JobArtifactEnvelopeData:
    storage = tracking_storage.Storage(db_path)
    try:
        job = storage.get_latest_job(scope_id=scope_id, job_type="scope.manifest")
    finally:
        storage.close()
    usage = None
    if job is None:
        scope_path = resolve_scope_path(scope_id)
        started = datetime.now(timezone.utc)
        artifacts = export_manifest(
            scope_path=scope_path,
            **({
                "http_budget": http_budget, "_defer_http_budget_finish": True, "_expected_scope_id": scope_id,
            } if http_budget is not None else {}),
        )
        usage = getattr(artifacts, "_http_budget_operation", None)
        with http_budget_delivery_stage(usage, "persisting_job"):
            produced_artifacts = {
                "scope_path": str(scope_path),
                "yaml_path": str(artifacts.yaml_path),
                "report_path": str(artifacts.report_path),
            }
            summary = _summarize_artifacts(produced_artifacts)
            if (receipt := getattr(artifacts, "http_budget", None)) is not None:
                summary["http_budget"] = receipt
            storage = tracking_storage.Storage(db_path)
            try:
                job = storage.add_job(
                    Job(
                        job_type="scope.manifest",
                        status="completed",
                        stage="completed",
                        progress=100,
                        scope_id=scope_id,
                        run_id=getattr(artifacts.manifest, "run_id", None),
                        produced_artifacts=produced_artifacts,
                        artifact_summary=summary,
                        accepted_at=started,
                        started_at=started,
                        finished_at=datetime.now(timezone.utc),
                    )
                )
            finally:
                storage.close()
    else:
        job = _manifest_job_with_final_stop(db_path, job)
    artifact_path = str(job.produced_artifacts.get("yaml_path") or "")
    if not artifact_path:
        raise LookupError("Manifest artifact path missing")
    return JobArtifactEnvelopeData(
        job=job,
        artifact_path=artifact_path,
        report_payload=None,
        http_budget_operation=usage,
    )
