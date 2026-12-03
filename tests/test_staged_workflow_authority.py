from __future__ import annotations

import ast
import inspect
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import tools.bootstrap_site_tree as bootstrap_site_tree_tool
import tools.classify_site_sections as classify_site_sections_tool
import tools.discover_site_sections as discover_site_sections_tool
import tools.export_scope_document_manifest as export_scope_document_manifest_tool
import tools.plan_monitor_scope as plan_monitor_scope_tool
import tools.run_site_tree as run_site_tree_tool
from web_listening.config import settings
from web_listening.models import CrawlRun, CrawlScope
from web_listening.blocks.acquisition_gateway import AcquisitionOutcome
from web_listening.blocks.crawler import FetchResult
from web_listening.blocks.monitor_scope_planner import MonitorScopePlan
import web_listening.blocks.staged_workflow as staged_workflow
import web_listening.blocks.tree_bootstrap_workflow as tree_bootstrap_workflow
import web_listening.blocks.tree_run_workflow as tree_run_workflow


def _monitor_plan():
    return MonitorScopePlan(
        "scope",
        "demo",
        "Demo",
        "dev",
        "2026-01-01Z",
        "approved",
        "manual",
        "Track",
        "https://example.com/",
        "https://example.com/",
        "http",
        {},
        "selected_scope",
        "selected_scope_default",
        "site_root",
        ["/research"],
        ["/"],
        max_depth=3,
        max_pages=8,
        max_files=1,
    )


def _accepted_seed(url: str = "https://example.com/") -> AcquisitionOutcome:
    page = FetchResult(
        "<main>ok</main>", "<main>ok</main>", "ok", "ok", "ok", {}, url, 200
    )
    return AcquisitionOutcome(
        SimpleNamespace(url=url), None, page, "accepted", ("accepted",), True
    )


def _prepared(
    plan: MonitorScopePlan,
    *,
    operation: str,
    gateway: object,
    target: object | None = None,
    effective_plan: MonitorScopePlan | None = None,
) -> staged_workflow.PreparedScopeExecution:
    return staged_workflow.PreparedScopeExecution(
        operation=operation,
        scope_path=Path("dummy"),
        acquisition_profile_path=None,
        plan=plan,
        effective_plan=effective_plan or plan,
        target=target or staged_workflow.monitor_scope_to_tree_target(plan),
        execution_seed_url=plan.seed_url,
        acquisition_gateway=gateway,
        admitted_seed=_accepted_seed(plan.seed_url),
    )


def test_staged_workflow_does_not_import_legacy_tools_modules():
    source = inspect.getsource(staged_workflow)
    tree = ast.parse(source)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "tools"
                assert not alias.name.startswith("tools.")
        if isinstance(node, ast.ImportFrom):
            assert node.module != "tools"
            assert not (node.module or "").startswith("tools.")


def test_plan_monitor_scope_tool_delegates_to_staged_workflow_authority():
    source = inspect.getsource(plan_monitor_scope_tool)

    assert "web_listening.blocks.staged_workflow" in source


def test_discover_tool_delegates_to_staged_workflow_authority():
    source = inspect.getsource(discover_site_sections_tool)

    assert "web_listening.blocks.staged_workflow" in source


def test_classify_tool_delegates_to_staged_workflow_authority():
    source = inspect.getsource(classify_site_sections_tool)

    assert "web_listening.blocks.staged_workflow" in source


def test_export_manifest_tool_delegates_to_staged_workflow_authority():
    source = inspect.getsource(export_scope_document_manifest_tool)

    assert "web_listening.blocks.staged_workflow" in source


def test_bootstrap_tool_delegates_to_package_bootstrap_workflow():
    source = inspect.getsource(bootstrap_site_tree_tool)

    assert "web_listening.blocks.tree_bootstrap_workflow" in source


def test_run_tool_delegates_to_package_run_workflow():
    source = inspect.getsource(run_site_tree_tool)

    assert "web_listening.blocks.tree_run_workflow" in source


