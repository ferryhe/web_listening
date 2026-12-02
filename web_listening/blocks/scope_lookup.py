from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from web_listening.blocks.job_orchestration import resolve_scope_plan_path
from web_listening.blocks.monitor_scope_planner import (
    MonitorScopePlan,
    compute_scope_fingerprint,
    compute_semantic_scope_fingerprint,
)
from web_listening.blocks.storage import Storage
from web_listening.models import CrawlScope, Site, SiteSnapshot
from web_listening.tree_targets import TreeTarget


@dataclass(frozen=True)
class SiteContext:
    site: Site
    latest_snapshot: SiteSnapshot | None


def scope_identity_fingerprint(scope: CrawlScope | MonitorScopePlan | TreeTarget) -> str:
    """Compute the fingerprint from the effective traversal fields."""
    return compute_scope_fingerprint(
        seed_url=scope.seed_url,
        allowed_page_prefixes=list(scope.allowed_page_prefixes),
        allowed_file_prefixes=list(scope.allowed_file_prefixes),
        fetch_mode=scope.fetch_mode,
    )


def scope_matches_plan_identity(scope: CrawlScope, plan: MonitorScopePlan | TreeTarget) -> bool:
    """Verify the stored identity against the plan's actual traversal fields."""
    return scope.seed_url == plan.seed_url and scope_identity_fingerprint(scope) == scope_identity_fingerprint(plan)


def _site_by_id(storage: Storage, site_id: int) -> Site | None:
    return storage.get_site(site_id)


def require_site_or_raise(storage: Storage, site_id: int) -> Site:
    site = storage.get_site(site_id)
    if site is None:
        raise LookupError("Site not found")
    return site


def require_scope_or_raise(storage: Storage, scope_id: int) -> CrawlScope:
    scope = storage.get_crawl_scope(scope_id)
    if scope is None:
        raise LookupError("Monitor scope not found")
    return scope


def load_site_context_or_none(storage: Storage, site_id: int) -> SiteContext | None:
    site = storage.get_site(site_id)
    if site is None:
        return None
    return SiteContext(site=site, latest_snapshot=storage.get_latest_snapshot(site_id))


def resolve_scope_path_or_raise(
    storage: Storage, scope_id: int, *, data_dir: str | Path, exact_identity: bool = False,
) -> Path:
    scope = require_scope_or_raise(storage, scope_id)
    try:
        return resolve_scope_plan_path(scope_id, scope=scope, data_dir=data_dir, exact_identity=exact_identity)
    except FileNotFoundError as exc:
        raise LookupError(str(exc)) from exc


class HistoricalScopeMismatchError(ValueError):
    """The supplied plan does not own the archive-backed history."""


def historical_baseline_for_plan(storage: Storage, plan: MonitorScopePlan, scope: CrawlScope) -> dict | None:
    receipt = storage.get_historical_baseline(scope.id) if scope.id is not None else None
    if receipt and (
        receipt["scope_fingerprint"] != compute_semantic_scope_fingerprint(plan)
        or plan.scope_fingerprint != scope_identity_fingerprint(scope)
    ):
        raise HistoricalScopeMismatchError(
            "This scope differs from its imported historical baseline. "
            "Use the approved scope from the archive import."
        )
    return receipt


class ScopeNotFoundError(ValueError):
    """No stored scope matches a monitor plan."""


def find_exact_scope_for_plan(
    storage: Storage, plan: MonitorScopePlan, *, expected_scope_id: int | None = None,
) -> tuple[Site, CrawlScope]:
    """Resolve the actual traversal identity without trusting a declared fingerprint or ID."""
    scope_id = plan.scope_id if expected_scope_id is None else expected_scope_id
    if scope_id is not None:
        if plan.scope_id in {None, scope_id}:
            scope = storage.get_crawl_scope(scope_id)
            if scope is not None and scope_matches_plan_identity(scope, plan):
                site = storage.get_site(scope.site_id)
                if site is not None:
                    return site, scope
        raise ScopeNotFoundError(f"Monitor scope plan does not match registered scope_id={scope_id}.")
    for site in storage.list_sites(active_only=False):
        for scope in storage.list_crawl_scopes(site_id=site.id):
            if scope_matches_plan_identity(scope, plan):
                return site, scope
    raise ScopeNotFoundError(f"Could not find a stored crawl scope matching monitor scope for `{plan.site_key}`.")


def find_scope_for_plan(
    storage: Storage, plan: MonitorScopePlan, *, expected_scope_id: int | None = None,
) -> tuple[Site, CrawlScope]:
    """Return the (Site, CrawlScope) pair that matches the given monitor scope plan."""
    if expected_scope_id is not None:
        return find_exact_scope_for_plan(storage, plan, expected_scope_id=expected_scope_id)
    if plan.scope_id is not None:
        scoped = storage.get_crawl_scope(plan.scope_id)
        if scoped is None:
            raise ValueError(f"Monitor scope references missing scope_id `{plan.scope_id}`.")
        site = _site_by_id(storage, scoped.site_id)
        if site is None:
            raise ValueError(f"Stored crawl scope `{plan.scope_id}` references missing site `{scoped.site_id}`.")
        if scoped.seed_url != plan.seed_url:
            raise ValueError(
                f"Stored crawl scope `{plan.scope_id}` seed_url `{scoped.seed_url}` does not match monitor scope seed_url `{plan.seed_url}`."
            )
        if plan.scope_fingerprint and scope_identity_fingerprint(scoped) != plan.scope_fingerprint:
            raise ValueError(
                f"Stored crawl scope `{plan.scope_id}` does not match monitor scope fingerprint `{plan.scope_fingerprint}`."
            )
        return site, scoped

    plan_fingerprint = plan.scope_fingerprint or scope_identity_fingerprint(plan)
    for site in storage.list_sites(active_only=False):
        for scope in storage.list_crawl_scopes(site_id=site.id):
            if scope.seed_url != plan.seed_url:
                continue
            if scope_identity_fingerprint(scope) == plan_fingerprint:
                return site, scope
            if (
                scope.allowed_page_prefixes == plan.allowed_page_prefixes
                and scope.allowed_file_prefixes == plan.allowed_file_prefixes
                and scope.fetch_mode == plan.fetch_mode
            ):
                return site, scope
    raise ScopeNotFoundError(f"Could not find a stored crawl scope matching monitor scope for `{plan.site_key}`.")
