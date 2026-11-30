#!/usr/bin/env python3
"""Inject Open Graph and Twitter Card link preview metadata into HTML pages.

Image selection rules:
    - Top-level pages and all non-article/non-blog pages (including index pages
      like index.html, about.html, projects.html, melee/index.html,
      blog/index.html, etc.) always use the default site preview image
      (https://planetbanatt.net/images/link_preview.png), even if the page
      contains images.
    - Individual posts in articles/ and blog/ (excluding index.html) use the
      first content image on the page, falling back to the default preview
      image when no suitable image is present.
    - Any org-mode source file can override the preview image explicitly with:
          #+OG_IMAGE: ../images/custom.png
      or an absolute URL:
          #+OG_IMAGE: https://planetbanatt.net/images/custom.png

Usage:
    python3 scripts/inject_link_previews.py [--dry-run] [--verbose] [HTML_FILE ...]
"""

import argparse
import html
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
ORG_ROOT = REPO_ROOT / "org"

SITE_URL = "https://planetbanatt.net"
SITE_NAME = "Planet Banatt"
DEFAULT_IMAGE_URL = f"{SITE_URL}/images/link_preview.png"

FIRST_IMAGE_DIRS = {"articles", "blog"}
UNSUPPORTED_IMAGE_EXTS = {".svg", ".ico"}

BEGIN_MARKER = "<!-- BEGIN LINK PREVIEW META -->"
END_MARKER = "<!-- END LINK PREVIEW META -->"

MARKER_BLOCK_RE = re.compile(
    r"\n?[ \t]*"
    + re.escape(BEGIN_MARKER)
    + r".*?"
    + re.escape(END_MARKER)
    + r"[ \t]*\n?",
    re.S,
)
TITLE_TAG_RE = re.compile(r"(<title\b[^>]*>)(.*?)(</title>)", re.I | re.S)
HEAD_OPEN_RE = re.compile(r"<head\b[^>]*>", re.I)
HEAD_CLOSE_RE = re.compile(r"</head>", re.I)
META_DESCRIPTION_RE = re.compile(
    r"""<meta\b[^>]*\bname\s*=\s*["']description["'][^>]*\bcontent\s*=\s*["']([^"']*)["'][^>]*>"""
    r"""|<meta\b[^>]*\bcontent\s*=\s*["']([^"']*)["'][^>]*\bname\s*=\s*["']description["'][^>]*>""",
    re.I | re.S,
)
ORG_OG_IMAGE_RE = re.compile(r"^#\+OG_IMAGE:\s*(.+)$", re.M | re.I)

INVISIBLE_CHARS_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\ufeff]+")
DRAFT_META_RE = re.compile(r"^Draft:\s*v[\d.]+\s*\|", re.I)
HTML_SNIPPET_RE = re.compile(r"^<[a-z!/]", re.I)
MAX_DESCRIPTION_LEN = 180
MIN_SINGLE_PARA_LEN = 70

VOID_ELEMENTS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
SKIP_TAGS = {"script", "style", "nav", "header", "footer", "figcaption", "noscript", "pre"}
SKIP_IDS = {"preamble", "postamble", "table-of-contents"}
HARD_BREAK_TAGS = {"ul", "ol", "table", "form"}
SOFT_BREAK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "hr"}