def test_default_output_path_builders_sanitize_catalog_and_site_keys(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "data_dir", tmp_path)

    report_path = staged_workflow.build_default_scope_report_path("../Bad Site/Name")
    inventory_path = staged_workflow.build_default_inventory_path("../Bad Catalog/Name")
    tree_run_path = tree_run_workflow.build_default_report_path("../Bad Catalog/Name")
    tree_bootstrap_path = tree_bootstrap_workflow.build_default_report_path(
        "../Bad Catalog/Name"
    )

    assert report_path.parent == tmp_path / "reports"
    assert inventory_path.parent == tmp_path / "plans"
    assert tree_run_path.parent == tmp_path / "reports"
    assert tree_bootstrap_path.parent == tmp_path / "reports"
    assert ".." not in report_path.name
    assert ".." not in inventory_path.name
    assert ".." not in tree_run_path.name
    assert ".." not in tree_bootstrap_path.name
    assert "/" not in report_path.name
    assert "/" not in inventory_path.name
    assert "/" not in tree_run_path.name
    assert "/" not in tree_bootstrap_path.name


def test_dated_output_path_accepts_naive_datetime(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)

    path = staged_workflow.build_default_scope_report_path(
        "demo", now=datetime(2026, 4, 20, 12, 0, 0)
    )

    assert path.parent == tmp_path / "reports"
    assert path.name.startswith("monitor_scope_demo_2026-04-20")


def test_staged_run_scope_provides_document_processor_when_downloading(monkeypatch):
    captured: dict[str, object] = {}

    plan = _monitor_plan()
    stored_scope = CrawlScope(
        id=7,
        site_id=1,
        seed_url="https://example.com/",
        allowed_origin="https://example.com",
        allowed_page_prefixes=["/research"],
        allowed_file_prefixes=["/"],
        max_depth=3,
        max_pages=8,
        max_files=1,
        fetch_mode="http",
    )

    class FakeStorage:
        def __init__(self, db_path):
            captured["db_path"] = db_path

        def list_jobs(self, **kwargs):
            return []

        def close(self):
            captured["storage_closed"] = True

    class FakeDocumentProcessor:
        def __init__(self, storage):
            captured["document_processor_storage"] = storage

        def close(self):
            captured["document_processor_closed"] = True

    class FakeTreeCrawler:
        def __init__(self, **kwargs):
            storage = kwargs["storage"]
            document_processor = kwargs.get("document_processor")
            captured["tree_storage"] = storage
            captured["document_processor"] = document_processor

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def run_scope(self, scoped_run, institution, download_files):
            captured["download_files"] = download_files
            return SimpleNamespace(
                scope=scoped_run,
                run=CrawlRun(id=11, scope_id=stored_scope.id, status="completed", pages_seen=1, files_seen=1),
                pages=[1],
                files=[1],
                new_pages=[],
                changed_pages=[],
                missing_pages=[],
                new_files=[],
                changed_files=[],
                missing_files=[],
                page_failures=[],
                file_failures=[],
                audit_only_pages=0,
                pages_queued=False,
                page_coverage_incomplete=False,
                file_coverage_incomplete=False,
                tracking_only_pages=0,
            )

    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", lambda _: plan)
    monkeypatch.setattr(staged_workflow, "Storage", FakeStorage)
    monkeypatch.setattr(staged_workflow, "DocumentProcessor", FakeDocumentProcessor)
    monkeypatch.setattr(staged_workflow, "TreeCrawler", FakeTreeCrawler)
    monkeypatch.setattr(staged_workflow, "scope_run_has_link_changes", lambda *args: False)
    monkeypatch.setattr(
        staged_workflow,
        "find_scope_for_plan",
        lambda storage, loaded_plan: (None, stored_scope),
    )

    artifacts = staged_workflow.run_scope(
        download_files=True,
        prepared=_prepared(plan, operation="run", gateway=object()),
    )

    assert artifacts.result.run_id == 11
    assert captured["download_files"] is True
    assert captured["document_processor"] is not None


def test_build_section_inventory_treats_zero_max_pages_as_bounded(monkeypatch):
    fake_target = SimpleNamespace(
        catalog="dev",
        site_key="demo",
        display_name="Demo",
        seed_url="https://example.com/",
        homepage_url="https://example.com/",
        fetch_mode="http",
        fetch_config_json={},
        allowed_page_prefixes=["/research"],
        allowed_file_prefixes=["/"],
        notes="",
    )

    class FakeDiscoverer:
        def __init__(self, *, crawler):
            self.crawler = crawler

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def discover_target(self, **kwargs):
            return SimpleNamespace(site_key=kwargs["site_key"])

    monkeypatch.setattr(
        staged_workflow, "load_tree_targets", lambda catalog: [fake_target]
    )
    monkeypatch.setattr(
        staged_workflow, "filter_tree_targets", lambda targets, site_keys: targets
    )
    monkeypatch.setattr(staged_workflow, "SectionDiscoverer", FakeDiscoverer)

    inventory = staged_workflow.build_section_inventory(catalog="dev", max_pages=0)

    assert inventory.max_pages == 0
    assert inventory.page_limit_mode == "bounded"


