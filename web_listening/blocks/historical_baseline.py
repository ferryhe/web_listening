from __future__ import annotations

from collections import deque
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from web_listening.blocks.acquisition_gateway import redact_persisted_value
from web_listening.blocks.acquisition_terminal import classify_html_body
from web_listening.blocks.diff import compute_hash, extract_page_links, select_compare_artifact
from web_listening.blocks.monitor_scope_planner import (
    MonitorScopePlan,
    compute_scope_fingerprint,
    compute_semantic_scope_fingerprint,
    load_monitor_scope_plan,
    monitor_scope_to_tree_target,
)
from web_listening.blocks.normalizer import normalize_html
from web_listening.blocks.scope_lookup import ScopeNotFoundError, find_scope_for_plan
from web_listening.blocks.storage import Storage
from web_listening.blocks.tree_bootstrap_workflow import ensure_tree_site
from web_listening.blocks.tree_crawler import (
    ARCHIVE_DIRECTORY_SOURCE_VERSION,
    archive_page_targets,
    archive_pagination_links,
    build_scope_from_site,
    canonical_archive_url,
    get_origin,
    inspect_archive_directory_source,
    is_page_url_in_scope,
)
from web_listening.config import settings
from web_listening.models import AcquisitionAttempt, CrawlRun, CrawlScope, PageSnapshot


ARCHIVE_SCHEMA = "historical-baseline-archive.v1"
RESULT_SCHEMA = "historical-baseline-result.v1"
Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
SHA256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_PAGE_SOURCE_DIAGNOSTICS = {
    "page.not_html": ("path", "Supply a complete HTML document with its body and pagination."),
    "page.error_document": (
        "path", "Restore the original directory page. The supplied HTML is an error page.",
    ),
    "page.canonical_mismatch": (
        "original_url", "Restore the archived HTML for this original URL, including its pagination.",
    ),
    "page.invalid_link": ("path", "Verify that the archived HTML contains valid directory links."),
    "page.pagination_self_link": (
        "original_url", "Restore the original archived page. Its pagination link points to this same page.",
    ),
}


class ArchivePage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    original_url: Nonblank
    observed_at: AwareDatetime
    path: Nonblank
    sha256: SHA256
    encoding: Literal["utf-8", "windows-1252", "iso-8859-1"] = "utf-8"


class ArchiveCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    evidence: Nonblank
    expected_page_urls: list[Nonblank] = Field(min_length=1)


