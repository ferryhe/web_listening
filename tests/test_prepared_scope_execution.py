from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from web_listening.api.app import create_app
from web_listening.api import routes
from web_listening.blocks.access_gateway import (
    AccessGateway,
    AccessGatewayBudgetError,
    AccessGatewayConfig,
    AccessGatewayOriginError,
    AccessGatewayRedirectError,
    AccessGatewayTransportError,
)
from web_listening.blocks.acquisition_gateway import GovernedAcquisitionGateway
from web_listening.blocks.governed_read import (
    AccessRejectedError,
    GovernedReadGateway,
    governed_read_failure_payload,
)
from web_listening.blocks.monitor_scope_planner import (
    MonitorScopePlan,
    compute_scope_fingerprint,
    render_yaml_text,
)
from web_listening.blocks.site_diagnostic import (
    BodyFailure,
    RawHttpResponse,
    normalize_http_url,
)
from web_listening.blocks.storage import (
    ExecutionArtifactOwnershipError,
    Storage,
)
from web_listening.blocks.tree_crawler import TreeCrawler
from web_listening.cli import app as cli_app
from web_listening.contracts import CaptureContent, CaptureResult
from web_listening.contracts.site_diagnostic import DiagnosticIdentity, canonical_sha256
from web_listening.mcp.tools import (
    web_listening_bootstrap_scope,
)
from web_listening.models import CrawlScope, Job, Site
import web_listening.blocks.staged_workflow as staged_workflow
import web_listening.blocks.tree_bootstrap_workflow as tree_bootstrap_workflow


def _scope_plan(
    *, seed_url: str = "https://example.com/", max_pages: int = 2
) -> MonitorScopePlan:
    return MonitorScopePlan(
        scope_fingerprint="scope-fingerprint",
        site_key="demo",
        display_name="Demo",
        catalog="dev",
        generated_at="2026-08-21T00:00:00Z",
        selection_review_status="approved",
        selection_mode="manual",
        business_goal="Track governed content.",
        seed_url=seed_url,
        homepage_url=seed_url,
        fetch_mode="http",
        fetch_config_json={},
        tree_strategy="selected_scope",
        tree_budget_profile="selected_scope_default",
        file_scope_mode="site_root",
        allowed_page_prefixes=["/"],
        allowed_file_prefixes=["/"],
        scope_id=1,
        max_depth=0,
        max_pages=max_pages,
        max_files=0,
    )


def _write_authority(tmp_path: Path, plan: MonitorScopePlan) -> tuple[Path, Path]:
    scope_path = tmp_path / "scope.yaml"
    profile_path = tmp_path / "profile.yaml"
    scope_path.write_text(render_yaml_text(plan), encoding="utf-8")
    profile_path.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    return scope_path, profile_path


class _Transport:
    def __init__(self, responses: dict[str, object]):
        self.responses = responses
        self.requests: list[str] = []

    def request(
        self,
        url: str,
        *,
        user_agent: str,
        identity_sha256: str,
    ) -> RawHttpResponse:
        del user_agent, identity_sha256
        self.requests.append(url)
        response = self.responses[url]
        if isinstance(response, BaseException):
            raise response
        status, body, headers = response
        return RawHttpResponse(status, headers, [body])


def _governed_gateway(
    transport: _Transport,
    *,
    budget_limit: int = 8,
    max_body_bytes: int = 1024 * 1024,
    site_url: str = "https://example.com/",
) -> GovernedAcquisitionGateway:
    visible_identity = {
        "identity_id": "prepared-scope-test",
        "product_token": "web-listening-bot",
        "user_agent": "web-listening-bot/2.0",
    }
    identity = DiagnosticIdentity(
        **visible_identity,
        identity_sha256=canonical_sha256(visible_identity),
    )
    reader = GovernedReadGateway(
        AccessGateway(
            AccessGatewayConfig(
                identity=identity,
                allowed_origins=frozenset(
                    {
                        normalize_http_url(site_url)[1],
                        normalize_http_url("https://changed.example/")[1],
                    }
                ),
                diagnostic_artifact_sha256="a" * 64,
                pacing_interval=timedelta(0),
                budget_limit=budget_limit,
            ),
            transport=transport,
        ),
        max_body_bytes=max_body_bytes,
    )
    step = {
        "position": 0,
        "executor_id": "web_http",
        "executor_version": "2.0.0",
        "recipe_id": "sealed-http",
        "script_sha256": "b" * 64,
        "config": {},
        "limits": {},
    }
    compiled = SimpleNamespace(
        mode="governed",
        steps=(step,),
        acquisition_fingerprint="c" * 64,
        scope_fingerprint="scope-fingerprint",
        profile_id="sealed-profile",
        site_key="demo",
        site_skill_id="demo-skill",
        site_skill_version="1.0.0",
        site_skill_package_sha256="d" * 64,
        scope_budgets={"max_depth": 0, "max_pages": 2, "max_files": 0},
        quality_gates={
            "min_words": 0,
            "min_links": 0,
            "min_document_links": 0,
            "blocked_markers": (),
        },
    )

    class Registry:
        executors = {}

        @staticmethod
        def execute(request):
            response = reader.read(str(request.url))
            lineage = {
                field: getattr(request, field)
                for field in (
                    "request_id",
                    "site_key",
                    "site_skill_id",
                    "site_skill_version",
                    "site_skill_digest",
                    "recipe_id",
                    "run_id",
                    "scope_id",
                    "executor_id",
                )
            }
            now = datetime.now(timezone.utc)
            return CaptureResult(
                **lineage,
                state="succeeded",
                started_at=now,
                finished_at=now,
                final_url=response.final_url,
                status_code=response.status_code,
                content=CaptureContent(
                    media_type=response.content_type or "text/html",
                    text=response.body.decode("utf-8", errors="replace"),
                    sha256=response.sha256,
                ),
                metadata={"access_decision_id": response.access_decision.decision_id},
            )

    return GovernedAcquisitionGateway(compiled, Registry())


def _empty_database(path: Path) -> bytes:
    storage = Storage(path)
    storage.close()
    return path.read_bytes()


def _track_storage_construction(monkeypatch) -> list[Path]:
    opened: list[Path] = []
    original_init = Storage.__init__

    def tracked_init(self, db_path):
        opened.append(Path(db_path))
        original_init(self, db_path)

    monkeypatch.setattr(Storage, "__init__", tracked_init)
    return opened


@pytest.mark.parametrize(
    "robots_response",
    [
        (401, b"", {}),
        (403, b"", {}),
        (
            200,
            b"User-agent: *\nDisallow: /\n",
            {"content-type": "text/plain; charset=utf-8"},
        ),
        TimeoutError("offline robots timeout"),
    ],
)
def test_staged_initial_robots_rejection_precedes_every_write(
    tmp_path: Path,
    monkeypatch,
    robots_response: object,
) -> None:
    plan = _scope_plan()
    scope_path, profile_path = _write_authority(tmp_path, plan)
    db_path = tmp_path / "state.db"
    before = _empty_database(db_path)
    storage_opens = _track_storage_construction(monkeypatch)
    report_path = tmp_path / "report.md"
    downloads_path = tmp_path / "downloads"
    transport = _Transport({"https://example.com/robots.txt": robots_response})
    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(staged_workflow.settings, "downloads_dir", downloads_path)
    monkeypatch.setattr(
        staged_workflow,
        "_compile_acquisition_gateway",
        lambda *a, **k: _governed_gateway(transport),
    )

    with pytest.raises(AccessRejectedError):
        staged_workflow.bootstrap_scope(
            scope_path=scope_path,
            acquisition_profile_path=profile_path,
            report_path=report_path,
        )

    assert transport.requests == ["https://example.com/robots.txt"]
    assert storage_opens == []
    assert db_path.read_bytes() == before
    assert not report_path.exists()
    assert not downloads_path.exists()


def test_staged_reuses_admitted_seed_response_without_second_target_request(
    tmp_path: Path,
    monkeypatch,
) -> None:
    plan = _scope_plan(max_pages=1)
    scope_path, profile_path = _write_authority(tmp_path, plan)
    db_path = tmp_path / "state.db"
    transport = _Transport(
        {
            "https://example.com/robots.txt": (404, b"", {}),
            "https://example.com/": (
                200,
                b"<html><body><main>admitted once</main></body></html>",
                {"content-type": "text/html"},
            ),
        }
    )
    gateway = _governed_gateway(transport)
    observed_db_state: list[bool] = []
    original_acquire = gateway.acquire

    def acquire_before_storage(*args, **kwargs):
        observed_db_state.append(db_path.exists())
        return original_acquire(*args, **kwargs)

    monkeypatch.setattr(gateway, "acquire", acquire_before_storage)
    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(
        staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: gateway
    )

    staged_workflow.bootstrap_scope(
        scope_path=scope_path,
        acquisition_profile_path=profile_path,
        report_path=tmp_path / "report.md",
    )

    assert observed_db_state == [False]
    assert transport.requests.count("https://example.com/") == 1


def test_bootstrap_and_run_reuse_exact_ordered_tracking_query_seed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    seed_url = "https://example.com/public?b=2&utm_source=review&a=1"
    sanitized_url = "https://example.com/public?a=1&b=2"
    plan = replace(
        _scope_plan(seed_url=seed_url, max_pages=1),
        max_depth=0,
        max_files=0,
    )
    plan = replace(
        plan,
        scope_fingerprint=compute_scope_fingerprint(
            seed_url=plan.seed_url,
            allowed_page_prefixes=plan.allowed_page_prefixes,
            allowed_file_prefixes=plan.allowed_file_prefixes,
            fetch_mode=plan.fetch_mode,
        ),
    )
    scope_path, profile_path = _write_authority(tmp_path, plan)
    db_path = tmp_path / "query-seed.db"
    transport = _Transport(
        {
            "https://example.com/robots.txt": (404, b"", {}),
            seed_url: (
                200,
                b"<html><main>exact admitted seed</main></html>",
                {"content-type": "text/html"},
            ),
        }
    )
    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        staged_workflow,
        "_compile_acquisition_gateway",
        lambda *args, **kwargs: _governed_gateway(transport),
    )

    bootstrap = staged_workflow.bootstrap_scope(
        scope_path=scope_path,
        acquisition_profile_path=profile_path,
        report_path=tmp_path / "bootstrap.md",
    )
    assert bootstrap.results[0].status == "completed"
    staged_workflow.run_scope(
        scope_path=scope_path,
        acquisition_profile_path=profile_path,
        report_path=tmp_path / "run.md",
    )

    assert transport.requests.count(seed_url) == 2
    assert sanitized_url not in transport.requests


def test_scope_cli_replays_directory_entries_by_run(tmp_path: Path, monkeypatch) -> None:
    parent = "https://example.com/directory"
    other_parent = f"{parent}/second"
    report = "https://example.com/reports/greater-china"
    bulletin = "https://example.com/reports/intelligence-bulletin"
    fixtures = Path(__file__).parent / "fixtures"
    a = (fixtures / "directory_entries_a.html").read_text(encoding="utf-8")
    b = (fixtures / "directory_entries_b.html").read_text(encoding="utf-8")
    other_link = '<p><a href="/directory/second">Other directory</a></p>'
    plan = replace(_scope_plan(seed_url=parent), allowed_page_prefixes=["/directory"], max_depth=1)
    plan = replace(
        plan,
        scope_fingerprint=compute_scope_fingerprint(
            seed_url=plan.seed_url,
            allowed_page_prefixes=plan.allowed_page_prefixes,
            allowed_file_prefixes=plan.allowed_file_prefixes,
            fetch_mode=plan.fetch_mode,
        ),
    )
    scope_path, profile_path = _write_authority(tmp_path, plan)
    db_path = tmp_path / "state.db"

    def html_response(html):
        return 200, html.encode(), {"content-type": "text/html"}

    transport = _Transport(
        {
            "https://example.com/robots.txt": (404, b"", {}),
            other_parent: html_response(
                '<main><h1>Other directory</h1><a href="/reports/greater-china">'
                'AI Impact on Insurance Industries in Greater China</a></main>'
            ),
        }
    )
    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        staged_workflow,
        "_compile_acquisition_gateway",
        lambda *args, **kwargs: _governed_gateway(transport),
    )
    runner = CliRunner()

    def invoke(command, *options, code=0):
        result = runner.invoke(
            cli_app, [command, "--scope-path", str(scope_path), "--json", *options]
        )
        assert result.exit_code == code, (result.output, result.exception)
        return json.loads(result.stdout)

    def export(run_id):
        path = tmp_path / "manifest.json"
        delivery = invoke(
            "export-manifest", "--run-id", str(run_id),
            "--manifest-json-path", str(path),
            "--yaml-path", str(tmp_path / "manifest.yaml"),
            "--report-path", str(tmp_path / "manifest.md"),
        )
        assert delivery["job"]["run_id"] == run_id
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["schema_version"] == "web-listening-manifest.v1"
        assert payload["run"]["run_id"] == f"run-{run_id}"
        return payload

    def observe(html, *, command="run-scope", with_other=True, code=0):
        if with_other:
            html = html.replace("</main>", f"{other_link}</main>")
        transport.responses[parent] = html_response(html)
        delivery = invoke(
            command, "--acquisition-profile-path", str(profile_path),
            "--report-path", str(tmp_path / "run.md"), code=code,
        )
        run_id = delivery["job"]["run_id"]
        assert run_id is not None, delivery
        return run_id, export(run_id)

    def entries(payload, url):
        return [
            item for item in payload["extensions"].get("directory_entries", [])
            if item["target_url"] == url
        ]

    def old_items(payload, url):
        return [item for item in payload["discovered_items"] if item["url"] == url]

    _, baseline = observe(a, command="bootstrap-scope")
    _, replay = observe(a)
    b_id, updated = observe(b)
    repeated_id, repeated = observe(b)

    original, = old_items(baseline, report)
    old_client, = old_items(updated, report)
    assert old_client["item_id"] == original["item_id"]
    assert old_client["title"] is None and old_client["item_state"] == "existing"
    assert {item["parent_url"] for item in entries(baseline, report)} == {parent, other_parent}
    assert all(item["item_state"] == "existing" for item in entries(baseline, report))
    assert all(item["item_state"] == "existing" for item in entries(replay, report))

    clue, = [
        item
        for item in updated["extensions"]["directory_entries"]
        if item["item_state"] == "new"
    ]
    assert clue["target_url"] == report
    assert clue["anchor_text"] == "New Translation Available!"
    assert clue["heading_path"] == ["AI Research Reports", "July 2025"]
    assert clue["parent_url"] == parent and clue["run_id"] == b_id
    assert clue["snapshot_id"] != clue["prior_snapshot_id"]
    row_ids = {item["entry_id"] for item in entries(updated, report)}
    assert len(row_ids) == 3
    current_bulletins = entries(updated, bulletin)
    assert len({item["entry_id"] for item in current_bulletins}) == 2
    assert {item["heading_path"][-1] for item in current_bulletins} == {"June 2025", "July 2025"}
    assert {item["entry_id"] for item in entries(repeated, report)} == row_ids
    assert all(item["item_state"] == "existing" for item in entries(repeated, report))

    reordered = BeautifulSoup(b, "lxml")
    june, july = reordered.find_all("section")
    june.insert_before(july.extract())
    july.h2.string = "July\n  2025"
    july.a.string = "New\u00a0 Translation\n Available!"
    _, reordered_payload = observe(str(reordered))
    assert all(
        item["item_state"] == "existing"
        for item in reordered_payload["extensions"]["directory_entries"]
    )
    assert {item["entry_id"] for item in entries(reordered_payload, report)} == row_ids
    assert all(item["item_state"] == "existing" for item in entries(reordered_payload, report))
    assert {item["entry_id"] for item in entries(reordered_payload, bulletin)} == {
        item["entry_id"] for item in current_bulletins
    }

    _, unvisited = observe(b, with_other=False)
    assert len(entries(unvisited, report)) == 2
    assert all(item["item_state"] == "existing" for item in entries(unvisited, report))
    transport.responses[other_parent] = html_response("<main>Access denied</main>")
    _, failed = observe(b, code=1)
    assert len(entries(failed, report)) == 2
    assert all(item["item_state"] == "existing" for item in entries(failed, report))

    _, restored_a = observe(a, with_other=False)
    removed, = [item for item in entries(restored_a, report) if item["item_state"] == "missing"]
    assert removed["entry_id"] == clue["entry_id"]

    june_only = BeautifulSoup(a, "lxml")
    june_only.find_all("section")[1].decompose()
    observe(str(june_only), with_other=False)
    _, july_added = observe(a, with_other=False)
    assert {
        item["heading_path"][-1]: item["item_state"]
        for item in entries(july_added, bulletin)
    } == {"June 2025": "existing", "July 2025": "new"}

    with closing(Storage(db_path)) as storage:
        snapshot = next(
            s for s in storage.list_page_snapshots_for_run(1, b_id)
            if s.id == clue["snapshot_id"]
        )
        assert "New Translation Available!" in snapshot.raw_html
        assert any(entry.anchor_text == clue["anchor_text"] for entry in snapshot.directory_entries)
        after_repeat = next(
            s for s in storage.list_page_snapshots_for_run(1, repeated_id)
            if s.final_url == parent
        )
        assert after_repeat.id != snapshot.id

    assert entries(export(b_id), report) == entries(updated, report)
    assert transport.requests
    assert set(transport.requests) <= {"https://example.com/robots.txt", parent, other_parent}


@pytest.fixture
def directory_markup_replay(tmp_path: Path, monkeypatch):
    plan = replace(_scope_plan(max_pages=1), allowed_file_prefixes=["/downloads"])
    plan = replace(
        plan,
        scope_fingerprint=compute_scope_fingerprint(
            seed_url=plan.seed_url,
            allowed_page_prefixes=plan.allowed_page_prefixes,
            allowed_file_prefixes=plan.allowed_file_prefixes,
            fetch_mode=plan.fetch_mode,
        ),
    )
    scope_path, profile_path = _write_authority(tmp_path, plan)
    transport = _Transport({"https://example.com/robots.txt": (404, b"", {})})
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        staged_workflow,
        "_compile_acquisition_gateway",
        lambda *args, **kwargs: _governed_gateway(transport),
    )
    scope_args = {
        "scope_path": scope_path,
        "acquisition_profile_path": profile_path,
        "report_path": tmp_path / "run.md",
    }

    def observe(markup, *, bootstrap=False, content_type="text/html"):
        body = (
            f"<main><h1>Reports</h1><h2>June</h2>{markup}</main>"
            if content_type == "text/html"
            else markup
        )
        transport.responses[plan.seed_url] = (
            200, body.encode(), {"content-type": content_type}
        )
        result = (
            staged_workflow.bootstrap_scope(**scope_args).results[0]
            if bootstrap
            else staged_workflow.run_scope(**scope_args).result
        )
        assert result.status == "completed"
        manifest = staged_workflow.export_manifest(
            scope_path=scope_path, run_id=result.run_id,
            manifest_json_path=tmp_path / "manifest.json",
            yaml_path=tmp_path / "manifest.yaml",
            report_path=tmp_path / "manifest.md",
        ).manifest_json
        assert set(transport.requests) == {"https://example.com/robots.txt", plan.seed_url}
        return manifest

    return observe


@pytest.mark.parametrize(
    ("before", "after", "labels"),
    [
        (
            '<a href="/first"><h3>First card</h3></a>'
            '<a href="/second"><h3>Second card</h3></a>',
            '<a href="/second"><h3>Second card</h3></a>'
            '<a href="/first"><h3>First card</h3></a>',
            {"First card", "Second card"},
        ),
        (
            '<a href="/report">Chinese<br>summary</a>'
            '<a href="/card">Trans<span>lation</span></a>',
            '<a href="/report"><div>Chinese</div><div>summary</div></a>'
            '<a href="/card"><b>Trans</b>lation</a>',
            {"Chinese summary", "Translation"},
        ),
    ],
    ids=["linked-card-reorder", "equivalent-line-breaks"],
)
def test_scope_replays_equivalent_directory_markup(
    directory_markup_replay, before: str, after: str, labels: set[str]
) -> None:
    original = directory_markup_replay(before, bootstrap=True)
    updated = directory_markup_replay(after)
    rows = updated["extensions"]["directory_entries"]
    assert {(row["anchor_text"], row["item_state"]) for row in rows} == {
        (label, "existing") for label in labels
    }
    assert all(row["heading_path"] == ["Reports", "June"] for row in rows)
    assert {row["entry_id"] for row in rows} == {
        row["entry_id"] for row in original["extensions"]["directory_entries"]
    }
    assert {row["item_id"]: row["item_state"] for row in updated["discovered_items"]} == {
        row["item_id"]: row["item_state"] for row in original["discovered_items"]
    }


def test_scope_keeps_linked_list_titles_local(directory_markup_replay):
    report = '<li><h3><a href="/report">Report</a></h3></li>'
    companion = '<li><h3><a href="/companion">Companion</a></h3></li>'
    translation = '<li><h3><a href="/report">Chinese summary</a></h3></li>'
    bulletin = '<p><a href="/bulletin">Bulletin</a></p>'
    directory_markup_replay(f"<ul>{report}{companion}</ul>{bulletin}", bootstrap=True)
    updated = directory_markup_replay(f"<ul>{report}{companion}{translation}</ul>{bulletin}")
    rows = updated["extensions"]["directory_entries"]
    assert {(row["anchor_text"], row["item_state"]) for row in rows} == {
        ("Report", "existing"), ("Companion", "existing"),
        ("Chinese summary", "new"), ("Bulletin", "existing"),
    }
    assert all(row["heading_path"] == ["Reports", "June"] for row in rows)

    linked_title = '<li><a href="/report"><h3>Report</h3></a></li>'
    reordered = directory_markup_replay(
        f"<ul>{translation}{linked_title}{companion}</ul>{bulletin}"
    )
    reordered_rows = reordered["extensions"]["directory_entries"]
    assert {row["entry_id"] for row in reordered_rows} == {row["entry_id"] for row in rows}
    assert all(row["item_state"] == "existing" for row in reordered_rows)


def test_scope_keeps_div_card_titles_with_their_links(directory_markup_replay):
    report = '<div><h3>Report card</h3><p><a href="/report">Read report</a></p></div>'
    companion = '<div><h3>Companion card</h3><a href="/companion">Companion</a></div>'
    translation = '<div><h3>Translation card</h3><a href="/report">Chinese summary</a></div>'
    bulletin = '<p><a href="/bulletin">Bulletin</a></p>'
    directory_markup_replay(report + companion + bulletin, bootstrap=True)
    updated = directory_markup_replay(report + companion + translation + bulletin)
    rows = updated["extensions"]["directory_entries"]
    assert {(row["anchor_text"], row["item_state"]) for row in rows} == {
        ("Read report", "existing"), ("Companion", "existing"),
        ("Chinese summary", "new"), ("Bulletin", "existing"),
    }
    assert {row["anchor_text"]: row["heading_path"][2:] for row in rows} == {
        "Read report": ["Report card"],
        "Companion": ["Companion card"],
        "Chinese summary": ["Translation card"],
        "Bulletin": [],
    }
    assert all(row["heading_path"][:2] == ["Reports", "June"] for row in rows)
    reordered = directory_markup_replay(translation + companion + report + bulletin)
    reordered_rows = reordered["extensions"]["directory_entries"]
    assert {row["entry_id"] for row in reordered_rows} == {row["entry_id"] for row in rows}
    assert all(row["item_state"] == "existing" for row in reordered_rows)


def test_scope_keeps_soa_style_list_period_text(directory_markup_replay):
    path = Path(__file__).parent / "fixtures" / "directory_entries_soa_periods.html"
    markup = path.read_text(encoding="utf-8")
    baseline = BeautifulSoup(markup, "lxml")
    baseline.find_all("li")[1].decompose()
    first = directory_markup_replay(str(baseline.ul), bootstrap=True)

    source = BeautifulSoup(markup, "lxml")
    updated = directory_markup_replay(str(source.ul))
    rows = updated["extensions"]["directory_entries"]
    assert len(rows) == 2 and len({row["entry_id"] for row in rows}) == 2
    assert {row["context_text"]: row["item_state"] for row in rows} == {
        "June 2025": "existing", "July 2025": "new",
    }
    assert {row["anchor_text"] for row in rows} == {"Actuarial Intelligence Bulletin"}
    assert len(updated["discovered_items"]) == 1
    assert updated["discovered_items"][0]["item_id"] == first["discovered_items"][0]["item_id"]

    june, july = source.find_all("li")
    june.insert_before(july.extract())
    july.b.string = "July\n  2025"
    reordered_markup = str(source.ul).replace("Example synopsis for July.", "Updated synopsis.")
    reordered = directory_markup_replay(reordered_markup)["extensions"]["directory_entries"]
    assert {row["entry_id"] for row in reordered} == {row["entry_id"] for row in rows}
    assert all(row["item_state"] == "existing" for row in reordered)
    assert "synopsis" not in json.dumps(reordered)

    july.b.decompose()
    incomplete = directory_markup_replay(str(source.ul))["extensions"]["directory_entries"]
    assert {row.get("context_text") for row in incomplete} == {"June 2025", None}
    assert all(row["item_state"] == "existing" for row in incomplete)


def _use_legacy_directory_snapshot(tmp_path, manifest):
    row = manifest["extensions"]["directory_entries"][0]
    with closing(Storage(tmp_path / "state.db")) as storage:
        prior, = storage.list_page_snapshots_for_run(1, row["run_id"])
        storage.conn.execute(
            "UPDATE page_snapshots SET directory_entries = NULL WHERE id = ?", (prior.id,)
        )
        storage.conn.commit()
    return prior


@pytest.mark.parametrize("query", ["", "?lang=en&edition=2025"], ids=["fragment", "query-and-fragment"])
def test_scope_reconciles_legacy_links_with_fragment_entities(
    directory_markup_replay, tmp_path, query: str
):
    target = f"https://example.com/reports/report.pdf{query}#page=7&zoom=100"
    href = target.replace("&", "&amp;")
    original = f'<a href="{href}">Report</a>'
    baseline = directory_markup_replay(original, bootstrap=True)
    prior = _use_legacy_directory_snapshot(tmp_path, baseline)
    assert "#page=7&amp%3Bzoom=100" in prior.raw_html
    assert prior.links == [target]

    updated = directory_markup_replay(original + f'<a href="{href}">中文摘要</a>')
    old_url, = baseline["discovered_items"]
    new_url, = updated["discovered_items"]
    assert new_url["item_id"] == old_url["item_id"]
    assert new_url["url"] == target and new_url["item_state"] == "existing"
    rows = updated["extensions"]["directory_entries"]
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Report": "existing", "中文摘要": "new",
    }
    assert {row["prior_snapshot_id"] for row in rows} == {prior.id}


@pytest.mark.parametrize(
    ("escape", "legacy_fragment"),
    [("&#38;", "38%3B"), ("&#x26;", "x26%3B")],
    ids=["decimal", "hex"],
)
def test_scope_reconciles_legacy_numeric_query_entities(
    directory_markup_replay, tmp_path, escape, legacy_fragment
):
    target = "https://example.com/reports/report.pdf?year=2025&edition=june&language=en"
    href = target.replace("&", escape)
    original = f'<a href="{href}">Report</a>'
    baseline = directory_markup_replay(original, bootstrap=True)
    prior = _use_legacy_directory_snapshot(tmp_path, baseline)
    assert f"year=2025#{legacy_fragment}edition=june" in prior.raw_html
    assert prior.links == [target]

    updated = directory_markup_replay(original + f'<a href="{href}">中文摘要</a>')
    rows = updated["extensions"]["directory_entries"]
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Report": "existing", "中文摘要": "new",
    }
    assert {row["target_url"] for row in rows} == {target}
    assert {row["prior_snapshot_id"] for row in rows} == {prior.id}
    assert [row["item_id"] for row in updated["discovered_items"]] == [
        row["item_id"] for row in baseline["discovered_items"]
    ]


@pytest.mark.parametrize("hidden", ["hidden", 'style="visibility:hidden"'])
def test_scope_ignores_hidden_links_when_scoping_month_headings(
    directory_markup_replay, hidden,
):
    bulletin = '<p><a href="/bulletin">Bulletin</a></p>'
    baseline = directory_markup_replay(
        f"<div><h2>July</h2></div>{bulletin}", bootstrap=True
    )
    original, = baseline["extensions"]["directory_entries"]
    assert original["heading_path"] == ["Reports", "July"]

    edited = directory_markup_replay(
        f'<div><h2>July</h2><a {hidden} href="/editor">Edit</a></div>{bulletin}'
    )
    visible, = edited["extensions"]["directory_entries"]
    assert visible["entry_id"] == original["entry_id"]
    assert visible["item_state"] == "existing"
    assert visible["heading_path"] == ["Reports", "July"]
    assert {row["url"]: row["item_state"] for row in edited["discovered_items"]} == {
        "https://example.com/bulletin": "existing",
        "https://example.com/editor": "new",
    }


def test_scope_keeps_heading_wrapper_context_when_translation_is_added(directory_markup_replay):
    heading = "<h2>July</h2><p>July research reports</p>"
    original_links = (
        '<ul><li><a href="/report">Report</a></li>'
        '<li><a href="/bulletin">Bulletin</a></li></ul>'
    )
    start = directory_markup_replay(f"<div>{heading}</div>{original_links}", bootstrap=True)
    translated = '<p><a href="/report">Chinese summary</a></p>'
    updated = directory_markup_replay(f"<div>{heading}{translated}</div>{original_links}")
    rows = updated["extensions"]["directory_entries"]
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Report": "existing", "Bulletin": "existing", "Chinese summary": "new",
    }
    assert len(rows) == 3
    assert all(row["heading_path"] == ["Reports", "July"] for row in rows)
    assert {row["entry_id"] for row in rows if row["item_state"] == "existing"} == {
        row["entry_id"] for row in start["extensions"]["directory_entries"]
    }
    assert {row["item_id"] for row in updated["discovered_items"]} == {
        row["item_id"] for row in start["discovered_items"]
    }


@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "wrapped"])
def test_scope_preserves_sibling_month_lists_without_sections(directory_markup_replay, wrapped):
    entries = '<ul><li><a href="/bulletin">Bulletin</a></li></ul>'

    def period(name: str):
        heading = f'<h2><a href="/{name.lower()}">{name} period</a></h2>'
        return (f"<div>{heading}</div>" if wrapped else heading) + entries

    june, july = period("June"), period("July")
    start = directory_markup_replay(june + july, bootstrap=True)
    replay = directory_markup_replay(july + june)

    def bulletins(manifest):
        return [
            row for row in manifest["extensions"]["directory_entries"]
            if row["anchor_text"] == "Bulletin"
        ]

    rows = bulletins(replay)
    expected_paths = {
        ("Reports", "June period"), ("Reports", "July period"),
    }
    if wrapped:
        row, = rows
        assert {
            tuple(location["heading_path"]) for location in row["locations"]
        } == expected_paths
    else:
        assert {tuple(row["identity_heading_path"]) for row in rows} == expected_paths
        replaced = directory_markup_replay(july + period("August"))
        assert {
            row["identity_heading_path"][-1]: row["item_state"] for row in bulletins(replaced)
        } == {"June period": "missing", "July period": "existing", "August period": "new"}
    assert {row["entry_id"] for row in rows} == {row["entry_id"] for row in bulletins(start)}
    assert all(row["item_state"] == "existing" for row in rows)
    assert sum(row["url"] == "https://example.com/bulletin" for row in replay["discovered_items"]) == 1


def test_scope_detects_replacement_of_a_labeled_soa_period(directory_markup_replay):
    path = Path(__file__).parent / "fixtures" / "directory_entries_soa_periods.html"
    june, july = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml").find_all("li")
    start = directory_markup_replay(f"<ul>{june}</ul>", bootstrap=True)
    replacement = directory_markup_replay(f"<ul>{july}</ul>")
    rows = replacement["extensions"]["directory_entries"]
    assert {row["context_text"]: row["item_state"] for row in rows} == {
        "June 2025": "missing", "July 2025": "new",
    }
    assert {row["item_id"] for row in replacement["discovered_items"]} == {
        row["item_id"] for row in start["discovered_items"]
    }


def test_scope_retains_paragraph_ids_when_title_wrapper_gets_translation(directory_markup_replay):
    heading = "<div><h2>July</h2></div>"
    links = '<p><a href="/report">Report</a> <a href="/bulletin">Bulletin</a></p>'
    first = directory_markup_replay(heading + links, bootstrap=True)
    changed = '<div><h2>July</h2><p><a href="/report">Chinese summary</a></p></div>'
    second = directory_markup_replay(changed + links)
    rows = second["extensions"]["directory_entries"]
    assert len(rows) == 3
    existing = {row["entry_id"] for row in rows if row["item_state"] == "existing"}
    assert existing == {row["entry_id"] for row in first["extensions"]["directory_entries"]}
    assert [(row["anchor_text"], row["item_state"]) for row in rows if row["item_state"] != "existing"] == [
        ("Chinese summary", "new")
    ]


@pytest.mark.parametrize(
    ("extra", "new_labels"),
    [
        ('<div><h3>Other card</h3><a href="/other">Other</a></div>', {"Other"}),
        ('<div hidden><h3>Other card</h3><a href="/other">Other</a></div>', set()),
    ],
    ids=["visible-card", "hidden-block"],
)
def test_scope_retains_ids_when_title_wrapper_list_adjacency_changes(
    directory_markup_replay, extra, new_labels,
):
    heading = "<div><h2>July</h2><p>Introduction</p></div>"
    links = '<ul><li><a href="/bulletin">Bulletin</a></li></ul>'
    first = directory_markup_replay(heading + links, bootstrap=True)
    second = directory_markup_replay(heading + extra + links)
    original, = first["extensions"]["directory_entries"]
    rows = second["extensions"]["directory_entries"]
    bulletin, = [row for row in rows if row["anchor_text"] == "Bulletin"]
    assert bulletin["entry_id"] == original["entry_id"]
    assert bulletin["item_state"] == "existing"
    assert {row["anchor_text"] for row in rows if row["item_state"] == "new"} == new_labels
    assert all(row["item_state"] != "missing" for row in rows)


def test_scope_groups_weak_heading_locations_without_dropping_occurrences(directory_markup_replay):
    link = '<p><a href="/bulletin">Bulletin</a></p>'
    first_group = f"<div><h3>Research group</h3>{link}{link}</div>"
    second_group = f"<div><h3>Bulletin group</h3>{link}</div>"
    first = directory_markup_replay(first_group + second_group, bootstrap=True)
    second = directory_markup_replay(second_group + first_group)
    row, = second["extensions"]["directory_entries"]
    assert row["entry_id"] == first["extensions"]["directory_entries"][0]["entry_id"]
    assert row["item_state"] == "existing"
    assert row["locations"] == [
        {"heading_path": ["Reports", "June", "Bulletin group"], "occurrences": 1},
        {"heading_path": ["Reports", "June", "Research group"], "occurrences": 2},
    ]


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("application/rss+xml", '<?xml version="1.0"?><rss><channel><title>Feed</title>'
         '<item><title>Item</title><link>https://example.com/other</link></item></channel></rss>'),
        ("text/plain", "Plain text without a directory."),
        ("text/plain", '<p>Text example <a href="/other">Other</a></p>'),
    ],
    ids=["rss", "plain-text", "plain-text-with-markup"],
)
def test_scope_skips_unsupported_snapshots_when_comparing_html(directory_markup_replay, content_type, body):
    report = '<a href="/report">Report</a>'
    first = directory_markup_replay(report, bootstrap=True)
    unsupported = directory_markup_replay(body, content_type=content_type)
    updated = directory_markup_replay(report + '<a href="/report">Chinese summary</a>')
    assert "directory_entries" not in unsupported["extensions"]
    rows = updated["extensions"]["directory_entries"]
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Report": "existing", "Chinese summary": "new",
    }
    original, = first["extensions"]["directory_entries"]
    assert {row["prior_snapshot_id"] for row in rows} == {original["snapshot_id"]}
    assert next(row["entry_id"] for row in rows if row["anchor_text"] == "Report") == original["entry_id"]


@pytest.mark.parametrize(
    "hidden", ["hidden", 'style="display:none"', 'style="visibility:hidden"'],
    ids=["attribute", "display", "visibility"],
)
def test_scope_ignores_hidden_anchors_between_link_and_period(directory_markup_replay, hidden):
    report = '<a href="/bulletin">Bulletin</a>'
    period = "<br><b>July 2025</b><br>Example synopsis."
    first = directory_markup_replay(f"<ul><li>{report}{period}</li></ul>", bootstrap=True)
    edit = f'<a {hidden} href="/editor">Edit</a>'
    second = directory_markup_replay(f"<ul><li>{report}{edit}{period}</li></ul>")

    old_row, = first["extensions"]["directory_entries"]
    new_row, = second["extensions"]["directory_entries"]
    assert new_row["context_text"] == old_row["context_text"] == "July 2025"
    assert new_row["entry_id"] == old_row["entry_id"]
    assert new_row["item_state"] == "existing"
    assert {row["url"]: row["item_state"] for row in second["discovered_items"]} == {
        "https://example.com/bulletin": "existing", "https://example.com/editor": "new",
    }


