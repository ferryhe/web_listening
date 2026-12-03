from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable
import base64
import binascii
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import tempfile
from typing import Optional
from urllib.parse import parse_qsl, unquote_plus, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from web_listening.blocks.crawler import Crawler, resolve_request_headers
from web_listening.blocks.acquisition_terminal import is_explicit_html_error_page
from web_listening.blocks.acquisition_gateway import (
    AcquisitionGateway,
    AcquisitionOutcome,
    LegacyCrawlerGateway,
    legacy_document_runtime_attempt,
    redact_persisted_value,
)
from web_listening.blocks.diff import (
    HTML_MEDIA_TYPES,
    compute_hash,
    extract_page_links,
    find_document_links,
    html_document_base,
    select_compare_artifact,
)
from web_listening.blocks.document import DocumentProcessor, publish_execution_file
from web_listening.blocks.governed_read import ROLLBACK_REQUIRED_READ_ERRORS
from web_listening.blocks.polite import PolitePacer
from web_listening.blocks.normalizer import _looks_like_xml_document, normalize_html
from web_listening.blocks.storage import ExecutionArtifactOwnershipError, Storage
from web_listening.contracts import CaptureResult
from web_listening.models import (
    AcquisitionAttempt,
    CrawlRun,
    CrawlScope,
    Document,
    FileObservation,
    PageEdge,
    PageSnapshot,
    Site,
    TrackedFile,
    TrackedPage,
)


_ROLLBACK_REQUIRED_EXECUTION_ERRORS = ROLLBACK_REQUIRED_READ_ERRORS + (
    ExecutionArtifactOwnershipError,
)

_TRACKING_QUERY_PREFIXES = ("utm_",)
_TRACKING_QUERY_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid"}


def _directory_source_media_type(outcome: AcquisitionOutcome) -> str:
    content = getattr(getattr(outcome, "result", None), "content", None)
    return (getattr(content, "media_type", "") or "").partition(";")[0].strip().lower()


def sanitize_request_url(url: str) -> str:
    parts = urlsplit((url or "").strip())
    if not parts.scheme or not parts.netloc:
        return ""
    query_pairs = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered in _TRACKING_QUERY_KEYS:
            continue
        if any(lowered.startswith(prefix) for prefix in _TRACKING_QUERY_PREFIXES):
            continue
        query_pairs.append((key, value))
    normalized_query = urlencode(sorted(query_pairs))
    normalized_path = parts.path or "/"
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            normalized_path,
            normalized_query,
            "",
        )
    )


def _tracking_neutral_compare_text(snapshot: PageSnapshot) -> str:
    _, content = select_compare_artifact(
        fit_markdown=snapshot.fit_markdown, markdown=snapshot.markdown, content_text=snapshot.content_text,
    )
    links = set(snapshot.links)
    if snapshot.raw_html and snapshot.final_url:
        links.update(extract_page_links(snapshot.raw_html, snapshot.final_url)[0])
        raw_page = normalize_html(snapshot.raw_html, snapshot.final_url)
        _, raw_content = select_compare_artifact(
            fit_markdown=raw_page.fit_markdown, markdown=raw_page.markdown, content_text=raw_page.content_text,
        )
        parsed = BeautifulSoup(snapshot.raw_html, "xml" if _looks_like_xml_document(snapshot.raw_html) else "lxml")
        if redact_persisted_value(raw_content) != content:
            known = {redact_persisted_value(link) for link in snapshot.links}
            for anchor in parsed.find_all("a", href=True):
                target = urljoin(snapshot.final_url, anchor["href"])
                repaired = re.sub(r"(?i)&(?:amp)?%3b", "&", target)
                if repaired != target and redact_persisted_value(repaired) in known:
                    anchor["href"] = repaired
                else:
                    repaired = target
                parts = urlsplit(repaired)
                if parts.fragment.endswith("=") and parts.fragment.count("=") == 1 and "&" not in parts.fragment:
                    without_empty_value = urlunsplit(parts._replace(fragment=parts.fragment[:-1]))
                    marker = redact_persisted_value(without_empty_value + ")")
                    if marker.endswith("=") and "](" + marker[:-1] in content:
                        anchor["href"] = without_empty_value
            repaired_page = normalize_html(str(parsed), snapshot.final_url)
            _, raw_content = select_compare_artifact(
                fit_markdown=repaired_page.fit_markdown, markdown=repaired_page.markdown,
                content_text=repaired_page.content_text,
            )
        if redact_persisted_value(raw_content) == content:
            parsed_page = normalize_html(str(parsed), snapshot.final_url)
            _, parsed_content = select_compare_artifact(
                fit_markdown=parsed_page.fit_markdown, markdown=parsed_page.markdown,
                content_text=parsed_page.content_text,
            )
            if parsed_content == raw_content:
                comparison_base = html_document_base(parsed, snapshot.final_url)
                for anchor in parsed.find_all("a", href=True):
                    try:
                        target = urljoin(comparison_base, anchor["href"])
                        parts = urlsplit(target)
                        normalized = sanitize_request_url(target)
                    except ValueError:
                        continue
                    if normalized:
                        anchor["href"] = urlunsplit(urlsplit(normalized)._replace(fragment=parts.fragment))
                canonical_page = normalize_html(str(parsed), comparison_base)
                return select_compare_artifact(
                    fit_markdown=canonical_page.fit_markdown, markdown=canonical_page.markdown,
                    content_text=canonical_page.content_text,
                )[1]
            content = raw_content
    destinations = sorted({redact_persisted_value(link) for link in links}, key=len, reverse=True)
    pattern = re.compile(r"\]\((https?://[^\s]+)")

    def normalize(match):
        rendered = match.group(1)
        for destination in destinations:
            if not rendered.startswith(destination):
                continue
            remainder = rendered[len(destination):]
            if remainder.lower().startswith("%29"):
                tail = unquote_plus(remainder[3:])
            elif remainder.startswith(")"):
                tail = remainder[1:]
            else:
                continue
            try:
                parts = urlsplit(destination)
            except ValueError:
                return match.group(0)
            fields = parts.query.split("&") if parts.query else []
            kept = [field for field in fields if not (
                unquote_plus(field.partition("=")[0]).lower() in _TRACKING_QUERY_KEYS
                or unquote_plus(field.partition("=")[0]).lower().startswith(_TRACKING_QUERY_PREFIXES)
            )]
            normalized = urlunsplit(parts._replace(query="&".join(kept)))
            return "](" + normalized + ")" + pattern.sub(normalize, tail)
        return match.group(0)

    return pattern.sub(normalize, content)


def canonicalize_tracked_url(url: str) -> str:
    parts = urlsplit(sanitize_request_url(url))
    if not parts.scheme or not parts.netloc:
        return ""
    normalized_path = parts.path or "/"
    if normalized_path != "/" and normalized_path.endswith("/"):
        normalized_path = normalized_path.rstrip("/")
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            normalized_path,
            parts.query,
            "",
        )
    )


ARCHIVE_DIRECTORY_SOURCE_VERSION = "markup-identity-and-base.v4"


def canonical_archive_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or any(character.isspace() for character in value)
        ):
            return ""
        parts.port
        return canonicalize_tracked_url(value)
    except ValueError:
        return ""


def inspect_archive_directory_source(
    html: str, url: str, *, require_document: bool = False,
) -> tuple[str | None, set[str]]:
    """Validate the actual captured markup and its declared pagination identity."""
    is_xml = html.lstrip("\ufeff \t\r\n").startswith("<?xml")
    parsed = BeautifulSoup(html, "xml" if is_xml else "html.parser")
    root = parsed.find(True)
    if root is None or (is_xml and root.name != "html") or (
        require_document and (parsed.find("html") is None or parsed.find("body") is None)
    ):
        return "page.not_html", set()
    if is_explicit_html_error_page(parsed):
        return "page.error_document", set()
    canonical_url = canonical_archive_url(url)
    if not canonical_url:
        return "page.invalid_link", set()
    document_base = html_document_base(parsed, url)
    try:
        relations = [
            (tag["href"].strip(), {
                token.lower() for group in tag.get_attribute_list("rel") for token in (group or "").split()
            })
            for tag in parsed.find_all(["a", "link"], href=True)
            if tag.has_attr("rel")
        ]
        declared = next((href for href, rel in relations if "canonical" in rel), None)
        if declared is not None:
            declared_url = canonical_archive_url(urljoin(document_base, declared))
            canonical_parts = urlsplit(canonical_url)
            declared_parts = urlsplit(declared_url)
            expected = canonical_parts if declared_parts.query else canonical_parts._replace(query="")
            if not declared_url or declared_parts != expected:
                return "page.canonical_mismatch", set()
        adjacent = {
            urljoin(document_base, href)
            for href, rel in relations
            if href and not href.startswith("#") and rel & {"next", "prev", "previous"}
        }
    except ValueError:
        return "page.invalid_link", set()
    if any(canonical_archive_url(link) == canonical_url for link in adjacent):
        return "page.pagination_self_link", set()
    return None, adjacent


def is_comparable_archive_snapshot(snapshot: PageSnapshot) -> bool:
    metadata = snapshot.metadata_json
    archived = bool(metadata.get("historical_baseline"))
    if (
        snapshot.directory_entries is None or metadata.get("directory_entries_unsupported")
        or (not archived and snapshot.status_code != 200)
        or metadata.get("archive_directory_comparable") is False
    ):
        return False
    if metadata.get("archive_directory_source_version") == ARCHIVE_DIRECTORY_SOURCE_VERSION:
        return metadata.get("archive_directory_comparable") is True
    issue, _ = inspect_archive_directory_source(
        snapshot.raw_html, snapshot.final_url, require_document=archived,
    )
    return issue is None


