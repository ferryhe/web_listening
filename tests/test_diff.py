from web_listening.blocks.diff import (
    canonicalize_text_for_hash,
    compute_hash,
    compute_diff,
    extract_links,
    extract_page_links,
    find_new_links,
    find_document_links,
    select_compare_artifact,
    select_compare_text,
)


def test_compute_hash_same_content():
    assert compute_hash("hello") == compute_hash("hello")


def test_compute_hash_different_content():
    assert compute_hash("hello") != compute_hash("world")


def test_compute_hash_ignores_whitespace_only_differences():
    left = "Hello   world\n\nLine two"
    right = "Hello world\r\n\r\n\r\nLine two   "
    assert compute_hash(left) == compute_hash(right)


def test_canonicalize_text_for_hash_collapses_blank_lines():
    text = "A\n\n\nB\n   \nC"
    assert canonicalize_text_for_hash(text) == "A\n\nB\n\nC"


def test_compute_diff_no_change():
    changed, snippet = compute_diff("hello", "hello")
    assert changed is False
    assert snippet == ""


def test_compute_diff_with_change():
    changed, snippet = compute_diff("old content", "new content")
    assert changed is True
    assert len(snippet) > 0


def test_select_compare_text_prefers_fit_markdown():
    selected = select_compare_text(
        fit_markdown="# Fit",
        markdown="# Markdown",
        content_text="plain text",
    )
    assert selected == "# Fit"


def test_select_compare_text_falls_back_to_content_text():
    selected = select_compare_text(
        fit_markdown="",
        markdown="",
        content_text="plain text",
    )
    assert selected == "plain text"


def test_select_compare_artifact_returns_source_name():
    source, selected = select_compare_artifact(
        fit_markdown="",
        markdown="# Markdown",
        content_text="plain text",
    )
    assert source == "markdown"
    assert selected == "# Markdown"


def test_extract_links_basic():
    html = '<html><body><a href="https://example.com/page">Link</a></body></html>'
    links = extract_links(html, "https://example.com")
    assert "https://example.com/page" in links


def test_extract_links_relative():
    html = '<html><body><a href="/about">About</a></body></html>'
    links = extract_links(html, "https://example.com")
    assert "https://example.com/about" in links


def test_extract_links_filters_non_http():
    html = '<html><body><a href="mailto:test@example.com">Email</a><a href="https://ok.com">OK</a></body></html>'
    links = extract_links(html, "https://example.com")
    assert all(link.startswith("http") for link in links)


def test_extract_links_from_sitemap_xml():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset>
      <url><loc>https://example.com/a</loc></url>
      <url><loc>https://example.com/b</loc></url>
    </urlset>
    """
    links = extract_links(xml, "https://example.com")
    assert links == ["https://example.com/a", "https://example.com/b"]


def test_extract_links_from_rss_xml():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item><title>One</title><link>https://example.com/one</link></item>
        <item><title>Two</title><link>https://example.com/two</link></item>
      </channel>
    </rss>
    """
    links = extract_links(xml, "https://example.com")
    assert links == ["https://example.com/one", "https://example.com/two"]


def test_extract_links_from_atom_and_sitemap_index_keep_the_xml_view():
    url = "https://example.com"
    atom = f'''<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
      <entry><link href="{url}/atom"/></entry></feed>'''
    sitemap = f'''<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>{url}/sitemap.xml</loc></sitemap></sitemapindex>'''
    for archive_directory in (False, True):
        assert extract_page_links(
            atom, url, include_directory_entries=True, archive_directory=archive_directory,
        ) == ([f"{url}/atom"], None)
        assert extract_page_links(
            sitemap, url, include_directory_entries=True, archive_directory=archive_directory,
        ) == ([f"{url}/sitemap.xml"], None)


def test_directory_leading_text_requires_a_captured_html_media_type():
    url = "https://example.com"
    html = 'Research directory <a href="/report">Report</a>'
    assert extract_page_links(html, url, include_directory_entries=True) == ([f"{url}/report"], None)
    links, entries = extract_page_links(
        html, url, include_directory_entries=True, content_type="text/html; charset=UTF-8"
    )
    assert links == [f"{url}/report"]
    entry, = entries
    assert entry.anchor_text == "Report"


