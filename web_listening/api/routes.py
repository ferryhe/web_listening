from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone, timedelta
from functools import partial
import json
import os
from pathlib import Path
import stat
from typing import Annotated, Any, Iterator, List, Optional, TextIO
from urllib.parse import urlparse

from web_listening.blocks.governed_read import (
    AccessRejectedError,
    GOVERNED_READ_RUNTIME_ERRORS,
    access_rejection_payload,
    governed_read_failure_payload,
)

from fastapi import APIRouter, HTTPException, BackgroundTasks, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    ValidationError,
    field_serializer,
    field_validator,
)

from web_listening.blocks.acquisition_evidence import AcquisitionEvidenceError
from web_listening.blocks.acquisition_tools import (
    AcquisitionToolError,
    acquisition_tools_catalog,
    build_default_acquisition_profile_payload,
    probe_acquisition_url,
)
from web_listening.blocks.http_budget import (
    HttpBudgetError,
    HttpBudgetExhausted,
    HttpBudgetLimitConflict,
    HttpBudgetReceipt,
    HttpBudgetSpec,
    default_http_budget_path,
    http_budget_delivery_stage,
    read_http_budget,
)
from web_listening.blocks.job_orchestration import execute_job, persist_job_result
from web_listening.blocks.monitor_task import (
    build_default_task_path,
    build_monitor_task,
    render_yaml_text,
)
from web_listening.blocks.rescue import run_site_rescue
from web_listening.blocks.job_artifacts import (
    load_job_delivery_payload_or_raise,
    load_job_or_raise,
    load_latest_scope_manifest_artifact_or_create,
    load_latest_scope_report_artifact_or_raise,
    persist_manifest_job_stop,
)
from web_listening.blocks.scope_lookup import (
    ScopeNotFoundError,
    load_site_context_or_none,
    require_site_or_raise,
    resolve_scope_path_or_raise,
)
from web_listening.blocks.storage import Storage
from web_listening.config import settings
from web_listening.contracts import AcquisitionBatchResult, AcquisitionBatchResultV2
from web_listening.models import (
    AnalysisReport,
    Change,
    Document,
    Job,
    Site,
    SiteSnapshot,
)

router = APIRouter()

_ALLOWED_SCHEMES = {"http", "https"}


def _validate_url(url: str) -> None:
    """Raise HTTP 422 if *url* is not a valid http/https URL."""
    scheme = urlparse(url).scheme
    if scheme not in _ALLOWED_SCHEMES:
        raise HTTPException(
            status_code=422,
            detail=f"URL scheme '{scheme}' is not allowed; only http and https are accepted.",
        )


def _resolve_data_root() -> Path:
    return Path(settings.data_dir).resolve()


def _ensure_path_within_data_root(path: Path) -> Path:
    resolved = path.resolve()
    data_root = _resolve_data_root()
    try:
        resolved.relative_to(data_root)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=f"Path `{path}` must stay under `{data_root}`"
        ) from exc
    return resolved


def _safe_output_path(raw_path: str | None, *, default_path: Path) -> Path:
    if not raw_path:
        path = default_path
    else:
        candidate = Path(raw_path)
        path = (
            candidate if candidate.is_absolute() else _resolve_data_root() / candidate
        )
    if ".." in path.parts:
        raise HTTPException(status_code=422, detail="Path traversal is not allowed")
    return _ensure_path_within_data_root(path)


def _safe_input_path(raw_path: str | None) -> Path | None:
    if not raw_path:
        return None
    candidate = Path(raw_path)
    path = candidate if candidate.is_absolute() else _resolve_data_root() / candidate
    if ".." in path.parts:
        raise HTTPException(status_code=422, detail="Path traversal is not allowed")
    resolved = _ensure_path_within_data_root(path)
    if not resolved.exists():
        raise HTTPException(status_code=404, detail=f"Path `{resolved}` not found")
    if not resolved.is_file():
        raise HTTPException(status_code=422, detail=f"Path `{resolved}` must be a file")
    return resolved


@contextmanager
def _open_preview_input(raw_path: str) -> Iterator[TextIO]:
    data_root = _resolve_data_root()
    candidate = Path(raw_path)
    if ".." in candidate.parts:
        raise HTTPException(status_code=422, detail="Path traversal is not allowed")
    if candidate.is_absolute():
        try:
            relative = candidate.relative_to(data_root)
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail="Path must stay under the data root"
            ) from exc
    else:
        relative = candidate
    if not relative.parts:
        raise HTTPException(status_code=422, detail="Path must name a file")

    read_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        directory_fd = os.open(data_root, read_flags | os.O_DIRECTORY)
        stack.callback(os.close, directory_fd)
        for component in relative.parts[:-1]:
            directory_fd = os.open(
                component, read_flags | os.O_DIRECTORY, dir_fd=directory_fd
            )
            stack.callback(os.close, directory_fd)
        file_fd = os.open(
            relative.parts[-1], read_flags | os.O_NONBLOCK, dir_fd=directory_fd
        )
        try:
            if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                raise HTTPException(
                    status_code=422, detail="Path must be a regular file"
                )
            with os.fdopen(file_fd, encoding="utf-8", closefd=False) as stream:
                yield stream
        finally:
            os.close(file_fd)


def get_storage() -> Storage:
    return Storage(settings.db_path)