@pytest.mark.parametrize("hidden", ["hidden", 'style="visibility:hidden"'])
def test_scope_preserves_list_location_across_hidden_siblings(directory_markup_replay, hidden):
    title = "<div><h2>July</h2><p>Introduction</p></div>"
    listing = '<ul><li><a href="/bulletin">Bulletin</a></li></ul>'
    first = directory_markup_replay(title + listing, bootstrap=True)
    second = directory_markup_replay(title + f"<div {hidden}>Editor</div>" + listing)
    original, = first["extensions"]["directory_entries"]
    replay, = second["extensions"]["directory_entries"]
    assert replay["entry_id"] == original["entry_id"]
    assert replay["item_state"] == "existing"
    assert replay["locations"] == original["locations"] == [
        {"heading_path": ["Reports", "July"], "occurrences": 1}
    ]


@pytest.mark.parametrize("prefix", ["", "\ufeff"], ids=["xml-declaration", "bom"])
def test_scope_replays_xhtml_documents_with_xml_declarations(directory_markup_replay, prefix):
    alternate = "https://example.com/alternate.xml"

    def document(extra=""):
        return (
            f'{prefix}<?xml version="1.0" encoding="UTF-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Directory</title>'
            f'<link rel="alternate" href="{alternate}"/></head>'
            '<body><main><h1>Directory</h1><a href="/report">Report</a>'
            f"{extra}</main></body></html>"
        )

    baseline = directory_markup_replay(document(), bootstrap=True, content_type="application/xhtml+xml")
    replay = directory_markup_replay(document(), content_type="application/xhtml+xml")
    updated = directory_markup_replay(
        document('<a href="/report">Chinese summary</a>'), content_type="application/xhtml+xml"
    )

    original, = baseline["extensions"]["directory_entries"]
    repeated, = replay["extensions"]["directory_entries"]
    report_rows = {row["anchor_text"]: row for row in updated["extensions"]["directory_entries"]}
    assert {label: row["item_state"] for label, row in report_rows.items()} == {
        "Report": "existing", "Chinese summary": "new",
    }
    assert repeated["item_state"] == "existing"
    assert original["entry_id"] == repeated["entry_id"] == report_rows["Report"]["entry_id"]
    assert report_rows["Chinese summary"]["prior_snapshot_id"] == repeated["snapshot_id"]
    assert {row["target_url"] for row in report_rows.values()} == {"https://example.com/report"}
    expected_legacy_url = "https://example.com/report" if prefix else alternate
    for manifest in (baseline, replay, updated):
        url_row, = manifest["discovered_items"]
        assert url_row["url"] == expected_legacy_url and url_row["item_state"] == "existing"
        assert url_row["item_id"] == baseline["discovered_items"][0]["item_id"]


@pytest.mark.parametrize(
    ("href", "clue_state"),
    [("/report", "new"), ("https://example.com/report?lang=en&amp;edition=june", "existing")],
    ids=["relative", "uncorroborated-absolute"],
)
def test_scope_restores_legacy_xhtml_relative_anchor_evidence(
    directory_markup_replay, tmp_path, href, clue_state,
):
    alternate = "https://example.com/alternate.xml"
    head = (
        '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head>'
        f'<link rel="alternate" href="{alternate}"/></head><body>'
    )
    original = f'<a href="{href}">Report</a>'
    baseline = directory_markup_replay(
        head + original + "</body></html>", bootstrap=True, content_type="application/xhtml+xml"
    )
    prior = _use_legacy_directory_snapshot(tmp_path, baseline)
    assert prior.links == [alternate]
    updated = directory_markup_replay(
        head + original + f'<a href="{href}">Chinese summary</a></body></html>',
        content_type="application/xhtml+xml",
    )
    rows = updated["extensions"]["directory_entries"]
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Report": "existing", "Chinese summary": clue_state,
    }
    expected_prior = prior.id if clue_state == "new" else None
    assert {row["prior_snapshot_id"] for row in rows} == {expected_prior}
    url_row, = updated["discovered_items"]
    assert url_row["url"] == alternate and url_row["item_state"] == "existing"


def test_scope_uses_historical_capture_mime_to_skip_plain_text(directory_markup_replay, tmp_path):
    report = '<a href="/report">Report</a>'
    baseline = directory_markup_replay(report, bootstrap=True)
    directory_markup_replay(
        '<p>Text example <a href="/other">Other</a></p>', content_type="text/plain"
    )
    with closing(Storage(tmp_path / "state.db")) as storage:
        plain = storage.list_scope_page_snapshots(1)[-1]
        attempt = storage.get_acquisition_attempt(plain.attempt_id)
        assert json.loads(attempt.canonical_json)["result"]["content"]["media_type"] == "text/plain"
        plain.metadata_json.pop("directory_entries_unsupported")
        storage.conn.execute(
            "UPDATE page_snapshots SET metadata_json = ? WHERE id = ?",
            (json.dumps(plain.metadata_json), plain.id),
        )
        storage.conn.commit()

    latest = directory_markup_replay(report + '<a href="/report">Chinese summary</a>')
    rows = latest["extensions"]["directory_entries"]
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Report": "existing", "Chinese summary": "new",
    }
    prior, = baseline["extensions"]["directory_entries"]
    assert {row["prior_snapshot_id"] for row in rows} == {prior["snapshot_id"]}


def test_scope_accepts_explicit_html_with_text_before_the_first_tag(directory_markup_replay):
    content_type = "text/html; charset=UTF-8"
    report = 'Research directory <a href="/report">Report</a>'
    baseline = directory_markup_replay(report, bootstrap=True, content_type=content_type)
    updated = directory_markup_replay(
        report + ' <a href="/report">Chinese summary</a>', content_type=content_type
    )
    original, = baseline["extensions"]["directory_entries"]
    rows = updated["extensions"]["directory_entries"]
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Report": "existing", "Chinese summary": "new",
    }
    assert {row["prior_snapshot_id"] for row in rows} == {original["snapshot_id"]}


def test_scope_keeps_a_card_h2_out_of_other_locations(directory_markup_replay):
    report = '<p><a href="/report">Report</a></p>'
    card = '<div><h2>Other card</h2><a href="/card">Card link</a></div>'
    first = directory_markup_replay(report, bootstrap=True)
    added = directory_markup_replay(card + report)
    reordered = directory_markup_replay(report + card)
    original, = first["extensions"]["directory_entries"]
    for manifest in (added, reordered):
        by_label = {row["anchor_text"]: row for row in manifest["extensions"]["directory_entries"]}
        assert by_label["Report"]["locations"] == original["locations"] == [
            {"heading_path": ["Reports", "June"], "occurrences": 1}
        ]
        assert by_label["Report"]["entry_id"] == original["entry_id"]
        assert by_label["Report"]["item_state"] == "existing"
        assert by_label["Card link"]["heading_path"] == ["Reports", "June", "Other card"]


def test_scope_keeps_adjacent_card_heading_out_of_list_location(directory_markup_replay):
    report = '<ul><li><a href="/bulletin">Bulletin</a></li></ul>'
    card = '<div><h2>Other card</h2><a href="/card">Card link</a></div>'
    first = directory_markup_replay(report, bootstrap=True)
    added = directory_markup_replay(card + report)
    reordered = directory_markup_replay(report + card)
    original, = first["extensions"]["directory_entries"]
    for manifest in (added, reordered):
        by_label = {row["anchor_text"]: row for row in manifest["extensions"]["directory_entries"]}
        assert by_label["Bulletin"]["locations"] == original["locations"] == [
            {"heading_path": ["Reports", "June"], "occurrences": 1}
        ]
        assert by_label["Bulletin"]["entry_id"] == original["entry_id"]
        assert by_label["Bulletin"]["item_state"] == "existing"
        assert by_label["Card link"]["heading_path"] == ["Reports", "June", "Other card"]


def test_scope_distinguishes_periods_of_self_contained_lists(directory_markup_replay):
    bulletin = '<ul><li><a href="/bulletin">Bulletin</a></li></ul>'
    june = f"<div><h3>June 2025</h3>{bulletin}</div>"
    july = f"<div><h3>July 2025</h3>{bulletin}</div>"
    start = directory_markup_replay(june, bootstrap=True)
    added = directory_markup_replay(june + july)
    replay = directory_markup_replay(july + june)
    removed = directory_markup_replay(july)

    def by_period(manifest):
        return {
            row["identity_heading_path"][-1]: row
            for row in manifest["extensions"]["directory_entries"]
        }

    assert [{period: row["item_state"] for period, row in by_period(run).items()}
            for run in (start, added, replay, removed)] == [
        {"June 2025": "existing"},
        {"June 2025": "existing", "July 2025": "new"},
        {"June 2025": "existing", "July 2025": "existing"},
        {"June 2025": "missing", "July 2025": "existing"},
    ]
    assert {row["entry_id"] for row in by_period(added).values()} == {
        row["entry_id"] for row in by_period(replay).values()
    }
    assert len(removed["discovered_items"]) == 1
    assert removed["discovered_items"][0]["item_id"] == start["discovered_items"][0]["item_id"]


def test_scope_keeps_linked_item_heading_from_rekeying_its_links(directory_markup_replay):
    report = '<a href="/report">Report</a>'
    brief = '<p><a href="/brief">Brief</a></p>'

    def document(title):
        return f"<ul><li><h3>{title}</h3>{brief}</li></ul>"

    start = directory_markup_replay(document(report), bootstrap=True)
    translated = document(report + ' <a href="/report">Chinese summary</a>')
    updated = directory_markup_replay(translated)
    replay = directory_markup_replay(translated)
    baseline_ids = {
        row["anchor_text"]: row["entry_id"] for row in start["extensions"]["directory_entries"]
    }
    rows = updated["extensions"]["directory_entries"]
    assert len(rows) == 3
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Report": "existing", "Brief": "existing", "Chinese summary": "new",
    }
    assert {
        row["anchor_text"]: row["entry_id"]
        for row in rows if row["item_state"] == "existing"
    } == baseline_ids
    assert all(row["item_state"] == "existing" for row in replay["extensions"]["directory_entries"])
    assert {row["item_id"] for row in updated["discovered_items"]} == {
        row["item_id"] for row in start["discovered_items"]
    }


def test_scope_keeps_the_soa_period_on_same_target_translated_links(directory_markup_replay):
    path = Path(__file__).parent / "fixtures" / "directory_entries_soa_periods.html"
    source = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
    start = directory_markup_replay(str(source.ul), bootstrap=True)
    july = source.find_all("li")[1]
    translated = source.new_tag("a", href=july.a["href"])
    translated.string = "Chinese summary"
    july.a.insert_after(translated)
    updated = directory_markup_replay(str(source.ul))
    replay = directory_markup_replay(str(source.ul))

    rows = updated["extensions"]["directory_entries"]
    assert {
        (row["anchor_text"], row.get("context_text")): row["item_state"] for row in rows
    } == {
        ("Actuarial Intelligence Bulletin", "June 2025"): "existing",
        ("Actuarial Intelligence Bulletin", "July 2025"): "existing",
        ("Chinese summary", "July 2025"): "new",
    }
    assert {row["entry_id"] for row in rows if row["item_state"] == "existing"} == {
        row["entry_id"] for row in start["extensions"]["directory_entries"]
    }
    assert {row["url"] for row in updated["discovered_items"]} == {
        row["url"] for row in start["discovered_items"]
    }
    assert all(row["item_state"] == "existing" for row in replay["extensions"]["directory_entries"])
    assert {row["entry_id"] for row in replay["extensions"]["directory_entries"]} == {
        row["entry_id"] for row in rows
    }


def test_scope_retains_soa_period_when_same_target_links_use_a_line_break(directory_markup_replay):
    path = Path(__file__).parent / "fixtures" / "directory_entries_soa_periods.html"
    source = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
    june, july = source.find_all("li")
    generic = f"<li>{june.a}</li>"
    first = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>", bootstrap=True)
    translated = source.new_tag("a", href=july.a["href"])
    translated.string = "Chinese summary"
    july.a.insert_after(source.new_tag("br"), translated)
    updated = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>")
    replay = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>")

    rows = updated["extensions"]["directory_entries"]
    assert {
        (row["anchor_text"], row.get("context_text")): row["item_state"] for row in rows
    } == {
        ("Actuarial Intelligence Bulletin", None): "existing",
        ("Actuarial Intelligence Bulletin", "June 2025"): "existing",
        ("Actuarial Intelligence Bulletin", "July 2025"): "existing",
        ("Chinese summary", "July 2025"): "new",
    }
    assert {row["entry_id"] for row in rows if row["item_state"] == "existing"} == {
        row["entry_id"] for row in first["extensions"]["directory_entries"]
    }
    assert {row["entry_id"] for row in replay["extensions"]["directory_entries"]} == {
        row["entry_id"] for row in rows
    }
    assert all(row["item_state"] == "existing" for row in replay["extensions"]["directory_entries"])


def test_scope_keeps_article_links_stable_after_linked_title_gains_translation(directory_markup_replay):
    report = '<a href="/report">Report</a>'
    brief = '<p><a href="/brief">Brief</a></p>'

    def body(title):
        return f"{brief}<article><h3>{title}</h3>{brief}</article>"

    first = directory_markup_replay(body(report), bootstrap=True)
    updated = directory_markup_replay(body(report + ' <a href="/report">Chinese summary</a>'))
    rows = updated["extensions"]["directory_entries"]
    assert len(rows) == 3
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Report": "existing", "Brief": "existing", "Chinese summary": "new",
    }
    assert {row["entry_id"] for row in rows if row["item_state"] == "existing"} == {
        row["entry_id"] for row in first["extensions"]["directory_entries"]
    }
    brief_row, = [row for row in rows if row["anchor_text"] == "Brief"]
    assert len(brief_row["locations"]) == 2


@pytest.mark.parametrize("permalink_first", [False, True], ids=["trailing", "leading"])
@pytest.mark.parametrize("listing_tag", ["ul", "p"], ids=["list", "paragraph"])
def test_scope_keeps_a_linked_period_with_a_same_page_permalink(
    directory_markup_replay, permalink_first, listing_tag,
):
    period = '<a href="/july">July 2025</a>'
    link = '<a href="/bulletin">Bulletin</a>'
    listing = f"<ul><li>{link}</li></ul>" if listing_tag == "ul" else f"<p>{link}</p>"
    first = directory_markup_replay(f"<h2>{period}</h2>{listing}", bootstrap=True)
    permalink = '<a href="#july">#</a>'
    heading = permalink + period if permalink_first else period + permalink
    updated = directory_markup_replay(f"<h2>{heading}</h2>{listing}")
    original, = [
        row for row in first["extensions"]["directory_entries"] if row["anchor_text"] == "Bulletin"
    ]
    bulletin, = [
        row for row in updated["extensions"]["directory_entries"] if row["anchor_text"] == "Bulletin"
    ]
    assert bulletin["identity_heading_path"] == original["identity_heading_path"] == [
        "Reports", "July 2025",
    ]
    assert bulletin["entry_id"] == original["entry_id"]
    assert bulletin["item_state"] == "existing"
    assert [
        row["anchor_text"] for row in updated["extensions"]["directory_entries"]
        if row["item_state"] == "new"
    ] == ["#"]


def test_scope_retains_heading_identity_when_same_target_heading_links_are_reordered(
    directory_markup_replay, tmp_path,
):
    period = '<a href="/july">July 2025</a>'
    translation = '<a href="/july">Chinese summary</a>'
    listing = '<ul><li><a href="/bulletin">Bulletin</a></li></ul>'

    def body(title):
        return f"<section><h2>{title}</h2>{listing}</section>"

    first = directory_markup_replay(body(period), bootstrap=True)
    added = directory_markup_replay(body(translation + " " + period))
    reordered = directory_markup_replay(body(period + " " + translation))
    original_rows = first["extensions"]["directory_entries"]
    rows = added["extensions"]["directory_entries"]
    assert len(rows) == 3
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "July 2025": "existing", "Bulletin": "existing", "Chinese summary": "new",
    }
    assert {row["entry_id"] for row in rows if row["item_state"] == "existing"} == {
        row["entry_id"] for row in original_rows
    }
    assert {row["entry_id"] for row in reordered["extensions"]["directory_entries"]} == {
        row["entry_id"] for row in rows
    }
    assert all(row["item_state"] == "existing" for row in reordered["extensions"]["directory_entries"])
    bulletin, = [row for row in rows if row["anchor_text"] == "Bulletin"]
    assert bulletin["locations"] == [
        {"heading_path": ["Reports", "June", "Chinese summary July 2025"], "occurrences": 1}
    ]
    historical = staged_workflow.export_manifest(
        scope_path=tmp_path / "scope.yaml", run_id=bulletin["run_id"],
        manifest_json_path=tmp_path / "historical.json",
        yaml_path=tmp_path / "historical.yaml",
        report_path=tmp_path / "historical.md",
    ).manifest_json
    assert historical["extensions"]["directory_entries"] == rows


@pytest.mark.parametrize("ambiguous_first", [False, True])
def test_scope_reports_an_explicit_period_replacement_at_the_same_heading_target(
    directory_markup_replay, ambiguous_first,
):
    july = '<a href="/period">July 2025</a>'
    august = '<a href="/period">August 2025</a>'
    listing = '<ul><li><a href="/bulletin">Bulletin</a></li></ul>'

    def body(title):
        return f"<section><h2>{title}</h2>{listing}</section>"

    first = directory_markup_replay(body(july), bootstrap=True)
    original, = [
        row for row in first["extensions"]["directory_entries"] if row["anchor_text"] == "Bulletin"
    ]
    if ambiguous_first:
        directory_markup_replay(body('<a href="/period">Chinese summary</a> ' + july))
    replacement = directory_markup_replay(body(august))
    periods = {
        row["identity_heading_path"][-1]: row
        for row in replacement["extensions"]["directory_entries"]
        if row["anchor_text"] == "Bulletin"
    }
    assert {label: row["item_state"] for label, row in periods.items()} == {
        "July 2025": "missing", "August 2025": "new",
    }
    assert periods["July 2025"]["entry_id"] == original["entry_id"]
    assert periods["August 2025"]["entry_id"] != original["entry_id"]


def test_scope_retains_soa_period_when_a_supplement_uses_a_separate_line(directory_markup_replay):
    path = Path(__file__).parent / "fixtures" / "directory_entries_soa_periods.html"
    source = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
    june, july = source.find_all("li")
    generic = f"<li>{june.a}</li>"
    first = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>", bootstrap=True)
    supplement = source.new_tag("a", href="/supplement")
    supplement.string = "Supplement"
    july.a.insert_after(source.new_tag("br"), supplement)
    added = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>")
    repeated = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>")
    rows = added["extensions"]["directory_entries"]
    assert {
        (row["anchor_text"], row.get("context_text")): row["item_state"] for row in rows
    } == {
        ("Actuarial Intelligence Bulletin", None): "existing",
        ("Actuarial Intelligence Bulletin", "June 2025"): "existing",
        ("Actuarial Intelligence Bulletin", "July 2025"): "existing",
        ("Supplement", "July 2025"): "new",
    }
    assert {row["entry_id"] for row in rows if row["item_state"] == "existing"} == {
        row["entry_id"] for row in first["extensions"]["directory_entries"]
    }
    assert all(row["item_state"] == "existing" for row in repeated["extensions"]["directory_entries"])


def test_scope_retains_soa_period_for_an_inline_supplement_and_link_reorder(directory_markup_replay):
    path = Path(__file__).parent / "fixtures" / "directory_entries_soa_periods.html"
    source = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
    june, july = source.find_all("li")
    bulletin = july.a
    generic = f"<li>{june.a}</li>"
    first = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>", bootstrap=True)
    supplement = source.new_tag("a", href="/supplement")
    supplement.string = "Supplement"
    bulletin.insert_after(supplement)
    added = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>")
    supplement.insert_after(bulletin.extract())
    reordered = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>")

    rows = added["extensions"]["directory_entries"]
    assert {
        (row["anchor_text"], row.get("context_text")): row["item_state"] for row in rows
    } == {
        ("Actuarial Intelligence Bulletin", None): "existing",
        ("Actuarial Intelligence Bulletin", "June 2025"): "existing",
        ("Actuarial Intelligence Bulletin", "July 2025"): "existing",
        ("Supplement", "July 2025"): "new",
    }
    assert {row["entry_id"] for row in rows if row["item_state"] == "existing"} == {
        row["entry_id"] for row in first["extensions"]["directory_entries"]
    }
    assert {row["entry_id"] for row in reordered["extensions"]["directory_entries"]} == {
        row["entry_id"] for row in rows
    }
    assert all(row["item_state"] == "existing" for row in reordered["extensions"]["directory_entries"])


def test_scope_keeps_a_linked_year_in_the_full_section_period(directory_markup_replay):
    def section(year):
        return (
            f'<section><h2>July <a href="/archive/{year}">{year}</a></h2>'
            '<ul><li><a href="/bulletin">Bulletin</a></li></ul></section>'
        )

    first = directory_markup_replay(section(2024), bootstrap=True)
    added = directory_markup_replay(section(2024) + section(2025))
    reordered = directory_markup_replay(section(2025) + section(2024))

    def bulletins(manifest):
        return {
            row["identity_heading_path"][-1]: row
            for row in manifest["extensions"]["directory_entries"]
            if row["anchor_text"] == "Bulletin"
        }

    rows = bulletins(added)
    assert {period: row["item_state"] for period, row in rows.items()} == {
        "July 2024": "existing", "July 2025": "new",
    }
    assert rows["July 2024"]["entry_id"] == bulletins(first)["July 2024"]["entry_id"]
    assert {label: row["entry_id"] for label, row in bulletins(reordered).items()} == {
        label: row["entry_id"] for label, row in rows.items()
    }
    assert all(row["item_state"] == "existing" for row in bulletins(reordered).values())


def test_scope_heading_link_wrapping_preserves_the_visible_period(directory_markup_replay):
    def section(title):
        return (
            f"<section><h2>{title}</h2>"
            '<ul><li><a href="/bulletin">Bulletin</a></li></ul></section>'
        )

    baseline = directory_markup_replay(section("July 2025"), bootstrap=True)
    wrapped = directory_markup_replay(
        section('<a href="#july">#</a> July <a href="/archive/2025">2025</a>')
    )
    first, = baseline["extensions"]["directory_entries"]
    current, = [
        row for row in wrapped["extensions"]["directory_entries"] if row["anchor_text"] == "Bulletin"
    ]
    assert current["identity_heading_path"] == first["identity_heading_path"]
    assert current["entry_id"] == first["entry_id"]
    assert current["item_state"] == "existing"

    multiple = directory_markup_replay(
        section('July <a href="/archive/2025">Summary</a> <a href="/archive/2025">2025</a>')
    )
    retained, = [
        row for row in multiple["extensions"]["directory_entries"] if row["anchor_text"] == "Bulletin"
    ]
    assert retained["identity_heading_path"] == first["identity_heading_path"]
    assert retained["entry_id"] == first["entry_id"]
    assert retained["item_state"] == "existing"


@pytest.mark.parametrize("compatible", [True, False])
def test_scope_checks_ambiguous_period_choices_in_their_heading_positions(
    directory_markup_replay, compatible,
):
    def period(label):
        return f'<a href="/period">{label}</a>'

    def section(title, *, research):
        child = "<h3>Research</h3>" if research else ""
        return (
            f"<section><h2>{title}</h2>{child}"
            '<ul><li><a href="/bulletin">Bulletin</a></li></ul></section>'
        )

    def bulletins(manifest):
        return [
            row for row in manifest["extensions"]["directory_entries"]
            if row["anchor_text"] == "Bulletin"
        ]

    first = directory_markup_replay(
        section(period("June"), research=compatible)
        + section(period("July"), research=compatible),
        bootstrap=True,
    )
    labels = ("June", "July") if compatible else ("August", "September")
    current = directory_markup_replay(
        section(" ".join(map(period, labels)), research=compatible)
    )
    rows = bulletins(current)
    if compatible:
        row, = rows
        assert row["item_state"] == "existing"
        assert row["identity_heading_path"] == ["Reports", "June", "Research"]
        assert row["locations"] == [{
            "heading_path": ["Reports", "June", "June July", "Research"], "occurrences": 1,
        }]
        reordered = directory_markup_replay(
            section(" ".join(map(period, reversed(labels))), research=True)
        )
        reobserved, = bulletins(reordered)
        assert reobserved["entry_id"] == row["entry_id"]
        assert reobserved["item_state"] == "existing"
    else:
        assert sorted(row["item_state"] for row in rows) == ["missing", "missing", "new"]
        assert {row["entry_id"] for row in rows if row["item_state"] == "missing"} == {
            row["entry_id"] for row in bulletins(first)
        }


def test_scope_reuses_a_prior_duplicate_occurrence_after_translation(directory_markup_replay, tmp_path):
    period = '<a href="/july">July 2025</a>'
    translation = '<a href="/july">Chinese summary</a>'
    listing = '<ul><li><a href="/bulletin">Bulletin</a></li></ul>'

    def section(title):
        return f"<section><h2>{title}</h2>{listing}</section>"

    baseline = section(period) * 2
    update = section(period) + section(f"{period} {translation}")
    first = directory_markup_replay(baseline, bootstrap=True)
    current = directory_markup_replay(update)
    rows = current["extensions"]["directory_entries"]
    assert len(rows) == 3
    assert {row["anchor_text"]: row["item_state"] for row in rows} == {
        "Bulletin": "existing", "July 2025": "existing", "Chinese summary": "new",
    }
    original_ids = {
        row["anchor_text"]: row["entry_id"]
        for row in first["extensions"]["directory_entries"]
    }
    for row in rows:
        if row["anchor_text"] == "Chinese summary":
            continue
        assert row["entry_id"] == original_ids[row["anchor_text"]]
        assert row["locations"] == [
            {"heading_path": ["Reports", "June", "July 2025"], "occurrences": 1},
            {"heading_path": ["Reports", "June", "July 2025 Chinese summary"], "occurrences": 1},
        ]

    replayed = directory_markup_replay(update)
    reordered = directory_markup_replay(section(f"{translation} {period}") + section(period))
    for result in (replayed, reordered):
        observed = result["extensions"]["directory_entries"]
        assert {row["entry_id"] for row in observed} == {row["entry_id"] for row in rows}
        assert all(row["item_state"] == "existing" for row in observed)
    historical = staged_workflow.export_manifest(
        scope_path=tmp_path / "scope.yaml", run_id=rows[0]["run_id"],
        manifest_json_path=tmp_path / "historical.json",
        yaml_path=tmp_path / "historical.yaml",
        report_path=tmp_path / "historical.md",
    ).manifest_json
    assert historical["extensions"]["directory_entries"] == rows


def _linked_period_section(*labels):
    title = " ".join(f'<a href="/period">{label}</a>' for label in labels)
    return (
        f"<section><h2>{title}</h2><h3>Research</h3>"
        '<ul><li><a href="/bulletin">Bulletin</a></li></ul></section>'
    )


def _bulletin_directory_rows(manifest):
    return [
        row for row in manifest["extensions"]["directory_entries"]
        if row["anchor_text"] == "Bulletin"
    ]


def test_scope_detects_a_disjoint_ambiguous_period_replacement(directory_markup_replay):
    july = _linked_period_section("July 2025", "Juillet 2025")
    august = _linked_period_section("August 2025", "Aout 2025")
    first, = _bulletin_directory_rows(directory_markup_replay(july, bootstrap=True))
    rows = _bulletin_directory_rows(directory_markup_replay(august))
    assert len(rows) == 2
    by_state = {row["item_state"]: row for row in rows}
    assert set(by_state) == {"missing", "new"}
    assert by_state["missing"]["entry_id"] == first["entry_id"]
    assert by_state["new"]["entry_id"] != first["entry_id"]
    assert by_state["new"]["locations"][0]["heading_path"][-2] == "August 2025 Aout 2025"

    # A shared candidate makes the later observation compatible without deciding
    # which of the possible titles provides its identity.
    overlap = _linked_period_section("August 2025", "Agosto 2025")
    reobserved, = _bulletin_directory_rows(directory_markup_replay(overlap))
    assert reobserved["item_state"] == "existing"
    assert reobserved["locations"][0]["heading_path"][-2] == "August 2025 Agosto 2025"


def test_scope_keeps_disjoint_unresolved_periods_separate(directory_markup_replay, tmp_path):
    june = _linked_period_section("June 2025", "Juin 2025")
    july = _linked_period_section("July 2025", "Juillet 2025")
    first = directory_markup_replay(june + july, bootstrap=True)
    baseline_rows = _bulletin_directory_rows(first)
    assert len(baseline_rows) == 2
    assert all(row["item_state"] == "existing" for row in baseline_rows)
    by_title = {row["heading_path"][-2]: row for row in baseline_rows}
    june_id = by_title["June 2025 Juin 2025"]["entry_id"]
    july_id = by_title["July 2025 Juillet 2025"]["entry_id"]
    assert june_id != july_id
    assert all(row["locations"][0]["occurrences"] == 1 for row in baseline_rows)

    reordered = directory_markup_replay(
        _linked_period_section("Juillet 2025", "July 2025")
        + _linked_period_section("Juin  2025", "June 2025")
    )
    reordered_rows = _bulletin_directory_rows(reordered)
    assert {row["entry_id"]: row["item_state"] for row in reordered_rows} == {
        june_id: "existing", july_id: "existing",
    }

    removed = directory_markup_replay(june)
    assert {row["entry_id"]: row["item_state"] for row in _bulletin_directory_rows(removed)} == {
        june_id: "existing", july_id: "missing",
    }
    historical = staged_workflow.export_manifest(
        scope_path=tmp_path / "scope.yaml", run_id=baseline_rows[0]["run_id"],
        manifest_json_path=tmp_path / "historical.json",
        yaml_path=tmp_path / "historical.yaml",
        report_path=tmp_path / "historical.md",
    ).manifest_json
    assert historical["extensions"]["directory_entries"] == first["extensions"]["directory_entries"]


def test_scope_legacy_ambiguity_still_starts_a_fresh_baseline(directory_markup_replay, tmp_path):
    prefix = "https://example.com/report?year=2025"
    report = f'<a href="{prefix}&amp;edition=june">Report</a>'
    directory_markup_replay(report, bootstrap=True)
    ambiguous = directory_markup_replay(
        f'<a href="{prefix}&#38;edition=june">Report</a>'
        f'<a href="{prefix}#38%3Bedition=june">Other report</a>'
    )
    _use_legacy_directory_snapshot(tmp_path, ambiguous)
    update = directory_markup_replay(report + f'<a href="{prefix}&amp;edition=june">Chinese summary</a>')
    rows = update["extensions"]["directory_entries"]
    assert {row["anchor_text"] for row in rows} == {"Report", "Chinese summary"}
    assert all(row["item_state"] == "existing" and row["prior_snapshot_id"] is None for row in rows)


def test_scope_tracks_period_changes_alongside_a_continuing_generic_entry(directory_markup_replay):
    path = Path(__file__).parent / "fixtures" / "directory_entries_soa_periods.html"
    page = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
    june, july = page.find_all("li")
    generic = f"<li>{june.a}</li>"
    baseline = f"<ul>{generic}{june}</ul>"
    first = directory_markup_replay(baseline, bootstrap=True)
    added = directory_markup_replay(f"<ul>{generic}{june}{july}</ul>")
    july.b.string = "July\n 2025"
    reordered = directory_markup_replay(f"<ul>{july}{generic}{june}</ul>")
    removed = directory_markup_replay(baseline)

    def states(manifest):
        return {
            row.get("context_text"): row["item_state"]
            for row in manifest["extensions"]["directory_entries"]
        }

    assert [states(run) for run in (first, added, reordered, removed)] == [
        {None: "existing", "June 2025": "existing"},
        {None: "existing", "June 2025": "existing", "July 2025": "new"},
        {None: "existing", "June 2025": "existing", "July 2025": "existing"},
        {None: "existing", "June 2025": "existing", "July 2025": "missing"},
    ]
    assert {row["entry_id"] for row in added["extensions"]["directory_entries"]} == {
        row["entry_id"] for row in reordered["extensions"]["directory_entries"]
    }
    assert all(
        [row["item_id"] for row in run["discovered_items"]]
        == [first["discovered_items"][0]["item_id"]]
        for run in (first, added, reordered, removed)
    )


def test_scope_ignores_inline_invisible_translation_until_revealed(directory_markup_replay):
    report = '<a href="/report">Report</a>'
    hidden = '<a href="/report" style="visibility:hidden">Chinese summary</a>'
    revealed = hidden.replace("visibility:hidden", "visibility:visible")
    baseline = directory_markup_replay(report, bootstrap=True)
    obscured = directory_markup_replay(report + hidden)
    update = directory_markup_replay(report + revealed)

    assert {
        (row["anchor_text"], row["item_state"])
        for row in obscured["extensions"]["directory_entries"]
    } == {("Report", "existing")}
    assert {
        (row["anchor_text"], row["item_state"])
        for row in update["extensions"]["directory_entries"]
    } == {("Report", "existing"), ("Chinese summary", "new")}
    assert {
        (row["item_id"], row["item_state"]) for row in baseline["discovered_items"]
    } == {(row["item_id"], row["item_state"]) for row in obscured["discovered_items"]} == {
        (row["item_id"], row["item_state"]) for row in update["discovered_items"]
    }


def _late_rejection_plan(kind: str) -> MonitorScopePlan:
    seed_url = "https://example.com/public"
    return replace(
        _scope_plan(seed_url=seed_url, max_pages=2),
        max_depth=1,
        max_files=1 if kind in {"file", "page_after_file"} else 0,
    )


def _late_rejection_transport(kind: str) -> _Transport:
    if kind == "file":
        links = '<a href="/files/denied.pdf">denied file</a>'
    elif kind == "page_after_file":
        links = (
            '<a href="/files/allowed.pdf">allowed file</a>'
            '<a href="/private">denied page</a>'
        )
    else:
        links = '<a href="/private">denied page</a>'
    return _Transport(
        {
            "https://example.com/robots.txt": (
                200,
                b"User-agent: *\nDisallow: /private\nDisallow: /files/denied.pdf\n",
                {"content-type": "text/plain; charset=utf-8"},
            ),
            "https://example.com/public": (
                200,
                f"<html><main>allowed seed</main>{links}</html>".encode(),
                {"content-type": "text/html"},
            ),
            "https://example.com/files/allowed.pdf": (
                200,
                b"allowed governed document bytes",
                {"content-type": "application/pdf"},
            ),
        }
    )


def _tree_snapshot(
    root: Path, *, excluded: set[Path]
) -> tuple[tuple[str, ...], dict[str, bytes]]:
    directories = tuple(
        sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_dir())
    )
    files = {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and path not in excluded
    }
    return directories, files


@pytest.mark.parametrize("kind", ["page", "file", "page_after_file"])
@pytest.mark.parametrize("interface", ["cli", "api", "mcp"])
def test_late_robots_rejection_restores_execution_and_job_state(
    tmp_path: Path,
    monkeypatch,
    interface: str,
    kind: str,
) -> None:
    plan = _late_rejection_plan(kind)
    scope_path, profile_path = _write_authority(tmp_path, plan)
    db_path = tmp_path / f"{interface}-{kind}.db"
    downloads_path = tmp_path / "downloads"
    downloads_path.mkdir()
    (downloads_path / "preexisting.bin").write_bytes(b"preexisting-download")
    report_path = tmp_path / f"{interface}-{kind}-report.md"
    report_path.write_bytes(b"preexisting-report")
    storage = Storage(db_path)
    storage.add_job(Job(job_type="preexisting", status="completed"))
    before_rows = {
        table: storage.conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
        for table in (
            "jobs",
            "sites",
            "crawl_scopes",
            "crawl_runs",
            "tracked_pages",
            "page_snapshots",
            "page_edges",
            "tracked_files",
            "file_observations",
            "documents",
            "document_blobs",
            "acquisition_attempts",
        )
    }
    storage.close()
    before_db = db_path.read_bytes()
    excluded = {db_path, db_path.with_name(f"{db_path.name}-journal")}
    before_tree = _tree_snapshot(tmp_path, excluded=excluded)
    transport = _late_rejection_transport(kind)

    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow.settings, "downloads_dir", downloads_path)
    monkeypatch.setattr(routes.settings, "db_path", db_path)
    monkeypatch.setattr(routes.settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        staged_workflow,
        "_compile_acquisition_gateway",
        lambda *args, **kwargs: _governed_gateway(transport),
    )

    if interface == "cli":
        response = CliRunner().invoke(
            cli_app,
            [
                "bootstrap-scope",
                "--scope-path",
                str(scope_path),
                "--acquisition-profile-path",
                str(profile_path),
                "--report-path",
                str(report_path),
                "--download-files",
                "--json",
            ],
        )
        assert response.exit_code == 1
        payload = json.loads(response.stdout)
    elif interface == "api":
        response = TestClient(create_app()).post(
            "/api/v1/monitor-scopes/1/bootstrap",
            json={
                "scope_path": str(scope_path),
                "acquisition_profile_path": str(profile_path),
                "report_path": str(report_path),
                "download_files": True,
            },
        )
        assert response.status_code == 403
        payload = response.json()
    else:
        payload = web_listening_bootstrap_scope(
            str(scope_path),
            acquisition_profile_path=str(profile_path),
            report_path=str(report_path),
            download_files=True,
        )

    assert payload["schema_version"] == "access-rejection-error.v1"
    assert payload["reason_code"] == "robots.disallowed"
    expected_requests = [
        "https://example.com/robots.txt",
        "https://example.com/public",
    ]
    if kind == "page_after_file":
        expected_requests.append("https://example.com/files/allowed.pdf")
    assert transport.requests == expected_requests
    after_storage = Storage(db_path)
    try:
        after_rows = {
            table: after_storage.conn.execute(
                f"SELECT * FROM {table} ORDER BY 1"
            ).fetchall()
            for table in before_rows
        }
    finally:
        after_storage.close()
    assert (
        after_rows == before_rows,
        db_path.read_bytes() == before_db,
        _tree_snapshot(tmp_path, excluded=excluded) == before_tree,
    ) == (True, True, True)


