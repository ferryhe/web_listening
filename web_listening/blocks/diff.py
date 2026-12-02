import difflib
import hashlib
import re
from collections import Counter
from itertools import pairwise
from typing import List, Tuple
from urllib.parse import urldefrag, urljoin, urlparse, urlsplit

from web_listening.models import DirectoryEntry


HTML_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_HEADING_LEVELS = {f"h{level}": level for level in range(1, 7)}
_SEMANTIC_SECTIONS = ("main", "section", "article", "aside", "nav", "header", "footer", "li")
_HEADING_SECTIONS = (*_SEMANTIC_SECTIONS, "div")
_LABEL_LINE_BREAKS = (
    *_HEADING_LEVELS, *_HEADING_SECTIONS, "blockquote", "br", "dd", "dl", "dt",
    "figcaption", "figure", "hr", "ol", "p", "pre", "table", "td", "th", "tr", "ul",
)
_INLINE_PRESENTATION = re.compile(
    r"(?:^|;)\s*(display|visibility)\s*:\s*([\w-]+)\s*(!\s*important)?\s*(?=;|$)",
)


def _inline_presentation(style: str) -> dict[str, str]:
    declarations: dict[str, tuple[str, str]] = {}
    for name, value, important in _INLINE_PRESENTATION.findall(style.casefold()):
        previous = declarations.get(name)
        if previous is None or important or not previous[1]:
            declarations[name] = value, important
    return {name: value for name, (value, _) in declarations.items()}


def canonicalize_text_for_hash(content: str) -> str:
    """Normalize whitespace and blank lines before hashing."""
    text = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    normalized_lines = []
    blank_pending = False
    for line in lines:
        if not line:
            blank_pending = bool(normalized_lines)
            continue
        if blank_pending and normalized_lines:
            normalized_lines.append("")
        normalized_lines.append(line)
        blank_pending = False
    return "\n".join(normalized_lines).strip()


def compute_hash(content: str) -> str:
    return hashlib.sha256(canonicalize_text_for_hash(content).encode()).hexdigest()


def select_compare_artifact(
    *, fit_markdown: str = "", markdown: str = "", content_text: str = ""
) -> Tuple[str, str]:
    """Return the best comparison artifact and its source name."""
    if (fit_markdown or "").strip():
        return "fit_markdown", fit_markdown.strip()
    if (markdown or "").strip():
        return "markdown", markdown.strip()
    return "content_text", content_text


def select_compare_text(*, fit_markdown: str = "", markdown: str = "", content_text: str = "") -> str:
    """Pick the most agent-friendly representation available for comparisons."""
    _, content = select_compare_artifact(
        fit_markdown=fit_markdown,
        markdown=markdown,
        content_text=content_text,
    )
    return content


def compute_diff(old: str, new: str) -> Tuple[bool, str]:
    """Returns (has_changed, diff_snippet)."""
    if compute_hash(old) == compute_hash(new):
        return False, ""
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=3)
    snippet = "\n".join(list(diff)[:50])
    return True, snippet


def extract_links(html: str, base_url: str) -> List[str]:
    """Extract all absolute HTTP/HTTPS links from HTML."""
    links, _ = extract_page_links(html, base_url)
    return links


def _has_xml_prefix(sample: str) -> bool:
    return sample.startswith("<?xml") or any(
        marker in sample for marker in ("<rss", "<feed", "<urlset", "<sitemapindex")
    )


def html_document_base(parsed, observation_url: str) -> str:
    base = next(
        (tag for tag in parsed.find_all("base", href=True) if tag.find_parent("template") is None),
        None,
    )
    if base is None:
        return observation_url
    try:
        resolved = urljoin(observation_url, base["href"].strip())
        if urlsplit(resolved).scheme.lower() not in {"data", "javascript"}:
            return resolved
    except ValueError:
        pass
    return observation_url


