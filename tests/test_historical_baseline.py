from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from threading import Barrier

from jsonschema import Draft202012Validator, FormatChecker
import pytest
from typer.testing import CliRunner

from web_listening.blocks.document_manifest import build_web_listening_manifest_v1
from web_listening.blocks.historical_baseline import (
    HistoricalBaselineArchive,
    import_historical_baseline,
    preview_historical_baseline,
)
from web_listening.blocks.monitor_scope_planner import load_monitor_scope_plan
from web_listening.blocks.storage import Storage
from web_listening.cli import app
from web_listening.models import CrawlRun, CrawlScope, PageSnapshot, Site


FIXTURES = Path(__file__).parent / "fixtures" / "historical_baseline"


def _write_archive(root, change):
    path = root / "archive-a.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    change(payload)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("alter", "code"),
    [
        (lambda manifest: manifest.update(scope_fingerprint="a" * 64), "scope.mismatch"),
        (lambda manifest: manifest["pages"].pop(), "coverage.page_missing"),
        (lambda manifest: (manifest["pages"].pop(), manifest["coverage"]["expected_page_urls"].pop()),
         "coverage.linked_page_missing"),
        (lambda manifest: manifest["pages"][1].update(sha256="0" * 64), "page.sha256_mismatch"),
        (lambda manifest: manifest["pages"][1].update(path="lost-file.html"), "page.unreadable"),
        (lambda manifest: manifest["pages"][1].update(original_url="https://example.com/other-section"),
         "page.outside_coverage"),
        (lambda manifest: manifest["pages"][1].update(observed_at="2026-11-10T14:30:00"),
         "archive.invalid"),
    ],
)
def test_rejected_archive_does_not_open_database(tmp_path, alter, code):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    archive = _write_archive(samples, alter)
    scope = samples / "scope.yaml"
    db = tmp_path / "state.db"

    preview = preview_historical_baseline(scope_path=scope, archive_path=archive)
    result = import_historical_baseline(scope_path=scope, archive_path=archive, db_path=db)
    assert result == preview
    assert result["status"] == "rejected"
    assert result["target_requests"] == result["new_discoveries"] == 0
    assert code in {item["code"] for item in result["diagnostics"]}
    assert all(item["message"] and item["field"] for item in result["diagnostics"])
    assert not db.exists()


def test_inventory_must_cover_linked_page_with_fragment(tmp_path):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    original = samples / "a.html"
    body = original.read_bytes().replace(b'<a rel="next" href="?page=2">', b'<a href="?page=2#reports">')
    original.write_bytes(body)
    archive = _write_archive(samples, lambda descriptor: (
        descriptor["coverage"]["expected_page_urls"].pop(),
        descriptor["pages"].pop(),
        descriptor["pages"][0].update(sha256=hashlib.sha256(body).hexdigest()),
    ))
    result = preview_historical_baseline(scope_path=samples / "scope.yaml", archive_path=archive)
    assert result["status"] == "rejected"
    assert result["diagnostics"][0]["code"] == "coverage.linked_page_missing"


def test_import_preserves_original_bytes_and_unknown_http_status(tmp_path):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    original = samples / "a.html"
    body = original.read_bytes().replace(b"Insurance AI Survey", b"Insurance AI Survey \x96 2026")
    original.write_bytes(body)
    archive = _write_archive(samples, lambda descriptor: descriptor["pages"][0].update(
        sha256=hashlib.sha256(body).hexdigest(), encoding="windows-1252",
    ))
    db = tmp_path / "state.db"
    result = import_historical_baseline(scope_path=samples / "scope.yaml", archive_path=archive, db_path=db)
    assert result["status"] == "imported"
    receipt = result["baseline"]
    with closing(Storage(db)) as storage:
        first, _ = storage.list_page_snapshots_for_run(receipt["scope_id"], receipt["run_id"])
        assert first.status_code is None
        assert "Insurance AI Survey – 2026" in first.raw_html
        assert storage.get_historical_page_bytes(first.id) == body