def test_staged_bootstrap_scope_preserves_zero_limit_overrides(monkeypatch, tmp_path):
    captured: dict[str, object] = {}
    plan = _monitor_plan()
    fake_target = SimpleNamespace(site_key="demo", seed_url=plan.seed_url)

    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", lambda _: plan)
    monkeypatch.setattr(
        staged_workflow, "monitor_scope_to_tree_target", lambda plan: fake_target
    )
    monkeypatch.setattr(
        staged_workflow,
        "run_bootstrap",
        lambda **kwargs: captured.setdefault("bootstrap_kwargs", kwargs) or [],
    )
    monkeypatch.setattr(
        staged_workflow,
        "render_bootstrap_run_markdown",
        lambda *args, **kwargs: "report",
    )
    effective_plan = replace(plan, max_depth=0, max_pages=0, max_files=0)

    artifacts = staged_workflow.bootstrap_scope(
        report_path=tmp_path / "bootstrap.md",
        prepared=_prepared(
            plan,
            operation="bootstrap",
            gateway=object(),
            target=fake_target,
            effective_plan=effective_plan,
        ),
    )

    assert artifacts.report_path == tmp_path / "bootstrap.md"
    assert captured["bootstrap_kwargs"]["max_depth"] == 0
    assert captured["bootstrap_kwargs"]["max_pages"] == 0
    assert captured["bootstrap_kwargs"]["max_files"] == 0


def test_governed_bootstrap_compiles_overrides_before_bootstrap_mutation(
    monkeypatch, tmp_path
):
    captured = {}
    plan = MonitorScopePlan(
        "scope",
        "demo",
        "Demo",
        "dev",
        "2026-01-01Z",
        "approved",
        "manual",
        "Track",
        "https://example.com/research",
        "https://example.com/",
        "http",
        {},
        "selected_scope",
        "selected_scope_default",
        "site_root",
        ["/research"],
        ["/"],
        max_depth=3,
        max_pages=8,
        max_files=2,
        based_on={"acquisition_profile_id": "governed"},
    )

    def compile_gateway(effective_plan, **kwargs):
        captured["budgets"] = (
            effective_plan.max_depth,
            effective_plan.max_pages,
            effective_plan.max_files,
        )
        raise ValueError("authority rejected")

    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", lambda _: plan)
    monkeypatch.setattr(
        staged_workflow, "_compile_acquisition_gateway", compile_gateway
    )
    monkeypatch.setattr(
        staged_workflow,
        "run_bootstrap",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("mutation path reached")),
    )

    with pytest.raises(ValueError, match="authority rejected"):
        staged_workflow.bootstrap_scope(
            scope_path="dummy",
            max_depth=1,
            max_pages=4,
            max_files=1,
            report_path=tmp_path / "unused.md",
        )

    assert captured["budgets"] == (1, 4, 1)


def test_runtime_limits_cannot_enlarge_reviewed_scope_before_authority_compile(
    monkeypatch,
    tmp_path,
):
    plan = _monitor_plan()
    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", lambda _: plan)
    monkeypatch.setattr(
        staged_workflow,
        "_compile_acquisition_gateway",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("enlarged authority reached compilation")
        ),
    )
    monkeypatch.setattr(
        staged_workflow,
        "Storage",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("enlarged authority reached Storage")
        ),
    )

    with pytest.raises(ValueError, match="max_pages cannot enlarge reviewed scope"):
        staged_workflow.bootstrap_scope(
            scope_path="dummy",
            max_pages=plan.max_pages + 1,
            report_path=tmp_path / "unused.md",
        )


def test_staged_bootstrap_target_conversion_failure_precedes_gateway_construction(
    monkeypatch,
    tmp_path,
):
    plan = _monitor_plan()
    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", lambda _: plan)
    monkeypatch.setattr(
        staged_workflow,
        "monitor_scope_to_tree_target",
        lambda _: (_ for _ in ()).throw(ValueError("target conversion failed")),
    )
    monkeypatch.setattr(
        staged_workflow,
        "_compile_acquisition_gateway",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("gateway constructed before target conversion")
        ),
    )

    with pytest.raises(ValueError, match="target conversion failed"):
        staged_workflow.bootstrap_scope(
            scope_path="dummy",
            report_path=tmp_path / "unused.md",
        )


