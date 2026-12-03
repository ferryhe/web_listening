from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
from importlib import metadata
from urllib.parse import SplitResult, urlsplit, urlunsplit, unquote_plus

from web_listening.blocks.acquisition_evidence import (
    load_acquisition_evidence,
    persisted_acquisition_evidence,
)
from web_listening.blocks.acquisition_gateway import redact_persisted_value
from web_listening.blocks.diff import (
    compute_diff,
    compute_hash,
    extract_page_links,
    find_document_links,
)
from web_listening.blocks.http_budget import HttpBudgetOperation
from web_listening.blocks.monitor_scope_planner import load_monitor_scope_plan
from web_listening.blocks.scope_lookup import (
    find_exact_scope_for_plan,
    find_scope_for_plan,
    historical_baseline_for_plan,
    scope_identity_fingerprint,
)
from web_listening.blocks.section_discovery import render_yaml
from web_listening.blocks.storage import Storage
from web_listening.blocks.tree_crawler import (
    archive_absence_basis,
    archive_comparison_run_ids,
    _captured_directory_urls,
    align_archive_pages,
    archive_file_changes,
    archive_pagination_note,
    canonicalize_tracked_url,
    directory_file_url,
    file_observation_document,
    sanitize_request_url,
    _TRACKING_QUERY_KEYS,
    _TRACKING_QUERY_PREFIXES,
    scope_run_file_digest_changes,
    is_comparable_archive_snapshot,
    complete_archive_history,
    _tracking_neutral_compare_text,
)
from web_listening.config import settings
from web_listening.models import (
    CrawlRun,
    CrawlScope,
    DirectoryEntry,
    Document,
    FileObservation,
    PageSnapshot,
    TrackedPage,
)

SCHEMA_VERSION = "web-listening-manifest.v1"


def _utc_iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return raw
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _artifact_base(*paths: str | Path | None) -> Path:
    absolute_parents = [Path(path).parent for path in paths if path is not None and Path(path).is_absolute()]
    if absolute_parents:
        return Path(os.path.commonpath([str(parent) for parent in absolute_parents]))
    data_dir = Path(settings.data_dir)
    return data_dir.parent if data_dir.name == "data" and not data_dir.is_absolute() else data_dir


def _relative_artifact_root(manifest_json_path: str | Path | None, artifact_base: Path) -> str:
    if manifest_json_path is None:
        return "."
    manifest_parent = Path(manifest_json_path).parent
    if not manifest_parent.is_absolute():
        manifest_parent = Path.cwd() / manifest_parent
    base = artifact_base if artifact_base.is_absolute() else Path.cwd() / artifact_base
    relative = os.path.relpath(base, manifest_parent)
    return "." if relative == "." else Path(relative).as_posix()


def _portable_path(path: str | Path | None, *, artifact_base: Path | None = None) -> str | None:
    if path is None:
        return None
    value = str(path).strip()
    if not value:
        return None
    candidate = Path(value)
    if not candidate.is_absolute():
        return candidate.as_posix()
    if artifact_base is not None:
        base = artifact_base if artifact_base.is_absolute() else Path.cwd() / artifact_base
        try:
            return candidate.relative_to(base).as_posix()
        except ValueError:
            pass
    parts = candidate.parts
    if "data" in parts:
        data_index = parts.index("data")
        return Path(*parts[data_index:]).as_posix()
    try:
        return candidate.relative_to(Path.cwd()).as_posix()
    except ValueError:
        return candidate.name


def _portable_acquisition_evidence(evidence: dict | None, *, artifact_base: Path) -> dict | None:
    if evidence is None:
        return None
    payload = dict(evidence)
    raw_paths = evidence.get("input_paths")
    if isinstance(raw_paths, dict):
        payload["input_paths"] = {
            str(key): _portable_path(value, artifact_base=artifact_base) or ""
            for key, value in raw_paths.items()
        }
    return payload


def _artifact_sha256(path: str | Path | None, rendered: bytes | None) -> str | None:
    if rendered is not None:
        return hashlib.sha256(rendered).hexdigest()
    if path is None:
        return None
    candidate = Path(path)
    if not candidate.exists() or not candidate.is_file():
        return None
    digest = hashlib.sha256()
    with candidate.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_size(path: str | Path | None) -> int | None:
    if path is None:
        return None
    candidate = Path(path)
    if not candidate.exists() or not candidate.is_file():
        return None
    return candidate.stat().st_size


def _checksum(value: str | None) -> dict[str, str] | None:
    return {"algorithm": "sha256", "value": value} if value else None


def _producer_version() -> str | None:
    for package_name in ("web-listening", "web_listening"):
        try:
            return metadata.version(package_name)
        except metadata.PackageNotFoundError:
            continue
    return None


def _run_manifest_state(status: str) -> str:
    normalized = (status or "").lower()
    if normalized == "completed":
        return "completed"
    if normalized in {"failed", "error"}:
        return "failed"
    if normalized in {"cancelled", "canceled"}:
        return "cancelled"
    if normalized in {"queued", "running", "started"}:
        return "partial"
    return normalized or "partial"


def _item_id(scope_id: int | None, url: str | None, fallback: str) -> str:
    seed = url or fallback
    return "item-" + hashlib.sha256(f"{scope_id or 0}:{seed}".encode("utf-8")).hexdigest()[:16]


def _file_observation_item(
    observation: FileObservation,
    *,
    page_url: str | None,
    document: Document | None,
    run: CrawlRun,
    source_id: str,
    run_id_text: str,
    input_paths: list[str],
    extraction_method: str | None,
    generated_text: str,
    directory_url: str | None = None,
) -> dict:
    resolved_url = observation.download_url or observation.discovered_url
    file_url = directory_url or resolved_url
    return {
        "item_id": _item_id(observation.scope_id, file_url, f"file-observation-{observation.id or 0}"),
        "item_type": "file_link",
        "url": file_url,
        "title": document.title or None if document else None,
        "status": "new",
        "observed_at": _utc_iso(document.downloaded_at if document else None) or _utc_iso(run.finished_at) or generated_text,
        "provenance": {
            "source_id": source_id,
            "run_id": run_id_text,
            "input_artifacts": input_paths,
            "parent_item_id": _item_id(observation.scope_id, page_url, f"page-{observation.page_id}"),
            "observed_at": _utc_iso(document.downloaded_at if document else None) or _utc_iso(run.finished_at),
            "extraction_method": extraction_method,
        },
        "content_type": document.content_type if document else None,
        "http_status": None,
        "checksum": _checksum(document.sha256 if document else None),
        "metadata": {
            "document_id": document.id if document and document.id else None,
            "doc_type": document.doc_type if document else None,
            "page_url": page_url,
            "file_observation_id": observation.id or 0,
            **({"download_url": resolved_url} if file_url != resolved_url else {}),
        },
    }


def _page_snapshot_observation(snapshot: PageSnapshot, source_id: str) -> dict:
    archive = snapshot.metadata_json.get("historical_baseline")
    return {
        "origin": "external_archive" if archive else "governed_run",
        "source_id": source_id,
        "page_url": snapshot.final_url,
        "run_id": snapshot.run_id,
        "snapshot_id": snapshot.id,
        "attempt_id": snapshot.attempt_id,
        "observed_at": _utc_iso(snapshot.captured_at),
        **(archive or {}),
    }