@pytest.mark.parametrize(
    ("failure_kind", "content_kind", "expected_failure"),
    [
        ("transport", "page", AccessGatewayTransportError),
        ("origin", "page", AccessGatewayOriginError),
        ("budget", "file", AccessGatewayBudgetError),
        ("body", "file", BodyFailure),
    ],
)
def test_late_governed_read_failure_rolls_back_all_execution_state(
    tmp_path: Path,
    monkeypatch,
    failure_kind: str,
    content_kind: str,
    expected_failure: type[BaseException],
) -> None:
    seed_url = "https://example.com/public"
    late_url = (
        "https://example.com/files/late.pdf"
        if content_kind == "file"
        else "https://example.com/late"
    )
    link = "/files/late.pdf" if content_kind == "file" else "/late"
    plan = replace(
        _scope_plan(seed_url=seed_url, max_pages=2),
        max_depth=1,
        max_files=1 if content_kind == "file" else 0,
    )
    scope_path, profile_path = _write_authority(tmp_path, plan)
    db_path = tmp_path / f"late-{failure_kind}.db"
    report_path = tmp_path / f"late-{failure_kind}.md"
    report_path.write_bytes(b"preexisting-report")
    downloads_path = tmp_path / "downloads"
    downloads_path.mkdir()
    (downloads_path / "preexisting.bin").write_bytes(b"preexisting")
    storage = Storage(db_path)
    storage.add_job(Job(job_type="preexisting", status="completed"))
    storage.close()
    before_db = db_path.read_bytes()
    excluded = {db_path, db_path.with_name(f"{db_path.name}-journal")}
    before_tree = _tree_snapshot(tmp_path, excluded=excluded)
    late_response: object
    if failure_kind == "transport":
        late_response = TimeoutError("late transport timeout")
    elif failure_kind == "origin":
        late_response = (302, b"", {"location": "https://outside.example/late"})
    elif failure_kind == "body":
        late_response = (
            200,
            b"x" * 128,
            {"content-type": "application/pdf"},
        )
    else:
        late_response = (200, b"late", {"content-type": "application/pdf"})
    transport = _Transport(
        {
            "https://example.com/robots.txt": (404, b"", {}),
            seed_url: (
                200,
                f'<html><main>seed</main><a href="{link}">late</a></html>'.encode(),
                {"content-type": "text/html"},
            ),
            late_url: late_response,
        }
    )
    gateway = _governed_gateway(
        transport,
        budget_limit=1 if failure_kind == "budget" else 8,
        max_body_bytes=96 if failure_kind == "body" else 1024 * 1024,
    )
    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow.settings, "downloads_dir", downloads_path)
    monkeypatch.setattr(
        staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: gateway
    )

    with pytest.raises(expected_failure):
        staged_workflow.bootstrap_scope(
            scope_path=scope_path,
            acquisition_profile_path=profile_path,
            report_path=report_path,
            download_files=True,
        )

    assert db_path.read_bytes() == before_db
    assert _tree_snapshot(tmp_path, excluded=excluded) == before_tree
    expected_requests = ["https://example.com/robots.txt", seed_url]
    if failure_kind != "budget":
        expected_requests.append(late_url)
    assert transport.requests == expected_requests


@pytest.mark.parametrize(
    ("failure", "error_type", "error_code", "retryable"),
    [
        (
            AccessGatewayTransportError("timeout", "private"),
            "AccessGatewayTransportError",
            "gateway.transport.timeout",
            True,
        ),
        (
            AccessGatewayOriginError("private"),
            "AccessGatewayOriginError",
            "gateway.origin",
            False,
        ),
        (
            AccessGatewayRedirectError("private"),
            "AccessGatewayRedirectError",
            "gateway.redirect",
            False,
        ),
        (
            AccessGatewayBudgetError("private"),
            "AccessGatewayBudgetError",
            "gateway.budget",
            False,
        ),
        (
            BodyFailure(
                "wire_budget_exhausted",
                wire=8,
                decoded=8,
                retryable=False,
            ),
            "BodyFailure",
            "body.wire_budget_exhausted",
            False,
        ),
    ],
)
def test_governed_read_runtime_error_payload_is_typed_stable_and_redacted(
    failure: BaseException,
    error_type: str,
    error_code: str,
    retryable: bool,
) -> None:
    assert governed_read_failure_payload(failure) == {
        "schema_version": "governed-read-error.v1",
        "error_type": error_type,
        "error_code": error_code,
        "message": "governed target read failed",
        "retryable": retryable,
    }


def test_late_governed_transport_failure_has_interface_parity_and_zero_job_state(
    tmp_path: Path, monkeypatch
) -> None:
    expected_payload = {
        "schema_version": "governed-read-error.v1",
        "error_type": "AccessGatewayTransportError",
        "error_code": "gateway.transport.timeout",
        "message": "governed target read failed",
        "retryable": True,
    }
    payloads: list[dict[str, object]] = []
    for interface in ("cli", "api", "mcp"):
        root = tmp_path / interface
        root.mkdir()
        plan = replace(
            _scope_plan(seed_url="https://example.com/public", max_pages=2),
            max_depth=1,
        )
        scope_path, profile_path = _write_authority(root, plan)
        db_path = root / "state.db"
        report_path = root / "report.md"
        report_path.write_bytes(b"preexisting-report")
        storage = Storage(db_path)
        storage.add_job(Job(job_type="preexisting", status="completed"))
        storage.close()
        before_db = db_path.read_bytes()
        transport = _Transport(
            {
                "https://example.com/robots.txt": (404, b"", {}),
                "https://example.com/public": (
                    200,
                    b'<main>seed</main><a href="/late">late</a>',
                    {"content-type": "text/html"},
                ),
                "https://example.com/late": TimeoutError("private timeout detail"),
            }
        )
        monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
        monkeypatch.setattr(staged_workflow.settings, "data_dir", root)
        monkeypatch.setattr(routes.settings, "db_path", db_path)
        monkeypatch.setattr(routes.settings, "data_dir", root)
        monkeypatch.setattr(
            staged_workflow,
            "_compile_acquisition_gateway",
            lambda *a, _transport=transport, **k: _governed_gateway(_transport),
        )

        if interface == "cli":
            response = CliRunner().invoke(
                cli_app,
                [
                    "bootstrap-scope",
                    "--scope-path",
                    str(scope_path),
                    "--acquisition-profile-path",
                    str(profile_path),
                    "--report-path",
                    str(report_path),
                    "--json",
                ],
            )
            assert response.exit_code == 1
            payload = json.loads(response.stdout)
        elif interface == "api":
            response = TestClient(create_app()).post(
                "/api/v1/monitor-scopes/1/bootstrap",
                json={
                    "scope_path": str(scope_path),
                    "acquisition_profile_path": str(profile_path),
                    "report_path": str(report_path),
                },
            )
            assert response.status_code == 502
            payload = response.json()
        else:
            payload = web_listening_bootstrap_scope(
                str(scope_path),
                acquisition_profile_path=str(profile_path),
                report_path=str(report_path),
            )
        payloads.append(payload)
        assert db_path.read_bytes() == before_db
        assert report_path.read_bytes() == b"preexisting-report"
        assert transport.requests == [
            "https://example.com/robots.txt",
            "https://example.com/public",
            "https://example.com/late",
        ]

    assert payloads == [expected_payload, expected_payload, expected_payload]


def test_storage_execution_transaction_nesting_commit_and_journal_rollback(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "transaction.db"
    journal_root = tmp_path / "artifacts"
    journal_root.mkdir()
    preexisting = journal_root / "preexisting.bin"
    preexisting.write_bytes(b"keep")
    storage = Storage(db_path)
    baseline_db = db_path.read_bytes()

    storage.begin_execution_transaction()
    storage.begin_execution_transaction()
    storage.add_site(Site(url="https://rollback.example/", name="rollback"))
    created = journal_root / "nested" / "created.bin"
    storage.ensure_execution_artifact_directory(
        created.parent, cleanup_root=journal_root
    )
    created.write_bytes(b"remove")
    storage.register_execution_created_path(created, cleanup_root=journal_root)
    storage.commit_execution_transaction()
    with sqlite3.connect(db_path) as observer:
        assert observer.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == 0
    storage.rollback_execution_transaction()

    assert db_path.read_bytes() == baseline_db
    assert preexisting.read_bytes() == b"keep"
    assert not created.exists()
    assert not created.parent.exists()

    storage.begin_execution_transaction()
    storage.begin_execution_transaction()
    storage.add_site(Site(url="https://commit.example/", name="commit"))
    committed = journal_root / "committed.bin"
    committed.write_bytes(b"persist")
    storage.register_execution_created_path(committed, cleanup_root=journal_root)
    storage.commit_execution_transaction()
    with sqlite3.connect(db_path) as observer:
        assert observer.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == 0
    storage.commit_execution_transaction()
    storage.close()

    with sqlite3.connect(db_path) as observer:
        assert observer.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == 1
    assert committed.read_bytes() == b"persist"


def test_execution_rollback_preserves_preexisting_empty_parent_and_ancestor(
    tmp_path: Path,
) -> None:
    cleanup_root = tmp_path / "artifacts"
    parent = cleanup_root / "preexisting-ancestor" / "preexisting-parent"
    parent.mkdir(parents=True)
    storage = Storage(tmp_path / "preexisting-directories.db")
    storage.begin_execution_transaction()
    created = parent / "created.bin"
    created.write_bytes(b"rollback")
    storage.register_execution_created_path(created, cleanup_root=cleanup_root)

    storage.rollback_execution_transaction()

    assert not created.exists()
    assert parent.is_dir()
    assert parent.parent.is_dir()
    storage.close()


def test_execution_rollback_removes_only_explicitly_journaled_new_directories(
    tmp_path: Path,
) -> None:
    cleanup_root = tmp_path / "artifacts"
    cleanup_root.mkdir()
    storage = Storage(tmp_path / "created-directories.db")
    storage.begin_execution_transaction()
    parent = cleanup_root / "created-ancestor" / "created-parent"
    storage.ensure_execution_artifact_directory(parent, cleanup_root=cleanup_root)
    created = parent / "created.bin"
    created.write_bytes(b"rollback")
    storage.register_execution_created_path(created, cleanup_root=cleanup_root)

    storage.rollback_execution_transaction()

    assert not created.exists()
    assert not parent.exists()
    assert not parent.parent.exists()
    assert cleanup_root.is_dir()
    storage.close()


@pytest.mark.parametrize("secure_dir_fd", [False, True])
def test_execution_directory_rollback_quarantines_before_final_rmdir_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    secure_dir_fd: bool,
) -> None:
    required = {os.open, os.stat, os.rename, os.rmdir}
    if secure_dir_fd and not required.issubset(os.supports_dir_fd):
        pytest.skip("secure directory-fd rollback is unavailable")

    cleanup_root = tmp_path / "artifacts"
    cleanup_root.mkdir()
    storage = Storage(tmp_path / f"directory-rmdir-race-{secure_dir_fd}.db")
    storage.begin_execution_transaction()
    owned = cleanup_root / "owned"
    storage.ensure_execution_artifact_directory(owned, cleanup_root=cleanup_root)
    displaced_owned = cleanup_root / "displaced-owned"
    replacement_identity: list[tuple[int, int]] = []
    real_rename = os.rename
    real_rmdir = os.rmdir

    def resolved_path(target, *, dir_fd=None) -> Path | None:
        candidate = Path(os.fsdecode(target))
        if candidate.is_absolute():
            return candidate
        if dir_fd is None or not Path("/proc/self/fd").is_dir():
            return None
        return Path(os.readlink(f"/proc/self/fd/{dir_fd}")) / candidate

    def replace_at_final_rmdir(target, *args, **kwargs):
        candidate = resolved_path(target, dir_fd=kwargs.get("dir_fd"))
        if not replacement_identity and candidate is not None:
            if candidate == owned:
                real_rename(owned, displaced_owned)
                owned.mkdir()
            elif (
                candidate.name.startswith(".web-listening-rollback-")
                and candidate.parent == owned.parent
            ):
                owned.mkdir()
            else:
                return real_rmdir(target, *args, **kwargs)
            replacement = owned.stat(follow_symlinks=False)
            replacement_identity.append((replacement.st_dev, replacement.st_ino))
        return real_rmdir(target, *args, **kwargs)

    monkeypatch.setattr(os, "rmdir", replace_at_final_rmdir)
    if secure_dir_fd:
        supported_dir_fd = set(os.supports_dir_fd)
        supported_dir_fd.discard(real_rmdir)
        supported_dir_fd.add(replace_at_final_rmdir)
    else:
        supported_dir_fd = set()
    monkeypatch.setattr(os, "supports_dir_fd", supported_dir_fd)

    storage.rollback_execution_transaction()

    assert replacement_identity
    replacement = owned.stat(follow_symlinks=False)
    assert (replacement.st_dev, replacement.st_ino) == replacement_identity[0]
    storage.close()


@pytest.mark.parametrize("secure_dir_fd", [False, True])
def test_execution_directory_rollback_restore_collision_preserves_both_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    secure_dir_fd: bool,
) -> None:
    required = {os.open, os.stat, os.rename, os.rmdir}
    if secure_dir_fd and not required.issubset(os.supports_dir_fd):
        pytest.skip("secure directory-fd rollback is unavailable")

    cleanup_root = tmp_path / "artifacts"
    cleanup_root.mkdir()
    storage = Storage(tmp_path / f"directory-restore-race-{secure_dir_fd}.db")
    storage.begin_execution_transaction()
    owned = cleanup_root / "owned"
    storage.ensure_execution_artifact_directory(owned, cleanup_root=cleanup_root)
    displaced_owned = cleanup_root / "displaced-owned"
    owned.rename(displaced_owned)
    owned.mkdir()
    replacement_b = owned.stat(follow_symlinks=False)
    replacement_c: list[tuple[int, int]] = []
    real_no_replace = getattr(storage, "_rename_directory_no_replace", None)

    def collide_before_restore(source, destination, *args, **kwargs):
        destination_name = os.fsdecode(destination)
        if destination_name in {owned.name, os.fspath(owned)} and not replacement_c:
            owned.mkdir()
            collided = owned.stat(follow_symlinks=False)
            replacement_c.append((collided.st_dev, collided.st_ino))
        if real_no_replace is None:
            return os.rename(source, destination, *args, **kwargs)
        return real_no_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(
        storage,
        "_rename_directory_no_replace",
        collide_before_restore,
        raising=False,
    )
    monkeypatch.setattr(
        os,
        "supports_dir_fd",
        set(os.supports_dir_fd) if secure_dir_fd else set(),
    )

    with pytest.raises(RuntimeError, match="quarantine|restore"):
        storage.rollback_execution_transaction()

    assert replacement_c
    current = owned.stat(follow_symlinks=False)
    assert (current.st_dev, current.st_ino) == replacement_c[0]
    quarantined = list(cleanup_root.glob(".web-listening-rollback-*"))
    assert len(quarantined) == 1
    retained = quarantined[0].stat(follow_symlinks=False)
    assert (retained.st_dev, retained.st_ino) == (
        replacement_b.st_dev,
        replacement_b.st_ino,
    )
    assert displaced_owned.is_dir()
    storage.close()


def test_execution_directory_rollback_never_reuses_preexisting_quarantine_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cleanup_root = tmp_path / "artifacts"
    cleanup_root.mkdir()
    quarantine = cleanup_root / ".web-listening-rollback-fixed"
    quarantine.mkdir()
    marker = quarantine / "preexisting.bin"
    marker.write_bytes(b"keep")
    storage = Storage(tmp_path / "directory-quarantine-name.db")
    storage.begin_execution_transaction()
    owned = cleanup_root / "owned"
    storage.ensure_execution_artifact_directory(owned, cleanup_root=cleanup_root)
    monkeypatch.setattr(storage, "_quarantine_name", lambda: quarantine.name)

    with pytest.raises((FileExistsError, RuntimeError)):
        storage.rollback_execution_transaction()

    assert marker.read_bytes() == b"keep"
    assert owned.is_dir()
    storage.close()


@pytest.mark.parametrize("secure_dir_fd", [False, True])
def test_execution_directory_quarantine_effect_then_baseexception_restores_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    secure_dir_fd: bool,
) -> None:
    required = {os.open, os.stat, os.rename, os.rmdir}
    if secure_dir_fd and not required.issubset(os.supports_dir_fd):
        pytest.skip("secure directory-fd rollback is unavailable")

    cleanup_root = tmp_path / "artifacts"
    cleanup_root.mkdir()
    storage = Storage(tmp_path / f"directory-effect-{secure_dir_fd}.db")
    storage.begin_execution_transaction()
    owned = cleanup_root / "owned"
    storage.ensure_execution_artifact_directory(owned, cleanup_root=cleanup_root)
    real_no_replace = storage._rename_directory_no_replace
    primary = KeyboardInterrupt("directory quarantine effect")
    interrupted = False

    def interrupt_after_move(source, destination, *args, **kwargs):
        nonlocal interrupted
        real_no_replace(source, destination, *args, **kwargs)
        if not interrupted:
            interrupted = True
            raise primary

    monkeypatch.setattr(
        storage,
        "_rename_directory_no_replace",
        interrupt_after_move,
    )
    monkeypatch.setattr(
        os,
        "supports_dir_fd",
        set(os.supports_dir_fd) if secure_dir_fd else set(),
    )

    with pytest.raises(KeyboardInterrupt) as caught:
        storage.rollback_execution_transaction()

    assert caught.value is primary
    assert owned.is_dir()
    assert not list(cleanup_root.glob(".web-listening-rollback-*"))
    storage.close()


@pytest.mark.parametrize("lifecycle", ["commit", "rollback", "close"])
def test_execution_directory_journal_nested_lifecycle_closes_descriptors_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lifecycle: str,
) -> None:
    cleanup_root = tmp_path / "artifacts"
    cleanup_root.mkdir()
    storage = Storage(tmp_path / f"directory-{lifecycle}.db")
    storage.begin_execution_transaction()
    storage.begin_execution_transaction()
    directory = cleanup_root / "created-ancestor" / "created-parent"
    storage.ensure_execution_artifact_directory(directory, cleanup_root=cleanup_root)
    descriptors = {
        ownership.descriptor for ownership in storage._execution_created_directories
    }
    close_counts = {descriptor: 0 for descriptor in descriptors}
    real_close = os.close

    def tracked_close(descriptor: int) -> None:
        if descriptor in close_counts:
            close_counts[descriptor] += 1
        real_close(descriptor)

    monkeypatch.setattr(os, "close", tracked_close)
    storage.commit_execution_transaction()
    assert all(close_counts[descriptor] == 0 for descriptor in descriptors)

    if lifecycle == "commit":
        storage.commit_execution_transaction()
        assert directory.is_dir()
    elif lifecycle == "rollback":
        storage.rollback_execution_transaction()
        assert not directory.exists()
    else:
        storage.close()
        assert not directory.exists()

    assert all(close_counts[descriptor] == 1 for descriptor in descriptors)
    if lifecycle != "close":
        storage.close()
    assert all(close_counts[descriptor] == 1 for descriptor in descriptors)


@pytest.mark.parametrize("replacement_kind", ["directory", "symlink"])
def test_execution_directory_rollback_preserves_replacement_and_victim(
    tmp_path: Path,
    replacement_kind: str,
) -> None:
    cleanup_root = tmp_path / "artifacts"
    cleanup_root.mkdir()
    storage = Storage(tmp_path / f"directory-replacement-{replacement_kind}.db")
    storage.begin_execution_transaction()
    directory = cleanup_root / "created-parent"
    storage.ensure_execution_artifact_directory(directory, cleanup_root=cleanup_root)
    displaced = cleanup_root / "displaced-owned-directory"
    directory.rename(displaced)
    victim = cleanup_root / "victim"
    victim.mkdir()
    (victim / "keep.bin").write_bytes(b"keep")
    if replacement_kind == "directory":
        directory.mkdir()
        (directory / "replacement.bin").write_bytes(b"replacement")
    else:
        try:
            directory.symlink_to(victim, target_is_directory=True)
        except OSError:
            storage.rollback_execution_transaction()
            storage.close()
            pytest.skip("directory symlinks are unavailable")

    storage.rollback_execution_transaction()

    assert displaced.is_dir()
    assert (victim / "keep.bin").read_bytes() == b"keep"
    if replacement_kind == "directory":
        assert (directory / "replacement.bin").read_bytes() == b"replacement"
    else:
        assert directory.is_symlink()
    storage.close()