def test_directory_evidence_uses_visible_html_labels_without_changing_url_links():
    url = "https://example.com"
    html = """
    <main><h2>Period</h2><h3 hidden>Hidden heading</h3>
      <a href="/report">Chinese<br> summary <em hidden>hidden text</em></a>
      <a href="/report">Chinese summary</a>
      <template><a href="/template">Template link</a></template>
      <a href="/hidden" hidden>Hidden link</a>
      <a href="/image"><img src="/cover.jpg" alt="cover"></a>
    </main>"""
    links, entries = extract_page_links(html, url, include_directory_entries=True)
    assert links == extract_links(html, url)
    assert links == [f"{url}/{name}" for name in ("hidden", "image", "report", "template")]
    entry, = entries
    assert entry.target_url == f"{url}/report"
    assert entry.anchor_text == "Chinese summary"
    assert entry.heading_path == ["Period"]

    xml = f"<rss><channel><link>{url}</link></channel></rss>"
    assert extract_page_links(xml, url, include_directory_entries=True) == ([url], None)
    assert extract_page_links("<p>No entries</p>", url, include_directory_entries=True) == ([], [])


def test_section_header_applies_to_sibling_directory_links():
    html = """
    <header><h1>Site</h1></header>
    <main><h1>Directory</h1>
      <section><header><h2>June</h2></header><p><a href="/bulletin">Bulletin</a></p></section>
      <section><header><h2>July</h2></header><p><a href="/bulletin">Bulletin</a></p></section>
    </main>"""
    _, entries = extract_page_links(
        html, "https://example.com", include_directory_entries=True
    )
    assert {tuple(entry.heading_path) for entry in entries} == {
        ("Directory", "June"),
        ("Directory", "July"),
    }


def test_period_inside_a_heading_only_wrapper_applies_to_following_cards():
    html = """
    <main><h1>Reports</h1><div><h2>June <a href="#june">#</a></h2></div>
      <div><h3>Card title</h3><a href="/card">Read</a></div>
      <p><a href="/bulletin">Bulletin</a></p>
    </main>"""
    _, entries = extract_page_links(
        html, "https://example.com", include_directory_entries=True
    )
    assert {entry.anchor_text: entry.heading_path for entry in entries} == {
        "#": ["Reports", "June #"],
        "Read": ["Reports", "June #", "Card title"],
        "Bulletin": ["Reports", "June #"],
    }


def test_wrapped_heading_applies_only_to_its_adjacent_directory_list():
    html = """
    <main><h2>Research</h2><div><h3>July</h3><p>Introduction</p></div>
      <ol><li><a href="/report">Report</a></li></ol>
      <p><a href="/help">Help</a></p>
    </main>"""
    _, entries = extract_page_links(
        html, "https://example.com", include_directory_entries=True
    )
    assert {entry.anchor_text: entry.heading_path for entry in entries} == {
        "Report": ["Research", "July"], "Help": ["Research"],
    }


def test_inline_display_none_does_not_change_visible_directory_labels():
    url = "https://example.com"
    html = """
    <main><h2>Directory</h2>
      <a href="/report">Report<span style="color: blue; DISPLAY : none !important;">note</span></a>
      <a href="/hidden" style="display: none;">Unlisted</a>
      <a href="/visible" style="display:none; display:inline">Visible</a>
    </main>"""
    links, entries = extract_page_links(html, url, include_directory_entries=True)
    assert links == extract_links(html, url) == [
        f"{url}/{path}" for path in ("hidden", "report", "visible")
    ]
    assert [entry.anchor_text for entry in entries] == ["Report", "Visible"]