def _archive_inventory_observation(snapshots: list[PageSnapshot], source_id: str) -> dict | None:
    if not snapshots or any(not is_comparable_archive_snapshot(snapshot) for snapshot in snapshots):
        return None
    reference = min(snapshots, key=lambda snapshot: snapshot.id or 0)
    archive = reference.metadata_json["historical_baseline"]
    last_observed = max((s.captured_at for s in snapshots if s.captured_at is not None), default=None)
    return {
        "origin": "external_archive",
        "comparison_role": "archive_inventory",
        "source_id": source_id,
        "run_id": reference.run_id,
        "snapshot_id": None,
        "snapshot_ids": sorted(s.id for s in snapshots if s.id is not None),
        "observed_at": _utc_iso(last_observed),
        "archive_source": archive["archive_source"],
        "archive_sha256": archive["archive_sha256"],
    }


def _add_historical_snapshot_comparison(
    metadata: dict,
    snapshot: PageSnapshot,
    prior: PageSnapshot | None,
    source_id: str,
    archive_inventory: dict | None = None,
) -> None:
    if snapshot.metadata_json.get("historical_baseline") or (
        prior and prior.metadata_json.get("historical_baseline")
    ):
        metadata["snapshot"] = _page_snapshot_observation(snapshot, source_id)
        metadata["prior_snapshot"] = _page_snapshot_observation(prior, source_id) if prior else None
    elif prior is None and archive_inventory is not None:
        metadata["snapshot"] = _page_snapshot_observation(snapshot, source_id)
        metadata["prior_snapshot_id"] = None
        metadata["prior_snapshot"] = archive_inventory


def _link_identity(url: str, archive_backed: bool) -> str:
    if archive_backed:
        return canonicalize_tracked_url(url) or url
    try:
        original = urlsplit(url)
        normalized = urlsplit(sanitize_request_url(url))
        return urlunsplit(normalized._replace(fragment=original.fragment)) if normalized.netloc else url
    except ValueError:
        return url


def _links_by_identity(snapshot: PageSnapshot, archive_backed: bool) -> dict[str, str]:
    if not archive_backed:
        result = {}
        for url in snapshot.links:
            parts = urlsplit(url)
            fields = [field for field in parts.query.split("&") if field and not (
                unquote_plus(field.partition("=")[0]).lower() in _TRACKING_QUERY_KEYS
                or unquote_plus(field.partition("=")[0]).lower().startswith(_TRACKING_QUERY_PREFIXES)
            )]
            result[_link_identity(url, False)] = urlunsplit(parts._replace(query="&".join(fields)))
        return result
    documents = set(find_document_links(snapshot.links))
    result: dict[str, str] = {}
    for url in sorted(snapshot.links):
        identity = _link_identity(url, archive_backed=True)
        if identity not in result or url == identity:
            result[identity] = identity if url in documents else url
    return result


def _link_changes(snapshots, history, absence_basis, archive_backed):
    prior_links = {_link_identity(url, archive_backed) for snapshot in history for url in snapshot.links}
    current_links = {identity for snapshot in snapshots for identity in _links_by_identity(snapshot, archive_backed)}
    missing = {
        identity for snapshot in snapshots
        if (prior := absence_basis.get(snapshot.page_id)) is not None
        for identity in _links_by_identity(prior, archive_backed)
        if identity not in current_links
    }
    return current_links - prior_links if history else set(), missing


def scope_run_ordinary_page_basis(storage, scope, run):
    """Use the frozen, successful run or verified bootstrap for ordinary v2."""
    jobs = {
        job.run_id for job in storage.list_jobs(scope_id=scope.id, job_type="scope.run", limit=-1)
        if job.run_id is not None and job.run_id < run.id and job.status == "completed"
        and job.acquisition_result_v2 and job.acquisition_result_v2.get("full_success") is True
        and job.acquisition_result_v2.get("run_id") == f"scope-run-{job.run_id}"
    }
    if not jobs and scope.baseline_run_id is None:
        return None
    current = storage.list_page_snapshots_for_run(scope.id, run.id)
    frozen = [snapshot.metadata_json.get("file_comparison_run_ids") for snapshot in current]
    if not frozen or any(not isinstance(ids, list) or ids != frozen[0] for ids in frozen):
        return None
    jobs.intersection_update(frozen[0])
    if scope.baseline_run_id in frozen[0]:
        baseline = storage.get_crawl_run(scope.baseline_run_id)
        if baseline and baseline.scope_id == scope.id and baseline.run_type == "bootstrap" and baseline.status == "completed":
            jobs.add(baseline.id)
    history = [s for s in storage.list_scope_page_snapshots(scope.id)
               if s.run_id in jobs and s.status_code == 200 and s.directory_entries is not None
               and not s.metadata_json.get("directory_entries_unsupported")]
    if not history:
        return None
    latest = max(s.run_id for s in history)
    return current, {s.page_id: s for s in history if s.run_id == latest}


def scope_run_ordinary_page_changes(storage, scope, run):
    basis = scope_run_ordinary_page_basis(storage, scope, run)
    if basis is None:
        return None
    current, prior = basis
    return sum(s.page_id not in prior or compute_hash(_tracking_neutral_compare_text(s)) !=
               compute_hash(_tracking_neutral_compare_text(prior[s.page_id])) for s in current)


def scope_run_has_link_changes(storage, scope, run, archive_backed):
    snapshots = storage.list_page_snapshots_for_run(scope.id, run.id)
    history = [s for s in storage.list_scope_page_snapshots(scope.id) if s.run_id < run.id]
    archived_pages = {s.page_id for s in history if s.metadata_json.get("historical_baseline")}
    if archive_backed:
        snapshots = [s for s in snapshots if is_comparable_archive_snapshot(s)]
        history = [s for s in history if is_comparable_archive_snapshot(s)]
        absence_basis = archive_absence_basis(storage, scope, snapshots, history, archived_pages) or {}
    else:
        basis = scope_run_ordinary_page_basis(storage, scope, run)
        if basis is not None:
            current, prior = basis
            current_links = {_link_identity(url, False) for snapshot in current for url in snapshot.links}
            prior_links = {_link_identity(url, False) for snapshot in prior.values() for url in snapshot.links}
            observed_prior = {_link_identity(url, False) for snapshot in current
                              for url in (prior[snapshot.page_id].links if snapshot.page_id in prior else [])}
            return bool((current_links - prior_links) or (observed_prior - current_links))
        absence_basis = {s.page_id: s for s in sorted(history, key=lambda s: (s.run_id, s.id or 0))}
    if any(_link_changes(snapshots, history, absence_basis, archive_backed)):
        return True
    if archive_backed:
        complete = complete_archive_history(storage, scope, history, archived_pages, archive_comparison_run_ids(snapshots))
        if complete and len(align_archive_pages(storage, scope, {s.page_id: s for s in snapshots}, complete[-1])) == len(complete[-1]):
            prior = {_link_identity(url, True) for s in complete[-1].values() for url in s.links}
            current = {_link_identity(url, True) for s in snapshots for url in s.links}
            return bool(current - prior)
    return False