def test_execution_journal_rejects_replaced_inode_before_ownership_transfer(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "journal-replacement.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    publisher_source = cleanup_root / "publisher-source.bin"
    publisher_source.write_bytes(b"publisher-owned")
    target = cleanup_root / "target.bin"
    os.link(publisher_source, target)
    owned = target.stat(follow_symlinks=False)
    target.unlink()
    target.write_bytes(b"replacement")
    replacement = target.stat(follow_symlinks=False)
    assert (replacement.st_dev, replacement.st_ino) != (owned.st_dev, owned.st_ino)
    baseline_db = storage.db_path.read_bytes()
    storage.begin_execution_transaction()
    storage.add_site(Site(url="https://mismatch.example/", name="mismatch"))

    with pytest.raises(ValueError, match="identity"):
        storage.register_execution_created_path(
            target,
            cleanup_root=cleanup_root,
            expected_identity=(owned.st_dev, owned.st_ino),
        )

    storage.rollback_execution_transaction()
    assert storage.db_path.read_bytes() == baseline_db
    after = target.stat(follow_symlinks=False)
    assert target.read_bytes() == b"replacement"
    assert (after.st_dev, after.st_ino) == (replacement.st_dev, replacement.st_ino)
    storage.close()


@pytest.mark.parametrize("replacement_kind", ["file", "symlink"])
def test_execution_journal_rollback_preserves_post_handoff_replacement_and_victim(
    tmp_path: Path, replacement_kind: str
) -> None:
    storage = Storage(tmp_path / f"journal-rollback-{replacement_kind}.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"publisher-owned")
    owned = target.stat(follow_symlinks=False)
    victim = cleanup_root / "victim.bin"
    victim.write_bytes(b"victim")
    storage.begin_execution_transaction()
    storage.register_execution_created_path(
        target,
        cleanup_root=cleanup_root,
        expected_identity=(owned.st_dev, owned.st_ino),
    )
    target.unlink()
    if replacement_kind == "symlink":
        try:
            target.symlink_to(victim.name)
        except OSError as exc:
            storage.rollback_execution_transaction()
            storage.close()
            pytest.skip(f"symlink creation unavailable: {exc}")
        replacement = target.lstat()
    else:
        target.write_bytes(b"replacement")
        replacement = target.stat(follow_symlinks=False)

    storage.rollback_execution_transaction()

    current = target.lstat()
    assert (current.st_dev, current.st_ino) == (
        replacement.st_dev,
        replacement.st_ino,
    )
    if replacement_kind == "symlink":
        assert target.is_symlink()
    else:
        assert target.read_bytes() == b"replacement"
    assert victim.read_bytes() == b"victim"
    storage.close()


def test_execution_rollback_quarantines_name_before_replacement_identity_check(
    tmp_path: Path, monkeypatch
) -> None:
    storage = Storage(tmp_path / "journal-quarantine-race.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"owned")
    owned = target.stat(follow_symlinks=False)
    storage.begin_execution_transaction()
    storage.register_execution_created_path(
        target,
        cleanup_root=cleanup_root,
        expected_identity=(owned.st_dev, owned.st_ino),
    )
    real_rename = os.rename
    swapped = False

    def replace_before_quarantine(source, destination, *args, **kwargs):
        nonlocal swapped
        source_name = os.fspath(source)
        if not swapped and (
            source_name == os.fspath(target) or source_name == target.name
        ):
            swapped = True
            target.unlink()
            target.write_bytes(b"replacement")
        return real_rename(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "rename", replace_before_quarantine)
    supported_dir_fd = set(os.supports_dir_fd)
    supported_dir_fd.discard(real_rename)
    supported_dir_fd.add(replace_before_quarantine)
    monkeypatch.setattr(os, "supports_dir_fd", supported_dir_fd)
    storage.rollback_execution_transaction()

    assert swapped
    assert target.read_bytes() == b"replacement"
    assert not list(cleanup_root.glob(".web-listening-rollback-*"))
    storage.close()


def test_execution_rollback_restore_collision_preserves_both_names_and_surfaces(
    tmp_path: Path, monkeypatch
) -> None:
    storage = Storage(tmp_path / "journal-quarantine-collision.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"owned")
    owned = target.stat(follow_symlinks=False)
    storage.begin_execution_transaction()
    storage.register_execution_created_path(
        target,
        cleanup_root=cleanup_root,
        expected_identity=(owned.st_dev, owned.st_ino),
    )
    target.unlink()
    target.write_bytes(b"replacement-b")
    real_link = os.link
    real_rename = os.rename
    collided = False

    def create_collision() -> None:
        nonlocal collided
        if not collided:
            collided = True
            target.write_bytes(b"replacement-c")

    def collide_before_restore(source, destination, *args, **kwargs):
        nonlocal collided
        source_dir_fd = kwargs.get("src_dir_fd")
        source_location = os.fspath(source)
        if source_dir_fd is not None and Path("/proc/self/fd").is_dir():
            source_location = os.readlink(f"/proc/self/fd/{source_dir_fd}")
        if ".web-listening-rollback-" in source_location:
            create_collision()
        return real_link(source, destination, *args, **kwargs)

    def collide_before_windows_restore(source, destination, *args, **kwargs):
        if ".web-listening-rollback-" in os.fspath(source):
            create_collision()
        return real_rename(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", collide_before_restore)
    monkeypatch.setattr(os, "rename", collide_before_windows_restore)
    supported_dir_fd = set(os.supports_dir_fd)
    supported_dir_fd.discard(real_link)
    supported_dir_fd.discard(real_rename)
    supported_dir_fd.update({collide_before_restore, collide_before_windows_restore})
    monkeypatch.setattr(os, "supports_dir_fd", supported_dir_fd)
    with pytest.raises(RuntimeError, match="quarantine|restore"):
        storage.rollback_execution_transaction()

    assert collided
    assert target.read_bytes() == b"replacement-c"
    quarantines = list(cleanup_root.glob(".web-listening-rollback-*"))
    assert len(quarantines) == 1
    quarantined = list(quarantines[0].iterdir())
    assert len(quarantined) == 1
    assert quarantined[0].read_bytes() == b"replacement-b"
    storage.close()


def test_execution_rollback_serializes_shared_directory_name_transitions(
    tmp_path: Path, monkeypatch
) -> None:
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"owned")
    owned = target.stat(follow_symlinks=False)
    storages = [Storage(tmp_path / f"journal-{index}.db") for index in range(2)]
    for storage in storages:
        storage.begin_execution_transaction()
        storage.register_execution_created_path(
            target,
            cleanup_root=cleanup_root,
            expected_identity=(owned.st_dev, owned.st_ino),
        )
    real_rename = os.rename
    first_entered = threading.Event()
    release_first = threading.Event()
    rename_calls: list[int] = []

    def blocking_rename(source, destination, *args, **kwargs):
        rename_calls.append(threading.get_ident())
        if len(rename_calls) == 1:
            first_entered.set()
            assert release_first.wait(timeout=5)
        return real_rename(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "rename", blocking_rename)
    threads = [
        threading.Thread(target=storage.rollback_execution_transaction)
        for storage in storages
    ]
    threads[0].start()
    assert first_entered.wait(timeout=5)
    threads[1].start()
    threads[1].join(timeout=0.05)
    assert threads[1].is_alive()
    assert len(rename_calls) == 1
    release_first.set()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert len(rename_calls) == 1
    assert not target.exists()
    assert not list(cleanup_root.glob(".web-listening-rollback-*"))
    for storage in storages:
        storage.close()


def test_execution_journal_rejects_symlink_leaf_without_following_victim(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "journal-symlink.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    victim = cleanup_root / "victim.bin"
    victim.write_bytes(b"victim")
    victim_info = victim.stat(follow_symlinks=False)
    target = cleanup_root / "target.bin"
    try:
        target.symlink_to(victim.name)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    storage.begin_execution_transaction()

    with pytest.raises(ValueError, match="identity|regular"):
        storage.register_execution_created_path(
            target,
            cleanup_root=cleanup_root,
            expected_identity=(victim_info.st_dev, victim_info.st_ino),
        )

    storage.rollback_execution_transaction()
    assert target.is_symlink()
    assert victim.read_bytes() == b"victim"
    storage.close()


def test_execution_journal_rejects_lexical_parent_traversal_with_expected_identity(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "journal-traversal.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside")
    outside_info = outside.stat(follow_symlinks=False)
    storage.begin_execution_transaction()

    with pytest.raises(ValueError, match="cleanup root|traversal"):
        storage.register_execution_created_path(
            cleanup_root / ".." / outside.name,
            cleanup_root=cleanup_root,
            expected_identity=(outside_info.st_dev, outside_info.st_ino),
        )

    assert outside.read_bytes() == b"outside"
    storage.rollback_execution_transaction()
    storage.close()


@pytest.mark.parametrize("lifecycle", ["commit", "rollback", "close"])
def test_execution_journal_holds_leaf_descriptor_until_outer_lifecycle(
    tmp_path: Path, monkeypatch, lifecycle: str
) -> None:
    storage = Storage(tmp_path / f"journal-descriptor-{lifecycle}.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"owned")
    expected = target.stat(follow_symlinks=False)
    real_open = Storage._open_anchored_execution_path
    real_close = os.close
    regular_descriptors: list[int] = []
    close_counts: dict[int, int] = {}

    def tracking_open(*args, **kwargs):
        descriptor, opened = real_open(*args, **kwargs)
        regular_descriptors.append(descriptor)
        return descriptor, opened

    def tracking_close(descriptor):
        if descriptor in regular_descriptors:
            close_counts[descriptor] = close_counts.get(descriptor, 0) + 1
        return real_close(descriptor)

    monkeypatch.setattr(
        Storage, "_open_anchored_execution_path", staticmethod(tracking_open)
    )
    monkeypatch.setattr(os, "close", tracking_close)
    storage.begin_execution_transaction()
    storage.begin_execution_transaction()
    storage.register_execution_created_path(
        target,
        cleanup_root=cleanup_root,
        expected_identity=(expected.st_dev, expected.st_ino),
    )

    assert len(regular_descriptors) == 1
    held_descriptor = regular_descriptors[0]
    assert close_counts.get(held_descriptor, 0) == 0
    assert os.fstat(held_descriptor).st_ino == expected.st_ino
    storage.commit_execution_transaction()
    assert close_counts.get(held_descriptor, 0) == 0

    if lifecycle == "commit":
        storage.commit_execution_transaction()
        assert target.read_bytes() == b"owned"
    elif lifecycle == "rollback":
        storage.rollback_execution_transaction()
        assert not target.exists()
    else:
        storage.close()
        assert not target.exists()
    assert close_counts.get(held_descriptor, 0) == 1
    with pytest.raises(OSError):
        os.fstat(held_descriptor)
    if lifecycle != "close":
        storage.close()


@pytest.mark.parametrize("commit_effected", [False, True])
def test_execution_journal_closes_leaf_descriptor_after_commit_base_exception(
    tmp_path: Path, monkeypatch, commit_effected: bool
) -> None:
    storage = Storage(tmp_path / f"journal-commit-fd-{commit_effected}.db")
    real_connection = storage.conn
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"owned")
    expected = target.stat(follow_symlinks=False)
    real_open = Storage._open_anchored_execution_path
    real_close = os.close
    regular_descriptors: list[int] = []
    close_counts: dict[int, int] = {}
    failure = KeyboardInterrupt(f"commit fd effect {commit_effected}")
    close_failure = SystemExit(f"close fd effect {commit_effected}")

    def tracking_open(*args, **kwargs):
        descriptor, opened = real_open(*args, **kwargs)
        regular_descriptors.append(descriptor)
        return descriptor, opened

    def tracking_close(descriptor):
        if descriptor in regular_descriptors:
            close_counts[descriptor] = close_counts.get(descriptor, 0) + 1
            real_close(descriptor)
            raise close_failure
        return real_close(descriptor)

    class CommitFaultConnection:
        def __getattr__(self, name):
            return getattr(real_connection, name)

        @property
        def in_transaction(self):
            return real_connection.in_transaction

        def commit(self):
            if commit_effected:
                real_connection.commit()
            raise failure

    monkeypatch.setattr(
        Storage, "_open_anchored_execution_path", staticmethod(tracking_open)
    )
    monkeypatch.setattr(os, "close", tracking_close)
    storage.begin_execution_transaction()
    storage.register_execution_created_path(
        target,
        cleanup_root=cleanup_root,
        expected_identity=(expected.st_dev, expected.st_ino),
    )
    assert len(regular_descriptors) == 1
    held_descriptor = regular_descriptors[0]
    storage.conn = CommitFaultConnection()

    with pytest.raises(KeyboardInterrupt) as caught:
        storage.commit_execution_transaction()

    assert caught.value is failure
    assert close_counts.get(held_descriptor, 0) == 1
    with pytest.raises(OSError):
        os.fstat(held_descriptor)
    assert target.exists() is commit_effected
    storage.conn = real_connection
    storage.close()


def test_execution_journal_registration_failure_closes_untransferred_descriptor(
    tmp_path: Path, monkeypatch
) -> None:
    storage = Storage(tmp_path / "journal-register-fd-failure.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"replacement")
    actual = target.stat(follow_symlinks=False)
    real_open = Storage._open_anchored_execution_path
    real_close = os.close
    regular_descriptors: list[int] = []
    close_counts: dict[int, int] = {}
    close_failure = SystemExit("registration cleanup failure")

    def tracking_open(*args, **kwargs):
        descriptor, opened = real_open(*args, **kwargs)
        regular_descriptors.append(descriptor)
        return descriptor, opened

    def tracking_close(descriptor):
        if descriptor in regular_descriptors:
            close_counts[descriptor] = close_counts.get(descriptor, 0) + 1
            real_close(descriptor)
            raise close_failure
        return real_close(descriptor)

    monkeypatch.setattr(
        Storage, "_open_anchored_execution_path", staticmethod(tracking_open)
    )
    monkeypatch.setattr(os, "close", tracking_close)
    storage.begin_execution_transaction()
    with pytest.raises(ValueError, match="identity"):
        storage.register_execution_created_path(
            target,
            cleanup_root=cleanup_root,
            expected_identity=(actual.st_dev, actual.st_ino + 1),
        )

    assert len(regular_descriptors) == 1
    held_descriptor = regular_descriptors[0]
    assert close_counts.get(held_descriptor, 0) == 1
    with pytest.raises(OSError):
        os.fstat(held_descriptor)
    storage.rollback_execution_transaction()
    assert target.read_bytes() == b"replacement"
    storage.close()


def test_storage_close_cleanup_failure_does_not_mask_rollback_primary(
    tmp_path: Path, monkeypatch
) -> None:
    storage = Storage(tmp_path / "storage-close-primary.db")
    real_connection = storage.conn
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"owned")
    expected = target.stat(follow_symlinks=False)
    primary = KeyboardInterrupt("rollback primary")
    secondary = SystemExit("connection close cleanup")

    class CloseFaultConnection:
        def __getattr__(self, name):
            return getattr(real_connection, name)

        def close(self):
            real_connection.close()
            raise secondary

    storage.begin_execution_transaction()
    storage.register_execution_created_path(
        target,
        cleanup_root=cleanup_root,
        expected_identity=(expected.st_dev, expected.st_ino),
    )
    real_rollback = storage.rollback_execution_transaction

    def rollback_then_fail():
        real_rollback()
        raise primary

    monkeypatch.setattr(storage, "rollback_execution_transaction", rollback_then_fail)
    storage.conn = CloseFaultConnection()
    with pytest.raises(KeyboardInterrupt) as caught:
        storage.close()

    assert caught.value is primary
    assert not target.exists()


@pytest.mark.skipif(
    os.name != "posix" or not Path("/proc/self/fd").is_dir(),
    reason="native inode-reuse regression requires Linux descriptor semantics",
)
def test_execution_journal_live_descriptor_prevents_native_aba_reuse(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "journal-native-aba.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"owned")
    owned = target.stat(follow_symlinks=False)
    owned_identity = (owned.st_dev, owned.st_ino)
    fd_directory = Path("/proc/self/fd")
    before_fds = len(list(fd_directory.iterdir()))
    storage.begin_execution_transaction()
    storage.register_execution_created_path(
        target,
        cleanup_root=cleanup_root,
        expected_identity=owned_identity,
    )
    assert len(list(fd_directory.iterdir())) == before_fds + 1
    target.unlink()

    reused = False
    for index in range(4096):
        target.write_bytes(f"replacement-{index}".encode())
        current = target.stat(follow_symlinks=False)
        if (current.st_dev, current.st_ino) == owned_identity:
            reused = True
            break
        target.unlink()
    if not target.exists():
        target.write_bytes(b"replacement-final")
    replacement = target.read_bytes()

    storage.rollback_execution_transaction()

    assert not reused
    assert target.read_bytes() == replacement
    assert len(list(fd_directory.iterdir())) == before_fds
    storage.close()


@pytest.mark.skipif(
    os.name != "posix" or not Path("/proc/self/fd").is_dir(),
    reason="native replacement hook requires Linux dir_fd stat semantics",
)
def test_execution_journal_rejects_native_replace_between_open_and_registration(
    tmp_path: Path, monkeypatch
) -> None:
    storage = Storage(tmp_path / "journal-native-register-race.db")
    cleanup_root = tmp_path / "journal-root"
    cleanup_root.mkdir()
    target = cleanup_root / "target.bin"
    target.write_bytes(b"owned")
    owned = target.stat(follow_symlinks=False)
    real_stat = os.stat
    replaced = False
    fd_directory = Path("/proc/self/fd")
    before_fds = len(list(fd_directory.iterdir()))

    def replace_then_stat(path, *args, **kwargs):
        nonlocal replaced
        if (
            not replaced
            and path == target.name
            and kwargs.get("dir_fd") is not None
            and kwargs.get("follow_symlinks") is False
        ):
            replaced = True
            target.unlink()
            target.write_bytes(b"replacement")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", replace_then_stat)
    supported_dir_fd = set(os.supports_dir_fd)
    supported_dir_fd.discard(real_stat)
    supported_dir_fd.add(replace_then_stat)
    monkeypatch.setattr(os, "supports_dir_fd", supported_dir_fd)
    storage.begin_execution_transaction()
    with pytest.raises(ValueError, match="identity|changed"):
        storage.register_execution_created_path(
            target,
            cleanup_root=cleanup_root,
            expected_identity=(owned.st_dev, owned.st_ino),
        )

    storage.rollback_execution_transaction()
    assert replaced
    assert target.read_bytes() == b"replacement"
    assert len(list(fd_directory.iterdir())) == before_fds
    storage.close()


@pytest.mark.parametrize("commit_effected", [False, True])
def test_execution_commit_base_exception_reconciles_database_and_file_ownership(
    tmp_path: Path,
    commit_effected: bool,
) -> None:
    storage = Storage(tmp_path / f"commit-effect-{commit_effected}.db")
    real_connection = storage.conn
    baseline_db = storage.db_path.read_bytes()
    artifact_root = tmp_path / f"commit-effect-{commit_effected}-artifacts"
    artifact_root.mkdir()
    created_parent = artifact_root / "created-parent"
    created = created_parent / "created.bin"
    failure = KeyboardInterrupt(f"commit-effect-{commit_effected}")

    class CommitFaultConnection:
        def __getattr__(self, name):
            return getattr(real_connection, name)

        @property
        def in_transaction(self):
            return real_connection.in_transaction

        def commit(self):
            if commit_effected:
                real_connection.commit()
            raise failure

    storage.begin_execution_transaction()
    storage.add_site(Site(url="https://commit.example/", name="commit"))
    storage.ensure_execution_artifact_directory(
        created_parent, cleanup_root=artifact_root
    )
    created.write_bytes(b"owned")
    storage.register_execution_created_path(created, cleanup_root=artifact_root)
    storage.conn = CommitFaultConnection()

    with pytest.raises(KeyboardInterrupt) as caught:
        storage.commit_execution_transaction()

    assert caught.value is failure
    assert not storage.execution_transaction_active
    assert storage._execution_created_paths == []
    assert storage._execution_created_directories == []
    with sqlite3.connect(storage.db_path) as observer:
        assert observer.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == int(
            commit_effected
        )
    assert created.exists() is commit_effected
    assert created_parent.exists() is commit_effected
    if not commit_effected:
        assert storage.db_path.read_bytes() == baseline_db
    storage.conn = real_connection
    storage.close()


def test_execution_commit_cleanup_failure_does_not_mask_primary_exception(
    tmp_path: Path, monkeypatch
) -> None:
    storage = Storage(tmp_path / "commit-cleanup-failure.db")
    real_connection = storage.conn
    artifact_root = tmp_path / "commit-cleanup-artifacts"
    artifact_root.mkdir()
    created = artifact_root / "created.bin"
    primary = KeyboardInterrupt("primary commit failure")
    secondary = SystemExit(47)

    class CommitFaultConnection:
        def __getattr__(self, name):
            return getattr(real_connection, name)

        @property
        def in_transaction(self):
            return real_connection.in_transaction

        def commit(self):
            raise primary

    storage.begin_execution_transaction()
    storage.add_site(Site(url="https://cleanup.example/", name="cleanup"))
    created.write_bytes(b"owned")
    storage.register_execution_created_path(created, cleanup_root=artifact_root)
    real_rollback = storage.rollback_execution_transaction

    def rollback_then_fail():
        real_rollback()
        raise secondary

    monkeypatch.setattr(storage, "rollback_execution_transaction", rollback_then_fail)
    storage.conn = CommitFaultConnection()
    with pytest.raises(KeyboardInterrupt) as caught:
        storage.commit_execution_transaction()

    assert caught.value is primary
    assert not storage.execution_transaction_active
    assert storage._execution_created_paths == []
    assert not created.exists()
    storage.conn = real_connection
    monkeypatch.setattr(storage, "rollback_execution_transaction", real_rollback)
    storage.close()


@pytest.mark.parametrize("commit_effected", [False, True])
def test_tree_outer_commit_base_exception_reconciles_durable_execution(
    tmp_path: Path, monkeypatch, commit_effected: bool
) -> None:
    seed_url = "https://example.com/public"
    gateway = _governed_gateway(
        _Transport(
            {
                "https://example.com/robots.txt": (404, b"", {}),
                seed_url: (200, b"<main>seed</main>", {"content-type": "text/html"}),
            }
        )
    )
    admitted = gateway.acquire(
        seed_url, run_id="admission", scope_id="commit", content_kind="page"
    )
    storage = Storage(tmp_path / f"tree-commit-{commit_effected}.db")
    real_connection = storage.conn
    artifact_root = tmp_path / f"tree-commit-{commit_effected}-artifacts"
    artifact_root.mkdir()
    created = artifact_root / "created.bin"
    failure = KeyboardInterrupt(f"tree commit effect {commit_effected}")
    scope = CrawlScope(
        site_id=1,
        seed_url=seed_url,
        allowed_origin="https://example.com",
        allowed_page_prefixes=["/"],
        allowed_file_prefixes=["/"],
    )
    tree = TreeCrawler(
        storage=storage,
        acquisition_gateway=gateway,
        initial_outcome=admitted,
        execution_seed_url=seed_url,
    )

    def execution(*args, **kwargs):
        del args, kwargs
        storage.add_site(Site(url=seed_url, name="commit"))
        created.write_bytes(b"owned")
        storage.register_execution_created_path(created, cleanup_root=artifact_root)
        return object()

    class CommitFaultConnection:
        def __getattr__(self, name):
            return getattr(real_connection, name)

        @property
        def in_transaction(self):
            return real_connection.in_transaction

        def commit(self):
            if commit_effected:
                real_connection.commit()
            raise failure

    monkeypatch.setattr(tree, "_bootstrap_scope_in_transaction", execution)
    storage.conn = CommitFaultConnection()
    with pytest.raises(KeyboardInterrupt) as caught:
        tree.bootstrap_scope(scope, download_files=False)

    assert caught.value is failure
    assert not storage.execution_transaction_active
    assert storage._execution_created_paths == []
    with sqlite3.connect(storage.db_path) as observer:
        assert observer.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == int(
            commit_effected
        )
    assert created.exists() is commit_effected
    storage.conn = real_connection
    tree.close()
    storage.close()


def test_tree_artifact_identity_mismatch_refuses_commit_and_preserves_replacement(
    tmp_path: Path, monkeypatch
) -> None:
    seed_url = "https://example.com/public"
    gateway = _governed_gateway(
        _Transport(
            {
                "https://example.com/robots.txt": (404, b"", {}),
                seed_url: (200, b"<main>seed</main>", {"content-type": "text/html"}),
            }
        )
    )
    admitted = gateway.acquire(
        seed_url, run_id="admission", scope_id="mismatch", content_kind="page"
    )
    storage = Storage(tmp_path / "tree-ownership-mismatch.db")
    baseline_db = storage.db_path.read_bytes()
    replacement = tmp_path / "replacement.bin"
    replacement.write_bytes(b"replacement")
    before = replacement.stat(follow_symlinks=False)
    failure = ExecutionArtifactOwnershipError("identity mismatch")
    scope = CrawlScope(
        site_id=1,
        seed_url=seed_url,
        allowed_origin="https://example.com",
        allowed_page_prefixes=["/"],
        allowed_file_prefixes=["/"],
    )
    tree = TreeCrawler(
        storage=storage,
        acquisition_gateway=gateway,
        initial_outcome=admitted,
        execution_seed_url=seed_url,
    )

    def execution(*args, **kwargs):
        del args, kwargs
        storage.add_site(Site(url=seed_url, name="must rollback"))
        raise failure

    monkeypatch.setattr(tree, "_bootstrap_scope_in_transaction", execution)
    with pytest.raises(ExecutionArtifactOwnershipError) as caught:
        tree.bootstrap_scope(scope, download_files=False)

    after = replacement.stat(follow_symlinks=False)
    assert caught.value is failure
    assert storage.db_path.read_bytes() == baseline_db
    assert replacement.read_bytes() == b"replacement"
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert not storage.execution_transaction_active
    tree.close()
    storage.close()


def test_tree_cancellation_rolls_back_execution_rows_and_created_files(
    tmp_path: Path,
    monkeypatch,
) -> None:
    seed_url = "https://example.com/public"
    transport = _Transport(
        {
            "https://example.com/robots.txt": (404, b"", {}),
            seed_url: (200, b"<main>seed</main>", {"content-type": "text/html"}),
        }
    )
    gateway = _governed_gateway(transport)
    admitted = gateway.acquire(
        seed_url, run_id="admission", scope_id="cancel", content_kind="page"
    )
    db_path = tmp_path / "cancel.db"
    storage = Storage(db_path)
    baseline_db = db_path.read_bytes()
    artifact_root = tmp_path / "cancel-artifacts"
    artifact_root.mkdir()
    created = artifact_root / "created.bin"
    scope = CrawlScope(
        site_id=1,
        seed_url=seed_url,
        allowed_origin="https://example.com",
        allowed_page_prefixes=["/"],
        allowed_file_prefixes=["/"],
    )
    tree = TreeCrawler(
        storage=storage,
        acquisition_gateway=gateway,
        initial_outcome=admitted,
        execution_seed_url=seed_url,
    )

    def interrupt(*args, **kwargs):
        del args, kwargs
        storage.add_site(Site(url=seed_url, name="must rollback"))
        created.write_bytes(b"must rollback")
        storage.register_execution_created_path(created, cleanup_root=artifact_root)
        raise KeyboardInterrupt("cancelled")

    monkeypatch.setattr(tree, "_bootstrap_scope_in_transaction", interrupt)
    with pytest.raises(KeyboardInterrupt, match="cancelled"):
        tree.bootstrap_scope(scope, download_files=False)

    assert db_path.read_bytes() == baseline_db
    assert not created.exists()
    tree.close()
    storage.close()


def test_api_uses_one_sealed_authority_after_input_files_change(
    tmp_path: Path,
    monkeypatch,
) -> None:
    original_plan = _scope_plan(max_pages=2)
    original_plan = replace(
        original_plan,
        scope_fingerprint=compute_scope_fingerprint(
            seed_url=original_plan.seed_url,
            allowed_page_prefixes=original_plan.allowed_page_prefixes,
            allowed_file_prefixes=original_plan.allowed_file_prefixes,
            fetch_mode=original_plan.fetch_mode,
        ),
    )
    changed_plan = replace(
        original_plan,
        seed_url="https://changed.example/",
        homepage_url="https://changed.example/",
    )
    scope_path, profile_path = _write_authority(tmp_path, original_plan)
    transport = _Transport(
        {
            "https://example.com/robots.txt": (404, b"", {}),
            "https://example.com/": (
                200,
                b"<main>sealed</main>",
                {"content-type": "text/html"},
            ),
            "https://changed.example/robots.txt": (404, b"", {}),
            "https://changed.example/": (
                200,
                b"<main>changed</main>",
                {"content-type": "text/html"},
            ),
        }
    )
    compiled_gateways: list[GovernedAcquisitionGateway] = []
    compiled_limits: list[int] = []
    load_count = 0
    original_load = staged_workflow.load_monitor_scope_plan

    def load_once(path):
        nonlocal load_count
        load_count += 1
        return original_load(path)

    def compile_once(plan, **kwargs):
        del kwargs
        compiled_limits.append(plan.max_pages)
        gateway = _governed_gateway(transport)
        compiled_gateways.append(gateway)
        if len(compiled_gateways) == 1:
            scope_path.write_text(render_yaml_text(changed_plan), encoding="utf-8")
            profile_path.write_text("profile_id: changed-profile\n", encoding="utf-8")
        return gateway

    handed_gateways: list[object] = []
    original_run_bootstrap = tree_bootstrap_workflow.run_bootstrap

    def record_handoff(**kwargs):
        handed_gateways.append(kwargs["acquisition_gateway"])
        return original_run_bootstrap(**kwargs)

    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "api.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(routes.settings, "db_path", tmp_path / "api.db")
    monkeypatch.setattr(routes.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", load_once)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_once)
    monkeypatch.setattr(staged_workflow, "run_bootstrap", record_handoff)

    response = TestClient(create_app()).post(
        "/api/v1/monitor-scopes/1/bootstrap",
        json={
            "scope_path": str(scope_path),
            "acquisition_profile_path": str(profile_path),
            "max_pages": 1,
            "report_path": str(tmp_path / "api-report.md"),
            "include_summary": True,
            "summary_path": str(tmp_path / "api-summary.md"),
        },
    )

    assert response.status_code == 201, response.text
    assert load_count == 1
    assert len(compiled_gateways) == 1
    assert compiled_limits == [1]
    assert handed_gateways == compiled_gateways
    assert transport.requests.count("https://example.com/") == 1
    assert "https://changed.example/" not in transport.requests


def test_api_robots_rejection_creates_no_job_or_other_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    scope_path, profile_path = _write_authority(tmp_path, _scope_plan())
    db_path = tmp_path / "api.db"
    before = _empty_database(db_path)
    storage_opens = _track_storage_construction(monkeypatch)
    transport = _Transport({"https://example.com/robots.txt": (403, b"", {})})
    compile_count = 0

    def compile_gateway(*args, **kwargs):
        nonlocal compile_count
        del args, kwargs
        compile_count += 1
        return _governed_gateway(transport)

    monkeypatch.setattr(routes.settings, "db_path", db_path)
    monkeypatch.setattr(routes.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        staged_workflow, "_compile_acquisition_gateway", compile_gateway
    )

    response = TestClient(create_app()).post(
        "/api/v1/monitor-scopes/1/bootstrap",
        json={
            "scope_path": str(scope_path),
            "acquisition_profile_path": str(profile_path),
        },
    )

    assert response.status_code == 403
    assert response.json()["reason_code"] == "robots.forbidden"
    assert compile_count == 1
    assert transport.requests == ["https://example.com/robots.txt"]
    assert storage_opens == []
    assert db_path.read_bytes() == before


def test_mcp_robots_rejection_creates_no_job_or_other_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    scope_path, profile_path = _write_authority(tmp_path, _scope_plan())
    db_path = tmp_path / "mcp.db"
    before = _empty_database(db_path)
    storage_opens = _track_storage_construction(monkeypatch)
    transport = _Transport({"https://example.com/robots.txt": (401, b"", {})})
    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        staged_workflow,
        "_compile_acquisition_gateway",
        lambda *a, **k: _governed_gateway(transport),
    )

    result = web_listening_bootstrap_scope(
        str(scope_path),
        acquisition_profile_path=str(profile_path),
        report_path=str(tmp_path / "mcp-report.md"),
    )

    assert result["schema_version"] == "access-rejection-error.v1"
    assert result["reason_code"] == "robots.auth_required"
    assert transport.requests == ["https://example.com/robots.txt"]
    assert storage_opens == []
    assert db_path.read_bytes() == before
    assert not (tmp_path / "mcp-report.md").exists()


def test_historical_archive_a_to_formal_b_and_repeat(tmp_path: Path, monkeypatch) -> None:
    from hashlib import sha256

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    archive_path = samples / "archive-a.json"
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    manifest_path = tmp_path / "manifest.json"
    db_path = tmp_path / "state.db"
    plan = staged_workflow.load_monitor_scope_plan(scope_path)
    seed = plan.seed_url
    page_two = f"{seed}?page=2"
    new_url = "https://example.com/reports/ai-governance"

    def response(name):
        return 200, (samples / name).read_bytes(), {"content-type": "text/html; charset=utf-8"}

    transport = _Transport(
        {
            "https://example.com/robots.txt": (404, b"", {}),
            seed: response("b.html"),
            page_two: response("page-2.html"),
        }
    )
    compiled = []

    def gateway(*args, **kwargs):
        compiled.append(True)
        return _governed_gateway(transport)

    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", gateway)
    runner = CliRunner()

    def invoke(command, *options, code=0):
        result = runner.invoke(
            cli_app, [command, "--scope-path", str(scope_path), "--json", *options]
        )
        assert result.exit_code == code, (result.output, result.exception)
        return json.loads(result.stdout)

    def export(run_id):
        yaml_path, report_path = tmp_path / "manifest.yaml", tmp_path / "manifest.md"
        receipt = invoke(
            "export-manifest", "--run-id", str(run_id),
            "--manifest-json-path", str(manifest_path),
            "--yaml-path", str(yaml_path),
            "--report-path", str(report_path),
        )
        assert receipt["job"]["run_id"] == run_id
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        artifacts = payload["artifacts"]
        report_hash = sha256(report_path.read_bytes()).hexdigest()
        assert {row["kind"]: row["sha256"] for row in artifacts["compatibility_exports"]} == {
            "document_manifest_yaml": sha256(yaml_path.read_bytes()).hexdigest(),
            "document_manifest_markdown": report_hash,
        }
        assert [row["sha256"] for row in artifacts["reports"]] == [report_hash]
        return payload

    archive_options = ["--archive-path", str(archive_path)]
    preview = invoke("preview-historical-baseline", *archive_options)
    assert preview["status"] == "ready"
    assert not db_path.exists()
    first_import = invoke("import-historical-baseline", *archive_options)
    baseline = first_import["baseline"]
    assert first_import["status"] == "imported"
    assert first_import["target_requests"] == 0
    assert first_import["new_discoveries"] == 0
    assert baseline["scope_id"] == 1
    assert len(baseline["pages"]) == 2
    assert baseline["imported_at"] > "2026-11-10"
    replay = invoke("import-historical-baseline", *archive_options)
    assert replay["status"] == "already_imported"
    assert baseline == replay["baseline"]
    assert compiled == transport.requests == []

    with closing(Storage(db_path)) as storage:
        assert len(storage.list_tracked_pages(baseline["scope_id"])) == 2
        raw = storage.get_historical_page_bytes(baseline["pages"][0]["snapshot_id"])
        assert raw == (samples / "a.html").read_bytes()
        report = staged_workflow.build_tracking_report(scope_path, storage=storage, run_id=baseline["run_id"])
        assert report.pages_seen == 2
        assert report.new_pages == report.changed_pages == report.missing_pages == []
    a = export(baseline["run_id"])
    assert all(item["item_state"] == "existing" for item in a["discovered_items"])
    assert all(item["item_state"] == "existing" for item in a["extensions"]["directory_entries"])
    assert a["extensions"]["historical_baseline"] == baseline

    run_options = ["--acquisition-profile-path", str(profile_path), "--report-path", str(tmp_path / "run.md")]
    admitted_html = transport.responses[seed]
    transport.responses[seed] = (
        200, b"The directory is temporarily served as a plain text notice.", {"content-type": "text/plain"},
    )
    notice_run_id = invoke("run-scope", *run_options)["job"]["run_id"]
    assert export(notice_run_id)["discovered_items"] == []
    transport.responses[seed] = admitted_html
    transport.requests.clear()
    b_run_id = invoke("run-scope", *run_options)["job"]["run_id"]
    b = export(b_run_id)
    assert transport.requests == ["https://example.com/robots.txt", seed, page_two]
    new, = [item for item in b["discovered_items"] if item["item_state"] == "new"]
    assert new["url"] == new_url
    current = new["metadata"]["snapshot"]
    prior = new["metadata"]["prior_snapshot"]
    assert (current["origin"], current["run_id"], current["snapshot_id"]) == (
        "governed_run", b_run_id, new["metadata"]["snapshot_id"],
    )
    assert current["observed_at"] == new["observed_at"]
    assert current["observed_at"] > prior["observed_at"]
    assert prior["origin"] == "external_archive"
    assert prior["observed_at"] == "2026-11-10T14:30:00Z"
    assert prior["archive_source"] == baseline["archive_source"]
    assert prior["snapshot_id"] == baseline["pages"][0]["snapshot_id"]
    assert prior["run_id"] == baseline["run_id"]
    assert "published_at" not in prior and "first_ingested_at" not in prior
    entry, = [row for row in b["extensions"]["directory_entries"] if row["item_state"] == "new"]
    assert entry["target_url"] == new_url
    assert entry["prior_snapshot_id"] == prior["snapshot_id"]
    repeated_id = invoke("run-scope", *run_options)["job"]["run_id"]
    assert not any(item["item_state"] == "new" for item in export(repeated_id)["discovered_items"])
    replayed_b = export(b_run_id)
    assert replayed_b["discovered_items"] == b["discovered_items"]
    assert replayed_b["extensions"]["directory_entries"] == b["extensions"]["directory_entries"]
    assert export(baseline["run_id"])["discovered_items"] == a["discovered_items"]

    current_html = (samples / "b.html").read_bytes().replace(
        b'<li><a href="/reports/insurance-ai-survey">Insurance AI Survey</a></li>',
        b"",
    )
    transport.responses[seed] = (200, current_html, {"content-type": "text/html"})
    transport.responses[page_two] = (503, b"", {})
    partial_run_id = invoke("run-scope", *run_options, code=1)["job"]["run_id"]
    assert not any(item["item_state"] == "missing" for item in export(partial_run_id)["discovered_items"])
    transport.responses[page_two] = response("page-2.html")
    full_run_id = invoke("run-scope", *run_options)["job"]["run_id"]
    missing, = [item for item in export(full_run_id)["discovered_items"] if item["item_state"] == "missing"]
    assert missing["url"] == "https://example.com/reports/insurance-ai-survey"

    different_scope = tmp_path / "scope-with-different-budget.yaml"
    different_scope.write_text(render_yaml_text(replace(plan, max_depth=2)), encoding="utf-8")
    with pytest.raises(ValueError, match="differs from its imported historical baseline"):
        staged_workflow.run_scope(
            scope_path=different_scope,
            acquisition_profile_path=profile_path,
            report_path=tmp_path / "unexpected-run.md",
        )


def _historical_cli(scope_path: Path, command: str, *options, code=0):
    result = CliRunner().invoke(
        cli_app, [command, "--scope-path", str(scope_path), "--json", *options],
    )
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.stdout)


def _export_historical_cli(scope_path: Path, run_id: int, tmp_path: Path):
    path = tmp_path / f"manifest-{run_id}.json"
    receipt = _historical_cli(
        scope_path, "export-manifest", "--run-id", str(run_id),
        "--manifest-json-path", str(path),
        "--yaml-path", str(tmp_path / "manifest.yaml"),
        "--report-path", str(tmp_path / "manifest.md"),
    )
    assert receipt["job"]["run_id"] == run_id
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("unchanged_runs", [0, 2])
def test_historical_soa_projection_replays_verified_report_change(tmp_path: Path, monkeypatch, unchanged_runs):
    from web_listening.contracts import AcquisitionBatchResultV2

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "soa-scope.yaml"
    archive_path = samples / "soa-archive-a.json"
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    shared_url = "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/"
    new_url = "https://www.soa.org/resources/research-reports/2026/ai-life-uw-transition/"
    robot_url = "https://www.soa.org/robots.txt"
    transport = _Transport({
        robot_url: (404, b"", {}),
        seed: (200, (samples / "soa-a.html").read_bytes(), {"content-type": "text/html"}),
    })
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        staged_workflow, "_compile_acquisition_gateway",
        lambda *args, **kwargs: _governed_gateway(transport, site_url=seed),
    )

    receipt = _historical_cli(scope_path, "import-historical-baseline", "--archive-path", str(archive_path))
    assert receipt["status"] == "imported"
    assert receipt["new_discoveries"] == 0
    assert transport.requests == []
    baseline = receipt["baseline"]
    assert baseline["pages"][0]["observed_at"] == "2026-07-13T02:49:16Z"
    assert baseline["pages"][0]["original_url"] == seed
    assert "20260713024916id_" in baseline["archive_source"]
    before = _export_historical_cli(scope_path, baseline["run_id"], tmp_path)
    assert [(item["url"], item["item_state"]) for item in before["discovered_items"]] == [(shared_url, "existing")]

    run_options = ["--acquisition-profile-path", str(profile_path), "--report-path", str(tmp_path / "run.md")]
    client = TestClient(create_app())
    for run_id, expected in enumerate(["unchanged"] * unchanged_runs + ["updated"], start=2):
        if expected == "updated":
            transport.responses[seed] = (200, (samples / "soa-b.html").read_bytes(), {"content-type": "text/html"})
        delivery = _historical_cli(scope_path, "run-scope", *run_options)
        job = delivery["job"]
        v1 = delivery["acquisition_result"]
        v2 = delivery["acquisition_result_v2"]
        outcome = AcquisitionBatchResultV2.model_validate_json(json.dumps(v2))
        assert job["run_id"] == run_id
        assert outcome.run_id == v1["run_id"] == f"scope-run-{run_id}"
        assert outcome.status == v1["status"] == "succeeded"
        assert outcome.summary.model_dump() == {"checked": 1, "succeeded": 1, "failed": 0}
        assert outcome.counts.valid_snapshots == 1
        site, = outcome.dispositions
        assert site.disposition == expected
        assert site.site_key == "soa"
        assert str(site.requested_url) == seed
        assert site.artifact_id == f"scope-run-{run_id}:report"
        finished_at = datetime.fromisoformat(job["finished_at"])
        assert finished_at >= datetime.fromisoformat(job["started_at"])
        assert finished_at.utcoffset() == timedelta(0)
        saved = client.get(f"/api/v1/jobs/{job['job_id']}/payload")
        assert saved.status_code == 200, saved.text
        assert saved.json()["acquisition_result_v2"] == v2
        if expected == "unchanged":
            manifest = _export_historical_cli(scope_path, run_id, tmp_path)
            assert [(item["url"], item["item_state"]) for item in manifest["discovered_items"]] == [
                (shared_url, "existing"),
            ]

    current_id = job["run_id"]
    after = _export_historical_cli(scope_path, current_id, tmp_path)
    assert after["run"]["parent_run_id"] == str(current_id)
    new, = [item for item in after["discovered_items"] if item["item_state"] == "new"]
    assert new["url"] == new_url
    if not unchanged_runs:
        current = new["metadata"]["snapshot"]
        prior = new["metadata"]["prior_snapshot"]
        assert current["origin"] == "governed_run"
        assert current["page_url"] == seed
        assert current["observed_at"] > prior["observed_at"] == "2026-07-13T02:49:16Z"
        assert prior["origin"] == "external_archive"
        assert prior["snapshot_id"] == baseline["pages"][0]["snapshot_id"]

    repeat_id = _historical_cli(scope_path, "run-scope", *run_options)["job"]["run_id"]
    repeat = _export_historical_cli(scope_path, repeat_id, tmp_path)
    assert all(item["item_state"] == "existing" for item in repeat["discovered_items"])
    assert _export_historical_cli(scope_path, current_id, tmp_path)["discovered_items"] == after["discovered_items"]
    assert transport.requests == [robot_url, seed] * (unchanged_runs + 2)


@pytest.mark.parametrize("scenario", ["robots", "quality", "zero_snapshots"])
def test_run_without_usable_evidence_has_no_v2_success(tmp_path: Path, monkeypatch, scenario):
    plan = replace(_scope_plan(), allowed_page_prefixes=["/research"], max_depth=1)
    plan = replace(plan, scope_fingerprint=staged_workflow.scope_identity_fingerprint(plan))
    scope_path, profile = _write_authority(tmp_path, plan)
    seed = plan.seed_url
    robots = f"{seed}robots.txt"
    headers = {"content-type": "text/html"}
    transport = _Transport({
        robots: (404, b"", {}),
        seed: (200, b'<main><a href="/research">Research</a></main>', headers),
        f"{seed}research": (200, b"<main>Research directory</main>", headers),
    })
    min_words = 0

    def compile_gateway(*args, **kwargs):
        gateway = _governed_gateway(transport)
        gateway.plan.quality_gates["min_words"] = min_words
        return gateway

    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_gateway)
    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md")]
    _historical_cli(scope_path, "bootstrap-scope", *options)
    assert transport.requests == [robots, seed, f"{seed}research"]
    transport.requests.clear()

    if scenario == "robots":
        transport.responses[robots] = (200, b"User-agent: *\nDisallow: /\n", {"content-type": "text/plain"})
    elif scenario == "quality":
        min_words = 1000
    else:
        transport.responses[seed] = (200, b"<main>Homepage with no research links</main>", headers)
    delivery = _historical_cli(scope_path, "run-scope", *options, code=0 if scenario == "zero_snapshots" else 1)
    if scenario == "robots":
        assert delivery["schema_version"] == "access-rejection-error.v1"
        assert delivery["reason_code"] == "robots.disallowed"
        assert "acquisition_result_v2" not in delivery
        assert transport.requests == [robots]
        return

    outcome = delivery["acquisition_result_v2"]
    assert outcome["counts"]["valid_snapshots"] == 0
    assert outcome["summary"] == {"checked": 1, "succeeded": 0, "failed": 1}
    site, = outcome["dispositions"]
    assert site["disposition"] == "failed"
    assert "artifact_id" not in site
    if scenario == "quality":
        assert delivery["job"]["run_id"] is None
        assert site["reason"] == "capture.failed_quality_gate"
    else:
        assert outcome["run_id"] == f"scope-run-{delivery['job']['run_id']}"
        assert site["reason"] == "scope.no_observations"


def test_historical_import_survives_a_stale_formal_run(tmp_path: Path, monkeypatch):
    from web_listening.blocks.historical_baseline import import_historical_baseline

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    plan = staged_workflow.load_monitor_scope_plan(scope_path)
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    db = tmp_path / "state.db"
    with closing(Storage(db)) as storage:
        site = storage.add_site(Site(url=plan.seed_url, name=f"{plan.display_name} Tree"))
        scope = storage.add_crawl_scope(CrawlScope(
            site_id=site.id, seed_url=plan.seed_url, allowed_origin="https://example.com",
            allowed_page_prefixes=plan.allowed_page_prefixes, allowed_file_prefixes=plan.allowed_file_prefixes,
        ))
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        plan.seed_url: (200, (samples / "b.html").read_bytes(), {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    original_lookup = staged_workflow.find_scope_for_plan
    receipts = []

    def import_after_scope_read(storage, plan):
        found = original_lookup(storage, plan)
        assert found[1].is_initialized is False
        receipts.append(import_historical_baseline(
            scope_path=scope_path, archive_path=samples / "archive-a.json", db_path=db,
        ))
        return found

    monkeypatch.setattr(staged_workflow, "find_scope_for_plan", import_after_scope_read)
    with pytest.raises(ValueError, match="not initialized"):
        staged_workflow.run_scope(scope_path=scope_path, acquisition_profile_path=profile_path)

    imported, = receipts
    assert imported["status"] == "imported"
    with closing(Storage(db)) as storage:
        current = storage.get_crawl_scope(scope.id)
        assert current.is_initialized
        assert current.baseline_run_id == imported["baseline"]["run_id"]


@pytest.mark.parametrize("tracking_query", [False, True])
def test_historical_partial_capture_does_not_withdraw_downloaded_url(
    tmp_path: Path, monkeypatch, tracking_query,
):
    import base64
    import hashlib
    from io import BytesIO
    import shutil

    from pypdf import PdfWriter

    original = Path(__file__).parent / "fixtures" / "historical_baseline"
    samples = tmp_path / "historical"
    shutil.copytree(original, samples)
    archive_path = samples / "archive-a.json"
    scope_path = samples / "scope.yaml"
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    page_two = f"{seed}?page=2"
    file_url = "https://example.com/reports/shared-historical.pdf"
    href = "/reports/shared-historical.pdf" + ("?utm_source=mail" if tracking_query else "")
    shared_link = f'<a href="{href}">Common report</a>'.encode()
    descriptor = json.loads(archive_path.read_text(encoding="utf-8"))
    responses = {"https://example.com/robots.txt": (404, b"", {})}
    for member in descriptor["pages"]:
        path = samples / member["path"]
        linked = path.read_bytes().replace(b"</main>", shared_link + b"</main>")
        path.write_bytes(linked)
        member["sha256"] = hashlib.sha256(linked).hexdigest()
        responses[member["original_url"]] = (200, linked, {"content-type": "text/html"})
    archive_path.write_text(json.dumps(descriptor), encoding="utf-8")
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buffer = BytesIO()
    writer.write(buffer)
    pdf = buffer.getvalue()
    responses[file_url] = (200, pdf, {"content-type": "application/pdf"})
    transport = _Transport(responses)

    def compile_with_pdf(*args, **kwargs):
        gateway = _governed_gateway(transport)
        execute = gateway.registry.execute

        def execute_binary(request):
            result = execute(request)
            if str(request.url) != file_url:
                return result
            return result.model_copy(update={"content": result.content.model_copy(update={
                "text": base64.b64encode(pdf).decode("ascii"),
                "metadata": {"representation": "base64", "sha256_scope": "decoded-bytes"},
            })})

        gateway.registry.execute = execute_binary
        return gateway

    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow.settings, "downloads_dir", tmp_path / "downloads")
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_with_pdf)
    imported = _historical_cli(scope_path, "import-historical-baseline", "--archive-path", str(archive_path))
    assert imported["status"] == "imported"

    options = [
        "--acquisition-profile-path", str(profile_path), "--report-path", str(tmp_path / "run.md"),
        "--download-files",
    ]
    first_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    first = _export_historical_cli(scope_path, first_id, tmp_path)
    assert any(asset["url"] == file_url for asset in first["downloaded_assets"])
    pdf_rows = [item for item in first["discovered_items"] if "/reports/shared-historical.pdf" in item["url"]]
    assert [(item["url"], item["item_state"]) for item in pdf_rows] == [(file_url, "existing")]
    assert first["status"]["counts"]["changed_items"] == 0
    assert "New files: `0`" in (tmp_path / "run.md").read_text(encoding="utf-8")
    with closing(Storage(tmp_path / "state.db")) as storage:
        report = staged_workflow.build_tracking_report(scope_path, storage=storage, run_id=first_id)
        assert report.new_files == []

    original_second = responses[page_two][1]
    root_without_pdf = responses[seed][1].replace(shared_link, b"")
    root_without_next = root_without_pdf.replace(b'<p><a rel="next" href="?page=2">Next page</a></p>', b"")
    assert root_without_next != root_without_pdf
    report_path = tmp_path / "run.md"
    responses[seed] = (200, root_without_next, {"content-type": "text/html"})
    transport.requests.clear()
    unvisited_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    unvisited = _export_historical_cli(scope_path, unvisited_id, tmp_path)
    assert page_two not in transport.requests and file_url not in transport.requests
    assert not any(item["item_state"] == "missing" for item in unvisited["discovered_items"])
    assert unvisited["status"]["counts"]["changed_items"] == 1
    unvisited_report = report_path.read_text(encoding="utf-8")
    assert "Missing pages: `0`" in unvisited_report and "Missing files: `0`" in unvisited_report

    responses[seed] = (200, root_without_pdf, {"content-type": "text/html"})
    responses[page_two] = (503, b"", {})
    partial_id = _historical_cli(scope_path, "run-scope", *options, code=1)["job"]["run_id"]
    partial = _export_historical_cli(scope_path, partial_id, tmp_path)
    assert not any(item["url"] == file_url and item["item_state"] == "missing" for item in partial["discovered_items"])

    responses[page_two] = (404, b"", {})
    _historical_cli(scope_path, "run-scope", *options, code=1)
    confirmed_report = report_path.read_text(encoding="utf-8")
    assert "Missing pages: `1`" in confirmed_report and "Missing files: `0`" in confirmed_report

    responses[page_two] = (200, original_second.replace(shared_link, b""), {"content-type": "text/html"})
    full_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    full = _export_historical_cli(scope_path, full_id, tmp_path)
    assert any(item["url"] == file_url and item["item_state"] == "missing" for item in full["discovered_items"])
    assert "Missing files: `1`" in report_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("report_suffix", ["", ".pdf"])
def test_historical_coverage_includes_newer_linked_pages(tmp_path: Path, monkeypatch, report_suffix):
    import base64
    import shutil

    from web_listening.blocks.monitor_scope_planner import compute_semantic_scope_fingerprint

    original = Path(__file__).parent / "fixtures" / "historical_baseline"
    samples = tmp_path / "sample"
    shutil.copytree(original, samples)
    scope_path = samples / "scope.yaml"
    archive_path = samples / "archive-a.json"
    plan = replace(staged_workflow.load_monitor_scope_plan(scope_path), max_pages=3)
    scope_path.write_text(render_yaml_text(plan), encoding="utf-8")
    descriptor = json.loads(archive_path.read_text(encoding="utf-8"))
    descriptor["scope_fingerprint"] = compute_semantic_scope_fingerprint(plan)
    archive_path.write_text(json.dumps(descriptor), encoding="utf-8")
    seed = plan.seed_url
    third = f"{seed}?page=3"
    shared = "https://example.com/reports/insurance-ai-survey"
    seed_link = b'<li><a href="/reports/insurance-ai-survey">Insurance AI Survey</a></li>'
    third_link = b'<a href="/reports/insurance-ai-survey">Same survey</a>'
    grown_seed = (samples / "a.html").read_bytes().replace(
        b"</main>", b'<a href="?page=3">More results</a></main>',
    )
    new_report_path = f"/reports/third-research{report_suffix}"
    new_report = f"https://example.com{new_report_path}"
    new_link = f'<a href="{new_report_path}">New report on page three</a>'.encode()
    third_body = b"<html><body><h1>Page three</h1><p>Reports</p>" + third_link + new_link + b"</body></html>"

    def html(body):
        return 200, body, {"content-type": "text/html"}

    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: html(grown_seed),
        f"{seed}?page=2": html((samples / "page-2.html").read_bytes()),
        third: html(third_body),
    })
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    pdf = b"%PDF-1.7\nfixture"
    if report_suffix:
        transport.responses[new_report] = (200, pdf, {"content-type": "application/pdf"})

    def compile_with_report(*args, **kwargs):
        gateway = _governed_gateway(transport, budget_limit=12)
        if report_suffix:
            execute = gateway.registry.execute

            def execute_binary(request):
                result = execute(request)
                if str(request.url) != new_report:
                    return result
                return result.model_copy(update={"content": result.content.model_copy(update={
                    "text": base64.b64encode(pdf).decode("ascii"),
                    "metadata": {"representation": "base64", "sha256_scope": "decoded-bytes"},
                })})

            gateway.registry.execute = execute_binary
        return gateway

    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_with_report)
    imported = _historical_cli(scope_path, "import-historical-baseline", "--archive-path", str(archive_path))
    assert imported["status"] == "imported"
    options = ["--acquisition-profile-path", str(profile_path), "--report-path", str(tmp_path / "run.md")]

    def states(*, code=0):
        run_id = _historical_cli(scope_path, "run-scope", *options, code=code)["job"]["run_id"]
        manifest = _export_historical_cli(scope_path, run_id, tmp_path)
        shared_items = [item["item_state"] for item in manifest["discovered_items"] if item["url"] == shared]
        return run_id, shared_items, manifest["discovered_items"]

    first_run, shared_items, first = states()
    assert shared_items == ["existing"]
    added, = [item for item in first if item["url"] == new_report and item["item_state"] == "new"]
    evidence = added["metadata"]
    assert evidence["snapshot"]["origin"] == "governed_run"
    assert evidence["snapshot"]["page_url"] == third
    assert evidence["prior_snapshot_id"] is None
    prior = evidence["prior_snapshot"]
    baseline = imported["baseline"]
    assert prior["origin"] == "external_archive"
    assert prior["comparison_role"] == "archive_inventory"
    assert prior["run_id"] == baseline["run_id"]
    assert prior["snapshot_id"] is None
    assert prior["snapshot_ids"] == [page["snapshot_id"] for page in baseline["pages"]]
    assert prior["observed_at"] == max(page["observed_at"] for page in baseline["pages"])
    if report_suffix:
        assert evidence["file_observation_id"] is not None
    assert not any(item["item_state"] == "new" for item in states()[2])
    assert _export_historical_cli(scope_path, first_run, tmp_path)["discovered_items"] == first

    unlinked = grown_seed.replace(b'<a href="?page=3">More results</a>', b"")
    assert unlinked != grown_seed
    transport.responses[seed] = html(unlinked)
    transport.requests.clear()
    _, _, after_unlink = states()
    assert third not in transport.requests
    assert not any(item["url"] == new_report and item["item_state"] == "missing" for item in after_unlink)
    run_report = (tmp_path / "run.md").read_text(encoding="utf-8")
    assert "Missing pages: `0`" in run_report and "Missing files: `0`" in run_report

    transport.responses[seed] = html(grown_seed.replace(seed_link, b""))
    transport.responses[third] = (503, b"", {})
    partial, result, _ = states(code=1)
    assert result == []
    transport.responses[third] = html(third_body)
    assert states()[1] == ["existing"]
    transport.responses[third] = html(third_body.replace(third_link, b""))
    assert states()[1] == ["missing"]
    assert not any(
        item["url"] == shared and item["item_state"] == "missing"
        for item in _export_historical_cli(scope_path, partial, tmp_path)["discovered_items"]
    )