def _guard_against_storage(monkeypatch, tmp_path):
    db = tmp_path / "initialized.db"
    staged_workflow.Storage(db).close()
    monkeypatch.setattr(staged_workflow.settings, "db_path", db)

    def unexpected_storage(*args, **kwargs):
        pytest.fail("Storage was reached")

    monkeypatch.setattr(staged_workflow, "Storage", unexpected_storage)


def test_governed_run_authority_failure_happens_before_storage(monkeypatch, tmp_path):
    plan = MonitorScopePlan(
        "scope",
        "demo",
        "Demo",
        "dev",
        "2026-01-01Z",
        "approved",
        "manual",
        "Track",
        "https://example.com/research",
        "https://example.com/",
        "http",
        {},
        "selected_scope",
        "selected_scope_default",
        "site_root",
        ["/research"],
        ["/"],
        max_depth=3,
        max_pages=8,
        max_files=2,
        based_on={"acquisition_profile_id": "governed"},
    )
    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", lambda _: plan)
    monkeypatch.setattr(
        staged_workflow,
        "_compile_acquisition_gateway",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("authority rejected")),
    )
    _guard_against_storage(monkeypatch, tmp_path)

    with pytest.raises(ValueError, match="authority rejected"):
        staged_workflow.run_scope(scope_path="dummy")


@pytest.mark.parametrize("operation", ["bootstrap", "run"])
def test_formal_scope_execution_requires_governed_authority_before_storage(
    monkeypatch,
    tmp_path,
    operation,
):
    plan = _monitor_plan()
    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", lambda _: plan)
    _guard_against_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(
        staged_workflow,
        "run_bootstrap",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("bootstrap mutation reached")
        ),
    )

    call = (
        staged_workflow.bootstrap_scope
        if operation == "bootstrap"
        else staged_workflow.run_scope
    )
    with pytest.raises(ValueError, match="complete governed acquisition bindings"):
        call(scope_path="dummy", report_path=tmp_path / "unused.md")


def test_staged_run_scope_preserves_zero_limit_overrides(monkeypatch, tmp_path):
    captured: dict[str, object] = {}

    plan = _monitor_plan()
    stored_scope = CrawlScope(
        id=7,
        site_id=1,
        seed_url="https://example.com/",
        allowed_origin="https://example.com",
        allowed_page_prefixes=["/research"],
        allowed_file_prefixes=["/"],
        max_depth=3,
        max_pages=8,
        max_files=1,
        fetch_mode="http",
    )

    class FakeStorage:
        def __init__(self, db_path):
            captured["db_path"] = db_path

        def list_jobs(self, **kwargs):
            return []

        def close(self):
            captured["storage_closed"] = True

    class FakeTreeCrawler:
        def __init__(self, **kwargs):
            document_processor = kwargs.get("document_processor")
            captured["document_processor"] = document_processor

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def run_scope(self, scoped_run, institution, download_files):
            captured["scoped_run"] = scoped_run
            return SimpleNamespace(
                scope=scoped_run,
                run=CrawlRun(id=11, scope_id=stored_scope.id, status="completed"),
                pages=[1],
                files=[1],
                new_pages=[],
                changed_pages=[],
                missing_pages=[],
                new_files=[],
                changed_files=[],
                missing_files=[],
                page_failures=[],
                file_failures=[],
                audit_only_pages=0,
                pages_queued=False,
                page_coverage_incomplete=False,
                file_coverage_incomplete=False,
                tracking_only_pages=0,
            )

    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", lambda _: plan)
    monkeypatch.setattr(staged_workflow, "Storage", FakeStorage)
    monkeypatch.setattr(staged_workflow, "TreeCrawler", FakeTreeCrawler)
    monkeypatch.setattr(staged_workflow, "scope_run_has_link_changes", lambda *args: False)
    monkeypatch.setattr(
        staged_workflow,
        "find_scope_for_plan",
        lambda storage, loaded_plan: (None, stored_scope),
    )
    monkeypatch.setattr(
        staged_workflow, "render_run_markdown", lambda *args, **kwargs: "report"
    )
    effective_plan = replace(plan, max_depth=0, max_pages=0, max_files=0)

    artifacts = staged_workflow.run_scope(
        report_path=tmp_path / "run.md",
        prepared=_prepared(
            plan,
            operation="run",
            gateway=object(),
            effective_plan=effective_plan,
        ),
    )

    assert artifacts.report_path == tmp_path / "run.md"
    assert captured["scoped_run"].max_depth == 0
    assert captured["scoped_run"].max_pages == 0
    assert captured["scoped_run"].max_files == 0