def scope_run_archive_page_changes(storage, scope, run):
    snapshots = [s for s in storage.list_page_snapshots_for_run(scope.id, run.id) if is_comparable_archive_snapshot(s)]
    history = [s for s in storage.list_scope_page_snapshots(scope.id) if s.run_id < run.id and is_comparable_archive_snapshot(s)]
    archived_pages = {s.page_id for s in history if s.metadata_json.get("historical_baseline")}
    complete = complete_archive_history(storage, scope, history, archived_pages, archive_comparison_run_ids(snapshots))
    if not complete:
        return None
    previous = align_archive_pages(storage, scope, {s.page_id: s for s in snapshots}, complete[-1])
    return sum(
        s.page_id not in previous or compute_hash(_tracking_neutral_compare_text(s)) != compute_hash(_tracking_neutral_compare_text(previous[s.page_id]))
        for s in snapshots
    )


def scope_run_archive_file_changes(storage, scope, run):
    snapshots = [s for s in storage.list_page_snapshots_for_run(scope.id, run.id) if is_comparable_archive_snapshot(s)]
    history = [s for s in storage.list_scope_page_snapshots(scope.id) if s.run_id < run.id and is_comparable_archive_snapshot(s)]
    archived_pages = {s.page_id for s in history if s.metadata_json.get("historical_baseline")}
    complete = complete_archive_history(storage, scope, history, archived_pages, archive_comparison_run_ids(snapshots))
    basis = archive_absence_basis(storage, scope, snapshots, history, archived_pages)
    body_parent_keys = {(s.run_id, s.page_id) for directory in complete for s in directory.values()}
    return archive_file_changes(storage, scope, snapshots, history, basis, body_parent_keys=body_parent_keys)


def _page_link_items(
    *,
    scope_id: int,
    storage: Storage,
    scope: CrawlScope,
    run: CrawlRun,
    snapshots: list[PageSnapshot],
    history: list[PageSnapshot],
    previous: dict[int, PageSnapshot],
    absence_basis: dict[int, PageSnapshot],
    archive_backed: bool,
    archive_inventory: dict | None,
    pages: dict[int, TrackedPage],
    source_id: str,
    input_paths: list[str],
    extraction_method: str | None,
) -> list[dict]:
    """Compare the requested observation with history strictly preceding its run.

    Absence is evidence only when the referring page was observed again. An
    unvisited page (budget, failure, or partial crawl) cannot establish removal.
    Discovery alone is not evidence that the linked body's content changed.
    """
    current = {s.page_id: s for s in snapshots}
    links_by_snapshot = {snapshot.id: _links_by_identity(snapshot, archive_backed) for snapshot in snapshots}
    current_links = set().union(*links_by_snapshot.values())
    new_links, _ = _link_changes(snapshots, history, absence_basis, archive_backed)
    changed_targets = set()
    for page_id, snapshot in current.items():
        if (page_id in previous and page_id in pages
                and (compute_hash(_tracking_neutral_compare_text(previous[page_id])) != compute_hash(_tracking_neutral_compare_text(snapshot)) if archive_backed else compute_diff(previous[page_id].content_hash, snapshot.content_hash)[0])):
            changed_targets.add(pages[page_id].canonical_url)
            if archive_backed:
                changed_targets.update(_captured_directory_urls(storage, scope, [snapshot]))
    result = {}
    for snapshot in snapshots:
        page = pages.get(snapshot.page_id)
        page_url = page.canonical_url if page else snapshot.final_url
        absence_snapshot = absence_basis.get(snapshot.page_id)
        absent_links = _links_by_identity(absence_snapshot, archive_backed) if absence_snapshot else {}
        missing = absent_links.keys() - current_links
        observed_links = links_by_snapshot[snapshot.id]
        for identity in sorted(observed_links.keys() | missing):
            is_missing = identity in missing
            url = absent_links[identity] if is_missing else observed_links[identity]
            prior = absence_snapshot if is_missing else previous.get(snapshot.page_id)
            state = (
                "missing"
                if is_missing
                else (
                    "existing"
                    if not history
                    else (
                        "new"
                        if identity in new_links
                        else "changed" if identity in changed_targets else "existing"
                    )
                )
            )
            parent = (
                _item_id(scope_id, page.canonical_url, f"page-{page.id}")
                if page
                else None
            )
            item = {
                "item_id": _item_id(scope_id, identity, identity),
                "item_type": "file_link" if find_document_links([url]) else "page_link",
                "url": url,
                "title": None,
                "status": state,
                "item_state": state,
                "discovered_from": page_url,
                "parent_item_id": parent,
                "observed_at": _utc_iso(snapshot.captured_at),
                "provenance": {
                    "source_id": source_id,
                    "run_id": f"run-{run.id}",
                    "input_artifacts": input_paths,
                    "parent_item_id": parent,
                    "observed_at": _utc_iso(snapshot.captured_at),
                    "extraction_method": extraction_method,
                },
                "content_type": None,
                "http_status": None,
                "checksum": None,
                "metadata": {
                    "page_url": page_url,
                    "snapshot_id": snapshot.id,
                    "source_run_id": run.id,
                    "prior_snapshot_id": prior.id if prior else None,
                },
            }
            _add_historical_snapshot_comparison(
                item["metadata"], snapshot, prior, source_id,
                archive_inventory if state == "new" else None,
            )
            # Multiple referring pages still deliver one stable URL item.
            result.setdefault(item["item_id"], item)
    return sorted(result.values(), key=lambda item: item["url"])


_LEGACY_NUMERIC_AMP = re.compile(r"(0*38|[xX]0*26)%3[bB]")


def _legacy_parameter_matches(captured: str, original: str, *, fragment: bool) -> bool:
    # Some HTML parsers also consume the semicolonless "&amp" in "&amp%3B".
    if captured in (original, f"amp%3B{original}", f"%3B{original}") or (
        original.startswith("amp%3B") and captured == original.removeprefix("amp")
    ):
        return True
    if fragment and captured.startswith("%23"):
        entity = _LEGACY_NUMERIC_AMP.match(captured, 3)
        return entity is not None and captured[entity.end():] == original
    return False


def _legacy_url_component_matches(
    captured: str, original: str, *, fragment: bool = False
) -> bool:
    current_parts = captured.split("&")
    original_parts = original.split("&")
    return (
        len(current_parts) == len(original_parts)
        and current_parts[0] == original_parts[0]
        and all(
            _legacy_parameter_matches(current_part, original_part, fragment=fragment)
            for current_part, original_part in zip(current_parts[1:], original_parts[1:])
        )
    )