class HistoricalBaselineArchive(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[ARCHIVE_SCHEMA]
    scope_fingerprint: SHA256
    archive_source: Nonblank
    coverage: ArchiveCoverage
    pages: list[ArchivePage] = Field(min_length=1)


@dataclass(slots=True)
class _Page:
    original_url: str
    sha256: str
    encoding: str
    body: bytes
    snapshot: PageSnapshot

    def evidence(self) -> dict:
        return {
            "original_url": self.original_url,
            "observed_at": self.snapshot.captured_at.isoformat().replace("+00:00", "Z"),
            "raw_sha256": self.sha256,
            "byte_count": len(self.body),
            "encoding": self.encoding,
        }


def _result(status: str, *, diagnostics: list[dict] | None = None, **fields) -> dict:
    return {
        "schema_version": RESULT_SCHEMA,
        "status": status,
        "target_requests": 0,
        "new_discoveries": 0,
        "diagnostics": diagnostics or [],
        **fields,
    }


def _inspect_archive(
    scope_path: str | Path, archive_path: str | Path
) -> tuple[dict, MonitorScopePlan | None, dict[str, _Page]]:
    diagnostics: list[dict] = []

    def reject(code, field, message, url=None):
        diagnostics.append({"code": code, "field": field, "url": url, "message": message})

    try:
        plan = load_monitor_scope_plan(scope_path, strict_limits=True)
    except (OSError, ValueError) as exc:
        reject("scope.invalid", "scope_path", f"Read a valid monitor scope YAML: {exc}")
        return _result("rejected", diagnostics=diagnostics), None, {}
    scope_fingerprint = compute_semantic_scope_fingerprint(plan)
    expected_legacy = compute_scope_fingerprint(
        seed_url=plan.seed_url,
        allowed_page_prefixes=plan.allowed_page_prefixes,
        allowed_file_prefixes=plan.allowed_file_prefixes,
        fetch_mode=plan.fetch_mode,
    )
    seed = canonical_archive_url(plan.seed_url)
    if (
        not seed
        or not plan.site_key
        or plan.selection_review_status != "approved"
        or not plan.allowed_page_prefixes
        or not plan.allowed_file_prefixes
        or plan.scope_fingerprint != expected_legacy
        or plan.fetch_mode not in {"http", "browser", "auto"}
    ):
        reject(
            "scope.invalid", "scope_path",
            "Use an approved monitor scope with a valid site key, seed, prefixes and scope fingerprint.",
        )
        return _result("rejected", diagnostics=diagnostics, scope_fingerprint=scope_fingerprint), None, {}
    scope = CrawlScope(
        site_id=0, seed_url=plan.seed_url, allowed_origin=get_origin(plan.seed_url),
        allowed_page_prefixes=plan.allowed_page_prefixes,
    )
    if not is_page_url_in_scope(scope, seed):
        reject("scope.seed_outside", "scope_path", "The governed seed must be a captured page in the monitored scope.", seed)
        return _result("rejected", diagnostics=diagnostics, scope_fingerprint=scope_fingerprint), None, {}

    archive_path = Path(archive_path)
    try:
        archive = HistoricalBaselineArchive.model_validate_json(archive_path.read_bytes())
    except OSError as exc:
        reject("archive.unreadable", "archive_path", f"Read the local archive descriptor: {exc}")
    except ValidationError as exc:
        for error in exc.errors(include_url=False, include_input=False):
            field = ".".join(map(str, error["loc"])) or "archive_path"
            reject("archive.invalid", field, error["msg"])
    if diagnostics:
        return _result("rejected", diagnostics=diagnostics, scope_fingerprint=scope_fingerprint), None, {}

    if archive.scope_fingerprint != scope_fingerprint:
        reject(
            "scope.mismatch", "scope_fingerprint",
            "Use the approved scope covered by these observations. Do not relabel an archive from another scope.",
        )
        return _result("rejected", diagnostics=diagnostics, scope_fingerprint=scope_fingerprint), None, {}

    expected = {}
    for index, url in enumerate(archive.coverage.expected_page_urls):
        field = f"coverage.expected_page_urls.{index}"
        canonical_url = canonical_archive_url(url)
        if not canonical_url or not is_page_url_in_scope(scope, canonical_url):
            reject("coverage.outside_scope", field, "List only original URLs in the approved scope.", url)
        elif canonical_url in expected:
            reject("coverage.duplicate", field, "List this original URL once.", url)
        else:
            expected[canonical_url] = url
    if seed not in expected:
        reject("coverage.seed_missing", "coverage.expected_page_urls", "Include the original governed seed in the page inventory.", plan.seed_url)
    if len(expected) > plan.max_pages:
        reject("coverage.page_budget", "coverage.expected_page_urls", "Use a reviewed scope with enough pages to revisit this inventory.")

    pages = {}
    listed = set()
    original_paths: dict[Path, int] = {}
    root = archive_path.parent.resolve()
    now = datetime.now(timezone.utc)
    for index, page in enumerate(archive.pages):
        url = page.original_url
        field = f"pages.{index}"
        canonical_url = canonical_archive_url(url)
        if canonical_url not in expected:
            reject("page.outside_coverage", f"{field}.original_url", "Match the original URL to the in-scope page inventory.", url)
            continue
        if canonical_url in listed:
            reject("page.duplicate", f"{field}.original_url", "Supply exactly one capture per original URL.", url)
            continue
        listed.add(canonical_url)
        if page.observed_at > now:
            reject("page.observation_in_future", f"{field}.observed_at", "Supply the actual historical observation time with a UTC offset.", url)
            continue
        relative_path = Path(page.path)
        try:
            if relative_path.anchor:
                raise ValueError("use a local path below the archive descriptor directory")
            path = (root / relative_path).resolve()
            if not path.is_relative_to(root):
                raise ValueError("use a local path below the archive descriptor directory")
            if path in original_paths:
                reject(
                    "page.duplicate_path", f"{field}.path",
                    f"Restore this page's separately saved original file. The path is already used by "
                    f"pages.{original_paths[path]}.path.",
                    url,
                )
                continue
            original_paths[path] = index
            raw = path.read_bytes()
        except (OSError, ValueError, RuntimeError) as exc:
            reject("page.unreadable", f"{field}.path", f"Supply the archived HTML file: {exc}", url)
            continue
        if hashlib.sha256(raw).hexdigest() != page.sha256:
            reject("page.sha256_mismatch", f"{field}.sha256", "Restore the original file bytes and verify them against the archive checksum.", url)
            continue
        try:
            html = raw.decode("utf-8-sig" if page.encoding == "utf-8" else page.encoding)
        except UnicodeDecodeError:
            reject("page.encoding", f"{field}.encoding", "Specify the archived HTML's original character encoding.", url)
            continue
        source_issue, adjacent = inspect_archive_directory_source(html, url, require_document=True)
        if source_issue is not None:
            field_name, message = _PAGE_SOURCE_DIAGNOSTICS[source_issue]
            reject(source_issue, f"{field}.{field_name}", message, url)
            continue
        try:
            normalized = normalize_html(html, url)
            if classify_html_body(extracted_text=normalized.content_text, raw_text=html) == "blocked":
                reject(
                    "page.blocked", f"{field}.path",
                    "Restore the historical directory page. The supplied HTML is an access or verification page.",
                    url,
                )
                continue
            media_type = "application/xhtml+xml" if html.lstrip().startswith("<?xml") else "text/html"
            links, directory_entries = extract_page_links(
                html, url, include_directory_entries=True, content_type=media_type, archive_directory=True,
            )
        except ValueError:
            reject("page.invalid_link", f"{field}.path", "Verify that the archived HTML contains valid directory links.", url)
            continue
        hash_basis, compare_text = select_compare_artifact(
            fit_markdown=normalized.fit_markdown,
            markdown=normalized.markdown,
            content_text=normalized.content_text,
        )
        if not compare_text.strip() or directory_entries is None:
            reject("page.not_comparable", f"{field}.path", "Supply a substantive, comparable directory HTML capture.", url)
            continue

        pages[canonical_url] = _Page(
            original_url=url, sha256=page.sha256, encoding=page.encoding, body=raw,
            snapshot=PageSnapshot(
                scope_id=0, page_id=0, run_id=0,
                captured_at=page.observed_at.astimezone(timezone.utc),
                content_hash=compute_hash(compare_text), raw_html=html,
                cleaned_html=normalized.cleaned_html, content_text=normalized.content_text,
                markdown=normalized.markdown, fit_markdown=normalized.fit_markdown,
                metadata_json={
                    **normalized.metadata, "hash_basis": hash_basis,
                    "hash_normalization": "whitespace-normalized-v1",
                    "archive_directory_comparable": True,
                    "archive_directory_source_version": ARCHIVE_DIRECTORY_SOURCE_VERSION,
                    "archive_pagination_links": sorted(adjacent),
                },
                fetch_mode="external_archive", final_url=url,
                links=links, directory_entries=directory_entries,
            ),
        )

    for url in expected.keys() - listed:
        reject("coverage.page_missing", "pages", "Add the original HTML and checksum for this expected archive page.", expected[url])
    if diagnostics:
        return _result("rejected", diagnostics=diagnostics, scope_fingerprint=scope_fingerprint), None, {}

    queue = deque([(seed, 0)])
    depths = {seed: 0}
    while queue:
        url, depth = queue.popleft()
        page = pages[url]
        pagination = archive_pagination_links(page.snapshot)
        successors = archive_page_targets(scope, page.snapshot.links, pagination)
        for link in sorted(pagination):
            if canonical_archive_url(link) not in successors:
                reject(
                    "coverage.pagination_outside_traversal", "coverage",
                    "Ensure the approved scope and its HTML links let a governed run revisit every pagination page.", link,
                )
        for successor in sorted(successors):
            if successor not in pages:
                reject("coverage.linked_page_missing", "pages", "Archive this linked in-scope page and add it to the inventory.", successor)
            elif successor not in depths and depth < plan.max_depth:
                depths[successor] = depth + 1
                queue.append((successor, depth + 1))
    for url in sorted(pages.keys() - depths.keys()):
        reject("coverage.unreachable_page", "coverage", "Use the governed seed, page links and reviewed depth that reach this archive page.", expected[url])
    if diagnostics:
        return _result("rejected", diagnostics=diagnostics, scope_fingerprint=scope_fingerprint), None, {}

    pages = {url: pages[url] for url in depths}
    for url, page in pages.items():
        page.snapshot.metadata_json["tree_depth"] = depths[url]
    evidence = {
        "scope_fingerprint": scope_fingerprint,
        "archive_source": redact_persisted_value(archive.archive_source),
        "coverage": {
            "evidence": redact_persisted_value(archive.coverage.evidence),
            "expected_page_urls": [redact_persisted_value(expected[url]) for url in depths],
        },
        "pages": [page.evidence() for page in pages.values()],
    }
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return _result("ready", archive_sha256=digest, **evidence), plan, pages


def preview_historical_baseline(*, scope_path: str | Path, archive_path: str | Path) -> dict:
    """Verify a local historical archive without opening the tracking database."""
    result, _, _ = _inspect_archive(scope_path, archive_path)
    return result


def import_historical_baseline(
    *, scope_path: str | Path, archive_path: str | Path, db_path: str | Path | None = None
) -> dict:
    """Initialize an unused scope transactionally, or replay the same receipt."""
    preview, plan, pages = _inspect_archive(scope_path, archive_path)
    if plan is None:
        return preview
    try:
        with closing(Storage(db_path if db_path is not None else settings.db_path)) as storage:
            storage.begin_execution_transaction()
            try:
                result = _import_archive(storage, plan, pages, preview)
            except BaseException:
                storage.rollback_execution_transaction()
                raise
            if result["status"] == "imported":
                storage.commit_execution_transaction()
            else:
                storage.rollback_execution_transaction()
            return result
    except (OSError, sqlite3.Error):
        return _result(
            "rejected",
            diagnostics=[{
                "code": "storage.unavailable", "field": "database", "url": None,
                "message": "Check that the tracking database is writable and retry after any other operation finishes.",
            }],
        )


def _import_archive(storage: Storage, plan: MonitorScopePlan, pages: dict[str, _Page], preview: dict) -> dict:
    try:
        _, scope = find_scope_for_plan(storage, plan)
    except ScopeNotFoundError:
        target = monitor_scope_to_tree_target(plan)
        site = ensure_tree_site(storage, target)
        scope = build_scope_from_site(
            site,
            max_depth=plan.max_depth, max_pages=plan.max_pages, max_files=plan.max_files,
            allowed_page_prefixes=target.allowed_page_prefixes,
            allowed_file_prefixes=target.allowed_file_prefixes,
        ).model_copy(update={
            "fetch_mode": target.fetch_mode,
            "fetch_config_json": target.fetch_config_json,
        })
    except ValueError as exc:
        return _result(
            "rejected", diagnostics=[{
                "code": "scope.stored_mismatch", "field": "scope_path", "url": plan.seed_url,
                "message": f"{exc} Use the matching scope or a plan without a database-specific scope ID for a fresh database.",
            }],
        )
    archive_sha256 = preview["archive_sha256"]
    if scope.id is not None:
        prior_receipt = storage.get_historical_baseline(scope.id)
        if prior_receipt and prior_receipt["archive_sha256"] == archive_sha256:
            return _result("already_imported", baseline=prior_receipt)
        if (
            scope.is_initialized or scope.baseline_run_id is not None
            or storage.scope_has_crawl_history(scope.id)
        ):
            return _result(
                "rejected", scope_id=scope.id, baseline_run_id=scope.baseline_run_id,
                diagnostics=[{
                    "code": "scope.history_exists", "field": "scope_path", "url": plan.seed_url,
                    "message": "Keep the existing baseline for ongoing runs, or select a separate unused tracking database for this archive.",
                }],
            )
        if scope.allowed_origin != get_origin(plan.seed_url):
            return _result(
                "rejected", diagnostics=[{
                    "code": "scope.stored_mismatch", "field": "scope_path", "url": plan.seed_url,
                    "message": "Use a stored scope whose allowed origin matches the approved seed.",
                }],
            )

    stored = storage.add_crawl_scope(scope) if scope.id is None else scope
    imported = datetime.now(timezone.utc)
    imported_at = imported.isoformat().replace("+00:00", "Z")
    observations = [page.snapshot.captured_at for page in pages.values()]
    run = storage.add_crawl_run(CrawlRun(
        scope_id=stored.id, run_type="historical_baseline", status="completed",
        started_at=min(observations), finished_at=max(observations), pages_seen=len(pages),
    ))
    receipt = {
        "decision": "initialize_unused_scope",
        "scope_id": stored.id,
        "scope_fingerprint": preview["scope_fingerprint"],
        "run_id": run.id,
        "archive_sha256": archive_sha256,
        "archive_source": preview["archive_source"],
        "coverage": preview["coverage"],
        "imported_at": imported_at,
        "pages": [],
    }
    originals = {}
    for url, page in pages.items():
        depth = page.snapshot.metadata_json["tree_depth"]
        tracked = storage.upsert_tracked_page(scope_id=stored.id, canonical_url=url, depth=depth, run_id=run.id)
        evidence = page.evidence()
        attempt_id = hashlib.sha256(f"historical-baseline\0{run.id}\0{url}".encode()).hexdigest()
        storage.add_acquisition_attempt(AcquisitionAttempt(
            attempt_id=attempt_id, request_id=attempt_id,
            scope_id=stored.id, run_id=run.id, position=0,
            executor_id="historical_baseline_import", executor_version=ARCHIVE_SCHEMA,
            requested_url=page.original_url, final_url=page.original_url,
            requested_at=imported, started_at=imported, finished_at=imported,
            classification="accepted", accepted=True, reason="accepted",
            validation={"archive_sha256": archive_sha256, **evidence},
            authority_mode="external_archive",
        ))
        captured = storage.add_page_snapshot(page.snapshot.model_copy(update={
            "scope_id": stored.id, "page_id": tracked.id, "run_id": run.id, "attempt_id": attempt_id,
            "metadata_json": {
                **page.snapshot.metadata_json,
                "historical_baseline": {
                    **evidence, "archive_sha256": archive_sha256,
                    "archive_source": receipt["archive_source"], "imported_at": imported_at,
                },
            },
        }))
        storage.upsert_tracked_page(
            scope_id=stored.id, canonical_url=url, depth=depth, run_id=run.id,
            latest_hash=captured.content_hash, latest_snapshot_id=captured.id,
        )
        receipt["pages"].append({**evidence, "snapshot_id": captured.id})
        originals[captured.id] = page.body

    storage.save_historical_baseline(receipt, originals)
    storage.update_crawl_scope(stored.model_copy(update={
        "is_initialized": True, "baseline_run_id": run.id,
        "max_depth": plan.max_depth, "max_pages": plan.max_pages, "max_files": plan.max_files,
    }))
    return _result("imported", baseline=receipt)