def extract_page_links(
    html: str, base_url: str, *, include_directory_entries: bool = False,
    content_type: str = "",
    archive_directory: bool = False,
) -> tuple[list[str], list[DirectoryEntry] | None]:
    """Keep the URL view and, for comparable HTML, labeled anchors in heading context."""
    from bs4 import BeautifulSoup, NavigableString, Tag

    raw_prefix = (html or "").lstrip()
    sample = raw_prefix.removeprefix("\ufeff").lstrip()[:256].lower()
    media_type = content_type.partition(";")[0].lower().strip()
    compare_directory = include_directory_entries and (
        media_type in HTML_MEDIA_TYPES or not media_type and sample.startswith("<")
    )
    legacy_xml = _has_xml_prefix(raw_prefix[:256].lower())
    soup = BeautifulSoup(html, "xml" if legacy_xml else "lxml")

    def resolved_anchors(parsed, document_base):
        anchors = {}
        for tag in parsed.find_all("a", href=True):
            target_url = urljoin(document_base, tag["href"])
            if urlparse(target_url).scheme in ("http", "https"):
                anchors[id(tag)] = target_url
        return anchors

    anchors = None
    if legacy_xml:
        links = []
        for loc in soup.find_all("loc"):
            href = (loc.get_text(" ", strip=True) or "").strip()
            parsed = urlparse(href)
            if parsed.scheme in ("http", "https"):
                links.append(href)
        for tag in soup.find_all("link"):
            href = (tag.get("href") or tag.get_text(" ", strip=True) or "").strip()
            parsed = urlparse(href)
            if parsed.scheme in ("http", "https"):
                links.append(href)
        links = sorted(set(links))
    else:
        document_base = html_document_base(soup, base_url) if archive_directory else base_url
        anchors = resolved_anchors(soup, document_base)
        links = sorted(set(anchors.values()))
    if not compare_directory:
        return links, None

    directory_xml = legacy_xml or _has_xml_prefix(sample)
    if directory_xml:
        if not legacy_xml:
            soup = BeautifulSoup(html, "xml")
        root = soup.find()
        if root is None or root.name.lower() != "html":
            return links, None
        body = root.find("body") if archive_directory else None
        document_base = html_document_base(soup, base_url) if archive_directory else base_url
        anchors = resolved_anchors(body if body is not None else soup, document_base)
        if body is not None:
            links = sorted(set(anchors.values()))

    styled_tags = soup.select("[style]")
    styles = {id(tag): _inline_presentation(tag["style"]) for tag in styled_tags}
    hidden_tags = soup.select("[hidden], template, noscript, script, style")
    hidden_tags.extend(
        tag for tag in styled_tags if styles[id(tag)].get("display") == "none"
    )
    for tag in hidden_tags:
        tag.decompose()
    # Unlike display:none, inherited visibility can be overridden on a descendant.
    elements = soup.find_all(True)
    invisible = set()
    for tag in elements:
        visibility = styles.get(id(tag), {}).get("visibility")
        if visibility in {"hidden", "collapse"} or (
            visibility not in {"visible", "initial"} and id(tag.parent) in invisible
        ):
            invisible.add(id(tag))

    visible_nodes = set()
    for tag in reversed(elements):
        if id(tag) not in invisible or id(tag) in visible_nodes:
            visible_nodes.update((id(tag), id(tag.parent)))

    for tag in elements:
        if id(tag) in visible_nodes and tag.name in _LABEL_LINE_BREAKS:
            tag.insert_before(" ")
            tag.insert_after(" ")

    def visible_nodes_in(nodes):
        for node in nodes:
            if isinstance(node, Tag) and id(node) in visible_nodes:
                yield node
            elif (
                type(node) is NavigableString
                and id(node.parent) not in invisible
                and node.strip()
            ):
                yield node

    # Introductory headings can describe the next list. A list inside the same
    # container has a stronger, explicit relationship to its preceding heading.
    list_wrappers: dict[int, int] = {}
    standalone_wrappers = set()
    contained_lists_by_heading: dict[int, int] = {}
    for wrapper in soup.find_all("div"):
        children = list(visible_nodes_in(wrapper.children))
        headings = [
            child for child in children
            if isinstance(child, Tag) and child.name in _HEADING_LEVELS
        ]
        if not headings:
            continue
        for heading, listing in pairwise(children):
            if (
                isinstance(heading, Tag) and heading.name in _HEADING_LEVELS
                and isinstance(listing, Tag) and listing.name in {"ul", "ol"}
            ):
                contained_lists_by_heading[id(heading)] = id(listing)
        following = next(visible_nodes_in(wrapper.next_siblings), None)
        is_introduction = len(headings) == 1 and all(
            isinstance(child, Tag) and (child is headings[0] or child.name == "p")
            for child in children
        )
        if is_introduction and isinstance(following, Tag) and following.name in {"ul", "ol"}:
            list_wrappers[id(following)] = id(wrapper)
        elif len(children) == 1 and children[0].name in {"h1", "h2"}:
            standalone_wrappers.add(id(wrapper))
    paired_wrappers = set(list_wrappers.values())
    contained_lists = set(contained_lists_by_heading.values())

    def visible_label(tag, *, omit_links: bool = False) -> str:
        text = "".join(
            part for part in tag.strings
            if id(part.parent) not in invisible
            and (not omit_links or part.find_parent("a") is None)
        )
        return " ".join(text.split())

    visible_anchors = {}
    for tag in soup.find_all("a", href=True):
        if id(tag) not in anchors or not (label := visible_label(tag)):
            continue
        visible_anchors[id(tag)] = label

    parent_document = urldefrag(base_url).url

    def linked_directory_titles(heading) -> tuple[str, ...]:
        title_links = []
        local_title_links = []
        for link in heading.find_all("a", href=True):
            label = visible_anchors.get(id(link))
            if not label:
                continue
            target, fragment = urldefrag(anchors[id(link)])
            if not (link["href"].strip().startswith("#") or (fragment and target == parent_document)):
                title_links.append(link)
            elif label.strip("#¶§ "):
                local_title_links.append(link)
        eligible = title_links or local_title_links
        if not eligible:
            return ()
        parts = [
            (part.find_parent("a"), str(part))
            for part in heading.strings
            if id(part.parent) not in invisible
        ]
        choices = {
            " ".join("".join(part for owner, part in parts if owner is None or owner is link).split())
            for link in eligible
        }
        return tuple(sorted(choices - {""}))

    # A period follows the bounded visible link group in the same list item.
    periods_by_anchor = {}
    for item in soup.find_all("li"):
        children = list(visible_nodes_in(item.children))
        group = []
        after_break = False
        for index, node in enumerate(children):
            if id(node) in visible_anchors:
                group.append(id(node))
                after_break = False
            elif getattr(node, "name", None) == "br":
                after_break = True
            else:
                if (
                    group and after_break and getattr(node, "name", None) in {"b", "strong"}
                    and index + 1 < len(children)
                    and getattr(children[index + 1], "name", None) == "br"
                ):
                    period = visible_label(node)
                    periods_by_anchor.update((anchor_id, period) for anchor_id in group)
                group.clear()
                after_break = False

    location_headings: dict[int, list[tuple[int, tuple[str, ...], int | None]]] = {}
    identity_headings: dict[int, list[tuple[int, tuple[str, ...], int | None]]] = {}
    entries = Counter()
    for tag in soup.find_all(["a", *_HEADING_LEVELS]):
        if tag.name != "a" and tag.find_parent("a") is not None:
            continue
        text = visible_anchors.get(id(tag), "") if tag.name == "a" else visible_label(tag)
        if not text:
            continue
        sections = [
            parent
            for parent in tag.parents
            if parent.name in _HEADING_SECTIONS
            or id(parent) in list_wrappers
            or id(parent) in contained_lists
        ]
        if tag.name != "a":
            section = sections[0] if sections else soup
            if (section.name == "header" and len(sections) > 1) or id(section) in standalone_wrappers:
                section = sections[1] if len(sections) > 1 else soup
            local_title = section.name in {"li", "div"} and id(section) not in paired_wrappers
            heading_boundary = tag.parent if tag.parent.name == "header" else tag
            structural_parent = heading_boundary.parent
            direct_title = structural_parent.name in (*_SEMANTIC_SECTIONS, "body", "html", "[document]")
            level = _HEADING_LEVELS[tag.name]
            listing = contained_lists_by_heading.get(id(tag))
            # Independent heading text is reliable. A linked title can also name
            # an explicit directory list or a semantically marked section.
            identity_text = (
                visible_label(tag, omit_links=True) if direct_title or listing else ""
            )
            identity_titles = (identity_text,) if identity_text else ()
            if direct_title and not local_title or listing:
                following = next(visible_nodes_in(heading_boundary.next_siblings), None)
                precedes_list = getattr(following, "name", None) in {"ul", "ol"}
                region_title = level <= 2 and structural_parent.name in {
                    "main", "section", "body", "html", "[document]",
                }
                if listing or precedes_list or region_title:
                    identity_titles = linked_directory_titles(tag) or identity_titles
            heading_stacks = [(location_headings, (text,))]
            if direct_title:
                heading_stacks.append((identity_headings, identity_titles))
            for stack, labels in heading_stacks:
                headings = stack.setdefault(id(section), [])
                while headings and headings[-1][0] >= level:
                    headings.pop()
                headings.append((level, labels, id(tag) if local_title else None))
            if listing:
                identity_headings[listing] = [(level, identity_titles, None)]
        elif target_url := anchors.get(id(tag)):
            own_title = id(tag.find_parent(_HEADING_LEVELS.keys()))
            context_headings: list[tuple[int, tuple[str, ...], int | None]] = []
            reliable_headings = []
            for section in [soup, *reversed(sections)]:
                scope = list_wrappers.get(id(section), id(section))
                scoped_headings = location_headings.get(scope, [])
                if scoped_headings and scope in paired_wrappers:
                    context_headings = [
                        heading for heading in context_headings
                        if heading[0] < scoped_headings[0][0]
                    ]
                context_headings.extend(scoped_headings)
                reliable_headings.extend(identity_headings.get(id(section), []))
            heading_path = tuple(
                labels[0] for _, labels, title in context_headings
                if title != own_title or labels != (text,)
            )
            heading_choices = tuple(
                labels for _, labels, title in reliable_headings
                if labels and (title != own_title or labels != (text,))
            )
            identity_path = tuple(
                labels[0] for labels in heading_choices if len(labels) == 1
            )
            if not any(len(labels) > 1 for labels in heading_choices):
                heading_choices = ()
            relative_xhtml_href = False
            if legacy_xml:
                raw_href = tag["href"]
                href = urlsplit(raw_href)
                relative_xhtml_href = (
                    not href.scheme and not href.netloc and "://" not in raw_href
                )
            entries[
                target_url, text, heading_path, identity_path, heading_choices,
                periods_by_anchor.get(id(tag), ""),
                relative_xhtml_href,
            ] += 1

    return links, [
        DirectoryEntry(
            target_url=url, anchor_text=text, heading_path=list(heading_path),
            context_text=context, identity_heading_path=list(identity_path), occurrences=count,
            identity_heading_choices=[list(choices) for choices in heading_choices],
            relative_xhtml_href=relative,
        )
        for (
            url, text, heading_path, identity_path, heading_choices, context, relative
        ), count in sorted(entries.items())
    ]


def find_new_links(old_links: List[str], new_links: List[str]) -> List[str]:
    return [lnk for lnk in new_links if lnk not in old_links]


def find_document_links(links: List[str]) -> List[str]:
    """Filter links that point to documents (PDF, DOCX, XLSX, etc.)."""
    DOC_EXTENSIONS = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt"}
    result = []
    for link in links:
        path = urlparse(link).path.lower()
        if any(path.endswith(ext) for ext in DOC_EXTENSIONS):
            result.append(link)
    return result