def _legacy_url_matches(captured: SplitResult, original: SplitResult) -> bool:
    def components_match(candidate: SplitResult) -> bool:
        return _legacy_url_component_matches(captured.query, candidate.query) and (
            _legacy_url_component_matches(captured.fragment, candidate.fragment, fragment=True)
        )

    if components_match(original):
        return True
    entity = _LEGACY_NUMERIC_AMP.match(captured.fragment)
    if entity is None:
        return False

    # A numeric ampersand in the old raw HTML could start a fragment at its "#".
    query_parts = original.query.split("&")
    for index in range(1, len(query_parts)):
        escaped_query = f"&#{entity[1]};".join(
            ("&".join(query_parts[:index]), "&".join(query_parts[index:]))
        )
        raw_url = original._replace(query=escaped_query).geturl()
        if components_match(urlsplit(redact_persisted_value(raw_url))):
            return True
    return False


def _resolve_legacy_directory_entries(
    snapshot: PageSnapshot, entries: list[DirectoryEntry]
) -> list[DirectoryEntry] | None:
    # Old snapshots sanitize their raw HTML and their extracted URLs independently.
    # In an absolute href, the raw HTML pass can encode "&amp;" as "&amp%3B".
    targets_by_location = defaultdict(set)
    for target in snapshot.links:
        url = urlsplit(target)
        targets_by_location[url._replace(query="", fragment="")].add(
            (target, url)
        )

    result = []
    for entry in entries:
        entry = DirectoryEntry.model_validate(redact_persisted_value(entry.model_dump()))
        url = urlsplit(entry.target_url)
        matches = {
            target
            for target, original in targets_by_location.get(
                url._replace(query="", fragment=""), ()
            )
            if _legacy_url_matches(url, original)
        }
        if entry.relative_xhtml_href:
            # Legacy XML discovery omitted XHTML anchors. A raw relative href
            # survived absolute URL redaction and resolves against the saved parent.
            matches.add(entry.target_url)
        if len(matches) != 1:
            return None
        target, = matches
        result.append(entry.model_copy(update={"target_url": target}))
    return result


type HeadingOptions = tuple[tuple[str, ...], ...]
type DirectoryEntryKey = tuple[str, str, tuple[str, ...], str, HeadingOptions]


def _missing_directory_context(old: DirectoryEntryKey, new: DirectoryEntryKey) -> bool:
    if old[3] and new[3] and old[3] != new[3]:
        return False
    # An uncertain slot must stay in its original position relative to reliable headings.
    old_slots = old[4] or tuple((label,) for label in old[2])
    new_slots = new[4] or tuple((label,) for label in new[2])
    return all(not set(before).isdisjoint(after) for before, after in zip(old_slots, new_slots))


def _recorded_page_media_type(storage: Storage, snapshot: PageSnapshot) -> str:
    attempt = (
        storage.get_acquisition_attempt(snapshot.attempt_id)
        if snapshot.attempt_id
        else None
    )
    if attempt is None or not attempt.canonical_json:
        return ""
    try:
        media_type = json.loads(attempt.canonical_json)["result"]["content"]["media_type"]
    except (KeyError, TypeError, json.JSONDecodeError):
        return ""
    return media_type if isinstance(media_type, str) else ""


def _directory_entry_items(
    storage: Storage,
    current_pages: dict[int, PageSnapshot],
    history: list[PageSnapshot],
    pages: dict[int, TrackedPage],
) -> list[dict]:
    current = {
        page_id: snapshot
        for page_id, snapshot in current_pages.items()
        if snapshot.directory_entries is not None
    }
    if not current:
        return []

    def parent_url(snapshot: PageSnapshot) -> str:
        page = pages.get(snapshot.page_id)
        return redact_persisted_value(page.canonical_url) if page else snapshot.final_url

    history_by_page = defaultdict(list)
    complete_history = set()
    for snapshot in sorted(history, key=lambda s: (s.run_id, s.id or 0), reverse=True):
        if snapshot.page_id not in current or snapshot.page_id in complete_history:
            continue
        if snapshot.metadata_json.get("directory_entries_unsupported") is True:
            continue
        entries = snapshot.directory_entries
        if entries is None and snapshot.status_code == 200 and snapshot.raw_html:
            _, extracted = extract_page_links(
                snapshot.raw_html,
                snapshot.final_url or parent_url(snapshot),
                include_directory_entries=True,
                content_type=_recorded_page_media_type(storage, snapshot),
            )
            if extracted is None:
                continue
            entries = _resolve_legacy_directory_entries(snapshot, extracted)
            if entries is None:
                # An observed parent with unrecoverable evidence starts a new baseline.
                complete_history.add(snapshot.page_id)
                continue
        if entries is not None:
            history_by_page[snapshot.page_id].append((snapshot, entries))
            if not any(entry.identity_heading_choices for entry in entries):
                complete_history.add(snapshot.page_id)

    def group_locations(
        entries: list[DirectoryEntry],
        prior: dict[DirectoryEntryKey, Counter[tuple[str, ...]]],
    ) -> dict[DirectoryEntryKey, Counter[tuple[str, ...]]]:
        def entry_key(entry: DirectoryEntry) -> DirectoryEntryKey:
            return (
                entry.target_url,
                entry.anchor_text,
                tuple(entry.identity_heading_path or []),
                entry.context_text,
                tuple(tuple(sorted(set(options))) for options in entry.identity_heading_choices),
            )

        keyed = [(entry, entry_key(entry)) for entry in entries]
        fixed = Counter()
        for entry, key in keyed:
            if not key[4]:
                fixed[key] += entry.occurrences

        reusable = defaultdict(list)
        spare_occurrences = {}
        if any(key[4] for _, key in keyed):
            for key, locations in prior.items():
                if key[4]:
                    continue
                if key in fixed:
                    spare = locations.total() - fixed[key]
                    if spare <= 0:
                        continue
                    spare_occurrences[key] = spare
                reusable[key[0], key[1], key[3]].append(key)

        matched = []
        reuse_demand = Counter()
        for entry, key in keyed:
            choices = key[4]
            candidates = [
                previous
                for previous in reusable.get((key[0], key[1], key[3]), ())
                if choices and len(previous[2]) == len(choices)
                and all(label in options for label, options in zip(previous[2], choices))
            ]
            previous = candidates[0] if len(candidates) == 1 else None
            if previous is not None:
                reuse_demand[previous] += entry.occurrences
            matched.append((entry, key, previous))

        groups = defaultdict(Counter)
        for entry, key, previous in matched:
            # Use spare occurrences together or leave them unresolved. Assigning
            # some by iteration order would make markup reordering change IDs.
            if previous is not None and (
                previous not in spare_occurrences or reuse_demand[previous] <= spare_occurrences[previous]
            ):
                key = previous
            groups[key][tuple(entry.heading_path)] += entry.occurrences
        return groups

    result = []
    for page_id, snapshot in current.items():
        parent = parent_url(snapshot)
        prior = None
        old: dict[DirectoryEntryKey, Counter[tuple[str, ...]]] = {}
        for prior, prior_entries in reversed(history_by_page[page_id]):
            old = group_locations(prior_entries, old)
        now = group_locations(snapshot.directory_entries, old)
        # Match shared rows before an unmatched context-free row can obscure a change.
        old_only_by_label = defaultdict(list)
        for key in old.keys() - now.keys():
            old_only_by_label[key[:2]].append(key)
        ambiguous = set()
        for key in now.keys() - old.keys():
            for prior_key in old_only_by_label.get(key[:2], ()):
                if _missing_directory_context(prior_key, key):
                    ambiguous.update((prior_key, key))
        for key in sorted(old.keys() | now.keys()):
            target, label, headings, context, choices = key
            state = "existing"
            locations = now.get(key)
            if locations is None:
                if key in ambiguous:
                    continue
                state = "missing"
                locations = old[key]
            elif prior is not None and key not in old and key not in ambiguous:
                state = "new"
            identity_parts = [snapshot.scope_id, parent, key[:4] if context else key[:3]]
            if choices:
                identity_parts.append(choices)
            identity = json.dumps(identity_parts, ensure_ascii=False)
            observed_locations = [
                {"heading_path": list(path), "occurrences": count}
                for path, count in sorted(locations.items())
            ]
            item = {
                "entry_id": "entry-" + hashlib.sha256(identity.encode()).hexdigest(),
                "parent_url": parent,
                "target_url": target,
                "anchor_text": label,
                "heading_path": observed_locations[0]["heading_path"],
                "identity_heading_path": list(headings),
                "locations": observed_locations,
                "item_state": state,
                "run_id": snapshot.run_id,
                "snapshot_id": snapshot.id,
                "prior_run_id": prior.run_id if prior else None,
                "prior_snapshot_id": prior.id if prior else None,
            }
            if context:
                item["context_text"] = context
            result.append(item)
    return sorted(
        result, key=lambda item: (item["parent_url"], item["target_url"], item["entry_id"])
    )