def test_actual_hash_does_not_admit_a_verification_page(tmp_path):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    body = b"""<!doctype html><html><head><title>Just a moment...</title></head>
<body><h1>Performing security verification</h1><p>Please verify you are human to continue.</p></body></html>
"""
    (samples / "page-2.html").write_bytes(body)
    archive = _write_archive(samples, lambda descriptor: descriptor["pages"][1].update(
        sha256=hashlib.sha256(body).hexdigest(),
    ))
    scope = samples / "scope.yaml"
    db = tmp_path / "state.db"
    preview = preview_historical_baseline(scope_path=scope, archive_path=archive)
    imported = import_historical_baseline(scope_path=scope, archive_path=archive, db_path=db)
    assert imported == preview
    assert imported["status"] == "rejected"
    diagnostic, = imported["diagnostics"]
    assert diagnostic["code"] == "page.blocked"
    assert diagnostic["url"].endswith("?page=2")
    assert not db.exists()


def test_archive_schema_and_cli_parser():
    validator = Draft202012Validator(HistoricalBaselineArchive.model_json_schema(), format_checker=FormatChecker())
    validator.validate(json.loads((FIXTURES / "archive-a.json").read_text(encoding="utf-8")))
    result = CliRunner().invoke(app, ["import-historical-baseline", "--json"])
    assert result.exit_code == 2
    envelope = json.loads(result.stdout)
    assert envelope["schema_version"] == "historical-baseline-result.v1"
    assert envelope["status"] == "rejected"
    assert envelope["diagnostics"][0]["code"] == "parser.invalid"


def test_migration_keeps_existing_baseline_and_run_export(tmp_path):
    scope_path = FIXTURES / "scope.yaml"
    archive_path = FIXTURES / "archive-a.json"
    plan = load_monitor_scope_plan(scope_path)
    db = tmp_path / "older.db"
    with closing(Storage(db)) as storage:
        site = storage.add_site(Site(url=plan.seed_url, name="Site with prior history"))
        scope = storage.add_crawl_scope(CrawlScope(
            site_id=site.id, seed_url=plan.seed_url, allowed_origin="https://example.com",
            allowed_page_prefixes=plan.allowed_page_prefixes,
            allowed_file_prefixes=plan.allowed_file_prefixes,
        ))
        run = storage.add_crawl_run(CrawlRun(scope_id=scope.id, status="completed"))
        page = storage.upsert_tracked_page(scope_id=scope.id, canonical_url=plan.seed_url, depth=0, run_id=run.id)
        attempt = storage.add_legacy_compatibility_attempt(scope_id=scope.id, run_id=run.id, identity=plan.seed_url)
        target = "https://example.com/reports/an-older-report"
        archived = storage.add_page_snapshot(PageSnapshot(
            scope_id=scope.id, page_id=page.id, run_id=run.id,
            attempt_id=attempt.attempt_id, content_hash="legacy", final_url=plan.seed_url,
            links=[target],
        ))
        storage.update_crawl_scope(scope.model_copy(update={"is_initialized": True, "baseline_run_id": run.id}))
        original_export = build_web_listening_manifest_v1(scope_path, storage=storage, run_id=run.id)
        storage.conn.executescript("""
            DROP TABLE historical_baseline_pages;
            DROP TABLE historical_baseline_imports;
            ALTER TABLE page_snapshots DROP COLUMN directory_entries;
        """)

    rejected = import_historical_baseline(scope_path=scope_path, archive_path=archive_path, db_path=db)
    assert rejected["status"] == "rejected"
    assert rejected["scope_id"] == scope.id
    assert rejected["baseline_run_id"] == run.id
    assert rejected["diagnostics"][0]["code"] == "scope.history_exists"
    assert "separate unused tracking database" in rejected["diagnostics"][0]["message"]
    with closing(Storage(db)) as storage:
        replay = build_web_listening_manifest_v1(scope_path, storage=storage, run_id=run.id)
        assert storage.get_crawl_scope(scope.id).baseline_run_id == run.id
        assert storage.list_page_snapshots_for_run(scope.id, run.id) == [archived]
        assert storage.get_historical_baseline(scope.id) is None
        assert replay["extensions"] == original_export["extensions"]
        assert replay["discovered_items"] == original_export["discovered_items"]