def archive_pagination_links(snapshot: PageSnapshot) -> set[str]:
    metadata = snapshot.metadata_json
    if metadata.get("archive_directory_source_version") == ARCHIVE_DIRECTORY_SOURCE_VERSION:
        return set(metadata.get("archive_pagination_links", ()))
    _, adjacent = inspect_archive_directory_source(
        snapshot.raw_html, snapshot.final_url, require_document=bool(metadata.get("historical_baseline")),
    )
    return adjacent


def archive_page_targets(scope: CrawlScope, links: list[str], pagination: set[str]) -> set[str]:
    candidates = (set(links) - set(find_document_links(links))) | pagination
    return {
        target for href in candidates
        if (target := canonical_archive_url(href)) and is_page_url_in_scope(scope, target)
    }


def _unvisited_archive_pagination(snapshots: Iterable[PageSnapshot], captured: set[str]) -> set[str]:
    return {
        link
        for snapshot in snapshots
        for link in archive_pagination_links(snapshot)
        if not (target := canonical_archive_url(link)) or target not in captured
    }


def _captured_directory_urls(storage: Storage, scope: CrawlScope, snapshots: Iterable[PageSnapshot]) -> set[str]:
    snapshots = list(snapshots)
    captured = set()
    for snapshot in snapshots:
        final = canonicalize_tracked_url(snapshot.final_url)
        if final:
            captured.add(final)
        attempt = storage.get_acquisition_attempt(snapshot.attempt_id) if snapshot.attempt_id else None
        if (attempt and attempt.accepted and attempt.content_kind == "page"
                and attempt.scope_id == scope.id and attempt.run_id == snapshot.run_id
                and canonicalize_tracked_url(attempt.final_url or "") == final
                and is_page_url_in_scope(scope, attempt.requested_url)
                and is_page_url_in_scope(scope, snapshot.final_url)):
            captured.add(canonicalize_tracked_url(attempt.requested_url))
    finals = {canonicalize_tracked_url(s.final_url) for s in snapshots}
    for run_id in {s.run_id for s in snapshots}:
        for attempt in storage.list_acquisition_attempts(scope.id, run_id):
            if (attempt.accepted and attempt.content_kind == "page"
                    and canonicalize_tracked_url(attempt.final_url or "") in finals
                    and is_page_url_in_scope(scope, attempt.requested_url)
                    and is_page_url_in_scope(scope, attempt.final_url or "")):
                captured.add(canonicalize_tracked_url(attempt.requested_url))
    return captured


def align_archive_pages(storage, scope, current, previous):
    """Match distinct historical pages to current captures using accepted URL evidence."""
    aligned = {page_id: previous[page_id] for page_id in current.keys() & previous.keys()}
    remaining_current = set(current) - set(aligned)
    matched_previous = {s.page_id for s in aligned.values()}
    for old_id, old in previous.items():
        if old_id in matched_previous:
            continue
        old_urls = _captured_directory_urls(storage, scope, [old])
        matches = [page_id for page_id in remaining_current
                   if old_urls & _captured_directory_urls(storage, scope, [current[page_id]])]
        if len(matches) == 1:
            page_id = matches[0]
            aligned[page_id] = old
            remaining_current.remove(page_id)
    return aligned


def archive_pagination_note(storage: Storage, scope: CrawlScope, snapshots: list[PageSnapshot]) -> str:
    captured = _captured_directory_urls(storage, scope, snapshots)
    unvisited = _unvisited_archive_pagination(snapshots, captured)
    if not unvisited:
        return ""
    links = ", ".join(redact_persisted_value(link) for link in sorted(unvisited))
    return (
        f"coverage.pagination_incomplete. Declared pagination was not compared at {links}. "
        "Review the approved scope or restore a comparable capture before inferring withdrawals."
    )


def _unvisited_directory_links(storage: Storage, scope: CrawlScope, pages: dict[int, PageSnapshot]) -> bool:
    captured = _captured_directory_urls(storage, scope, pages.values())
    return bool(_unvisited_archive_pagination(pages.values(), captured)) or any(
        archive_page_targets(scope, snapshot.links, set()) - captured
        for snapshot in pages.values()
        if snapshot.metadata_json.get("tree_depth", 0) < scope.max_depth
    )


def complete_archive_history(storage, scope, comparable_history, archived_pages, verified_run_ids=None):
    observations = defaultdict(dict)
    for snapshot in comparable_history:
        observations[snapshot.run_id][snapshot.page_id] = snapshot
    complete = []
    historical_pages = {s.page_id: s for s in comparable_history if s.metadata_json.get("historical_baseline")}
    verified = verified_run_ids
    if verified is None:
        verified = {
            job.run_id for job in storage.list_jobs(scope_id=scope.id, job_type="scope.run", limit=-1)
            if job.status == "completed" and job.acquisition_result_v2
            and job.acquisition_result_v2.get("full_success") is True
            and job.acquisition_result_v2.get("run_id") == f"scope-run-{job.run_id}"
        }
    for run_id in sorted(observations):
        candidate = observations[run_id]
        historical = all(s.metadata_json.get("historical_baseline") for s in candidate.values())
        if ((historical or run_id in verified)
                and len(align_archive_pages(storage, scope, candidate, historical_pages)) == len(archived_pages)
                and (not complete or len(align_archive_pages(storage, scope, candidate, complete[-1])) == len(complete[-1]))
                and not _unvisited_directory_links(storage, scope, candidate)):
            complete.append(candidate)
    return complete


def archive_comparison_run_ids(snapshots):
    """Read a run's frozen comparison evidence; old or inconsistent records are conservative."""
    values = [s.metadata_json.get("archive_comparison_run_ids") for s in snapshots]
    if not values or any(not isinstance(value, list) for value in values):
        return set()
    if any(value != values[0] for value in values):
        return set()
    return {value for value in values[0] if type(value) is int and value > 0}


def archive_absence_basis(
    storage: Storage,
    scope: CrawlScope,
    snapshots: list[PageSnapshot],
    comparable_history: list[PageSnapshot],
    archived_pages: set[int],
) -> dict[int, PageSnapshot] | None:
    """Return the latest closed archive-backed comparison basis, if covered now."""
    current = {snapshot.page_id: snapshot for snapshot in snapshots}
    if _unvisited_directory_links(storage, scope, current):
        return None
    complete = complete_archive_history(storage, scope, comparable_history, archived_pages, archive_comparison_run_ids(snapshots))
    if not complete:
        return None
    aligned = align_archive_pages(storage, scope, current, complete[-1])
    return aligned if len(aligned) == len(complete[-1]) else None


def directory_file_url(
    storage: Storage, observation: FileObservation, snapshot: PageSnapshot | None,
) -> str:
    resolved_url = observation.download_url or observation.discovered_url
    if snapshot is not None and observation.attempt_id:
        attempt = storage.get_acquisition_attempt(observation.attempt_id)
        if attempt is not None:
            requested_url = canonicalize_tracked_url(attempt.requested_url)
            if any(requested_url == (canonicalize_tracked_url(url) or url) for url in snapshot.links):
                return requested_url
    return canonicalize_tracked_url(resolved_url) or resolved_url


def file_observation_document(
    storage: Storage, observation: FileObservation, document: Document | None
) -> Document | None:
    """Recover a run's file body from its existing immutable capture and blob index."""
    if document is None:
        return None
    attempt = (
        storage.get_acquisition_attempt(observation.attempt_id)
        if observation.attempt_id
        else None
    )
    capture = (
        json.loads(attempt.canonical_json).get("result")
        if attempt and attempt.canonical_json
        else None
    )
    content = (capture or {}).get("content") or {}
    digest = content.get("sha256")
    if not digest:
        # Legacy rows may have lost their original body through add_document's
        # same-URL update. Preserve the URL, but never substitute a later body.
        if any(
            o.run_id > observation.run_id and o.document_id == observation.document_id
            for o in storage.list_file_observations(observation.scope_id)
        ):
            return None
        return document
    blob = storage.get_blob(digest)
    if blob is None:
        return document if document.sha256 == digest else None
    return document.model_copy(
        update={
            "title": content.get("metadata", {}).get("title") or "",
            "sha256": digest,
            "local_path": blob["canonical_path"],
            "tracked_local_path": observation.tracked_local_path,
            "content_type": content.get("media_type") or blob["content_type"],
            "file_size": blob["file_size"],
            "downloaded_at": attempt.finished_at,
        }
    )