@dataclass(slots=True)
class ScopeDocumentManifest:
    generated_at: str
    display_name: str
    site_key: str
    catalog: str
    scope_id: int
    run_id: int
    run_status: str
    run_finished_at: str
    document_count: int = 0
    acquisition_evidence: dict | None = None
    documents: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        payload = asdict(self)
        if payload.get("acquisition_evidence") is None:
            payload.pop("acquisition_evidence", None)
        return payload


def build_scope_document_manifest(
    scope_path: str | Path,
    *,
    storage: Storage,
    run_id: int | None = None,
    acquisition_profile_path: str | Path | None = None,
    capture_attempt_path: str | Path | None = None,
    precomputed_acquisition_evidence: dict | None = None,
    http_budget: HttpBudgetOperation | None = None,
    expected_scope_id: int | None = None,
) -> ScopeDocumentManifest:
    plan = load_monitor_scope_plan(scope_path)
    if http_budget is not None:
        http_budget.bind(scope_key=scope_identity_fingerprint(plan))
        site, scope = find_exact_scope_for_plan(storage, plan, expected_scope_id=expected_scope_id)
    else:
        site, scope = find_scope_for_plan(storage, plan, expected_scope_id=expected_scope_id)
    resolved_run_id = run_id if run_id is not None else scope.baseline_run_id
    if resolved_run_id is None:
        raise ValueError(f"Scope `{scope.id}` does not have a baseline run yet.")

    run = storage.get_crawl_run(resolved_run_id)
    if run is None:
        raise ValueError(f"Could not find crawl run `{resolved_run_id}`.")

    if run.scope_id != scope.id:
        raise ValueError("Requested run does not belong to this scope")

    receipt = historical_baseline_for_plan(storage, plan, scope)
    if http_budget is not None:
        http_budget.bind(scope_id=scope.id, run_id=resolved_run_id)
    documents = storage.list_scope_documents(
        scope.id, run_id=resolved_run_id, include_legacy_fallback=False
    )
    documents_by_id = {document.id: document for document in documents}
    document_rows = []
    observations = storage.list_file_observations(scope.id, run_id=resolved_run_id)
    if receipt and receipt["run_id"] <= resolved_run_id:
        comparable_pages = {
            snapshot.page_id for snapshot in storage.list_page_snapshots_for_run(scope.id, resolved_run_id)
            if is_comparable_archive_snapshot(snapshot)
        }
        observations = [observation for observation in observations if observation.page_id in comparable_pages]
    for observation in observations:
        document = file_observation_document(storage, observation, documents_by_id.get(observation.document_id))
        if document is not None:
            document_rows.append(_document_row(document))
    notes = [
        "preferred_display_path uses tracked_local_path when present and falls back to local_path otherwise.",
        "tracked_local_path is the source-oriented browsing path; local_path remains the canonical SHA256 blob path.",
    ]
    acquisition_evidence = persisted_acquisition_evidence(
        storage, scope_id=scope.id or 0, run_id=resolved_run_id
    ) or precomputed_acquisition_evidence
    if acquisition_evidence is None and (acquisition_profile_path is not None or capture_attempt_path is not None):
        acquisition_evidence = load_acquisition_evidence(
            profile_path=acquisition_profile_path,
            capture_attempt_path=capture_attempt_path,
        )
        acquisition_evidence["source"] = "read_only_compatibility_input"

    return ScopeDocumentManifest(
        generated_at=datetime.now(timezone.utc).isoformat(),
        display_name=plan.display_name or site.name,
        site_key=plan.site_key,
        catalog=plan.catalog,
        scope_id=scope.id or 0,
        run_id=resolved_run_id,
        run_status=run.status,
        run_finished_at=run.finished_at.isoformat() if run.finished_at else "",
        document_count=len(document_rows),
        acquisition_evidence=acquisition_evidence,
        documents=document_rows,
        notes=notes,
    )


def _document_row(document: Document) -> dict:
    return {
        "document_id": document.id or 0,
        "title": document.title,
        "sha256": document.sha256,
        "downloaded_at": document.downloaded_at.isoformat() if document.downloaded_at else "",
        "local_path": document.local_path,
        "tracked_local_path": document.tracked_local_path,
        "preferred_display_path": document.preferred_display_path,
        "page_url": document.page_url,
        "download_url": document.download_url,
        "doc_type": document.doc_type,
        "content_type": document.content_type,
    }


def render_yaml_text(manifest: ScopeDocumentManifest) -> str:
    return render_yaml(manifest.to_dict())


