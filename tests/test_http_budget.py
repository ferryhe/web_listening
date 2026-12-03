from __future__ import annotations

import pytest

from tests.test_access_gateway import ORIGIN, ScriptedTransport, gateway, read_body, response
from web_listening.blocks.http_budget import HttpBudget, HttpBudgetExhausted, http_request_context


def test_one_unit_stops_between_cold_robots_and_target_and_allows_warm_resume(tmp_path):
    root = "https://example.com"
    target = root + "/report"
    transport = ScriptedTransport({
        root + "/robots.txt": [response(404)],
        target: [response(200, b"report")],
    })
    access = gateway(transport, budget_limit=1)
    ledger = tmp_path / "budgets.sqlite"
    cold_budget = HttpBudget(ledger, "source/cold", 1)
    with pytest.raises(HttpBudgetExhausted):
        with cold_budget.operation("run", scope_key="source/report") as cold:
            access.request(target, consume=read_body)
    receipt = cold.receipt()
    assert transport.requests == [root + "/robots.txt"]
    assert receipt["used_this_operation"] == 1
    assert receipt["remaining"] == 0
    assert receipt["stop_reason"] == "http_budget.exhausted"
    assert [(event["kind"], event["status"], event["url"]) for event in receipt["events"]] == [
        ("robots", "attempted", root + "/robots.txt"),
        ("page", "blocked", target),
    ]

    warm_budget = HttpBudget(ledger, "source/warm", 1)
    with warm_budget.operation("run", scope_key="source/report") as warm:
        assert access.request(target, consume=read_body).value == b"report"
    assert transport.requests == [root + "/robots.txt", target]
    assert access._origin_states[ORIGIN].budget_used == 1
    assert [(event["kind"], event["status"]) for event in warm.receipt()["events"]] == [
        ("robots", "cache_hit"), ("page", "attempted"),
    ]


def test_redirect_and_counted_retry_share_allowance_with_later_download(tmp_path):
    source = "https://example.com"
    files = "https://other.example"
    from tests.test_access_gateway import OTHER_ORIGIN

    transport = ScriptedTransport({
        source + "/robots.txt": [response(404)],
        source + "/directory": [response(302, Location=files + "/directory")],
        files + "/robots.txt": [response(404), response(404)],
        files + "/directory": [TimeoutError("transient"), response(200, b"directory")],
        files + "/report.pdf": [response(200, b"%PDF-test")],
    })
    access = gateway(transport, origins=(ORIGIN, OTHER_ORIGIN))
    ledger = tmp_path / "budgets.sqlite"
    with HttpBudget(ledger, "source/day", 30).operation("run", scope_key="source/a") as run:
        from web_listening.blocks.access_gateway import AccessGatewayTransportError

        with pytest.raises(AccessGatewayTransportError, match="transient"):
            access.request(source + "/directory", consume=read_body)
        with http_request_context("page", attempt=2):
            assert access.request(files + "/directory", consume=read_body).value == b"directory"

    # A fresh run has its own gateway and robots cache, while retaining earlier debits.
    access = gateway(transport, origins=(ORIGIN, OTHER_ORIGIN))
    with HttpBudget(ledger, "source/day", 30).operation("download", scope_key="source/b") as download:
        with http_request_context("download"):
            assert access.request(files + "/report.pdf", consume=read_body).value == b"%PDF-test"
    with HttpBudget(ledger, "source/day", 30).operation("export", scope_key="source/b") as export:
        pass
    assert transport.requests == [
        source + "/robots.txt",
        source + "/directory",
        files + "/robots.txt",
        files + "/directory",
        files + "/directory",
        files + "/robots.txt",
        files + "/report.pdf",
    ]
    rows = [event for event in run.receipt()["events"] if event["status"] == "attempted"]
    assert [(event["url"], event["redirect_hop"], event["attempt"]) for event in rows] == [
        (source + "/robots.txt", 0, 1),
        (source + "/directory", 0, 1),
        (files + "/robots.txt", 1, 1),
        (files + "/directory", 1, 1),
        (files + "/directory", 0, 2),
    ]
    assert download.receipt()["used_before"] == 5
    assert download.receipt()["used_this_operation"] == 2
    assert download.receipt()["remaining"] == 23
    assert download.receipt()["events"][-1]["kind"] == "download"
    assert export.receipt()["used_before"] == 7
    assert export.receipt()["used_this_operation"] == 0
    assert export.receipt()["remaining"] == 23


def test_formal_cli_shares_30_across_directories_downloads_and_local_exports(tmp_path, monkeypatch):
    import base64
    import json
    from dataclasses import replace

    from jsonschema import Draft202012Validator
    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetReceipt
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint, render_yaml_text
    from web_listening.cli import app

    base = "https://example.com"
    first, second = base + "/directory-a", base + "/directory-b"
    pdf_url, final_pdf = base + "/files/report.pdf", base + "/files/real-report.pdf"
    pdf = b"%PDF-1.7\nfixed test file"
    transport = _Transport({
        base + "/robots.txt": (404, b"", {}),
        first: (200, b"<html><h1>Directory A</h1></html>", {"content-type": "text/html"}),
        second: (
            200, b"<html><h1>Directory B</h1></html>",
            {"content-type": "text/html"},
        ),
        pdf_url: (302, b"", {"Location": final_pdf}),
        final_pdf: (200, pdf, {"content-type": "application/pdf"}),
    })

    def compile_offline(*args, **kwargs):
        compiled = _governed_gateway(transport)
        execute = compiled.registry.execute

        def execute_binary(request):
            result = execute(request)
            if request.metadata["content_kind"] == "document":
                result = result.model_copy(update={"content": result.content.model_copy(update={
                    "text": base64.b64encode(pdf).decode(),
                    "metadata": {"representation": "base64", "sha256_scope": "decoded-bytes"},
                })})
            return result

        compiled.registry.execute = execute_binary
        return compiled

    paths = []
    for name, seed in (("a", first), ("b", second)):
        plan = replace(
            _scope_plan(seed_url=seed), scope_id=None, max_pages=1, max_files=1,
            allowed_page_prefixes=[f"/directory-{name}"], allowed_file_prefixes=["/files"],
        )
        plan = replace(plan, scope_fingerprint=compute_scope_fingerprint(
            seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
            allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
        ))
        scope = tmp_path / f"scope-{name}.yaml"
        scope.write_text(render_yaml_text(plan), encoding="utf-8")
        paths.append(scope)

    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_offline)
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    profile = tmp_path / "profile.yaml"
    profile.write_text("profile_id: sealed-profile\n", encoding="utf-8")
    budget = ["--http-budget-id", "research/2026-12-02", "--http-budget-limit", "30"]
    runner = CliRunner()

    def invoke(command, scope, *args):
        result = runner.invoke(app, [command, "--scope-path", str(scope), *budget, *args, "--json"])
        assert result.exit_code == 0, (result.stdout, result.exception)
        payload = json.loads(result.stdout)
        receipt = payload["artifacts"]["summary"]["http_budget"]
        Draft202012Validator(HttpBudgetReceipt.model_json_schema()).validate(receipt)
        assert receipt["scope_id"] == payload["job"]["scope_id"] or command == "export-manifest"
        assert receipt["run_id"] == payload["job"]["run_id"]
        return receipt

    def scheduled(command, scope, *args):
        return invoke(
            command, scope, "--acquisition-profile-path", str(profile),
            "--report-path", str(tmp_path / "scope-report.md"), *args,
        )

    bootstrap_a = scheduled("bootstrap-scope", paths[0], "--max-files", "0")
    bootstrap_b = scheduled("bootstrap-scope", paths[1], "--max-files", "0")
    monitor_a = scheduled("run-scope", paths[0], "--max-files", "0")
    monitor_b = scheduled("run-scope", paths[1], "--max-files", "0")
    transport.responses[second] = (
        200, b'<html><h1>Directory B</h1><a href="/files/report.pdf">Report</a></html>',
        {"content-type": "text/html"},
    )
    download = scheduled("run-scope", paths[1], "--download-files")
    manifest_json = tmp_path / "manifest.json"
    export_options = [
        "--run-id", str(download["run_id"]), "--manifest-json-path", str(manifest_json),
        "--yaml-path", str(tmp_path / "manifest.yaml"),
        "--report-path", str(tmp_path / "manifest.md"),
    ]
    export = invoke("export-manifest", paths[1], *export_options)
    saved = json.loads(manifest_json.read_text(encoding="utf-8"))
    assert len(saved["downloaded_assets"]) == 1
    repeated = invoke("export-manifest", paths[1], *export_options)
    assert json.loads(manifest_json.read_text(encoding="utf-8"))["downloaded_assets"] == saved["downloaded_assets"]
    first_calls = [base + "/robots.txt", first]
    second_calls = [base + "/robots.txt", second]
    assert transport.requests == [
        *first_calls, *second_calls, *first_calls, *second_calls, *second_calls, pdf_url, final_pdf,
    ]
    operations = [bootstrap_a, bootstrap_b, monitor_a, monitor_b, download, export, repeated]
    assert [row["used_before"] for row in operations] == [0, 2, 4, 6, 8, 12, 12]
    assert [row["used_this_operation"] for row in operations] == [2, 2, 2, 2, 4, 0, 0]
    assert [row["remaining"] for row in operations] == [28, 26, 24, 22, 18, 18, 18]
    assert bootstrap_a["scope_id"] != bootstrap_b["scope_id"]
    assert download["scope_id"] == export["scope_id"] == monitor_b["scope_id"]
    assert [event["kind"] for event in download["events"] if event["status"] == "attempted"] == [
        "robots", "page", "download", "download",
    ]
    assert export["operation"] == "local_export"
    status = runner.invoke(app, ["http-budget-status", "--http-budget-id", budget[1], "--json"])
    assert status.exit_code == 0
    receipts = json.loads(status.stdout)
    assert [row["operation_id"] for row in receipts] == [row["operation_id"] for row in operations]
    assert all(row["remaining"] == 18 for row in receipts)

    import sqlite3

    def committed_run_ids():
        with sqlite3.connect(staged_workflow.settings.db_path) as connection:
            return connection.execute("SELECT id FROM crawl_runs ORDER BY id").fetchall()

    before_stop = committed_run_ids()
    stopped = runner.invoke(app, [
        "run-scope", "--scope-path", str(paths[1]), "--acquisition-profile-path", str(profile),
        "--download-files", "--http-budget-id", "late-stop", "--http-budget-limit", "3", "--json",
    ])
    assert stopped.exit_code == 1
    stopped_receipt = json.loads(stopped.stdout)["http_budget"]
    assert stopped_receipt["scope_id"] == download["scope_id"] and stopped_receipt["run_id"] is None
    assert stopped_receipt["events"][-1]["url"] == final_pdf
    assert (stopped_receipt["used_this_operation"], stopped_receipt["remaining"]) == (3, 0)
    assert transport.requests[12:] == [*second_calls, pdf_url]
    assert committed_run_ids() == before_stop


def test_formal_api_mcp_and_cli_stop_before_seed_with_same_saved_allowance(tmp_path, monkeypatch):
    import json

    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec
    from web_listening.cli import app
    from web_listening.mcp.tools import web_listening_bootstrap_scope

    root = "https://example.com/"
    transport = _Transport({root + "robots.txt": (404, b"", {})})
    scope_path, profile_path = _write_authority(tmp_path, _scope_plan())
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: _governed_gateway(transport))
    database = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", database)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    spec = HttpBudgetSpec(budget_id="one", limit=1)
    client = TestClient(create_app())
    api = client.post(
        "/api/v1/monitor-scopes/1/bootstrap",
        json={
            "scope_path": str(scope_path), "acquisition_profile_path": str(profile_path),
            "http_budget": spec.model_dump(),
        },
    )
    assert api.status_code == 429
    stopped = api.json()
    assert stopped["error_code"] == "http_budget.exhausted"
    first = stopped["http_budget"]
    assert first["scope_id"] is None and first["run_id"] is None
    assert first["events"][-1]["url"] == root
    assert first["used_this_operation"] == 1

    mcp = web_listening_bootstrap_scope(
        str(scope_path), acquisition_profile_path=str(profile_path), http_budget=spec,
    )
    assert mcp["error_code"] == "http_budget.exhausted"
    assert mcp["http_budget"]["used_before"] == 1
    assert mcp["http_budget"]["events"][-1]["kind"] == "robots"

    cli = CliRunner().invoke(app, [
        "bootstrap-scope", "--scope-path", str(scope_path),
        "--acquisition-profile-path", str(profile_path),
        "--http-budget-id", "one", "--http-budget-limit", "1", "--json",
    ])
    assert cli.exit_code == 1
    assert json.loads(cli.stdout)["http_budget"]["used_this_operation"] == 0
    assert transport.requests == [root + "robots.txt"]
    assert not database.exists()
    status = client.get("/api/v1/http-budget-status", params={"budget_id": "one", "operation_id": first["operation_id"]})
    assert status.status_code == 200 and status.json() == [first]


def test_two_processes_cannot_spend_the_same_unit(tmp_path):
    import subprocess
    import sys

    from web_listening.blocks.http_budget import read_http_budget

    script = """
import sys
from tests.test_access_gateway import ScriptedTransport, gateway, read_body, response
from web_listening.blocks.http_budget import HttpBudget, HttpBudgetExhausted
robots = 'https://example.com/robots.txt'
transport = ScriptedTransport({robots: [response(404)]})
try:
    with HttpBudget(sys.argv[1], 'shared', 1).operation('run'):
        gateway(transport).request('https://example.com/page', consume=read_body)
except HttpBudgetExhausted:
    print(len(transport.requests))
else:
    raise AssertionError('expected exhaustion')
"""
    ledger = tmp_path / "allowance.db"
    children = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(ledger)], stdout=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    calls = []
    for child in children:
        stdout, _ = child.communicate(timeout=30)
        assert child.returncode == 0
        calls.append(int(stdout.strip()))
    assert sorted(calls) == [0, 1]
    receipts = read_http_budget(ledger, "shared")
    assert sum(row["attempted_this_operation"] for row in receipts) == 1
    assert all(row["remaining"] == 0 for row in receipts)