def _accepted_file_digest(storage: Storage, observation: FileObservation) -> tuple[str, str] | None:
    """Use only same-run governed captures whose digest denotes decoded bytes."""
    attempt = storage.get_acquisition_attempt(observation.attempt_id) if observation.attempt_id else None
    if not (attempt and attempt.accepted and attempt.classification == "accepted"
            and attempt.content_kind == "document" and attempt.authority_mode == "governed"
            and attempt.scope_id == observation.scope_id
            and attempt.run_id == observation.run_id and attempt.canonical_json):
        return None
    terminal = canonicalize_tracked_url(attempt.final_url or "")
    if not terminal or terminal != canonicalize_tracked_url(observation.download_url or ""):
        return None
    try:
        result = json.loads(attempt.canonical_json).get("result") or {}
        content = result.get("content") or {}
        metadata = content.get("metadata") or {}
        digest = content.get("sha256")
        if (result.get("state") != "succeeded" or result.get("status_code") != 200
                or canonicalize_tracked_url(result.get("final_url") or "") != terminal
                or metadata.get("representation") != "base64"
                or metadata.get("sha256_scope") != "decoded-bytes"
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            return None
    except (TypeError, ValueError, AttributeError):
        return None
    return digest, terminal


def scope_run_file_digest_changes(storage: Storage, scope: CrawlScope, run: CrawlRun) -> set[str]:
    """Compare listed files only with evidence from a completed prior scope run."""
    complete_runs = {
        job.run_id for job in storage.list_jobs(scope_id=scope.id, job_type="scope.run", limit=-1)
        if job.run_id is not None and job.run_id < run.id and job.status == "completed"
        and job.acquisition_result_v2 and job.acquisition_result_v2.get("full_success") is True
        and job.acquisition_result_v2.get("run_id") == f"scope-run-{job.run_id}"
    }
    if not complete_runs and scope.baseline_run_id is None:
        return set()
    current_snapshots = storage.list_page_snapshots_for_run(scope.id, run.id)
    frozen = [snapshot.metadata_json.get("file_comparison_run_ids") for snapshot in current_snapshots]
    if not frozen or any(not isinstance(ids, list) or ids != frozen[0] for ids in frozen):
        return set()
    complete_runs.intersection_update(frozen[0])
    if scope.baseline_run_id in frozen[0]:
        baseline = storage.get_crawl_run(scope.baseline_run_id)
        if baseline and baseline.scope_id == scope.id and baseline.run_type == "bootstrap" and baseline.status == "completed":
            complete_runs.add(baseline.id)
    if not complete_runs:
        return set()
    snapshots = {
        (snapshot.run_id, snapshot.page_id): snapshot
        for snapshot in storage.list_scope_page_snapshots(scope.id)
        if snapshot.run_id == run.id or snapshot.run_id in complete_runs
    }
    listed_by_run = defaultdict(set)
    for snapshot in snapshots.values():
        listed_by_run[snapshot.run_id].update(
            canonicalize_tracked_url(link) for link in find_document_links(snapshot.links)
        )
    previous = {}
    current = {}
    for observation in sorted(storage.list_file_observations(scope.id), key=lambda o: (o.run_id, o.id or 0)):
        parent = snapshots.get((observation.run_id, observation.page_id))
        digest = _accepted_file_digest(storage, observation)
        if parent is None or digest is None:
            continue
        attempt = storage.get_acquisition_attempt(observation.attempt_id)
        listed = canonicalize_tracked_url(attempt.requested_url)
        if not listed or listed not in {canonicalize_tracked_url(link) for link in parent.links}:
            continue
        if not is_file_url_in_scope(scope, listed):
            continue
        records = current if observation.run_id == run.id else previous
        records[listed] = digest[0]
        if digest[1] in listed_by_run[observation.run_id] and is_file_url_in_scope(scope, digest[1]):
            records[digest[1]] = digest[0]
    return {url for url, digest in current.items() if url in previous and previous[url] != digest}


@dataclass(slots=True)
class ArchiveFileChanges:
    new: dict[str, tuple[PageSnapshot, FileObservation | None]] = field(default_factory=dict)
    changed: dict[str, tuple[PageSnapshot, FileObservation, str]] = field(default_factory=dict)
    missing: dict[str, tuple[PageSnapshot, FileObservation | None]] = field(default_factory=dict)


def _archive_file_locations(
    scope: CrawlScope, snapshots: Iterable[PageSnapshot],
) -> dict[str, PageSnapshot]:
    locations = {}
    for snapshot in snapshots:
        for href in find_document_links(snapshot.links):
            url = canonicalize_tracked_url(href)
            if url and is_file_url_in_scope(scope, url):
                locations.setdefault(url, snapshot)
    return locations


def archive_file_changes(
    storage: Storage,
    scope: CrawlScope,
    current: list[PageSnapshot],
    prior: list[PageSnapshot],
    absence_basis: dict[int, PageSnapshot] | None,
    *,
    body_parent_keys: set[tuple[int, int]] | None = None,
) -> ArchiveFileChanges:
    """Compare listed file identities and use download observations for asset evidence."""
    current_parents = {(page.run_id, page.page_id): page for page in current}
    prior_parents = {(page.run_id, page.page_id): page for page in prior}
    current_files: dict[str, FileObservation] = {}
    previous_files: dict[str, FileObservation] = {}
    listed_by_run = defaultdict(set)
    for page in (*current, *prior):
        listed_by_run[page.run_id].update(_archive_file_locations(scope, [page]))
    for observation in storage.list_file_observations(scope.id):
        key = (observation.run_id, observation.page_id)
        if key in current_parents:
            current_files[directory_file_url(storage, observation, current_parents[key])] = observation
        elif key in prior_parents and (body_parent_keys is None or key in body_parent_keys):
            if body_parent_keys is not None:
                document = storage.get_document(observation.document_id) if observation.document_id else None
                document = file_observation_document(storage, observation, document)
                if (document is None or not document.sha256) and _accepted_file_digest(storage, observation) is None:
                    continue
            previous_files[directory_file_url(storage, observation, prior_parents[key])] = observation
        else:
            continue
        if body_parent_keys is not None:
            digest = _accepted_file_digest(storage, observation)
            if digest and digest[1] in listed_by_run[observation.run_id] and is_file_url_in_scope(scope, digest[1]):
                (current_files if key in current_parents else previous_files)[digest[1]] = observation

    current_listed = _archive_file_locations(scope, current)
    known_listed = _archive_file_locations(scope, prior)
    previous_complete = _archive_file_locations(scope, (absence_basis or {}).values())
    result = ArchiveFileChanges()
    for url, parent in current_listed.items():
        observation = current_files.get(url)
        if url not in known_listed:
            if prior:
                result.new[url] = (parent, observation)
            continue
        previous = previous_files.get(url)
        if observation and previous:
            current_digest = _accepted_file_digest(storage, observation) if body_parent_keys is not None else None
            previous_digest = _accepted_file_digest(storage, previous) if body_parent_keys is not None else None
            if current_digest and previous_digest:
                if current_digest[0] != previous_digest[0]:
                    result.changed[url] = (parent, observation, previous_digest[0])
            elif observation.document_id and previous.document_id:
                document = file_observation_document(storage, observation, storage.get_document(observation.document_id))
                older = file_observation_document(storage, previous, storage.get_document(previous.document_id))
                if document and older and document.sha256 and older.sha256 and document.sha256 != older.sha256:
                    result.changed[url] = (parent, observation, older.sha256)
    for url in previous_complete.keys() - current_listed.keys():
        result.missing[url] = (previous_complete[url], previous_files.get(url))
    return result


def get_origin(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), "", "", ""))


def path_matches_prefixes(path: str, prefixes: list[str]) -> bool:
    if not prefixes:
        return False
    normalized_path = (path or "/").rstrip("/") or "/"
    for prefix in prefixes:
        normalized_prefix = (prefix or "/").rstrip("/") or "/"
        if normalized_prefix == "/":
            return True
        if normalized_path == normalized_prefix or normalized_path.startswith(
            normalized_prefix + "/"
        ):
            return True
    return False


def is_page_url_in_scope(scope: CrawlScope, url: str) -> bool:
    parts = urlsplit(url)
    if get_origin(url) != scope.allowed_origin:
        return False
    return path_matches_prefixes(parts.path or "/", scope.allowed_page_prefixes)


def is_file_url_in_scope(scope: CrawlScope, url: str) -> bool:
    parts = urlsplit(url)
    if get_origin(url) != scope.allowed_origin:
        return False
    return path_matches_prefixes(parts.path or "/", scope.allowed_file_prefixes)


def build_scope_from_site(
    site: Site,
    *,
    max_depth: int = 3,
    max_pages: int = 100,
    max_files: int = 20,
    allowed_page_prefixes: Optional[list[str]] = None,
    allowed_file_prefixes: Optional[list[str]] = None,
) -> CrawlScope:
    seed_url = (site.url or "").strip()
    return CrawlScope(
        site_id=site.id or 0,
        seed_url=seed_url,
        allowed_origin=get_origin(seed_url),
        allowed_page_prefixes=allowed_page_prefixes or ["/"],
        allowed_file_prefixes=allowed_file_prefixes or ["/"],
        max_depth=max_depth,
        max_pages=max_pages,
        max_files=max_files,
        follow_files=True,
        fetch_mode=site.fetch_mode,
        fetch_config_json=site.fetch_config_json,
    )


@dataclass(slots=True)
class TreeCrawlResult:
    scope: CrawlScope
    run: CrawlRun
    pages: list[TrackedPage]
    files: list[TrackedFile]
    page_failures: list[str] = field(default_factory=list)
    file_failures: list[str] = field(default_factory=list)
    skipped_external_pages: int = 0
    skipped_external_files: int = 0
    skipped_duplicate_pages: int = 0
    skipped_duplicate_files: int = 0
    off_prefix_same_origin_files: int = 0
    new_pages: list[str] = field(default_factory=list)
    changed_pages: list[str] = field(default_factory=list)
    missing_pages: list[str] = field(default_factory=list)
    new_files: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)
    archive_coverage_note: str = ""
    audit_only_pages: int = 0
    unobserved_failures: int = 0
    pages_queued: bool = False
    page_coverage_incomplete: bool = False
    file_coverage_incomplete: bool = False
    tracking_only_pages: int = 0