def test_tree_bootstrap_main_preserves_explicit_zero_cli_limits(monkeypatch, tmp_path):
    captured: dict[str, object] = {}
    args = SimpleNamespace(
        catalog="dev",
        scope_path=None,
        max_depth=0,
        max_pages=0,
        max_files=0,
        download_files=False,
        refresh_existing=False,
        site_key=None,
        report_path=tmp_path / "bootstrap-cli.md",
    )

    monkeypatch.setattr(
        tree_bootstrap_workflow.argparse.ArgumentParser, "parse_args", lambda self: args
    )
    monkeypatch.setattr(
        tree_bootstrap_workflow,
        "run_bootstrap",
        lambda **kwargs: captured.setdefault("bootstrap_kwargs", kwargs) or [],
    )
    monkeypatch.setattr(
        tree_bootstrap_workflow, "render_markdown", lambda *args, **kwargs: "report"
    )

    tree_bootstrap_workflow.main()

    assert captured["bootstrap_kwargs"]["max_depth"] == 0
    assert captured["bootstrap_kwargs"]["max_pages"] == 0
    assert captured["bootstrap_kwargs"]["max_files"] == 0


def test_run_scope_primary_gateway_failure_still_closes_processor_and_storage(
    monkeypatch,
):
    closed = []
    plan = _monitor_plan()
    scope = CrawlScope(
        id=7,
        site_id=1,
        seed_url="https://example.com/",
        allowed_origin="https://example.com",
        allowed_page_prefixes=["/"],
        allowed_file_prefixes=["/"],
        max_depth=1,
        max_pages=1,
        max_files=1,
        is_initialized=True,
    )

    class Resource:
        def __init__(self, name):
            self.name = name

        def close(self):
            closed.append(self.name)

    class FakeStorage(Resource):
        def __init__(self, *args):
            super().__init__("storage")

    class FakeProcessor(Resource):
        def __init__(self, *, storage):
            super().__init__("processor")

    class FakeTree:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def run_scope(self, *args, **kwargs):
            raise RuntimeError("gateway failed")

    gateway = Resource("gateway")
    monkeypatch.setattr(staged_workflow, "load_monitor_scope_plan", lambda _: plan)
    monkeypatch.setattr(staged_workflow, "Storage", FakeStorage)
    monkeypatch.setattr(staged_workflow, "DocumentProcessor", FakeProcessor)
    monkeypatch.setattr(
        staged_workflow, "find_scope_for_plan", lambda *a: (None, scope)
    )
    monkeypatch.setattr(staged_workflow, "TreeCrawler", FakeTree)

    with pytest.raises(RuntimeError, match="gateway failed"):
        staged_workflow.run_scope(
            download_files=True,
            prepared=_prepared(plan, operation="run", gateway=gateway),
        )

    assert closed == ["gateway", "processor", "storage"]


@pytest.mark.parametrize("failure_point", ["load", "filter"])
def test_run_bootstrap_target_resolution_failure_closes_gateway_without_masking_primary(
    monkeypatch,
    failure_point,
):
    attempted = []

    class Gateway:
        def close(self):
            attempted.append("gateway")
            raise RuntimeError("gateway cleanup failed")

    def fail_load(catalog):
        if failure_point == "load":
            raise ValueError("target load failed")
        return []

    def fail_filter(targets, site_keys):
        raise ValueError("target filter failed")

    monkeypatch.setattr(tree_bootstrap_workflow, "load_tree_targets", fail_load)
    monkeypatch.setattr(tree_bootstrap_workflow, "filter_tree_targets", fail_filter)
    monkeypatch.setattr(
        tree_bootstrap_workflow,
        "Storage",
        lambda *args: (_ for _ in ()).throw(AssertionError("storage constructed")),
    )

    with pytest.raises(ValueError, match=f"target {failure_point} failed"):
        tree_bootstrap_workflow.run_bootstrap(
            catalog="scope",
            max_depth=1,
            max_pages=1,
            max_files=1,
            acquisition_gateway=Gateway(),
        )

    assert attempted == ["gateway"]