def test_an_import_failure_rolls_back_baseline_pages_and_lineage(tmp_path, monkeypatch):
    paths = {"scope_path": FIXTURES / "scope.yaml", "archive_path": FIXTURES / "archive-a.json"}
    db = tmp_path / "state.db"
    save = Storage.save_historical_baseline

    def fail_after_saving(storage, *args, **kwargs):
        save(storage, *args, **kwargs)
        raise sqlite3.OperationalError("simulated write failure")

    with monkeypatch.context() as patch:
        patch.setattr(Storage, "save_historical_baseline", fail_after_saving)
        rejected = import_historical_baseline(**paths, db_path=db)
        assert rejected["diagnostics"][0]["code"] == "storage.unavailable"
    with closing(Storage(db)) as storage:
        assert storage.list_sites(active_only=False) == []
        for table in ("crawl_scopes", "crawl_runs", "tracked_pages", "page_snapshots",
                      "acquisition_attempts", "historical_baseline_pages", "historical_baseline_imports"):
            assert storage.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert import_historical_baseline(**paths, db_path=db)["status"] == "imported"


@pytest.mark.parametrize("same_archive", [True, False])
def test_concurrent_import_has_one_winner(tmp_path, same_archive):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    first = samples / "archive-a.json"
    if same_archive:
        second = first
    else:
        second = samples / "archive-alternative.json"
        payload = json.loads(first.read_text(encoding="utf-8"))
        payload["archive_source"] = "Independent candidate archive"
        second.write_text(json.dumps(payload), encoding="utf-8")
    db = tmp_path / "state.db"
    barrier = Barrier(2)

    def load(path):
        barrier.wait(timeout=10)
        return import_historical_baseline(scope_path=samples / "scope.yaml", archive_path=path, db_path=db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(load, (first, second)))

    assert sorted(result["status"] for result in results) == (
        ["already_imported", "imported"] if same_archive else ["imported", "rejected"]
    ), results
    receipt = next(result["baseline"] for result in results if result["status"] == "imported")
    if same_archive:
        assert all(result["baseline"] == receipt for result in results)
    else:
        refused = next(result for result in results if result["status"] == "rejected")
        assert refused["diagnostics"][0]["code"] == "scope.history_exists"
    with closing(Storage(db)) as storage:
        assert len(storage.list_crawl_scopes()) == 1
        assert len(storage.list_scope_page_snapshots(receipt["scope_id"])) == 2
        assert storage.get_historical_baseline(receipt["scope_id"]) == receipt


@pytest.mark.parametrize("declared_page", [None, 2, 3])
def test_archive_checks_observed_pagination_query(tmp_path, declared_page):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    original = samples / "page-2.html"
    href = (
        f"?page={declared_page}"
        if declared_page is not None
        else "/research/topics/artificial-intelligence-res-report-list/"
    )
    changed = original.read_bytes().replace(
        b"</title>", f'</title><link rel="canonical" href="{href}">'.encode(),
    )
    original.write_bytes(changed)
    archive = _write_archive(samples, lambda descriptor: descriptor["pages"][1].update(
        sha256=hashlib.sha256(changed).hexdigest(),
    ))
    db = tmp_path / "state.db"
    result = import_historical_baseline(scope_path=samples / "scope.yaml", archive_path=archive, db_path=db)
    if declared_page == 3:
        assert result["status"] == "rejected"
        diagnostic, = result["diagnostics"]
        assert diagnostic["code"] == "page.canonical_mismatch"
        assert diagnostic["url"].endswith("?page=2")
        assert not db.exists()
    else:
        assert result["status"] == "imported"