@pytest.mark.parametrize("live_xhtml", [False, True])
def test_historical_xhtml_inventory_and_live_pagination(tmp_path: Path, monkeypatch, live_xhtml):
    import hashlib
    import shutil

    original = Path(__file__).parent / "fixtures" / "historical_baseline"
    samples = tmp_path / "sample"
    shutil.copytree(original, samples)
    scope_path = samples / "scope.yaml"
    archive_path = samples / "archive-a.json"
    descriptor = json.loads(archive_path.read_text(encoding="utf-8"))
    seed, page_two = [page["original_url"] for page in descriptor["pages"]]
    old_url = "https://example.com/reports/older-xhtml"
    new_url = "https://example.com/reports/newer-xhtml"
    first = '<a href="/reports/older-xhtml">Existing report</a><a rel="next" href="?page=2">More</a>'
    second = f'<a rel="prev" href="{seed}">Back</a>'
    added = '<a href="/reports/newer-xhtml">New report</a>'

    def document(entries, xhtml):
        prefix = '<?xml version="1.0" encoding="UTF-8"?>\n' if xhtml else "<!doctype html>\n"
        return (prefix + '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Research</title></head>'
                f"<body><main><h1>Research</h1>{entries}</main></body></html>").encode()

    for page, entries in zip(descriptor["pages"], (first, second)):
        captured = document(entries, True)
        (samples / page["path"]).write_bytes(captured)
        page["sha256"] = hashlib.sha256(captured).hexdigest()
    archive_path.write_text(json.dumps(descriptor), encoding="utf-8")
    content_type = "application/xhtml+xml" if live_xhtml else "text/html"
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, document(first + added, live_xhtml), {"content-type": content_type}),
        page_two: (200, document(second, live_xhtml), {"content-type": content_type}),
    })
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))

    receipt = _historical_cli(scope_path, "import-historical-baseline", "--archive-path", str(archive_path))
    assert receipt["status"] == "imported"
    assert transport.requests == []
    baseline = _export_historical_cli(scope_path, receipt["baseline"]["run_id"], tmp_path)
    assert {item["url"] for item in baseline["discovered_items"]} == {seed, page_two, old_url}
    assert {item["item_state"] for item in baseline["discovered_items"]} == {"existing"}

    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md")]
    run_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    compared = _export_historical_cli(scope_path, run_id, tmp_path)
    new, = [item for item in compared["discovered_items"] if item["item_state"] == "new"]
    assert new["url"] == new_url
    assert new["metadata"]["prior_snapshot"]["snapshot_id"] == receipt["baseline"]["pages"][0]["snapshot_id"]
    assert page_two in transport.requests

    repeat_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    repeated = _export_historical_cli(scope_path, repeat_id, tmp_path)
    assert {item["item_state"] for item in repeated["discovered_items"]} == {"existing"}
    assert _export_historical_cli(scope_path, run_id, tmp_path)["discovered_items"] == compared["discovered_items"]


def test_historical_redirect_keeps_directory_identity_and_asset_destination(tmp_path: Path, monkeypatch):
    import base64
    from io import BytesIO

    from pypdf import PdfWriter

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    source = "https://example.com/reports/annual.pdf"
    destination = "https://example.com/reports/annual-edition.pdf"
    def pdf_body(width):
        writer = PdfWriter()
        writer.add_blank_page(width=width, height=72)
        buffer = BytesIO()
        writer.write(buffer)
        return buffer.getvalue()

    pdf = pdf_body(72)
    source_link = b'<a href="/reports/annual.pdf">Annual report</a>'
    linked = (samples / "a.html").read_bytes().replace(b"</main>", source_link + b"</main>")
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, linked, {"content-type": "text/html"}),
        f"{seed}?page=2": (200, (samples / "page-2.html").read_bytes(), {"content-type": "text/html"}),
        source: (302, b"", {"location": destination}),
        destination: (200, pdf, {"content-type": "application/pdf"}),
    })

    def compile_with_pdf(*args, **kwargs):
        gateway = _governed_gateway(transport)
        execute = gateway.registry.execute

        def execute_binary(request):
            result = execute(request)
            if result.content is None or result.content.media_type != "application/pdf":
                return result
            body = transport.responses[str(result.final_url)][1]
            return result.model_copy(update={"content": result.content.model_copy(update={
                "text": base64.b64encode(body).decode("ascii"),
                "metadata": {"representation": "base64", "sha256_scope": "decoded-bytes"},
            })})

        gateway.registry.execute = execute_binary
        return gateway

    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow.settings, "downloads_dir", tmp_path / "documents")
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_with_pdf)
    imported = _historical_cli(
        scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"),
    )
    assert imported["status"] == "imported"
    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md"), "--download-files"]

    def run(*, code=0):
        run_id = _historical_cli(scope_path, "run-scope", *options, code=code)["job"]["run_id"]
        manifest = _export_historical_cli(scope_path, run_id, tmp_path)
        pdf_items = {item["url"]: item for item in manifest["discovered_items"] if item["url"].endswith(".pdf")}
        return run_id, manifest, pdf_items

    first_id, first, items = run()
    assert [(url, item["item_state"]) for url, item in items.items()] == [(source, "new")]
    assert items[source]["metadata"]["download_url"] == destination
    asset, = first["downloaded_assets"]
    assert asset["url"] == destination
    assert asset["source_item_id"] == items[source]["item_id"]
    assert run()[2][source]["item_state"] == "existing"

    transport.responses[destination] = (503, b"", {})
    failed = run(code=1)[2]
    assert [(url, item["item_state"]) for url, item in failed.items()] == [(source, "existing")]
    assert _export_historical_cli(scope_path, first_id, tmp_path)["discovered_items"] == first["discovered_items"]

    transport.responses[destination] = (200, pdf, {"content-type": "application/pdf"})
    rotated = "https://example.com/reports/annual-edition-2.pdf"
    transport.responses[source] = (302, b"", {"location": rotated})
    transport.responses[rotated] = (200, pdf, {"content-type": "application/pdf"})
    rotated_id, repeated, repeated_items = run()
    assert repeated_items[source]["item_state"] == "existing"
    assert repeated_items[source]["item_id"] == items[source]["item_id"]
    assert repeated_items[source]["metadata"]["download_url"] == rotated
    assert [asset["url"] for asset in repeated["downloaded_assets"]] == [rotated]
    assert repeated["status"]["counts"]["changed_items"] == 0
    db_path = tmp_path / "state.db"
    with closing(Storage(db_path)) as storage:
        tracking = staged_workflow.build_tracking_report(scope_path, storage=storage, run_id=rotated_id)
    assert not (tracking.new_files or tracking.changed_files or tracking.missing_files)
    assert [document["download_url"] for document in tracking.documents] == [rotated]

    latest_pdf = pdf_body(144)
    transport.responses[rotated] = (200, latest_pdf, {"content-type": "application/pdf"})
    changed_id, changed, changed_items = run()
    assert changed_items[source]["item_state"] == "changed"
    assert changed["status"]["counts"]["changed_items"] == 1
    with closing(Storage(db_path)) as storage:
        tracking = staged_workflow.build_tracking_report(scope_path, storage=storage, run_id=changed_id)
    assert [(row["url"], row["download_url"]) for row in tracking.changed_files] == [(source, rotated)]

    transport.responses[seed] = (200, linked.replace(source_link, b""), {"content-type": "text/html"})
    missing_id, first_absence, missing_items = run()
    assert [(url, item["item_state"]) for url, item in missing_items.items()] == [(source, "missing")]
    assert missing_items[source]["metadata"]["download_url"] == rotated
    assert "Missing files: `1`" in (tmp_path / "run.md").read_text(encoding="utf-8")
    repeated_absence_id, repeated_absence, repeated_absence_items = run()
    assert repeated_absence_items == {}
    assert repeated_absence["status"]["counts"]["changed_items"] == 0
    assert "Missing files: `0`" in (tmp_path / "run.md").read_text(encoding="utf-8")
    with closing(Storage(db_path)) as storage:
        first_tracking = staged_workflow.build_tracking_report(scope_path, storage=storage, run_id=missing_id)
        second_tracking = staged_workflow.build_tracking_report(scope_path, storage=storage, run_id=repeated_absence_id)
    assert [(row["url"], row["last_seen_run_id"]) for row in first_tracking.missing_files] == [(source, changed_id)]
    assert not second_tracking.missing_files
    assert _export_historical_cli(scope_path, missing_id, tmp_path)["discovered_items"] == first_absence["discovered_items"]
    earlier = _export_historical_cli(scope_path, first_id, tmp_path)
    assert earlier["discovered_items"] == first["discovered_items"]
    assert earlier["downloaded_assets"] == first["downloaded_assets"]

    direct_link = b'<a href="/reports/annual-edition.pdf">Independent edition</a>'
    transport.responses[seed] = (200, linked.replace(b"</main>", direct_link + b"</main>"), {"content-type": "text/html"})
    independently_linked = run()[2]
    assert {url: item["item_state"] for url, item in independently_linked.items()} == {
        source: "existing", destination: "new",
    }


@pytest.mark.parametrize(("title", "heading"), [
    ("404 - Page not found", "Page not found"),
    ("404 | Example Research", "Page not found"),
    ("Scheduled Maintenance | Example Research", "Scheduled Maintenance"),
])
def test_historical_error_document_is_audit_only_until_comparable_page_returns(tmp_path: Path, monkeypatch, title, heading):
    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    page_two = f"{seed}?page=2"
    bulletin = "https://example.com/reports/intelligence-bulletin"
    error_link = "https://example.com/reports/missing-page-help.pdf"
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    error = (
        f'<html><head><title>{title}</title></head>'
        f'<body><main><h1>{heading}</h1><p>This research page is temporarily unavailable.</p>'
        f'<a href="{error_link}">Help</a></main></body></html>'
    ).encode()
    original_second = (samples / "page-2.html").read_bytes()
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, (samples / "a.html").read_bytes(), {"content-type": "text/html"}),
        page_two: (200, error, {"content-type": "text/html"}),
    })
    db = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))

    imported = _historical_cli(scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"))
    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md")]
    delivery = _historical_cli(scope_path, "run-scope", *options)
    audit_id = delivery["job"]["run_id"]
    outcome = delivery["acquisition_result_v2"]
    assert outcome["counts"]["valid_snapshots"] == 1
    assert outcome["counts"]["failed_evidence"] == 1
    assert outcome["summary"] == {"checked": 1, "succeeded": 0, "failed": 1}
    assert outcome["dispositions"][0]["reason"] == "scope.non_comparable_observations"
    observed = _export_historical_cli(scope_path, audit_id, tmp_path)
    assert error_link not in transport.requests
    assert all(item["item_state"] == "existing" and item["url"] != error_link for item in observed["discovered_items"])
    assert all(item["parent_url"] != page_two for item in observed["extensions"]["directory_entries"])
    assert observed["status"]["counts"]["changed_items"] == 0
    baseline = imported["baseline"]
    with closing(Storage(db)) as storage:
        audit, = [s for s in storage.list_page_snapshots_for_run(baseline["scope_id"], audit_id) if s.final_url == page_two]
        assert audit.raw_html == error.decode()
        assert audit.directory_entries is None
        assert storage.get_acquisition_attempt(audit.attempt_id).accepted
        assert storage.get_tracked_page(audit.page_id).latest_snapshot_id == baseline["pages"][1]["snapshot_id"]
        tracking = staged_workflow.build_tracking_report(scope_path, storage=storage, run_id=audit_id)
        assert tracking.changed_pages == tracking.new_pages == tracking.missing_pages == []

    transport.responses[page_two] = (200, original_second, {"content-type": "text/html"})
    recovered = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    complete = _export_historical_cli(scope_path, recovered, tmp_path)
    assert [(item["url"], item["item_state"]) for item in complete["discovered_items"] if item["url"] == bulletin] == [(bulletin, "existing")]
    assert complete["status"]["counts"]["changed_items"] == 0
    assert _export_historical_cli(scope_path, audit_id, tmp_path)["discovered_items"] == observed["discovered_items"]


@pytest.mark.parametrize("suffix", ["", ".pdf"])
def test_historical_feed_is_retained_without_html_lifecycle_events(tmp_path: Path, monkeypatch, suffix):
    import base64

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    report_url = f"https://example.com/reports/recovered-feed-report{suffix}"
    rss = (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>Research feed</title>'
        '<description>Recent announcements</description>'
        f"<link>{seed}</link><item><title>New report</title><link>{report_url}</link></item>"
        "</channel></rss>"
    ).encode()
    html = (samples / "a.html").read_bytes().replace(
        b"</ul>", f'<li><a href="{report_url}">New report</a></li></ul>'.encode(),
    )
    pdf = b"%PDF-1.7\nfixture"
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, rss, {"content-type": "application/rss+xml"}),
        f"{seed}?page=2": (200, (samples / "page-2.html").read_bytes(), {"content-type": "text/html"}),
    })
    if suffix:
        transport.responses[report_url] = (200, pdf, {"content-type": "application/pdf"})

    def compile_with_report(*args, **kwargs):
        gateway = _governed_gateway(transport)
        if suffix:
            execute = gateway.registry.execute

            def execute_binary(request):
                result = execute(request)
                if str(request.url) != report_url:
                    return result
                return result.model_copy(update={"content": result.content.model_copy(update={
                    "text": base64.b64encode(pdf).decode("ascii"),
                    "metadata": {"representation": "base64", "sha256_scope": "decoded-bytes"},
                })})

            gateway.registry.execute = execute_binary
        return gateway

    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    db = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_with_report)
    imported = _historical_cli(scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"))
    baseline = imported["baseline"]
    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md")]

    def export_next():
        run_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
        return run_id, _export_historical_cli(scope_path, run_id, tmp_path)

    feed_id, feed_only = export_next()
    assert feed_only["discovered_items"] == feed_only["downloaded_assets"] == []
    assert not feed_only["extensions"].get("directory_entries")
    assert feed_only["status"]["counts"]["changed_items"] == 0
    assert report_url not in transport.requests
    with closing(Storage(db)) as storage:
        feed, = storage.list_page_snapshots_for_run(baseline["scope_id"], feed_id)
        assert report_url in feed.links and "Research feed" in feed.raw_html
        assert feed.directory_entries is None
        assert storage.get_tracked_page(feed.page_id).latest_snapshot_id == baseline["pages"][0]["snapshot_id"]
        assert not storage.list_file_observations(baseline["scope_id"], run_id=feed_id)

    transport.responses[seed] = (200, html, {"content-type": "text/html"})
    subsequent_id, comparable = export_next()
    added, = [item for item in comparable["discovered_items"] if item["item_state"] == "new"]
    assert added["url"] == report_url
    assert added["metadata"]["snapshot"]["run_id"] == subsequent_id
    assert added["metadata"]["prior_snapshot"]["snapshot_id"] == baseline["pages"][0]["snapshot_id"]
    if suffix:
        assert added["metadata"]["file_observation_id"] is not None
    assert not any(item["item_state"] == "new" for item in export_next()[1]["discovered_items"])
    assert _export_historical_cli(scope_path, feed_id, tmp_path)["discovered_items"] == []



@pytest.mark.parametrize("issue", ["page.pagination_self_link", "page.canonical_mismatch"])
def test_historical_wrong_live_pagination_identity_is_retained_for_audit(tmp_path: Path, monkeypatch, issue):
    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    page_two = f"{seed}?page=2"
    seed_body = (samples / "a.html").read_bytes()
    second_body = (samples / "page-2.html").read_bytes()
    fallback = seed_body
    if issue == "page.canonical_mismatch":
        fallback = seed_body.replace(
            b'</head>', b'<link rel="canonical" href="?page=1"></head>',
        ).replace(b'<p><a rel="next" href="?page=2">Next page</a></p>', b"")
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, seed_body, {"content-type": "text/html"}),
        page_two: (200, second_body, {"content-type": "text/html"}),
    })
    db = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    baseline = _historical_cli(
        scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"),
    )["baseline"]
    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md")]
    valid_run = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    transport.responses[page_two] = (200, fallback, {"content-type": "text/html"})
    audit_run = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    observed = _export_historical_cli(scope_path, audit_run, tmp_path)
    assert observed["status"]["counts"]["changed_items"] == 0
    with closing(Storage(db)) as storage:
        earlier, = [s for s in storage.list_page_snapshots_for_run(baseline["scope_id"], valid_run) if s.final_url == page_two]
        audit, = [s for s in storage.list_page_snapshots_for_run(baseline["scope_id"], audit_run) if s.final_url == page_two]
        assert audit.raw_html == fallback.decode()
        assert audit.directory_entries is None
        assert audit.metadata_json["archive_directory_issue"] == issue
        assert storage.get_acquisition_attempt(audit.attempt_id).accepted
        tracked = storage.get_tracked_page(audit.page_id)
        assert tracked.latest_snapshot_id == earlier.id
        assert all(row["parent_url"] != tracked.canonical_url for row in observed["extensions"]["directory_entries"])

        # Simulate the same raw response stored by the earlier live validator.
        metadata = audit.metadata_json.copy()
        metadata.pop("archive_directory_source_version")
        metadata.pop("archive_directory_issue")
        metadata.update(archive_directory_comparable=True, directory_entries_unsupported=False)
        storage.conn.execute(
            "UPDATE page_snapshots SET metadata_json = ?, directory_entries = '[]' WHERE id = ?",
            (json.dumps(metadata), audit.id),
        )
        storage.conn.commit()
        storage.upsert_tracked_page(
            scope_id=baseline["scope_id"], canonical_url=tracked.canonical_url, depth=1, run_id=audit_run,
            latest_hash=audit.content_hash, latest_snapshot_id=audit.id,
        )
    replayed = _export_historical_cli(scope_path, audit_run, tmp_path)
    assert replayed["discovered_items"] == observed["discovered_items"]
    assert replayed["extensions"]["directory_entries"] == observed["extensions"]["directory_entries"]

    transport.responses[page_two] = (200, second_body, {"content-type": "text/html"})
    recovered_run = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    with closing(Storage(db)) as storage:
        assert storage.get_crawl_run(recovered_run).pages_changed == 0
    positive_body = second_body.replace(
        b"</head>", f'<link rel="canonical" href="{seed}"><link rel="next" href="#directory"></head>'.encode(),
    )
    assert positive_body != second_body
    transport.responses[page_two] = (200, positive_body, {"content-type": "text/html"})
    positive_run = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    positive = _export_historical_cli(scope_path, positive_run, tmp_path)
    assert any(
        row["parent_url"] == tracked.canonical_url
        and row["target_url"] == "https://example.com/reports/intelligence-bulletin"
        for row in positive["extensions"]["directory_entries"]
    )
    assert positive["status"]["counts"]["changed_items"] == 0


def test_historical_mislabeled_notice_and_empty_html_directory_are_distinct(tmp_path: Path, monkeypatch):
    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "soa-scope.yaml"
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    bulletin = "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/"
    new_url = "https://www.soa.org/resources/research-reports/2026/ai-life-uw-transition/"
    notice = b"The research directory is temporarily unavailable. Please return later."
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    transport = _Transport({
        "https://www.soa.org/robots.txt": (404, b"", {}),
        seed: (200, notice, {"content-type": "text/html"}),
    })
    db = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport, site_url=seed))
    baseline = _historical_cli(
        scope_path, "import-historical-baseline", "--archive-path", str(samples / "soa-archive-a.json"),
    )["baseline"]
    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md")]
    audit_run = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    audit_manifest = _export_historical_cli(scope_path, audit_run, tmp_path)
    assert audit_manifest["discovered_items"] == []
    with closing(Storage(db)) as storage:
        audit, = storage.list_page_snapshots_for_run(baseline["scope_id"], audit_run)
        assert audit.raw_html == notice.decode()
        assert audit.directory_entries is None
        assert audit.metadata_json["archive_directory_issue"] == "page.not_html"
        assert storage.get_acquisition_attempt(audit.attempt_id).accepted
        assert storage.get_tracked_page(audit.page_id).latest_snapshot_id == baseline["pages"][0]["snapshot_id"]

    html = b"Directory update\n" + (samples / "soa-b.html").read_bytes()
    transport.responses[seed] = (200, html, {"content-type": "text/html"})
    recovered = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    recovered_manifest = _export_historical_cli(scope_path, recovered, tmp_path)
    added, = [row for row in recovered_manifest["discovered_items"] if row["item_state"] == "new"]
    assert added["url"] == new_url
    assert added["metadata"]["prior_snapshot"]["snapshot_id"] == baseline["pages"][0]["snapshot_id"]

    empty_html = b"<main><h1>Research directory</h1><p>No reports are currently listed.</p></main>"
    transport.responses[seed] = (200, empty_html, {"content-type": "text/html"})
    empty_run = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    empty_manifest = _export_historical_cli(scope_path, empty_run, tmp_path)
    assert {row["url"] for row in empty_manifest["discovered_items"] if row["item_state"] == "missing"} == {bulletin, new_url}
    assert _export_historical_cli(scope_path, audit_run, tmp_path)["discovered_items"] == []



@pytest.mark.parametrize("max_pages", [1, 2])
def test_historical_head_pagination_respects_budget_and_replays(tmp_path: Path, monkeypatch, max_pages):
    from web_listening.blocks.monitor_scope_planner import compute_semantic_scope_fingerprint

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    plan = replace(staged_workflow.load_monitor_scope_plan(samples / "soa-scope.yaml"), max_pages=max_pages)
    scope_path = tmp_path / "scope.yaml"
    scope_path.write_text(render_yaml_text(plan), encoding="utf-8")
    archive = json.loads((samples / "soa-archive-a.json").read_text(encoding="utf-8"))
    archive["scope_fingerprint"] = compute_semantic_scope_fingerprint(plan)
    archive_path = tmp_path / "archive.json"
    archive_path.write_text(json.dumps(archive), encoding="utf-8")
    (tmp_path / "soa-a.html").write_bytes((samples / "soa-a.html").read_bytes())
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")

    seed = plan.seed_url
    page_two = f"{seed}?page=2"
    old_url = "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/"
    new_url = "https://www.soa.org/resources/research-reports/2026/ai-life-uw-transition/"
    off_scope = "https://other.example/different-directory/?page=2"
    root_html = (
        f'<html><head><title>Research reports</title><base href="/research/topics/">'
        f'<link rel="canonical" href="artificial-intelligence-res-report-list/">'
        f'<link rel="next" href="artificial-intelligence-res-report-list/?page=2">'
        f'<link rel="prev" href="{off_scope}"></head>'
        '<body><main><h1>Research reports</h1>'
        '<p><a href="../../resources/research-reports/2026/ai-life-uw-transition/">Life underwriting report</a></p>'
        '</main></body></html>'
    ).encode()
    next_html = (
        f'<html><head><title>Research reports, page 2</title><link rel="prev" href="{seed}"></head>'
        f'<body><main><h1>Older research reports</h1>'
        f'<p><a href="{old_url}">Research AI bulletin</a></p></main></body></html>'
    ).encode()
    transport = _Transport({
        "https://www.soa.org/robots.txt": (404, b"", {}),
        seed: (200, root_html, {"content-type": "text/html"}),
        page_two: (200, next_html, {"content-type": "text/html"}),
    })
    db = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport, site_url=seed))
    baseline = _historical_cli(scope_path, "import-historical-baseline", "--archive-path", str(archive_path))["baseline"]
    assert transport.requests == []

    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md")]
    output_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    observed = _export_historical_cli(scope_path, output_id, tmp_path)
    items = {item["url"]: item for item in observed["discovered_items"]}
    assert items[new_url]["item_state"] == "new"
    assert items[new_url]["metadata"]["snapshot"]["page_url"] == seed
    assert items[new_url]["metadata"]["prior_snapshot"]["page_url"] == seed
    assert page_two not in items and off_scope not in transport.requests
    if max_pages == 1:
        assert old_url not in items and page_two not in transport.requests
    else:
        assert items[old_url]["item_state"] == "existing"
        assert page_two in transport.requests

    with closing(Storage(db)) as storage:
        snapshot, = [row for row in storage.list_page_snapshots_for_run(baseline["scope_id"], output_id) if row.final_url == seed]
        assert snapshot.links == [new_url]
        assert snapshot.metadata_json["archive_pagination_links"] == sorted([page_two, off_scope])
        metadata = snapshot.metadata_json.copy()
        metadata.pop("archive_directory_source_version")
        metadata.pop("archive_pagination_links")
        storage.conn.execute("UPDATE page_snapshots SET metadata_json = ? WHERE id = ?", (json.dumps(metadata), snapshot.id))
        storage.conn.commit()
    replay = _export_historical_cli(scope_path, output_id, tmp_path)
    assert replay["discovered_items"] == observed["discovered_items"]
    assert replay["extensions"]["directory_entries"] == observed["extensions"]["directory_entries"]



def test_historical_extensionless_tracking_query_preserves_url_evidence(tmp_path: Path, monkeypatch):
    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    old_url = "https://example.com/reports/insurance-ai-survey"
    changed_url = f"{old_url}?utm_source=newsletter"
    new_url = "https://example.com/reports/ai-governance"
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    current = (samples / "b.html").read_bytes().replace(
        b'href="/reports/insurance-ai-survey"', f'href="{changed_url}"'.encode(),
    )
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, current, {"content-type": "text/html"}),
        f"{seed}?page=2": (200, (samples / "page-2.html").read_bytes(), {"content-type": "text/html"}),
    })
    db = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    baseline = _historical_cli(
        scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"),
    )["baseline"]
    old, = [item for item in _export_historical_cli(scope_path, baseline["run_id"], tmp_path)["discovered_items"]
            if item["url"] == old_url]

    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md")]

    def run():
        run_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
        return run_id, _export_historical_cli(scope_path, run_id, tmp_path)

    run_id, manifest = run()
    items = {item["url"]: item for item in manifest["discovered_items"]}
    assert [(item["url"], item["item_state"]) for item in items.values() if item["item_state"] == "new"] == [(new_url, "new")]
    assert items[changed_url]["item_id"] == old["item_id"]
    assert items[changed_url]["item_state"] == "existing" and old_url not in items
    assert any(row["target_url"] == changed_url and row["anchor_text"] == "Insurance AI Survey"
               for row in manifest["extensions"]["directory_entries"])
    with closing(Storage(db)) as storage:
        snapshots = storage.list_page_snapshots_for_run(baseline["scope_id"], run_id)
        snapshot, = [s for s in snapshots if s.final_url == seed]
        assert changed_url in snapshot.links and changed_url in snapshot.raw_html
    assert all(item["item_state"] != "new" for item in run()[1]["discovered_items"])
    assert _export_historical_cli(scope_path, run_id, tmp_path)["discovered_items"] == manifest["discovered_items"]

    ordinary = f"{old_url}?edition=2026"
    transport.responses[seed] = (200, current.replace(changed_url.encode(), ordinary.encode()), {"content-type": "text/html"})
    states = {item["url"]: item["item_state"] for item in run()[1]["discovered_items"]}
    assert states[ordinary] == "new" and states[changed_url] == "missing"



@pytest.mark.parametrize("same_prefixes", [False, True])
def test_historical_scope_uses_approved_mode_and_preserves_older_site_history(tmp_path: Path, monkeypatch, same_prefixes):
    from web_listening.blocks.scope_lookup import find_scope_for_plan
    from web_listening.models import CrawlRun, DirectoryEntry, PageSnapshot

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    plan = replace(
        staged_workflow.load_monitor_scope_plan(samples / "scope.yaml"),
        fetch_config_json={"timeout": 12, "headers": {"Accept-Language": "en"}},
    )
    scope_path = tmp_path / "scope.yaml"
    scope_path.write_text(render_yaml_text(plan), encoding="utf-8")
    old_scope_path = tmp_path / "old-scope.yaml"
    archive = samples / "archive-a.json"
    seed = plan.seed_url
    old_page_prefixes = plan.allowed_page_prefixes if same_prefixes else ["/research"]
    old_file_prefixes = plan.allowed_file_prefixes if same_prefixes else ["/"]
    old_fetch_config = {"wait_for": "#research-directory"}
    old_report = "https://example.com/reports/older-browser-report"
    time = datetime(2026, 11, 1, 8, tzinfo=timezone.utc)
    db = tmp_path / "state.db"
    with closing(Storage(db)) as storage:
        site = storage.add_site(Site(
            url=seed, name=f"{plan.display_name} Tree", tags=["tree-target", plan.catalog, plan.site_key],
            fetch_mode="browser", fetch_config_json=old_fetch_config,
        ))
        old_scope = storage.add_crawl_scope(CrawlScope(
            site_id=site.id, seed_url=seed, allowed_origin="https://example.com",
            allowed_page_prefixes=old_page_prefixes, allowed_file_prefixes=old_file_prefixes,
            max_depth=2, max_pages=10, max_files=3, fetch_mode="browser", fetch_config_json=old_fetch_config,
        ))
        old_run = storage.add_crawl_run(CrawlRun(
            scope_id=old_scope.id, status="completed", started_at=time, finished_at=time, pages_seen=1,
        ))
        page = storage.upsert_tracked_page(scope_id=old_scope.id, canonical_url=seed, depth=0, run_id=old_run.id)
        attempt = storage.add_legacy_compatibility_attempt(scope_id=old_scope.id, run_id=old_run.id, identity=seed)
        old_snapshot = storage.add_page_snapshot(PageSnapshot(
            scope_id=old_scope.id, page_id=page.id, run_id=old_run.id, attempt_id=attempt.attempt_id,
            captured_at=time, content_hash="old-browser-directory", final_url=seed, fetch_mode="browser", status_code=200,
            links=[old_report], directory_entries=[
                DirectoryEntry(target_url=old_report, anchor_text="Older report", heading_path=["Archive"]),
            ],
        ))
        old_scope = storage.update_crawl_scope(old_scope.model_copy(update={
            "is_initialized": True, "baseline_run_id": old_run.id,
        }))
    old_plan = replace(
        plan, scope_id=old_scope.id, fetch_mode="browser", fetch_config_json=old_fetch_config,
        allowed_page_prefixes=old_page_prefixes, allowed_file_prefixes=old_file_prefixes,
        scope_fingerprint=compute_scope_fingerprint(
            seed_url=seed, allowed_page_prefixes=old_page_prefixes,
            allowed_file_prefixes=old_file_prefixes, fetch_mode="browser",
        ),
    )
    old_scope_path.write_text(render_yaml_text(old_plan), encoding="utf-8")

    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, (samples / "b.html").read_bytes(), {"content-type": "text/html"}),
        f"{seed}?page=2": (200, (samples / "page-2.html").read_bytes(), {"content-type": "text/html"}),
    })
    compiled = []

    def gateway(effective, **kwargs):
        compiled.append((effective.fetch_mode, effective.fetch_config_json))
        return _governed_gateway(transport)

    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", gateway)
    old_manifest = _export_historical_cli(old_scope_path, old_run.id, tmp_path)
    archive_options = ["--archive-path", str(archive)]
    result = _historical_cli(scope_path, "import-historical-baseline", *archive_options)
    assert result["status"] == "imported"
    assert result["target_requests"] == 0
    baseline = result["baseline"]
    assert compiled == transport.requests == []
    assert baseline["scope_id"] != old_scope.id
    with closing(Storage(db)) as storage:
        matched_site, matched = find_scope_for_plan(storage, plan)
        assert matched_site == site
        assert matched.id == baseline["scope_id"]
        assert matched.fetch_mode == plan.fetch_mode
        assert matched.fetch_config_json == plan.fetch_config_json
        assert matched.allowed_page_prefixes == plan.allowed_page_prefixes
        assert matched.allowed_file_prefixes == plan.allowed_file_prefixes
        assert (matched.max_depth, matched.max_pages, matched.max_files) == (plan.max_depth, plan.max_pages, plan.max_files)

    replay = _historical_cli(scope_path, "import-historical-baseline", *archive_options)
    assert replay["status"] == "already_imported" and replay["baseline"] == baseline
    assert compiled == transport.requests == []
    options = ["--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md")]
    observed = _historical_cli(scope_path, "run-scope", *options)["job"]
    assert observed["scope_id"] == baseline["scope_id"]
    assert compiled == [(plan.fetch_mode, plan.fetch_config_json)]
    manifest = _export_historical_cli(scope_path, observed["run_id"], tmp_path)
    added, = [row for row in manifest["discovered_items"] if row["item_state"] == "new"]
    assert added["url"] == "https://example.com/reports/ai-governance"
    assert added["metadata"]["snapshot"]["run_id"] == observed["run_id"]
    assert added["metadata"]["prior_snapshot"]["run_id"] == baseline["run_id"]
    assert _historical_cli(scope_path, "import-historical-baseline", *archive_options)["baseline"] == baseline

    old_replay = _export_historical_cli(old_scope_path, old_run.id, tmp_path)
    assert old_replay["discovered_items"] == old_manifest["discovered_items"]
    assert old_replay["extensions"]["directory_entries"] == old_manifest["extensions"]["directory_entries"]
    with closing(Storage(db)) as storage:
        assert storage.get_site(site.id) == site
        assert storage.get_crawl_scope(old_scope.id) == old_scope
        assert storage.get_crawl_run(old_run.id) == old_run
        assert storage.list_page_snapshots_for_run(old_scope.id, old_run.id) == [old_snapshot]