@pytest.mark.parametrize("failure_point", ["construction", "entry"])
def test_run_bootstrap_primary_tree_failure_survives_failing_all_resource_cleanup(
    monkeypatch,
    failure_point,
):
    attempted = []

    class Resource:
        def __init__(self, name):
            self.name = name

        def close(self):
            attempted.append(self.name)
            raise RuntimeError(f"{self.name} cleanup failed")

    storage = Resource("storage")
    storage.begin_execution_transaction = lambda: None
    storage.commit_execution_transaction = lambda: None
    processor = Resource("processor")
    gateway = Resource("gateway")

    class FakeStorage:
        def __new__(cls, *args):
            return storage

    class FakeProcessor:
        def __new__(cls, *, storage):
            return processor

    class FakeTree:
        def __init__(self, **kwargs):
            if failure_point == "construction":
                raise ValueError("tree construction failed")
            self.acquisition_gateway = kwargs["acquisition_gateway"]
            self.document_processor = kwargs["document_processor"]

        def __enter__(self):
            raise ValueError("tree entry failed")

        def close(self):
            attempted.append("tree")
            for resource in (self.acquisition_gateway, self.document_processor):
                if resource is not None:
                    resource.close()
            raise RuntimeError("tree cleanup failed")

    monkeypatch.setattr(tree_bootstrap_workflow, "Storage", FakeStorage)
    monkeypatch.setattr(tree_bootstrap_workflow, "DocumentProcessor", FakeProcessor)
    monkeypatch.setattr(tree_bootstrap_workflow, "TreeCrawler", FakeTree)

    with pytest.raises(ValueError, match=f"tree {failure_point} failed"):
        tree_bootstrap_workflow.run_bootstrap(
            catalog="scope",
            max_depth=1,
            max_pages=1,
            max_files=1,
            targets=[_legacy_target("demo", "http", {})],
            download_files=True,
            acquisition_gateway=gateway,
            initial_outcome=_accepted_seed("https://demo.example/"),
        )

    expected = ["gateway", "processor", "storage"]
    if failure_point == "entry":
        expected.insert(0, "tree")
    assert attempted == expected


def test_run_bootstrap_surfaces_first_cleanup_only_failure_and_attempts_all(
    monkeypatch,
):
    attempted = []

    class Resource:
        def __init__(self, name, fail=False):
            self.name, self.fail = name, fail

        def close(self):
            attempted.append(self.name)
            if self.fail:
                raise RuntimeError(f"{self.name} cleanup failed")

    storage = Resource("storage", fail=True)
    storage.begin_execution_transaction = lambda: None
    storage.commit_execution_transaction = lambda: None
    processor = Resource("processor", fail=True)
    gateway = Resource("gateway", fail=True)

    class FakeTree:
        def __init__(self, **kwargs):
            self.acquisition_gateway = kwargs["acquisition_gateway"]
            self.document_processor = kwargs["document_processor"]

        def __enter__(self):
            return self

        def close(self):
            attempted.append("tree")
            for resource in (self.acquisition_gateway, self.document_processor):
                if resource is not None:
                    resource.close()

    monkeypatch.setattr(tree_bootstrap_workflow, "Storage", lambda *a: storage)
    monkeypatch.setattr(
        tree_bootstrap_workflow, "DocumentProcessor", lambda **k: processor
    )
    monkeypatch.setattr(tree_bootstrap_workflow, "TreeCrawler", FakeTree)
    monkeypatch.setattr(
        tree_bootstrap_workflow,
        "ensure_tree_site",
        lambda *args: SimpleNamespace(id=1),
    )
    monkeypatch.setattr(
        tree_bootstrap_workflow,
        "ensure_tree_scope",
        lambda *args, **kwargs: SimpleNamespace(
            id=1, is_initialized=True, baseline_run_id=None
        ),
    )

    with pytest.raises(RuntimeError, match="gateway cleanup failed"):
        tree_bootstrap_workflow.run_bootstrap(
            catalog="scope",
            max_depth=1,
            max_pages=1,
            max_files=1,
            targets=[_legacy_target("demo", "http", {})],
            download_files=True,
            acquisition_gateway=gateway,
            initial_outcome=_accepted_seed("https://demo.example/"),
        )

    assert attempted == ["tree", "gateway", "processor", "storage"]