@pytest.mark.parametrize(
    ("title", "heading", "expected"),
    [
        ("404 - Page not found", "404 - Page not found", "rejected"),
        ("404 | Example Research", "Page Not Found", "rejected"),
        ("410", "Gone", "rejected"),
        ("HTTP Error 503 — Example Research", "Service Unavailable", "rejected"),
        ("404 | Example Research", "Research reports", "imported"),
        ("Scheduled Maintenance | Example Research", "Scheduled Maintenance", "rejected"),
        ("scheduled maintenance", "Scheduled maintenance.", "rejected"),
        ("Scheduled Maintenance | Example Research", "Research reports", "imported"),
        ("Scheduled Maintenance: Research Overview", "Scheduled Maintenance: Research Overview", "imported"),
        ("Research reports", "Research reports", "imported"),
    ],
)
def test_archive_distinguishes_error_document_from_empty_directory(tmp_path, title, heading, expected):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    page = samples / "page-2.html"
    changed = (
        f"<!doctype html><html><head><title>{title}</title></head>"
        f"<body><main><h1>{heading}</h1><p>There are no reports to show. "
        "Our scheduled maintenance calendar is available separately.</p></main></body></html>"
    ).encode()
    page.write_bytes(changed)
    archive = _write_archive(samples, lambda descriptor: descriptor["pages"][1].update(
        sha256=hashlib.sha256(changed).hexdigest(),
    ))
    db = tmp_path / "state.db"
    result = import_historical_baseline(scope_path=samples / "scope.yaml", archive_path=archive, db_path=db)
    assert result["status"] == expected
    if expected == "rejected":
        diagnostic, = result["diagnostics"]
        assert diagnostic["code"] == "page.error_document"
        assert diagnostic["url"].endswith("?page=2")
        assert not db.exists()
    else:
        assert len(result["baseline"]["pages"]) == 2


@pytest.mark.parametrize(("href", "rejected"), [("?page=2", True), ("?page=2#next", True), ("#disabled", False), ("", False)])
def test_archive_distinguishes_explicit_self_pagination_from_fragment_controls(tmp_path, href, rejected):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    seed = samples / "a.html"
    page_two = samples / "page-2.html"
    if rejected:
        data = seed.read_bytes().replace(b'href="?page=2"', f'href="{href}"'.encode())
    else:
        control = f'<a rel="next" href="{href}">Unavailable</a>'.encode()
        data = page_two.read_bytes().replace(b"</main>", control + b"</main>")
    page_two.write_bytes(data)
    archive = _write_archive(samples, lambda descriptor: descriptor["pages"][1].update(
        sha256=hashlib.sha256(data).hexdigest(),
    ))
    scope = samples / "scope.yaml"
    db = tmp_path / "state.db"
    preview = preview_historical_baseline(scope_path=scope, archive_path=archive)
    result = import_historical_baseline(scope_path=scope, archive_path=archive, db_path=db)
    if rejected:
        assert result == preview
        diagnostic, = result["diagnostics"]
        assert diagnostic["code"] == "page.pagination_self_link"
        assert diagnostic["url"].endswith("?page=2")
        assert not db.exists()
    else:
        assert preview["status"] == "ready"
        assert result["status"] == "imported"


@pytest.mark.parametrize("scope_id", ["[]", "{}", "true", "1.5", "0", "-1", "unusable"])
def test_archive_scope_id_rejection_is_structured(tmp_path, scope_id):
    scope = tmp_path / "scope.yaml"
    auth = (FIXTURES / "scope.yaml").read_text(encoding="utf-8")
    scope.write_text(f"{auth.rstrip()}\nscope_id: {scope_id}\n", encoding="utf-8")
    archive = FIXTURES / "archive-a.json"
    db = tmp_path / "state.db"
    preview = preview_historical_baseline(scope_path=scope, archive_path=archive)
    result = import_historical_baseline(scope_path=scope, archive_path=archive, db_path=db)
    assert result == preview
    cli = CliRunner().invoke(app, ["preview-historical-baseline", "--scope-path", str(scope), "--archive-path", str(archive), "--json"])
    assert cli.exit_code == 2
    assert json.loads(cli.stdout) == result
    diagnostic, = result["diagnostics"]
    assert result["status"] == "rejected"
    assert diagnostic["code"] == "scope.invalid"
    assert "scope_id must be a positive integer or blank" in diagnostic["message"]
    assert not db.exists()