@pytest.mark.parametrize("changes", [
    {"site_key": "alternate-monitor"},
    {"max_pages": 3},
    {"scope_fingerprint": "f" * 64},
])
def test_historical_report_and_manifest_require_original_scope_for_a_and_b(tmp_path: Path, monkeypatch, changes):
    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    plan = staged_workflow.load_monitor_scope_plan(scope_path)
    different_scope = tmp_path / "different-scope.yaml"
    different_scope.write_text(render_yaml_text(replace(plan, **changes)), encoding="utf-8")
    seed = plan.seed_url
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, (samples / "b.html").read_bytes(), {"content-type": "text/html"}),
        f"{seed}?page=2": (200, (samples / "page-2.html").read_bytes(), {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    baseline = _historical_cli(
        scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"),
    )["baseline"]
    live = _historical_cli(
        scope_path, "run-scope", "--acquisition-profile-path", str(profile), "--report-path", str(tmp_path / "run.md"),
    )["job"]
    transport.requests.clear()

    def verify_error(reply):
        assert reply["job"]["status"] == "failed"
        assert reply["error"]["code"] == "scope.stored_mismatch"
        assert "Use the approved scope from the archive import" in reply["error"]["message"]
        assert reply["artifacts"]["produced"] == {}

    for run_id in (baseline["run_id"], live["run_id"]):
        original = _export_historical_cli(scope_path, run_id, tmp_path)
        bad_dir = tmp_path / "invalid-outputs"
        bad_manifest = _historical_cli(
            different_scope, "export-manifest", "--run-id", str(run_id),
            "--manifest-json-path", str(bad_dir / "manifest.json"),
            "--yaml-path", str(bad_dir / "manifest.yaml"), "--report-path", str(bad_dir / "manifest.md"), code=1,
        )
        verify_error(bad_manifest)
        assert not bad_dir.exists()

        report_path = tmp_path / "tracking.md"
        report_path.write_text("previous output", encoding="utf-8")
        bad_report = _historical_cli(
            different_scope, "report-scope", "--run-id", str(run_id), "--output", str(report_path), code=1,
        )
        verify_error(bad_report)
        assert report_path.read_text(encoding="utf-8") == "previous output"
        _historical_cli(scope_path, "report-scope", "--run-id", str(run_id), "--output", str(report_path))
        assert report_path.read_text(encoding="utf-8") != "previous output"
        replay = _export_historical_cli(scope_path, run_id, tmp_path)
        assert replay["run"]["idempotency_key"] == original["run"]["idempotency_key"]
        assert replay["source"]["source_id"] == original["source"]["source_id"] == plan.site_key
        assert replay["discovered_items"] == original["discovered_items"]
        assert replay["extensions"] == original["extensions"]
    if "site_key" in changes:
        build_json = staged_workflow.build_web_listening_manifest_v1
        with monkeypatch.context() as patch:
            patch.setattr(
                staged_workflow, "build_web_listening_manifest_v1",
                lambda _scope_path, **kwargs: build_json(different_scope, **kwargs),
            )
            interrupted = _historical_cli(
                scope_path, "export-manifest", "--run-id", str(live["run_id"]),
                "--manifest-json-path", str(bad_dir / "manifest.json"),
                "--yaml-path", str(bad_dir / "manifest.yaml"), "--report-path", str(bad_dir / "manifest.md"),
                code=1,
            )
        verify_error(interrupted)
        assert not bad_dir.exists()
    assert not transport.requests



@pytest.mark.parametrize("mode", ["serial", "concurrent", "legacy"])
def test_historical_fatal_run_rolls_back_before_a_healthy_retry(tmp_path: Path, monkeypatch, mode):
    from concurrent.futures import ThreadPoolExecutor

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    page_two = f"{seed}?page=2"
    target = "https://example.com/reports/ai-governance"
    first_page = (samples / "a.html").read_bytes()
    final_page = (samples / "page-2.html").read_bytes()
    incoming = (samples / "b.html").read_bytes()
    malformed = final_page.replace(b"</main>", b'<a href="http://[">Broken CMS link</a></main>')
    html_headers = {"content-type": "text/html"}
    db = tmp_path / "state.db"
    failing_report = tmp_path / "failed-run.md"
    healthy_report = tmp_path / "healthy-run.md"
    bad_profile, good_profile = tmp_path / "bad-profile.yaml", tmp_path / "good-profile.yaml"
    for profile in (bad_profile, good_profile):
        profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    responses = {
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, incoming, html_headers),
        page_two: (200, final_page, html_headers),
    }
    healthy = _Transport(responses)
    healthy_at_storage = threading.Event()
    recovery = None

    def observe_storage_open(*args, **kwargs):
        if threading.current_thread().name.startswith("archive-retry"):
            healthy_at_storage.set()
        return Storage(*args, **kwargs)

    class FailingTransport(_Transport):
        def request(self, url, **kwargs):
            nonlocal recovery
            if mode == "concurrent" and url == page_two:
                recovery = pool.submit(
                    staged_workflow.run_scope, scope_path=scope_path,
                    acquisition_profile_path=good_profile, report_path=healthy_report,
                )
                assert healthy_at_storage.wait(timeout=8)
            return super().request(url, **kwargs)

    failing = FailingTransport(responses.copy())
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "Storage", observe_storage_open)
    monkeypatch.setattr(
        staged_workflow, "_compile_acquisition_gateway",
        lambda *args, acquisition_profile_path, **kwargs: _governed_gateway(
            failing if acquisition_profile_path == bad_profile else healthy
        ),
    )
    if mode == "legacy":
        failing.responses[seed] = (200, first_page, html_headers)
        result = _historical_cli(
            scope_path, "bootstrap-scope", "--acquisition-profile-path", str(bad_profile),
            "--report-path", str(tmp_path / "bootstrap.md"),
        )
        scope_id, archive_id = result["job"]["scope_id"], result["job"]["run_id"]
        failing.responses[seed] = (200, incoming, html_headers)
    else:
        receipt = _historical_cli(
            scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"),
        )["baseline"]
        scope_id, archive_id = receipt["scope_id"], receipt["run_id"]
        assert not failing.requests and not healthy.requests
    original = _export_historical_cli(scope_path, archive_id, tmp_path)
    with closing(Storage(db)) as storage:
        original_scope = storage.get_crawl_scope(scope_id)
        original_pages = storage.list_tracked_pages(scope_id)
        original_snapshots = storage.list_scope_page_snapshots(scope_id)

    failing.responses[page_two] = (200, malformed, html_headers)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="archive-retry") as pool:
        fatal = _historical_cli(
            scope_path, "run-scope", "--acquisition-profile-path", str(bad_profile),
            "--report-path", str(failing_report), code=1,
        )
        assert fatal["error"]["code"] == "runtime.failed"
        assert fatal["job"]["run_id"] is None
        assert page_two in failing.requests
        assert not failing_report.exists()
        if recovery is not None:
            recovered_id = recovery.result(timeout=8).result.run_id
        elif mode == "concurrent":
            pytest.fail("recovery did not overlap the fatal transaction")

    if mode != "concurrent":
        with closing(Storage(db)) as storage:
            snapshots = storage.list_scope_page_snapshots(scope_id)
            if mode == "legacy":
                partial, = [snapshot for snapshot in snapshots if snapshot.run_id != archive_id]
                assert target in partial.links
                assert storage.get_crawl_run(partial.run_id).status == "failed"
                return
            assert snapshots == original_snapshots
            assert storage.list_tracked_pages(scope_id) == original_pages
            assert storage.get_crawl_scope(scope_id) == original_scope
            assert storage.get_crawl_run(archive_id + 1) is None
            assert storage.list_acquisition_attempts(scope_id, archive_id + 1) == []

    options = ["--acquisition-profile-path", str(good_profile), "--report-path", str(healthy_report)]
    if mode == "serial":
        recovered_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    recovered = _export_historical_cli(scope_path, recovered_id, tmp_path)
    added, = [item for item in recovered["discovered_items"] if item["item_state"] == "new"]
    assert added["url"] == target
    prior = added["metadata"]["prior_snapshot"]
    assert prior["origin"] == "external_archive"
    assert prior["run_id"] == archive_id and prior["snapshot_id"] == receipt["pages"][0]["snapshot_id"]
    assert added["metadata"]["snapshot"]["origin"] == "governed_run"
    assert added["metadata"]["snapshot"]["run_id"] == recovered_id
    with closing(Storage(db)) as storage:
        snapshots = storage.list_scope_page_snapshots(scope_id)
        assert {snapshot.run_id for snapshot in snapshots} == {archive_id, recovered_id}
        assert all(storage.get_crawl_run(snapshot.run_id).status == "completed" for snapshot in snapshots)

    repeat_id = _historical_cli(scope_path, "run-scope", *options)["job"]["run_id"]
    repeated = _export_historical_cli(scope_path, repeat_id, tmp_path)
    assert not [item for item in repeated["discovered_items"] if item["item_state"] == "new"]
    assert _export_historical_cli(scope_path, archive_id, tmp_path)["discovered_items"] == original["discovered_items"]
    assert _export_historical_cli(scope_path, recovered_id, tmp_path)["discovered_items"] == recovered["discovered_items"]



@pytest.mark.parametrize("budgeted", [False, True])
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize(("surface", "failure_mode", "stage"), [
    ("cli", "prepare_report", "preparing_report"),
    ("cli", "report", "writing_report"),
    ("cli", "gateway_cleanup", "closing_resources"),
    ("cli", "storage_cleanup", "closing_resources"),
    ("cli", "commit_cleanup", "closing_transaction"),
    ("cli", "job", "persisting_job"),
    ("api", "report", "writing_report"),
    ("api", "job", "persisting_job"),
    ("mcp", "report", "writing_report"),
    ("mcp", "job", "persisting_job"),
])
def test_committed_run_delivery_failure_keeps_its_contract_and_ledger(
    tmp_path: Path, monkeypatch, surface, failure_mode, stage, archived, budgeted,
):
    from web_listening.blocks import job_orchestration
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.mcp.tools import web_listening_run_scope

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = tmp_path / "approved scope.yaml"
    scope_path.write_bytes((samples / "scope.yaml").read_bytes())
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    page_two = f"{seed}?page=2"
    target = "https://example.com/reports/ai-governance"
    first = (samples / "a.html").read_bytes()
    current = (samples / "b.html").read_bytes()
    headers = {"content-type": "text/html"}
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    db = tmp_path / "state.db"
    failing_path = tmp_path / "meant-to-be-a-report.md"
    if failure_mode == "report":
        failing_path.mkdir()
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, current if archived else first, headers),
        page_two: (200, (samples / "page-2.html").read_bytes(), headers),
    })
    failure_enabled = False
    cause_text = f"injected {failure_mode} delivery failure"

    def fail_if_enabled():
        if failure_enabled:
            raise OSError(cause_text)

    def compile_gateway(*args, **kwargs):
        gateway = _governed_gateway(transport)
        if failure_mode == "gateway_cleanup":
            gateway.registry.executors = {"test-cleanup": SimpleNamespace(close=fail_if_enabled)}
        return gateway

    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_gateway)
    if not archived:
        baseline = _historical_cli(
            scope_path, "bootstrap-scope", "--acquisition-profile-path", str(profile),
            "--report-path", str(tmp_path / "bootstrap.md"),
        )["job"]
        transport.responses[seed] = (200, current, headers)
    else:
        baseline = _historical_cli(
            scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"),
        )["baseline"]
        assert not transport.requests
    scope_id = baseline["scope_id"]
    transport.requests.clear()
    if failure_mode == "prepare_report":
        create_run_result = staged_workflow.RunResult

        def fail_run_result(**fields):
            fail_if_enabled()
            return create_run_result(**fields)

        monkeypatch.setattr(staged_workflow, "RunResult", fail_run_result)
    if failure_mode == "storage_cleanup":
        open_storage = Storage.__init__
        close_storage = Storage.close
        read_only_connections = set()

        def track_read_only_storage(storage, db_path, *, read_only=False):
            open_storage(storage, db_path, read_only=read_only)
            if read_only:
                read_only_connections.add(storage.conn)

        def close_then_fail(storage):
            is_read_only = storage.conn in read_only_connections
            read_only_connections.discard(storage.conn)
            close_storage(storage)
            if not is_read_only:
                fail_if_enabled()

        monkeypatch.setattr(Storage, "__init__", track_read_only_storage)
        monkeypatch.setattr(Storage, "close", close_then_fail)
    if failure_mode == "commit_cleanup":
        release_paths = Storage._release_execution_created_paths

        def release_then_fail(storage):
            release_paths(storage)
            fail_if_enabled()

        monkeypatch.setattr(Storage, "_release_execution_created_paths", release_then_fail)
    if failure_mode == "job":
        original_persist = job_orchestration.persist_job_result

        def persist_or_fail(**kwargs):
            if kwargs["job_type"] == "scope.run":
                fail_if_enabled()
            return original_persist(**kwargs)

        monkeypatch.setattr(job_orchestration, "persist_job_result", persist_or_fail)

    failure_enabled = True
    allowance = HttpBudgetSpec(budget_id="delivery-current", limit=30) if budgeted else None
    operation_header = None
    if surface == "api":
        response = TestClient(create_app()).post(
            f"/api/v1/monitor-scopes/{scope_id}/run",
            json={
                "scope_path": str(scope_path), "acquisition_profile_path": str(profile),
                "report_path": str(failing_path),
                **({"http_budget": allowance.model_dump()} if allowance is not None else {}),
            },
        )
        assert response.status_code == 500
        failure = response.json()
        operation_header = response.headers.get("X-HTTP-Budget-Operation-ID")
    elif surface == "mcp":
        failure = web_listening_run_scope(
            str(scope_path), acquisition_profile_path=str(profile), report_path=str(failing_path),
            **({"http_budget": allowance} if allowance is not None else {}),
        )
    else:
        failure = _historical_cli(
            scope_path, "run-scope", "--acquisition-profile-path", str(profile),
            "--report-path", str(failing_path),
            *(["--http-budget-id", allowance.budget_id, "--http-budget-limit", str(allowance.limit)]
              if allowance is not None else []),
            code=1,
        )
    failure_enabled = False
    if not archived:
        if surface == "api":
            assert list(failure) == ["detail"]
            assert (failing_path.name if failure_mode == "report" else cause_text) in failure["detail"]
            operation_id = operation_header
        elif surface == "mcp":
            assert failure["ok"] is False
            assert failure["error"]["code"] == "workflow_run_failed"
            assert failure["error"]["exception_type"] in {"OSError", "PermissionError", "IsADirectoryError"}
            operation_id = failure["meta"].get("http_budget_operation_id")
            assert failure["meta"] == ({"http_budget_operation_id": operation_id} if budgeted else {})
        else:
            assert failure["error"]["code"] == "runtime.failed" and failure["job"]["run_id"] is None
            operation_id = failure["artifacts"]["summary"].get("http_budget_operation_id")
            assert failure["artifacts"]["summary"] == (
                {"http_budget_operation_id": operation_id} if budgeted else {}
            )
        with closing(Storage(db)) as storage:
            run = storage.get_crawl_run(baseline["run_id"] + 1)
            assert run.scope_id == scope_id and run.status == "completed"
        if allowance is None:
            assert operation_id is None and not default_http_budget_path().exists()
        else:
            assert operation_id is not None
            receipt, = read_http_budget(default_http_budget_path(), allowance.budget_id, operation_id=operation_id)
            assert receipt["run_id"] == run.id and receipt["scope_id"] == scope_id
            assert receipt["stop_reason"] == stage
            assert receipt["attempted_this_operation"] == 3 and receipt["remaining"] == 27
        assert transport.requests == ["https://example.com/robots.txt", seed, page_two]
        return
    assert failure["contract_version"] == "job_delivery.v1"
    assert failure["job"]["status"] == "failed" and failure["job"]["stage"] == stage
    assert failure["job"]["scope_id"] == scope_id
    run_id = failure["job"]["run_id"]
    assert isinstance(run_id, int) and run_id != baseline["run_id"]
    assert failure["error"]["code"] == "scope.run_delivery_failed"
    assert failure["next_action"] == "export_manifest"
    summary = failure["artifacts"]["summary"]
    if allowance is None:
        assert summary == {}
    else:
        receipt, = read_http_budget(
            default_http_budget_path(), allowance.budget_id,
            operation_id=summary["http_budget_operation_id"],
        )
        assert receipt["stop_reason"] == stage
        assert (receipt["scope_id"], receipt["run_id"]) == (scope_id, run_id)
        assert receipt["attempted_this_operation"] == 3
        assert receipt["remaining"] == 27
        assert transport.requests == ["https://example.com/robots.txt", seed, page_two]
    details = failure["error"]["detail"]
    assert details["run_status"] == "completed"
    assert details["cause"]["type"] in {"OSError", "PermissionError", "IsADirectoryError"}
    expected_cause = failing_path.name if failure_mode == "report" else cause_text
    assert expected_cause in details["cause"]["message"]
    recovery = details["recovery"]["argv"]
    assert recovery == ["web-listening", "export-manifest", "--scope-path", str(scope_path), "--run-id", str(run_id), "--json"]
    with closing(Storage(db)) as storage:
        durable = storage.get_crawl_run(run_id)
        assert durable.scope_id == scope_id and durable.status == "completed"

    output = tmp_path / "recovered.json"
    exported = CliRunner().invoke(cli_app, [
        *recovery[1:], "--manifest-json-path", str(output),
        "--yaml-path", str(tmp_path / "replay.yaml"), "--report-path", str(tmp_path / "replay.md"),
    ])
    assert exported.exit_code == 0, (exported.output, exported.exception)
    contents = json.loads(output.read_text(encoding="utf-8"))
    added, = [item for item in contents["discovered_items"] if item["item_state"] == "new"]
    assert added["url"] == target
    prior = added["metadata"]["prior_snapshot"]
    assert (prior["run_id"], prior["snapshot_id"], prior["origin"]) == (
        baseline["run_id"], baseline["pages"][0]["snapshot_id"], "external_archive",
    )
    observed = added["metadata"]["snapshot"]
    assert (observed["run_id"], observed["origin"]) == (run_id, "governed_run")
    with closing(Storage(db)) as storage:
        assert storage.get_page_snapshot(observed["snapshot_id"]).run_id == run_id

    repeated = _historical_cli(
        scope_path, "run-scope", "--acquisition-profile-path", str(profile),
        "--report-path", str(tmp_path / "repeat.md"),
    )["job"]["run_id"]
    assert not [item for item in _export_historical_cli(scope_path, repeated, tmp_path)["discovered_items"]
                if item["item_state"] == "new"]



def test_historical_outside_scope_pagination_blocks_absence_without_following_it(tmp_path: Path, monkeypatch):
    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "soa-scope.yaml"
    seed = staged_workflow.load_monitor_scope_plan(scope_path).seed_url
    continuation = "https://www.soa.org/research/topics/ai-reports-archive/?page=2"
    old_url = "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/"
    new_url = "https://www.soa.org/resources/research-reports/2026/ai-life-uw-transition/"
    root = (
        '<html><head><title>Research reports</title></head>'
        f'<body><main><h1>Research reports</h1><a href="{new_url}">Life underwriting</a></main></body></html>'
    ).encode()
    incomplete = root.replace(
        b"</head>", f'<link rel="next" href="{continuation}"></head>'.encode(),
    )
    older = (samples / "soa-a.html").read_bytes()
    headers = {"content-type": "text/html"}
    transport = _Transport({
        "https://www.soa.org/robots.txt": (404, b"", {}),
        seed: (200, incomplete, headers),
        continuation: (200, older, headers),
    })
    db_path = tmp_path / "state.db"
    profile = tmp_path / "profile.yaml"
    report = tmp_path / "run.md"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    monkeypatch.setattr(staged_workflow.settings, "db_path", db_path)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport, site_url=seed))
    imported = _historical_cli(
        scope_path, "import-historical-baseline", "--archive-path", str(samples / "soa-archive-a.json"),
    )
    assert imported["status"] == "imported" and not transport.requests
    options = ["--acquisition-profile-path", str(profile), "--report-path", str(report)]

    def run():
        delivery = _historical_cli(scope_path, "run-scope", *options)
        return delivery, _export_historical_cli(scope_path, delivery["job"]["run_id"], tmp_path)

    delivery, partial = run()
    partial_id = delivery["job"]["run_id"]
    outcome = delivery["acquisition_result_v2"]
    assert outcome["status"] == "partial"
    assert outcome["counts"]["valid_snapshots"] == outcome["counts"]["unresolved"] == 1
    assert outcome["summary"] == {"checked": 0, "succeeded": 0, "failed": 0}
    assert outcome["dispositions"][0]["reason"] == "scope.incomplete_coverage"
    assert [(item["url"], item["item_state"]) for item in partial["discovered_items"]] == [(new_url, "new")]
    note = partial["status"]["message"]
    assert partial["status"]["counts"]["warnings"] == 1
    assert "coverage.pagination_incomplete" in note and continuation in note
    assert "Review the approved scope" in note and continuation in report.read_text(encoding="utf-8")
    with closing(Storage(db_path)) as storage:
        tracking = staged_workflow.build_tracking_report(scope_path, storage=storage, run_id=partial_id)
    assert any(continuation in note for note in tracking.notes)

    transport.responses[seed] = (200, root, headers)
    _, complete = run()
    items = {item["url"]: item["item_state"] for item in complete["discovered_items"]}
    assert items == {old_url: "missing", new_url: "existing"}
    assert complete["status"]["counts"]["warnings"] == 0
    _, repeated = run()
    assert not [item for item in repeated["discovered_items"] if item["item_state"] in {"new", "missing"}]
    assert continuation not in transport.requests
    assert _export_historical_cli(scope_path, partial_id, tmp_path)["discovered_items"] == partial["discovered_items"]


@pytest.mark.parametrize("archive_state", ["target", "old-schema", "another-scope"])
def test_historical_api_unbound_run_resolves_expected_scope_before_admission(tmp_path: Path, monkeypatch, archive_state):
    archive_backed = archive_state == "target"
    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = tmp_path / "approved scope.yaml"
    scope_path.write_bytes((samples / "scope.yaml").read_bytes())
    plan = staged_workflow.load_monitor_scope_plan(scope_path)
    assert plan.scope_id is None
    seed = plan.seed_url
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    db = tmp_path / "tracking state #1.db"
    report = tmp_path / "api-run.md"
    headers = {"content-type": "text/html"}
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, (samples / "a.html").read_bytes(), headers),
        f"{seed}?page=2": (200, (samples / "page-2.html").read_bytes(), headers),
    })
    compiled = []

    def compile_gateway(*args, **kwargs):
        compiled.append(True)
        return _governed_gateway(transport)

    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_gateway)
    client = TestClient(create_app())
    body = {"scope_path": str(scope_path), "acquisition_profile_path": str(profile), "report_path": str(report)}

    empty = client.post("/api/v1/monitor-scopes/1/run", json=body)
    assert empty.status_code == 422 and not db.exists()
    assert not compiled and not transport.requests and not report.exists()

    if archive_backed:
        baseline = _historical_cli(
            scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"),
        )["baseline"]
    else:
        baseline = _historical_cli(
            scope_path, "bootstrap-scope", "--acquisition-profile-path", str(profile),
            "--report-path", str(tmp_path / "bootstrap.md"),
        )["job"]
    scope_id = baseline["scope_id"]
    with closing(Storage(db)) as storage:
        original = storage.get_crawl_scope(scope_id)
        unrelated = storage.add_crawl_scope(original.model_copy(update={
            "id": None, "seed_url": "https://example.com/unrelated/",
            "allowed_page_prefixes": ["/unrelated"], "baseline_run_id": None, "is_initialized": False,
        }))
        if archive_state == "old-schema":
            storage.conn.executescript(
                "DROP TABLE historical_baseline_pages; DROP TABLE historical_baseline_imports;"
            )
    if archive_state == "another-scope":
        other_archive = _historical_cli(
            samples / "soa-scope.yaml", "import-historical-baseline",
            "--archive-path", str(samples / "soa-archive-a.json"),
        )["baseline"]
        assert other_archive["scope_id"] != scope_id
    compiled.clear()
    transport.requests.clear()
    transport.responses[seed] = (200, (samples / "b.html").read_bytes(), headers)
    before = db.read_bytes()
    rejected = client.post(f"/api/v1/monitor-scopes/{unrelated.id}/run", json=body)
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["detail"]
    assert f"stored scope_id={scope_id}" in error and f"requested scope_id={unrelated.id}" in error
    assert not transport.requests and not compiled and not report.exists()
    assert db.read_bytes() == before

    accepted = client.post(f"/api/v1/monitor-scopes/{scope_id}/run", json=body)
    assert accepted.status_code == 201, accepted.text
    job = accepted.json()
    assert job["scope_id"] == scope_id and len(compiled) == 1 and report.is_file()
    manifest = _export_historical_cli(scope_path, job["run_id"], tmp_path)
    added, = [item for item in manifest["discovered_items"] if item["item_state"] == "new"]
    assert added["url"] == "https://example.com/reports/ai-governance"
    if archive_backed:
        assert added["metadata"]["prior_snapshot"]["run_id"] == baseline["run_id"]
        transport.requests.clear()
        narrowed = client.post(
            f"/api/v1/monitor-scopes/{scope_id}/run", json={**body, "max_pages": 1},
        )
        assert narrowed.status_code == 201, narrowed.text
        assert seed in transport.requests and f"{seed}?page=2" not in transport.requests
    with closing(Storage(db)) as storage:
        assert storage.get_crawl_scope(unrelated.id) == unrelated


@pytest.mark.parametrize("mutation", ["semantic", "range", "seed"])
@pytest.mark.parametrize("surface", ["cli", "mcp", "api-bound", "api-unbound"])
def test_historical_semantic_mismatch_precedes_admission(tmp_path: Path, monkeypatch, surface, mutation):
    from web_listening.mcp.tools import web_listening_run_scope

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    scope_path = samples / "scope.yaml"
    plan = staged_workflow.load_monitor_scope_plan(scope_path)
    seed = plan.seed_url
    db = tmp_path / "state.db"
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    report_path = tmp_path / "run.md"
    transport = _Transport({
        "https://example.com/robots.txt": (404, b"", {}),
        seed: (200, (samples / "b.html").read_bytes(), {"content-type": "text/html"}),
    })
    compiled = []

    def compile_gateway(*args, **kwargs):
        compiled.append(True)
        return _governed_gateway(transport)

    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_gateway)
    baseline = _historical_cli(
        scope_path, "import-historical-baseline", "--archive-path", str(samples / "archive-a.json"),
    )["baseline"]
    scope_id = baseline["scope_id"]
    before = db.read_bytes()
    if mutation == "range":
        mismatched = replace(plan, allowed_page_prefixes=["/research/topics/"], scope_fingerprint="")
    elif mutation == "seed":
        another_seed = "https://example.com/research/topics/another-report-list/"
        mismatched = replace(plan, seed_url=another_seed, allowed_page_prefixes=["/research/topics/"])
        transport.responses[another_seed] = transport.responses[seed]
    elif surface == "api-unbound":
        mismatched = replace(plan, max_pages=1)
    else:
        mismatched = replace(plan, site_key="unrelated-site")
    if surface == "api-bound":
        mismatched = replace(mismatched, scope_id=scope_id)
    wrong_scope = tmp_path / "mismatched-scope.yaml"
    wrong_scope.write_text(render_yaml_text(mismatched), encoding="utf-8")

    if surface == "cli":
        response = _historical_cli(
            wrong_scope, "run-scope", "--acquisition-profile-path", str(profile),
            "--report-path", str(report_path), code=1,
        )
        assert response["error"]["code"] == "scope.stored_mismatch"
        message = response["error"]["message"]
    elif surface == "mcp":
        response = web_listening_run_scope(
            str(wrong_scope), acquisition_profile_path=str(profile), report_path=str(report_path),
        )
        assert response["error"]["code"] == "scope.stored_mismatch"
        message = response["error"]["message"]
    else:
        response = TestClient(create_app()).post(
            f"/api/v1/monitor-scopes/{scope_id}/run",
            json={
                "scope_path": str(wrong_scope), "acquisition_profile_path": str(profile),
                "report_path": str(report_path),
            },
        )
        assert response.status_code == 422, response.text
        message = response.json()["detail"]
    assert "Use the approved scope from the archive import" in message
    if mutation != "semantic" and surface != "api-bound":
        assert "bootstrap-scope" in message and "import-historical-baseline" in message
    assert not compiled and not transport.requests and not report_path.exists()
    assert db.read_bytes() == before

@pytest.mark.parametrize("variant", ["table", "base", "tracking"])
def test_scope_v2_detects_business_link_identity_change(tmp_path, monkeypatch, variant):
    from hashlib import sha256

    samples = Path(__file__).parent / "fixtures" / "historical_baseline"
    archive = json.loads((samples / "soa-archive-a.json").read_text())
    old_url = "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/"
    new_url = "https://www.soa.org/resources/research-reports/2026/ai-life-uw-transition/"
    if variant in {"table", "tracking"}:
        before = f'<html><body><table><tr><td><a href="{old_url}">Report</a></td></tr></table></body></html>'
        after = before.replace(old_url, new_url if variant == "table" else old_url + "?utm_source=mail")
    else:
        before = '<html><head><base href="https://www.soa.org/resources/research-reports/2025/"></head><body><a href="report/">Report</a></body></html>'
        after = before.replace('/2025/', '/2026/')
        old_url = 'https://www.soa.org/resources/research-reports/2025/report/'
        new_url = 'https://www.soa.org/resources/research-reports/2026/report/'
    (tmp_path / 'soa-a.html').write_text(before, encoding='utf-8')
    archive['pages'][0]['sha256'] = sha256(before.encode()).hexdigest()
    archive_path = tmp_path / 'archive.json'
    archive_path.write_text(json.dumps(archive), encoding='utf-8')
    scope = samples / 'soa-scope.yaml'
    seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    transport = _Transport({'https://www.soa.org/robots.txt': (404, b'', {}), seed: (200, after.encode(), {'content-type': 'text/html'})})
    profile = tmp_path / 'profile.yaml'
    profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, site_url=seed))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    delivery = _historical_cli(scope, 'run-scope', '--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md'))
    manifest = _export_historical_cli(scope, delivery['job']['run_id'], tmp_path)
    states = {item['url']: item['item_state'] for item in manifest['discovered_items']}
    if variant == 'tracking':
        assert list(states.values()) == ['existing']
        assert delivery['acquisition_result_v2']['counts']['unchanged'] == 1
    else:
        assert states[new_url] == 'new' and states[old_url] == 'missing'
        assert delivery['acquisition_result_v2']['counts']['updated'] == 1


def test_scope_v2_page_limit_leaves_known_directory_unresolved(tmp_path, monkeypatch):
    from hashlib import sha256

    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    archive = json.loads((samples / 'archive-a.json').read_text())
    before = (samples / 'a.html').read_bytes().replace(b' rel="next"', b'')
    (tmp_path / 'a.html').write_bytes(before)
    (tmp_path / 'page-2.html').write_bytes((samples / 'page-2.html').read_bytes())
    archive['pages'][0]['sha256'] = sha256(before).hexdigest()
    archive_path = tmp_path / 'archive.json'
    archive_path.write_text(json.dumps(archive), encoding='utf-8')
    scope = samples / 'scope.yaml'
    seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, before, {'content-type': 'text/html'})})
    profile = tmp_path / 'profile.yaml'
    profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    delivery = _historical_cli(scope, 'run-scope', '--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md'), '--max-pages', '1')
    assert transport.requests == ['https://example.com/robots.txt', seed]
    v2 = delivery['acquisition_result_v2']
    assert v2['counts']['valid_snapshots'] == v2['counts']['unresolved'] == 1
    assert v2['summary']['checked'] == v2['summary']['succeeded'] == 0
    assert delivery['acquisition_result']['status'] == 'succeeded'
@pytest.mark.parametrize('scenario', ['redirect', 'missing_archive_page'])
def test_scope_v2_requires_approved_page_coverage(tmp_path, monkeypatch, scenario):
    from hashlib import sha256

    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    archive = json.loads((samples / 'archive-a.json').read_text())
    source = (samples / 'a.html').read_bytes().replace(
        b'<p><a rel="next" href="?page=2">Next page</a></p>',
        b'<table><tr><td><a href="?page=2">Next page</a></td></tr></table>',
    )
    (tmp_path / 'a.html').write_bytes(source)
    (tmp_path / 'page-2.html').write_bytes((samples / 'page-2.html').read_bytes())
    archive['pages'][0]['sha256'] = sha256(source).hexdigest()
    archive_path = tmp_path / 'archive.json'
    archive_path.write_text(json.dumps(archive), encoding='utf-8')
    scope = samples / 'scope.yaml'
    seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    page_two = f'{seed}?page=2'
    headers = {'content-type': 'text/html'}
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, source, headers), page_two: (200, (samples / 'page-2.html').read_bytes(), headers)})
    profile = tmp_path / 'profile.yaml'
    profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    complete = _historical_cli(scope, 'run-scope', *options)
    assert complete['acquisition_result_v2']['counts']['unchanged'] == 1
    assert complete['acquisition_result_v2']['counts']['valid_snapshots'] == 2
    transport.requests.clear()
    if scenario == 'redirect':
        transport.responses[page_two] = (302, b'', {'location': 'https://example.com/moved'})
        transport.responses['https://example.com/moved'] = (200, b'<html><body>Moved</body></html>', headers)
    elif scenario == 'missing_archive_page':
        transport.responses[seed] = (200, source.replace(b' href="?page=2"', b''), headers)
    delivery = _historical_cli(scope, 'run-scope', *options)
    assert delivery['acquisition_result']['status'] == 'succeeded'
    v2 = delivery['acquisition_result_v2']
    assert v2['counts']['valid_snapshots'] == v2['counts']['unresolved'] == 1
    assert v2['summary']['checked'] == v2['summary']['succeeded'] == 0
    manifest = _export_historical_cli(scope, delivery['job']['run_id'], tmp_path)
    assert manifest['run']['parent_run_id'] == str(delivery['job']['run_id'])
    if scenario == 'redirect':
        assert transport.requests == ['https://example.com/robots.txt', seed, page_two, 'https://example.com/moved']
    else:
        assert transport.requests == ['https://example.com/robots.txt', seed]


def test_page_limit_fixture_survives_windows_newlines(tmp_path, monkeypatch):
    original = Path.write_text
    def windows_write(path, data, *args, **kwargs):
        if path.name == 'a.html':
            data = data.replace('\n', '\r\n')
        return original(path, data, *args, **kwargs)
    monkeypatch.setattr(Path, 'write_text', windows_write)
    test_scope_v2_page_limit_leaves_known_directory_unresolved(tmp_path, monkeypatch)