def test_run_bootstrap_preserves_recorded_target_failure_and_attempts_all_cleanup(
    monkeypatch,
):
    attempted = []

    class Resource:
        def __init__(self, name):
            self.name = name

        def close(self):
            attempted.append(self.name)
            raise RuntimeError(f"{self.name} cleanup failed")

    storage = Resource("storage")
    storage.begin_execution_transaction = lambda: None
    storage.commit_execution_transaction = lambda: None
    processor = Resource("processor")
    gateway = Resource("gateway")

    class FakeTree:
        def __init__(self, **kwargs):
            self.acquisition_gateway = kwargs["acquisition_gateway"]
            self.document_processor = kwargs["document_processor"]

        def __enter__(self):
            return self

        def bootstrap_scope(self, *args, **kwargs):
            raise ValueError("target acquisition failed")

        def close(self):
            attempted.append("tree")
            raise RuntimeError("tree cleanup failed")

    target = SimpleNamespace(
        catalog="scope",
        site_key="demo",
        display_name="Demo",
        seed_url="https://example.com/",
        tree_max_depth=None,
        tree_max_pages=None,
        tree_max_files=None,
        notes="",
    )
    scope = SimpleNamespace(id=7, is_initialized=False)
    monkeypatch.setattr(tree_bootstrap_workflow, "Storage", lambda *a: storage)
    monkeypatch.setattr(
        tree_bootstrap_workflow, "DocumentProcessor", lambda **k: processor
    )
    monkeypatch.setattr(tree_bootstrap_workflow, "TreeCrawler", FakeTree)
    monkeypatch.setattr(
        tree_bootstrap_workflow, "ensure_tree_site", lambda *a: object()
    )
    monkeypatch.setattr(
        tree_bootstrap_workflow, "ensure_tree_scope", lambda *a, **k: scope
    )

    results = tree_bootstrap_workflow.run_bootstrap(
        catalog="scope",
        max_depth=1,
        max_pages=1,
        max_files=1,
        targets=[target],
        download_files=True,
        acquisition_gateway=gateway,
        initial_outcome=_accepted_seed(),
    )

    assert len(results) == 1
    assert results[0].status == "failed"
    assert results[0].notes == "ValueError: target acquisition failed"
    assert attempted == ["tree", "gateway", "processor", "storage"]


def _legacy_target(site_key, fetch_mode, fetch_config_json):
    return SimpleNamespace(
        catalog="scope",
        site_key=site_key,
        display_name=site_key.title(),
        seed_url=f"https://{site_key}.example/",
        fetch_mode=fetch_mode,
        fetch_config_json=fetch_config_json,
        allowed_page_prefixes=["/"],
        allowed_file_prefixes=["/"],
        tree_max_depth=None,
        tree_max_pages=None,
        tree_max_files=None,
        notes="",
    )


def _completed_tree_crawl(scope, run_id):
    return SimpleNamespace(
        scope=SimpleNamespace(id=scope.id),
        run=SimpleNamespace(id=run_id, status="completed"),
        pages=[],
        files=[],
        new_pages=[],
        changed_pages=[],
        missing_pages=[],
        new_files=[],
        changed_files=[],
        missing_files=[],
        page_failures=[],
        file_failures=[],
        skipped_external_pages=0,
        skipped_external_files=0,
        off_prefix_same_origin_files=0,
    )