@pytest.mark.parametrize("scope_id", ["null", "''", "' 2 '", "2"])
def test_archive_scope_id_accepts_supported_scalar_forms(tmp_path, scope_id):
    scope = tmp_path / "scope.yaml"
    auth = (FIXTURES / "scope.yaml").read_text(encoding="utf-8")
    scope.write_text(f"{auth.rstrip()}\nscope_id: {scope_id}\n", encoding="utf-8")
    assert preview_historical_baseline(
        scope_path=scope, archive_path=FIXTURES / "archive-a.json",
    )["status"] == "ready"



def test_archive_head_pagination_uses_document_base_and_requires_its_target(tmp_path):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    page = samples / "a.html"
    body = page.read_bytes().replace(
        b"</head>",
        (
            b'<base href="/research/topics/">'
            b'<link rel="canonical" href="artificial-intelligence-res-report-list/">'
            b'<link rel="next" href="artificial-intelligence-res-report-list/?page=2"></head>'
        ),
    ).replace(b'<p><a rel="next" href="?page=2">Next page</a></p>', b"")
    page.write_bytes(body)
    archive = _write_archive(samples, lambda descriptor: descriptor["pages"][0].update(
        sha256=hashlib.sha256(body).hexdigest(),
    ))
    scope = samples / "scope.yaml"
    preview = preview_historical_baseline(scope_path=scope, archive_path=archive)
    assert preview["status"] == "ready", preview
    expected = preview["coverage"]["expected_page_urls"]
    assert expected[1] == f"{expected[0]}?page=2"
    assert preview["pages"][0]["original_url"] == expected[0]

    _write_archive(samples, lambda descriptor: (
        descriptor["coverage"]["expected_page_urls"].pop(), descriptor["pages"].pop(),
    ))
    incomplete = preview_historical_baseline(scope_path=scope, archive_path=archive)
    assert incomplete["status"] == "rejected"
    diagnostic, = incomplete["diagnostics"]
    assert (diagnostic["code"], diagnostic["url"]) == (
        "coverage.linked_page_missing", expected[1].replace("/?", "?"),
    )



@pytest.mark.parametrize("second_path", ["a.html", "./a.html", "separate-second.html"])
def test_archive_requires_separate_original_paths_without_deduplicating_bytes(tmp_path, second_path):
    samples = tmp_path / "sample"
    shutil.copytree(FIXTURES, samples)
    body = (samples / "a.html").read_bytes().replace(b'rel="next" href="?page=2"', b'href="?page=2"')
    (samples / "a.html").write_bytes(body)
    (samples / "separate-second.html").write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()

    def describe(descriptor):
        descriptor["pages"][0]["sha256"] = digest
        descriptor["pages"][1].update(path=second_path, sha256=digest)

    archive = _write_archive(samples, describe)
    scope = samples / "scope.yaml"
    db = tmp_path / "state.db"
    preview = preview_historical_baseline(scope_path=scope, archive_path=archive)
    receipt = import_historical_baseline(scope_path=scope, archive_path=archive, db_path=db)
    if second_path != "separate-second.html":
        assert receipt == preview and preview["status"] == "rejected"
        diagnostic, = preview["diagnostics"]
        assert diagnostic["code"] == "page.duplicate_path"
        assert diagnostic["field"] == "pages.1.path" and diagnostic["url"].endswith("?page=2")
        assert "separately saved original file" in diagnostic["message"] and "pages.0.path" in diagnostic["message"]
        assert not db.exists()
    else:
        assert preview["status"] == "ready" and receipt["status"] == "imported"
        pages = receipt["baseline"]["pages"]
        assert [page["raw_sha256"] for page in pages] == [digest, digest]
        assert pages[0]["snapshot_id"] != pages[1]["snapshot_id"]
        with closing(Storage(db)) as storage:
            assert [storage.get_historical_page_bytes(page["snapshot_id"]) for page in pages] == [body, body]