def render_markdown(manifest: ScopeDocumentManifest) -> str:
    lines = [
        "# Scope Document Manifest",
        "",
        "## Final Conclusion",
        "",
        f"- Conclusion time: `{manifest.generated_at}`",
        f"- Site: `{manifest.display_name}` (`{manifest.site_key}`)",
        f"- Catalog: `{manifest.catalog}`",
        f"- Scope run: scope_id=`{manifest.scope_id}`, run_id=`{manifest.run_id}`, status=`{manifest.run_status}`, finished_at=`{manifest.run_finished_at}`",
        f"- Downloaded document observations: `{manifest.document_count}`",
        "",
        "## Manifest Columns",
        "",
        "- `sha256`: canonical content hash used for dedupe.",
        "- `local_path`: canonical SHA256 blob path.",
        "- `tracked_local_path`: source-oriented browsing path under `_tracked` when available.",
        "- `preferred_display_path`: tracked path first, then canonical blob path.",
        "- `page_url`: source page where the file was discovered.",
        "- `downloaded_at`: when this downloaded document record was stored.",
        "",
        "## Documents",
        "",
        "| SHA256 | Downloaded at | Preferred path | Source page | Download URL |",
        "|---|---|---|---|---|",
    ]
    for row in manifest.documents:
        lines.append(
            f"| {row['sha256'] or '-'} | {row['downloaded_at'] or '-'} | {row['preferred_display_path'] or '-'} | {row['page_url'] or '-'} | {row['download_url'] or '-'} |"
        )

    if manifest.acquisition_evidence:
        latest_attempt = manifest.acquisition_evidence.get("latest_attempt") or {}
        profile = manifest.acquisition_evidence.get("profile") or {}
        lines.extend([
            "",
            "## Acquisition Evidence",
            "",
            f"- Profile: `{profile.get('site_key', '-') or '-'}`",
            f"- Attempts: `{len(manifest.acquisition_evidence.get('attempts') or [])}`",
            f"- Latest adapter: `{latest_attempt.get('adapter', '-') or '-'}`",
            f"- Latest status: `{latest_attempt.get('status', '-') or '-'}`",
            f"- Recommended next adapter: `{manifest.acquisition_evidence.get('recommended_next_adapter') or '-'}`",
            f"- Next action: `{manifest.acquisition_evidence.get('next_action') or '-'}`",
        ])

    if manifest.notes:
        lines.extend(["", "## Notes", ""])
        for note in manifest.notes:
            lines.append(f"- {note}")
    lines.append("")
    return "\n".join(lines)