def test_legacy_bootstrap_is_rejected_before_mutation(monkeypatch):
    targets = [
        _legacy_target(
            "alpha", "http", {"min_delay_seconds": 0.1, "headers": {"X-A": "1"}}
        ),
        _legacy_target(
            "beta", "browser", {"min_delay_seconds": 0.7, "wait_until": "networkidle"}
        ),
    ]
    events = []
    crawler = SimpleNamespace(close=lambda: events.append(("crawler_close",)))

    class FakeStorage:
        def __init__(self, *args):
            pass

        def close(self):
            events.append(("storage_close",))

    class FakeTree:
        def __init__(self, **kwargs):
            self.crawler = crawler
            self.acquisition_gateway = kwargs["acquisition_gateway"]
            self.document_processor = kwargs["document_processor"]
            self.pacing_config = {}

        def __enter__(self):
            return self

        def bootstrap_scope(self, scope, **kwargs):
            events.append(
                (
                    "bootstrap",
                    scope.site_id,
                    self.acquisition_gateway,
                    dict(self.pacing_config),
                )
            )
            return _completed_tree_crawl(scope, scope.site_id + 10)

        def close(self):
            crawler.close()

    def assert_bound(stage, target):
        tree = active_tree[0]
        gateway = tree.acquisition_gateway
        events.append((stage, target.site_key, gateway, dict(tree.pacing_config)))
        assert isinstance(gateway, tree_bootstrap_workflow.LegacyCrawlerGateway)
        assert gateway.crawler is crawler
        assert gateway.fetch_mode == target.fetch_mode
        assert gateway.fetch_config_json == target.fetch_config_json
        assert tree.pacing_config == target.fetch_config_json

    active_tree = []

    def make_tree(**kwargs):
        tree = FakeTree(**kwargs)
        active_tree.append(tree)
        return tree

    def ensure_site(storage, target):
        assert_bound("site", target)
        return SimpleNamespace(id=1 if target.site_key == "alpha" else 2)

    def ensure_scope(storage, *, site, target, **kwargs):
        assert_bound("scope", target)
        return SimpleNamespace(id=site.id, site_id=site.id, is_initialized=False)

    monkeypatch.setattr(tree_bootstrap_workflow, "Storage", FakeStorage)
    monkeypatch.setattr(tree_bootstrap_workflow, "TreeCrawler", make_tree)
    monkeypatch.setattr(tree_bootstrap_workflow, "ensure_tree_site", ensure_site)
    monkeypatch.setattr(tree_bootstrap_workflow, "ensure_tree_scope", ensure_scope)

    with pytest.raises(ValueError, match="governed acquisition gateway"):
        tree_bootstrap_workflow.run_bootstrap(
            catalog="scope",
            max_depth=1,
            max_pages=1,
            max_files=1,
            targets=targets,
        )

    assert events == []


def test_legacy_incremental_is_rejected_before_mutation(monkeypatch):
    calls = []

    class FakeStorage:
        def __init__(self, *args):
            calls.append(("storage_open",))

        def close(self):
            calls.append(("storage_close",))

    monkeypatch.setattr(tree_run_workflow, "Storage", FakeStorage)

    with pytest.raises(ValueError, match="PreparedScopeExecution"):
        tree_run_workflow.run_incremental(
            catalog="scope",
            max_depth=1,
            max_pages=1,
            max_files=1,
        )

    assert calls == []


def test_governed_bootstrap_keeps_supplied_gateway_and_ignores_legacy_pacing(
    monkeypatch,
):
    targets = [_legacy_target("alpha", "browser", {"min_delay_seconds": 9})]
    governed_gateway = SimpleNamespace(close=lambda: None)
    observed = []

    class FakeTree:
        def __init__(self, **kwargs):
            self.acquisition_gateway = kwargs["acquisition_gateway"]
            self.document_processor = kwargs["document_processor"]
            self.pacing_config = {"governed": True}

        def __enter__(self):
            return self

        def close(self):
            pass

        def bootstrap_scope(self, scope, **kwargs):
            observed.append((self.acquisition_gateway, dict(self.pacing_config)))
            return _completed_tree_crawl(scope, scope.site_id + 30)

    monkeypatch.setattr(
        tree_bootstrap_workflow,
        "Storage",
        lambda *args: SimpleNamespace(
            begin_execution_transaction=lambda: None,
            commit_execution_transaction=lambda: None,
            close=lambda: None,
        ),
    )
    monkeypatch.setattr(tree_bootstrap_workflow, "TreeCrawler", FakeTree)
    monkeypatch.setattr(
        tree_bootstrap_workflow,
        "ensure_tree_site",
        lambda storage, target: SimpleNamespace(id=1),
    )
    monkeypatch.setattr(
        tree_bootstrap_workflow,
        "ensure_tree_scope",
        lambda storage, *, target, **kwargs: SimpleNamespace(
            id=1,
            site_id=1,
            is_initialized=False,
        ),
    )

    tree_bootstrap_workflow.run_bootstrap(
        catalog="scope",
        max_depth=1,
        max_pages=1,
        max_files=1,
        targets=targets,
        acquisition_gateway=governed_gateway,
        initial_outcome=_accepted_seed(targets[0].seed_url),
    )

    assert observed == [(governed_gateway, {"governed": True})]