def test_killed_process_retains_uncertain_debit_until_restart(tmp_path):
    import subprocess
    import sys

    from web_listening.blocks.http_budget import HttpBudgetError, read_http_budget

    script = """
import os
import sys
from pathlib import Path
from tests.test_access_gateway import ScriptedTransport, gateway, read_body
from web_listening.blocks.http_budget import HttpBudget

def die_before_confirmation():
    Path(sys.argv[2]).write_text('transport invoked', encoding='utf-8')
    os._exit(73)

robots = 'https://example.com/robots.txt'
with HttpBudget(sys.argv[1], 'shared', 1).operation('bootstrap', scope_key='test/scope'):
    gateway(ScriptedTransport({robots: [die_before_confirmation]})).request(
        'https://example.com/page', consume=read_body
    )
"""
    ledger = tmp_path / "allowance.db"
    marker = tmp_path / "called"
    child = subprocess.run([sys.executable, "-c", script, str(ledger), str(marker)], timeout=30)
    assert child.returncode == 73 and marker.read_text(encoding="utf-8") == "transport invoked"
    first, = read_http_budget(ledger, "shared")
    assert first["attempted_this_operation"] == 0
    assert first["unconfirmed_this_operation"] == 1
    assert first["stop_reason"] is None and first["remaining"] == 0
    transport = ScriptedTransport({})
    with pytest.raises(HttpBudgetExhausted):
        with HttpBudget(ledger, "shared", 1).operation("run") as retry:
            gateway(transport).request("https://example.com/page", consume=read_body)
    assert not transport.requests and retry.receipt()["used_before"] == 1
    with pytest.raises(HttpBudgetError, match="different limit"):
        with HttpBudget(ledger, "shared", 2).operation("run"):
            pytest.fail("a repeated ID cannot buy extra allowance")


@pytest.mark.parametrize("failure", ["dns", "connect"])
def test_pinned_transport_before_http_does_not_spend_on_connection_failure(tmp_path, monkeypatch, failure):
    import socket

    from web_listening.blocks.access_gateway import AccessGateway
    from web_listening.blocks.site_diagnostic import SafePinnedTransport

    root = "https://example.com"
    access = AccessGateway(gateway(ScriptedTransport({})).config, transport=SafePinnedTransport())

    def fail(*args, **kwargs):
        raise (socket.gaierror("DNS failed") if failure == "dns" else OSError("connection failed"))

    if failure == "dns":
        monkeypatch.setattr(socket, "getaddrinfo", fail)
    else:
        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda *args, **kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))],
        )
        monkeypatch.setattr(socket, "create_connection", fail)
    ledger = tmp_path / "budget.db"
    with HttpBudget(ledger, "source", 1).operation("run") as usage:
        result = access.request(root + "/page", consume=read_body)
    assert result.decision.reason_code == ("robots.dns_error" if failure == "dns" else "robots.network_error")
    assert (usage.receipt()["used_this_operation"], usage.receipt()["remaining"]) == (0, 1)


def test_pinned_transport_debits_only_at_http_send_attempt(tmp_path, monkeypatch):
    import http.client
    import socket
    from dataclasses import replace

    from web_listening.blocks.access_gateway import AccessGateway
    from web_listening.blocks.site_diagnostic import SafePinnedTransport, normalize_origin

    root = "http://example.com"
    urls = []
    config = replace(gateway(ScriptedTransport({})).config, allowed_origins=frozenset({normalize_origin(root)}))
    access = AccessGateway(config, transport=SafePinnedTransport())

    class FakeSocket:
        def settimeout(self, value):
            pass

        def getpeername(self):
            return "93.184.216.34", 80

        def close(self):
            pass

    class FakeResponse:
        status = 404

        def getheaders(self):
            return []

        def read(self, size):
            return b""

        def close(self):
            pass

    class FakeConnection:
        def __init__(self, *args, **kwargs):
            self.sock = None

        def putrequest(self, method, path, **kwargs):
            self.path = path

        def putheader(self, name, value):
            pass

        def endheaders(self):
            urls.append(root + self.path)
            if self.path == "/page":
                raise http.client.RemoteDisconnected("fixed lost connection after write")

        def getresponse(self):
            return FakeResponse()

        def close(self):
            pass

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 80))])
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: FakeSocket())
    monkeypatch.setattr(http.client, "HTTPConnection", FakeConnection)
    budget = HttpBudget(tmp_path / "pinned.db", "source", 2)
    from web_listening.blocks.access_gateway import AccessGatewayTransportError

    with pytest.raises(AccessGatewayTransportError, match="fixed lost connection"):
        with budget.operation("run") as usage:
            access.request(root + "/page", consume=read_body)
    assert urls == [root + "/robots.txt", root + "/page"]
    assert [(event["url"], event["status"]) for event in usage.receipt()["events"]] == [
        (url, "attempted") for url in urls
    ]
    assert usage.receipt()["remaining"] == 0

    with pytest.raises(HttpBudgetExhausted):
        with budget.operation("run") as stopped:
            access.request(root + "/another-page", consume=read_body)
    assert len(urls) == 2
    assert stopped.receipt()["events"][-1]["url"] == root + "/another-page"

    from web_listening.blocks.http_budget import HttpBudgetError, http_send

    governed = HttpBudget(tmp_path / "pinned.db", "final-check", 1)
    with pytest.raises(HttpBudgetError, match="final send guard"):
        with governed.operation("run") as refused:
            def final_send_guard() -> None:
                assert refused.receipt()["unconfirmed_this_operation"] == 1
                raise HttpBudgetError("final send guard refused")

            with http_send(root + "/never", 0, before_send=final_send_guard):
                pytest.fail("the transport must not send after the final guard refuses")
    assert refused.receipt()["events"][-1]["status"] == "not_sent"
    assert (refused.receipt()["used_this_operation"], refused.receipt()["remaining"]) == (0, 1)

def test_budget_parser_returns_the_normal_export_error_envelope():
    import json
    from typer.testing import CliRunner
    from web_listening.cli import app

    result = CliRunner().invoke(app, [
        "export-manifest", "--scope-path", "scope.yaml", "--http-budget-id", "daily",
        "--http-budget-limit", "-1", "--json",
    ])
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    assert payload["contract_version"] == "job_delivery.v1"
    assert payload["job"]["job_type"] == "scope.manifest"
    assert payload["error"]["code"] == "parser.invalid"


@pytest.mark.parametrize("status_code", [404, 410])
def test_budgeted_rejected_seed_keeps_failed_batch_and_usage(tmp_path, monkeypatch, status_code):
    import json

    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.cli import app
    from web_listening.mcp.tools import web_listening_bootstrap_scope, web_listening_run_scope

    root = "https://example.com/"
    transport = _Transport({root + "robots.txt": (404, b"", {}), root: (status_code, b"", {})})
    scope_path, profile_path = _write_authority(tmp_path, _scope_plan())
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: _governed_gateway(transport))
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    options = ["run-scope", "--scope-path", str(scope_path), "--acquisition-profile-path", str(profile_path), "--json"]
    runner = CliRunner()
    control = runner.invoke(app, options)
    budgeted = runner.invoke(app, [*options, "--http-budget-id", "daily", "--http-budget-limit", "30"])
    assert control.exit_code == budgeted.exit_code == 1
    before, after = json.loads(control.stdout), json.loads(budgeted.stdout)
    assert before["error"]["code"] == after["error"]["code"] == "acquisition.not_full_success"
    assert before["acquisition_result"] == after["acquisition_result"]
    assert before["acquisition_result_v2"] == after["acquisition_result_v2"]
    assert "http_budget" not in before["artifacts"]["summary"]
    receipt = after["artifacts"]["summary"]["http_budget"]
    assert receipt["stop_reason"] == f"http.{status_code}"
    assert (receipt["attempted_this_operation"], receipt["remaining"]) == (2, 28)
    assert receipt["run_id"] is None
    assert read_http_budget(default_http_budget_path(), "daily") == [receipt]
    client = TestClient(create_app())
    endpoint = "/api/v1/monitor-scopes/1/bootstrap"
    body = {"scope_path": str(scope_path), "acquisition_profile_path": str(profile_path)}
    controlled_api = client.post(endpoint, json=body)
    budgeted_api = client.post(endpoint, json={**body, "http_budget": {"budget_id": "api", "limit": 30}})
    assert controlled_api.status_code == budgeted_api.status_code == 500
    assert controlled_api.json() == budgeted_api.json() == {"detail": "initial governed acquisition was rejected"}
    assert "X-HTTP-Budget-Operation-ID" not in controlled_api.headers
    assert budgeted_api.headers["X-HTTP-Budget-Operation-ID"]

    cli_bootstrap = ["bootstrap-scope", *options[1:]]
    normal_cli = runner.invoke(app, cli_bootstrap)
    metered_cli = runner.invoke(app, [
        *cli_bootstrap, "--http-budget-id", "cli-bootstrap", "--http-budget-limit", "30",
    ])
    assert normal_cli.exit_code == metered_cli.exit_code == 1
    before_bootstrap, after_bootstrap = json.loads(normal_cli.stdout), json.loads(metered_cli.stdout)
    assert before_bootstrap["error"] == after_bootstrap["error"]
    assert "http_budget_operation_id" not in before_bootstrap["artifacts"]["summary"]
    identifiers = {
        "api": budgeted_api.headers["X-HTTP-Budget-Operation-ID"],
        "cli-bootstrap": after_bootstrap["artifacts"]["summary"].get("http_budget_operation_id"),
    }

    mcp_args = {"scope_path": str(scope_path), "acquisition_profile_path": str(profile_path)}
    for budget_id, tool in (("mcp-bootstrap", web_listening_bootstrap_scope), ("mcp-run", web_listening_run_scope)):
        controlled_mcp = tool(**mcp_args)
        budgeted_mcp = tool(**mcp_args, http_budget=HttpBudgetSpec(budget_id=budget_id, limit=30))
        assert budgeted_mcp["error"]["exception_type"] == "InitialAcquisitionRejected"
        identifiers[budget_id] = budgeted_mcp["meta"].pop("http_budget_operation_id", None)
        assert controlled_mcp == budgeted_mcp
    assert all(identifiers.values()), identifiers
    for budget_id, operation_id in identifiers.items():
        usage, = read_http_budget(default_http_budget_path(), budget_id, operation_id=operation_id)
        assert usage["stop_reason"] == f"http.{status_code}" and usage["remaining"] == 28
    assert transport.requests == [root + "robots.txt", root] * 10


def test_governed_timeout_correlates_with_usage_across_formal_interfaces(tmp_path, monkeypatch):
    import json

    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.cli import app
    from web_listening.mcp.tools import web_listening_bootstrap_scope

    root = "https://example.com/"
    transport = _Transport({root + "robots.txt": (404, b"", {}), root: TimeoutError("fixed target timeout")})
    scope_path, profile_path = _write_authority(tmp_path, _scope_plan())
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: _governed_gateway(transport))
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    spec = HttpBudgetSpec(budget_id="daily", limit=30)
    common = ["bootstrap-scope", "--scope-path", str(scope_path), "--acquisition-profile-path", str(profile_path), "--json"]
    cli = CliRunner()
    baseline = cli.invoke(app, common)
    baseline_payload = json.loads(baseline.stdout)
    assert baseline_payload == {
        "schema_version": "governed-read-error.v1", "error_type": "AccessGatewayTransportError",
        "error_code": "gateway.transport.timeout", "message": "governed target read failed", "retryable": True,
    }

    def assert_timeout(payload, used_before):
        assert {key: value for key, value in payload.items() if key != "http_budget"} == baseline_payload
        receipt = payload["http_budget"]
        assert receipt["stop_reason"] == payload["error_code"]
        assert receipt["used_before"] == used_before
        assert (receipt["attempted_this_operation"], receipt["remaining"]) == (2, 28 - used_before)
        assert read_http_budget(default_http_budget_path(), "daily", operation_id=receipt["operation_id"]) == [receipt]
        return receipt["operation_id"]

    budgeted = cli.invoke(app, [*common, "--http-budget-id", "daily", "--http-budget-limit", "30"])
    assert budgeted.exit_code == 1
    first_id = assert_timeout(json.loads(budgeted.stdout), 0)
    api = TestClient(create_app()).post("/api/v1/monitor-scopes/1/bootstrap", json={
        "scope_path": str(scope_path), "acquisition_profile_path": str(profile_path), "http_budget": spec.model_dump(),
    })
    assert api.status_code == 502
    second_id = assert_timeout(api.json(), 2)
    third_id = assert_timeout(web_listening_bootstrap_scope(
        str(scope_path), acquisition_profile_path=str(profile_path), http_budget=spec,
    ), 4)
    assert len({first_id, second_id, third_id}) == 3
    assert transport.requests == [root + "robots.txt", root] * 4


def test_overlapping_governed_timeouts_return_their_own_receipts(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import default_http_budget_path, read_http_budget

    root = "https://example.com/"
    concurrent = Barrier(2)

    class ConcurrentTransport(_Transport):
        def request(self, url, *, user_agent, identity_sha256):
            if url == root:
                concurrent.wait(timeout=10)
            return super().request(url, user_agent=user_agent, identity_sha256=identity_sha256)

    transport = ConcurrentTransport({root + "robots.txt": (404, b"", {}), root: TimeoutError("fixed target timeout")})
    scope, profile = _write_authority(tmp_path, _scope_plan())
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: _governed_gateway(transport))
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    endpoint = "/api/v1/monitor-scopes/1/bootstrap"
    body = {"scope_path": str(scope), "acquisition_profile_path": str(profile)}

    def call(_):
        response = TestClient(create_app()).post(endpoint, json={
            **body, "http_budget": {"budget_id": "daily", "limit": 30},
        })
        assert response.status_code == 502
        return response.json()["http_budget"]

    with ThreadPoolExecutor(max_workers=2) as workers:
        receipts = list(workers.map(call, range(2)))
    assert len({row["operation_id"] for row in receipts}) == 2
    for receipt in receipts:
        assert receipt["stop_reason"] == "gateway.transport.timeout"
        assert receipt["used_this_operation"] == 2 and receipt["remaining"] == 26
        assert receipt["events"][-1]["url"] == root
        assert read_http_budget(default_http_budget_path(), "daily", operation_id=receipt["operation_id"]) == [receipt]
    assert sorted(transport.requests) == sorted([root + "robots.txt", root] * 2)

    transport.responses[root + "robots.txt"] = (403, b"", {})
    client = TestClient(create_app())
    unbudgeted = client.post(endpoint, json=body)
    budgeted = client.post(endpoint, json={**body, "http_budget": {"budget_id": "robots", "limit": 30}})
    assert unbudgeted.status_code == budgeted.status_code == 403
    from web_listening.contracts.access_decision import AccessRejectionErrorEnvelope

    before = AccessRejectionErrorEnvelope.model_validate_json(unbudgeted.text)
    after = AccessRejectionErrorEnvelope.model_validate_json(budgeted.text)
    assert before.model_dump(exclude={"evidence"}) == after.model_dump(exclude={"evidence"})
    assert after.reason_code == "robots.forbidden"
    receipt, = read_http_budget(default_http_budget_path(), "robots")
    assert receipt["stop_reason"] == "robots.forbidden" and receipt["used_this_operation"] == 1