def build_web_listening_manifest_v1(
    scope_path: str | Path,
    *,
    storage: Storage,
    run_id: int | None = None,
    yaml_path: str | Path | None = None,
    report_path: str | Path | None = None,
    manifest_json_path: str | Path | None = None,
    generated_at: datetime | None = None,
    command: str | None = None,
    acquisition_profile_path: str | Path | None = None,
    capture_attempt_path: str | Path | None = None,
    precomputed_acquisition_evidence: dict | None = None,
    rendered_yaml: bytes | None = None,
    rendered_report: bytes | None = None,
    expected_scope_id: int | None = None,
) -> dict:
    """Build the reviewed web-listening-manifest.v1 JSON payload.

    The existing ScopeDocumentManifest YAML/Markdown exports remain compatibility
    artifacts. Supplied rendered bytes describe pending writes; direct callers
    can still supply paths to compatibility files already on disk.
    """
    plan = load_monitor_scope_plan(scope_path)
    site, scope = find_scope_for_plan(storage, plan, expected_scope_id=expected_scope_id)
    resolved_run_id = run_id if run_id is not None else scope.baseline_run_id
    if resolved_run_id is None:
        raise ValueError(f"Scope `{scope.id}` does not have a baseline run yet.")
    run = storage.get_crawl_run(resolved_run_id)
    if run is None:
        raise ValueError(f"Could not find crawl run `{resolved_run_id}`.")

    if run.scope_id != scope.id:
        raise ValueError("Requested run does not belong to this scope")

    historical_baseline_for_plan(storage, plan, scope)
    documents = storage.list_scope_documents(
        scope.id or 0, run_id=resolved_run_id, include_legacy_fallback=False
    )
    documents_by_id = {document.id: document for document in documents if document.id is not None}
    file_observations = storage.list_file_observations(scope.id or 0, run_id=resolved_run_id)
    generated = generated_at or datetime.now(timezone.utc)
    generated_text = _utc_iso(generated) or ""
    run_id_text = f"run-{resolved_run_id}"
    source_id = plan.site_key or f"scope-{scope.id or 0}"
    artifact_base = _artifact_base(
        manifest_json_path,
        yaml_path,
        report_path,
        scope_path,
    )
    artifact_root = _relative_artifact_root(manifest_json_path, artifact_base)
    portable_scope_path = _portable_path(scope_path, artifact_base=artifact_base)
    portable_acquisition_profile_path = _portable_path(acquisition_profile_path, artifact_base=artifact_base)
    portable_capture_attempt_path = _portable_path(capture_attempt_path, artifact_base=artifact_base)
    portable_yaml_path = _portable_path(yaml_path, artifact_base=artifact_base)
    portable_report_path = _portable_path(report_path, artifact_base=artifact_base)
    portable_json_path = _portable_path(manifest_json_path, artifact_base=artifact_base)
    output_paths = [path for path in [portable_json_path, portable_yaml_path, portable_report_path] if path]
    input_paths = [path for path in [portable_scope_path, portable_acquisition_profile_path, portable_capture_attempt_path] if path]
    idempotency_key = f"{source_id}|{plan.scope_fingerprint}|{resolved_run_id}"
    extraction_method = scope.fetch_mode or plan.fetch_mode or None

    snapshots = storage.list_page_snapshots_for_run(scope.id or 0, resolved_run_id)
    prior_snapshots = [
        s
        for s in storage.list_scope_page_snapshots(scope.id or 0)
        if s.run_id < resolved_run_id
    ]
    archived_snapshots = [s for s in prior_snapshots if s.metadata_json.get("historical_baseline")]
    archived_pages = {s.page_id for s in archived_snapshots}
    archive_inventory = _archive_inventory_observation(archived_snapshots, source_id)
    archive_backed = bool(archived_pages) or run.run_type == "historical_baseline"
    comparison_history = prior_snapshots
    if archive_backed:
        snapshots = [s for s in snapshots if is_comparable_archive_snapshot(s)]
        comparison_history = [s for s in prior_snapshots if is_comparable_archive_snapshot(s)]
    coverage_note = archive_pagination_note(storage, scope, snapshots) if archive_backed else ""
    current_pages = {snapshot.page_id: snapshot for snapshot in snapshots}
    previous_pages = {
        snapshot.page_id: snapshot
        for snapshot in sorted(comparison_history, key=lambda snapshot: (snapshot.run_id, snapshot.id or 0))
    }
    absence_basis = (
        archive_absence_basis(storage, scope.model_copy(update={"max_depth": plan.max_depth if plan.max_depth is not None else scope.max_depth}), snapshots, comparison_history, archived_pages)
        if archived_pages else previous_pages
    )
    coverage_allows_absence = absence_basis is not None
    comparison_scope = scope.model_copy(update={"max_depth": plan.max_depth if plan.max_depth is not None else scope.max_depth})
    if archive_backed and archived_pages:
        complete_history = complete_archive_history(storage, comparison_scope, comparison_history, archived_pages, archive_comparison_run_ids(snapshots))
        previous_pages = align_archive_pages(storage, comparison_scope, current_pages, complete_history[-1]) if complete_history else {}
    pages = {p.id: p for p in storage.list_tracked_pages(scope.id or 0)}
    page_items = _page_link_items(
        scope_id=scope.id or 0,
        storage=storage,
        scope=scope,
        run=run,
        snapshots=snapshots,
        history=comparison_history,
        previous=previous_pages,
        absence_basis=absence_basis or {},
        archive_backed=archive_backed,
        archive_inventory=archive_inventory,
        pages=pages,
        source_id=source_id,
        input_paths=input_paths,
        extraction_method=extraction_method,
    )
    prior_observations = [
        o
        for o in storage.list_file_observations(scope.id or 0)
        if o.run_id < resolved_run_id
    ]
    snapshots_by_run_and_page = {
        (snapshot.run_id, snapshot.page_id): snapshot
        for snapshot in (*comparison_history, *snapshots)
    }
    if archive_backed:
        file_observations = [o for o in file_observations if o.page_id in current_pages]
        prior_observations = [
            o for o in prior_observations if (o.run_id, o.page_id) in snapshots_by_run_and_page
        ]

    def file_url_for_run(observation: FileObservation) -> str:
        return directory_file_url(
            storage, observation, snapshots_by_run_and_page.get((observation.run_id, observation.page_id)),
        )

    previous_files = {}
    for observation in sorted(prior_observations, key=lambda o: (o.run_id, o.id or 0)):
        url = file_url_for_run(observation)
        previous_files[url] = (observation, url)
    has_history = bool(prior_observations or comparison_history)
    prior_discovered_urls = {
        _link_identity(url, archive_backed) for snapshot in comparison_history for url in snapshot.links
    }
    archive_file_comparison = scope_run_archive_file_changes(
        storage, scope.model_copy(update={"max_depth": plan.max_depth if plan.max_depth is not None else scope.max_depth}), run
    ) if archive_backed and archived_pages else None
    ordinary_digest_changes = scope_run_file_digest_changes(storage, scope, run) if not archive_backed else set()
    discovered_items: list[dict] = []
    downloaded_assets: list[dict] = []
    seen_items: set[str] = set()
    seen_assets: set[str] = set()
    observed_file_urls = set()
    for observation in file_observations:
        observed_url = file_url_for_run(observation)
        observed_file_urls.add(observed_url)
        tracked_page = storage.get_tracked_page(observation.page_id)
        document_id = observation.document_id
        document = documents_by_id.get(document_id) if document_id is not None else None
        document = file_observation_document(storage, observation, document)
        page_url = tracked_page.canonical_url if tracked_page else None
        discovered_item = _file_observation_item(
            observation,
            page_url=page_url,
            document=document,
            run=run,
            source_id=source_id,
            run_id_text=run_id_text,
            input_paths=input_paths,
            extraction_method=extraction_method,
            generated_text=generated_text,
            directory_url=observed_url,
        )
        prior = previous_files.get(observed_url)
        previous = prior[0] if prior is not None else None
        previous_document = (
            storage.get_document(previous.document_id)
            if previous and previous.document_id
            else None
        )
        if previous is not None:
            previous_document = file_observation_document(storage, previous, previous_document)
        state = "new" if has_history and previous is None and observed_url not in prior_discovered_urls else "existing"
        if archive_file_comparison is not None:
            if observed_url in archive_file_comparison.changed:
                state = "changed"
        elif canonicalize_tracked_url(observed_url) in ordinary_digest_changes:
            state = "changed"
        elif (
            previous_document
            and document
            and previous_document.sha256
            and document.sha256
        ):
            if compute_diff(previous_document.sha256, document.sha256)[0]:
                state = "changed"
        discovered_item.update(
            status=state,
            item_state=state,
            discovered_from=page_url,
            parent_item_id=discovered_item["provenance"]["parent_item_id"],
        )
        discovered_item["metadata"]["source_run_id"] = resolved_run_id
        observed_page = current_pages.get(observation.page_id)
        if observed_page is not None:
            _add_historical_snapshot_comparison(
                discovered_item["metadata"], observed_page, previous_pages.get(observation.page_id), source_id,
                archive_inventory if state == "new" else None,
            )
        item_id = discovered_item["item_id"]
        if item_id not in seen_items:
            discovered_items.append(discovered_item)
            seen_items.add(item_id)
        if document is None:
            continue
        asset_key = document.sha256 or str(document.id or observation.id or item_id)
        if asset_key in seen_assets:
            continue
        preferred_path = document.preferred_display_path or document.local_path
        asset_id = f"sha256-{document.sha256[:16]}" if document.sha256 else f"document-{document.id or 0}"
        downloaded_assets.append(
            {
                "asset_id": asset_id,
                "source_item_id": item_id,
                "url": document.download_url or observation.download_url or document.url,
                "local_path": _portable_path(preferred_path, artifact_base=artifact_base) or "",
                "canonical_blob_path": _portable_path(document.local_path, artifact_base=artifact_base),
                "tracked_path": _portable_path(document.tracked_local_path or observation.tracked_local_path, artifact_base=artifact_base),
                "filename": Path(preferred_path or document.download_url or document.url or f"document-{document.id or 0}").name,
                "media_type": document.content_type or None,
                "bytes": _file_size(preferred_path) or _file_size(document.local_path),
                "checksum": _checksum(document.sha256),
                "status": "downloaded",
                "provenance": {
                    "source_id": source_id,
                    "run_id": run_id_text,
                    "input_artifacts": input_paths,
                    "parent_item_id": item_id,
                    "observed_at": _utc_iso(document.downloaded_at) or _utc_iso(run.finished_at),
                    "extraction_method": extraction_method,
                },
            }
        )
        seen_assets.add(asset_key)

    # A missing file is established only by another observation of its parent
    # page. Mutable tracked-file activity flags cannot describe a historical run.
    current_file_urls = observed_file_urls | {
        _link_identity(item["url"], archive_backed) for item in page_items if item["status"] != "missing"
    }
    missing_file_urls = (
        {url for _, url in previous_files.values()} - current_file_urls
        if coverage_allows_absence and not archive_backed else set()
    )
    for previous, url in previous_files.values():
        if url not in missing_file_urls or previous.page_id not in current_pages:
            continue
        page = storage.get_tracked_page(previous.page_id)
        item = _file_observation_item(
            previous,
            page_url=page.canonical_url if page else None,
            document=None,
            run=run,
            source_id=source_id,
            run_id_text=run_id_text,
            input_paths=input_paths,
            extraction_method=extraction_method,
            generated_text=generated_text,
            directory_url=url,
        )
        snapshot = current_pages[previous.page_id]
        item.update(
            status="missing",
            item_state="missing",
            observed_at=_utc_iso(snapshot.captured_at),
        )
        item["metadata"].update(
            source_run_id=resolved_run_id,
            prior_source_run_id=previous.run_id,
            snapshot_id=snapshot.id,
        )
        if item["item_id"] not in seen_items:
            discovered_items.append(item)
            seen_items.add(item["item_id"])

    for item in page_items:
        if (item["item_state"] == "existing"
                and (canonicalize_tracked_url(item["url"]) in ordinary_digest_changes
                     or (archive_file_comparison is not None and canonicalize_tracked_url(item["url"]) in archive_file_comparison.changed))):
            item.update(status="changed", item_state="changed")
        if archive_backed and item["item_state"] == "missing":
            previous = previous_files.get(_link_identity(item["url"], archive_backed=True))
            if previous is not None:
                observation, _ = previous
                item["metadata"].update(
                    file_observation_id=observation.id or 0,
                    prior_source_run_id=observation.run_id,
                )
                if observation.download_url and observation.download_url != item["url"]:
                    item["metadata"]["download_url"] = observation.download_url
        if item["item_id"] not in seen_items:
            discovered_items.append(item)
            seen_items.add(item["item_id"])
    discovered_items.sort(key=lambda item: (item["url"], item["item_id"]))

    artifact_provenance = {
        "source_id": source_id,
        "run_id": run_id_text,
        "input_artifacts": input_paths,
        "parent_item_id": None,
        "observed_at": _utc_iso(run.finished_at),
        "extraction_method": "export_manifest",
    }
    compatibility_exports = []
    if portable_yaml_path:
        compatibility_exports.append(
            {
                "artifact_id": "document-manifest-yaml",
                "kind": "document_manifest_yaml",
                "path": portable_yaml_path,
                "media_type": "application/x-yaml",
                "sha256": _artifact_sha256(yaml_path, rendered_yaml),
                "created_at": generated_text,
                "provenance": artifact_provenance,
            }
        )
    if portable_report_path:
        compatibility_exports.append(
            {
                "artifact_id": "document-manifest-markdown",
                "kind": "document_manifest_markdown",
                "path": portable_report_path,
                "media_type": "text/markdown",
                "sha256": _artifact_sha256(report_path, rendered_report),
                "created_at": generated_text,
                "provenance": artifact_provenance,
            }
        )

    acquisition_evidence = persisted_acquisition_evidence(
        storage, scope_id=scope.id or 0, run_id=resolved_run_id
    ) or precomputed_acquisition_evidence
    if acquisition_evidence is None and (acquisition_profile_path is not None or capture_attempt_path is not None):
        acquisition_evidence = load_acquisition_evidence(
            profile_path=acquisition_profile_path,
            capture_attempt_path=capture_attempt_path,
        )
        acquisition_evidence["source"] = "read_only_compatibility_input"
    acquisition_evidence = _portable_acquisition_evidence(acquisition_evidence, artifact_base=artifact_base)
    deprecated_manifest = build_scope_document_manifest(
        scope_path,
        storage=storage,
        run_id=resolved_run_id,
        acquisition_profile_path=acquisition_profile_path,
        capture_attempt_path=capture_attempt_path,
        precomputed_acquisition_evidence=acquisition_evidence,
        expected_scope_id=expected_scope_id,
    ).to_dict()

    archive_page_changes = scope_run_archive_page_changes(storage, comparison_scope, run) if archive_backed and archived_pages else None
    ordinary_changed_files = run.files_changed
    if not archive_backed:
        file_terminals = {
            url: canonicalize_tracked_url(observation.download_url or observation.discovered_url)
            for observation, url in previous_files.values()
        }
        file_terminals.update({
            file_url_for_run(observation): canonicalize_tracked_url(observation.download_url or observation.discovered_url)
            for observation in file_observations
        })
        ordinary_changed_files = len({
            file_terminals[item["url"]] for item in discovered_items
            if item["item_type"] == "file_link" and item["item_state"] in {"new", "changed", "missing"}
            and item["url"] in file_terminals
        })
    changed_items = (archive_page_changes + len(archive_file_comparison.new) + len(archive_file_comparison.changed) + len(archive_file_comparison.missing)
                     if archive_page_changes is not None and archive_file_comparison is not None else run.pages_changed + ordinary_changed_files)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "manifest_id": f"manifest-{source_id}-{resolved_run_id}",
        "generated_at": generated_text,
        "producer": {
            "name": "web-listening",
            "version": _producer_version(),
            "command": command or f"web-listening export-manifest --scope-path {portable_scope_path}",
            "contract_version": SCHEMA_VERSION,
        },
        "artifact_root": artifact_root,
        "run": {
            "run_id": run_id_text,
            "run_type": "export_manifest",
            "started_at": _utc_iso(run.started_at),
            "completed_at": _utc_iso(run.finished_at),
            "input_paths": input_paths,
            "output_paths": output_paths,
            "idempotency_key": idempotency_key,
            "parent_run_id": str(resolved_run_id),
            "scope_path": portable_scope_path,
            "selection_path": _portable_path(plan.based_on.get("selection_path") if plan.based_on else None, artifact_base=artifact_base),
            "parameters": {
                "scope_fingerprint": plan.scope_fingerprint,
                "fetch_mode": scope.fetch_mode or plan.fetch_mode,
                "max_depth": scope.max_depth,
                "max_pages": scope.max_pages,
                "max_files": scope.max_files,
            },
        },
        "job": None,
        "source": {
            "source_id": source_id,
            "site_url": plan.homepage_url or plan.seed_url or site.url,
            "site_name": plan.display_name or site.name,
            "scope_profile": plan.tree_budget_profile or plan.file_scope_mode or None,
            "tree_seed_url": scope.seed_url or plan.seed_url or None,
            "tree_page_prefixes": scope.allowed_page_prefixes or plan.allowed_page_prefixes,
            "tree_file_prefixes": scope.allowed_file_prefixes or plan.allowed_file_prefixes,
            "catalog_key": plan.catalog or None,
        },
        "status": {
            "state": _run_manifest_state(run.status),
            "stage": "export_manifest",
            "counts": {
                "discovered_items": len(discovered_items),
                "downloaded_assets": len(downloaded_assets),
                "changed_items": changed_items,
                "warnings": int(bool(coverage_note)),
                "errors": 1 if run.error_message else 0,
            },
            "message": f"Manifest exported for downstream document conversion. {coverage_note}".rstrip(),
        },
        "artifacts": {
            "reports": [entry for entry in compatibility_exports if entry["kind"] == "document_manifest_markdown"],
            "structured_exports": [
                {
                    "artifact_id": "web-listening-manifest-json",
                    "kind": "web_listening_manifest_json",
                    "path": portable_json_path,
                    "media_type": "application/json",
                    "sha256": None,
                    "created_at": generated_text,
                    "provenance": artifact_provenance,
                }
            ]
            if portable_json_path
            else [],
            "compatibility_exports": compatibility_exports,
        },
        "discovered_items": discovered_items,
        "downloaded_assets": downloaded_assets,
        "provenance": {
            "source_id": source_id,
            "run_id": run_id_text,
            "input_artifacts": input_paths,
            "parent_item_id": None,
            "observed_at": _utc_iso(run.finished_at),
            "extraction_method": "export_manifest",
        },
        "errors": [
            {
                "error_id": f"run-{resolved_run_id}-error",
                "severity": "error",
                "stage": run.run_type,
                "message": run.error_message,
                "item_id": None,
                "url": None,
                "retryable": True,
            }
        ]
        if run.error_message
        else [],
        "deprecated": {
            "scope_document_manifest": deprecated_manifest,
        },
        "metadata": {},
        "extensions": {},
    }
    if acquisition_evidence is not None:
        payload["extensions"]["acquisition"] = acquisition_evidence
    if run.run_type == "historical_baseline":
        receipt = storage.get_historical_baseline(scope.id)
        if receipt and receipt["run_id"] == resolved_run_id:
            payload["extensions"]["historical_baseline"] = receipt
    directory_entries = _directory_entry_items(storage, current_pages, comparison_history, pages)
    if directory_entries:
        payload["extensions"]["directory_entries"] = directory_entries
    return payload


def render_web_listening_manifest_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
