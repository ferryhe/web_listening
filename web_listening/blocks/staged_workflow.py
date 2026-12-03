from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import base64
from importlib import import_module
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Any

from web_listening.blocks.bootstrap_summary import (
    render_markdown as render_bootstrap_summary_markdown,
)
from web_listening.blocks.bootstrap_summary import summarize_monitor_scope_bootstrap
from web_listening.blocks.acquisition_gateway import (
    AcquisitionOutcome,
    GovernedAcquisitionGateway,
    redact_persisted_value,
)
from web_listening.blocks.document_manifest import (
    build_scope_document_manifest,
    build_web_listening_manifest_v1,
    scope_run_has_link_changes,
    scope_run_archive_page_changes,
    scope_run_ordinary_page_changes,
    scope_run_archive_file_changes,
)
from web_listening.blocks.document_manifest import (
    render_markdown as render_manifest_markdown,
)
from web_listening.blocks.document_manifest import render_web_listening_manifest_json
from web_listening.blocks.document_manifest import (
    render_yaml_text as render_manifest_yaml,
)
from web_listening.blocks.document import DocumentProcessor
from web_listening.blocks.http_budget import (
    HttpBudgetOperation,
    HttpBudgetSpec,
    begin_http_budget,
    http_budget_delivery_stage,
)
from web_listening.blocks.monitor_scope_planner import (
    build_monitor_scope,
    load_monitor_scope_plan,
    load_section_selection,
)
from web_listening.blocks.monitor_scope_planner import MonitorScopePlan
from web_listening.blocks.monitor_scope_planner import monitor_scope_to_tree_target
from web_listening.blocks.monitor_scope_planner import (
    render_markdown as render_scope_markdown,
)
from web_listening.blocks.monitor_scope_planner import (
    render_yaml_text as render_scope_yaml,
)
from web_listening.blocks.scope_lookup import (
    HistoricalScopeMismatchError,
    ScopeNotFoundError,
    find_exact_scope_for_plan,
    find_scope_for_plan,
    historical_baseline_for_plan,
    scope_identity_fingerprint,
    scope_matches_plan_identity,
)
from web_listening.blocks.section_discovery import (
    CatalogSectionInventory,
    SectionDiscoverer,
)
from web_listening.blocks.section_discovery import (
    render_markdown as render_discovery_markdown,
)
from web_listening.blocks.section_discovery import render_yaml as render_discovery_yaml
from web_listening.blocks.storage import Storage, probe_historical_baselines
from web_listening.blocks.tracking_report import (
    build_default_report_path as build_tracking_report_path,
)
from web_listening.blocks.tracking_report import (
    build_tracking_report,
    render_markdown as render_tracking_report_markdown,
)
from web_listening.blocks.tracking_report import (
    render_yaml_text as render_tracking_report_yaml,
)
from web_listening.blocks.tracking_report import set_report_output_path
from web_listening.blocks.tree_bootstrap_workflow import (
    BootstrapResult,
    build_default_report_path as build_bootstrap_report_path,
    find_tree_scope,
    find_tree_site,
)
from web_listening.blocks.tree_bootstrap_workflow import (
    render_markdown as render_bootstrap_run_markdown,
)
from web_listening.blocks.tree_bootstrap_workflow import run_bootstrap
from web_listening.blocks.tree_crawler import CommittedTreeRunError, TreeCrawler, scope_run_file_digest_changes, canonicalize_tracked_url
from web_listening.blocks.tree_run_workflow import (
    RunResult,
    build_default_report_path as build_run_report_path,
)
from web_listening.blocks.tree_run_workflow import (
    render_markdown as render_run_markdown,
)
from web_listening.config import settings
from web_listening.contracts.acquisition_batch import (
    acquisition_batch_result_v2_from_scope_run,
)
from web_listening.models import CrawlScope, Job
from web_listening.tree_defaults import PRODUCTION_TREE_LIMITS
from web_listening.tree_targets import TreeTarget
from web_listening.tree_targets import filter_tree_targets, load_tree_targets


_OPTIONAL_BROWSER_RUNTIME_ERROR = "governed optional browser runtime unavailable"


def _sealed_web_http_limits(compiled) -> tuple[float, int]:
    """Return the one transport limit pair sealed into every HTTP plan step."""
    pairs: set[tuple[float, int]] = set()
    for step in compiled.steps:
        if str(step.get("executor_id")) != "web_http":
            continue
        limits = step.get("limits")
        if not isinstance(limits, Mapping):
            raise ValueError("sealed web_http limits are missing")
        timeout = limits.get("timeout_seconds")
        stdout = limits.get("stdout_bytes")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
            or isinstance(stdout, bool)
            or not isinstance(stdout, int)
            or stdout <= 0
        ):
            raise ValueError("sealed web_http limits must be positive and finite")
        pairs.add((float(timeout), stdout))
    if len(pairs) != 1:
        raise ValueError("sealed web_http limits must be complete and consistent")
    return next(iter(pairs))


def _sealed_gateway_limits(compiled) -> tuple[float, int]:
    """Return non-enlarging transport limits for all gateway-backed plan steps."""
    pairs: list[tuple[float, int]] = []
    for step in compiled.steps:
        if str(step.get("executor_id")) not in {"web_http", "browser_rendered"}:
            continue
        limits = step.get("limits")
        if not isinstance(limits, Mapping):
            raise ValueError("sealed gateway limits are missing")
        timeout = limits.get("timeout_seconds")
        stdout = limits.get("stdout_bytes")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
            or isinstance(stdout, bool)
            or not isinstance(stdout, int)
            or stdout <= 0
        ):
            raise ValueError("sealed gateway limits must be positive and finite")
        pairs.append((float(timeout), stdout))
    if not pairs:
        raise ValueError("sealed gateway limits require a gateway-backed plan step")
    return max(timeout for timeout, _ in pairs), max(stdout for _, stdout in pairs)


def _preflight_optional_browser_runtimes(planned, *, importer=import_module) -> None:
    """Validate only optional browser runtimes selected by the governed plan."""
    try:
        if "browser_rendered" in planned:
            sync_api = importer("playwright.sync_api")
            context = sync_api.sync_playwright()
            driver = context.start()
            try:
                executable_path = getattr(
                    getattr(driver, "chromium", None), "executable_path", None
                )
                if (
                    not isinstance(executable_path, str)
                    or not Path(executable_path).is_file()
                ):
                    raise RuntimeError(_OPTIONAL_BROWSER_RUNTIME_ERROR)
            finally:
                driver.stop()
        if "cloakbrowser" in planned:
            cloakbrowser = importer("cloakbrowser")
            launch = getattr(cloakbrowser, "launch", None)
            if not callable(launch):
                raise RuntimeError(_OPTIONAL_BROWSER_RUNTIME_ERROR)
            browser = launch(headless=True)
            close = getattr(browser, "close", None)
            if not callable(close):
                raise RuntimeError(_OPTIONAL_BROWSER_RUNTIME_ERROR)
            close()
    except Exception as exc:
        raise RuntimeError(_OPTIONAL_BROWSER_RUNTIME_ERROR) from exc