def _resolve_scope_path(scope_id: int, *, exact_identity: bool = False) -> Path:
    storage = get_storage()
    try:
        return resolve_scope_path_or_raise(
            storage, scope_id, data_dir=settings.data_dir, exact_identity=exact_identity,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        storage.close()


def _prepare_scope_execution_authority(
    scope_id: int,
    *,
    operation: str,
    scope_path: str,
    acquisition_profile_path: str,
    max_depth: int | None = None,
    max_pages: int | None = None,
    max_files: int | None = None,
    http_budget: HttpBudgetSpec | None = None,
):
    """Seal and admit complete execution authority before job mutation."""
    from web_listening.blocks.staged_workflow import prepare_scope_execution

    resolved_scope_path = _safe_input_path(scope_path)
    resolved_profile_path = _safe_input_path(acquisition_profile_path)
    assert resolved_scope_path is not None and resolved_profile_path is not None
    try:
        return prepare_scope_execution(
            operation=operation,
            scope_path=resolved_scope_path,
            acquisition_profile_path=resolved_profile_path,
            max_depth=max_depth,
            max_pages=max_pages,
            max_files=max_files,
            expected_scope_id=scope_id,
            **({"http_budget": http_budget} if http_budget is not None else {}),
        )
    except (FileNotFoundError, LookupError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _read_text_if_present(path_value: str) -> str:
    path = _ensure_path_within_data_root(Path(path_value))
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Artifact `{path}` not found")
    max_bytes = 512 * 1024
    if path.stat().st_size > max_bytes:
        raise HTTPException(
            status_code=413, detail=f"Artifact `{path}` is too large to inline"
        )
    return path.read_text(encoding="utf-8")


# ── Request bodies ──────────────────────────────────────────────────────────


class AddSiteRequest(BaseModel):
    url: str
    name: str = ""
    tags: List[str] = Field(default_factory=list)
    fetch_mode: str = "http"
    fetch_config_json: dict = Field(default_factory=dict)


class AnalyzeRequest(BaseModel):
    since_date: Optional[str] = None


class DownloadDocsRequest(BaseModel):
    institution: str
    url: Optional[str] = None


class AcquisitionDefaultProfileRequest(BaseModel):
    site_key: str
    allowed_domains: List[str] = Field(default_factory=list)
    allow_stealth_browser: bool = False
    require_authorized_access: bool = False


class AcquisitionProbeRequest(BaseModel):
    url: str
    site_key: Optional[str] = None
    adapter: str = "web_http"
    profile_path: Optional[str] = None
    allowed_domains: List[str] = Field(default_factory=list)
    allow_stealth_browser: bool = False
    require_authorized_access: bool = False


class AcquisitionExecutionPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_path: StrictStr
    profile_path: Optional[StrictStr] = None


class AcquisitionExecutionPreviewError(BaseModel):
    code: str
    field: str
    message: str


class AcquisitionExecutionPreviewResponse(BaseModel):
    schema_version: str
    ok: bool
    plan: Optional[dict[str, Any]] = None
    error: Optional[AcquisitionExecutionPreviewError] = None


class UpdateDocumentContentRequest(BaseModel):
    content_md: str
    content_md_status: str = "converted"


class RescueCheckRequest(BaseModel):
    expected_min_words: int = 50
    min_inventory_links: int = 5
    allow_browser: bool = True
    allow_official_feeds: bool = True
    sitemap_url: Optional[str] = None
    rss_url: Optional[str] = None
    browser_fetch_config: dict = Field(default_factory=dict)


class RescueAttemptResponse(BaseModel):
    strategy: str
    url: str
    fetch_mode: str
    status_code: Optional[int] = None
    final_url: str = ""
    request_user_agent: str = ""
    word_count: int = 0
    link_count: int = 0
    source_kind: str = ""
    passed: bool = False
    reason: str = ""
    head: str = ""
    error: str = ""


class RescueCheckResponse(BaseModel):
    site_id: int
    site_name: str
    monitor_url: str
    primary_strategy: str
    resolved_strategy: str = ""
    resolved: bool
    attempts: List[RescueAttemptResponse]
    winning_snapshot: Optional[SiteSnapshot] = None


class CreateMonitorTaskRequest(BaseModel):
    task_name: str
    site_url: str
    task_description: str
    goal: str
    focus_topics: List[str] = Field(default_factory=list)
    must_track_prefixes: List[str] = Field(default_factory=list)
    exclude_prefixes: List[str] = Field(default_factory=list)
    prefer_file_types: List[str] = Field(default_factory=list)
    must_download_patterns: List[str] = Field(default_factory=list)
    severity_policy: Optional[List[dict[str, object]]] = None
    change_severity_rules: Optional[dict[str, str]] = None
    handoff_requirements: List[str] = Field(default_factory=list)
    notes: List[str] = Field(default_factory=list)
    report_style: str = "briefing"
    output_path: Optional[str] = None


class BootstrapScopeRequest(BaseModel):
    scope_path: StrictStr
    acquisition_profile_path: StrictStr
    http_budget: HttpBudgetSpec | None = None
    download_files: bool = False
    refresh_existing: bool = False
    max_depth: Optional[int] = None
    max_pages: Optional[int] = None
    max_files: Optional[int] = None
    report_path: Optional[str] = None
    summary_path: Optional[str] = None
    include_summary: bool = False


class RunScopeRequest(BaseModel):
    scope_path: StrictStr
    acquisition_profile_path: StrictStr
    http_budget: HttpBudgetSpec | None = None
    download_files: bool = False
    max_depth: Optional[int] = None
    max_pages: Optional[int] = None
    max_files: Optional[int] = None
    report_path: Optional[str] = None


class ReportScopeRequest(BaseModel):
    task_path: Optional[str] = None
    run_id: Optional[int] = None
    output_path: Optional[str] = None
    output_format: str = "md"
    acquisition_profile_path: Optional[str] = None
    capture_attempt_path: Optional[str] = None


class ArtifactEnvelope(BaseModel):
    job: Job
    artifact_path: str
    content: str
    report_payload: Optional[dict[str, object]] = None


class JobDeliveryPayload(BaseModel):
    contract_version: str
    job: dict[str, object]
    error: dict[str, object]
    artifacts: dict[str, object]
    artifact_contract: dict[str, object]
    next_action: str
    acquisition_result: Optional[AcquisitionBatchResult] = None
    acquisition_result_v2: Optional[AcquisitionBatchResultV2] = None

    @field_validator("acquisition_result_v2", mode="before")
    @classmethod
    def validate_acquisition_result_v2(cls, value):
        if value is None or isinstance(value, AcquisitionBatchResultV2):
            return value
        return AcquisitionBatchResultV2.model_validate_json(json.dumps(value))

    @field_serializer("acquisition_result_v2")
    def serialize_acquisition_result_v2(self, value):
        return value.model_dump(mode="json", exclude_none=True) if value is not None else None

    @field_validator("acquisition_result", mode="before")
    @classmethod
    def validate_acquisition_result(cls, value):
        if value is None or isinstance(value, AcquisitionBatchResult):
            return value
        return AcquisitionBatchResult.model_validate_json(
            json.dumps(value, sort_keys=True, separators=(",", ":"))
        )


class JobWebhookRegistrationRequest(BaseModel):
    target_url: str
    event_types: List[str] = Field(default_factory=lambda: ["job.completed"])
    secret_hint: str = ""
    active: bool = True


class JobWebhookRegistrationResponse(BaseModel):
    registration_id: str
    target_url: str
    event_types: List[str]
    active: bool
    delivery_mode: str
    sample_payload: JobDeliveryPayload


def _serialize_report_payload(report: object) -> Optional[dict[str, object]]:
    if hasattr(report, "to_dict") and callable(getattr(report, "to_dict")):
        payload = report.to_dict()
        return payload if isinstance(payload, dict) else None
    if hasattr(report, "model_dump") and callable(getattr(report, "model_dump")):
        payload = report.model_dump(mode="json")
        return payload if isinstance(payload, dict) else None
    if isinstance(report, dict):
        return report
    return None


# ── Acquisition ─────────────────────────────────────────────────────────────


class ArticleContentFetchRequest(BaseModel):
    http_budget: HttpBudgetSpec | None = None
    scope_path: str | None = None
    prior_attempts: list[dict[str, Any]] | None = None
    url: str
    profile: dict[str, Any] | None = None
    profile_path: str | None = None
    site_key: str | None = None
    goal_preset: str = "page_text"
    quality_gates: dict[str, Any] | None = None
    safety: dict[str, Any] | None = None
    allowed_domains: list[str] | str | None = None
    inline_content_limit: int = 2_000
    output_dir: str | None = None


@router.post("/acquisition/article-content/fetch")
def fetch_article_content_endpoint(body: ArticleContentFetchRequest):
    from web_listening.mcp.tools import web_listening_fetch_article_content

    payload = body.model_dump(exclude={"http_budget"})
    if body.http_budget is not None:
        payload["http_budget"] = body.http_budget
    if body.profile_path:
        payload["profile_path"] = str(_safe_input_path(body.profile_path))
    if body.scope_path:
        payload["scope_path"] = str(_safe_input_path(body.scope_path))
    return web_listening_fetch_article_content(**payload)


@router.get("/acquisition/tools")
def get_acquisition_tools():
    return acquisition_tools_catalog()


@router.post("/acquisition/profiles/default")
def build_default_acquisition_profile_endpoint(body: AcquisitionDefaultProfileRequest):
    try:
        return build_default_acquisition_profile_payload(
            site_key=body.site_key,
            allowed_domains=body.allowed_domains,
            allow_stealth_browser=body.allow_stealth_browser,
            require_authorized_access=body.require_authorized_access,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/acquisition/probe")
def probe_acquisition_endpoint(body: AcquisitionProbeRequest):
    resolved_profile_path = (
        str(_safe_input_path(body.profile_path)) if body.profile_path else None
    )
    try:
        return probe_acquisition_url(
            url=body.url,
            site_key=body.site_key,
            adapter_id=body.adapter,
            profile_path=resolved_profile_path,
            allowed_domains=body.allowed_domains or None,
            allow_stealth_browser=body.allow_stealth_browser,
            require_authorized_access=body.require_authorized_access,
        )
    except AcquisitionToolError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post(
    "/acquisition/execution-plans/preview",
    response_model=AcquisitionExecutionPreviewResponse,
    responses={422: {"model": AcquisitionExecutionPreviewResponse}},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": AcquisitionExecutionPreviewRequest.model_json_schema()
                }
            },
        }
    },
)
async def preview_acquisition_execution_plan_endpoint(request: Request):
    from web_listening.blocks.acquisition_execution_plan import (
        AcquisitionExecutionPlanError,
        compile_acquisition_execution_plan,
        failure_envelope,
        preview_envelope,
    )
    from web_listening.blocks.acquisition_profile import load_acquisition_profile
    from web_listening.blocks.monitor_scope_planner import load_monitor_scope_plan
    from web_listening.executors.registry import default_preview_registry
    from web_listening.site_skill_registry import resolve_site_skill_contract

    try:
        raw_body = await request.json()
        body = AcquisitionExecutionPreviewRequest.model_validate(raw_body)
        with _open_preview_input(body.scope_path) as scope_stream:
            scope = load_monitor_scope_plan(scope_stream, strict_limits=True)
        if body.profile_path:
            with _open_preview_input(body.profile_path) as profile_stream:
                profile = load_acquisition_profile(profile_stream, strict=True)
        else:
            profile = None
        governed = any(
            str(scope.based_on.get(key, "")).strip()
            for key in (
                "acquisition_profile_id",
                "site_skill_version",
                "site_skill_package_sha256",
                "site_skill_recipe_id",
                "site_skill_script_sha256",
                "executor_version",
            )
        )
        skill = (
            resolve_site_skill_contract(
                site_key=scope.site_key,
                version=str(scope.based_on.get("site_skill_version", "")),
                package_sha256=str(scope.based_on.get("site_skill_package_sha256", "")),
            )
            if governed
            else None
        )
        return preview_envelope(
            compile_acquisition_execution_plan(
                scope, profile, skill, default_preview_registry()
            )
        )
    except AcquisitionExecutionPlanError as exc:
        return JSONResponse(status_code=422, content=failure_envelope(exc))
    except (HTTPException, ValidationError, OSError, ValueError, LookupError):
        error = AcquisitionExecutionPlanError(
            "input.invalid", "preview input is invalid"
        )
        return JSONResponse(status_code=422, content=failure_envelope(error))