def test_shared_reservation_precedes_legacy_origin_slot_when_workers_compete(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from tests.test_access_gateway import OTHER_ORIGIN

    first_url = "https://example.com/one"
    second_url = "https://other.example/two"
    first_transport = ScriptedTransport({
        "https://example.com/robots.txt": [response(404)], first_url: [response(200, b"one")],
    })
    second_transport = ScriptedTransport({
        "https://other.example/robots.txt": [response(404)], second_url: [response(200, b"two")],
    })
    first = gateway(first_transport, budget_limit=1)
    second = gateway(second_transport, origins=(OTHER_ORIGIN,), budget_limit=1)
    ledger = tmp_path / "allowance.db"
    reached, released = Event(), Event()

    def wait_before_target(url, decision):
        reached.set()
        assert released.wait(10)

    def paused():
        with HttpBudget(ledger, "daily", 3).operation("first"):
            return first.request_with_context(
                first_url, consume=lambda raw, _: read_body(raw), before_target_request=wait_before_target,
            )

    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(paused)
        try:
            assert reached.wait(10)
            with pytest.raises(HttpBudgetExhausted):
                with HttpBudget(ledger, "daily", 3).operation("second") as blocked:
                    second.request(second_url, consume=read_body)
        finally:
            released.set()
        assert pending.result(timeout=10).value == b"one"

    assert second._origin_states[OTHER_ORIGIN].budget_used == 0
    assert blocked.receipt()["events"][-1]["url"] == second_url
    assert second_transport.requests == ["https://other.example/robots.txt"]
    with HttpBudget(ledger, "later", 1).operation("second"):
        assert second.request(second_url, consume=read_body).value == b"two"


def test_direct_robots_denial_is_the_stop_unless_a_later_read_succeeds(tmp_path):
    root = "https://example.com"
    target = root + "/page"
    transport = ScriptedTransport({
        root + "/robots.txt": [response(403), response(403), response(404)],
        target: [response(200, b"page")],
    })
    access = gateway(transport)
    ledger = tmp_path / "ledger.db"
    with HttpBudget(ledger, "one", 1).operation("direct") as rejected:
        assert access.request(target, consume=read_body).decision.reason_code == "robots.forbidden"
    assert rejected.receipt()["stop_reason"] == "robots.forbidden"
    access.invalidate()
    with HttpBudget(ledger, "two", 3).operation("direct") as recovered:
        assert access.request(target, consume=read_body).decision.reason_code == "robots.forbidden"
        access.invalidate()
        assert access.request(target, consume=read_body).value == b"page"
    assert recovered.receipt()["stop_reason"] == "completed"


def test_simultaneous_rest_seed_rejections_get_their_own_operation_ids(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import default_http_budget_path, read_http_budget

    root = "https://example.com/"
    target_barrier = Barrier(2)

    class MissingSeed(_Transport):
        def request(self, url, *, user_agent, identity_sha256):
            if url == root:
                target_barrier.wait(timeout=10)
            return super().request(url, user_agent=user_agent, identity_sha256=identity_sha256)

    transport = MissingSeed({root + "robots.txt": (404, b"", {}), root: (404, b"", {})})
    scope, profile = _write_authority(tmp_path, _scope_plan())
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: _governed_gateway(transport))
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    body = {"scope_path": str(scope), "acquisition_profile_path": str(profile)}

    def call(command):
        client = TestClient(create_app())
        return client.post(f"/api/v1/monitor-scopes/1/{command}", json={
            **body, "http_budget": {"budget_id": "daily", "limit": 30},
        })

    # Exercise both staged REST entry points under the same allocation.
    with ThreadPoolExecutor(max_workers=2) as workers:
        responses = list(workers.map(call, ("bootstrap", "run")))
    ids = set()
    for result, operation in zip(responses, ("bootstrap", "run"), strict=True):
        assert result.status_code == 500
        assert result.json() == {"detail": "initial governed acquisition was rejected"}
        operation_id = result.headers["X-HTTP-Budget-Operation-ID"]
        ids.add(operation_id)
        receipt, = read_http_budget(default_http_budget_path(), "daily", operation_id=operation_id)
        assert receipt["operation"] == operation
        assert receipt["stop_reason"] == "http.404" and receipt["attempted_this_operation"] == 2
    assert len(ids) == 2
    assert sorted(transport.requests) == sorted([root + "robots.txt", root] * 2)


@pytest.mark.parametrize("new_robots", [403, 404])
@pytest.mark.parametrize("advance", [600, 3700])
def test_resumed_redirect_rechecks_current_policy_across_origins(tmp_path, new_robots, advance):
    from tests.test_access_gateway import ManualClock, OTHER_ORIGIN

    origin = "https://example.com"
    other = "https://other.example"
    first, second, final = origin + "/start", other + "/middle", origin + "/final"
    initial_transport = ScriptedTransport({
        origin + "/robots.txt": [response(404)],
        first: [response(302, Location=second)],
        other + "/robots.txt": [response(404)],
        second: [response(302, Location=final)],
    })
    clock = ManualClock()
    origins = (ORIGIN, OTHER_ORIGIN)
    before = gateway(initial_transport, clock=clock, origins=origins, budget_limit=2)
    ledger = tmp_path / "allowance.db"
    with pytest.raises(HttpBudgetExhausted) as pause:
        with HttpBudget(ledger, "first", 4).operation("run"):
            before.request(first, consume=read_body)
    assert initial_transport.requests == [origin + "/robots.txt", first, other + "/robots.txt", second]
    history = pause.value.redirect_hops

    clock.advance(advance)
    current_transport = ScriptedTransport({
        origin + "/robots.txt": [response(new_robots)],
        final: [response(200, b"final")],
    })
    resumed = gateway(current_transport, clock=clock, origins=origins, budget_limit=2)
    with HttpBudget(ledger, "next", 2).operation("run") as usage:
        result = resumed.request_with_context(
            first, consume=lambda raw, _: read_body(raw), _redirect_hops=history,
        )
    assert len(result.decision.redirect_hops) == 2
    if new_robots == 403:
        assert result.decision.reason_code == "robots.forbidden"
        assert usage.receipt()["stop_reason"] == "robots.forbidden"
        assert current_transport.requests == [origin + "/robots.txt"]
        assert resumed._origin_states[ORIGIN].budget_used == 1
    else:
        assert result.value == b"final"
        assert current_transport.requests == [origin + "/robots.txt", final]
        slot = 2 if advance < 3600 else 1
        assert resumed._origin_states[ORIGIN].budget_used == slot
        assert result.decision.origin_reservation.budget_slot_ordinal == slot

    from web_listening.blocks.access_gateway import AccessGatewayPolicyError

    changed_transport = ScriptedTransport({})
    changed = gateway(changed_transport, clock=clock, budget_limit=2)
    with pytest.raises(AccessGatewayPolicyError, match="authority no longer matches"):
        with HttpBudget(ledger, "changed", 2).operation("run"):
            changed.request_with_context(first, consume=lambda raw, _: read_body(raw), _redirect_hops=history)
    assert changed_transport.requests == []


@pytest.mark.parametrize("operation", ["bootstrap", "run"])
def test_budgeted_robots_failure_correlates_across_official_scope_interfaces(tmp_path, monkeypatch, operation):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec
    from web_listening.cli import app
    from web_listening.contracts.access_decision import AccessRejectionErrorEnvelope
    from web_listening.mcp.tools import web_listening_bootstrap_scope, web_listening_run_scope

    robots = "https://example.com/robots.txt"
    transport = _Transport({robots: (403, b"", {})})
    scope, profile = _write_authority(tmp_path, _scope_plan())
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: _governed_gateway(transport))
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    endpoint = f"/api/v1/monitor-scopes/1/{operation}"
    request_paths = {"scope_path": str(scope), "acquisition_profile_path": str(profile)}
    command = [f"{operation}-scope", "--scope-path", str(scope), "--acquisition-profile-path", str(profile), "--json"]
    tool = web_listening_bootstrap_scope if operation == "bootstrap" else web_listening_run_scope
    allowance = HttpBudgetSpec(budget_id="daily", limit=30)

    api_unbudgeted = TestClient(create_app()).post(endpoint, json=request_paths)
    cli_unbudgeted = CliRunner().invoke(app, command)
    mcp_unbudgeted = tool(**request_paths)
    assert api_unbudgeted.status_code == 403 and cli_unbudgeted.exit_code == 1
    assert "X-HTTP-Budget-Operation-ID" not in api_unbudgeted.headers
    for result in (api_unbudgeted.json(), json.loads(cli_unbudgeted.stdout), mcp_unbudgeted):
        assert AccessRejectionErrorEnvelope.model_validate_json(json.dumps(result)).reason_code == "robots.forbidden"

    class ConcurrentRobots(_Transport):
        def request(self, url, *, user_agent, identity_sha256):
            overlap.wait(timeout=15)
            return super().request(url, user_agent=user_agent, identity_sha256=identity_sha256)

    overlap = Barrier(3)
    budgeted = ConcurrentRobots({robots: (403, b"", {})})
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: _governed_gateway(budgeted))

    def call_api():
        result = TestClient(create_app()).post(endpoint, json={**request_paths, "http_budget": allowance.model_dump()})
        assert result.status_code == 403
        return result.json(), result.headers.get("X-HTTP-Budget-Operation-ID")

    def budgeted_delivery(payload):
        assert payload["schema_version"] == "budgeted-access-rejection.v1"
        from jsonschema import Draft202012Validator

        from web_listening.contracts.access_decision import BudgetedAccessRejectionEnvelope

        Draft202012Validator(BudgetedAccessRejectionEnvelope.model_json_schema()).validate(payload)
        validated = BudgetedAccessRejectionEnvelope.model_validate_json(json.dumps(payload))
        assert validated.model_dump(mode="json") == payload
        return payload["rejection"], validated.http_budget_operation_id

    def call_cli():
        result = CliRunner().invoke(app, [*command, "--http-budget-id", "daily", "--http-budget-limit", "30"])
        assert result.exit_code == 1
        return budgeted_delivery(json.loads(result.stdout))

    def call_mcp():
        return budgeted_delivery(tool(**request_paths, http_budget=allowance))

    with ThreadPoolExecutor(max_workers=3) as workers:
        pending = [workers.submit(interface) for interface in (call_api, call_cli, call_mcp)]
        responses = [call.result(timeout=20) for call in pending]
    identifiers = {operation_id for _, operation_id in responses}
    assert None not in identifiers and len(identifiers) == 3
    for result, operation_id in responses:
        assert AccessRejectionErrorEnvelope.model_validate_json(json.dumps(result)).reason_code == "robots.forbidden"
        status = TestClient(create_app()).get("/api/v1/http-budget-status", params={
            "budget_id": "daily", "operation_id": operation_id,
        })
        receipt, = status.json()
        assert receipt["operation"] == operation
        assert receipt["operation_id"] == operation_id
        assert receipt["used_this_operation"] == 1 and receipt["remaining"] == 27
        assert receipt["events"][-1]["url"] == robots and receipt["stop_reason"] == "robots.forbidden"
    assert budgeted.requests == [robots] * 3

    evidence, operation_id = responses[1]
    artifact = {
        "schema_version": "budgeted-access-rejection.v1",
        "http_budget_operation_id": operation_id,
        "rejection": evidence,
    }
    path = tmp_path / "budgeted-rejection.json"
    path.write_text(json.dumps(artifact), encoding="utf-8")
    verified = CliRunner().invoke(app, ["validate-access-contract", "--path", str(path), "--json"])
    assert verified.exit_code == 0 and json.loads(verified.stdout) == artifact