def tree_run_was_committed(storage: Storage, result: TreeCrawlResult) -> bool:
    if storage.execution_transaction_active:
        return False
    try:
        # A rolled-back ID can be reused by another writer. Match the exact run.
        return storage.get_crawl_run(result.run.id) == result.run
    except Exception:
        return False


class CommittedTreeRunError(RuntimeError):
    """The exact crawl committed, but returning it failed during transaction cleanup."""

    def __init__(self, result: TreeCrawlResult, failure: BaseException):
        super().__init__(str(failure))
        self.result = result
        self.failure = failure


class TreeCrawler:
    def __init__(
        self,
        *,
        storage: Storage,
        crawler: Crawler | None = None,
        acquisition_gateway: AcquisitionGateway | None = None,
        document_processor: DocumentProcessor | None = None,
        pacing_config: dict | None = None,
        initial_outcome: AcquisitionOutcome | None = None,
        execution_seed_url: str | None = None,
        approved_max_depth: int | None = None,
        approved_max_files: int | None = None,
    ):
        self.storage = storage
        self.crawler = (
            crawler
            if crawler is not None
            else (None if acquisition_gateway is not None else Crawler())
        )
        self.acquisition_gateway = acquisition_gateway
        self.document_processor = document_processor
        self.pacing_config = dict(pacing_config or {})
        self.initial_outcome = initial_outcome
        self.approved_max_depth = approved_max_depth
        self.approved_max_files = approved_max_files
        admitted_request = getattr(initial_outcome, "request", None)
        self.execution_seed_url = execution_seed_url or (
            str(admitted_request.url) if admitted_request is not None else None
        )
        self._owns_crawler = crawler is None and self.crawler is not None
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        failures: list[BaseException] = []
        resources = (
            self.crawler if self._owns_crawler else None,
            self.acquisition_gateway,
            self.document_processor,
        )
        for resource in resources:
            close = getattr(resource, "close", None)
            if close is not None:
                try:
                    close()
                except BaseException as exc:
                    failures.append(exc)
        if failures:
            raise failures[0]

    def __enter__(self) -> "TreeCrawler":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        try:
            self.close()
        except BaseException:
            if exc_type is None:
                raise

    @staticmethod
    def _accepted_fetch_mode(
        outcome: AcquisitionOutcome, legacy_fetch_mode: str
    ) -> str:
        attempt = outcome.accepted_attempt
        if attempt is not None and attempt.authority_mode == "governed":
            return attempt.executor_id
        return legacy_fetch_mode

    def _require_admitted_seed(self, seed_url: str) -> None:
        outcome = self.initial_outcome
        request = getattr(outcome, "request", None)
        if (
            outcome is None
            or not outcome.accepted
            or request is None
            or self.execution_seed_url != seed_url
            or str(request.url) != self.execution_seed_url
        ):
            raise ValueError("tree execution requires one accepted exact seed response")

    def _acquire(
        self,
        url: str,
        *,
        run_id: str,
        scope_id: str,
        content_kind: str = "page",
    ) -> AcquisitionOutcome:
        if self.initial_outcome is not None:
            outcome = self.initial_outcome
            self.initial_outcome = None
            if outcome.request is not None and str(outcome.request.url) != url:
                raise ValueError(
                    "admitted seed response does not match the tree seed URL"
                )
            rebind = getattr(self.acquisition_gateway, "rebind_outcome", None)
            if rebind is not None:
                outcome = rebind(
                    outcome,
                    run_id=run_id,
                    scope_id=scope_id,
                    content_kind=content_kind,
                )
            return outcome
        return self.acquisition_gateway.acquire(
            url,
            run_id=run_id,
            scope_id=scope_id,
            content_kind=content_kind,
        )

    def bootstrap_scope(
        self,
        scope: CrawlScope,
        *,
        institution: str = "",
        download_files: bool = True,
    ) -> TreeCrawlResult:
        if self.acquisition_gateway is None:
            raise ValueError(
                "acquisition_gateway is required for formal tree bootstrap"
            )
        self._require_admitted_seed(scope.seed_url)
        self.storage.begin_execution_transaction()
        try:
            result = self._bootstrap_scope_in_transaction(
                scope,
                institution=institution,
                download_files=download_files,
            )
        except _ROLLBACK_REQUIRED_EXECUTION_ERRORS:
            self.storage.rollback_execution_transaction()
            raise
        except Exception:
            self.storage.commit_execution_transaction()
            raise
        except BaseException:
            self.storage.rollback_execution_transaction()
            raise
        self.storage.commit_execution_transaction()
        return result

    def _bootstrap_scope_in_transaction(
        self,
        scope: CrawlScope,
        *,
        institution: str = "",
        download_files: bool = True,
    ) -> TreeCrawlResult:
        if self.acquisition_gateway is None:
            raise ValueError(
                "acquisition_gateway is required for formal tree bootstrap"
            )
        self._require_admitted_seed(scope.seed_url)
        stored_scope = (
            self.storage.add_crawl_scope(scope)
            if scope.id is None
            else self.storage.update_crawl_scope(scope)
        )
        run = self.storage.add_crawl_run(
            CrawlRun(
                scope_id=stored_scope.id,
                run_type="bootstrap",
                status="running",
                started_at=datetime.now(timezone.utc),
            )
        )
        result = TreeCrawlResult(scope=stored_scope, run=run, pages=[], files=[])
        pacer = PolitePacer.from_config(self.pacing_config)
        queued_pages: deque[tuple[str, int, Optional[int]]] = deque(
            [(self.execution_seed_url or stored_scope.seed_url, 0, None)]
        )
        seed_canonical_url = canonicalize_tracked_url(stored_scope.seed_url)
        queued_page_urls = {seed_canonical_url}
        processed_page_urls: set[str] = set()
        processed_file_urls: set[str] = set()
        requested_pages = 0
        requested_file_urls: set[str] = set()
        page_id_by_url: dict[str, int] = {}

        try:
            while queued_pages and requested_pages < stored_scope.max_pages:
                queued_url, depth, from_page_id = queued_pages.popleft()
                request_url = (
                    queued_url
                    if requested_pages == 0
                    else sanitize_request_url(queued_url) or queued_url
                )
                requested_pages += 1
                pacer.wait_for_request("page")
                outcome = self._acquire(
                    request_url,
                    run_id=str(run.id),
                    scope_id=str(stored_scope.id),
                )
                outcome = self._persist_acquisition_outcome(
                    outcome,
                    requested_url=request_url,
                    run_id=run.id,
                    scope_id=stored_scope.id,
                    content_kind="page",
                )
                if not outcome.accepted:
                    result.page_failures.append(
                        f"{request_url}: {outcome.classification}"
                    )
                    continue
                page = outcome.page

                canonical_page_url = canonicalize_tracked_url(
                    page.final_url or request_url
                )
                if not canonical_page_url:
                    continue
                page_in_scope = is_page_url_in_scope(stored_scope, canonical_page_url)
                entrypoint_only = (
                    canonical_page_url == seed_canonical_url
                    and depth == 0
                    and not page_in_scope
                )
                if not page_in_scope and not entrypoint_only:
                    result.skipped_external_pages += 1
                    continue
                if page_in_scope and canonical_page_url in processed_page_urls:
                    result.skipped_duplicate_pages += 1
                    if (
                        from_page_id is not None
                        and canonical_page_url in page_id_by_url
                    ):
                        self.storage.add_page_edge(
                            PageEdge(
                                scope_id=stored_scope.id,
                                run_id=run.id,
                                from_page_id=from_page_id,
                                to_page_id=page_id_by_url[canonical_page_url],
                            )
                        )
                    continue

                hash_basis, compare_text = select_compare_artifact(
                    fit_markdown=page.fit_markdown,
                    markdown=page.markdown,
                    content_text=page.content_text,
                )
                directory_media_type = _directory_source_media_type(outcome)
                page_links, directory_entries = extract_page_links(
                    page.raw_html,
                    page.final_url or request_url,
                    include_directory_entries=page_in_scope and page.status_code == 200,
                    content_type=directory_media_type,
                )
                tracked_page = None
                if page_in_scope:
                    tracked_page = self.storage.upsert_tracked_page(
                        scope_id=stored_scope.id,
                        canonical_url=canonical_page_url,
                        depth=depth,
                        run_id=run.id,
                    )
                    snapshot = self.storage.add_page_snapshot(
                        PageSnapshot(
                            scope_id=stored_scope.id,
                            page_id=tracked_page.id,
                            run_id=run.id,
                            attempt_id=outcome.accepted_attempt.attempt_id
                            if outcome.accepted_attempt
                            else None,
                            captured_at=datetime.now(timezone.utc),
                            content_hash=compute_hash(compare_text),
                            raw_html=page.raw_html,
                            cleaned_html=page.cleaned_html,
                            content_text=page.content_text,
                            markdown=page.markdown,
                            fit_markdown=page.fit_markdown,
                            metadata_json={
                                **page.metadata_json,
                                "hash_basis": hash_basis,
                                "hash_normalization": "whitespace-normalized-v1",
                                "tree_depth": depth,
                                "directory_entries_unsupported": (
                                    bool(directory_media_type)
                                    and directory_media_type not in HTML_MEDIA_TYPES
                                ),
                            },
                            fetch_mode=self._accepted_fetch_mode(
                                outcome, stored_scope.fetch_mode
                            ),
                            final_url=page.final_url,
                            status_code=page.status_code,
                            links=page_links,
                            directory_entries=directory_entries,
                        )
                    )
                    tracked_page = self.storage.upsert_tracked_page(
                        scope_id=stored_scope.id,
                        canonical_url=canonical_page_url,
                        depth=depth,
                        run_id=run.id,
                        latest_hash=snapshot.content_hash,
                        latest_snapshot_id=snapshot.id,
                    )
                    result.pages.append(tracked_page)
                    processed_page_urls.add(canonical_page_url)
                    page_id_by_url[canonical_page_url] = tracked_page.id

                    if from_page_id is not None:
                        self.storage.add_page_edge(
                            PageEdge(
                                scope_id=stored_scope.id,
                                run_id=run.id,
                                from_page_id=from_page_id,
                                to_page_id=tracked_page.id,
                            )
                        )

                document_links = set(find_document_links(page_links))
                for link in page_links:
                    canonical_link = canonicalize_tracked_url(link)
                    if not canonical_link:
                        continue
                    if link in document_links:
                        if not page_in_scope:
                            continue
                        if not is_file_url_in_scope(stored_scope, canonical_link):
                            result.skipped_external_files += 1
                            continue
                        if (
                            canonical_link in processed_file_urls
                            or canonical_link in requested_file_urls
                        ):
                            result.skipped_duplicate_files += 1
                            continue
                        if (
                            not stored_scope.follow_files
                            or len(requested_file_urls) >= stored_scope.max_files
                        ):
                            continue
                        requested_file_urls.add(canonical_link)
                        admitted_file_url = canonical_link
                        if self.acquisition_gateway is not None:
                            file_outcome = self.acquisition_gateway.acquire(
                                canonical_link,
                                run_id=str(run.id),
                                scope_id=str(stored_scope.id),
                                content_kind="document",
                            )
                            file_outcome = self._persist_acquisition_outcome(
                                file_outcome,
                                requested_url=canonical_link,
                                run_id=run.id,
                                scope_id=stored_scope.id,
                                content_kind="document",
                            )
                            if not file_outcome.accepted:
                                result.file_failures.append(
                                    f"{canonical_link}: {file_outcome.classification}"
                                )
                                continue
                            admitted_file_url = canonicalize_tracked_url(
                                file_outcome.page.final_url or canonical_link
                            )
                            if not admitted_file_url or not is_file_url_in_scope(
                                stored_scope, admitted_file_url
                            ):
                                result.skipped_external_files += 1
                                continue
                        if not path_matches_prefixes(
                            urlsplit(admitted_file_url).path or "/",
                            stored_scope.allowed_page_prefixes,
                        ):
                            result.off_prefix_same_origin_files += 1
                        try:
                            pacer.wait_for_request("file")
                            tracked_file = self._track_file(
                                scope=stored_scope,
                                run=run,
                                page_id=tracked_page.id,
                                file_url=admitted_file_url,
                                page_url=canonical_page_url,
                                institution=institution or canonical_page_url,
                                download_files=download_files,
                                force_download=False,
                                capture_result=file_outcome.result
                                if self.acquisition_gateway is not None
                                else None,
                                attempt_id=(
                                    file_outcome.accepted_attempt.attempt_id
                                    if file_outcome.accepted_attempt
                                    else None
                                )
                                if self.acquisition_gateway is not None
                                else None,
                            )
                        except _ROLLBACK_REQUIRED_EXECUTION_ERRORS:
                            raise
                        except Exception as exc:  # pragma: no cover - live failure path
                            result.file_failures.append(
                                f"{canonical_link}: {type(exc).__name__}: {exc}"
                            )
                            continue
                        result.files.append(tracked_file)
                        processed_file_urls.add(admitted_file_url)
                        continue

                    if not is_page_url_in_scope(stored_scope, canonical_link):
                        result.skipped_external_pages += 1
                        continue
                    if depth >= stored_scope.max_depth:
                        continue
                    if (
                        canonical_link in queued_page_urls
                        or canonical_link in processed_page_urls
                    ):
                        result.skipped_duplicate_pages += 1
                        continue
                    queued_pages.append(
                        (
                            sanitize_request_url(link) or link,
                            depth + 1,
                            tracked_page.id if tracked_page else None,
                        )
                    )
                    queued_page_urls.add(canonical_link)

            updated_run = self.storage.update_crawl_run(
                run.id,
                status="completed",
                finished_at=datetime.now(timezone.utc),
                pages_seen=len(result.pages),
                files_seen=len(result.files),
            )
            updated_scope = self.storage.update_crawl_scope(
                CrawlScope(
                    **{
                        **stored_scope.model_dump(),
                        "is_initialized": True,
                        "baseline_run_id": updated_run.id,
                    }
                )
            )
            return TreeCrawlResult(
                scope=updated_scope,
                run=updated_run,
                pages=result.pages,
                files=result.files,
                page_failures=result.page_failures,
                file_failures=result.file_failures,
                skipped_external_pages=result.skipped_external_pages,
                skipped_external_files=result.skipped_external_files,
                skipped_duplicate_pages=result.skipped_duplicate_pages,
                skipped_duplicate_files=result.skipped_duplicate_files,
                off_prefix_same_origin_files=result.off_prefix_same_origin_files,
            )
        except _ROLLBACK_REQUIRED_EXECUTION_ERRORS:
            raise
        except Exception as exc:
            self.storage.update_crawl_run(
                run.id,
                status="failed",
                finished_at=datetime.now(timezone.utc),
                pages_seen=len(result.pages),
                files_seen=len(result.files),
                error_message=str(exc),
            )
            raise RuntimeError(
                f"Tree crawl failed for scope {stored_scope.id}: {exc}"
            ) from exc

    def run_scope(
        self,
        scope: CrawlScope,
        *,
        institution: str = "",
        download_files: bool = True,
    ) -> TreeCrawlResult:
        if self.acquisition_gateway is None:
            raise ValueError("acquisition_gateway is required for formal tree run")
        self._require_admitted_seed(scope.seed_url)
        self.storage.begin_execution_transaction()
        preserve_failed_run = False
        try:
            archive_receipt = self.storage.get_historical_baseline(scope.id) if scope.id is not None else None
            preserve_failed_run = archive_receipt is None
            result = self._run_scope_in_transaction(
                scope,
                archive_receipt=archive_receipt,
                institution=institution,
                download_files=download_files,
            )
        except _ROLLBACK_REQUIRED_EXECUTION_ERRORS:
            self.storage.rollback_execution_transaction()
            raise
        except Exception:
            if preserve_failed_run:
                self.storage.commit_execution_transaction()
            else:
                self.storage.rollback_execution_transaction()
            raise
        except BaseException:
            self.storage.rollback_execution_transaction()
            raise
        try:
            self.storage.commit_execution_transaction()
        except BaseException as exc:
            from web_listening.blocks.http_budget import current_http_budget

            usage = current_http_budget()
            if (archive_receipt is not None or usage is not None) and tree_run_was_committed(self.storage, result):
                if archive_receipt is not None:
                    raise CommittedTreeRunError(result, exc) from exc
                if usage is not None:
                    usage.record_delivery_failure(
                        exc, "closing_transaction", scope_id=result.scope.id, run_id=result.run.id,
                    )
            raise
        return result

    def _run_scope_in_transaction(
        self,
        scope: CrawlScope,
        *,
        archive_receipt: dict | None,
        institution: str = "",
        download_files: bool = True,
    ) -> TreeCrawlResult:
        if self.acquisition_gateway is None:
            raise ValueError("acquisition_gateway is required for formal tree run")
        if scope.id is None:
            raise ValueError("scope.id must not be None for incremental tree runs")
        self._require_admitted_seed(scope.seed_url)

        current_scope = self.storage.get_crawl_scope(scope.id)
        if not scope.is_initialized or current_scope is None or not current_scope.is_initialized:
            raise ValueError(
                f"Scope {scope.id} is not initialized for this run. Load the latest scope and retry after initialization."
            )
        stored_scope = self.storage.update_crawl_scope(
            scope.model_copy(update={"baseline_run_id": current_scope.baseline_run_id})
        )

        run = self.storage.add_crawl_run(
            CrawlRun(
                scope_id=stored_scope.id,
                run_type="incremental",
                status="running",
                started_at=datetime.now(timezone.utc),
            )
        )
        result = TreeCrawlResult(scope=stored_scope, run=run, pages=[], files=[])
        pacer = PolitePacer.from_config(self.pacing_config)
        queued_pages: deque[tuple[str, int, Optional[int]]] = deque(
            [(self.execution_seed_url or stored_scope.seed_url, 0, None)]
        )
        seed_canonical_url = canonicalize_tracked_url(stored_scope.seed_url)
        queued_page_urls = {seed_canonical_url}
        processed_page_urls: set[str] = set()
        processed_file_urls: set[str] = set()
        requested_pages = 0
        requested_file_urls: set[str] = set()
        page_id_by_url: dict[str, int] = {}
        existing_pages = {
            page.canonical_url: page
            for page in self.storage.list_tracked_pages(stored_scope.id)
        }
        existing_files = {
            tracked_file.canonical_url: tracked_file
            for tracked_file in self.storage.list_tracked_files(stored_scope.id)
        }
        archive_backed = archive_receipt is not None
        comparison_run_ids = []
        if not archive_backed:
            comparison_run_ids = [
                job.run_id for job in self.storage.list_jobs(scope_id=stored_scope.id, job_type="scope.run", limit=-1)
                if job.run_id is not None and job.run_id < run.id and job.status == "completed"
                and job.acquisition_result_v2 and job.acquisition_result_v2.get("full_success") is True
                and job.acquisition_result_v2.get("run_id") == f"scope-run-{job.run_id}"
            ]
            if stored_scope.baseline_run_id is not None:
                baseline = self.storage.get_crawl_run(stored_scope.baseline_run_id)
                if baseline and baseline.scope_id == stored_scope.id and baseline.run_type == "bootstrap" and baseline.status == "completed":
                    comparison_run_ids.append(baseline.id)
        if archive_backed:
            history = [s for s in self.storage.list_scope_page_snapshots(stored_scope.id) if is_comparable_archive_snapshot(s)]
            archived_pages = {s.page_id for s in history if s.run_id == archive_receipt["run_id"]}
            comparison_scope = stored_scope.model_copy(update={"max_depth": self.approved_max_depth if self.approved_max_depth is not None else stored_scope.max_depth})
            complete = complete_archive_history(self.storage, comparison_scope, history, archived_pages)
            comparison_run_ids = [next(iter(directory.values())).run_id for directory in complete]
        confirmed_missing_pages: set[str] = set()
        depth_skipped_urls: set[str] = set()
        traversal_complete = True
        comparable_prior: dict[int, PageSnapshot | None] = {}

        def previous_archive_snapshot(page: TrackedPage | None) -> PageSnapshot | None:
            if page is None or page.latest_snapshot_id is None:
                return None
            if page.id not in comparable_prior:
                latest = self.storage.get_page_snapshot(page.latest_snapshot_id)
                if latest is not None and is_comparable_archive_snapshot(latest):
                    comparable_prior[page.id] = latest
                else:
                    snapshots = sorted(
                        self.storage.list_page_snapshots(page.id),
                        key=lambda snapshot: (snapshot.run_id, snapshot.id),
                        reverse=True,
                    )
                    comparable_prior[page.id] = next(
                        (
                            snapshot for snapshot in snapshots
                            if snapshot.run_id < run.id and is_comparable_archive_snapshot(snapshot)
                        ),
                        None,
                    )
            return comparable_prior[page.id]

        try:
            while queued_pages and requested_pages < stored_scope.max_pages:
                queued_url, depth, from_page_id = queued_pages.popleft()
                request_url = (
                    queued_url
                    if requested_pages == 0
                    else sanitize_request_url(queued_url) or queued_url
                )
                requested_pages += 1
                pacer.wait_for_request("page")
                outcome = self._acquire(
                    request_url,
                    run_id=str(run.id),
                    scope_id=str(stored_scope.id),
                )
                outcome = self._persist_acquisition_outcome(
                    outcome,
                    requested_url=request_url,
                    run_id=run.id,
                    scope_id=stored_scope.id,
                    content_kind="page",
                )
                if not outcome.accepted:
                    canonical_request = canonicalize_tracked_url(request_url)
                    final_url = getattr(outcome.result, "final_url", None) or getattr(
                        outcome.page, "final_url", None
                    )
                    canonical_final = (
                        canonicalize_tracked_url(str(final_url)) if final_url else None
                    )
                    if (
                        outcome.classification == "not_found"
                        and canonical_final == canonical_request
                        and canonical_final in existing_pages
                        and (not archive_backed or previous_archive_snapshot(existing_pages[canonical_final]) is not None)
                        and is_page_url_in_scope(stored_scope, canonical_final)
                    ):
                        confirmed_missing_pages.add(canonical_request)
                    traversal_complete = False
                    result.page_failures.append(
                        f"{request_url}: {outcome.classification}"
                    )
                    continue
                page = outcome.page

                canonical_page_url = canonicalize_tracked_url(
                    page.final_url or request_url
                )
                if not canonical_page_url:
                    traversal_complete = False
                    result.page_coverage_incomplete |= is_page_url_in_scope(stored_scope, request_url)
                    continue
                page_in_scope = is_page_url_in_scope(stored_scope, canonical_page_url)
                entrypoint_only = (
                    canonical_page_url == seed_canonical_url
                    and depth == 0
                    and not page_in_scope
                )
                if not page_in_scope and not entrypoint_only:
                    traversal_complete = False
                    result.page_coverage_incomplete |= is_page_url_in_scope(stored_scope, request_url)
                    result.skipped_external_pages += 1
                    continue
                if page_in_scope and canonical_page_url in processed_page_urls:
                    if not archive_backed and canonicalize_tracked_url(request_url) != canonical_page_url:
                        result.page_coverage_incomplete = True
                    result.skipped_duplicate_pages += 1
                    if (
                        from_page_id is not None
                        and canonical_page_url in page_id_by_url
                    ):
                        self.storage.add_page_edge(
                            PageEdge(
                                scope_id=stored_scope.id,
                                run_id=run.id,
                                from_page_id=from_page_id,
                                to_page_id=page_id_by_url[canonical_page_url],
                            )
                        )
                    continue

                previous_page = existing_pages.get(canonical_page_url)
                previous_hash = previous_page.latest_hash if previous_page is not None else ""
                hash_basis, compare_text = select_compare_artifact(
                    fit_markdown=page.fit_markdown,
                    markdown=page.markdown,
                    content_text=page.content_text,
                )
                directory_media_type = _directory_source_media_type(outcome)
                page_links, directory_entries = extract_page_links(
                    page.raw_html,
                    page.final_url or request_url,
                    include_directory_entries=page_in_scope and page.status_code == 200,
                    content_type=directory_media_type,
                    archive_directory=archive_backed,
                )
                archive_issue = None
                pagination_links: set[str] = set()
                if archive_backed:
                    if directory_entries is None:
                        archive_issue = "page.not_comparable"
                    else:
                        archive_issue, pagination_links = inspect_archive_directory_source(
                            page.raw_html, page.final_url or request_url,
                        )
                audit_only = archive_issue is not None
                if not archive_backed and is_explicit_html_error_page(BeautifulSoup(page.raw_html, "xml" if _looks_like_xml_document(page.raw_html) else "html.parser")):
                    if page_in_scope:
                        result.audit_only_pages += 1
                    else:
                        result.unobserved_failures += 1
                tracked_page = None
                if page_in_scope:
                    tracked_page = previous_page if audit_only else None
                    if tracked_page is None:
                        tracked_page = self.storage.upsert_tracked_page(
                            scope_id=stored_scope.id,
                            canonical_url=canonical_page_url,
                            depth=depth,
                            run_id=run.id,
                        )
                    snapshot = self.storage.add_page_snapshot(
                        PageSnapshot(
                            scope_id=stored_scope.id,
                            page_id=tracked_page.id,
                            run_id=run.id,
                            attempt_id=outcome.accepted_attempt.attempt_id
                            if outcome.accepted_attempt
                            else None,
                            captured_at=datetime.now(timezone.utc),
                            content_hash=compute_hash(compare_text),
                            raw_html=page.raw_html,
                            cleaned_html=page.cleaned_html,
                            content_text=page.content_text,
                            markdown=page.markdown,
                            fit_markdown=page.fit_markdown,
                            metadata_json={
                                **page.metadata_json,
                                "hash_basis": hash_basis,
                                "hash_normalization": "whitespace-normalized-v1",
                                "tree_depth": depth,
                                **({"file_comparison_run_ids": comparison_run_ids} if not archive_backed else {}),
                                "directory_entries_unsupported": audit_only or (
                                    bool(directory_media_type)
                                    and directory_media_type not in HTML_MEDIA_TYPES
                                ),
                                **({
                                    "archive_directory_comparable": not audit_only,
                                    "archive_comparison_run_ids": comparison_run_ids,
                                    "archive_directory_source_version": ARCHIVE_DIRECTORY_SOURCE_VERSION,
                                    "archive_directory_issue": archive_issue,
                                    "archive_pagination_links": sorted(pagination_links),
                                } if archive_backed else {}),
                            },
                            fetch_mode=self._accepted_fetch_mode(
                                outcome, stored_scope.fetch_mode
                            ),
                            final_url=page.final_url,
                            status_code=page.status_code,
                            links=page_links,
                            directory_entries=None if audit_only else directory_entries,
                        )
                    )
                    if audit_only:
                        result.pages.append(tracked_page)
                        result.audit_only_pages += 1
                        processed_page_urls.add(canonical_page_url)
                        traversal_complete = False
                        continue
                    tracked_page = self.storage.upsert_tracked_page(
                        scope_id=stored_scope.id,
                        canonical_url=canonical_page_url,
                        depth=depth,
                        run_id=run.id,
                        latest_hash=snapshot.content_hash,
                        latest_snapshot_id=snapshot.id,
                    )
                    result.pages.append(tracked_page)
                    processed_page_urls.add(canonical_page_url)
                    page_id_by_url[canonical_page_url] = tracked_page.id
                    first_comparison = previous_page is None
                    if archive_backed:
                        prior = previous_archive_snapshot(previous_page)
                        first_comparison = prior is None
                        previous_hash = prior.content_hash if prior else ""
                    if first_comparison:
                        result.new_pages.append(canonical_page_url)
                    elif previous_hash and previous_hash != snapshot.content_hash:
                        result.changed_pages.append(canonical_page_url)
                        prior_snapshot = prior if archive_backed else self.storage.get_page_snapshot(previous_page.latest_snapshot_id)
                        if prior_snapshot and compute_hash(_tracking_neutral_compare_text(prior_snapshot)) == compute_hash(_tracking_neutral_compare_text(snapshot)):
                            result.tracking_only_pages += 1

                    if from_page_id is not None:
                        self.storage.add_page_edge(
                            PageEdge(
                                scope_id=stored_scope.id,
                                run_id=run.id,
                                from_page_id=from_page_id,
                                to_page_id=tracked_page.id,
                            )
                        )

                document_links = set(find_document_links(page_links))
                pagination_targets = archive_page_targets(stored_scope, [], pagination_links)
                additional_pages = [
                    link for link in sorted(pagination_links - set(page_links))
                    if canonical_archive_url(link) in pagination_targets
                ]
                for link in (*page_links, *additional_pages):
                    canonical_link = canonicalize_tracked_url(link)
                    if not canonical_link:
                        continue
                    if link in document_links and canonical_link not in pagination_targets:
                        if not page_in_scope:
                            continue
                        if not is_file_url_in_scope(stored_scope, canonical_link):
                            result.skipped_external_files += 1
                            continue
                        if (
                            canonical_link in processed_file_urls
                            or canonical_link in requested_file_urls
                        ):
                            result.skipped_duplicate_files += 1
                            continue
                        if (
                            not stored_scope.follow_files
                            or len(requested_file_urls) >= stored_scope.max_files
                        ):
                            traversal_complete = False
                            result.file_coverage_incomplete |= (
                                stored_scope.follow_files
                                and self.approved_max_files is not None
                                and stored_scope.max_files < self.approved_max_files
                            )
                            continue
                        requested_file_urls.add(canonical_link)
                        admitted_file_url = canonical_link
                        if self.acquisition_gateway is not None:
                            file_outcome = self.acquisition_gateway.acquire(
                                canonical_link,
                                run_id=str(run.id),
                                scope_id=str(stored_scope.id),
                                content_kind="document",
                            )
                            file_outcome = self._persist_acquisition_outcome(
                                file_outcome,
                                requested_url=canonical_link,
                                run_id=run.id,
                                scope_id=stored_scope.id,
                                content_kind="document",
                            )
                            if not file_outcome.accepted:
                                traversal_complete = False
                                result.file_failures.append(
                                    f"{canonical_link}: {file_outcome.classification}"
                                )
                                continue
                            admitted_file_url = canonicalize_tracked_url(
                                file_outcome.page.final_url or canonical_link
                            )
                            if not admitted_file_url or not is_file_url_in_scope(
                                stored_scope, admitted_file_url
                            ):
                                traversal_complete = False
                                result.file_coverage_incomplete = True
                                result.skipped_external_files += 1
                                continue
                        previous_file = existing_files.get(admitted_file_url)
                        previous_sha256 = (
                            previous_file.latest_sha256
                            if previous_file is not None
                            else ""
                        )
                        if not path_matches_prefixes(
                            urlsplit(admitted_file_url).path or "/",
                            stored_scope.allowed_page_prefixes,
                        ):
                            result.off_prefix_same_origin_files += 1
                        try:
                            pacer.wait_for_request("file")
                            tracked_file = self._track_file(
                                scope=stored_scope,
                                run=run,
                                page_id=tracked_page.id,
                                file_url=admitted_file_url,
                                page_url=canonical_page_url,
                                institution=institution or canonical_page_url,
                                download_files=download_files,
                                force_download=True,
                                capture_result=file_outcome.result
                                if self.acquisition_gateway is not None
                                else None,
                                attempt_id=(
                                    file_outcome.accepted_attempt.attempt_id
                                    if file_outcome.accepted_attempt
                                    else None
                                )
                                if self.acquisition_gateway is not None
                                else None,
                            )
                        except _ROLLBACK_REQUIRED_EXECUTION_ERRORS:
                            raise
                        except Exception as exc:  # pragma: no cover - live failure path
                            traversal_complete = False
                            result.file_failures.append(
                                f"{canonical_link}: {type(exc).__name__}: {exc}"
                            )
                            continue
                        result.files.append(tracked_file)
                        processed_file_urls.add(admitted_file_url)
                        if not archive_backed:
                            if previous_file is None:
                                result.new_files.append(admitted_file_url)
                            elif (
                                previous_sha256
                                and tracked_file.latest_sha256
                                and previous_sha256 != tracked_file.latest_sha256
                            ):
                                result.changed_files.append(admitted_file_url)
                        continue

                    if not is_page_url_in_scope(stored_scope, canonical_link):
                        result.skipped_external_pages += 1
                        continue
                    already_scheduled = canonical_link in queued_page_urls or canonical_link in processed_page_urls
                    if depth >= stored_scope.max_depth and (not archive_backed or not already_scheduled):
                        traversal_complete = False
                        if not already_scheduled and self.approved_max_depth is not None and depth < self.approved_max_depth:
                            if archive_backed:
                                depth_skipped_urls.add(canonical_link)
                            else:
                                result.page_coverage_incomplete = True
                        continue
                    if already_scheduled:
                        result.skipped_duplicate_pages += 1
                        continue
                    queued_pages.append(
                        (
                            sanitize_request_url(link) or link,
                            depth + 1,
                            tracked_page.id if tracked_page else None,
                        )
                    )
                    queued_page_urls.add(canonical_link)

            result.missing_pages = sorted(confirmed_missing_pages)
            if archive_receipt is not None:
                archived_pages: set[int] = set()
                current: list[PageSnapshot] = []
                past: list[PageSnapshot] = []
                for snapshot in self.storage.list_scope_page_snapshots(stored_scope.id):
                    if snapshot.run_id == archive_receipt["run_id"]:
                        archived_pages.add(snapshot.page_id)
                    if is_comparable_archive_snapshot(snapshot):
                        if snapshot.run_id == run.id:
                            current.append(snapshot)
                        elif snapshot.run_id < run.id:
                            past.append(snapshot)
                result.archive_coverage_note = archive_pagination_note(self.storage, stored_scope, current)
                comparison_scope = stored_scope.model_copy(update={"max_depth": self.approved_max_depth if self.approved_max_depth is not None else stored_scope.max_depth})
                complete_history = complete_archive_history(self.storage, comparison_scope, past, archived_pages, set(comparison_run_ids))
                required_pages = complete_history[-1] if complete_history else {
                    s.page_id: s for s in past if s.run_id == archive_receipt["run_id"]
                }
                current_pages = {s.page_id: s for s in current}
                result.page_coverage_incomplete |= bool(
                    depth_skipped_urls - _captured_directory_urls(self.storage, stored_scope, current)
                )
                result.page_coverage_incomplete |= len(align_archive_pages(self.storage, comparison_scope, current_pages, required_pages)) != len(required_pages)
                absence_basis = archive_absence_basis(self.storage, comparison_scope, current, past, archived_pages)
                file_changes = archive_file_changes(self.storage, stored_scope, current, past, absence_basis)
                result.new_files = sorted(file_changes.new)
                result.changed_files = sorted(file_changes.changed)
                result.missing_files = sorted(file_changes.missing)
            elif traversal_complete and not queued_pages:
                result.missing_pages = sorted(
                    url for url, page in existing_pages.items()
                    if page.is_active and url not in processed_page_urls
                )
                result.missing_files = sorted(
                    url for url, tracked_file in existing_files.items()
                    if tracked_file.is_active and url not in processed_file_urls
                )
            remaining_pages = bool(queued_pages)
            if archive_receipt is not None and queued_pages:
                captured_urls = _captured_directory_urls(self.storage, stored_scope, current)
                remaining_pages = any(
                    canonicalize_tracked_url(url) not in captured_urls for url, _, _ in queued_pages
                )
            updated_run = self.storage.update_crawl_run(
                run.id,
                status="completed",
                finished_at=datetime.now(timezone.utc),
                pages_seen=len(result.pages),
                files_seen=len(result.files),
                pages_changed=len(result.new_pages)
                + len(result.changed_pages)
                + len(result.missing_pages),
                files_changed=len(result.new_files)
                + len(result.changed_files)
                + len(result.missing_files),
            )
            return TreeCrawlResult(
                scope=stored_scope,
                run=updated_run,
                pages=result.pages,
                files=result.files,
                page_failures=result.page_failures,
                file_failures=result.file_failures,
                skipped_external_pages=result.skipped_external_pages,
                skipped_external_files=result.skipped_external_files,
                skipped_duplicate_pages=result.skipped_duplicate_pages,
                skipped_duplicate_files=result.skipped_duplicate_files,
                off_prefix_same_origin_files=result.off_prefix_same_origin_files,
                new_pages=result.new_pages,
                changed_pages=result.changed_pages,
                missing_pages=result.missing_pages,
                new_files=result.new_files,
                changed_files=result.changed_files,
                missing_files=result.missing_files,
                archive_coverage_note=result.archive_coverage_note,
                audit_only_pages=result.audit_only_pages,
                unobserved_failures=result.unobserved_failures,
                pages_queued=remaining_pages,
                page_coverage_incomplete=result.page_coverage_incomplete,
                file_coverage_incomplete=result.file_coverage_incomplete,
                tracking_only_pages=result.tracking_only_pages,
            )
        except _ROLLBACK_REQUIRED_EXECUTION_ERRORS:
            raise
        except Exception as exc:
            if not archive_backed:
                self.storage.update_crawl_run(
                    run.id,
                    status="failed",
                    finished_at=datetime.now(timezone.utc),
                    pages_seen=len(result.pages),
                    files_seen=len(result.files),
                    pages_changed=len(result.new_pages)
                    + len(result.changed_pages)
                    + len(result.missing_pages),
                    files_changed=len(result.new_files)
                    + len(result.changed_files)
                    + len(result.missing_files),
                    error_message=str(exc),
                )
            raise RuntimeError(
                f"Incremental tree crawl failed for scope {stored_scope.id}: {exc}"
            ) from exc

    def _track_file(
        self,
        *,
        scope: CrawlScope,
        run: CrawlRun,
        page_id: int,
        file_url: str,
        page_url: str,
        institution: str,
        download_files: bool,
        force_download: bool = False,
        capture_result: CaptureResult | None = None,
        attempt_id: str | None = None,
    ) -> TrackedFile:
        request_headers = resolve_request_headers(scope.fetch_config_json)
        latest_document_id = None
        latest_sha256 = ""
        tracked_local_path = ""
        legacy_started_at = datetime.now(timezone.utc)

        try:
            if download_files and self.document_processor is not None:
                if isinstance(self.acquisition_gateway, LegacyCrawlerGateway):
                    document = self.document_processor.process(
                        file_url,
                        site_id=scope.site_id,
                        institution=institution,
                        page_url=page_url,
                        force_download=force_download,
                    )
                elif self.acquisition_gateway is not None:
                    document = self._document_from_capture(
                        capture_result,
                        site_id=scope.site_id,
                        institution=institution,
                        page_url=page_url,
                        file_url=file_url,
                    )
                else:
                    document = self.document_processor.process(
                        file_url,
                        site_id=scope.site_id,
                        institution=institution,
                        page_url=page_url,
                        request_headers=request_headers,
                        force_download=force_download,
                    )
                persisted = self.storage.add_document(document)
                latest_document_id = persisted.id
                latest_sha256 = persisted.sha256
                tracked_local_path = str(
                    self.document_processor.materialize_tracked_view(
                        canonical_local_path=persisted.local_path,
                        page_url=page_url,
                        file_url=file_url,
                        sha256=persisted.sha256,
                        content_type=persisted.content_type,
                    )
                )
            if self.acquisition_gateway is None:
                attempt = legacy_document_runtime_attempt(
                    url=file_url,
                    run_id=run.id,
                    scope_id=scope.id,
                    fetch_mode=scope.fetch_mode,
                    started_at=legacy_started_at,
                    finished_at=datetime.now(timezone.utc),
                    classification="accepted",
                )
                attempt_id = self.storage.add_acquisition_attempt(attempt).attempt_id
        except Exception as exc:
            if self.acquisition_gateway is None:
                status_code = getattr(
                    getattr(exc, "response", None), "status_code", None
                )
                classification = (
                    "not_found"
                    if status_code in {404, 410}
                    else (
                        "timeout" if isinstance(exc, TimeoutError) else "executor_error"
                    )
                )
                self.storage.add_acquisition_attempt(
                    legacy_document_runtime_attempt(
                        url=file_url,
                        run_id=run.id,
                        scope_id=scope.id,
                        fetch_mode=scope.fetch_mode,
                        started_at=legacy_started_at,
                        finished_at=datetime.now(timezone.utc),
                        classification=classification,
                        error_message=str(exc),
                    )
                )
            raise

        tracked_file = self.storage.upsert_tracked_file(
            scope_id=scope.id,
            canonical_url=file_url,
            run_id=run.id,
            latest_document_id=latest_document_id,
            latest_sha256=latest_sha256,
        )
        self.storage.add_file_observation(
            FileObservation(
                scope_id=scope.id,
                run_id=run.id,
                attempt_id=attempt_id,
                page_id=page_id,
                file_id=tracked_file.id,
                document_id=latest_document_id,
                discovered_url=file_url,
                download_url=file_url,
                tracked_local_path=tracked_local_path,
            )
        )
        return tracked_file

    def _persist_acquisition_outcome(
        self,
        outcome: AcquisitionOutcome,
        *,
        requested_url: str,
        run_id: int,
        scope_id: int,
        content_kind: str,
    ) -> AcquisitionOutcome:
        if outcome.accepted and not outcome.attempt_records:
            now = datetime.now(timezone.utc)
            identity = json.dumps(
                {
                    "mode": "legacy_compatibility",
                    "run_id": run_id,
                    "scope_id": scope_id,
                    "url": requested_url,
                    "content_kind": content_kind,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            attempt_id = hashlib.sha256(identity.encode()).hexdigest()
            attempt = AcquisitionAttempt(
                attempt_id=attempt_id,
                request_id=attempt_id,
                scope_id=scope_id,
                run_id=run_id,
                position=0,
                content_kind=content_kind,
                executor_id="legacy_external_gateway",
                executor_version="legacy-compatibility",
                requested_url=requested_url,
                final_url=outcome.page.final_url if outcome.page else None,
                requested_at=now,
                started_at=now,
                finished_at=now,
                classification="accepted",
                accepted=True,
                reason="accepted",
                validation={"decision": "accepted"},
                authority_mode="legacy_compatibility",
            )
            outcome = AcquisitionOutcome(
                outcome.request,
                outcome.result,
                outcome.page,
                outcome.classification,
                outcome.attempts,
                outcome.coverage_complete,
                (attempt,),
                ((),),
            )
        for index, attempt in enumerate(outcome.attempt_records):
            self.storage.add_acquisition_attempt(attempt)
            inline = (
                outcome.attempt_inline_artifacts[index]
                if index < len(outcome.attempt_inline_artifacts)
                else ()
            )
            self.storage.admit_inline_acquisition_artifacts(attempt.attempt_id, inline)
        return outcome

    def _document_from_capture(
        self,
        capture_result: CaptureResult | None,
        *,
        site_id: int,
        institution: str,
        page_url: str,
        file_url: str,
    ) -> Document:
        content = capture_result.content if capture_result is not None else None
        if content is None or content.text is None:
            raise ValueError(
                "governed document content must contain parent-readable text"
            )
        metadata = content.metadata
        if (
            metadata.get("representation") != "base64"
            or metadata.get("sha256_scope") != "decoded-bytes"
            or content.sha256 is None
        ):
            raise ValueError(
                "governed document content must declare base64 decoded-byte integrity"
            )
        try:
            payload = base64.b64decode(content.text, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("invalid governed document base64 representation") from exc
        sha256 = hashlib.sha256(payload).hexdigest()
        if content.sha256 != sha256:
            raise ValueError("governed document content sha256 mismatch")

        filename = os.path.basename(urlsplit(file_url).path) or "document"
        local_path = self.document_processor._build_blob_path(
            filename, sha256, content.media_type
        )
        self._publish_governed_blob(local_path, payload, sha256, storage=self.storage)
        self.storage.upsert_blob(
            sha256=sha256,
            canonical_path=str(local_path),
            file_size=len(payload),
            content_type=content.media_type,
        )
        suffix = local_path.suffix
        return Document(
            site_id=site_id,
            title=filename,
            url=file_url,
            download_url=file_url,
            institution=institution,
            page_url=page_url,
            downloaded_at=datetime.now(timezone.utc),
            local_path=str(local_path),
            doc_type=suffix.lower().lstrip("."),
            sha256=sha256,
            file_size=len(payload),
            content_type=content.media_type,
            content_md_status="pending",
        )

    @staticmethod
    def _publish_governed_blob(
        local_path: Path, payload: bytes, sha256: str, *, storage=None
    ) -> bool:
        def validate_existing() -> None:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(local_path, flags)
            except OSError as exc:
                raise ValueError(
                    "canonical governed document path is not trustworthy"
                ) from exc
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError(
                        "canonical governed document path is not trustworthy"
                    )
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    existing = stream.read()
                if (
                    existing != payload
                    or hashlib.sha256(existing).hexdigest() != sha256
                ):
                    raise ValueError(
                        "canonical governed document path is not trustworthy"
                    )
            finally:
                os.close(fd)

        if storage is None:
            local_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            storage.ensure_execution_artifact_directory(
                local_path.parent,
                cleanup_root=local_path.parents[2],
            )
        if local_path.exists() or local_path.is_symlink():
            validate_existing()
            return False

        fd, temp_name = tempfile.mkstemp(
            prefix=f".{local_path.name}.", dir=local_path.parent
        )
        temp_path = Path(temp_name)
        failure_active = False
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if hashlib.sha256(temp_path.read_bytes()).hexdigest() != sha256:
                raise ValueError("temporary governed document digest mismatch")
            created = publish_execution_file(
                temp_path,
                local_path,
                storage=storage,
                cleanup_root=local_path.parents[2],
                allow_copy_fallback=False,
                link_function=lambda source, target: os.link(
                    source, target, follow_symlinks=False
                ),
            )
            if not created:
                validate_existing()
            else:
                return True
        except BaseException:
            failure_active = True
            raise
        finally:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
            except BaseException:
                if not failure_active:
                    raise
        return False