def test_scope_v2_max_depth_skips_approved_child(tmp_path, monkeypatch):
    plan = replace(_scope_plan(max_pages=3), allowed_page_prefixes=['/research'], max_depth=2)
    plan = replace(plan, scope_fingerprint=staged_workflow.scope_identity_fingerprint(plan))
    scope, profile = _write_authority(tmp_path, plan)
    seed = plan.seed_url
    headers = {'content-type': 'text/html'}
    transport = _Transport({
        seed + 'robots.txt': (404, b'', {}),
        seed: (200, b'<main><a href="/research/one">One</a></main>', headers),
        seed + 'research/one': (200, b'<main><a href="/research/two">Two</a></main>', headers),
        seed + 'research/two': (200, b'<main>Two</main>', headers),
    })
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    _historical_cli(scope, 'bootstrap-scope', *options)
    complete = _historical_cli(scope, 'run-scope', *options)
    assert complete['acquisition_result_v2']['counts']['unchanged'] == 1
    transport.requests.clear()
    delivery = _historical_cli(scope, 'run-scope', *options, '--max-depth', '1')
    v2 = delivery['acquisition_result_v2']
    assert delivery['acquisition_result']['status'] == 'succeeded'
    assert v2['counts']['valid_snapshots'] == v2['counts']['unresolved'] == 1
    assert v2['summary']['checked'] == v2['summary']['succeeded'] == 0
    assert transport.requests == [seed + 'robots.txt', seed, seed + 'research/one']


def test_scope_v2_respects_reviewed_depth_boundary(tmp_path, monkeypatch):
    plan = replace(_scope_plan(max_pages=3), allowed_page_prefixes=['/research'], max_depth=1)
    plan = replace(plan, scope_fingerprint=staged_workflow.scope_identity_fingerprint(plan))
    scope, profile = _write_authority(tmp_path, plan)
    seed = plan.seed_url
    headers = {'content-type': 'text/html'}
    transport = _Transport({
        seed + 'robots.txt': (404, b'', {}),
        seed: (200, b'<main><a href="/research/one">One</a></main>', headers),
        seed + 'research/one': (200, b'<main><a href="/research/two">Two</a></main>', headers),
        seed + 'research/two': (200, b'<main>Two</main>', headers),
    })
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    _historical_cli(scope, 'bootstrap-scope', *options)
    complete = _historical_cli(scope, 'run-scope', *options)
    assert complete['acquisition_result_v2']['counts']['unchanged'] == 1


@pytest.mark.parametrize("destination", ["https://example.com/moved", "https://example.com/research/"])
def test_scope_v2_redirect_of_nonarchive_child_is_unresolved(tmp_path, monkeypatch, destination):
    seed = 'https://example.com/research/'
    plan = replace(_scope_plan(seed_url=seed), allowed_page_prefixes=['/research'], max_depth=1)
    plan = replace(plan, scope_fingerprint=staged_workflow.scope_identity_fingerprint(plan))
    scope, profile = _write_authority(tmp_path, plan)
    headers = {'content-type': 'text/html'}
    child = seed + 'page'
    transport = _Transport({
        'https://example.com/robots.txt': (404, b'', {}),
        seed: (200, b'<main><a href="page">Page</a></main>', headers),
        child: (200, b'<main>Page</main>', headers),
        'https://example.com/moved': (200, b'<main>Moved</main>', headers),
    })
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    _historical_cli(scope, 'bootstrap-scope', *options)
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['unchanged'] == 1
    transport.responses[child] = (302, b'', {'location': destination})
    delivery = _historical_cli(scope, 'run-scope', *options)
    assert delivery['acquisition_result']['status'] == 'succeeded'
    v2 = delivery['acquisition_result_v2']
    assert v2['counts']['valid_snapshots'] == v2['counts']['unresolved'] == 1
    assert v2['summary']['checked'] == v2['summary']['succeeded'] == 0
@pytest.mark.parametrize('scenario', ['file_redirect', 'file_limit', 'file_limit_no_download'])
def test_scope_v2_approved_file_coverage(tmp_path, monkeypatch, scenario):
    import base64
    from io import BytesIO
    from pypdf import PdfWriter

    seed = 'https://example.com/research/'
    plan = replace(_scope_plan(seed_url=seed), allowed_page_prefixes=['/research'], allowed_file_prefixes=['/reports'], max_depth=1, max_files=2)
    plan = replace(plan, scope_fingerprint=staged_workflow.scope_identity_fingerprint(plan))
    scope, profile = _write_authority(tmp_path, plan)
    writer = PdfWriter(); writer.add_blank_page(width=72, height=72)
    buffer = BytesIO(); writer.write(buffer); pdf = buffer.getvalue()
    urls = [f'https://example.com/reports/{i}.pdf' for i in (1, 2, 3)]
    html = '<html><body>' + ''.join(f'<a href="{url}">Report {i}</a>' for i, url in enumerate(urls)) + '</body></html>'
    responses = {'https://example.com/robots.txt': (404, b'', {}), seed: (200, html.encode(), {'content-type': 'text/html'})}
    responses.update({url: (200, pdf, {'content-type': 'application/pdf'}) for url in urls})
    responses['https://example.com/archive/1.pdf'] = (200, pdf, {'content-type': 'application/pdf'})
    transport = _Transport(responses)
    def compile_gateway(*args, **kwargs):
        gateway = _governed_gateway(transport, budget_limit=20)
        execute = gateway.registry.execute
        def execute_binary(request):
            result = execute(request)
            if result.content is None or result.content.media_type != 'application/pdf':
                return result
            return result.model_copy(update={'content': result.content.model_copy(update={'text': base64.b64encode(pdf).decode('ascii'), 'metadata': {'representation': 'base64', 'sha256_scope': 'decoded-bytes'}})})
        gateway.registry.execute = execute_binary
        return gateway
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow.settings, 'downloads_dir', tmp_path / 'downloads')
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', compile_gateway)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md'), '--download-files']
    if scenario == 'file_limit_no_download':
        options.remove('--download-files')
    _historical_cli(scope, 'bootstrap-scope', *options)
    complete = _historical_cli(scope, 'run-scope', *options)
    assert complete['acquisition_result_v2']['counts']['unchanged'] == 1
    assert urls[2] not in transport.requests
    transport.requests.clear()
    if scenario == 'file_redirect':
        responses[urls[0]] = (302, b'', {'location': 'https://example.com/archive/1.pdf'})
    else:
        options += ['--max-files', '1']
    delivery = _historical_cli(scope, 'run-scope', *options)
    assert delivery['acquisition_result']['status'] == 'succeeded'
    v2 = delivery['acquisition_result_v2']
    assert v2['counts']['unresolved'] == 1
    assert v2['summary']['checked'] == v2['summary']['succeeded'] == 0
    if scenario != 'file_redirect':
        assert urls[1] not in transport.requests
    else:
        assert 'https://example.com/archive/1.pdf' in transport.requests


def test_scope_v2_detects_confirmed_link_restoration(tmp_path, monkeypatch):
    from hashlib import sha256
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    archive = json.loads((samples / 'soa-archive-a.json').read_text())
    url = 'https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/'
    before = f'<html><body><table><tr><td><a href="{url}">Report</a></td></tr></table></body></html>'.encode()
    (tmp_path / 'soa-a.html').write_bytes(before)
    archive['pages'][0]['sha256'] = sha256(before).hexdigest()
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    scope = samples / 'soa-scope.yaml'; seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    headers = {'content-type': 'text/html'}
    transport = _Transport({'https://www.soa.org/robots.txt': (404, b'', {}), seed: (200, before.replace(f' href="{url}"'.encode(), b''), headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, site_url=seed))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    removed = _historical_cli(scope, 'run-scope', *options)
    assert removed['acquisition_result_v2']['counts']['updated'] == 1
    assert _export_historical_cli(scope, removed['job']['run_id'], tmp_path)['discovered_items'][0]['item_state'] == 'missing'
    transport.responses[seed] = (200, before, headers)
    restored = _historical_cli(scope, 'run-scope', *options)
    assert restored['acquisition_result']['status'] == 'succeeded'
    assert _export_historical_cli(scope, restored['job']['run_id'], tmp_path)['discovered_items'][0]['item_state'] == 'existing'
    assert restored['acquisition_result_v2']['counts']['updated'] == 1

def test_scope_v2_requires_latest_complete_directory_pages(tmp_path, monkeypatch):
    from hashlib import sha256
    from web_listening.blocks.monitor_scope_planner import compute_semantic_scope_fingerprint
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    plan = replace(staged_workflow.load_monitor_scope_plan(samples / 'scope.yaml'), max_pages=3)
    scope = tmp_path / 'scope.yaml'; scope.write_text(render_yaml_text(plan), encoding='utf-8')
    archive = json.loads((samples / 'archive-a.json').read_text())
    archive['scope_fingerprint'] = compute_semantic_scope_fingerprint(plan)
    source = (samples / 'a.html').read_bytes().replace(b'</main>', b'<table><tr><td><a>Third</a><a>Extra</a></td></tr></table></main>')
    (tmp_path / 'a.html').write_bytes(source)
    (tmp_path / 'page-2.html').write_bytes((samples / 'page-2.html').read_bytes())
    archive['pages'][0]['sha256'] = sha256(source).hexdigest()
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    seed = plan.seed_url; headers = {'content-type': 'text/html'}
    added = source.replace(b'<a>Third</a>', b'<a href="?page=3">Third</a>')
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, added, headers), seed + '?page=2': (200, (samples / 'page-2.html').read_bytes(), headers), seed + '?page=3': (200, b'<html><body>Third page</body></html>', headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    complete = _historical_cli(scope, 'run-scope', *options)
    assert complete['acquisition_result_v2']['counts']['updated'] == 1
    assert complete['acquisition_result_v2']['counts']['valid_snapshots'] == 3
    transport.requests.clear(); transport.responses[seed] = (200, source.replace(b'<a>Extra</a>', b'<a href="/reports/extra">Extra</a>'), headers)
    omitted = _historical_cli(scope, 'run-scope', *options)
    assert omitted['acquisition_result']['status'] == 'succeeded'
    assert seed + '?page=3' not in transport.requests
    assert omitted['acquisition_result_v2']['counts']['unresolved'] == 1
    assert omitted['acquisition_result_v2']['summary']['succeeded'] == 0
    transport.responses[seed] = (200, added, headers)
    restored = _historical_cli(scope, 'run-scope', *options)
    manifest = _export_historical_cli(scope, restored['job']['run_id'], tmp_path)
    assert not any(item['url'] == 'https://example.com/reports/extra' and item['item_state'] == 'missing' for item in manifest['discovered_items'])
    assert restored['acquisition_result_v2']['counts']['unchanged'] == 1

@pytest.mark.parametrize("partial_new", [False, True])
def test_scope_v2_does_not_infer_restoration_from_partial_run(tmp_path, monkeypatch, partial_new):
    from hashlib import sha256
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    archive = json.loads((samples / 'archive-a.json').read_text())
    link = b'<a href="/reports/insurance-ai-survey">Insurance AI Survey</a>'
    source = b'<html><body><table><tr><td>' + link + b'<a>More</a></td></tr></table><a href="?page=2">Next page</a></body></html>'
    (tmp_path / 'a.html').write_bytes(source)
    (tmp_path / 'page-2.html').write_bytes((samples / 'page-2.html').read_bytes())
    archive['pages'][0]['sha256'] = sha256(source).hexdigest()
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    scope = samples / 'scope.yaml'; seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    headers = {'content-type': 'text/html'}
    changed = (source.replace(b'<a>More</a>', b'<a href="/reports/new-report">More</a>') if partial_new else source.replace(b' href="/reports/insurance-ai-survey"', b''))
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, changed, headers), seed + '?page=2': (200, (samples / 'page-2.html').read_bytes(), headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    partial = _historical_cli(scope, 'run-scope', *options, '--max-pages', '1')
    assert partial['acquisition_result_v2']['counts']['unresolved'] == 1
    transport.responses[seed] = (200, changed if partial_new else source, headers)
    complete = _historical_cli(scope, 'run-scope', *options)
    assert complete['acquisition_result_v2']['counts']['updated' if partial_new else 'unchanged'] == 1

def test_scope_v2_tracking_only_ordinary_link_and_real_text(tmp_path, monkeypatch):
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    scope = samples / 'soa-scope.yaml'; seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    before = (samples / 'soa-a.html').read_bytes()
    url = b'https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/'
    headers = {'content-type': 'text/html'}
    transport = _Transport({'https://www.soa.org/robots.txt': (404, b'', {}), seed: (200, before.replace(url, url + b'?utm_source=mail'), headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, site_url=seed))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(samples / 'soa-archive-a.json'))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    tracking = _historical_cli(scope, 'run-scope', *options)
    assert tracking['acquisition_result']['status'] == 'succeeded'
    assert _export_historical_cli(scope, tracking['job']['run_id'], tmp_path)['discovered_items'][0]['item_state'] == 'existing'
    assert tracking['acquisition_result_v2']['counts']['unchanged'] == 1
    with closing(Storage(tmp_path / 'state.db')) as storage:
        assert storage.get_crawl_run(tracking['job']['run_id']).pages_changed == 1
        snapshots = storage.list_scope_page_snapshots(tracking['job']['scope_id'])
        assert snapshots[0].content_hash != snapshots[-1].content_hash
    transport.responses[seed] = (200, before.replace(url, url + b'?edition=2'), headers)
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1
    transport.responses[seed] = (200, before.replace(b'Bulletin for actuarial AI', b'Revised bulletin'), headers)
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1


@pytest.mark.parametrize('scenario', ['depth_boundary', 'redirect_duplicate', 'declared_pagination'])
def test_scope_v2_directory_depth_and_redirect_boundaries(tmp_path, monkeypatch, scenario):
    from hashlib import sha256
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    archive = json.loads((samples / 'archive-a.json').read_text())
    source = (samples / 'a.html').read_bytes().replace(b' rel="next"', b'')
    (tmp_path / 'a.html').write_bytes(source)
    (tmp_path / 'page-2.html').write_bytes((samples / 'page-2.html').read_bytes())
    archive['pages'][0]['sha256'] = sha256(source).hexdigest()
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    scope = samples / 'scope.yaml'; seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    page2 = seed + '?page=2'; headers = {'content-type': 'text/html'}
    extra = b'<a href="?page=3">Third</a><a href="/reports/new-report">New</a>'
    if scenario == 'declared_pagination':
        extra = extra.replace(b'<a href="?page=3">', b'<a rel="next" href="?page=3">')
    page2body = (samples / 'page-2.html').read_bytes().replace(b'</main>', extra + b'</main>')
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, source, headers), page2: (200, page2body, headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    if scenario == 'redirect_duplicate':
        transport.responses[page2] = (302, b'', {'location': seed})
        run = _historical_cli(scope, 'run-scope', *options)
        assert run['acquisition_result']['status'] == 'succeeded'
        assert run['acquisition_result_v2']['counts']['unresolved'] == 1
        assert run['acquisition_result_v2']['summary']['checked'] == 0
    elif scenario == 'declared_pagination':
        run = _historical_cli(scope, 'run-scope', *options)
        assert run['acquisition_result_v2']['counts']['unresolved'] == 1
    else:
        first = _historical_cli(scope, 'run-scope', *options)
        assert first['acquisition_result_v2']['counts']['updated'] == 1
        for _ in range(2):
            run = _historical_cli(scope, 'run-scope', *options)
            assert run['acquisition_result_v2']['counts']['unchanged'] == 1
            assert _export_historical_cli(scope, run['job']['run_id'], tmp_path)['status']['counts']['changed_items'] == 0
@pytest.mark.parametrize('keep_change', [True, False])
def test_scope_v2_content_compares_last_complete_run(tmp_path, monkeypatch, keep_change):
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    scope = samples / 'scope.yaml'; seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    original = (samples / 'a.html').read_bytes()
    changed = original.replace(b'Insurance AI Survey', b'Revised Insurance AI Survey')
    headers = {'content-type': 'text/html'}
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, changed, headers), seed + '?page=2': (200, (samples / 'page-2.html').read_bytes(), headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(samples / 'archive-a.json'))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    partial = _historical_cli(scope, 'run-scope', *options, '--max-pages', '1')
    assert partial['acquisition_result_v2']['counts']['unresolved'] == 1
    transport.responses[seed] = (200, changed if keep_change else original, headers)
    complete = _historical_cli(scope, 'run-scope', *options)
    assert complete['acquisition_result']['status'] == 'succeeded'
    manifest = _export_historical_cli(scope, complete['job']['run_id'], tmp_path)
    assert manifest['run']['parent_run_id'] == str(complete['job']['run_id'])
    seed_item, = [i for i in manifest['discovered_items'] if i['url'] == seed]
    assert seed_item['item_state'] == ('changed' if keep_change else 'existing')
    assert manifest['status']['counts']['changed_items'] == (1 if keep_change else 0)
    assert complete['acquisition_result_v2']['counts']['updated' if keep_change else 'unchanged'] == 1
    with closing(Storage(tmp_path / 'state.db')) as storage:
        assert storage.get_crawl_run(complete['job']['run_id']).pages_changed == (0 if keep_change else 1)


def test_scope_v2_tracking_only_strong_link(tmp_path, monkeypatch):
    from hashlib import sha256
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    archive = json.loads((samples / 'soa-archive-a.json').read_text())
    url = b'https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/'
    source = (samples / 'soa-a.html').read_bytes().replace(b'<a href="' + url + b'">Bulletin for actuarial AI</a>', b'<strong><a href="' + url + b'">Bulletin for actuarial AI</a></strong>')
    (tmp_path / 'soa-a.html').write_bytes(source); archive['pages'][0]['sha256'] = sha256(source).hexdigest()
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    scope = samples / 'soa-scope.yaml'; seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    headers = {'content-type': 'text/html'}
    transport = _Transport({'https://www.soa.org/robots.txt': (404, b'', {}), seed: (200, source.replace(url, url + b'?utm_source=mail'), headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, site_url=seed))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    run = _historical_cli(scope, 'run-scope', *options)
    assert _export_historical_cli(scope, run['job']['run_id'], tmp_path)['discovered_items'][0]['item_state'] == 'existing'
    assert run['acquisition_result_v2']['counts']['unchanged'] == 1
    with closing(Storage(tmp_path / 'state.db')) as storage:
        assert storage.get_crawl_run(run['job']['run_id']).pages_changed == 1
    transport.responses[seed] = (200, source.replace(url, url + b'?edition=2'), headers)
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1
    transport.responses[seed] = (200, source.replace(b'Bulletin for actuarial AI', b'Revised bulletin'), headers)
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1
@pytest.mark.parametrize('scenario', ['quality', 'file_limit', 'legacy'])
def test_scope_v2_incomplete_files_cannot_be_history_basis(tmp_path, monkeypatch, scenario):
    import base64
    from hashlib import sha256
    from io import BytesIO
    from pypdf import PdfWriter
    from web_listening.blocks.monitor_scope_planner import compute_semantic_scope_fingerprint
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    plan = replace(staged_workflow.load_monitor_scope_plan(samples / 'soa-scope.yaml'), max_files=2)
    scope = tmp_path / 'scope.yaml'; scope.write_text(render_yaml_text(plan), encoding='utf-8')
    archive = json.loads((samples / 'soa-archive-a.json').read_text())
    archive['scope_fingerprint'] = compute_semantic_scope_fingerprint(plan)
    seed = plan.seed_url
    urls = [f'https://www.soa.org/resources/research-reports/2025/{i}.pdf' for i in (1, 2)]
    source = (samples / 'soa-a.html').read_bytes().replace(b'</main>', ('<a href="' + urls[0] + '">File one</a><a href="' + urls[1] + '">File two</a><table><tr><td><a>New study</a></td></tr></table></main>').encode())
    (tmp_path / 'soa-a.html').write_bytes(source); archive['pages'][0]['sha256'] = sha256(source).hexdigest()
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    writer = PdfWriter(); writer.add_blank_page(width=72, height=72)
    buffer = BytesIO(); writer.write(buffer); pdf = buffer.getvalue()
    headers = {'content-type': 'text/html'}
    changed = source.replace(b'<a>New study</a>', b'<a href="/resources/research-reports/2026/new-study/">New study</a>')
    responses = {'https://www.soa.org/robots.txt': (404, b'', {}), seed: (200, changed, headers)}
    responses.update({url: (200, pdf, {'content-type': 'application/pdf'}) for url in urls})
    transport = _Transport(responses); quality_failure = scenario == 'quality'
    def compile_gateway(*args, **kwargs):
        gateway = _governed_gateway(transport, budget_limit=20, site_url=seed)
        execute = gateway.registry.execute
        def execute_binary(request):
            result = execute(request)
            if result.content is None or result.content.media_type != 'application/pdf':
                return result
            if quality_failure and str(request.url) == urls[0]:
                return result
            return result.model_copy(update={'content': result.content.model_copy(update={'text': base64.b64encode(pdf).decode('ascii'), 'metadata': {'representation': 'base64', 'sha256_scope': 'decoded-bytes'}})})
        gateway.registry.execute = execute_binary
        return gateway
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow.settings, 'downloads_dir', tmp_path / 'downloads')
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', compile_gateway)
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md'), '--download-files']
    partial = _historical_cli(scope, 'run-scope', *options, *(['--max-files', '1'] if scenario == 'file_limit' else []), code=1 if quality_failure else 0)
    if scenario == 'legacy':
        assert partial['acquisition_result_v2']['full_success']
    else:
        assert partial['acquisition_result_v2']['counts']['failed' if quality_failure else 'unresolved'] == 1
    if scenario == 'legacy':
        with closing(Storage(tmp_path / 'state.db')) as storage:
            job = storage.get_job(partial['job']['job_id'])
            storage.update_job(job.job_id, acquisition_result=job.acquisition_result)
    partial_manifest = _export_historical_cli(scope, partial['job']['run_id'], tmp_path)
    link = 'https://www.soa.org/resources/research-reports/2026/new-study/'
    assert any(i['url'] == link and i['item_state'] == 'new' for i in partial_manifest['discovered_items'])
    quality_failure = False
    complete = _historical_cli(scope, 'run-scope', *options)
    manifest = _export_historical_cli(scope, complete['job']['run_id'], tmp_path)
    assert manifest['run']['parent_run_id'] == str(complete['job']['run_id'])
    assert any(i['url'] == link and i['item_state'] == 'existing' for i in manifest['discovered_items'])
    assert complete['acquisition_result_v2']['counts']['updated'] == 1
@pytest.mark.parametrize('scenario', ['persisted_change', 'reverted', 'legacy', 'complete_without_body'])
def test_scope_v2_file_content_uses_last_complete_observation(tmp_path, monkeypatch, scenario):
    import base64
    from hashlib import sha256
    from io import BytesIO
    from pypdf import PdfWriter
    from web_listening.blocks.monitor_scope_planner import compute_semantic_scope_fingerprint
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    plan = replace(staged_workflow.load_monitor_scope_plan(samples / 'soa-scope.yaml'), max_files=2)
    scope = tmp_path / 'scope.yaml'; scope.write_text(render_yaml_text(plan), encoding='utf-8')
    archive = json.loads((samples / 'soa-archive-a.json').read_text())
    archive['scope_fingerprint'] = compute_semantic_scope_fingerprint(plan)
    seed = plan.seed_url; urls = [f'https://www.soa.org/resources/research-reports/2025/{i}.pdf' for i in (1, 2)]
    source = (samples / 'soa-a.html').read_bytes().replace(b'</main>', (''.join(f'<a href="{u}">File</a>' for u in urls) + '</main>').encode())
    (tmp_path / 'soa-a.html').write_bytes(source); archive['pages'][0]['sha256'] = sha256(source).hexdigest()
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    def pdf(width):
        writer = PdfWriter(); writer.add_blank_page(width=width, height=72)
        buffer = BytesIO(); writer.write(buffer); return buffer.getvalue()
    old, new = pdf(72), pdf(144); headers = {'content-type': 'text/html'}
    responses = {'https://www.soa.org/robots.txt': (404, b'', {}), seed: (200, source, headers)}
    responses.update({u: (200, old, {'content-type': 'application/pdf'}) for u in urls})
    transport = _Transport(responses)
    def compile_gateway(*args, **kwargs):
        gateway = _governed_gateway(transport, budget_limit=20, site_url=seed)
        execute = gateway.registry.execute
        def execute_binary(request):
            result = execute(request)
            if result.content is None or result.content.media_type != 'application/pdf':
                return result
            body = transport.responses[str(result.final_url)][1]
            return result.model_copy(update={'content': result.content.model_copy(update={'text': base64.b64encode(body).decode('ascii'), 'metadata': {'representation': 'base64', 'sha256_scope': 'decoded-bytes'}})})
        gateway.registry.execute = execute_binary
        return gateway
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db')
    monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow.settings, 'downloads_dir', tmp_path / 'downloads')
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', compile_gateway)
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md'), '--download-files']
    baseline = _historical_cli(scope, 'run-scope', *options)
    assert baseline['acquisition_result_v2']['counts']['unchanged'] == 1
    if scenario == 'legacy':
        with closing(Storage(tmp_path / 'state.db')) as storage:
            job = storage.get_job(baseline['job']['job_id'])
            storage.update_job(job.job_id, acquisition_result=job.acquisition_result)
    if scenario == 'complete_without_body':
        observe_options = [option for option in options if option != '--download-files']
        assert _historical_cli(scope, 'run-scope', *observe_options)['acquisition_result_v2']['counts']['unchanged'] == 1
    responses[urls[0]] = (200, new, {'content-type': 'application/pdf'})
    partial = _historical_cli(scope, 'run-scope', *options, '--max-files', '1')
    assert partial['acquisition_result_v2']['counts']['unresolved'] == 1
    partial_manifest = _export_historical_cli(scope, partial['job']['run_id'], tmp_path)
    partial_item, = [i for i in partial_manifest['discovered_items'] if i['url'] == urls[0]]
    assert partial_item['item_state'] == ('existing' if scenario == 'legacy' else 'changed')
    if scenario == 'reverted':
        responses[urls[0]] = (200, old, {'content-type': 'application/pdf'})
    complete = _historical_cli(scope, 'run-scope', *options)
    assert complete['acquisition_result']['status'] == 'succeeded'
    manifest = _export_historical_cli(scope, complete['job']['run_id'], tmp_path)
    assert manifest['run']['parent_run_id'] == str(complete['job']['run_id'])
    item, = [i for i in manifest['discovered_items'] if i['url'] == urls[0]]
    expect_change = scenario in {'persisted_change', 'complete_without_body'}
    assert item['item_state'] == ('changed' if expect_change else 'existing')
    assert complete['acquisition_result_v2']['counts']['updated' if expect_change else 'unchanged'] == 1
    with closing(Storage(tmp_path / 'state.db')) as storage:
        assert storage.get_crawl_run(complete['job']['run_id']).files_changed == (1 if scenario == 'reverted' else 0)


@pytest.mark.parametrize("declared", [False, True])
def test_scope_v2_in_scope_distinct_page_redirect_is_complete(tmp_path, monkeypatch, declared):
    from hashlib import sha256
    from web_listening.blocks.monitor_scope_planner import compute_semantic_scope_fingerprint
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    plan = replace(staged_workflow.load_monitor_scope_plan(samples / 'scope.yaml'), max_pages=3)
    scope = tmp_path / 'scope.yaml'; scope.write_text(render_yaml_text(plan), encoding='utf-8')
    archive = json.loads((samples / 'archive-a.json').read_text()); archive['scope_fingerprint'] = compute_semantic_scope_fingerprint(plan)
    source = (samples / 'a.html').read_bytes().replace(b'</main>', b'<table><tr><td><a>Third</a></td></tr></table></main>')
    (tmp_path / 'a.html').write_bytes(source); (tmp_path / 'page-2.html').write_bytes((samples / 'page-2.html').read_bytes())
    archive['pages'][0]['sha256'] = sha256(source).hexdigest(); archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    seed = plan.seed_url; original = seed + '?page=3'; final = seed + '?page=3-final'; headers = {'content-type': 'text/html'}
    current = source.replace(b'<a>Third</a>', b'<a rel="next" href="?page=3">Third</a>' if declared else b'<a href="?page=3">Third</a>')
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, current, headers), seed + '?page=2': (200, (samples / 'page-2.html').read_bytes(), headers), original: (301, b'', {'location': final}), final: (200, b'<html><body><a href="/reports/new-study">New</a></body></html>', headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, budget_limit=20))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    first = _historical_cli(scope, 'run-scope', *options); assert first['acquisition_result_v2']['counts']['updated'] == 1
    for _ in range(2):
        run = _historical_cli(scope, 'run-scope', *options)
        assert run['acquisition_result']['status'] == 'succeeded'
        manifest = _export_historical_cli(scope, run['job']['run_id'], tmp_path)
        assert any(i['url'] == 'https://example.com/reports/new-study' and i['item_state'] == 'existing' for i in manifest['discovered_items'])
        assert run['acquisition_result_v2']['counts']['unchanged'] == 1
@pytest.mark.parametrize('strong', [False, True])
@pytest.mark.parametrize('encoded_close', [False, True])
def test_scope_v2_tracking_with_business_query_in_both_directions(tmp_path, monkeypatch, strong, encoded_close):
    from hashlib import sha256
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    archive = json.loads((samples / 'soa-archive-a.json').read_text())
    raw_url = b'https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/'
    url = raw_url + (b'?edition=2%29' if encoded_close else b'?edition=2')
    source = (samples / 'soa-a.html').read_bytes().replace(raw_url, url)
    if strong:
        source = source.replace(b'<a href="' + url + b'">Bulletin for actuarial AI</a>', b'<strong><a href="' + url + b'">Bulletin for actuarial AI</a></strong>')
    (tmp_path / 'soa-a.html').write_bytes(source); archive['pages'][0]['sha256'] = sha256(source).hexdigest()
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    scope = samples / 'soa-scope.yaml'; seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    headers = {'content-type': 'text/html'}
    transport = _Transport({'https://www.soa.org/robots.txt': (404, b'', {}), seed: (200, source, headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, site_url=seed))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['unchanged'] == 1
    for body in (source.replace(url, url + b'&amp;utm_source=mail'), source):
        transport.responses[seed] = (200, body, headers)
        run = _historical_cli(scope, 'run-scope', *options)
        assert run['acquisition_result']['status'] == 'succeeded'
        assert _export_historical_cli(scope, run['job']['run_id'], tmp_path)['discovered_items'][0]['item_state'] == 'existing'
        assert run['acquisition_result_v2']['counts']['unchanged'] == 1
        with closing(Storage(tmp_path / 'state.db')) as storage:
            assert storage.get_crawl_run(run['job']['run_id']).pages_changed == 1
    transport.responses[seed] = (200, source.replace(b'edition=2', b'edition=3'), headers)
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1


def test_scope_v2_redirected_historical_pagination_is_complete(tmp_path, monkeypatch):
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    scope = samples / 'scope.yaml'; seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    page2 = seed + '?page=2'; final = seed + '?page=2-final'; headers = {'content-type': 'text/html'}
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, (samples / 'a.html').read_bytes(), headers), page2: (301, b'', {'location': final}), final: (200, (samples / 'page-2.html').read_bytes(), headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(samples / 'archive-a.json'))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    for _ in range(2):
        run = _historical_cli(scope, 'run-scope', *options)
        assert run['acquisition_result']['status'] == 'succeeded'
        assert run['acquisition_result_v2']['counts']['valid_snapshots'] == 2
        assert run['acquisition_result_v2']['counts']['unchanged'] == 1
    changed_page = (samples / 'page-2.html').read_bytes().replace(b'Intelligence Bulletin', b'Revised Intelligence Bulletin')
    transport.responses[final] = (200, changed_page, headers)
    changed = _historical_cli(scope, 'run-scope', *options)
    assert changed['acquisition_result_v2']['counts']['updated'] == 1
    manifest = _export_historical_cli(scope, changed['job']['run_id'], tmp_path)
    item, = [i for i in manifest['discovered_items'] if i['url'] == page2]
    assert item['item_state'] == 'changed'
    assert manifest['status']['counts']['changed_items'] == 1


def _round8_soa(tmp_path, monkeypatch, baseline, observed):
    from hashlib import sha256
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    archive = json.loads((samples / 'soa-archive-a.json').read_text())
    (tmp_path / 'soa-a.html').write_bytes(baseline); archive['pages'][0]['sha256'] = sha256(baseline).hexdigest()
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    scope = tmp_path / 'scope.yaml'; scope.write_bytes((samples / 'soa-scope.yaml').read_bytes())
    seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    transport = _Transport({'https://www.soa.org/robots.txt': (404, b'', {}), seed: (200, observed, {'content-type': 'text/html'})})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, site_url=seed))
    receipt = _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    return scope, seed, profile, transport, receipt


def test_scope_v2_tracking_preserves_emphasis_punctuation(tmp_path, monkeypatch):
    url = b'https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/?edition=2'
    source = b'<html><body><strong><a href="' + url + b'">Bulletin for actuarial AI</a>.</strong></body></html>'
    scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, source)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    for body, expected in [(source, 'unchanged'), (source.replace(url, url + b'&amp;utm_source=mail'), 'unchanged'), (source.replace(url, url + b'&amp;utm_source=mail').replace(b'</a>.', b'</a>!'), 'updated'), (source, 'updated'), (source.replace(url, url + b'&amp;utm_source=mail'), 'unchanged'), (source, 'unchanged'), (source.replace(b'edition=2', b'edition=3'), 'updated')]:
        transport.responses[seed] = (200, body, {'content-type': 'text/html'})
        result = _historical_cli(scope, 'run-scope', *options)
        assert result['acquisition_result']['status'] == 'succeeded'
        assert result['acquisition_result_v2']['counts'][expected] == 1
        manifest = _export_historical_cli(scope, result['job']['run_id'], tmp_path)
        assert manifest['status']['counts']['changed_items'] == (expected == 'updated')


@pytest.mark.parametrize('surface', ['api', 'mcp'])
def test_scope_v2_shared_entrypoint_supplies_following_cli_history(tmp_path, monkeypatch, surface):
    from web_listening.mcp.tools import web_listening_run_scope
    url = 'https://www.soa.org/resources/research-reports/2026/new-study/'
    source = b'<html><body><table><tr><td><a>Study</a></td></tr></table></body></html>'
    added = source.replace(b'<a>Study</a>', f'<a href="{url}">Study</a>'.encode())
    scope, seed, profile, transport, receipt = _round8_soa(tmp_path, monkeypatch, source, added)
    scope_id = receipt['baseline']['scope_id']; client = TestClient(create_app())
    if surface == 'api':
        response = client.post(f'/api/v1/monitor-scopes/{scope_id}/run', json={'scope_path': str(scope), 'acquisition_profile_path': str(profile), 'report_path': str(tmp_path / 'api.md')})
        assert response.status_code == 201, response.text
        job = response.json()
    else:
        result = web_listening_run_scope(str(scope), acquisition_profile_path=str(profile), report_path=str(tmp_path / 'mcp.md'))
        assert result['ok'] is True
        with closing(Storage(tmp_path / 'state.db')) as storage:
            job = storage.list_jobs(scope_id=scope_id, job_type='scope.run', limit=1)[0].model_dump(mode='json')
    assert job['status'] == 'completed'
    stored = client.get(f"/api/v1/jobs/{job['job_id']}/payload").json()
    assert stored['acquisition_result_v2']['counts']['updated'] == 1
    transport.responses[seed] = (200, source, {'content-type': 'text/html'})
    run = _historical_cli(scope, 'run-scope', '--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'cli.md'))
    manifest = _export_historical_cli(scope, run['job']['run_id'], tmp_path)
    assert any(i['url'] == url and i['item_state'] == 'missing' for i in manifest['discovered_items'])
    assert run['acquisition_result_v2']['counts']['updated'] == 1


def test_scope_v2_run_manifest_basis_is_frozen_before_job_delivery(tmp_path, monkeypatch):
    from web_listening.blocks import job_orchestration
    url = 'https://www.soa.org/resources/research-reports/2026/new-study/'
    source = f'<html><body><table><tr><td><a href="{url}">Study</a></td></tr></table></body></html>'.encode()
    absent = source.replace(f' href="{url}"'.encode(), b'')
    scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, absent)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    original = job_orchestration.persist_job_result; captured = {}
    def delay_job(**kwargs):
        if kwargs.get('job_type') == 'scope.run' and kwargs.get('run_id') == 2:
            run = _historical_cli(scope, 'run-scope', *options)
            captured['run'] = run
            captured['first'] = _export_historical_cli(scope, run['job']['run_id'], tmp_path)
        return original(**kwargs)
    monkeypatch.setattr(job_orchestration, 'persist_job_result', delay_job)
    _historical_cli(scope, 'run-scope', *options)
    run = captured['run']; again = _export_historical_cli(scope, run['job']['run_id'], tmp_path)
    assert run['acquisition_result_v2']['counts']['updated'] == 1
    assert captured['first']['discovered_items'] == again['discovered_items']
    assert captured['first']['status']['counts']['changed_items'] == again['status']['counts']['changed_items']
    assert any(i['url'] == url and i['item_state'] == 'missing' for i in again['discovered_items'])