@pytest.mark.parametrize(("operation", "stored_scope"), [
    ("run", "matching"), ("run", "different_range"), ("run", "uninitialized"),
    ("bootstrap", "matching"), ("bootstrap", "different_range"),
    ("bootstrap", "different_site"), ("bootstrap", "uninitialized"),
    ("bootstrap", "different_rest_scope"),
])
def test_unbound_seed_stop_only_identifies_the_exact_existing_scope(tmp_path, monkeypatch, operation, stored_scope):
    import sqlite3
    from contextlib import closing
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _historical_cli, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint

    root = "https://example.com/"
    robots = root + "robots.txt"
    db = tmp_path / "state.db"
    transport = _Transport({
        robots: (404, b"", {}),
        root: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    compile_order = []
    storage_type = staged_workflow.Storage

    def compile_offline(*args, **kwargs):
        compile_order.append("compile")
        return _governed_gateway(transport)

    def tracked_storage(path, *, read_only=False):
        compile_order.append("read-only" if read_only else "write")
        return storage_type(path, read_only=read_only)

    def unbound(plan):
        return replace(plan, scope_id=None, scope_fingerprint=compute_scope_fingerprint(
            seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
            allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
        ))

    def stored_dump():
        if not db.is_file():
            return None
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
            return list(connection.iterdump())

    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_offline)
    monkeypatch.setattr(staged_workflow, "Storage", tracked_storage)

    plan = unbound(_scope_plan())
    scope_path, profile = _write_authority(tmp_path, plan)
    profile_option = ("--acquisition-profile-path", str(profile))
    expected_scope_id = None
    if stored_scope != "uninitialized":
        boot = _historical_cli(scope_path, "bootstrap-scope", *profile_option, "--report-path", str(tmp_path / "bootstrap.md"))
        if stored_scope == "matching":
            expected_scope_id = boot["job"]["scope_id"]
        else:
            if stored_scope == "different_site":
                plan = replace(plan, display_name="Another tree site")
            else:
                plan = unbound(replace(plan, allowed_file_prefixes=["/other/"]))
            _write_authority(tmp_path, plan)

    original_database = stored_dump()
    compile_order.clear()
    transport.requests.clear()
    if stored_scope == "different_rest_scope":
        response = TestClient(create_app()).post(f'/api/v1/monitor-scopes/{boot["job"]["scope_id"]}/bootstrap', json={
            "scope_path": str(scope_path), "acquisition_profile_path": str(profile), "refresh_existing": True,
            "http_budget": {"budget_id": "daily", "limit": 1},
        })
        assert response.status_code == 429
        failed = response.json()
    else:
        failed = _historical_cli(
            scope_path, f"{operation}-scope", *profile_option,
            *(["--refresh-existing"] if operation == "bootstrap" else []),
            "--http-budget-id", "daily", "--http-budget-limit", "1", code=1,
        )

    assert transport.requests == [robots]
    assert compile_order == (["compile", "read-only"] if original_database else ["compile"])
    assert stored_dump() == original_database
    receipt = failed["http_budget"]
    assert (receipt["scope_key"], receipt["scope_id"], receipt["run_id"]) == (
        plan.scope_fingerprint, expected_scope_id, None,
    )
    assert (receipt["attempted_this_operation"], receipt["stop_reason"]) == (1, "http_budget.exhausted")


def test_bootstrap_failed_child_preserves_crawl_status_and_records_partial_allowance(tmp_path, monkeypatch):
    from dataclasses import replace

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _historical_cli, _scope_plan, _write_authority
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import default_http_budget_path, read_http_budget

    root = "https://example.com/"
    child = root + "child"
    robots = root + "robots.txt"
    transport = _Transport({
        robots: (404, b"", {}),
        root: (200, b'<html><h1>Directory</h1><a href="/child">Child</a></html>', {"content-type": "text/html"}),
        child: (404, b"", {}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *_, **__: _governed_gateway(transport))
    scope, profile = _write_authority(tmp_path, replace(_scope_plan(), max_depth=1))
    report = tmp_path / "bootstrap.md"

    payload = _historical_cli(
        scope, "bootstrap-scope", "--acquisition-profile-path", str(profile),
        "--report-path", str(report), "--http-budget-id", "daily", "--http-budget-limit", "30",
    )

    assert transport.requests == [robots, root, child]
    assert payload["job"]["status"] == "completed"
    assert "- Page failures: `1`" in report.read_text(encoding="utf-8")
    receipt = payload["artifacts"]["summary"]["http_budget"]
    assert (receipt["scope_id"], receipt["run_id"]) == (payload["job"]["scope_id"], payload["job"]["run_id"])
    assert receipt["attempted_this_operation"] == 3
    assert receipt["stop_reason"] == "partial"
    assert read_http_budget(default_http_budget_path(), "daily") == [receipt]

@pytest.mark.parametrize("budgeted", [False, True])
@pytest.mark.parametrize(("surface", "stage"), [
    ("cli", "writing_report"), ("api", "writing_report"), ("mcp", "writing_report"),
    ("cli", "preparing_report"), ("cli", "writing_summary"),
    ("cli", "persisting_job"), ("api", "persisting_job"), ("mcp", "persisting_job"),
    ("cli", "closing_resources"), ("cli", "closing_transaction"), ("cli", "uncommitted"),
])
def test_bootstrap_delivery_and_rollback_keep_their_ordinary_errors(tmp_path, monkeypatch, surface, stage, budgeted):
    from contextlib import closing

    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _historical_cli, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import job_orchestration, staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.blocks.storage import Storage
    from web_listening.mcp.tools import web_listening_bootstrap_scope

    plan = _scope_plan()
    robots = plan.seed_url + "robots.txt"
    db = tmp_path / "state.db"
    transport = _Transport({
        robots: (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    scope, profile = _write_authority(tmp_path, plan)
    report = tmp_path / "bootstrap.md"
    summary = tmp_path / "summary.md"
    if stage == "writing_report":
        report.mkdir()
    if stage == "writing_summary":
        summary.mkdir()

    def fail_delivery(*args, **kwargs):
        raise OSError("injected bootstrap delivery failure")

    def compile_offline(*args, **kwargs):
        gateway = _governed_gateway(transport)
        if stage == "closing_resources":
            gateway.close = fail_delivery
        return gateway

    def break_transaction(storage):
        storage.rollback_execution_transaction()
        fail_delivery()

    if stage == "preparing_report":
        monkeypatch.setattr(staged_workflow, "render_bootstrap_run_markdown", fail_delivery)
    elif stage == "persisting_job":
        monkeypatch.setattr(job_orchestration, "persist_job_result", fail_delivery)
    elif stage == "closing_transaction":
        monkeypatch.setattr(Storage, "_release_execution_created_paths", fail_delivery)
    elif stage == "uncommitted":
        monkeypatch.setattr(Storage, "commit_execution_transaction", break_transaction)
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", compile_offline)
    allowance = HttpBudgetSpec(budget_id="delivery", limit=30)

    if surface == "api":
        result = TestClient(create_app()).post("/api/v1/monitor-scopes/1/bootstrap", json={
            "scope_path": str(scope), "acquisition_profile_path": str(profile), "report_path": str(report),
            **({"http_budget": allowance.model_dump()} if budgeted else {}),
        })
        assert result.status_code == 500
        assert list(result.json()) == ["detail"]
        operation_id = result.headers.get("X-HTTP-Budget-Operation-ID")
    elif surface == "mcp":
        result = web_listening_bootstrap_scope(
            str(scope), acquisition_profile_path=str(profile), report_path=str(report),
            **({"http_budget": allowance} if budgeted else {}),
        )
        assert result["ok"] is False and result["error"]["code"] == "workflow_bootstrap_failed"
        operation_id = result["meta"].get("http_budget_operation_id")
        assert result["meta"] == ({"http_budget_operation_id": operation_id} if budgeted else {})
    else:
        result = _historical_cli(
            scope, "bootstrap-scope", "--acquisition-profile-path", str(profile), "--report-path", str(report),
            *(["--include-summary", "--summary-path", str(summary)] if stage == "writing_summary" else []),
            *(["--http-budget-id", "delivery", "--http-budget-limit", "30"] if budgeted else []), code=1,
        )
        assert result["error"]["code"] == "runtime.failed" and result["job"]["run_id"] is None
        result_summary = result["artifacts"]["summary"]
        operation_id = result_summary.get("http_budget_operation_id")
        assert result_summary == ({"http_budget_operation_id": operation_id} if budgeted else {})

    assert transport.requests == [robots, plan.seed_url]
    with closing(Storage(db)) as storage:
        run = storage.get_crawl_run(1)
    if stage == "uncommitted":
        assert run is None
    else:
        assert run.status == "completed"
    if budgeted:
        assert operation_id is not None
        receipt, = read_http_budget(default_http_budget_path(), allowance.budget_id, operation_id=operation_id)
        assert receipt["stop_reason"] == ("operation_failed" if stage == "uncommitted" else stage)
        assert receipt["run_id"] == (run.id if run is not None else None)
        assert receipt["attempted_this_operation"] == 2 and receipt["remaining"] == 28
    else:
        assert operation_id is None and not default_http_budget_path().exists()

@pytest.mark.parametrize("budgeted", [False, True])
@pytest.mark.parametrize(("surface", "operation"), [
    ("cli", "run"), ("cli", "bootstrap"),
    ("rest", "run"), ("rest", "bootstrap"),
    ("mcp", "run"), ("mcp", "bootstrap"),
])
def test_seed_rejection_error_keeps_its_operation_if_the_failed_job_cannot_be_saved(
    tmp_path, monkeypatch, surface, operation, budgeted,
):
    import sqlite3

    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _historical_cli, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import job_orchestration, staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.mcp.tools import web_listening_bootstrap_scope, web_listening_run_scope

    plan = _scope_plan()
    robots = plan.seed_url + "robots.txt"
    transport = _Transport({robots: (404, b"", {}), plan.seed_url: (404, b"", {})})
    scope, profile = _write_authority(tmp_path, plan)
    db = tmp_path / "state.db"
    db.mkdir()
    failures = []

    def fail_job_write(**kwargs):
        failures.append(kwargs)
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(job_orchestration, "persist_job_result", fail_job_write)
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *_, **__: _governed_gateway(transport))
    allowance = HttpBudgetSpec(budget_id="daily", limit=30)
    common = {"scope_path": str(scope), "acquisition_profile_path": str(profile)}
    if surface == "cli":
        payload = _historical_cli(
            scope, f"{operation}-scope", "--acquisition-profile-path", str(profile),
            *(["--http-budget-id", "daily", "--http-budget-limit", "30"] if budgeted else []), code=1,
        )
        assert payload["error"]["code"] == "runtime.failed" and payload["job"]["run_id"] is None
        operation_id = payload["artifacts"]["summary"].get("http_budget_operation_id")
        assert payload["artifacts"]["summary"] == ({"http_budget_operation_id": operation_id} if budgeted else {})
    elif surface == "rest":
        response = TestClient(create_app()).post(f"/api/v1/monitor-scopes/1/{operation}", json={
            **common, **({"http_budget": allowance.model_dump()} if budgeted else {}),
        })
        assert response.status_code == 500 and list(response.json()) == ["detail"]
        operation_id = response.headers.get("X-HTTP-Budget-Operation-ID")
    else:
        tool = web_listening_bootstrap_scope if operation == "bootstrap" else web_listening_run_scope
        payload = tool(**common, **({"http_budget": allowance} if budgeted else {}))
        assert payload["error"]["code"] == f"workflow_{operation}_failed"
        operation_id = payload["meta"].get("http_budget_operation_id")
        assert payload["meta"] == ({"http_budget_operation_id": operation_id} if budgeted else {})

    assert transport.requests == [robots, plan.seed_url]
    assert len(failures) == int(surface == "cli" and operation == "run")
    if budgeted:
        assert operation_id is not None
        receipt, = read_http_budget(default_http_budget_path(), "daily", operation_id=operation_id)
        assert receipt["run_id"] is None and receipt["stop_reason"] == "http.404"
        assert receipt["attempted_this_operation"] == 2 and receipt["remaining"] == 28
    else:
        assert operation_id is None and not default_http_budget_path().exists()


@pytest.mark.parametrize("budgeted", [False, True])
@pytest.mark.parametrize("surface", ["cli", "mcp"])
@pytest.mark.parametrize("failure", [
    "yaml", "report_default_run", "json", "job", "closing_resources", "unknown_run", "unknown_scope",
])
def test_local_export_failure_identifies_only_validated_scope_and_run(tmp_path, monkeypatch, failure, surface, budgeted):
    import json
    from dataclasses import replace

    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _historical_cli, _scope_plan, _write_authority
    from web_listening.blocks import job_orchestration, staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint
    from web_listening.blocks.storage import Storage
    from web_listening.cli import app
    from web_listening.mcp.tools import web_listening_export_manifest

    plan = replace(_scope_plan(), scope_id=None)

    def with_fingerprint(plan):
        return replace(plan, scope_fingerprint=compute_scope_fingerprint(
            seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
            allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
        ))

    plan = with_fingerprint(plan)
    scope, profile = _write_authority(tmp_path, plan)
    robots = plan.seed_url + "robots.txt"
    transport = _Transport({
        robots: (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *_, **__: _governed_gateway(transport))
    initialized = _historical_cli(
        scope, "bootstrap-scope", "--acquisition-profile-path", str(profile),
        "--report-path", str(tmp_path / "bootstrap.md"),
    )["job"]
    transport.requests.clear()
    paths = {
        "yaml_path": str(tmp_path / "manifest.yaml"), "report_path": str(tmp_path / "manifest.md"),
        "manifest_json_path": str(tmp_path / "manifest.json"),
    }
    stage = {
        "yaml": "writing_yaml", "report_default_run": "writing_report", "json": "writing_json",
        "job": "persisting_job", "closing_resources": "closing_resources",
        "unknown_scope": "operation_failed", "unknown_run": "operation_failed",
    }[failure]
    requested_run = initialized["run_id"]

    def fail_job_write(**kwargs):
        assert kwargs["job_type"] == "scope.manifest"
        raise OSError("could not save manifest job")

    if failure == "job":
        monkeypatch.setattr(job_orchestration, "persist_job_result", fail_job_write)
    elif failure == "closing_resources":
        close_storage = Storage.close

        def close_and_fail(storage):
            close_storage(storage)
            raise OSError("could not finish closing the manifest data store")

        monkeypatch.setattr(Storage, "close", close_and_fail)
    elif failure == "unknown_scope":
        plan = replace(plan, allowed_file_prefixes=["/elsewhere/"])
        _write_authority(tmp_path, plan if budgeted else with_fingerprint(plan))
    elif failure == "unknown_run":
        requested_run += 100
    else:
        from pathlib import Path

        output = {"yaml": "yaml_path", "report_default_run": "report_path", "json": "manifest_json_path"}[failure]
        Path(paths[output]).mkdir()
        if failure == "report_default_run":
            requested_run = None
    allowance = HttpBudgetSpec(budget_id="daily", limit=30)
    if surface == "cli":
        arguments = ["export-manifest", "--scope-path", str(scope), "--json"]
        if requested_run is not None:
            arguments.extend(["--run-id", str(requested_run)])
        for key, path in paths.items():
            arguments.extend([f"--{key.replace('_', '-')}", path])
        if budgeted:
            arguments.extend(["--http-budget-id", "daily", "--http-budget-limit", "30"])
        result = CliRunner().invoke(app, arguments)
        assert result.exit_code == 1
        if budgeted:
            payload = json.loads(result.stdout)
            assert payload["job"]["job_type"] == "scope.manifest"
            assert payload["error"]["code"] == "runtime.failed"
            operation_id = payload["artifacts"]["summary"]["http_budget_operation_id"]
        else:
            assert result.stdout == ""
            operation_id = None
    else:
        payload = web_listening_export_manifest(
            str(scope), run_id=requested_run, **paths,
            **({"http_budget": allowance} if budgeted else {}),
        )
        assert payload["error"]["code"] == "workflow_manifest_failed"
        operation_id = payload["meta"].get("http_budget_operation_id")
        assert payload["meta"] == ({"http_budget_operation_id": operation_id} if budgeted else {})

    assert transport.requests == []
    if budgeted:
        assert operation_id is not None
        receipt, = read_http_budget(default_http_budget_path(), "daily", operation_id=operation_id)
        assert receipt["stop_reason"] == stage and receipt["operation"] == "local_export"
        assert receipt["used_this_operation"] == 0 and receipt["remaining"] == 30 and receipt["events"] == []
        assert receipt["scope_key"] == with_fingerprint(plan).scope_fingerprint
        if failure.startswith("unknown_"):
            assert (receipt["scope_id"], receipt["run_id"]) == (None, None)
        else:
            assert (receipt["scope_key"], receipt["scope_id"], receipt["run_id"]) == (
                plan.scope_fingerprint, initialized["scope_id"], initialized["run_id"],
            )
    else:
        assert operation_id is None and not default_http_budget_path().exists()

@pytest.mark.parametrize("surface", ["cli", "rest", "mcp"])
@pytest.mark.parametrize(("scenario", "stop", "kind"), [
    ("not_found", "not_found", "page"),
    ("pdf", "no_usable_content", "download"),
    ("error_pdf", "no_usable_content", "page"),
    ("html", "completed", "page"),
    ("unknown_mime", "no_usable_content", "page"),
    ("timeout", "gateway.transport.timeout", "page"),
    ("invalid_link", "operation_failed", "page"),
])
def test_article_budget_reports_actual_stop_and_observed_request_kind(tmp_path, monkeypatch, surface, scenario, stop, kind):
    import json
    from contextlib import nullcontext
    import sys

    import yaml
    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from tests.test_acquisition_fallback import make_profile
    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import article_content, staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint
    from web_listening.cli import app
    from web_listening.mcp.tools import web_listening_fetch_article_content

    plan = _scope_plan()
    scope, profile = _write_authority(tmp_path, plan)
    profile.write_text(yaml.safe_dump(make_profile().model_dump(mode="json")), encoding="utf-8")
    seed = plan.seed_url
    robots = seed + "robots.txt"
    pdf = b"%PDF-1.7\nfixed bytes\n%%EOF"
    html = b"<html><body><h1>Announcement</h1>" + b"content " * 130 + b'<a href="/next">Next</a></body></html>'
    invalid_link = (
        b"<html><body><nav><a href='https://[broken/file.pdf'>Old navigation</a></nav>"
        b"<main><p>Current content.</p></main></body></html>"
    )
    status, body, mime = {
        "not_found": (404, b"<html>missing</html>", "text/html"),
        "pdf": (200, pdf, "application/pdf"),
        "error_pdf": (500, pdf, "application/pdf"),
        "html": (200, html, "text/html"),
        "unknown_mime": (200, b"", "application/octet-stream"),
        "timeout": (None, b"", ""),
        "invalid_link": (200, invalid_link, "text/html"),
    }[scenario]
    response = TimeoutError("fixed timeout") if status is None else (status, body, {"content-type": mime})
    transport = _Transport({robots: (404, b"", {}), seed: response})
    monkeypatch.setattr(staged_workflow.settings, "db_path", tmp_path / "state.db")
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *_, **__: _governed_gateway(transport))
    if sys.platform == "win32":
        monkeypatch.setattr(article_content, "_output_descriptor", lambda _: nullcontext())
        monkeypatch.setattr(article_content, "write_file", lambda _directory, name, _body: name)
        monkeypatch.setattr(article_content, "_read_evidence", lambda *_: b"")
    allowance = HttpBudgetSpec(budget_id="article-day", limit=30)

    def call(budgeted):
        request = {"url": seed, "scope_path": str(scope), "profile_path": str(profile)}
        if surface == "cli":
            args = ["fetch-article-content", "--url", seed, "--scope-path", str(scope), "--profile-path", str(profile)]
            if budgeted:
                args.extend(["--http-budget-id", "article-day", "--http-budget-limit", "30"])
            run = CliRunner().invoke(app, args)
            assert run.exit_code == (2 if scenario in {"timeout", "invalid_link"} else 0), (run.stdout, run.exception)
            return json.loads(run.stdout)
        if surface == "rest":
            if budgeted:
                request["http_budget"] = allowance.model_dump()
            result = TestClient(create_app()).post("/api/v1/acquisition/article-content/fetch", json=request)
            assert result.status_code == 200
            return result.json()
        return web_listening_fetch_article_content(**request, **({"http_budget": allowance} if budgeted else {}))

    control, metered = call(False), call(True)
    if scenario == "timeout":
        assert control["error_code"] == metered["error_code"] == stop
        assert "http_budget" not in control
        receipt = metered["http_budget"]
    elif scenario == "invalid_link":
        assert control["error"]["code"] == metered["error"]["code"] == "invalid_acquisition_request"
        assert control["error"]["exception_type"] == "ValueError"
        assert "http_budget_operation_id" not in control["meta"]
        operation_id = metered["meta"]["http_budget_operation_id"]
        receipt, = read_http_budget(default_http_budget_path(), "article-day", operation_id=operation_id)
    else:
        assert "http_budget" not in control["meta"]
        receipt = metered["meta"]["http_budget"]
        for key in ("ok", "has_data", "data_status", "stop_reason"):
            assert control[key] == metered[key]
        assert metered["stop_reason"] == ("usable_data_found" if scenario == "html" else stop)
    assert transport.requests == [robots, seed] * 2
    assert receipt["scope_key"] == compute_scope_fingerprint(
        seed_url=seed, allowed_page_prefixes=plan.allowed_page_prefixes,
        allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
    )
    assert (receipt["scope_id"], receipt["run_id"]) == (None, None)
    assert receipt["stop_reason"] == stop
    assert receipt["attempted_this_operation"] == 2 and receipt["remaining"] == 28
    assert [(event["kind"], event["status"]) for event in receipt["events"]] == [
        ("robots", "attempted"), (kind, "attempted"),
    ]
    assert read_http_budget(default_http_budget_path(), "article-day", operation_id=receipt["operation_id"]) == [receipt]


@pytest.mark.parametrize("budgeted", [False, True])
def test_failed_bootstrap_crawl_insert_reports_its_seed_operation(tmp_path, monkeypatch, budgeted):
    from contextlib import closing

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _historical_cli, _scope_plan, _write_authority
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import default_http_budget_path, read_http_budget
    from web_listening.blocks.storage import Storage

    plan = _scope_plan()
    scope, profile = _write_authority(tmp_path, plan)
    robots = plan.seed_url + "robots.txt"
    transport = _Transport({
        robots: (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    db = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *_, **__: _governed_gateway(transport))
    with closing(Storage(db)) as storage:
        storage.conn.executescript("""
            CREATE TRIGGER reject_crawl_run BEFORE INSERT ON crawl_runs
            BEGIN SELECT RAISE(ABORT, 'simulated crawl record write failure'); END;
        """)

    payload = _historical_cli(
        scope, "bootstrap-scope", "--acquisition-profile-path", str(profile),
        "--report-path", str(tmp_path / "bootstrap.md"),
        *(["--http-budget-id", "daily", "--http-budget-limit", "30"] if budgeted else []), code=1,
    )
    assert payload["error"]["code"] == "runtime.failed" and payload["job"]["run_id"] is None
    assert transport.requests == [robots, plan.seed_url]
    with closing(Storage(db)) as storage:
        assert storage.get_crawl_run(1) is None
    summary = payload["artifacts"]["summary"]
    if budgeted:
        receipt, = read_http_budget(default_http_budget_path(), "daily", operation_id=summary["http_budget_operation_id"])
        assert (receipt["run_id"], receipt["stop_reason"]) == (None, "operation_failed")
        assert receipt["attempted_this_operation"] == 2 and receipt["remaining"] == 28
    else:
        assert summary == {} and not default_http_budget_path().exists()

@pytest.mark.parametrize("operation", ["bootstrap", "run"])
@pytest.mark.parametrize("budgeted", [False, True])
def test_rest_scope_tracking_database_failure_preserves_the_prepared_operation(tmp_path, monkeypatch, operation, budgeted):
    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import default_http_budget_path, read_http_budget

    plan = _scope_plan()
    scope, profile = _write_authority(tmp_path, plan)
    tracking = tmp_path / "state.db"
    tracking.mkdir()
    robots = plan.seed_url + "robots.txt"
    transport = _Transport({
        robots: (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: _governed_gateway(transport))
    request = {"scope_path": str(scope), "acquisition_profile_path": str(profile)}
    if budgeted:
        request["http_budget"] = {"budget_id": "daily", "limit": 30}
    response = TestClient(create_app()).post(f"/api/v1/monitor-scopes/1/{operation}", json=request)
    assert response.status_code == 500
    assert response.json() == {"detail": "unable to open database file"}
    assert transport.requests == [robots, plan.seed_url]
    operation_id = response.headers.get("X-HTTP-Budget-Operation-ID")
    if budgeted:
        assert operation_id is not None
        receipt, = read_http_budget(default_http_budget_path(), "daily", operation_id=operation_id)
        assert receipt["operation"] == operation
        assert (receipt["scope_id"], receipt["run_id"], receipt["stop_reason"]) == (None, None, "operation_failed")
        assert receipt["attempted_this_operation"] == 2 and receipt["remaining"] == 28
    else:
        assert operation_id is None and not default_http_budget_path().exists()


@pytest.mark.parametrize("outcome", ["generated", "unbudgeted", "writing_yaml", "persisting_job", "reading_artifact"])
def test_rest_latest_manifest_registers_only_actual_local_exports(tmp_path, monkeypatch, outcome):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from dataclasses import replace
    from pathlib import Path

    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    from jsonschema import Draft202012Validator

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api import routes
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetReceipt, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint, render_yaml_text
    from web_listening.blocks.storage import Storage

    plan = _scope_plan()
    plan = replace(plan, scope_fingerprint=compute_scope_fingerprint(
        seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
        allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
    ))
    _, profile = _write_authority(tmp_path, plan)
    plans = tmp_path / "plans"
    plans.mkdir()
    scope = plans / "monitor_scope_demo.yaml"
    scope.write_text(render_yaml_text(plan), encoding="utf-8")
    tracking = tmp_path / "state.db"
    robots = plan.seed_url + "robots.txt"
    transport = _Transport({
        robots: (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **k: _governed_gateway(transport))
    client = TestClient(create_app())
    budget = {"budget_id": "source/daily", "limit": 30}
    bootstrap = client.post("/api/v1/monitor-scopes/1/bootstrap", json={
        "scope_path": str(scope), "acquisition_profile_path": str(profile),
        "report_path": str(tmp_path / "bootstrap.md"), "http_budget": budget,
    })
    assert bootstrap.status_code == 201
    first_run = bootstrap.json()["run_id"]
    query = {"http_budget_id": budget["budget_id"], "http_budget_limit": budget["limit"]}
    endpoint = "/api/v1/monitor-scopes/1/manifest/latest"

    def failing_job(storage, job):
        assert job.job_type == "scope.manifest"
        raise OSError("cannot store the manifest job")

    def missing_artifact(path):
        raise HTTPException(status_code=404, detail="artifact disappeared")

    with monkeypatch.context() as failing:
        if outcome == "writing_yaml":
            directory = tmp_path / "blocked-yaml"
            directory.mkdir()
            failing.setattr(staged_workflow, "build_default_manifest_yaml_path", lambda _: directory)
        elif outcome == "persisting_job":
            failing.setattr(Storage, "add_job", failing_job)
        elif outcome == "reading_artifact":
            failing.setattr(routes, "_read_text_if_present", missing_artifact)

        if outcome == "generated":
            invalid = client.get(endpoint, params={"http_budget_id": budget["budget_id"]})
            assert invalid.status_code == 422
            conflict = client.get(endpoint, params={**query, "http_budget_limit": 31})
            assert conflict.status_code == 409
            with closing(Storage(tracking)) as storage:
                assert storage.get_latest_job(scope_id=1, job_type="scope.manifest") is None
        response = client.get(endpoint, params=query if outcome != "unbudgeted" else None)

    assert transport.requests == [robots, plan.seed_url]
    operation_id = response.headers.get("X-HTTP-Budget-Operation-ID")
    receipts = read_http_budget(default_http_budget_path(), budget["budget_id"])
    if outcome == "unbudgeted":
        assert response.status_code == 200 and operation_id is None
        assert Path(response.json()["artifact_path"]).name == staged_workflow.build_default_manifest_yaml_path(f"{plan.site_key}_run_{first_run}").name
        assert "http_budget" not in response.json()["job"]["artifact_summary"]
        assert [item["operation"] for item in receipts] == ["bootstrap"]
        cached = client.get(endpoint, params=query)
        assert cached.json() == response.json() and "X-HTTP-Budget-Operation-ID" not in cached.headers
        return

    assert operation_id is not None
    assert [item["operation"] for item in receipts] == ["bootstrap", "local_export"]
    receipt = receipts[-1]
    Draft202012Validator(HttpBudgetReceipt.model_json_schema()).validate(receipt)
    assert receipt["operation_id"] == operation_id and receipt["scope_key"] == plan.scope_fingerprint
    assert (receipt["scope_id"], receipt["run_id"]) == (1, first_run)
    assert receipt["used_before"] == 2 and receipt["attempted_this_operation"] == 0
    assert receipt["remaining"] == 28 and receipt["events"] == []

    if outcome == "generated":
        operation = client.get("/openapi.json").json()["paths"]["/api/v1/monitor-scopes/{scope_id}/manifest/latest"]["get"]
        query_schema = {parameter["name"]: parameter for parameter in operation["parameters"] if parameter["in"] == "query"}
        assert set(query_schema) == {"http_budget_id", "http_budget_limit"}
        assert all(not parameter["required"] for parameter in query_schema.values())
        assert response.status_code == 200
        assert response.json()["job"]["artifact_summary"]["http_budget"] == receipt
        assert response.json()["content"] and receipt["stop_reason"] == "completed"
        def cached_read(params):
            return TestClient(create_app()).get(endpoint, params=params)

        with ThreadPoolExecutor(max_workers=3) as workers:
            repeats = list(workers.map(cached_read, (None, query, {**query, "http_budget_id": "unregistered"})))
        for repeat in repeats:
            assert repeat.status_code == 200 and repeat.json() == response.json()
            assert "X-HTTP-Budget-Operation-ID" not in repeat.headers
        assert client.get(endpoint, params={**query, "http_budget_limit": 31}).status_code == 409
        assert client.get(endpoint, params={"http_budget_limit": 30}).status_code == 422
        assert client.get(endpoint, params={**query, "http_budget_limit": -1}).status_code == 422
        assert client.get(endpoint, params={**query, "http_budget_limit": 2**63}).status_code == 422
        assert client.get(endpoint, params={**query, "http_budget_id": ""}).status_code == 422
        assert read_http_budget(default_http_budget_path(), budget["budget_id"]) == receipts
        assert read_http_budget(default_http_budget_path(), "unregistered") == []
    else:
        assert response.status_code == (404 if outcome == "reading_artifact" else 500)
        assert isinstance(response.json()["detail"], str)
        assert receipt["stop_reason"] == outcome
    assert transport.requests == [robots, plan.seed_url]

@pytest.mark.parametrize(("initial_status", "budgeted", "job_update_fails"), [
    (404, True, False), (413, True, False), (413, True, True), (404, False, False),
])
def test_rest_manifest_recovery_keeps_the_generating_operation_stop_and_balance(
    tmp_path, monkeypatch, initial_status, budgeted, job_update_fails,
):
    import json
    import sqlite3
    from contextlib import closing
    from dataclasses import replace
    from pathlib import Path

    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint, render_yaml_text
    from web_listening.blocks.storage import Storage
    from web_listening.cli import app
    from web_listening.mcp.tools import web_listening_get_job

    plan = _scope_plan()
    plan = replace(plan, scope_fingerprint=compute_scope_fingerprint(
        seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
        allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
    ))
    _, profile = _write_authority(tmp_path, plan)
    plans = tmp_path / "plans"
    plans.mkdir()
    scope = plans / "monitor_scope_demo.yaml"
    scope.write_text(render_yaml_text(plan), encoding="utf-8")
    tracking = tmp_path / "state.db"
    robots = plan.seed_url + "robots.txt"
    transport = _Transport({
        robots: (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    client = TestClient(create_app())
    budget = {"budget_id": "daily", "limit": 30}
    inputs = {"scope_path": str(scope), "acquisition_profile_path": str(profile), "http_budget": budget}
    bootstrap = client.post("/api/v1/monitor-scopes/1/bootstrap", json={
        **inputs, "report_path": str(tmp_path / "bootstrap.md"),
    })
    assert bootstrap.status_code == 201
    first_run = bootstrap.json()["run_id"]
    query = {"http_budget_id": "daily", "http_budget_limit": 30} if budgeted else None
    endpoint = "/api/v1/monitor-scopes/1/manifest/latest"
    replacements = []
    pending_stops = []
    add_job = Storage.add_job

    def move_or_enlarge_after_insert(storage, job):
        saved = add_job(storage, job)
        if job.job_type == "scope.manifest":
            pending_stops.append(saved.artifact_summary.get("http_budget", {}).get("stop_reason"))
            path = Path(job.produced_artifacts["yaml_path"])
            body = path.read_bytes()
            replacements.append((path, body))
            if initial_status == 404:
                path.unlink()
            else:
                path.write_bytes(b"x" * (512 * 1024 + 1))
        return saved

    def fail_job_update(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as damage:
        damage.setattr(Storage, "add_job", move_or_enlarge_after_insert)
        if job_update_fails:
            damage.setattr(Storage, "update_job", fail_job_update)
        initial = client.get(endpoint, params=query)
    assert initial.status_code == initial_status
    artifact_path, original_bytes = replacements.pop()
    message = "not found" if initial_status == 404 else "is too large to inline"
    assert initial.json() == {"detail": f"Artifact `{artifact_path}` {message}"}
    operation_id = initial.headers.get("X-HTTP-Budget-Operation-ID")
    assert bool(operation_id) == budgeted
    assert transport.requests == [robots, plan.seed_url]
    artifact_path.write_bytes(original_bytes)

    if budgeted:
        follow_up = client.post("/api/v1/monitor-scopes/1/run", json={
            **inputs, "report_path": str(tmp_path / "follow-up.md"),
        })
        assert follow_up.status_code == 201
        assert transport.requests == [robots, plan.seed_url] * 2

    recovered = client.get(endpoint, params=query)
    assert recovered.status_code == 200 and "X-HTTP-Budget-Operation-ID" not in recovered.headers
    assert client.get(endpoint).json() == recovered.json()
    job = recovered.json()["job"]
    job_id = job["job_id"]
    saved = client.get(f"/api/v1/jobs/{job_id}").json()
    payload = client.get(f"/api/v1/jobs/{job_id}/payload").json()
    mcp = web_listening_get_job(job_id)
    cli = CliRunner().invoke(app, ["get-job", str(job_id), "--json"])
    assert cli.exit_code == 0, cli.exception
    assert job == saved
    assert payload["artifacts"]["summary"] == job["artifact_summary"]
    assert json.loads(cli.stdout)["artifacts"]["summary"] == job["artifact_summary"]
    assert mcp["artifacts"]["summary"] == job["artifact_summary"]
    receipts = read_http_budget(default_http_budget_path(), "daily")
    if not budgeted:
        assert "http_budget" not in job["artifact_summary"]
        assert [receipt["operation"] for receipt in receipts] == ["bootstrap"]
        return
    assert [receipt["operation"] for receipt in receipts] == ["bootstrap", "local_export", "run"]
    ledger = receipts[1]
    snapshot = job["artifact_summary"]["http_budget"]
    assert snapshot["operation_id"] == ledger["operation_id"] == operation_id
    assert snapshot["stop_reason"] == ledger["stop_reason"] == "reading_artifact"
    assert pending_stops == [None]
    assert (snapshot["scope_id"], snapshot["run_id"]) == (1, first_run)
    assert (snapshot["used_before"], snapshot["remaining"], snapshot["events"]) == (2, 28, [])
    assert (ledger["total_used"], ledger["remaining"], ledger["events"]) == (4, 26, [])
    with closing(Storage(tracking)) as storage:
        durable = storage.get_job(job_id).artifact_summary["http_budget"]
    assert durable["stop_reason"] == (None if job_update_fails else "reading_artifact")

@pytest.mark.parametrize("operation", ["bootstrap", "run"])
@pytest.mark.parametrize("case", [
    "report", "rollback", "unbudgeted", "valid_bound", "revised_bound", "stale_fingerprint",
])
def test_rest_failed_job_and_cold_admission_use_exact_persisted_identity(tmp_path, monkeypatch, operation, case):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from dataclasses import replace
    from threading import Barrier

    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint
    from web_listening.blocks.storage import Storage

    def with_fingerprint(plan):
        return replace(plan, scope_fingerprint=compute_scope_fingerprint(
            seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
            allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
        ))

    plan = with_fingerprint(_scope_plan())
    scope, profile = _write_authority(tmp_path, plan)
    tracking = tmp_path / "state.db"
    robots = plan.seed_url + "robots.txt"
    transport_data = {
        robots: (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    }
    transport = _Transport(transport_data)
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    app = create_app()
    client = TestClient(app)
    path = "/api/v1/monitor-scopes/1"
    body = {"scope_path": str(scope), "acquisition_profile_path": str(profile)}
    initialized = client.post(f"{path}/bootstrap", json={**body, "report_path": str(tmp_path / "baseline.md")})
    assert initialized.status_code == 201
    initial_run = initialized.json()["run_id"]
    storage_before = tracking.read_bytes()
    transport.requests.clear()
    if case in {"revised_bound", "stale_fingerprint"}:
        plan = replace(plan, allowed_file_prefixes=["/changed/"])
        if case == "revised_bound":
            plan = with_fingerprint(plan)
        _write_authority(tmp_path, plan)
    if case in {"valid_bound", "revised_bound", "stale_fingerprint"}:
        refused = client.post(f"{path}/{operation}", json={**body, "http_budget": {"budget_id": "daily", "limit": 1}})
        assert refused.status_code == 429
        receipt = refused.json()["http_budget"]
        assert transport.requests == [robots]
        assert receipt["scope_key"] == with_fingerprint(plan).scope_fingerprint and receipt["run_id"] is None
        assert receipt["scope_id"] == (1 if case == "valid_bound" else None)
        assert receipt["stop_reason"] == "http_budget.exhausted"
        with closing(Storage(tracking)) as storage:
            assert storage.get_crawl_scope(1).allowed_file_prefixes == ["/"]
            assert storage.get_crawl_run(initial_run + 1) is None
        assert tracking.read_bytes() == storage_before
        return

    if case == "rollback":
        def cannot_begin_transaction(*args, **kwargs):
            raise OSError("tracking transaction could not start")
        monkeypatch.setattr(Storage, "begin_execution_transaction", cannot_begin_transaction)
    if case == "report":
        overlap = Barrier(2)

        class ConcurrentTransport(_Transport):
            def request(self, url, **identity):
                if url == plan.seed_url:
                    overlap.wait(timeout=15)
                return super().request(url, **identity)

        transport = ConcurrentTransport(transport_data)

    def fail_run(index):
        report = tmp_path / f"report-{index}.md"
        report.mkdir()
        return TestClient(app).post(f"{path}/{operation}", json={
            **body, "report_path": str(report),
            **({"refresh_existing": True} if operation == "bootstrap" else {}),
            **({"http_budget": {"budget_id": "daily", "limit": 30}} if case != "unbudgeted" else {}),
        })

    if case == "report":
        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(fail_run, (1, 2)))
    else:
        responses = [fail_run(1)]
    assert all(response.status_code == 500 for response in responses)
    assert all(list(response.json()) == ["detail"] for response in responses)
    assert transport.requests.count(robots) == transport.requests.count(plan.seed_url) == len(responses)
    with closing(Storage(tracking)) as storage:
        jobs = [job for job in storage.list_jobs(scope_id=1, job_type=f"scope.{operation}") if job.status == "failed"]
        assert len(jobs) == len(responses)
        if case == "unbudgeted":
            assert jobs[0].run_id is None and "http_budget_operation_id" not in jobs[0].artifact_summary
            assert "X-HTTP-Budget-Operation-ID" not in responses[0].headers
            assert not default_http_budget_path().exists()
            return
        receipts = read_http_budget(default_http_budget_path(), "daily")
        saved_runs = set()
        for response in responses:
            operation_id = response.headers["X-HTTP-Budget-Operation-ID"]
            receipt, = [row for row in receipts if row["operation_id"] == operation_id]
            job, = [row for row in jobs if row.artifact_summary.get("http_budget_operation_id") == operation_id]
            payload = client.get(f"/api/v1/jobs/{job.job_id}/payload").json()
            assert payload["artifacts"]["summary"]["http_budget_operation_id"] == operation_id
            assert job.scope_id == receipt["scope_id"] == 1
            assert job.run_id == payload["job"]["run_id"] == receipt["run_id"]
            assert job.error == response.json()["detail"]
            if case == "rollback":
                assert job.run_id is None and receipt["stop_reason"] == "operation_failed"
                assert storage.get_crawl_run(initial_run + 1) is None
            else:
                assert job.run_id != initial_run and receipt["stop_reason"] == "writing_report"
                run = storage.get_crawl_run(job.run_id)
                assert run.status == "completed" and run.scope_id == 1
                saved_runs.add(run.id)
        assert len(saved_runs) == (2 if case == "report" else 0)

@pytest.mark.parametrize("surface", ["cli-export", "mcp-export", "cli-rejected-seed"])
@pytest.mark.parametrize("case", ["registered", "unbudgeted", "wrong_id", "unregistered"])
def test_budgeted_job_indexes_only_the_verified_scope(tmp_path, monkeypatch, surface, case):
    import json
    from contextlib import closing
    from dataclasses import replace

    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint
    from web_listening.blocks.storage import Storage
    from web_listening.cli import app
    from web_listening.mcp.tools import web_listening_export_manifest

    plan = replace(_scope_plan(), scope_id=None)
    plan = replace(plan, scope_fingerprint=compute_scope_fingerprint(
        seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
        allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
    ))
    scope, profile = _write_authority(tmp_path, plan)
    plans = tmp_path / "plans"
    plans.mkdir()
    scope = scope.rename(plans / "monitor_scope_demo.yaml")
    tracking = tmp_path / "state.db"
    robots = plan.seed_url + "robots.txt"
    transport = _Transport({
        robots: (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    runner = CliRunner()
    authority = ["--scope-path", str(scope), "--acquisition-profile-path", str(profile)]
    if case != "unregistered":
        initialized = runner.invoke(app, ["bootstrap-scope", *authority, "--json"])
        assert initialized.exit_code == 0, initialized.exception
        assert json.loads(initialized.stdout)["job"]["run_id"] == 1
        transport.requests.clear()
    if case == "wrong_id":
        original = scope.read_text(encoding="utf-8")
        assert "scope_id: null" in original
        scope.write_text(original.replace("scope_id: null", "scope_id: 99"), encoding="utf-8")

    budget = HttpBudgetSpec(budget_id="daily", limit=30) if case != "unbudgeted" else None
    budget_args = ["--http-budget-id", "daily", "--http-budget-limit", "30"] if budget else []
    seed_failed = surface == "cli-rejected-seed"
    accepted = case in {"registered", "unbudgeted"}
    job_type = "scope.run" if seed_failed else "scope.manifest"
    if seed_failed:
        transport.responses[plan.seed_url] = (404, b"", {})
        result = runner.invoke(app, ["run-scope", *authority, *budget_args, "--json"])
        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["error"]["code"] == "acquisition.not_full_success"
    elif surface == "mcp-export":
        result = web_listening_export_manifest(str(scope), **({"http_budget": budget} if budget is not None else {}))
        assert result["ok"] is accepted
        payload = {**result, "job": result.get("data", {}).get("job")}
    else:
        result = runner.invoke(app, ["export-manifest", "--scope-path", str(scope), *budget_args, "--json"])
        assert result.exit_code == (0 if accepted else 1)
        payload = json.loads(result.stdout)

    assert transport.requests == ([robots, plan.seed_url] if seed_failed else [])
    if budget is None:
        assert not default_http_budget_path().exists()
    else:
        receipt, = read_http_budget(default_http_budget_path(), "daily")
        assert receipt["scope_id"] == (1 if case == "registered" else None)
        assert receipt["run_id"] == (1 if not seed_failed and accepted else None)
        assert receipt["attempted_this_operation"] == (2 if seed_failed else 0)

    with closing(Storage(tracking)) as storage:
        jobs = storage.list_jobs(job_type=job_type)
        if not seed_failed and not accepted:
            assert jobs == []
            return
        job, = jobs
        expected_scope_id = 1 if case == "registered" else None
        assert job.scope_id == payload["job"]["scope_id"] == expected_scope_id
        assert job.run_id == payload["job"]["run_id"] == (None if seed_failed else 1)
        assert storage.list_jobs(scope_id=1, job_type=job_type) == ([job] if expected_scope_id else [])
        if budget is not None:
            assert job.artifact_summary["http_budget"] == receipt

    if not seed_failed and case == "registered":
        response = TestClient(create_app()).get("/api/v1/monitor-scopes/1/manifest/latest", params={
            "http_budget_id": "daily", "http_budget_limit": 30,
        })
        assert response.status_code == 200
        assert response.json()["job"]["job_id"] == job.job_id
        assert response.json()["job"]["run_id"] == 1
        assert "X-HTTP-Budget-Operation-ID" not in response.headers
        assert read_http_budget(default_http_budget_path(), "daily") == [receipt]
        assert transport.requests == []

@pytest.mark.parametrize(("plan_case", "expected_scope"), [
    ("unbound", 1), ("exact", 1), ("wrong_mode", None), ("no_store", None),
])
def test_article_allowance_uses_read_only_exact_scope_identity(tmp_path, monkeypatch, plan_case, expected_scope):
    import sys
    from contextlib import closing, nullcontext
    from dataclasses import replace

    import yaml

    from tests.test_acquisition_fallback import make_profile
    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.blocks import article_content, staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint
    from web_listening.blocks.storage import Storage
    from web_listening.models import CrawlScope, Site

    tracking = tmp_path / "state.db"
    plan = _scope_plan()
    if plan_case != "no_store":
        with closing(Storage(tracking)) as storage:
            for mode in ("http", "browser"):
                site = storage.add_site(Site(name=mode, url=plan.seed_url, fetch_mode=mode))
                storage.add_crawl_scope(CrawlScope(
                    site_id=site.id, seed_url=plan.seed_url, allowed_page_prefixes=["/"],
                    allowed_file_prefixes=["/"], fetch_mode=mode,
                ))
    plan = replace(plan, scope_id={"unbound": None, "exact": 1, "wrong_mode": 2, "no_store": 99}[plan_case])
    scope, profile = _write_authority(tmp_path, plan)
    profile.write_text(yaml.safe_dump(make_profile().model_dump(mode="json")), encoding="utf-8")
    robots = plan.seed_url + "robots.txt"
    transport = _Transport({robots: (404, b"", {}), plan.seed_url: (404, b"", {"content-type": "text/html"})})
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    if sys.platform == "win32":
        monkeypatch.setattr(article_content, "_output_descriptor", lambda _: nullcontext())
    initial = tracking.read_bytes() if tracking.exists() else None
    args = {"url": plan.seed_url, "scope_path": scope, "profile_path": profile}
    regular = article_content.fetch_article_content(**args)
    allowance = HttpBudgetSpec(budget_id="daily", limit=30)
    metered = article_content.fetch_article_content(**args, http_budget=allowance)
    assert [regular.data_status, metered.data_status] == ["not_found"] * 2
    assert "http_budget" not in regular.meta
    receipt = metered.meta["http_budget"]
    expected_key = compute_scope_fingerprint(
        seed_url=plan.seed_url, allowed_page_prefixes=["/"], allowed_file_prefixes=["/"], fetch_mode="http",
    )
    assert (receipt["scope_key"], receipt["scope_id"], receipt["run_id"]) == (expected_key, expected_scope, None)
    assert receipt["stop_reason"] == "not_found" and receipt["remaining"] == 28
    assert read_http_budget(default_http_budget_path(), "daily") == [receipt]
    assert transport.requests == [robots, plan.seed_url] * 2
    assert (tracking.read_bytes() if tracking.exists() else None) == initial


@pytest.mark.parametrize("case", [
    "unbound", "bound", "wrong_binding", "missing", "changed_after_lookup", "baseline_moves", "legacy",
])
def test_budgeted_rest_manifest_checks_selected_plan_against_requested_scope(tmp_path, monkeypatch, case):
    import json
    from contextlib import closing
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _scope_plan
    from web_listening.api import routes
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint, render_yaml_text
    from web_listening.blocks.storage import Storage
    from web_listening.models import CrawlRun, CrawlScope, Site

    tracking = tmp_path / "state.db"
    initial = _scope_plan()
    saved = {}
    with closing(Storage(tracking)) as storage:
        for mode in ("http", "browser"):
            site = storage.add_site(Site(name=mode, url=initial.seed_url, fetch_mode=mode))
            scope = storage.add_crawl_scope(CrawlScope(
                site_id=site.id, seed_url=initial.seed_url, allowed_page_prefixes=["/"],
                allowed_file_prefixes=["/"], fetch_mode=mode,
            ))
            run = storage.add_crawl_run(CrawlRun(scope_id=scope.id, run_type="bootstrap", status="completed"))
            storage.update_crawl_scope(scope.model_copy(update={"baseline_run_id": run.id}))
            saved[mode] = scope.id, run.id
    plans = tmp_path / "plans"
    plans.mkdir()

    def plan_text(mode, scope_id=None):
        plan = replace(initial, fetch_mode=mode, scope_id=scope_id, scope_fingerprint=compute_scope_fingerprint(
            seed_url=initial.seed_url, allowed_page_prefixes=["/"], allowed_file_prefixes=["/"], fetch_mode=mode,
        ))
        return render_yaml_text(plan)

    http_name = "monitor_scope_z.yaml" if case == "legacy" else "monitor_scope_a.yaml"
    (plans / http_name).write_text(plan_text("http"), encoding="utf-8")
    if case != "missing":
        scope_id = 1 if case == "wrong_binding" else 2 if case == "bound" else None
        (plans / "monitor_scope_b.yaml").write_text(plan_text("browser", scope_id), encoding="utf-8")
    if case == "bound":
        (plans / "monitor_scope_0.yaml").write_text(plan_text("http", 2), encoding="utf-8")
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)

    def unexpected_target_compiler(*args, **kwargs):
        pytest.fail("a local manifest cannot use governed target transport")

    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", unexpected_target_compiler)
    if case == "changed_after_lookup":
        resolve = routes._resolve_scope_path

        def change_selected_file(*args, **kwargs):
            path = resolve(*args, **kwargs)
            path.write_text(plan_text("http"), encoding="utf-8")
            return path

        monkeypatch.setattr(routes, "_resolve_scope_path", change_selected_file)
    if case == "baseline_moves":
        build = staged_workflow.build_scope_document_manifest

        def move_baseline(*args, storage, **kwargs):
            manifest = build(*args, storage=storage, **kwargs)
            scope = storage.get_crawl_scope(manifest.scope_id)
            new = storage.add_crawl_run(CrawlRun(scope_id=scope.id, run_type="bootstrap", status="completed"))
            storage.update_crawl_scope(scope.model_copy(update={"baseline_run_id": new.id}))
            return manifest

        monkeypatch.setattr(staged_workflow, "build_scope_document_manifest", move_baseline)

    client = TestClient(create_app())
    scope_id, run_id = saved["browser"]
    endpoint = f"/api/v1/monitor-scopes/{scope_id}/manifest/latest"
    options = {"http_budget_id": "daily", "http_budget_limit": 30}
    response = client.get(endpoint, params=options if case != "legacy" else None)
    receipts = read_http_budget(default_http_budget_path(), "daily")
    if case in {"wrong_binding", "missing", "changed_after_lookup"}:
        assert response.status_code == 404, response.text
        with closing(Storage(tracking)) as storage:
            assert storage.list_jobs(job_type="scope.manifest") == []
        assert not (tmp_path / "reports").exists() and not (tmp_path / "manifests").exists()
        if case == "changed_after_lookup":
            receipt, = receipts
            assert receipt["events"] == [] and receipt["remaining"] == 30
            assert (receipt["scope_id"], receipt["run_id"]) == (None, None)
            assert response.headers["X-HTTP-Budget-Operation-ID"] == receipt["operation_id"]
        else:
            assert receipts == [] and not default_http_budget_path().exists()
        return
    assert response.status_code == 200, response.text
    body = response.json()
    job = body["job"]
    if case == "legacy":
        assert (job["scope_id"], job["run_id"]) == (scope_id, run_id)
        assert "http_budget" not in job["artifact_summary"] and receipts == []
        return
    receipt, = receipts
    assert (job["scope_id"], job["run_id"]) == (receipt["scope_id"], receipt["run_id"]) == (scope_id, run_id)
    assert job["artifact_summary"]["http_budget"] == receipt
    assert receipt["events"] == [] and receipt["remaining"] == 30
    manifest_json, = (tmp_path / "manifests").glob("*.json")
    assert json.loads(manifest_json.read_text(encoding="utf-8"))["run"]["parent_run_id"] == str(run_id)
    for path in plans.glob("monitor_scope_*.yaml"):
        path.unlink()
    cached = client.get(endpoint, params=options)
    assert cached.status_code == 200 and cached.json() == body
    assert "X-HTTP-Budget-Operation-ID" not in cached.headers
    assert read_http_budget(default_http_budget_path(), "daily") == [receipt]


@pytest.mark.parametrize(("surface", "case"), [
    ("cli-run", "revised"), ("cli-run", "wrong_id"), ("cli-run", "cold"),
    ("cli-run", "unregistered"), ("cli-run", "legacy"),
    ("rest-run", "revised"), ("rest-run", "wrong_id"), ("mcp-run", "revised"),
    ("cli-export", "revised"), ("cli-export", "wrong_run"),
    ("mcp-export", "revised"), ("mcp-export", "wrong_id"),
])
def test_budgeted_run_and_export_use_actual_traversal_identity(tmp_path, monkeypatch, surface, case):
    import json
    from contextlib import closing
    from dataclasses import replace

    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint
    from web_listening.blocks.storage import Storage
    from web_listening.cli import app
    from web_listening.mcp.tools import web_listening_export_manifest, web_listening_run_scope
    from web_listening.models import CrawlRun, CrawlScope, Site

    tracking = tmp_path / "state.db"
    original = _scope_plan()
    saved = {}
    with closing(Storage(tracking)) as storage:
        for prefix in ("/", "/revised/"):
            site = storage.add_site(Site(name=prefix, url=original.seed_url, fetch_mode="http"))
            scope = storage.add_crawl_scope(CrawlScope(
                site_id=site.id, seed_url=original.seed_url, allowed_origin="https://example.com",
                allowed_page_prefixes=["/"], allowed_file_prefixes=[prefix], fetch_mode="http",
            ))
            run = storage.add_crawl_run(CrawlRun(scope_id=scope.id, run_type="bootstrap", status="completed"))
            storage.update_crawl_scope(scope.model_copy(update={"baseline_run_id": run.id, "is_initialized": True}))
            saved[prefix] = scope.id, run.id
    old_scope, old_run = saved["/"]
    revised_scope, revised_run = saved["/revised/"]
    plan = replace(
        original,
        scope_id=old_scope if case in {"wrong_id", "cold"} and surface != "rest-run" else None,
        allowed_file_prefixes=["/unregistered/" if case == "unregistered" else "/revised/"],
        scope_fingerprint=compute_scope_fingerprint(
            seed_url=original.seed_url, allowed_page_prefixes=["/"], allowed_file_prefixes=["/"], fetch_mode="http",
        ),
    )
    scope_path, profile = _write_authority(tmp_path, plan)
    robots = plan.seed_url + "robots.txt"
    transport = _Transport({
        robots: (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    budget = HttpBudgetSpec(budget_id="daily", limit=1 if case == "cold" else 30)
    budget_args = ["--http-budget-id", "daily", "--http-budget-limit", str(budget.limit)] if case != "legacy" else []
    success = case in {"revised", "legacy"}
    if surface == "mcp-export":
        body = web_listening_export_manifest(str(scope_path), http_budget=budget)
        assert body["ok"] == success
        job = body["data"]["job"] if success else None
    elif surface == "mcp-run":
        body = web_listening_run_scope(str(scope_path), acquisition_profile_path=str(profile), http_budget=budget)
        assert body["ok"], body.get("error")
        job = body["data"]["job"]
    elif surface == "rest-run":
        requested = old_scope if case == "wrong_id" else revised_scope
        response = TestClient(create_app()).post(f"/api/v1/monitor-scopes/{requested}/run", json={
            "scope_path": str(scope_path), "acquisition_profile_path": str(profile),
            "http_budget": budget.model_dump(),
        })
        assert response.status_code == (201 if success else 422), response.text
        job = response.json() if success else None
    else:
        is_run = surface == "cli-run"
        command = "run-scope" if is_run else "export-manifest"
        args = ["--acquisition-profile-path", str(profile)] if is_run else []
        if case == "wrong_run":
            args += ["--run-id", str(old_run)]
        output = CliRunner().invoke(app, [command, "--scope-path", str(scope_path), *args, *budget_args, "--json"])
        assert output.exit_code == (0 if success else 1), (output.stdout, output.exception)
        job = json.loads(output.stdout)["job"] if success else None

    if surface.endswith("export") or (surface == "rest-run" and not success):
        expected_sends = []
    else:
        expected_sends = [robots] if case == "cold" else [robots, plan.seed_url]
    assert transport.requests == expected_sends
    receipts = read_http_budget(default_http_budget_path(), "daily")
    expected_scope = (old_scope if case == "legacy" else revised_scope) if success else None
    if case == "legacy" or (surface == "rest-run" and not success):
        assert receipts == []
    else:
        receipt, = receipts
        assert receipt["scope_key"] == compute_scope_fingerprint(
            seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
            allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
        )
        assert (receipt["scope_id"], receipt["run_id"]) == (expected_scope, job["run_id"] if success else None)
        assert receipt["attempted_this_operation"] == len(expected_sends)
        stop_reason = "completed" if success else "http_budget.exhausted" if case == "cold" else "operation_failed"
        assert receipt["stop_reason"] == stop_reason
    with closing(Storage(tracking)) as storage:
        if success:
            assert storage.get_crawl_run(job["run_id"]).scope_id == job["scope_id"] == expected_scope
            if surface.endswith("export"):
                assert job["run_id"] == revised_run
        else:
            assert storage.get_crawl_run(revised_run + 1) is None
            assert not (tmp_path / "manifests").exists()


@pytest.mark.parametrize(("surface", "case"), [
    ("cli", "other_mode"), ("rest", "other_mode"), ("mcp", "other_mode"),
    ("cli", "matching"), ("rest", "refresh"), ("mcp", "legacy"),
])
def test_bootstrap_job_uses_only_verified_budget_identity(tmp_path, monkeypatch, surface, case):
    import json
    from contextlib import closing
    from dataclasses import replace

    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint
    from web_listening.blocks.storage import Storage
    from web_listening.cli import app
    from web_listening.mcp.tools import web_listening_bootstrap_scope

    plan = _scope_plan()
    tracking = tmp_path / "state.db"
    transport = _Transport({
        plan.seed_url + "robots.txt": (404, b"", {}),
        plan.seed_url: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    scope, profile = _write_authority(tmp_path, plan)
    runner = CliRunner()
    authority = ["--scope-path", str(scope), "--acquisition-profile-path", str(profile)]
    initialized = runner.invoke(app, ["bootstrap-scope", *authority, "--json"])
    assert initialized.exit_code == 0, initialized.exception
    baseline = json.loads(initialized.stdout)["job"]
    scope_id = baseline["scope_id"]
    if case != "matching":
        plan = replace(plan, fetch_mode="browser")
        _write_authority(tmp_path, plan)
    transport.requests.clear()
    budget = HttpBudgetSpec(budget_id="daily", limit=30)
    if surface == "cli":
        output = runner.invoke(app, ["bootstrap-scope", *authority,
                                     "--http-budget-id", "daily", "--http-budget-limit", "30", "--json"])
        assert output.exit_code == 0, output.exception
        body = json.loads(output.stdout)
        job = body["job"]
    elif surface == "rest":
        response = TestClient(create_app()).post(f"/api/v1/monitor-scopes/{scope_id}/bootstrap", json={
            "scope_path": str(scope), "acquisition_profile_path": str(profile),
            "http_budget": budget.model_dump(), "refresh_existing": case == "refresh",
        })
        assert response.status_code == 201, response.text
        job = response.json()
    else:
        body = web_listening_bootstrap_scope(
            str(scope), acquisition_profile_path=str(profile),
            http_budget=budget if case != "legacy" else None,
        )
        assert body["ok"], body.get("error")
        job = body["data"]["job"]
    assert transport.requests == [plan.seed_url + "robots.txt", plan.seed_url]
    receipts = read_http_budget(default_http_budget_path(), "daily")
    with closing(Storage(tracking)) as storage:
        stored = storage.get_crawl_scope(scope_id)
        job_record = storage.get_job(job["job_id"])
        if case == "refresh":
            assert stored.fetch_mode == "browser"
            assert job["run_id"] != baseline["run_id"]
            assert storage.get_crawl_run(job["run_id"]).scope_id == scope_id
        else:
            assert stored.fetch_mode == "http"
            assert storage.get_crawl_run(baseline["run_id"] + 1) is None
    if case == "legacy":
        assert receipts == []
        assert (job["scope_id"], job["run_id"]) == (scope_id, baseline["run_id"])
        return
    receipt, = receipts
    assert receipt["scope_key"] == compute_scope_fingerprint(
        seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
        allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
    )
    assert receipt["stop_reason"] == ("completed" if case == "refresh" else "already_initialized")
    assert receipt["scope_id"] == (None if case == "other_mode" else scope_id)
    assert receipt["run_id"] == (job["run_id"] if case == "refresh" else None)
    assert receipt["used_this_operation"] == 2 and receipt["remaining"] == 28
    assert job_record.artifact_summary["http_budget"] == receipt
    assert (job["scope_id"], job["run_id"]) == (job_record.scope_id, job_record.run_id) == (
        receipt["scope_id"], receipt["run_id"],
    )


@pytest.mark.parametrize("parallel", [False, True])
def test_budgeted_manifest_defaults_keep_old_scope_and_run_artifacts(tmp_path, monkeypatch, parallel):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from dataclasses import replace
    from pathlib import Path
    from threading import Barrier

    import yaml
    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _scope_plan
    from web_listening.api.app import create_app
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint, render_yaml_text
    from web_listening.blocks.storage import Storage
    from web_listening.mcp.tools import web_listening_export_manifest
    from web_listening.models import CrawlRun, CrawlScope, Site

    tracking = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    plans = tmp_path / "plans"
    plans.mkdir()
    initialized = []
    expected_keys = {}
    with closing(Storage(tracking)) as storage:
        for key in ("a", "b"):
            prefix = f"/directory-{key}"
            plan = replace(_scope_plan(seed_url=f"https://example.com{prefix}"), scope_id=None, allowed_page_prefixes=[prefix])
            site = storage.add_site(Site(name=key, url=plan.seed_url))
            scope = storage.add_crawl_scope(CrawlScope(
                site_id=site.id, seed_url=plan.seed_url, allowed_origin="https://example.com",
                allowed_page_prefixes=[prefix], allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
            ))
            run = storage.add_crawl_run(CrawlRun(scope_id=scope.id, run_type="bootstrap", status="completed"))
            storage.update_crawl_scope(scope.model_copy(update={"baseline_run_id": run.id, "is_initialized": True}))
            path = plans / f"monitor_scope_{key}.yaml"
            path.write_text(render_yaml_text(plan), encoding="utf-8")
            initialized.append((scope.id, run.id, path))
            expected_keys[scope.id] = compute_scope_fingerprint(
                seed_url=plan.seed_url, allowed_page_prefixes=plan.allowed_page_prefixes,
                allowed_file_prefixes=plan.allowed_file_prefixes, fetch_mode=plan.fetch_mode,
            )
        followup = storage.add_crawl_run(CrawlRun(scope_id=initialized[0][0], run_type="incremental", status="completed"))

    def forbidden_transport(*args, **kwargs):
        pytest.fail("local exports must use no network transport")

    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", forbidden_transport)
    public_app = create_app()
    params = {"http_budget_id": "daily", "http_budget_limit": 30}
    with HttpBudget(default_http_budget_path(), "daily", 30).operation("local_export", scope_key="historical-key") as legacy:
        pass
    prior_receipt = legacy.receipt()

    def read(scope_id, *, query=params):
        response = TestClient(public_app).get(f"/api/v1/monitor-scopes/{scope_id}/manifest/latest", params=query)
        assert response.status_code == 200, response.text
        return response

    first_scope, second_scope = (row[0] for row in initialized)
    if parallel:
        build_manifest = staged_workflow.build_scope_document_manifest
        overlap = Barrier(2)

        def synchronized_build(*args, **kwargs):
            overlap.wait(timeout=15)
            return build_manifest(*args, **kwargs)

        with monkeypatch.context() as simultaneous:
            simultaneous.setattr(staged_workflow, "build_scope_document_manifest", synchronized_build)
            with ThreadPoolExecutor(max_workers=2) as workers:
                exported = list(workers.map(read, (first_scope, second_scope)))
    else:
        exported = [read(first_scope), read(second_scope)]

    def verify_files(result, scope_id, run_id):
        payload = result.json()
        job = payload["job"]
        receipt = job["artifact_summary"]["http_budget"]
        assert (job["scope_id"], job["run_id"]) == (receipt["scope_id"], receipt["run_id"]) == (scope_id, run_id)
        assert receipt["scope_key"] == expected_keys[scope_id]
        assert receipt["events"] == [] and receipt["remaining"] == 30
        yaml_path = Path(payload["artifact_path"])
        markdown_path = Path(job["produced_artifacts"]["report_path"])
        json_path, = (tmp_path / "manifests").glob(f'*{receipt["operation_id"]}*.json')
        yaml_doc = yaml.safe_load(payload["content"])
        assert (yaml_doc["scope_id"], yaml_doc["run_id"]) == (scope_id, run_id)
        assert yaml_path.read_text(encoding="utf-8") == payload["content"]
        assert f"scope_id=`{scope_id}`, run_id=`{run_id}`" in markdown_path.read_text(encoding="utf-8")
        versioned = json.loads(json_path.read_text(encoding="utf-8"))
        assert versioned["run"]["parent_run_id"] == str(run_id)
        return {path: path.read_bytes() for path in (yaml_path, markdown_path, json_path)}

    preserved = {}
    for result, (scope_id, run_id, _) in zip(exported, initialized, strict=True):
        preserved.update(verify_files(result, scope_id, run_id))
    assert len(preserved) == 6
    assert read(first_scope).json() == exported[0].json()
    explicit_report = tmp_path / "chosen-report.md"
    newest = web_listening_export_manifest(
        str(initialized[0][2]), run_id=followup.id, report_path=str(explicit_report),
        http_budget=HttpBudgetSpec(budget_id="daily", limit=30),
    )
    assert newest["ok"], newest.get("error")
    cached = read(first_scope, query=None)
    assert cached.json()["job"]["job_id"] == newest["data"]["job"]["job_id"]
    assert "X-HTTP-Budget-Operation-ID" not in cached.headers
    current = verify_files(cached, first_scope, followup.id)
    assert explicit_report in current and not (current.keys() & preserved.keys())
    assert preserved == {path: path.read_bytes() for path in preserved}
    assert read(second_scope).json() == exported[1].json()
    receipts = read_http_budget(default_http_budget_path(), "daily")
    assert len(set(expected_keys.values())) == 2
    assert len(receipts) == 4 and receipts[0] == prior_receipt
    assert all(row["used_this_operation"] == 0 and row["remaining"] == 30 for row in receipts)


@pytest.mark.parametrize(("budgeted", "mode"), [(True, "browser"), (True, "http"), (False, "browser")])
def test_new_tree_scope_uses_approved_fetch_identity_when_budgeted(tmp_path, monkeypatch, budgeted, mode):
    from contextlib import closing
    from dataclasses import replace

    from tests.test_prepared_scope_execution import _Transport, _governed_gateway, _scope_plan, _write_authority
    from web_listening.blocks import staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetSpec, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import compute_scope_fingerprint
    from web_listening.blocks.storage import Storage

    tracking = tmp_path / "state.db"
    original = _scope_plan()
    seed = original.seed_url
    robots = seed + "robots.txt"
    transport = _Transport({
        robots: (404, b"", {}),
        seed: (200, b"<html><h1>Directory</h1></html>", {"content-type": "text/html"}),
    })
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: _governed_gateway(transport))
    scope_path, profile = _write_authority(tmp_path, original)
    options = {"scope_path": scope_path, "acquisition_profile_path": profile}
    first = staged_workflow.bootstrap_scope(**options).results[0]
    config = {"wait_until": "domcontentloaded"} if mode == "browser" else {"headers": {"accept": "text/html"}}
    revised = replace(original, scope_id=None, allowed_file_prefixes=["/documents"], fetch_mode=mode, fetch_config_json=config)
    canonical = compute_scope_fingerprint(
        seed_url=seed, allowed_page_prefixes=revised.allowed_page_prefixes,
        allowed_file_prefixes=revised.allowed_file_prefixes, fetch_mode=mode,
    )
    _write_authority(tmp_path, replace(revised, scope_fingerprint=canonical))
    transport.requests.clear()
    budget = HttpBudgetSpec(budget_id="daily", limit=30) if budgeted else None
    updated = staged_workflow.bootstrap_scope(**options, http_budget=budget)
    new = updated.results[0]
    assert new.status == "completed" and new.scope_id != first.scope_id
    with closing(Storage(tracking)) as storage:
        old_scope = storage.get_crawl_scope(first.scope_id)
        new_scope = storage.get_crawl_scope(new.scope_id)
        site = storage.get_site(old_scope.site_id)
        assert old_scope.site_id == new_scope.site_id
        assert (site.fetch_mode, site.fetch_config_json) == ("http", {})
        assert (old_scope.fetch_mode, old_scope.fetch_config_json) == ("http", {})
        assert (new_scope.fetch_mode, new_scope.fetch_config_json) == ((mode, config) if budgeted else ("http", {}))
    assert transport.requests == [robots, seed]
    if not budgeted:
        assert updated.http_budget is None and not default_http_budget_path().exists()
        return
    assert updated.http_budget["scope_key"] == canonical
    skipped = staged_workflow.bootstrap_scope(**options, http_budget=budget)
    assert skipped.results[0].status == "skipped"
    run = staged_workflow.run_scope(**options, http_budget=budget)
    rows = read_http_budget(default_http_budget_path(), "daily")
    assert [(row["scope_key"], row["scope_id"], row["run_id"], row["stop_reason"]) for row in rows] == [
        (canonical, new.scope_id, new.run_id, "completed"),
        (canonical, new.scope_id, None, "already_initialized"),
        (canonical, new.scope_id, run.result.run_id, "completed"),
    ]
    assert [row["used_this_operation"] for row in rows] == [2, 2, 2]
    assert rows[-1]["remaining"] == 24 and transport.requests == [robots, seed] * 3


@pytest.mark.parametrize("phase", ["finish", "finish_exclusive", "receipt"])
def test_rest_local_manifest_ledger_failure_returns_its_operation(tmp_path, monkeypatch, phase):
    import sqlite3
    from contextlib import closing
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from tests.test_prepared_scope_execution import _scope_plan
    from web_listening.api.app import create_app
    from web_listening.blocks import job_artifacts, staged_workflow
    from web_listening.blocks.http_budget import HttpBudgetOperation, default_http_budget_path, read_http_budget
    from web_listening.blocks.monitor_scope_planner import render_yaml_text
    from web_listening.blocks.storage import Storage
    from web_listening.models import CrawlRun, CrawlScope, Site

    tracking = tmp_path / "state.db"
    monkeypatch.setattr(staged_workflow.settings, "db_path", tracking)
    monkeypatch.setattr(staged_workflow.settings, "data_dir", tmp_path)
    plan = replace(_scope_plan(), scope_id=None)
    with closing(Storage(tracking)) as storage:
        site = storage.add_site(Site(name="demo", url=plan.seed_url))
        scope = storage.add_crawl_scope(CrawlScope(
            site_id=site.id, seed_url=plan.seed_url,
            allowed_page_prefixes=plan.allowed_page_prefixes, allowed_file_prefixes=plan.allowed_file_prefixes,
        ))
        run = storage.add_crawl_run(CrawlRun(scope_id=scope.id, run_type="bootstrap", status="completed"))
        storage.update_crawl_scope(scope.model_copy(update={"baseline_run_id": run.id}))
    plans = tmp_path / "plans"
    plans.mkdir()
    (plans / "monitor_scope_demo.yaml").write_text(render_yaml_text(plan), encoding="utf-8")
    monkeypatch.setattr(staged_workflow, "_compile_acquisition_gateway", lambda *a, **kw: pytest.fail("local-only export"))
    sidecar = default_http_budget_path()
    real_connect = sqlite3.connect

    def short_timeout(database, *args, **kwargs):
        if str(database) == str(sidecar):
            kwargs["timeout"] = 0.025
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", short_timeout)
    holder = []
    calls = []
    job_reads = []
    method = "finish" if phase.startswith("finish") else "receipt"
    original = getattr(HttpBudgetOperation, method)

    def track_job_read(*args, **kwargs):
        job_reads.append(kwargs["operation_id"])
        return read_http_budget(*args, **kwargs)

    monkeypatch.setattr(job_artifacts, "read_http_budget", track_job_read)

    def hold_then_call(usage, *args, **kwargs):
        calls.append(usage.operation_id)
        if not holder:
            connection = real_connect(sidecar, check_same_thread=False)
            connection.execute("BEGIN IMMEDIATE" if phase == "finish" else "BEGIN EXCLUSIVE")
            holder.append(connection)
        return original(usage, *args, **kwargs)

    monkeypatch.setattr(HttpBudgetOperation, method, hold_then_call)
    try:
        response = TestClient(create_app()).get(f"/api/v1/monitor-scopes/{scope.id}/manifest/latest", params={
            "http_budget_id": "daily", "http_budget_limit": 30,
        })
    finally:
        for connection in holder:
            connection.rollback()
            connection.close()
    assert response.status_code == 502
    payload = response.json()
    assert payload["error_code"] == "http_budget.ledger_error"
    receipt, = read_http_budget(sidecar, "daily")
    assert calls == [receipt["operation_id"]]
    assert job_reads == []
    assert response.headers["X-HTTP-Budget-Operation-ID"] == receipt["operation_id"]
    assert (receipt["scope_id"], receipt["run_id"], receipt["events"], receipt["remaining"]) == (scope.id, run.id, [], 30)
    if phase != "finish":
        assert payload["http_budget_operation_id"] == receipt["operation_id"] and "http_budget" not in payload
    else:
        assert payload["http_budget"] == receipt and receipt["stop_reason"] is None


def test_missing_budget_receipt_keeps_id_without_another_ledger_read(tmp_path, monkeypatch):
    from dataclasses import replace

    from web_listening.blocks import http_budget
    from web_listening.blocks.governed_read import governed_read_failure_payload

    usage = HttpBudget(tmp_path / "budget.db", "daily", 30).begin("run")
    missing = replace(usage, operation_id="missing")
    monkeypatch.setattr(http_budget.HttpBudgetOperation, "finish", lambda *a, **kw: pytest.fail("receipt read already failed"))
    with pytest.raises(http_budget.HttpBudgetError, match="operation was not found") as raised:
        with missing.activate(finish=True):
            missing.receipt()
    monkeypatch.setattr(http_budget, "read_http_budget", lambda *a, **kw: pytest.fail("receipt read already failed"))
    assert governed_read_failure_payload(raised.value)["http_budget_operation_id"] == missing.operation_id
    preflight = governed_read_failure_payload(http_budget.HttpBudgetError("ledger unavailable"))
    assert "http_budget" not in preflight and "http_budget_operation_id" not in preflight


def test_budget_activation_keeps_primary_error_if_stop_write_fails(tmp_path, monkeypatch):
    from web_listening.blocks.http_budget import HttpBudgetError, HttpBudgetOperation

    usage = HttpBudget(tmp_path / "budget.db", "daily", 30).begin("run")
    primary = ValueError("original operation failed")

    def unavailable_finish(*args, **kwargs):
        raise HttpBudgetError("ledger unavailable")

    monkeypatch.setattr(HttpBudgetOperation, "finish", unavailable_finish)
    with pytest.raises(ValueError, match="original operation failed") as raised:
        with usage.activate(finish=True):
            raise primary
    assert raised.value is primary
    assert raised.value.http_budget_operation_id == usage.operation_id