def _portable_json(value):
    """Convert adapter metadata containers into plain JSON-compatible values."""

    def plain(item):
        if isinstance(item, dict):
            return {str(key): plain(child) for key, child in item.items()}
        if isinstance(item, (list, tuple)):
            return [plain(child) for child in item]
        if item is None or isinstance(item, (str, int, float, bool)):
            return item
        return str(item)

    normalized = plain(value)
    if not isinstance(normalized, dict):
        raise TypeError("adapter metadata must be a mapping")
    # Nested governed contract models freeze JSON containers before the parent
    # revalidates them. Canonical strings retain their complete portable value.
    return {
        key: (
            json.dumps(child, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            if isinstance(child, (dict, list))
            else child
        )
        for key, child in normalized.items()
    }


def _compile_acquisition_gateway(
    plan,
    *,
    acquisition_profile_path=None,
    site_skill_root=None,
    acquisition_profile=None,
    before_target_request=None,
    timeout_seconds=None,
):
    """Resolve governed acquisition authority without opening execution storage."""
    if before_target_request is not None and not callable(before_target_request):
        raise TypeError("before_target_request must be callable")
    if timeout_seconds is not None and (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError("timeout_seconds must be positive and finite")
    caller_timeout = float(timeout_seconds) if timeout_seconds is not None else None
    from web_listening.blocks.acquisition_execution_plan import (
        compile_acquisition_execution_plan,
    )
    from web_listening.blocks.acquisition_gateway import GovernedAcquisitionGateway
    from web_listening.blocks.acquisition_profile import load_acquisition_profile
    from web_listening.executors.registry import (
        ExecutorRegistry,
        default_preview_registry,
    )
    from datetime import datetime, timezone
    from web_listening.blocks.governed_read import build_runtime_read_gateway
    from web_listening.blocks.normalizer import normalize_html
    from web_listening.contracts import CaptureContent, CaptureResult
    from web_listening.site_skill_registry import resolve_site_skill_contract

    bindings = {
        "acquisition_profile_id",
        "site_skill_version",
        "site_skill_package_sha256",
        "site_skill_recipe_id",
        "site_skill_script_sha256",
        "executor_version",
    }
    based_on = getattr(plan, "based_on", {})
    if set(based_on).intersection(bindings) != bindings:
        raise ValueError(
            "formal scope execution requires complete governed acquisition bindings"
        )
    if acquisition_profile_path is not None and acquisition_profile is not None:
        raise ValueError(
            "supply acquisition_profile or acquisition_profile_path, not both"
        )
    if acquisition_profile_path is None and acquisition_profile is None:
        raise ValueError("governed scope requires --acquisition-profile-path")
    if acquisition_profile is not None:
        from web_listening.blocks.acquisition_profile import AcquisitionProfile

        profile = AcquisitionProfile.model_validate(acquisition_profile.model_dump())
    else:
        profile = load_acquisition_profile(acquisition_profile_path, strict=True)
    skill = resolve_site_skill_contract(
        site_key=plan.site_key,
        version=str(based_on.get("site_skill_version", "")),
        package_sha256=str(based_on.get("site_skill_package_sha256", "")),
        root=site_skill_root,
    )
    preview = default_preview_registry()
    compiled = compile_acquisition_execution_plan(plan, profile, skill, preview)
    if compiled.mode != "governed" or not compiled.steps:
        raise ValueError(
            "formal scope execution requires a governed non-empty acquisition plan"
        )
    planned = {str(step["executor_id"]) for step in compiled.steps}
    if not planned or not planned.issubset({"web_http", "browser_rendered"}):
        raise ValueError(
            "formal execution supports only gateway-backed web_http and "
            "browser_rendered recipes; direct subprocess target reads are disabled"
        )
    for step in compiled.steps:
        config = dict(step.get("config", {}))
        if any(
            key in config
            for key in ("headers", "user_agent", "user_agent_profile", "proxy")
        ):
            raise ValueError(
                "executor request identity must not override the frozen AccessGateway identity"
            )

    gateway_timeout_seconds, max_body_bytes = _sealed_gateway_limits(compiled)

    read_gateway = build_runtime_read_gateway(
        authority_sha256=compiled.acquisition_fingerprint,
        seed_urls=(plan.seed_url, plan.homepage_url),
        allowed_domains=tuple(profile.safety.allowed_domains),
        user_agent=settings.user_agent,
        max_body_bytes=max_body_bytes,
        timeout_seconds=gateway_timeout_seconds,
        budget_limit=min(
            1_000_000,
            max(
                1,
                compiled.scope_budgets["max_pages"]
                + compiled.scope_budgets["max_files"],
            ),
        ),
    )

    class _HttpExecutor:
        def __init__(self, step):
            self.executor_id = "web_http"
            self._timeout_seconds = float(step["limits"]["timeout_seconds"])
            self._max_body_bytes = int(step["limits"]["stdout_bytes"])
            self._closed = False

        def execute(self, request):
            started = datetime.now(timezone.utc)
            effective_timeout = self._timeout_seconds
            if caller_timeout is not None:
                effective_timeout = min(effective_timeout, caller_timeout)
            read_options = {
                "max_body_bytes": self._max_body_bytes,
                "timeout_seconds": effective_timeout,
            }
            if before_target_request is not None:
                read_options["before_target_request"] = before_target_request
            response = read_gateway.read(str(request.url), **read_options)
            if request.metadata.get("content_kind") == "document":
                return CaptureResult(
                    **request.model_dump(
                        include={
                            "site_key",
                            "site_skill_id",
                            "site_skill_version",
                            "site_skill_digest",
                            "recipe_id",
                            "run_id",
                            "scope_id",
                            "request_id",
                            "executor_id",
                        }
                    ),
                    state="succeeded",
                    started_at=started,
                    finished_at=datetime.now(timezone.utc),
                    final_url=response.final_url,
                    status_code=response.status_code,
                    content=CaptureContent(
                        media_type=response.content_type or "application/octet-stream",
                        text=base64.b64encode(response.body).decode("ascii"),
                        sha256=response.sha256,
                        metadata={
                            "representation": "base64",
                            "sha256_scope": "decoded-bytes",
                            "access_decision_id": response.access_decision.decision_id,
                        },
                    ),
                )
            page = normalize_html(
                response.body.decode("utf-8", errors="replace"),
                base_url=response.final_url,
            )
            return CaptureResult(
                **request.model_dump(
                    include={
                        "site_key",
                        "site_skill_id",
                        "site_skill_version",
                        "site_skill_digest",
                        "recipe_id",
                        "run_id",
                        "scope_id",
                        "request_id",
                        "executor_id",
                    }
                ),
                state="succeeded",
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                final_url=response.final_url,
                status_code=response.status_code,
                content=CaptureContent(
                    media_type=response.content_type or "text/html",
                    text=page.raw_html,
                    sha256=response.sha256,
                    metadata={
                        "access_decision_id": response.access_decision.decision_id
                    },
                ),
                metadata=_portable_json(
                    {
                        **page.metadata,
                        "access_decision_id": response.access_decision.decision_id,
                        "access_decision_sha256": response.access_decision.decision_sha256,
                        "access_reason_code": response.access_decision.reason_code,
                    }
                ),
            )

        def close(self):
            if self._closed:
                return
            self._closed = True
            return None

    executors = {}
    try:
        for step in compiled.steps:
            executor_id = str(step["executor_id"])
            if executor_id == "web_http":
                executors[executor_id] = _HttpExecutor(step)
                continue
            from web_listening.executors.playwright_wrapper import (
                BrowserAcquisitionExecutor,
                prepare_browser_acquisition_adapter,
            )

            controls = {}
            if before_target_request is not None:
                controls["before_target_request"] = before_target_request
            if caller_timeout is not None:
                controls["timeout_seconds"] = caller_timeout
            adapter = prepare_browser_acquisition_adapter(
                compiled, step, read_gateway, **controls
            )
            executors[executor_id] = BrowserAcquisitionExecutor(adapter)
        registry = ExecutorRegistry(
            executors,
            metadata={
                executor_id: preview.metadata[executor_id] for executor_id in planned
            },
        )
        return GovernedAcquisitionGateway(compiled, registry)
    except BaseException:
        for executor in executors.values():
            try:
                executor.close()
            except BaseException:
                pass
        raise


def _safe_key(value: str) -> str:
    key = str(value or "site").strip().lower()
    key = key.replace("/", "-").replace("\\", "-")
    key = key.replace("..", "-")
    key = "-".join(part for part in key.split() if part)
    key = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in key)
    while "--" in key:
        key = key.replace("--", "-")
    return key.strip("-") or "site"


def _dated_output_path(
    *, folder: str, stem: str, suffix: str, now: datetime | None = None
) -> Path:
    if now is None:
        moment = datetime.now().astimezone()
    else:
        local_tz = datetime.now().astimezone().tzinfo
        if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
            now = now.replace(tzinfo=local_tz)
        moment = now.astimezone()
    report_date = moment.date().isoformat()
    return settings.data_dir / folder / f"{stem}_{report_date}.{suffix}"


def build_default_inventory_path(catalog: str, now: datetime | None = None) -> Path:
    return _dated_output_path(
        folder="plans",
        stem=f"section_inventory_{_safe_key(catalog)}",
        suffix="yaml",
        now=now,
    )


def build_default_discovery_yaml_path(
    catalog: str, now: datetime | None = None
) -> Path:
    return build_default_inventory_path(catalog, now)


def build_default_discovery_report_path(
    catalog: str, now: datetime | None = None
) -> Path:
    return _dated_output_path(
        folder="reports",
        stem=f"section_inventory_{_safe_key(catalog)}",
        suffix="md",
        now=now,
    )


def build_default_classification_yaml_path(
    catalog: str, now: datetime | None = None
) -> Path:
    return _dated_output_path(
        folder="plans",
        stem=f"section_classification_{_safe_key(catalog)}",
        suffix="yaml",
        now=now,
    )


def build_default_classification_report_path(
    catalog: str, now: datetime | None = None
) -> Path:
    return _dated_output_path(
        folder="reports",
        stem=f"section_classification_{_safe_key(catalog)}",
        suffix="md",
        now=now,
    )


def build_default_scope_yaml_path(site_key: str, now: datetime | None = None) -> Path:
    return _dated_output_path(
        folder="plans",
        stem=f"monitor_scope_{_safe_key(site_key)}",
        suffix="yaml",
        now=now,
    )


def build_default_scope_report_path(site_key: str, now: datetime | None = None) -> Path:
    return _dated_output_path(
        folder="reports",
        stem=f"monitor_scope_{_safe_key(site_key)}",
        suffix="md",
        now=now,
    )


def build_default_manifest_yaml_path(
    site_key: str, now: datetime | None = None
) -> Path:
    return _dated_output_path(
        folder="plans",
        stem=f"document_manifest_{_safe_key(site_key)}",
        suffix="yaml",
        now=now,
    )


def build_default_manifest_report_path(
    site_key: str, now: datetime | None = None
) -> Path:
    return _dated_output_path(
        folder="reports",
        stem=f"document_manifest_{_safe_key(site_key)}",
        suffix="md",
        now=now,
    )


def build_default_manifest_json_path(
    site_key: str, now: datetime | None = None
) -> Path:
    return _dated_output_path(
        folder="manifests",
        stem=f"web_listening_manifest_{_safe_key(site_key)}",
        suffix="json",
        now=now,
    )


def build_section_inventory(
    *,
    catalog: str,
    site_keys: set[str] | None = None,
    discovery_depth: int = 3,
    section_depth: int = 3,
    max_pages: int | None = None,
    detect_documents: bool = False,
    level3_sample_limit: int = 2,
) -> CatalogSectionInventory:
    from web_listening.blocks.crawler import Crawler, resolve_user_agent
    from web_listening.blocks.governed_read import build_runtime_read_gateway
    from web_listening.contracts.site_diagnostic import canonical_sha256
    from web_listening.executors.registry import default_preview_registry

    targets = filter_tree_targets(load_tree_targets(catalog), site_keys)
    generated_at = datetime.now(timezone.utc).isoformat()
    sites = []

    runtime = default_preview_registry().metadata["web_http"]
    for target in targets:
        authority_sha256 = canonical_sha256(
            {
                "authority_kind": "reviewed-target-catalog",
                "catalog": target.catalog,
                "site_key": target.site_key,
                "seed_url": target.seed_url,
                "homepage_url": target.homepage_url,
                "allowed_page_prefixes": target.allowed_page_prefixes,
                "allowed_file_prefixes": target.allowed_file_prefixes,
                "fetch_mode": target.fetch_mode,
                "fetch_config_json": target.fetch_config_json,
            }
        )
        read_gateway = build_runtime_read_gateway(
            authority_sha256=authority_sha256,
            seed_urls=(target.seed_url, target.homepage_url),
            allowed_domains=(),
            user_agent=resolve_user_agent(target.fetch_config_json),
            max_body_bytes=runtime.stdout_bytes,
            timeout_seconds=runtime.timeout_seconds,
            budget_limit=min(1_000_000, max(1, max_pages or 1_000_000)),
        )
        try:
            with (
                Crawler(read_gateway=read_gateway) as crawler,
                SectionDiscoverer(crawler=crawler) as discoverer,
            ):
                sites.append(
                    discoverer.discover_target(
                        site_key=target.site_key,
                        display_name=target.display_name,
                        seed_url=target.seed_url,
                        homepage_url=target.homepage_url,
                        fetch_mode=target.fetch_mode,
                        fetch_config_json=target.fetch_config_json,
                        allowed_page_prefixes=target.allowed_page_prefixes,
                        allowed_file_prefixes=target.allowed_file_prefixes,
                        discovery_depth=discovery_depth,
                        section_depth=section_depth,
                        max_pages=max_pages,
                        detect_documents=detect_documents,
                        level3_sample_limit=level3_sample_limit,
                        notes=target.notes,
                    )
                )
        finally:
            read_gateway.close()

    return CatalogSectionInventory(
        catalog=catalog,
        generated_at=generated_at,
        discovery_depth=discovery_depth,
        section_depth=section_depth,
        max_pages=max_pages or 0,
        page_limit_mode="unbounded" if max_pages is None else "bounded",
        discovery_mode="structure_only"
        if not detect_documents
        else "structure_plus_documents",
        discovery_strategy="adaptive_sections",
        detect_documents=detect_documents,
        level3_sample_limit=level3_sample_limit,
        sites=sites,
    )


def _first_defined(*values: int | None) -> int | None:
    for value in values:
        if value is not None:
            return value
    return None


def _reviewed_limit(
    requested: int | None,
    reviewed: int | None,
    fallback: int | None,
    *,
    name: str,
) -> int | None:
    if requested is not None and reviewed is not None and requested > reviewed:
        raise ValueError(f"{name} cannot enlarge reviewed scope")
    return _first_defined(requested, reviewed, fallback)


@dataclass(frozen=True, slots=True)
class InitialAcquisitionRejected(RuntimeError):
    """A governed initial seed response reached a non-accepted terminal state."""

    plan: MonitorScopePlan
    outcome: AcquisitionOutcome
    http_budget: HttpBudgetOperation | None = None

    def __post_init__(self) -> None:
        RuntimeError.__init__(self, "initial governed acquisition was rejected")


@dataclass(frozen=True, slots=True)
class PreparedScopeExecution:
    """One sealed authority and admitted seed response owned by one execution."""

    operation: str
    scope_path: Path
    acquisition_profile_path: Path | None
    plan: MonitorScopePlan
    effective_plan: MonitorScopePlan
    target: TreeTarget
    execution_seed_url: str
    acquisition_gateway: GovernedAcquisitionGateway
    admitted_seed: AcquisitionOutcome
    expected_scope_id: int | None = None
    http_budget: HttpBudgetOperation | None = None

    def validate_admitted_seed(self) -> None:
        request = getattr(self.admitted_seed, "request", None)
        if (
            not self.admitted_seed.accepted
            or request is None
            or self.execution_seed_url != self.target.seed_url
            or self.execution_seed_url != self.effective_plan.seed_url
            or str(request.url) != self.execution_seed_url
        ):
            raise ValueError("prepared authority has no accepted exact execution seed")

    def close(self) -> None:
        self.acquisition_gateway.close()


def _check_resolved_scope_id(expected_scope_id: int | None, resolved_scope_id: int | None) -> None:
    if expected_scope_id is not None and resolved_scope_id != expected_scope_id:
        raise ValueError(
            f"scope_path resolves to stored scope_id={resolved_scope_id}, not requested scope_id={expected_scope_id}. "
            "Use the approved scope file for the requested scope."
        )


def _validate_run_scope_before_admission(
    plan: MonitorScopePlan, expected_scope_id: int | None, *, exact_identity: bool = False,
) -> int | None:
    require_resolved_id = expected_scope_id is not None and plan.scope_id is None
    db_path = Path(settings.db_path)
    try:
        if not require_resolved_id and (
            not db_path.is_file() or not probe_historical_baselines(db_path)
        ):
            return None
        with closing(Storage(db_path, read_only=True)) as storage:
            archives_present = not require_resolved_id or storage.has_historical_baselines()
            if plan.scope_id is not None:
                if archives_present and (scope := storage.get_crawl_scope(plan.scope_id)) is not None:
                    historical_baseline_for_plan(storage, plan, scope)
                return None
            try:
                if exact_identity:
                    _, scope = find_exact_scope_for_plan(storage, plan, expected_scope_id=expected_scope_id)
                else:
                    _, scope = find_scope_for_plan(storage, plan)
            except ScopeNotFoundError as exc:
                if archives_present:
                    raise HistoricalScopeMismatchError(
                        "No stored scope matches this plan. Use the approved scope from the archive import "
                        "to continue that monitor. For a new scope, initialize it with bootstrap-scope "
                        "or import-historical-baseline."
                    ) from exc
                raise
            _check_resolved_scope_id(expected_scope_id, scope.id)
            if archives_present:
                historical_baseline_for_plan(storage, plan, scope)
            return scope.id if scope_matches_plan_identity(scope, plan) else None
    except sqlite3.Error as exc:
        raise ValueError("Use a tracking database with the requested initialized scope.") from exc


def prepare_scope_execution(
    *,
    operation: str,
    scope_path: str | Path,
    acquisition_profile_path: str | Path | None,
    max_depth: int | None = None,
    max_pages: int | None = None,
    max_files: int | None = None,
    site_skill_root: str | Path | None = None,
    expected_scope_id: int | None = None,
    http_budget: HttpBudgetSpec | None = None,
) -> PreparedScopeExecution:
    """Compile once and admit the exact seed before any persistent mutation."""
    if operation not in {"bootstrap", "run"}:
        raise ValueError("operation must be bootstrap or run")
    resolved_scope_path = Path(scope_path)
    resolved_profile_path = (
        Path(acquisition_profile_path) if acquisition_profile_path is not None else None
    )
    plan = load_monitor_scope_plan(resolved_scope_path)
    if expected_scope_id is not None and plan.scope_id not in {None, expected_scope_id}:
        raise ValueError(
            f"scope_path authority is for scope_id={plan.scope_id}, not {expected_scope_id}"
        )
    receipt_scope_id = None
    if operation == "run":
        receipt_scope_id = _validate_run_scope_before_admission(
            plan, expected_scope_id, exact_identity=http_budget is not None,
        )
    fallback_depth = (
        PRODUCTION_TREE_LIMITS.max_depth if operation == "bootstrap" else None
    )
    fallback_pages = (
        PRODUCTION_TREE_LIMITS.max_pages if operation == "bootstrap" else None
    )
    fallback_files = (
        PRODUCTION_TREE_LIMITS.max_files if operation == "bootstrap" else None
    )
    effective_plan = replace(
        plan,
        max_depth=_reviewed_limit(
            max_depth, plan.max_depth, fallback_depth, name="max_depth"
        ),
        max_pages=_reviewed_limit(
            max_pages, plan.max_pages, fallback_pages, name="max_pages"
        ),
        max_files=_reviewed_limit(
            max_files, plan.max_files, fallback_files, name="max_files"
        ),
    )
    target = monitor_scope_to_tree_target(effective_plan)
    budget_scope = target if operation == "bootstrap" else effective_plan
    execution_seed_url = effective_plan.seed_url
    gateway = _compile_acquisition_gateway(
        effective_plan,
        acquisition_profile_path=resolved_profile_path,
        site_skill_root=site_skill_root,
    )
    try:
        if http_budget is not None and receipt_scope_id is None:
            db_path = Path(settings.db_path)
            try:
                if db_path.is_file():
                    with closing(Storage(db_path, read_only=True)) as storage:
                        if operation == "run":
                            _, stored_scope = find_exact_scope_for_plan(
                                storage, plan, expected_scope_id=expected_scope_id,
                            )
                        else:
                            site = find_tree_site(storage, target)
                            stored_scope = find_tree_scope(storage, site, target) if site else None
                        if stored_scope is not None and scope_matches_plan_identity(stored_scope, budget_scope):
                            receipt_scope_id = stored_scope.id
            except (ValueError, OSError, sqlite3.Error):
                # This read is for correlation. Execution still resolves authority.
                pass
        usage = begin_http_budget(
            http_budget, operation,
            scope_key=scope_identity_fingerprint(budget_scope) if http_budget is not None else None,
            scope_id=receipt_scope_id,
        )
        with usage.activate() if usage is not None else nullcontext():
            admitted_seed = gateway.acquire(
                execution_seed_url,
                run_id=f"admission-{gateway.plan.acquisition_fingerprint[:16]}",
                scope_id=f"admission-{effective_plan.scope_fingerprint[:16]}",
            )
        if not admitted_seed.accepted:
            if usage is not None:
                capture = admitted_seed.result
                status = capture.status_code if capture is not None else None
                reason = (
                    f"http.{status}" if status is not None and status >= 400
                    else f"capture.{admitted_seed.classification}"
                )
                usage.finish(reason)
            raise InitialAcquisitionRejected(
                plan=effective_plan, outcome=admitted_seed, http_budget=usage,
            )
        prepared = PreparedScopeExecution(
            operation=operation,
            scope_path=resolved_scope_path,
            acquisition_profile_path=resolved_profile_path,
            plan=plan,
            effective_plan=effective_plan,
            target=target,
            execution_seed_url=execution_seed_url,
            acquisition_gateway=gateway,
            admitted_seed=admitted_seed,
            expected_scope_id=expected_scope_id,
            http_budget=usage,
        )
        prepared.validate_admitted_seed()
        return prepared
    except BaseException:
        gateway.close()
        raise


@dataclass(slots=True)
class DiscoveryArtifacts:
    inventory: Any
    yaml_path: Path
    report_path: Path


@dataclass(slots=True)
class ClassificationArtifacts:
    classification: Any
    inventory_path: Path
    yaml_path: Path
    report_path: Path


@dataclass(slots=True)
class SelectionSummary:
    selection_path: Path
    site_key: str
    selected_sections: int
    rejected_sections: int
    deferred_sections: int
    review_status: str
    business_goal: str


@dataclass(slots=True)
class ScopePlanArtifacts:
    plan: Any
    selection_path: Path
    yaml_path: Path
    report_path: Path


@dataclass(slots=True)
class ScopeBootstrapArtifacts:
    plan: Any
    results: list[BootstrapResult]
    report_path: Path
    summary_path: Path | None = None
    http_budget: dict | None = None


class ArchiveRunDeliveryError(RuntimeError):
    """A committed archive-backed run remains exportable after delivery failed."""

    def __init__(
        self, scope_path: str | Path, scope_id: int, run_id: int, stage: str, cause: BaseException,
        *, http_budget: HttpBudgetOperation | None = None,
    ):
        self.http_budget_operation_id: str | None = None
        self.scope_id = scope_id
        self.run_id = run_id
        self.stage = stage
        self.cause_type = type(cause).__name__
        self.reason = redact_persisted_value(str(cause)) or self.cause_type
        self.recovery_args = [
            "web-listening", "export-manifest", "--scope-path", str(scope_path),
            "--run-id", str(run_id), "--json",
        ]
        super().__init__(
            f"Scope {scope_id} run {run_id} was committed, but delivery failed during "
            f"{stage.replace('_', ' ')}: {self.reason}. Recover the committed run with "
            f'web-listening export-manifest --scope-path "{scope_path}" --run-id {run_id} --json.'
        )

        if http_budget is not None:
            http_budget.record_delivery_failure(self, stage, scope_id=scope_id, run_id=run_id)

    def to_delivery_payload(self) -> dict[str, object]:
        summary = {}
        if self.http_budget_operation_id is not None:
            summary["http_budget_operation_id"] = self.http_budget_operation_id
        payload = Job(
            job_type="scope.run",
            status="failed",
            stage=self.stage,
            stage_message=str(self),
            scope_id=self.scope_id,
            run_id=self.run_id,
            error=str(self),
            error_code="scope.run_delivery_failed",
            artifact_summary=summary,
            error_detail={
                "run_status": "completed",
                "cause": {"type": self.cause_type, "message": self.reason},
                "recovery": {"argv": self.recovery_args},
            },
        ).to_delivery_payload()
        payload["next_action"] = "export_manifest"
        return payload


@dataclass(slots=True)
class ScopeRunArtifacts:
    plan: Any
    result: RunResult
    report_path: Path
    acquisition_result_v2: dict
    archive_backed: bool = False
    http_budget: dict | None = None
    _http_budget_operation: HttpBudgetOperation | None = None

    def delivery_error(self, scope_path: str | Path, stage: str, cause: BaseException) -> ArchiveRunDeliveryError:
        return ArchiveRunDeliveryError(
            scope_path, self.result.scope_id, self.result.run_id, stage, cause,
            http_budget=self._http_budget_operation,
        )


@dataclass(slots=True)
class ScopeReportArtifacts:
    report: Any
    output_path: Path
    output_format: str


@dataclass(slots=True)
class ManifestArtifacts:
    manifest: Any
    yaml_path: Path
    report_path: Path
    manifest_json: dict
    manifest_json_path: Path
    http_budget: dict | None = None
    _http_budget_operation: HttpBudgetOperation | None = None


def discover_sections(
    *,
    catalog: str,
    site_keys: set[str] | None = None,
    discovery_depth: int = 3,
    section_depth: int = 3,
    max_pages: int | None = None,
    detect_documents: bool = False,
    level3_sample_limit: int = 2,
    yaml_path: str | Path | None = None,
    report_path: str | Path | None = None,
) -> DiscoveryArtifacts:
    inventory = build_section_inventory(
        catalog=catalog,
        site_keys=site_keys,
        discovery_depth=discovery_depth,
        section_depth=section_depth,
        max_pages=max_pages,
        detect_documents=detect_documents,
        level3_sample_limit=max(1, level3_sample_limit),
    )
    resolved_yaml_path = (
        Path(yaml_path) if yaml_path else build_default_discovery_yaml_path(catalog)
    )
    resolved_report_path = (
        Path(report_path)
        if report_path
        else build_default_discovery_report_path(catalog)
    )
    resolved_yaml_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_report_path.parent.mkdir(parents=True, exist_ok=True)

    resolved_yaml_path.write_text(
        render_discovery_yaml(inventory.to_dict()), encoding="utf-8"
    )
    resolved_report_path.write_text(
        render_discovery_markdown(inventory), encoding="utf-8"
    )
    return DiscoveryArtifacts(
        inventory=inventory,
        yaml_path=resolved_yaml_path,
        report_path=resolved_report_path,
    )


def classify_sections(
    *,
    catalog: str,
    inventory_path: str | Path | None = None,
    site_keys: set[str] | None = None,
    use_ai: bool = False,
    yaml_path: str | Path | None = None,
    report_path: str | Path | None = None,
) -> ClassificationArtifacts:
    from web_listening.blocks.section_classifier import (
        SectionClassifier,
        load_section_inventory,
        render_markdown,
        render_yaml_text,
    )

    resolved_inventory_path = (
        Path(inventory_path)
        if inventory_path
        else build_default_inventory_path(catalog)
    )
    inventory = load_section_inventory(resolved_inventory_path)
    classifier = SectionClassifier()
    classification = classifier.classify_inventory(
        inventory,
        inventory_path=str(resolved_inventory_path),
        use_ai=use_ai,
        site_keys=site_keys,
    )
    resolved_yaml_path = (
        Path(yaml_path)
        if yaml_path
        else build_default_classification_yaml_path(catalog)
    )
    resolved_report_path = (
        Path(report_path)
        if report_path
        else build_default_classification_report_path(catalog)
    )
    resolved_yaml_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_report_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_yaml_path.write_text(render_yaml_text(classification), encoding="utf-8")
    resolved_report_path.write_text(render_markdown(classification), encoding="utf-8")
    return ClassificationArtifacts(
        classification=classification,
        inventory_path=resolved_inventory_path,
        yaml_path=resolved_yaml_path,
        report_path=resolved_report_path,
    )


def inspect_selection(*, selection_path: str | Path) -> SelectionSummary:
    resolved_selection_path = Path(selection_path)
    selection = load_section_selection(resolved_selection_path)
    return SelectionSummary(
        selection_path=resolved_selection_path,
        site_key=selection.site_key,
        selected_sections=len(selection.selected_sections),
        rejected_sections=len(selection.rejected_sections),
        deferred_sections=len(selection.deferred_sections),
        review_status=selection.review_status,
        business_goal=selection.business_goal,
    )


def plan_scope(
    *,
    selection_path: str | Path,
    classification_path: str | Path | None = None,
    file_scope_mode: str = "site_root",
    max_depth: int | None = None,
    max_pages: int | None = None,
    max_files: int | None = None,
    yaml_path: str | Path | None = None,
    report_path: str | Path | None = None,
) -> ScopePlanArtifacts:
    resolved_selection_path = Path(selection_path)
    selection = load_section_selection(resolved_selection_path)
    plan = build_monitor_scope(
        resolved_selection_path,
        classification_path=classification_path,
        file_scope_mode=file_scope_mode,
        max_depth=max_depth,
        max_pages=max_pages,
        max_files=max_files,
    )
    resolved_yaml_path = (
        Path(yaml_path)
        if yaml_path
        else build_default_scope_yaml_path(selection.site_key)
    )
    resolved_report_path = (
        Path(report_path)
        if report_path
        else build_default_scope_report_path(selection.site_key)
    )
    resolved_yaml_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_report_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_yaml_path.write_text(render_scope_yaml(plan), encoding="utf-8")
    resolved_report_path.write_text(render_scope_markdown(plan), encoding="utf-8")
    return ScopePlanArtifacts(
        plan=plan,
        selection_path=resolved_selection_path,
        yaml_path=resolved_yaml_path,
        report_path=resolved_report_path,
    )


def bootstrap_scope(
    *,
    scope_path: str | Path | None = None,
    download_files: bool = False,
    refresh_existing: bool = False,
    max_depth: int | None = None,
    max_pages: int | None = None,
    max_files: int | None = None,
    report_path: str | Path | None = None,
    summary_path: str | Path | None = None,
    include_summary: bool = False,
    acquisition_profile_path: str | Path | None = None,
    site_skill_root: str | Path | None = None,
    prepared: PreparedScopeExecution | None = None,
    http_budget: HttpBudgetSpec | None = None,
) -> ScopeBootstrapArtifacts:
    if prepared is None:
        if scope_path is None:
            raise ValueError("scope path is required")
        prepared = prepare_scope_execution(
            operation="bootstrap",
            scope_path=scope_path,
            acquisition_profile_path=acquisition_profile_path,
            max_depth=max_depth,
            max_pages=max_pages,
            max_files=max_files,
            site_skill_root=site_skill_root,
            **({"http_budget": http_budget} if http_budget is not None else {}),
        )
    elif prepared.operation != "bootstrap" or http_budget is not None:
        raise ValueError("bootstrap requires its own prepared authority and HTTP allowance")
    usage = getattr(prepared, "http_budget", None)
    with usage.activate(finish=True) if usage is not None else nullcontext():
        artifacts = _bootstrap_prepared_scope(
            prepared, scope_path=scope_path, download_files=download_files,
            refresh_existing=refresh_existing, report_path=report_path,
            summary_path=summary_path, include_summary=include_summary,
        )
        if usage is not None and artifacts.results:
            result = artifacts.results[0]
            if result.status == "failed":
                usage.finish("operation_failed")
            elif result.status == "skipped":
                usage.finish(result.skipped_reason)
            elif result.page_failures or result.file_failures:
                usage.finish("partial")
    if usage is not None:
        artifacts.http_budget = usage.receipt()
    return artifacts


def _bootstrap_prepared_scope(
    prepared: PreparedScopeExecution, *, scope_path, download_files, refresh_existing,
    report_path, summary_path, include_summary,
) -> ScopeBootstrapArtifacts:
    prepared.validate_admitted_seed()
    plan = prepared.plan
    effective_plan = prepared.effective_plan
    report_catalog = f"scope_{plan.site_key}"
    effective_max_depth = effective_plan.max_depth
    effective_max_pages = effective_plan.max_pages
    effective_max_files = effective_plan.max_files
    try:
        results = run_bootstrap(
            catalog=plan.catalog or "scope",
            max_depth=effective_max_depth,
            max_pages=effective_max_pages,
            max_files=effective_max_files,
            download_files=download_files,
            refresh_existing=refresh_existing,
            targets=[prepared.target],
            acquisition_gateway=prepared.acquisition_gateway,
            initial_outcome=prepared.admitted_seed,
            execution_seed_url=prepared.execution_seed_url,
        )
    except BaseException:
        prepared.close()
        raise
    usage = getattr(prepared, "http_budget", None)
    with http_budget_delivery_stage(usage, "preparing_report"):
        markdown = render_bootstrap_run_markdown(
            results,
            catalog=report_catalog,
            max_depth=effective_max_depth,
            max_pages=effective_max_pages,
            max_files=effective_max_files,
            download_files=download_files,
            refresh_existing=refresh_existing,
        )
    with http_budget_delivery_stage(usage, "writing_report"):
        resolved_report_path = (
            Path(report_path)
            if report_path
            else build_bootstrap_report_path(report_catalog)
        )
        resolved_report_path.parent.mkdir(parents=True, exist_ok=True)
        resolved_report_path.write_text(markdown, encoding="utf-8")

    resolved_summary_path: Path | None = None
    if include_summary:
        with http_budget_delivery_stage(usage, "writing_summary"):
            if scope_path is None:
                scope_path = prepared.scope_path
            resolved_summary_path = (
                Path(summary_path)
                if summary_path
                else settings.data_dir
                / "reports"
                / f"bootstrap_scope_summary_{plan.site_key}_{datetime.now().astimezone().date().isoformat()}.md"
            )
            storage = Storage(settings.db_path)
            try:
                summary = summarize_monitor_scope_bootstrap(
                    scope_path,
                    storage=storage,
                    run_id=results[0].run_id if results else None,
                    plan=plan,
                )
            finally:
                storage.close()
            resolved_summary_path.parent.mkdir(parents=True, exist_ok=True)
            resolved_summary_path.write_text(
                render_bootstrap_summary_markdown(summary), encoding="utf-8"
            )

    return ScopeBootstrapArtifacts(
        plan=plan,
        results=results,
        report_path=resolved_report_path,
        summary_path=resolved_summary_path,
    )


def run_scope(
    *,
    scope_path: str | Path | None = None,
    download_files: bool = False,
    max_depth: int | None = None,
    max_pages: int | None = None,
    max_files: int | None = None,
    report_path: str | Path | None = None,
    acquisition_profile_path: str | Path | None = None,
    site_skill_root: str | Path | None = None,
    prepared: PreparedScopeExecution | None = None,
    http_budget: HttpBudgetSpec | None = None,
) -> ScopeRunArtifacts:
    if prepared is None:
        if scope_path is None:
            raise ValueError("scope path is required")
        prepared = prepare_scope_execution(
            operation="run",
            scope_path=scope_path,
            acquisition_profile_path=acquisition_profile_path,
            max_depth=max_depth,
            max_pages=max_pages,
            max_files=max_files,
            site_skill_root=site_skill_root,
            **({"http_budget": http_budget} if http_budget is not None else {}),
        )
    elif prepared.operation != "run" or http_budget is not None:
        raise ValueError("incremental run requires its own prepared authority and HTTP allowance")
    usage = getattr(prepared, "http_budget", None)
    with usage.activate(finish=True) if usage is not None else nullcontext():
        artifacts = _run_prepared_scope(prepared, download_files=download_files, report_path=report_path)
        if usage is not None:
            result = artifacts.result
            if result.status == "failed":
                usage.finish("operation_failed")
            elif result.page_failures or result.file_failures:
                usage.finish("partial")
    if usage is not None:
        artifacts.http_budget = usage.receipt()
        artifacts._http_budget_operation = usage
    return artifacts


def _run_prepared_scope(
    prepared: PreparedScopeExecution, *, download_files: bool, report_path: str | Path | None,
) -> ScopeRunArtifacts:
    prepared.validate_admitted_seed()
    plan = prepared.plan
    effective_plan = prepared.effective_plan
    effective_max_depth = effective_plan.max_depth
    effective_max_pages = effective_plan.max_pages
    effective_max_files = effective_plan.max_files
    acquisition_gateway = prepared.acquisition_gateway
    usage = getattr(prepared, "http_budget", None)
    storage = None
    processor = None
    crawl = None
    archive_backed = False
    stage = "closing_resources"

    def delivery_error(cause: BaseException, failure_stage: str) -> ArchiveRunDeliveryError | None:
        if crawl is not None:
            if archive_backed:
                return ArchiveRunDeliveryError(
                    prepared.scope_path, crawl.scope.id, crawl.run.id, failure_stage, cause,
                    http_budget=usage,
                )
            if usage is not None:
                usage.record_delivery_failure(
                    cause, failure_stage, scope_id=crawl.scope.id, run_id=crawl.run.id,
                )
        return None

    try:
        storage = Storage(settings.db_path)
        processor = DocumentProcessor(storage=storage) if download_files else None
        expected_scope_id = getattr(prepared, "expected_scope_id", None)
        if usage is None:
            _, stored_scope = find_scope_for_plan(storage, plan)
            _check_resolved_scope_id(expected_scope_id, stored_scope.id)
        else:
            _, stored_scope = find_exact_scope_for_plan(storage, plan, expected_scope_id=expected_scope_id)
            usage.bind(scope_key=scope_identity_fingerprint(stored_scope), scope_id=stored_scope.id)
        if stored_scope.baseline_run_id is not None:
            archive_backed = historical_baseline_for_plan(storage, plan, stored_scope) is not None
        scoped_run = CrawlScope(
            **{
                **stored_scope.model_dump(),
                "max_depth": _first_defined(
                    effective_max_depth, stored_scope.max_depth
                ),
                "max_pages": _first_defined(
                    effective_max_pages, stored_scope.max_pages
                ),
                "max_files": _first_defined(
                    effective_max_files, stored_scope.max_files
                ),
            }
        )
        tree_kwargs = {
            "storage": storage,
            "document_processor": processor,
            "acquisition_gateway": acquisition_gateway,
            "initial_outcome": prepared.admitted_seed,
            "execution_seed_url": prepared.execution_seed_url,
            "approved_max_depth": _first_defined(plan.max_depth, stored_scope.max_depth),
            "approved_max_files": _first_defined(plan.max_files, stored_scope.max_files),
        }
        with TreeCrawler(**tree_kwargs) as tree:
            crawl = tree.run_scope(
                scoped_run, institution=plan.display_name, download_files=download_files
            )
        if usage is not None:
            usage.bind(run_id=crawl.run.id)
        stage = "preparing_report"
        result = RunResult(
            catalog=plan.catalog,
            site_key=plan.site_key,
            display_name=plan.display_name,
            seed_url=plan.seed_url,
            scope_id=crawl.scope.id,
            run_id=crawl.run.id,
            status=crawl.run.status,
            pages_seen=len(crawl.pages),
            files_seen=len(crawl.files),
            new_pages=len(crawl.new_pages),
            changed_pages=len(crawl.changed_pages),
            missing_pages=len(crawl.missing_pages),
            new_files=len(crawl.new_files),
            changed_files=len(crawl.changed_files),
            missing_files=len(crawl.missing_files),
            page_failures=len(crawl.page_failures),
            file_failures=len(crawl.file_failures),
            notes=getattr(crawl, "archive_coverage_note", ""),
        )
        comparison_scope = crawl.scope.model_copy(update={"max_depth": _first_defined(plan.max_depth, crawl.scope.max_depth)})
        archive_page_changes = scope_run_archive_page_changes(storage, comparison_scope, crawl.run) if archive_backed else None
        ordinary_page_changes = scope_run_ordinary_page_changes(storage, comparison_scope, crawl.run) if not archive_backed else None
        archive_files = scope_run_archive_file_changes(storage, comparison_scope, crawl.run) if archive_backed else None
        ordinary_file_changes = 0
        if not archive_backed:
            v1_file_changes = set(crawl.new_files) | set(crawl.changed_files) | set(crawl.missing_files)
            redirect_targets = set()
            if v1_file_changes:
                for observation in storage.list_file_observations(crawl.scope.id):
                    attempt = storage.get_acquisition_attempt(observation.attempt_id) if observation.attempt_id else None
                    if attempt and attempt.accepted and attempt.final_url and attempt.final_url != attempt.requested_url:
                        redirect_targets.add(canonicalize_tracked_url(attempt.final_url))
            ordinary_file_changes = len(v1_file_changes - redirect_targets)
            ordinary_file_changes = max(ordinary_file_changes, len(scope_run_file_digest_changes(storage, comparison_scope, crawl.run)))
        acquisition_result_v2 = acquisition_batch_result_v2_from_scope_run(
            crawl.run,
            site_key=result.site_key,
            requested_url=result.seed_url,
            artifact_id=f"scope-run-{result.run_id}:report",
            page_failures=result.page_failures,
            file_failures=result.file_failures,
            audit_only_pages=crawl.audit_only_pages,
            unobserved_failures=getattr(crawl, "unobserved_failures", 0),
            page_changes=(archive_page_changes + len(crawl.missing_pages) if archive_page_changes is not None else
                          ordinary_page_changes + len(crawl.missing_pages) if ordinary_page_changes is not None else
                          crawl.run.pages_changed - crawl.tracking_only_pages),
            file_changes=(len(archive_files.new) + len(archive_files.changed) + len(archive_files.missing) if archive_files is not None else ordinary_file_changes),
            coverage_complete=(not result.notes and not crawl.pages_queued
                               and not crawl.page_coverage_incomplete and not crawl.file_coverage_incomplete),
            link_changes=scope_run_has_link_changes(storage, comparison_scope, crawl.run, archive_backed),
        )
    except CommittedTreeRunError as exc:
        raise ArchiveRunDeliveryError(
            prepared.scope_path, exc.result.scope.id, exc.result.run.id, "closing_transaction", exc.failure,
            http_budget=usage,
        ) from exc.failure
    except BaseException as exc:
        if error := delivery_error(exc, stage):
            raise error from exc
        raise
    finally:
        cleanup_failures = []
        active_failure = __import__("sys").exc_info()[0] is not None
        for resource in (acquisition_gateway, processor, storage):
            close = getattr(resource, "close", None)
            if close is not None:
                try:
                    close()
                except BaseException as exc:
                    cleanup_failures.append(exc)
        if cleanup_failures and not active_failure:
            failure = cleanup_failures[0]
            if error := delivery_error(failure, "closing_resources"):
                raise error from failure
            raise failure

    try:
        resolved_report_path = (
            Path(report_path)
            if report_path
            else build_run_report_path(f"scope_{plan.site_key}_run_{result.run_id}")
        )
        resolved_report_path.parent.mkdir(parents=True, exist_ok=True)
        resolved_report_path.write_text(
            render_run_markdown(
                [result],
                catalog=f"scope_{plan.site_key}",
                max_depth=effective_max_depth,
                max_pages=effective_max_pages,
                max_files=effective_max_files,
                download_files=download_files,
            ),
            encoding="utf-8",
        )
    except BaseException as exc:
        if error := delivery_error(exc, "writing_report"):
            raise error from exc
        raise
    return ScopeRunArtifacts(
        plan=plan, result=result, report_path=resolved_report_path,
        acquisition_result_v2=acquisition_result_v2, archive_backed=archive_backed,
    )


def report_scope(
    *,
    scope_path: str | Path,
    task_path: str | Path | None = None,
    run_id: int | None = None,
    output_path: str | Path | None = None,
    output_format: str = "md",
    acquisition_profile_path: str | Path | None = None,
    capture_attempt_path: str | Path | None = None,
) -> ScopeReportArtifacts:
    normalized_format = (output_format or "md").strip().lower()
    if normalized_format not in {"md", "yaml"}:
        raise ValueError("output_format must be one of: md, yaml")
    storage = Storage(settings.db_path)
    try:
        report = build_tracking_report(
            scope_path,
            storage=storage,
            run_id=run_id,
            task_path=task_path,
            acquisition_profile_path=acquisition_profile_path,
            capture_attempt_path=capture_attempt_path,
        )
    finally:
        storage.close()
    resolved_output_path = (
        Path(output_path)
        if output_path
        else build_tracking_report_path(
            report.site_key, format=normalized_format, data_dir=settings.data_dir
        )
    )
    resolved_output_path.parent.mkdir(parents=True, exist_ok=True)
    report = set_report_output_path(report, resolved_output_path)
    payload = (
        render_tracking_report_yaml(report)
        if normalized_format == "yaml"
        else render_tracking_report_markdown(report)
    )
    resolved_output_path.write_text(payload, encoding="utf-8")
    return ScopeReportArtifacts(
        report=report, output_path=resolved_output_path, output_format=normalized_format
    )


def export_manifest(
    *,
    scope_path: str | Path,
    run_id: int | None = None,
    yaml_path: str | Path | None = None,
    report_path: str | Path | None = None,
    manifest_json_path: str | Path | None = None,
    acquisition_profile_path: str | Path | None = None,
    capture_attempt_path: str | Path | None = None,
    http_budget: HttpBudgetSpec | None = None,
    _defer_http_budget_finish: bool = False,
    _expected_scope_id: int | None = None,
) -> ManifestArtifacts:
    usage = begin_http_budget(http_budget, "local_export")
    with usage.activate(finish=not _defer_http_budget_finish) if usage is not None else nullcontext():
        artifacts = _export_manifest(
            scope_path=scope_path, run_id=run_id, yaml_path=yaml_path,
            report_path=report_path, manifest_json_path=manifest_json_path,
            acquisition_profile_path=acquisition_profile_path,
            capture_attempt_path=capture_attempt_path, http_budget=usage,
            expected_scope_id=_expected_scope_id,
        )
    if usage is not None:
        artifacts.http_budget = usage.receipt()
        artifacts._http_budget_operation = usage
    return artifacts


def _export_manifest(
    *, scope_path, run_id, yaml_path, report_path, manifest_json_path,
    acquisition_profile_path, capture_attempt_path, http_budget: HttpBudgetOperation | None,
    expected_scope_id: int | None,
) -> ManifestArtifacts:
    storage = Storage(settings.db_path)
    try:
        manifest = build_scope_document_manifest(
            scope_path,
            storage=storage,
            run_id=run_id,
            acquisition_profile_path=acquisition_profile_path,
            capture_attempt_path=capture_attempt_path,
            **({"http_budget": http_budget} if http_budget is not None else {}),
            expected_scope_id=expected_scope_id,
        )
        manifest_key = f"{manifest.site_key}_run_{manifest.run_id}"
        if http_budget is not None:
            manifest_key = f"{manifest_key}-{http_budget.operation_id}"
        resolved_yaml_path = (
            Path(yaml_path) if yaml_path else build_default_manifest_yaml_path(manifest_key)
        )
        resolved_report_path = (
            Path(report_path) if report_path else build_default_manifest_report_path(manifest_key)
        )
        resolved_json_path = (
            Path(manifest_json_path) if manifest_json_path else build_default_manifest_json_path(manifest_key)
        )
        rendered_yaml = render_manifest_yaml(manifest).replace("\n", os.linesep).encode("utf-8")
        rendered_report = render_manifest_markdown(manifest).replace("\n", os.linesep).encode("utf-8")
        if http_budget is not None:
            expected_scope_id = manifest.scope_id
        manifest_json = build_web_listening_manifest_v1(
            scope_path,
            storage=storage,
            run_id=manifest.run_id if expected_scope_id is not None else run_id,
            expected_scope_id=expected_scope_id,
            yaml_path=resolved_yaml_path,
            report_path=resolved_report_path,
            manifest_json_path=resolved_json_path,
            acquisition_profile_path=acquisition_profile_path,
            capture_attempt_path=capture_attempt_path,
            precomputed_acquisition_evidence=manifest.acquisition_evidence,
            rendered_yaml=rendered_yaml,
            rendered_report=rendered_report,
        )
    finally:
        with http_budget_delivery_stage(http_budget, "closing_resources"):
            storage.close()
    for path, stage in (
        (resolved_yaml_path, "writing_yaml"),
        (resolved_report_path, "writing_report"),
        (resolved_json_path, "writing_json"),
    ):
        with http_budget_delivery_stage(http_budget, stage):
            path.parent.mkdir(parents=True, exist_ok=True)
    with http_budget_delivery_stage(http_budget, "writing_yaml"):
        resolved_yaml_path.write_bytes(rendered_yaml)
    with http_budget_delivery_stage(http_budget, "writing_report"):
        resolved_report_path.write_bytes(rendered_report)
    with http_budget_delivery_stage(http_budget, "writing_json"):
        resolved_json_path.write_text(render_web_listening_manifest_json(manifest_json), encoding="utf-8")
    return ManifestArtifacts(
        manifest=manifest,
        yaml_path=resolved_yaml_path,
        report_path=resolved_report_path,
        manifest_json=manifest_json,
        manifest_json_path=resolved_json_path,
    )