# ── Sites ───────────────────────────────────────────────────────────────────


@router.get("/sites", response_model=List[Site])
def list_sites():
    storage = get_storage()
    try:
        return storage.list_sites()
    finally:
        storage.close()


@router.post("/sites", response_model=Site, status_code=201)
def add_site(body: AddSiteRequest):
    _validate_url(body.url)
    storage = get_storage()
    try:
        site = storage.add_site(
            Site(
                url=body.url,
                name=body.name or body.url,
                tags=body.tags,
                fetch_mode=body.fetch_mode,
                fetch_config_json=body.fetch_config_json,
            )
        )
        return site
    finally:
        storage.close()


@router.get("/sites/{site_id}", response_model=Site)
def get_site(site_id: int):
    storage = get_storage()
    try:
        return require_site_or_raise(storage, site_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        storage.close()


@router.get("/sites/{site_id}/snapshots/latest", response_model=SiteSnapshot)
def get_latest_snapshot(site_id: int):
    storage = get_storage()
    try:
        require_site_or_raise(storage, site_id)
        snapshot = storage.get_latest_snapshot(site_id)
        if not snapshot:
            raise HTTPException(status_code=404, detail="Snapshot not found")
        return snapshot
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        storage.close()


@router.post("/sites/{site_id}/rescue-check", response_model=RescueCheckResponse)
def rescue_check_site(site_id: int, body: RescueCheckRequest):
    raise HTTPException(
        status_code=409,
        detail="legacy rescue target reads are disabled; use governed scoped execution",
    )
    if body.sitemap_url is not None:
        _validate_url(body.sitemap_url)
    if body.rss_url is not None:
        _validate_url(body.rss_url)

    storage = get_storage()
    try:
        site = require_site_or_raise(storage, site_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        storage.close()

    result = run_site_rescue(
        site,
        expected_min_words=body.expected_min_words,
        min_inventory_links=body.min_inventory_links,
        allow_browser=body.allow_browser,
        allow_official_feeds=body.allow_official_feeds,
        sitemap_url=body.sitemap_url,
        rss_url=body.rss_url,
        browser_fetch_config=body.browser_fetch_config,
    )
    attempts = [
        RescueAttemptResponse(
            strategy=attempt.strategy,
            url=attempt.url,
            fetch_mode=attempt.fetch_mode,
            status_code=attempt.status_code,
            final_url=attempt.final_url,
            request_user_agent=attempt.request_user_agent,
            word_count=attempt.word_count,
            link_count=attempt.link_count,
            source_kind=attempt.source_kind,
            passed=attempt.passed,
            reason=attempt.reason,
            head=attempt.head,
            error=attempt.error,
        )
        for attempt in result.attempts
    ]
    winning_attempt = result.winning_attempt
    return RescueCheckResponse(
        site_id=site.id,
        site_name=site.name,
        monitor_url=site.url,
        primary_strategy=result.primary_strategy,
        resolved_strategy=result.resolved_strategy,
        resolved=result.resolved,
        attempts=attempts,
        winning_snapshot=winning_attempt.snapshot
        if winning_attempt is not None
        else None,
    )


@router.delete("/sites/{site_id}", status_code=204)
def deactivate_site(site_id: int):
    storage = get_storage()
    try:
        require_site_or_raise(storage, site_id)
        storage.deactivate_site(site_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        storage.close()


@router.post("/monitor-tasks", response_model=Job, status_code=201)
def create_monitor_task(body: CreateMonitorTaskRequest):
    _validate_url(body.site_url)
    started = datetime.now(timezone.utc)
    task = build_monitor_task(
        task_name=body.task_name,
        site_url=body.site_url.strip(),
        task_description=body.task_description,
        goal=body.goal,
        focus_topics=body.focus_topics,
        must_track_prefixes=body.must_track_prefixes,
        exclude_prefixes=body.exclude_prefixes,
        prefer_file_types=body.prefer_file_types,
        must_download_patterns=body.must_download_patterns,
        severity_policy=body.severity_policy,
        change_severity_rules=body.change_severity_rules,
        handoff_requirements=body.handoff_requirements,
        notes=body.notes,
        report_style=body.report_style,
    )
    output_path = _safe_output_path(
        body.output_path,
        default_path=build_default_task_path(
            task.task_name, data_dir=settings.data_dir
        ),
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_yaml_text(task), encoding="utf-8")
    return persist_job_result(
        job_type="monitor_task.create",
        produced_artifacts={
            "task_path": str(output_path),
            "task_name": task.task_name,
            "site_url": task.site_url,
        },
        accepted_at=started,
        started_at=started,
        finished_at=datetime.now(timezone.utc),
    )


@router.get("/jobs/{job_id}", response_model=Job)
def get_job(job_id: int):
    try:
        return load_job_or_raise(db_path=settings.db_path, job_id=job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/jobs/{job_id}/payload", response_model=JobDeliveryPayload)
def get_job_payload(job_id: int):
    try:
        return JobDeliveryPayload(
            **load_job_delivery_payload_or_raise(
                db_path=settings.db_path, job_id=job_id
            )
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/webhooks/job-deliveries",
    response_model=JobWebhookRegistrationResponse,
    status_code=201,
)
def register_job_webhook(body: JobWebhookRegistrationRequest):
    _validate_url(body.target_url)
    sample_job = Job(
        job_id=0,
        job_type="scope.run",
        status="completed",
        stage="completed",
        stage_message="Sample completion payload.",
        progress=100,
        produced_artifacts={"report_path": "data/reports/sample.md"},
        artifact_summary={
            "artifact_count": 1,
            "artifact_keys": ["report_path"],
            "path_keys": ["report_path"],
            "has_artifacts": True,
        },
    )
    return JobWebhookRegistrationResponse(
        registration_id="job-webhook-stub",
        target_url=body.target_url,
        event_types=body.event_types or ["job.completed"],
        active=body.active,
        delivery_mode="stub",
        sample_payload=JobDeliveryPayload(**sample_job.to_delivery_payload()),
    )


@router.get("/http-budget-status", response_model=list[HttpBudgetReceipt])
def get_http_budget_status(budget_id: str, operation_id: str | None = None):
    """Read persisted allowance use without starting an operation."""
    try:
        return read_http_budget(default_http_budget_path(), budget_id, operation_id=operation_id)
    except HttpBudgetError as exc:
        return JSONResponse(status_code=502, content=governed_read_failure_payload(exc))


def _http_budget_error_headers(error: BaseException, *, prepared=None) -> dict[str, str] | None:
    operation_id = getattr(error, "http_budget_operation_id", None)
    if operation_id is None and (usage := getattr(prepared, "http_budget", None)) is not None:
        operation_id = usage.operation_id
    return {"X-HTTP-Budget-Operation-ID": operation_id} if operation_id is not None else None


@router.post(
    "/monitor-scopes/{scope_id}/bootstrap", response_model=Job, status_code=201
)
def bootstrap_monitor_scope(scope_id: int, body: BootstrapScopeRequest):
    from web_listening.blocks.staged_workflow import (
        InitialAcquisitionRejected,
        bootstrap_scope as staged_bootstrap_scope,
    )

    prepared = None
    artifacts = None
    try:
        prepared = _prepare_scope_execution_authority(
            scope_id,
            operation="bootstrap",
            scope_path=body.scope_path,
            acquisition_profile_path=body.acquisition_profile_path,
            max_depth=body.max_depth,
            max_pages=body.max_pages,
            max_files=body.max_files,
            **({"http_budget": body.http_budget} if body.http_budget is not None else {}),
        )

        def _runner(progress):
            nonlocal artifacts
            progress.update(
                stage="loading_scope",
                stage_message="Using sealed scope authority for bootstrap.",
                progress=10,
            )
            progress.update(
                status="running",
                stage="executing_workflow",
                stage_message="Running bootstrap workflow.",
                progress=45,
            )
            artifacts = staged_bootstrap_scope(
                prepared=prepared,
                download_files=body.download_files,
                refresh_existing=body.refresh_existing,
                report_path=body.report_path,
                summary_path=body.summary_path,
                include_summary=body.include_summary,
            )
            progress.update(
                stage="writing_artifacts",
                stage_message="Persisting bootstrap artifacts.",
                progress=90,
            )
            first = artifacts.results[0] if artifacts.results else None
            receipt = getattr(artifacts, "http_budget", None)
            produced_artifacts = {
                "scope_path": str(prepared.scope_path),
                "report_path": str(artifacts.report_path),
                **(
                    {"summary_path": str(artifacts.summary_path)}
                    if artifacts.summary_path
                    else {}
                ),
            }
            return {
                "http_budget": receipt,
                "scope_id": receipt["scope_id"] if receipt is not None else (first.scope_id if first else scope_id),
                "run_id": receipt["run_id"] if receipt is not None else (first.run_id if first else None),
                "produced_artifacts": produced_artifacts,
            }

        usage = getattr(prepared, "http_budget", None)
        return execute_job(
            job_type="scope.bootstrap",
            scope_id=scope_id,
            runner=_runner,
            defer_persistence=True,
            **({"http_budget_operation": usage} if usage is not None else {}),
        )
    except AccessRejectedError as exc:
        status_code = 403 if exc.envelope.outcome == "reject" else 502
        return JSONResponse(
            status_code=status_code,
            content=access_rejection_payload(exc),
            headers=(
                {"X-HTTP-Budget-Operation-ID": exc.http_budget_operation_id}
                if exc.http_budget_operation_id is not None else None
            ),
        )
    except GOVERNED_READ_RUNTIME_ERRORS as exc:
        return JSONResponse(
            status_code=429 if isinstance(exc, HttpBudgetExhausted) else 502,
            content=governed_read_failure_payload(exc),
        )
    except InitialAcquisitionRejected as exc:
        headers = (
            {"X-HTTP-Budget-Operation-ID": exc.http_budget.operation_id}
            if exc.http_budget is not None else None
        )
        raise HTTPException(status_code=500, detail=str(exc), headers=headers) from exc
    except HTTPException:
        raise
    except Exception as exc:
        if artifacts is not None and (usage := getattr(prepared, "http_budget", None)) is not None:
            usage.record_delivery_failure(exc, "persisting_job")
        headers = _http_budget_error_headers(exc, prepared=prepared)
        raise HTTPException(status_code=500, detail=str(exc), headers=headers) from exc
    finally:
        if prepared is not None:
            prepared.close()


@router.post("/monitor-scopes/{scope_id}/run", response_model=Job, status_code=201)
def run_monitor_scope(scope_id: int, body: RunScopeRequest):
    from web_listening.blocks.scope_lookup import HistoricalScopeMismatchError
    from web_listening.blocks.staged_workflow import ArchiveRunDeliveryError, InitialAcquisitionRejected
    from web_listening.blocks.staged_workflow import run_scope as staged_run_scope

    prepared = None
    artifacts = None
    try:
        prepared = _prepare_scope_execution_authority(
            scope_id,
            operation="run",
            scope_path=body.scope_path,
            acquisition_profile_path=body.acquisition_profile_path,
            max_depth=body.max_depth,
            max_pages=body.max_pages,
            max_files=body.max_files,
            **({"http_budget": body.http_budget} if body.http_budget is not None else {}),
        )

        def _runner(progress):
            nonlocal artifacts
            progress.update(
                stage="loading_scope",
                stage_message="Using sealed scope authority for incremental run.",
                progress=10,
            )
            progress.update(
                status="running",
                stage="executing_workflow",
                stage_message="Running incremental workflow.",
                progress=50,
            )
            artifacts = staged_run_scope(
                prepared=prepared,
                download_files=body.download_files,
                report_path=body.report_path,
            )
            progress.update(
                stage="writing_artifacts",
                stage_message="Persisting run artifacts.",
                progress=90,
            )
            return {
                "http_budget": getattr(artifacts, "http_budget", None),
                "scope_id": artifacts.result.scope_id or scope_id,
                "run_id": artifacts.result.run_id,
                "acquisition_result_v2": getattr(artifacts, "acquisition_result_v2", None),
                "produced_artifacts": {
                    "scope_path": str(prepared.scope_path),
                    "report_path": str(artifacts.report_path),
                },
            }

        usage = getattr(prepared, "http_budget", None)
        return execute_job(
            job_type="scope.run",
            scope_id=scope_id,
            runner=_runner,
            defer_persistence=True,
            **({"http_budget_operation": usage} if usage is not None else {}),
        )
    except AccessRejectedError as exc:
        status_code = 403 if exc.envelope.outcome == "reject" else 502
        return JSONResponse(
            status_code=status_code,
            content=access_rejection_payload(exc),
            headers=(
                {"X-HTTP-Budget-Operation-ID": exc.http_budget_operation_id}
                if exc.http_budget_operation_id is not None else None
            ),
        )
    except GOVERNED_READ_RUNTIME_ERRORS as exc:
        return JSONResponse(
            status_code=429 if isinstance(exc, HttpBudgetExhausted) else 502,
            content=governed_read_failure_payload(exc),
        )
    except InitialAcquisitionRejected as exc:
        headers = (
            {"X-HTTP-Budget-Operation-ID": exc.http_budget.operation_id}
            if exc.http_budget is not None else None
        )
        raise HTTPException(status_code=500, detail=str(exc), headers=headers) from exc
    except HTTPException:
        raise
    except HistoricalScopeMismatchError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        if isinstance(exc, ArchiveRunDeliveryError):
            prepared = None
            return JSONResponse(status_code=500, content=exc.to_delivery_payload())
        if artifacts is not None and getattr(artifacts, "archive_backed", False):
            failure = artifacts.delivery_error(prepared.scope_path, "persisting_job", exc)
            return JSONResponse(status_code=500, content=failure.to_delivery_payload())
        if artifacts is not None and (usage := getattr(prepared, "http_budget", None)) is not None:
            usage.record_delivery_failure(exc, "persisting_job")
        headers = _http_budget_error_headers(exc, prepared=prepared)
        raise HTTPException(status_code=500, detail=str(exc), headers=headers) from exc
    finally:
        if prepared is not None:
            prepared.close()


@router.post("/monitor-scopes/{scope_id}/report", response_model=Job, status_code=201)
def report_monitor_scope(scope_id: int, body: ReportScopeRequest):
    from web_listening.blocks.staged_workflow import report_scope as staged_report_scope

    normalized_format = (body.output_format or "md").strip().lower()
    if normalized_format not in {"md", "yaml"}:
        raise HTTPException(
            status_code=422, detail="output_format must be one of: md, yaml"
        )

    def _runner(progress):
        progress.update(
            stage="loading_scope",
            stage_message="Resolving scope plan and report inputs.",
            progress=10,
        )
        scope_path = _resolve_scope_path(scope_id)
        resolved_task_path = (
            str(_safe_input_path(body.task_path)) if body.task_path else None
        )
        resolved_acquisition_profile_path = (
            str(_safe_input_path(body.acquisition_profile_path))
            if body.acquisition_profile_path
            else None
        )
        resolved_capture_attempt_path = (
            str(_safe_input_path(body.capture_attempt_path))
            if body.capture_attempt_path
            else None
        )
        resolved_output_path = (
            str(
                _safe_output_path(
                    body.output_path,
                    default_path=settings.data_dir
                    / "reports"
                    / f"tracking_report_scope_{scope_id}.{normalized_format}",
                )
            )
            if body.output_path
            else None
        )
        progress.update(
            status="running",
            stage="executing_workflow",
            stage_message="Building tracking report.",
            progress=55,
        )
        artifacts = staged_report_scope(
            scope_path=scope_path,
            task_path=resolved_task_path,
            run_id=body.run_id,
            output_path=resolved_output_path,
            output_format=normalized_format,
            acquisition_profile_path=resolved_acquisition_profile_path,
            capture_attempt_path=resolved_capture_attempt_path,
        )
        progress.update(
            stage="writing_artifacts",
            stage_message="Persisting tracking report artifacts.",
            progress=90,
        )
        serialized_report_payload = _serialize_report_payload(artifacts.report)
        report_run_id = getattr(artifacts.report, "run_id", None)
        if report_run_id is None and isinstance(serialized_report_payload, dict):
            report_run_id = serialized_report_payload.get("run_id")
        return {
            "scope_id": scope_id,
            "run_id": report_run_id,
            "produced_artifacts": {
                "scope_path": str(scope_path),
                "task_path": resolved_task_path or "",
                "output_path": str(artifacts.output_path),
                "output_format": artifacts.output_format,
                **(
                    {"acquisition_profile_path": resolved_acquisition_profile_path}
                    if resolved_acquisition_profile_path
                    else {}
                ),
                **(
                    {"capture_attempt_path": resolved_capture_attempt_path}
                    if resolved_capture_attempt_path
                    else {}
                ),
                "report_payload": serialized_report_payload,
            },
        }

    try:
        return execute_job(job_type="scope.report", scope_id=scope_id, runner=_runner)
    except HTTPException:
        raise
    except AcquisitionEvidenceError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get(
    "/monitor-scopes/{scope_id}/reports/latest", response_model=ArtifactEnvelope
)
def get_latest_scope_report(scope_id: int):
    try:
        envelope = load_latest_scope_report_artifact_or_raise(
            db_path=settings.db_path, scope_id=scope_id
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ArtifactEnvelope(
        job=envelope.job,
        artifact_path=envelope.artifact_path,
        content=_read_text_if_present(envelope.artifact_path),
        report_payload=envelope.report_payload,
    )


@router.get(
    "/monitor-scopes/{scope_id}/manifest/latest", response_model=ArtifactEnvelope
)
def get_latest_scope_manifest(
    scope_id: int,
    response: Response,
    http_budget_id: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    http_budget_limit: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
):
    from web_listening.blocks.staged_workflow import (
        export_manifest as staged_export_manifest,
    )

    if (http_budget_id is None) != (http_budget_limit is None):
        raise HTTPException(status_code=422, detail="Supply http_budget_id and http_budget_limit together.")
    http_budget = (
        HttpBudgetSpec(budget_id=http_budget_id, limit=http_budget_limit)
        if http_budget_id is not None and http_budget_limit is not None else None
    )
    usage = None
    try:
        if http_budget is not None:
            http_budget.open().check_existing_limit()
        envelope = load_latest_scope_manifest_artifact_or_create(
            db_path=settings.db_path,
            scope_id=scope_id,
            resolve_scope_path=(
                partial(_resolve_scope_path, exact_identity=True) if http_budget is not None else _resolve_scope_path
            ),
            export_manifest=staged_export_manifest,
            http_budget=http_budget,
        )
        usage = envelope.http_budget_operation
        try:
            with http_budget_delivery_stage(usage, "reading_artifact"):
                content = _read_text_if_present(envelope.artifact_path)
        except BaseException:
            if usage is not None:
                persist_manifest_job_stop(db_path=settings.db_path, job=envelope.job)
            raise
        else:
            if usage is not None:
                usage.finish("completed")
                envelope.job = persist_manifest_job_stop(db_path=settings.db_path, job=envelope.job)
    except HttpBudgetLimitConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HttpBudgetError as exc:
        headers = _http_budget_error_headers(exc)
        if headers is None and usage is not None:
            headers = {"X-HTTP-Budget-Operation-ID": usage.operation_id}
        return JSONResponse(status_code=502, content=governed_read_failure_payload(exc), headers=headers)
    except ScopeNotFoundError as exc:
        if http_budget is None:
            raise
        raise HTTPException(status_code=404, detail=str(exc), headers=_http_budget_error_headers(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc), headers=_http_budget_error_headers(exc)) from exc
    except HTTPException as exc:
        if headers := _http_budget_error_headers(exc):
            exc.headers = {**(exc.headers or {}), **headers}
        raise
    except Exception as exc:
        if headers := _http_budget_error_headers(exc):
            raise HTTPException(status_code=500, detail=str(exc), headers=headers) from exc
        raise
    if usage is not None:
        response.headers["X-HTTP-Budget-Operation-ID"] = usage.operation_id
    return ArtifactEnvelope(
        job=envelope.job,
        artifact_path=envelope.artifact_path,
        content=content,
        report_payload=envelope.report_payload,
    )


@router.post("/sites/{site_id}/check")
def check_site(site_id: int, background_tasks: BackgroundTasks):
    raise HTTPException(
        status_code=409,
        detail="legacy check target reads are disabled; use governed scoped execution",
    )
    storage = get_storage()
    try:
        require_site_or_raise(storage, site_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        storage.close()

    background_tasks.add_task(_do_check, site_id)
    return {"status": "check queued", "site_id": site_id}


def _do_check(site_id: int):
    from web_listening.blocks.crawler import Crawler
    from web_listening.blocks.diff import (
        compute_diff,
        find_document_links,
        find_new_links,
        select_compare_text,
    )
    from web_listening.models import Change

    storage = get_storage()
    context = load_site_context_or_none(storage, site_id)
    if context is None:
        storage.close()
        return
    site = context.site

    try:
        with Crawler() as crawler:
            new_snap = crawler.snapshot(site)
            old_snap = context.latest_snapshot

            if old_snap:
                has_changed, diff_snippet = compute_diff(
                    select_compare_text(
                        fit_markdown=old_snap.fit_markdown,
                        markdown=old_snap.markdown,
                        content_text=old_snap.content_text,
                    ),
                    select_compare_text(
                        fit_markdown=new_snap.fit_markdown,
                        markdown=new_snap.markdown,
                        content_text=new_snap.content_text,
                    ),
                )
                if has_changed:
                    storage.add_change(
                        Change(
                            site_id=site.id,
                            detected_at=datetime.now(timezone.utc),
                            change_type="new_content",
                            summary=f"Content changed on {site.name}",
                            diff_snippet=diff_snippet,
                        )
                    )

                new_links = find_new_links(old_snap.links, new_snap.links)
                if new_links:
                    storage.add_change(
                        Change(
                            site_id=site.id,
                            detected_at=datetime.now(timezone.utc),
                            change_type="new_links",
                            summary=f"{len(new_links)} new links found",
                            diff_snippet="\n".join(new_links[:10]),
                        )
                    )

                doc_links = find_document_links(new_links)
                if doc_links:
                    storage.add_change(
                        Change(
                            site_id=site.id,
                            detected_at=datetime.now(timezone.utc),
                            change_type="new_document",
                            summary=f"{len(doc_links)} new document links",
                            diff_snippet="\n".join(doc_links[:10]),
                        )
                    )

            storage.add_snapshot(new_snap)
            storage.update_site_checked(site.id)
    except Exception as exc:
        import logging

        logging.getLogger(__name__).error(
            "Error during background check for site %s: %s", site_id, exc
        )
    finally:
        storage.close()


# ── Changes ─────────────────────────────────────────────────────────────────


@router.get("/changes", response_model=List[Change])
def list_changes(site_id: Optional[int] = None, since: Optional[str] = None):
    from dateutil import parser as dtparser

    storage = get_storage()
    try:
        since_dt = dtparser.parse(since) if since else None
        return storage.list_changes(site_id=site_id, since=since_dt)
    finally:
        storage.close()


# ── Documents ────────────────────────────────────────────────────────────────


@router.get("/documents", response_model=List[Document])
def list_documents(institution: Optional[str] = None, site_id: Optional[int] = None):
    storage = get_storage()
    try:
        return storage.list_documents(site_id=site_id, institution=institution)
    finally:
        storage.close()


@router.patch("/documents/{document_id}/content", response_model=Document)
def update_document_content(document_id: int, body: UpdateDocumentContentRequest):
    storage = get_storage()
    try:
        document = storage.update_document_content_md(
            document_id,
            content_md=body.content_md,
            content_md_status=body.content_md_status,
        )
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")
        return document
    finally:
        storage.close()


@router.post("/sites/{site_id}/download-docs")
def download_docs_for_site(
    site_id: int, body: DownloadDocsRequest, background_tasks: BackgroundTasks
):
    raise HTTPException(
        status_code=409,
        detail="legacy download target reads are disabled; use governed scoped execution",
    )
    if body.url is not None:
        _validate_url(body.url)
    storage = get_storage()
    try:
        require_site_or_raise(storage, site_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        storage.close()

    background_tasks.add_task(_do_download, site_id, body.institution, body.url)
    return {"status": "download queued", "site_id": site_id}


def _do_download(site_id: int, institution: str, url: Optional[str]):
    from web_listening.blocks.document import DocumentProcessor
    from web_listening.blocks.diff import find_document_links

    storage = get_storage()
    context = load_site_context_or_none(storage, site_id)
    if context is None:
        storage.close()
        return
    site = context.site

    urls_to_download = []
    if url:
        urls_to_download = [url]
    else:
        snap = context.latest_snapshot
        if snap:
            urls_to_download = find_document_links(snap.links)

    try:
        with DocumentProcessor(storage=storage) as proc:
            for doc_url in urls_to_download:
                try:
                    doc = proc.process(
                        doc_url,
                        site_id=site_id,
                        institution=institution,
                        page_url=site.url,
                    )
                    storage.add_document(doc)
                except Exception as exc:
                    import logging

                    logging.getLogger(__name__).error(
                        "Failed to download %s: %s", doc_url, exc
                    )
    finally:
        storage.close()


# ── Analysis ─────────────────────────────────────────────────────────────────


@router.post("/analyze", response_model=AnalysisReport)
def run_analysis(body: AnalyzeRequest):
    from web_listening.blocks.analyzer import Analyzer
    from dateutil import parser as dtparser

    storage = get_storage()
    try:
        period_end = datetime.now(timezone.utc)
        period_start = (
            dtparser.parse(body.since_date)
            if body.since_date
            else period_end - timedelta(days=7)
        )

        changes = storage.list_changes(since=period_start)
        analyzer = Analyzer()
        report = analyzer.analyze_changes(changes, period_start, period_end)
        return storage.add_analysis(report)
    finally:
        storage.close()


@router.get("/analyses", response_model=List[AnalysisReport])
def list_analyses():
    storage = get_storage()
    try:
        return storage.list_analyses()
    finally:
        storage.close()