class ContentExtractor(HTMLParser):
    """Extract first heading, opening paragraphs, and first content image."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.has_content_div = False
        self.content_depth = None
        self.skip_depth = None
        self.sup_depth = None

        self.in_h1 = False
        self.h1_chunks = []
        self.first_h1 = ""

        self.in_p = False
        self.p_chunks = []
        self.intro_paragraphs = []
        self.intro_closed = False

        self.first_image = None
        self.in_body = False

    def _in_active_region(self):
        if self.skip_depth is not None:
            return False
        if self.content_depth is not None:
            return True
        return self.in_body and not self.has_content_div

    def handle_starttag(self, tag, attrs):
        tag_lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        is_void = tag_lower in VOID_ELEMENTS

        if not is_void:
            self.stack.append(tag_lower)
        depth = len(self.stack)

        if tag_lower == "body":
            self.in_body = True

        element_id = attr_map.get("id", "").strip().lower()
        if self.content_depth is None and tag_lower == "div" and element_id == "content":
            self.has_content_div = True
            self.content_depth = depth
            self.first_h1 = ""
            self.intro_paragraphs = []
            self.intro_closed = False
            self.first_image = None

        if self.skip_depth is None and (tag_lower in SKIP_TAGS or element_id in SKIP_IDS):
            if not is_void:
                self.skip_depth = depth
            return

        if not self._in_active_region():
            return

        if tag_lower == "sup" and not is_void and self.sup_depth is None:
            self.sup_depth = depth
            return

        if tag_lower == "img" and self.first_image is None:
            src = attr_map.get("src", "").strip()
            if src and not src.lower().startswith("data:"):
                parsed_path = urlsplit(src).path.lower()
                if not any(parsed_path.endswith(ext) for ext in UNSUPPORTED_IMAGE_EXTS):
                    self.first_image = src

        if tag_lower == "h1" and not self.first_h1 and not is_void:
            self.in_h1 = True
            self.h1_chunks = []

        if tag_lower in HARD_BREAK_TAGS and self.intro_paragraphs:
            self.intro_closed = True
        elif (
            tag_lower in SOFT_BREAK_TAGS
            and self.intro_paragraphs
            and sum(len(para) for para in self.intro_paragraphs) >= MIN_SINGLE_PARA_LEN
        ):
            self.intro_closed = True

        if tag_lower == "p" and not self.intro_closed and not is_void:
            self.in_p = True
            self.p_chunks = []

    def handle_endtag(self, tag):
        tag_lower = tag.lower()
        if tag_lower in VOID_ELEMENTS:
            return

        if tag_lower == "h1" and self.in_h1:
            text = normalize_whitespace("".join(self.h1_chunks))
            if text:
                self.first_h1 = text
            self.in_h1 = False
            self.h1_chunks = []

        if tag_lower == "p" and self.in_p:
            text = normalize_whitespace("".join(self.p_chunks))
            if text and not DRAFT_META_RE.match(text) and not HTML_SNIPPET_RE.match(text):
                self.intro_paragraphs.append(text)
            self.in_p = False
            self.p_chunks = []

        if tag_lower in self.stack:
            while self.stack:
                current = self.stack.pop()
                if current == tag_lower:
                    break
        new_depth = len(self.stack)

        if self.sup_depth is not None and new_depth < self.sup_depth:
            self.sup_depth = None
        if self.skip_depth is not None and new_depth < self.skip_depth:
            self.skip_depth = None
        if self.content_depth is not None and new_depth < self.content_depth:
            self.content_depth = None
        if tag_lower == "body":
            self.in_body = False

    def handle_data(self, data):
        if not self._in_active_region() or self.sup_depth is not None:
            return
        if self.in_h1:
            self.h1_chunks.append(data)
        if self.in_p:
            self.p_chunks.append(data)


def normalize_whitespace(text):
    cleaned = INVISIBLE_CHARS_RE.sub("", text)
    return " ".join(cleaned.split()).strip()


def truncate_text(text, max_len=MAX_DESCRIPTION_LEN):
    if len(text) <= max_len:
        return text
    cutoff = text.rfind(" ", 0, max_len - 1)
    if cutoff < max_len // 2:
        cutoff = max_len - 1
    trimmed = text[:cutoff].rstrip(" ,;:-")
    return trimmed + "…"


def canonical_url(rel_path):
    posix = rel_path.as_posix()
    if posix == "index.html":
        return f"{SITE_URL}/"
    if posix.endswith("/index.html"):
        return f"{SITE_URL}/{posix[:-len('index.html')]}"
    return f"{SITE_URL}/{posix}"


def is_post_page(rel_path):
    return (
        len(rel_path.parts) >= 2
        and rel_path.parts[0] in FIRST_IMAGE_DIRS
        and rel_path.name != "index.html"
    )


def resolve_image_url(page_url, src):
    resolved = urljoin(page_url, src)
    parts = urlsplit(resolved)
    encoded_path = quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
    return urlunsplit((parts.scheme, parts.netloc, encoded_path, parts.query, ""))


def find_org_image_override(rel_path):
    org_path = ORG_ROOT / rel_path.with_suffix(".org")
    if not org_path.is_file():
        return None
    try:
        text = org_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = ORG_OG_IMAGE_RE.search(text)
    if not match:
        return None
    return match.group(1).strip()


def title_from_filename(rel_path):
    stem = rel_path.stem
    if stem == "index" and len(rel_path.parts) >= 2:
        stem = rel_path.parent.name
    words = re.split(r"[-_]+", stem)
    return " ".join(word.upper() if word.lower() == "ssbmrank" else word.capitalize() for word in words if word)


def build_description(paragraphs):
    if not paragraphs:
        return ""
    combined = paragraphs[0]
    for para in paragraphs[1:]:
        if len(combined) >= MIN_SINGLE_PARA_LEN:
            break
        combined = f"{combined} {para}"
    return truncate_text(combined, MAX_DESCRIPTION_LEN)


def extract_page_metadata(html_path, stripped_html):
    rel_path = html_path.relative_to(REPO_ROOT)
    page_url = canonical_url(rel_path)
    post_page = is_post_page(rel_path)

    extractor = ContentExtractor()
    extractor.feed(stripped_html)
    extractor.close()

    title_match = TITLE_TAG_RE.search(stripped_html)
    raw_title = html.unescape(title_match.group(2)) if title_match else ""
    title = normalize_whitespace(raw_title)
    if not title:
        title = extractor.first_h1 or title_from_filename(rel_path) or SITE_NAME

    existing_desc_match = META_DESCRIPTION_RE.search(stripped_html)
    has_existing_desc = existing_desc_match is not None
    if has_existing_desc:
        raw_desc = existing_desc_match.group(1) or existing_desc_match.group(2) or ""
        description = normalize_whitespace(html.unescape(raw_desc))
    else:
        description = build_description(extractor.intro_paragraphs)

    org_override = find_org_image_override(rel_path)
    if org_override:
        image_url = resolve_image_url(page_url, org_override)
    elif post_page and extractor.first_image:
        image_url = resolve_image_url(page_url, extractor.first_image)
    else:
        image_url = DEFAULT_IMAGE_URL

    return {
        "title": title,
        "description": description,
        "has_existing_desc": has_existing_desc,
        "og_type": "article" if post_page else "website",
        "url": page_url,
        "image": image_url,
    }


def render_meta_block(meta):
    def esc(value):
        return html.escape(value, quote=True)

    lines = [BEGIN_MARKER]
    if meta["description"] and not meta["has_existing_desc"]:
        lines.append(f'<meta name="description" content="{esc(meta["description"])}" />')
    lines.append(f'<meta property="og:title" content="{esc(meta["title"])}" />')
    if meta["description"]:
        lines.append(f'<meta property="og:description" content="{esc(meta["description"])}" />')
    lines.append(f'<meta property="og:type" content="{esc(meta["og_type"])}" />')
    lines.append(f'<meta property="og:url" content="{esc(meta["url"])}" />')
    lines.append(f'<meta property="og:site_name" content="{esc(SITE_NAME)}" />')
    lines.append(f'<meta property="og:image" content="{esc(meta["image"])}" />')
    lines.append('<meta name="twitter:card" content="summary_large_image" />')
    lines.append(f'<meta name="twitter:title" content="{esc(meta["title"])}" />')
    if meta["description"]:
        lines.append(f'<meta name="twitter:description" content="{esc(meta["description"])}" />')
    lines.append(f'<meta name="twitter:image" content="{esc(meta["image"])}" />')
    lines.append(END_MARKER)
    return "\n".join(lines)


def inject_meta_block(original_html, meta_block):
    if BEGIN_MARKER in original_html and END_MARKER in original_html:
        return MARKER_BLOCK_RE.sub(lambda _: "\n" + meta_block + "\n", original_html, count=1)

    title_match = TITLE_TAG_RE.search(original_html)
    if title_match:
        insert_pos = title_match.end()
        return original_html[:insert_pos] + "\n" + meta_block + original_html[insert_pos:]

    head_open = HEAD_OPEN_RE.search(original_html)
    if head_open:
        insert_pos = head_open.end()
        return original_html[:insert_pos] + "\n" + meta_block + original_html[insert_pos:]

    head_close = HEAD_CLOSE_RE.search(original_html)
    if head_close:
        insert_pos = head_close.start()
        return original_html[:insert_pos] + meta_block + "\n" + original_html[insert_pos:]

    return original_html


def iter_html_files(target_files=None):
    if target_files:
        for raw_path in target_files:
            path = Path(raw_path).resolve()
            if not path.is_file() or path.suffix.lower() != ".html":
                continue
            try:
                rel = path.relative_to(REPO_ROOT)
            except ValueError:
                continue
            if any(part.startswith(".") for part in rel.parts) or rel.parts[0] == "org":
                continue
            yield path
        return

    for path in sorted(REPO_ROOT.rglob("*.html")):
        rel = path.relative_to(REPO_ROOT)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if rel.parts[0] == "org":
            continue
        yield path


def process_site(dry_run=False, verbose=False, target_files=None):
    updated = 0
    unchanged = 0
    skipped = 0
    default_img_count = 0
    custom_img_count = 0

    for html_path in iter_html_files(target_files):
        rel_path = html_path.relative_to(REPO_ROOT)
        original = html_path.read_text(encoding="utf-8", errors="ignore")
        if not HEAD_CLOSE_RE.search(original):
            skipped += 1
            if verbose:
                print(f"SKIP (no <head>): {rel_path}")
            continue

        stripped = MARKER_BLOCK_RE.sub("\n", original)
        meta = extract_page_metadata(html_path, stripped)
        meta_block = render_meta_block(meta)
        result = inject_meta_block(original, meta_block)

        if meta["image"] == DEFAULT_IMAGE_URL:
            default_img_count += 1
        else:
            custom_img_count += 1

        if verbose:
            img_label = "default" if meta["image"] == DEFAULT_IMAGE_URL else meta["image"]
            print(f"{rel_path}\n  title: {meta['title']}\n  desc:  {meta['description']}\n  image: {img_label}")

        if result != original:
            updated += 1
            if not dry_run:
                html_path.write_text(result, encoding="utf-8")
        else:
            unchanged += 1

    action = "Would update" if dry_run else "Updated"
    print(
        f"{action} {updated} HTML file(s) ({unchanged} unchanged, {skipped} skipped; "
        f"{custom_img_count} using post image, {default_img_count} using default image)."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files.")
    parser.add_argument("--verbose", action="store_true", help="Print extracted metadata for each page.")
    parser.add_argument("files", nargs="*", help="Optional HTML file(s) to update instead of scanning the whole repo.")
    args = parser.parse_args()
    process_site(dry_run=args.dry_run, verbose=args.verbose, target_files=args.files)


if __name__ == "__main__":
    main()