def test_inline_visibility_is_inherited_and_can_be_overridden():
    url = "https://example.com"
    html = """
    <main>
      <div style="visibility:hidden">
        <a href="/inherited">Hidden</a>
        <a href="/override">Hidden <span style="visibility:visible">Revealed</span></a>
      </div>
      <a href="/unchanged">Report<span style="visibility:hidden!important; visibility:visible">note</span></a>
    </main>"""
    links, entries = extract_page_links(html, url, include_directory_entries=True)
    assert links == [f"{url}/{path}" for path in ("inherited", "override", "unchanged")]
    assert {entry.anchor_text for entry in entries} == {"Revealed", "Report"}


def test_a_visible_descendant_is_evidence_between_a_heading_and_list():
    html = """
    <main><h2>Reports</h2>
      <div><h3>July</h3><p>Introduction</p></div>
      <div style="visibility:hidden"><a href="/notice" style="visibility:visible">Notice</a></div>
      <ul><li><a href="/bulletin">Bulletin</a></li></ul>
    </main>"""
    _, entries = extract_page_links(
        html, "https://example.com", include_directory_entries=True
    )
    assert {entry.anchor_text: entry.heading_path for entry in entries} == {
        "Bulletin": ["Reports"], "Notice": ["Reports"],
    }


def test_visible_list_period_applies_to_a_contiguous_group_after_a_body_boundary():
    html = """
    <ul><li>
      <a href="/unrelated">Unrelated</a>
      <p>Separate text.</p>
      <a href="/bulletin">Bulletin</a>
      <a href="/bulletin">Chinese summary</a><br><b>July 2025</b><br>
      Example synopsis.
    </li></ul>"""
    _, entries = extract_page_links(
        html, "https://example.com", include_directory_entries=True
    )
    assert {entry.anchor_text: entry.context_text for entry in entries} == {
        "Unrelated": "", "Bulletin": "July 2025", "Chinese summary": "July 2025",
    }


def test_visible_list_period_does_not_cross_body_text_between_same_target_links():
    html = """
    <ul><li>
      <a href="/bulletin">Earlier reference</a><br>
      <p>Different visible body text.</p>
      <a href="/bulletin">Bulletin</a><br><b>July 2025</b><br>
      Example synopsis.
    </li></ul>"""
    _, entries = extract_page_links(
        html, "https://example.com", include_directory_entries=True
    )
    assert {entry.anchor_text: entry.context_text for entry in entries} == {
        "Earlier reference": "", "Bulletin": "July 2025",
    }


def test_find_new_links():
    old = ["https://a.com", "https://b.com"]
    new = ["https://a.com", "https://b.com", "https://c.com"]
    assert find_new_links(old, new) == ["https://c.com"]


def test_find_new_links_no_new():
    old = ["https://a.com"]
    new = ["https://a.com"]
    assert find_new_links(old, new) == []


def test_find_document_links():
    links = [
        "https://example.com/report.pdf",
        "https://example.com/data.xlsx",
        "https://example.com/page.html",
        "https://example.com/doc.docx",
    ]
    docs = find_document_links(links)
    assert "https://example.com/report.pdf" in docs
    assert "https://example.com/data.xlsx" in docs
    assert "https://example.com/doc.docx" in docs
    assert "https://example.com/page.html" not in docs


def test_find_document_links_empty():
    assert find_document_links([]) == []



def test_archive_directory_uses_first_document_base_for_html_and_xhtml():
    url = "https://example.com/research/directory/"
    source = (
        '<html><head><base href="/archive/"/><base href="/ignored/"/></head>'
        '<body><main><h1>Reports</h1><a href="reports/new">New report</a></main></body></html>'
    )
    for prefix, media_type in (("", "text/html"), ('<?xml version="1.0"?>', "application/xhtml+xml")):
        links, entries = extract_page_links(
            prefix + source, url, include_directory_entries=True, content_type=media_type, archive_directory=True,
        )
        assert links == ["https://example.com/archive/reports/new"]
        assert [entry.target_url for entry in entries] == links
    links, entries = extract_page_links(source, url, include_directory_entries=True, content_type="text/html")
    assert links == [f"{url}reports/new"]
    assert [entry.target_url for entry in entries] == links