@pytest.mark.parametrize('surface', ['api', 'mcp'])
def test_scope_shared_entrypoint_incomplete_run_is_not_history(tmp_path, monkeypatch, surface):
    from web_listening.mcp.tools import web_listening_run_scope
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    scope = tmp_path / 'scope.yaml'; scope.write_bytes((samples / 'scope.yaml').read_bytes())
    seed = staged_workflow.load_monitor_scope_plan(scope).seed_url
    original = (samples / 'a.html').read_bytes(); changed = original.replace(b'Insurance AI Survey', b'Revised Insurance AI Survey')
    headers = {'content-type': 'text/html'}
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, changed, headers), seed + '?page=2': (200, (samples / 'page-2.html').read_bytes(), headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport))
    receipt = _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(samples / 'archive-a.json'))
    scope_id = receipt['baseline']['scope_id']; client = TestClient(create_app())
    if surface == 'api':
        response = client.post(f'/api/v1/monitor-scopes/{scope_id}/run', json={'scope_path': str(scope), 'acquisition_profile_path': str(profile), 'report_path': str(tmp_path / 'api.md'), 'max_pages': 1})
        assert response.status_code == 201, response.text
        job = response.json()
    else:
        result = web_listening_run_scope(str(scope), acquisition_profile_path=str(profile), report_path=str(tmp_path / 'mcp.md'), max_pages=1)
        assert result['ok'] is True
        with closing(Storage(tmp_path / 'state.db')) as storage:
            job = storage.list_jobs(scope_id=scope_id, job_type='scope.run', limit=1)[0].model_dump(mode='json')
    assert job['status'] == 'completed'
    payload = client.get(f"/api/v1/jobs/{job['job_id']}/payload").json()
    assert payload['acquisition_result_v2']['counts']['unresolved'] == 1
    transport.responses[seed] = (200, original, headers)
    complete = _historical_cli(scope, 'run-scope', '--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'cli.md'))
    assert complete['acquisition_result_v2']['counts']['unchanged'] == 1

def test_scope_manifest_legacy_run_without_frozen_basis_is_conservative(tmp_path, monkeypatch):
    url = 'https://www.soa.org/resources/research-reports/2026/new-study/'
    source = b'<html><body><table><tr><td><a>Study</a></td></tr></table></body></html>'
    added = source.replace(b'<a>Study</a>', f'<a href="{url}">Study</a>'.encode())
    scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, added)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    _historical_cli(scope, 'run-scope', *options)
    transport.responses[seed] = (200, source, {'content-type': 'text/html'})
    run = _historical_cli(scope, 'run-scope', *options)
    first = _export_historical_cli(scope, run['job']['run_id'], tmp_path)
    assert any(i['url'] == url and i['item_state'] == 'missing' for i in first['discovered_items'])
    with closing(Storage(tmp_path / 'state.db')) as storage:
        snapshot, = storage.list_page_snapshots_for_run(run['job']['scope_id'], run['job']['run_id'])
        metadata = dict(snapshot.metadata_json); metadata.pop('archive_comparison_run_ids')
        storage.conn.execute('UPDATE page_snapshots SET metadata_json = ? WHERE id = ?', (json.dumps(metadata), snapshot.id))
        storage.conn.commit()
    legacy = _export_historical_cli(scope, run['job']['run_id'], tmp_path)
    assert not any(i['url'] == url and i['item_state'] == 'missing' for i in legacy['discovered_items'])
@pytest.mark.parametrize('strong', [False, True])
@pytest.mark.parametrize('business_query', [False, True])
@pytest.mark.parametrize('suffix', ['—Draft🌱', '—Draft?x', '—Draft+%25#片段'])
def test_scope_v2_tracking_preserves_unicode_after_link(tmp_path, monkeypatch, strong, business_query, suffix):
    url = 'https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/' + ('?edition=2' if business_query else '')
    separator = '&amp;' if business_query else '?'
    link = f'<a href="{url}">Bulletin</a>'
    body = f'<strong>{link}{suffix}</strong>' if strong else f'{link}{suffix}'
    source = f'<html><body><main>{body}</main></body></html>'.encode()
    scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, source)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    tracked = source.replace(url.encode(), (url + separator + 'utm_source=mail').encode())
    final = tracked.replace(b'Draft', b'Final')
    restored = source.replace(b'Draft', b'Final')
    for current, expected in [(source, 'unchanged'), (tracked, 'unchanged'), (final, 'updated'), (restored, 'unchanged')]:
        transport.responses[seed] = (200, current, {'content-type': 'text/html'})
        run = _historical_cli(scope, 'run-scope', *options)
        assert run['acquisition_result']['status'] == 'succeeded'
        assert run['acquisition_result_v2']['counts'][expected] == 1
        manifest = _export_historical_cli(scope, run['job']['run_id'], tmp_path)
        assert manifest['status']['counts']['changed_items'] == (expected == 'updated')
    with closing(Storage(tmp_path / 'state.db')) as storage:
        snapshots = storage.list_scope_page_snapshots(run['job']['scope_id'])
        assert len({s.content_hash for s in snapshots}) > 1
    changed_url = restored.replace((b'edition=2' if business_query else url.encode()), (b'edition=3' if business_query else (url + '?edition=3').encode()))
    transport.responses[seed] = (200, changed_url, {'content-type': 'text/html'})
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1
@pytest.mark.parametrize('case', ['fragment', 'image', 'repeated', 'query_order'])
def test_scope_v2_tracking_only_html_link_variants(tmp_path, monkeypatch, case):
    base = 'https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/'
    url = base + ('#abstract' if case == 'fragment' else '?edition=2&amp;lang=en' if case == 'query_order' else '')
    label = '<img src="https://www.soa.org/cover.png" alt="Bulletin">' if case == 'image' else 'Bulletin'
    anchor = f'<a href="{url}">{label}</a>'
    content = f'<p>{anchor}</p>' * (2 if case == 'repeated' else 1)
    source = f'<html><body><main><h1>Reports</h1>{content}</main></body></html>'.encode()
    if case == 'fragment':
        tracked_url = base + '?utm_source=mail#abstract'
    elif case == 'query_order':
        tracked_url = base + '?lang=en&amp;edition=2&amp;utm_source=mail'
    else:
        tracked_url = base + '?utm_source=mail'
    tracked_anchor = f'<a href="{tracked_url}">{label}</a>'
    tracked_content = f'<p>{anchor}</p><p>{tracked_anchor}</p>' if case == 'repeated' else f'<p>{tracked_anchor}</p>'
    tracked = f'<html><body><main><h1>Reports</h1>{tracked_content}</main></body></html>'.encode()
    scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, source)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['unchanged'] == 1
    transport.responses[seed] = (200, tracked, {'content-type': 'text/html'})
    result = _historical_cli(scope, 'run-scope', *options)
    assert result['acquisition_result']['status'] == 'succeeded'
    manifest = _export_historical_cli(scope, result['job']['run_id'], tmp_path)
    assert any(i['item_state'] == 'existing' and i['url'].startswith(base) for i in manifest['discovered_items'])
    assert result['acquisition_result_v2']['counts']['unchanged'] == 1
    assert manifest['status']['counts']['changed_items'] == 0
    with closing(Storage(tmp_path / 'state.db')) as storage:
        assert storage.get_crawl_run(result['job']['run_id']).pages_changed == 1
    if case == 'fragment':
        transport.responses[seed] = (200, tracked.replace(b'#abstract', b'#conclusion'), {'content-type': 'text/html'})
        assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1
        transport.responses[seed] = (200, tracked, {'content-type': 'text/html'})
        assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1
    changed = tracked.replace(b'Bulletin', b'Revised bulletin')
    transport.responses[seed] = (200, changed, {'content-type': 'text/html'})
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1
    changed_business = tracked.replace(b'edition=2', b'edition=3') if case == 'query_order' else tracked.replace(base.encode(), (base + 'other/').encode())
    transport.responses[seed] = (200, changed_business, {'content-type': 'text/html'})
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1


@pytest.mark.parametrize('order', ['alias_first', 'direct_first'])
@pytest.mark.parametrize('two_required', [False, True])
@pytest.mark.parametrize('page_limit', [None, 4])
def test_scope_v2_alias_coverage_depends_on_approved_history(tmp_path, monkeypatch, order, two_required, page_limit):
    from hashlib import sha256
    from web_listening.blocks.monitor_scope_planner import compute_semantic_scope_fingerprint
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    plan = replace(staged_workflow.load_monitor_scope_plan(samples / 'scope.yaml'), max_pages=5, max_depth=2)
    scope = tmp_path / 'scope.yaml'; scope.write_text(render_yaml_text(plan), encoding='utf-8')
    archive = json.loads((samples / 'archive-a.json').read_text()); archive['scope_fingerprint'] = compute_semantic_scope_fingerprint(plan)
    seed = plan.seed_url; branch1 = seed + '?page=1'; branch2 = seed + '?page=2'; direct = seed + '?page=4'; alias = seed + ('?page=3' if order == 'alias_first' else '?page=5')
    root = b'<html><body><main><a href="?page=1">Branch one</a><a href="?page=2">Branch two</a></main></body></html>'
    def branch(title, target):
        return f'<html><body><main><h1>{title}</h1><a href="{target}">Report</a></main></body></html>'.encode()
    final = b'<html><body><main><h1>Target page</h1></main></body></html>'
    direct_href = '?page=4'; alias_href = '?page=3' if order == 'alias_first' else '?page=5'
    branch1_current = branch('Branch one', alias_href if order == 'alias_first' else direct_href)
    branch2_current = branch('Branch two', direct_href if order == 'alias_first' else alias_href)
    archived1 = branch1_current if two_required else branch('Branch one', direct_href)
    archived2 = branch2_current if two_required else branch('Branch two', direct_href)
    pages = [(seed, 'a.html', root), (branch1, 'branch1.html', archived1), (branch2, 'branch2.html', archived2), (direct, 'direct.html', final)]
    if two_required:
        pages.append((alias, 'alias.html', final))
    archive['coverage']['expected_page_urls'] = [url for url, _, _ in pages]
    archive['pages'] = []
    for url, name, body in pages:
        (tmp_path / name).write_bytes(body)
        archive['pages'].append({'original_url': url, 'observed_at': '2026-11-10T14:30:00Z', 'path': name, 'sha256': sha256(body).hexdigest()})
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    headers = {'content-type': 'text/html'}
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, root, headers), branch1: (200, branch1_current, headers), branch2: (200, branch2_current, headers), direct: (200, final, headers), alias: (301, b'', {'location': direct})})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, budget_limit=20))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    for turn in range(2):
        transport.requests.clear()
        run_options = options + (['--max-pages', str(page_limit)] if page_limit else [])
        result = _historical_cli(scope, 'run-scope', *run_options)
        assert result['acquisition_result']['status'] == 'succeeded'
        assert result['acquisition_result_v2']['counts']['valid_snapshots'] == 4
        assert direct in transport.requests
        assert (alias in transport.requests) == (page_limit is None or order == 'alias_first')
        incomplete = two_required or (page_limit == 4 and order == 'direct_first')
        expected = 'unresolved' if incomplete else ('updated' if turn == 0 else 'unchanged')
        assert result['acquisition_result_v2']['counts'][expected] == 1
        assert result['acquisition_result_v2']['summary']['checked'] == (0 if incomplete else 1)

@pytest.mark.parametrize('absolute', [False, True])
def test_scope_v2_redirect_with_fixed_document_base(tmp_path, monkeypatch, absolute):
    base = b'https://www.soa.org/resources/research-reports/2025/'
    relative = b'research-ai-bulletin/'
    href = base + relative if absolute else relative
    source = b'<html><head><base href="' + base + b'"></head><body><main><h1>Research</h1><a href="' + href + b'">Research report</a></main></body></html>'
    scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, source)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    baseline = _historical_cli(scope, 'run-scope', *options)
    assert baseline['acquisition_result_v2']['counts']['unchanged'] == 1
    final = seed + 'index/'
    transport.responses[seed] = (301, b'', {'location': final})
    transport.responses[final] = (200, source, {'content-type': 'text/html'})
    for _ in range(2):
        result = _historical_cli(scope, 'run-scope', *options)
        assert result['acquisition_result']['status'] == 'succeeded'
        assert result['acquisition_result_v2']['counts']['unchanged'] == 1
        manifest = _export_historical_cli(scope, result['job']['run_id'], tmp_path)
        assert manifest['status']['counts']['changed_items'] == 0
        assert any(i['url'] == (base + relative).decode() and i['item_state'] == 'existing' for i in manifest['discovered_items'])
    changed = source.replace(href, base + b'new-report/' if absolute else b'new-report/')
    transport.responses[final] = (200, changed, {'content-type': 'text/html'})
    result = _historical_cli(scope, 'run-scope', *options)
    assert result['acquisition_result_v2']['counts']['updated'] == 1
    manifest = _export_historical_cli(scope, result['job']['run_id'], tmp_path)
    assert any(i['url'] == (base + b'new-report/').decode() and i['item_state'] == 'new' for i in manifest['discovered_items'])


@pytest.mark.parametrize('capture_alias', [False, True])
def test_scope_v2_depth_skipped_page_later_captured_by_alias(tmp_path, monkeypatch, capture_alias):
    from hashlib import sha256
    from web_listening.blocks.monitor_scope_planner import compute_semantic_scope_fingerprint
    samples = Path(__file__).parent / 'fixtures' / 'historical_baseline'
    plan = replace(staged_workflow.load_monitor_scope_plan(samples / 'scope.yaml'), max_pages=5, max_depth=2)
    scope = tmp_path / 'scope.yaml'; scope.write_text(render_yaml_text(plan), encoding='utf-8')
    seed = plan.seed_url; branch = seed + '?page=1'; alias = seed + '?page=2'; target = seed + '?page=3'
    root = b'<html><body><main><a href="?page=1">Branch</a></main></body></html>'
    branch_body = b'<html><body><main><a href="?page=3">Target</a></main></body></html>'
    target_body = b'<html><body><main><h1>Reports</h1></main></body></html>'
    archive = json.loads((samples / 'archive-a.json').read_text()); archive['scope_fingerprint'] = compute_semantic_scope_fingerprint(plan)
    pages = [(seed, 'a.html', root), (branch, 'branch.html', branch_body), (target, 'target.html', target_body)]
    archive['coverage']['expected_page_urls'] = [url for url, _, _ in pages]; archive['pages'] = []
    for url, name, body in pages:
        (tmp_path / name).write_bytes(body)
        archive['pages'].append({'original_url': url, 'observed_at': '2026-11-10T14:30:00Z', 'path': name, 'sha256': sha256(body).hexdigest()})
    archive_path = tmp_path / 'archive.json'; archive_path.write_text(json.dumps(archive), encoding='utf-8')
    headers = {'content-type': 'text/html'}
    online_root = root.replace(b'</main>', b'<a href="?page=2">Shortcut</a></main>')
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, online_root, headers), branch: (200, branch_body, headers), alias: (301, b'', {'location': target}), target: (200, target_body, headers)})
    profile = tmp_path / 'profile.yaml'; profile.write_text('profile_id: sealed-profile\n')
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, budget_limit=20))
    _historical_cli(scope, 'import-historical-baseline', '--archive-path', str(archive_path))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    for expected in ['updated', 'unchanged']:
        assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts'][expected] == 1
    if not capture_alias:
        transport.responses[seed] = (200, root, headers)
    result = _historical_cli(scope, 'run-scope', *options, '--max-depth', '1')
    assert result['acquisition_result']['status'] == 'succeeded'
    assert result['acquisition_result_v2']['counts']['unchanged' if capture_alias else 'unresolved'] == 1


@pytest.mark.parametrize('redirect', [False, True])
def test_scope_v2_unsaved_pdf_digest_changes(tmp_path, monkeypatch, redirect):
    import base64
    from io import BytesIO
    from pypdf import PdfWriter
    url = 'https://www.soa.org/resources/research-reports/2025/report.pdf'
    source = f'<html><body><main><h1>Reports</h1><a href="{url}">Report</a></main></body></html>'.encode()
    scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, source)
    def pdf(width):
        writer = PdfWriter(); writer.add_blank_page(width=width, height=72)
        buffer = BytesIO(); writer.write(buffer); return buffer.getvalue()
    old, new = pdf(72), pdf(144)
    transport.responses[url] = (200, old, {'content-type': 'application/pdf'})
    def compile_gateway(*args, **kwargs):
        gateway = _governed_gateway(transport, budget_limit=20, site_url=seed); execute = gateway.registry.execute
        def execute_binary(request):
            result = execute(request)
            if result.content is None or result.content.media_type != 'application/pdf':
                return result
            body = transport.responses[str(result.final_url)][1]
            return result.model_copy(update={'content': result.content.model_copy(update={'text': base64.b64encode(body).decode('ascii'), 'metadata': {'representation': 'base64', 'sha256_scope': 'decoded-bytes'}})})
        gateway.registry.execute = execute_binary
        return gateway
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', compile_gateway)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    for body, expected in [(old, 'unchanged'), (old, 'unchanged'), (new, 'updated'), (new, 'unchanged'), (old, 'updated')]:
        terminal = url.replace('report.pdf', 'edition-2.pdf' if body == new else 'edition-1.pdf') if redirect else url
        if redirect:
            transport.responses[url] = (301, b'', {'location': terminal})
        transport.responses[terminal] = (200, body, {'content-type': 'application/pdf'})
        result = _historical_cli(scope, 'run-scope', *options)
        assert result['acquisition_result']['status'] == 'succeeded'
        assert result['acquisition_result_v2']['counts'][expected] == 1
        manifest = _export_historical_cli(scope, result['job']['run_id'], tmp_path)
        item, = [i for i in manifest['discovered_items'] if i['url'] == url]
        assert item['item_state'] == ('changed' if expected == 'updated' else 'existing')
        assert not manifest['downloaded_assets']
        with closing(Storage(tmp_path / 'state.db')) as storage:
            assert storage.get_crawl_run(result['job']['run_id']).files_changed == 0


@pytest.mark.parametrize('case', ['valid', 'missing_digest', 'wrong_encoding', 'quality_failure', 'wrong_terminal', 'legacy', 'wrong_run', 'bad_json'])
def test_accepted_file_digest_requires_comparable_evidence(case):
    from types import SimpleNamespace
    from web_listening.blocks.tree_crawler import _accepted_file_digest
    url = 'https://example.com/reports/report.pdf'
    payload = {'result': {'state': 'succeeded', 'status_code': 200, 'final_url': url, 'content': {'sha256': 'a' * 64, 'metadata': {'representation': 'base64', 'sha256_scope': 'decoded-bytes'}}}}
    if case == 'missing_digest': payload['result']['content']['sha256'] = None
    if case == 'wrong_encoding': payload['result']['content']['metadata']['sha256_scope'] = 'encoded-bytes'
    if case == 'wrong_terminal': payload['result']['final_url'] = url + '?edition=2'
    attempt = SimpleNamespace(accepted=case != 'quality_failure', classification='accepted' if case != 'quality_failure' else 'failed_quality_gate', content_kind='document', authority_mode='legacy_compatibility' if case == 'legacy' else 'governed', scope_id=1, run_id=2 if case != 'wrong_run' else 3, final_url=url, canonical_json='{' if case == 'bad_json' else json.dumps(payload))
    observation = SimpleNamespace(attempt_id='attempt', scope_id=1, run_id=2, download_url=url)
    storage = SimpleNamespace(get_acquisition_attempt=lambda _: attempt)
    assert _accepted_file_digest(storage, observation) == (('a' * 64, url) if case == 'valid' else None)


@pytest.mark.parametrize('redirect', ['none', 'fixed', 'rotating'])
@pytest.mark.parametrize('scenario', ['normal', 'failed_prior', 'delayed_job', 'first_change', 'remove_alias'])
def test_ordinary_scope_unsaved_pdf_changes(tmp_path, monkeypatch, scenario, redirect):
    import base64
    from io import BytesIO
    from pypdf import PdfWriter
    seed = 'https://example.com/directory'; url = 'https://example.com/reports/report.pdf'
    plan = replace(_scope_plan(seed_url=seed), max_files=1, max_depth=1)
    plan = replace(plan, scope_fingerprint=compute_scope_fingerprint(seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes, allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode))
    scope, profile = _write_authority(tmp_path, plan)
    if (scenario in {'failed_prior', 'delayed_job', 'first_change'} and redirect != 'none') or (scenario == 'remove_alias' and redirect != 'fixed'): pytest.skip('covered by direct or fixed redirect control')
    source = f'<html><body><main><h1>Reports</h1><a href="{url}">Report</a></main></body></html>'.encode()
    def pdf(width):
        writer = PdfWriter(); writer.add_blank_page(width=width, height=72)
        buffer = BytesIO(); writer.write(buffer); return buffer.getvalue()
    old, new = pdf(72), pdf(144)
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, source, {'content-type': 'text/html'}), url: (200, old, {'content-type': 'application/pdf'})})
    if redirect != 'none':
        target = url.replace('report.pdf', 'edition-1.pdf')
        transport.responses[url] = (301, b'', {'location': target})
        transport.responses[target] = (200, old, {'content-type': 'application/pdf'})
    def compile_gateway(*args, **kwargs):
        gateway = _governed_gateway(transport, budget_limit=20); execute = gateway.registry.execute
        def execute_binary(request):
            result = execute(request)
            if result.content is None or result.content.media_type != 'application/pdf': return result
            body = transport.responses[str(result.final_url)][1]
            return result.model_copy(update={'content': result.content.model_copy(update={'text': base64.b64encode(body).decode('ascii'), 'metadata': {'representation': 'base64', 'sha256_scope': 'decoded-bytes'}})})
        gateway.registry.execute = execute_binary
        return gateway
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', compile_gateway)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    _historical_cli(scope, 'bootstrap-scope', *options)
    if scenario == 'remove_alias':
        first = _historical_cli(scope, 'run-scope', *options)
        before = _export_historical_cli(scope, first['job']['run_id'], tmp_path)
        transport.responses[seed] = (200, source.replace(f'<a href="{url}">Report</a>'.encode(), b''), {'content-type': 'text/html'})
        result = _historical_cli(scope, 'run-scope', *options)
        assert result['acquisition_result_v2']['counts']['updated'] == 1
        after = _export_historical_cli(scope, result['job']['run_id'], tmp_path)
        original, = [i for i in before['discovered_items'] if i['url'] == url]
        removed, = after['discovered_items']
        assert removed['url'] == url and removed['item_state'] == 'missing'
        assert removed['item_id'] == original['item_id']
        assert not after['downloaded_assets']
        return
    if scenario == 'delayed_job':
        from web_listening.blocks import job_orchestration
        original = job_orchestration.persist_job_result; captured = {}
        def delay_job(**kwargs):
            if kwargs.get('job_type') == 'scope.run' and kwargs.get('run_id') == 2:
                transport.responses[url] = (200, new, {'content-type': 'application/pdf'})
                captured['run'] = _historical_cli(scope, 'run-scope', *options)
                captured['first'] = _export_historical_cli(scope, captured['run']['job']['run_id'], tmp_path)
            return original(**kwargs)
        monkeypatch.setattr(job_orchestration, 'persist_job_result', delay_job)
        _historical_cli(scope, 'run-scope', *options)
        replay = _export_historical_cli(scope, captured['run']['job']['run_id'], tmp_path)
        assert captured['run']['acquisition_result_v2']['counts']['updated'] == 1
        assert captured['first']['discovered_items'] == replay['discovered_items']
        return
    sequence = [(new, 'updated'), (new, 'unchanged')] if scenario == 'first_change' else [(old, 'unchanged'), (old, 'unchanged'), (new, 'updated'), (new, 'unchanged')]
    for index, (body, expected) in enumerate(sequence):
        if index == 2 and scenario == 'failed_prior':
            transport.responses[url] = (403, b'', {'content-type': 'application/pdf'})
            failed = _historical_cli(scope, 'run-scope', *options, code=1)
            assert failed['acquisition_result_v2']['counts']['failed_evidence'] > 0
        target = url.replace('report.pdf', 'edition-2.pdf' if redirect == 'rotating' and body == new else 'edition-1.pdf') if redirect != 'none' else url
        if redirect != 'none': transport.responses[url] = (301, b'', {'location': target})
        transport.responses[target] = (200, body, {'content-type': 'application/pdf'})
        result = _historical_cli(scope, 'run-scope', *options)
        assert result['acquisition_result_v2']['counts'][expected] == 1
        manifest = _export_historical_cli(scope, result['job']['run_id'], tmp_path)
        item, = [i for i in manifest['discovered_items'] if i['url'] == url]
        assert item['item_state'] == ('changed' if expected == 'updated' else 'existing')
        assert manifest['status']['counts']['changed_items'] == (expected == 'updated')
        assert not manifest['downloaded_assets']
        with closing(Storage(tmp_path / 'state.db')) as storage:
            if redirect == 'none': assert storage.get_crawl_run(result['job']['run_id']).files_changed == 0


def test_default_run_report_preserves_each_job_artifact(tmp_path, monkeypatch):
    source = b'<html><body><main><h1>Reports</h1></main></body></html>'
    scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, source)
    monkeypatch.setattr(staged_workflow, 'build_run_report_path', lambda name: tmp_path / (name + '.md'))
    options = ['--acquisition-profile-path', str(profile)]
    first = _historical_cli(scope, 'run-scope', *options)
    second = _historical_cli(scope, 'run-scope', *options)
    client = TestClient(create_app())
    paths = []
    for result in (first, second):
        job = client.get(f"/api/v1/jobs/{result['job']['job_id']}/payload").json()
        path = Path(job['artifacts']['produced']['report_path']); paths.append(path)
        assert f"Run ID: `{result['job']['run_id']}`" in path.read_text(encoding='utf-8')
        assert job['acquisition_result_v2']['dispositions'][0]['artifact_id'] == f"scope-run-{result['job']['run_id']}:report"
    assert paths[0] != paths[1]
    explicit = tmp_path / 'explicit.md'
    _historical_cli(scope, 'run-scope', *options, '--report-path', str(explicit))
    last = _historical_cli(scope, 'run-scope', *options, '--report-path', str(explicit))
    assert f"Run ID: `{last['job']['run_id']}`" in explicit.read_text(encoding='utf-8')


@pytest.mark.parametrize('case', ['tracking', 'error'])
def test_ordinary_scope_tracking_and_error_page(tmp_path, monkeypatch, case):
    seed = 'https://example.com/directory'; url = 'https://example.com/resources/new-report/'
    plan = replace(_scope_plan(seed_url=seed), max_depth=1, allowed_page_prefixes=['/directory'])
    plan = replace(plan, scope_fingerprint=compute_scope_fingerprint(seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes, allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode))
    scope, profile = _write_authority(tmp_path, plan)
    source = f'<html><body><main><h1>Reports</h1><a href="{url}">Report</a></main></body></html>'.encode()
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, source, {'content-type': 'text/html'})})
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, budget_limit=20))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    _historical_cli(scope, 'bootstrap-scope', *options)
    for _ in range(2): assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['unchanged'] == 1
    if case == 'error':
        transport.responses[seed] = (200, b'<html><head><title>503 - Service unavailable</title></head><body><h1>503 - Service unavailable</h1></body></html>', {'content-type': 'text/html'})
        result = _historical_cli(scope, 'run-scope', *options)
        assert result['acquisition_result_v2']['summary']['succeeded'] == 0
        assert result['acquisition_result']['status'] == 'succeeded'
        transport.responses[seed] = (200, source, {'content-type': 'text/html'})
        assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['summary']['succeeded'] == 1
    else:
        transport.responses[seed] = (200, source.replace(url.encode(), (url + '?utm_source=mail').encode()), {'content-type': 'text/html'})
        result = _historical_cli(scope, 'run-scope', *options)
        assert result['acquisition_result_v2']['counts']['unchanged'] == 1
        manifest = _export_historical_cli(scope, result['job']['run_id'], tmp_path)
        assert [(i['url'], i['item_state']) for i in manifest['discovered_items']] == [(url, 'existing')]
        transport.responses[seed] = (200, source.replace(url.encode(), (url + '?edition=2').encode()), {'content-type': 'text/html'})
        assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1


def test_default_manifest_paths_preserve_run_identity(tmp_path, monkeypatch):
    source = b'<html><body><main><h1>Reports</h1></main></body></html>'
    scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, source)
    for name, suffix in [('build_default_manifest_yaml_path', '.yaml'), ('build_default_manifest_report_path', '.md'), ('build_default_manifest_json_path', '.json')]:
        monkeypatch.setattr(staged_workflow, name, lambda key, ext=suffix: tmp_path / (key + ext))
    run_options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    results = [_historical_cli(scope, 'run-scope', *run_options) for _ in range(2)]
    exports = [_historical_cli(scope, 'export-manifest', '--run-id', str(r['job']['run_id'])) for r in results]
    client = TestClient(create_app())
    artifacts = [client.get(f"/api/v1/jobs/{e['job']['job_id']}/payload").json()['artifacts']['produced'] for e in exports]
    for key in ('yaml_path', 'report_path', 'manifest_json_path'):
        assert artifacts[0][key] != artifacts[1][key]
    for result, item in zip(results, artifacts):
        assert json.loads(Path(item['manifest_json_path']).read_text(encoding='utf-8'))['run']['parent_run_id'] == str(result['job']['run_id'])
    explicit = tmp_path / 'chosen.json'
    for result in results:
        _historical_cli(scope, 'export-manifest', '--run-id', str(result['job']['run_id']), '--manifest-json-path', str(explicit))
    assert json.loads(explicit.read_text(encoding='utf-8'))['run']['parent_run_id'] == str(results[-1]['job']['run_id'])


@pytest.mark.parametrize('scope_kind', ['ordinary', 'archive'])
@pytest.mark.parametrize('order', ['alias_first', 'direct_first'])
def test_ordinary_listed_pdf_and_alias_share_terminal(tmp_path, monkeypatch, order, scope_kind):
    import base64
    from io import BytesIO
    from pypdf import PdfWriter
    seed = 'https://example.com/directory'; alias = 'https://example.com/reports/alias.pdf'; target = 'https://example.com/reports/target.pdf'
    if scope_kind == 'archive': alias = 'https://www.soa.org/resources/research-reports/2025/alias.pdf'; target = 'https://www.soa.org/resources/research-reports/2025/target.pdf'
    plan = replace(_scope_plan(seed_url=seed), max_files=3, max_depth=1)
    plan = replace(plan, scope_fingerprint=compute_scope_fingerprint(seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes, allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode))
    scope, profile = _write_authority(tmp_path, plan)
    urls = [alias, target] if order == 'alias_first' else [target, alias]
    source = ('<html><body><main><h1>Reports</h1>' + ''.join(f'<a href="{u}">Report</a>' for u in urls) + '</main></body></html>').encode()
    def pdf(width):
        writer = PdfWriter(); writer.add_blank_page(width=width, height=72)
        buffer = BytesIO(); writer.write(buffer); return buffer.getvalue()
    old, new = pdf(72), pdf(144)
    transport = _Transport({'https://example.com/robots.txt': (404, b'', {}), seed: (200, source, {'content-type': 'text/html'}), alias: (301, b'', {'location': target}), target: (200, old, {'content-type': 'application/pdf'})})
    def compile_gateway(*args, **kwargs):
        gateway = _governed_gateway(transport, budget_limit=20, site_url=seed); execute = gateway.registry.execute
        def execute_binary(request):
            result = execute(request)
            if result.content is None or result.content.media_type != 'application/pdf': return result
            body = transport.responses[str(result.final_url)][1]
            return result.model_copy(update={'content': result.content.model_copy(update={'text': base64.b64encode(body).decode('ascii'), 'metadata': {'representation': 'base64', 'sha256_scope': 'decoded-bytes'}})})
        gateway.registry.execute = execute_binary
        return gateway
    if scope_kind == 'archive':
        scope, seed, profile, transport, _ = _round8_soa(tmp_path, monkeypatch, source, source)
        transport.responses[alias] = (301, b'', {'location': target})
        transport.responses[target] = (200, old, {'content-type': 'application/pdf'})
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', compile_gateway)
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    if scope_kind == 'ordinary': _historical_cli(scope, 'bootstrap-scope', *options)
    for body, expected in [(old, 'unchanged'), (old, 'unchanged'), (new, 'updated'), (new, 'unchanged')]:
        transport.responses[target] = (200, body, {'content-type': 'application/pdf'})
        result = _historical_cli(scope, 'run-scope', *options)
        assert result['acquisition_result_v2']['counts'][expected] == 1
        manifest = _export_historical_cli(scope, result['job']['run_id'], tmp_path)
        items = {item['url']: item['item_state'] for item in manifest['discovered_items']}
        assert set(items) == {alias, target}
        assert items[alias] == ('changed' if expected == 'updated' else 'existing')
        assert items[target] == ('changed' if expected == 'updated' else 'existing')
        if scope_kind == 'ordinary': assert manifest['status']['counts']['changed_items'] == (expected == 'updated')
        assert not manifest['downloaded_assets']


@pytest.mark.parametrize('child', [False, True])
def test_navigation_only_error_has_separate_failure_evidence(tmp_path, monkeypatch, child):
    seed = 'https://example.com/'; target = seed + 'research'
    plan = replace(_scope_plan(seed_url=seed), max_depth=1, allowed_page_prefixes=['/research'])
    plan = replace(plan, scope_fingerprint=compute_scope_fingerprint(seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes, allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode))
    scope, profile = _write_authority(tmp_path, plan)
    link = b'<a href="/research">Research</a>'
    source = b'<html><body><main><h1>Directory</h1>' + link + b'</main></body></html>'
    transport = _Transport({seed + 'robots.txt': (404, b'', {}), seed: (200, source, {'content-type': 'text/html'}), target: (200, b'<html><body><main><h1>Research</h1></main></body></html>', {'content-type': 'text/html'})})
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, budget_limit=20))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    _historical_cli(scope, 'bootstrap-scope', *options)
    error = b'<html><head><title>503 - Service unavailable</title></head><body><h1>503 - Service unavailable</h1>' + (link if child else b'') + b'</body></html>'
    transport.responses[seed] = (200, error, {'content-type': 'text/html'})
    result = _historical_cli(scope, 'run-scope', *options)
    assert result['job']['run_id'] is not None and result['acquisition_result']['status'] == 'succeeded'
    v2 = result['acquisition_result_v2']; assert v2['summary']['succeeded'] == 0
    assert v2['counts']['valid_snapshots'] == int(child) and v2['counts']['failed_evidence'] >= 1
    saved = TestClient(create_app()).get(f"/api/v1/jobs/{result['job']['job_id']}/payload").json()
    assert saved['acquisition_result_v2'] == v2


def _ordinary_review_fixture(tmp_path, monkeypatch, source, extra=None):
    seed = 'https://example.com/directory'
    plan = replace(_scope_plan(seed_url=seed, max_pages=2), max_depth=1, allowed_page_prefixes=['/directory'])
    plan = replace(plan, scope_fingerprint=compute_scope_fingerprint(seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes, allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode))
    scope, profile = _write_authority(tmp_path, plan)
    responses = {'https://example.com/robots.txt': (404, b'', {}), seed: (200, source, {'content-type': 'text/html'})}
    responses.update(extra or {})
    transport = _Transport(responses)
    monkeypatch.setattr(staged_workflow.settings, 'db_path', tmp_path / 'state.db'); monkeypatch.setattr(staged_workflow.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(staged_workflow, '_compile_acquisition_gateway', lambda *a, **k: _governed_gateway(transport, budget_limit=20))
    options = ['--acquisition-profile-path', str(profile), '--report-path', str(tmp_path / 'run.md')]
    _historical_cli(scope, 'bootstrap-scope', *options)
    return scope, seed, transport, options


def test_remote_ordinary_restored_table_href_is_updated(tmp_path, monkeypatch):
    url = 'https://example.com/reports/study'
    source = f'<html><body><table><tr><td><a href="{url}">Study</a></td></tr></table></body></html>'.encode()
    scope, seed, transport, options = _ordinary_review_fixture(tmp_path, monkeypatch, source)
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['unchanged'] == 1
    transport.responses[seed] = (200, source.replace(f' href="{url}"'.encode(), b''), {'content-type': 'text/html'})
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['updated'] == 1
    transport.responses[seed] = (200, source, {'content-type': 'text/html'})
    restored = _historical_cli(scope, 'run-scope', *options)
    assert restored['acquisition_result_v2']['counts']['updated'] == 1
    manifest = _export_historical_cli(scope, restored['job']['run_id'], tmp_path)
    assert any(i['url'] == url and i['item_state'] == 'existing' for i in manifest['discovered_items'])
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['unchanged'] == 1


@pytest.mark.parametrize('revert', [False, True])
def test_remote_ordinary_partial_page_does_not_consume_change(tmp_path, monkeypatch, revert):
    child = 'https://example.com/directory/next'
    source = b'<html><body><main><h1>Old research</h1><a href="/directory/next">Next</a></main></body></html>'
    page = b'<html><body><main><h1>Second page</h1></main></body></html>'
    scope, seed, transport, options = _ordinary_review_fixture(tmp_path, monkeypatch, source, {child: (200, page, {'content-type': 'text/html'})})
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['unchanged'] == 1
    transport.responses[seed] = (200, source.replace(b'Old research', b'New research'), {'content-type': 'text/html'})
    partial = _historical_cli(scope, 'run-scope', *options, '--max-pages', '1')
    assert partial['acquisition_result_v2']['counts']['unresolved'] == 1
    if revert: transport.responses[seed] = (200, source, {'content-type': 'text/html'})
    complete = _historical_cli(scope, 'run-scope', *options)
    assert complete['acquisition_result_v2']['counts']['unchanged' if revert else 'updated'] == 1
    assert _historical_cli(scope, 'run-scope', *options)['acquisition_result_v2']['counts']['unchanged'] == 1
