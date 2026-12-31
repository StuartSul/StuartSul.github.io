import argparse
import hashlib
import html
import json
import posixpath
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from functools import partial
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.rules_core import StateCore

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "dist"
STAGING_DIR = ROOT / "dist.tmp"
STATIC_FILES = ["CNAME", "manifest.json", "robots.txt", "sitemap.xml"]
MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
TYPOGRAPHIC_SYMBOLS = {"---": "—", "--": "–", "...": "…"}
BLOCK_TAGS = ("html head title base link meta style body article section nav aside h1 h2 h3 h4 h5 h6 hgroup header footer address p hr "
              "blockquote ol ul li dl dt dd figure figcaption main div table caption colgroup col tbody thead tfoot tr td th").split()
PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
CODE_BLOCKS = re.compile(r"(<pre\b.*?</pre>)", re.S)
PREVIEW_LOCK = threading.Lock()
PREVIEW_VERSION_URL = "/__version"
PREVIEW_STARTED = str(time.time_ns())
RELOAD_SCRIPT = """<script>
async function checkForEdits() {
    try {
        const response = await fetch("%s");
        if (response.ok && await response.text() !== "%s") {
            location.reload();
            return;
        }
    } catch {}
    setTimeout(checkForEdits, 500);
}
setTimeout(checkForEdits, 500);
</script>"""


class BuildError(Exception):
    pass


def replace_typographic_symbols(state: StateCore) -> None:
    for block in state.tokens:
        if block.type != "inline":
            continue
        in_autolink = False
        for token in block.children:
            if token.type == "text" and "<!--" in token.content:
                raise BuildError(f"{state.env['name']}: unclosed HTML comment {token.content[token.content.index('<!--'):][:40]!r}")
            if token.type in ("link_open", "link_close") and token.markup == "autolink":
                in_autolink = token.type == "link_open"
            if token.type == "text" and not in_autolink:
                token.content = re.sub(r"---|--|\.\.\.", lambda match: TYPOGRAPHIC_SYMBOLS[match.group()], token.content)


# markdown-it's own "replacements" rule is left off because it also turns "(c)" and "(r)" into © and ®.
markdown = MarkdownIt("commonmark", {"typographer": True}).enable(["smartquotes", "table", "strikethrough"])
markdown.core.ruler.before("smartquotes", "typographic_symbols", replace_typographic_symbols)


def strip_comments(source: str, name: str) -> str:
    for comment in re.findall(r"<!--(.*?)-->", source, re.S):
        if "<!--" in comment:
            raise BuildError(f"{name}: nested HTML comment <!-- {comment.strip()[:40]}")
    stripped = re.sub(r"<!--.*?-->", "", source, flags=re.S)
    if "<!--" in stripped:
        raise BuildError(f"{name}: unclosed HTML comment {stripped[stripped.index('<!--'):][:40]!r}")
    return stripped


def render_markdown(source: str, name: str) -> str:
    tokens = markdown.parse(source, {"name": name})
    heading_counts = {}
    for index, token in enumerate(tokens):
        for node in [token, *(token.children or [])]:
            if node.type in ("html_block", "html_inline"):
                node.content = strip_comments(node.content, name)
            elif node.type in ("s_open", "s_close"):
                node.tag = "del"
            elif node.type == "link_open" and node.attrGet("href").startswith("http"):
                node.attrSet("target", "_blank")
        if token.type == "heading_open":
            heading_text = "".join(child.content for child in tokens[index + 1].children if child.type in ("text", "code_inline", "image"))
            slug = re.sub(r"[^\w \t-]", "", heading_text.lower()).replace(" ", "-").replace("\t", "-")
            count = heading_counts.get(slug, 0)
            heading_counts[slug] = count + 1
            token.attrSet("id", f"{slug}-{count}" if count else slug)
    return markdown.renderer.render(tokens, markdown.options, {})


def fill_template(template: str, values: dict[str, str], name: str) -> str:
    leftover = re.search(r"\{\{.*?\}\}|\{%.*?%\}", PLACEHOLDER.sub("", template))
    if leftover:
        raise BuildError(f"{name}: invalid placeholder {leftover.group()}")
    missing = [key for key in PLACEHOLDER.findall(template) if key not in values]
    if missing:
        raise BuildError(f"{name}: unknown placeholder {{{{ {missing[0]} }}}}")
    return PLACEHOLDER.sub(lambda match: values[match.group(1)], template)


def compress_html(source: str) -> str:
    # Keeps the spacing of inline-block elements, such as the social icons, the same as the original Jekyll build.
    parts = CODE_BLOCKS.split(source)
    for index in range(0, len(parts), 2):
        part = re.sub(r"[ \t\n\r\f\v]+", " ", parts[index]).strip(" ")
        for tag in BLOCK_TAGS:
            part = part.replace(f" <{tag}", f"<{tag}").replace(f" </{tag}>", f"</{tag}>").replace(f"</{tag}> ", f"</{tag}>")
        parts[index] = part
    return "".join(parts) + "\n"


def render_pages() -> dict[str, str]:
    layout = strip_comments((ROOT / "layout.html").read_text(encoding="utf-8"), "layout.html")
    now = datetime.now(timezone.utc)
    pages = {}
    for path in sorted((ROOT / "pages").iterdir()):
        if path.name.startswith("."):
            continue
        name = f"pages/{path.name}"
        if path.suffix not in (".md", ".html"):
            raise BuildError(f"{name}: expected a .md or .html file")
        output = f"{path.stem}.html"
        if output in pages:
            raise BuildError(f"{name}: another page already uses /{output}")
        source = path.read_text(encoding="utf-8")
        content = render_markdown(source, name) if path.suffix == ".md" else strip_comments(source, name)
        if not content.strip():
            raise BuildError(f"{name}: page is empty")
        page = fill_template(layout, {
            "url": "/" if output == "index.html" else f"/{output}",
            "content": content,
            "updated": f"{MONTH_NAMES[now.month - 1]} {now.year}",
            "year": str(now.year),
        }, "layout.html")
        pages[output] = compress_html(page)
    return pages


class LinkCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if attributes.get("id"):
            self.ids.add(attributes["id"])
        for key in ("href", "src", "xlink:href"):
            if attributes.get(key):
                self.links.append(attributes[key])
        if tag == "meta" and attributes.get("property") == "og:image":
            self.links.append(attributes.get("content", ""))


def resolve_url(path: str, files: set[str]) -> str | None:
    # Same lookup order as GitHub Pages, where /404 serves 404.html.
    path = path.lstrip("/")
    candidates = [path, f"{path}.html"] if path and not path.endswith("/") else []
    candidates.append(posixpath.join(path, "index.html"))
    return next((candidate for candidate in candidates if candidate in files), None)


def check_site(site: Path) -> None:
    files = {path.relative_to(site).as_posix() for path in site.rglob("*") if path.is_file()}
    for required in ["index.html", "404.html", *STATIC_FILES]:
        if required not in files:
            raise BuildError(f"missing required file {required}")
    domain = (site / "CNAME").read_text(encoding="utf-8").strip()

    links = {}
    ids = {}
    for name in sorted(files):
        if name.endswith(".html"):
            collector = LinkCollector()
            collector.feed((site / name).read_text(encoding="utf-8"))
            links[name] = collector.links
            ids[name] = collector.ids
        elif name.endswith(".css"):
            links[name] = re.findall(r"""url\(\s*["']?([^"')]+)["']?\s*\)""", (site / name).read_text(encoding="utf-8"))
    try:
        links["manifest.json"] = [icon["src"] for icon in json.loads((site / "manifest.json").read_text(encoding="utf-8"))["icons"]]
    except (ValueError, KeyError, TypeError) as error:
        raise BuildError(f"manifest.json: {error}") from error
    links["sitemap.xml"] = re.findall(r"<loc>(.*?)</loc>", strip_comments((site / "sitemap.xml").read_text(encoding="utf-8"), "sitemap.xml"))

    errors = []
    for name, targets in links.items():
        for target in targets:
            link = urlsplit(target)
            if link.scheme or link.netloc:
                if link.netloc not in (domain, f"www.{domain}"):
                    continue
                path = unquote(link.path) or "/"
            elif link.path:
                path = unquote(link.path)
                if not path.startswith("/"):
                    path = posixpath.join("/", posixpath.dirname(name), path)
                trailing_slash = path.endswith("/")
                path = posixpath.normpath(path)
                if trailing_slash and path != "/":
                    path += "/"
            else:
                path = f"/{name}"
            resolved = resolve_url(path, files)
            if not resolved:
                errors.append(f"{name}: broken link {target}")
            elif link.fragment and resolved in ids and unquote(link.fragment) not in ids[resolved]:
                errors.append(f"{name}: missing anchor {target}")
    if errors:
        raise BuildError("\n".join(dict.fromkeys(errors)))


def build() -> int:
    pages = render_pages()
    if STAGING_DIR.exists():
        shutil.rmtree(STAGING_DIR)
    try:
        shutil.copytree(ROOT / "assets", STAGING_DIR / "assets", ignore=shutil.ignore_patterns(".*"))
        (STAGING_DIR / ".nojekyll").touch()
        for name in STATIC_FILES:
            if (ROOT / name).exists():
                shutil.copy(ROOT / name, STAGING_DIR / name)
        for name, page in pages.items():
            (STAGING_DIR / name).write_text(page, encoding="utf-8")
        check_site(STAGING_DIR)
        if OUTPUT_DIR.exists():
            shutil.rmtree(OUTPUT_DIR)
        STAGING_DIR.rename(OUTPUT_DIR)
    finally:
        if STAGING_DIR.exists():
            shutil.rmtree(STAGING_DIR)
    return len(pages)


def source_version() -> str:
    digest = hashlib.md5(PREVIEW_STARTED.encode())
    sources = [ROOT / "layout.html", *(ROOT / name for name in STATIC_FILES)]
    for folder in ["pages", "assets"]:
        sources += sorted(path for path in (ROOT / folder).rglob("*") if not any(part.startswith(".") for part in path.relative_to(ROOT).parts))
    for path in sources:
        digest.update(str(path).encode())
        try:
            if path.is_file():
                digest.update(path.read_bytes())
        except FileNotFoundError:
            pass
    return digest.hexdigest()


class PreviewHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        with PREVIEW_LOCK:
            url = urlsplit(self.path)
            if url.path == PREVIEW_VERSION_URL:
                self.send_body(200, source_version().encode(), "text/plain")
                return
            reload_script = ""
            if not url.path.startswith("/assets/"):
                # Taken before the build so that an edit made during it triggers another reload.
                reload_script = RELOAD_SCRIPT % (PREVIEW_VERSION_URL, source_version())
                try:
                    build()
                except (BuildError, OSError, ValueError) as error:
                    print(f"Build failed:\n{error}", file=sys.stderr)
                    self.send_body(500, f"<pre>Build failed:\n{html.escape(str(error))}</pre>{reload_script}".encode())
                    return
            files = {path.relative_to(OUTPUT_DIR).as_posix() for path in OUTPUT_DIR.rglob("*") if path.is_file()}
            resolved = resolve_url(unquote(url.path), files)
            if not resolved or (resolved.endswith(".html") and reload_script):
                page = (OUTPUT_DIR / (resolved or "404.html")).read_text(encoding="utf-8")
                page = page.replace("</body>", f"{reload_script}</body>", 1)
                self.send_body(200 if resolved else 404, page.encode())
                return
            self.path = f"/{quote(resolved)}"
            del self.headers["If-Modified-Since"]
            super().do_GET()

    def send_body(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, code="-", size="-"):
        if self.path != PREVIEW_VERSION_URL:
            super().log_request(code, size)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the site into dist/")
    parser.add_argument("--serve", action="store_true", help="preview locally and reload on edits")
    parser.add_argument("--port", type=int, default=4000)
    args = parser.parse_args()

    try:
        count = build()
        print(f"Built {count} pages in dist/", flush=True)
    except (BuildError, OSError, ValueError) as error:
        if not args.serve:
            sys.exit(f"Build failed:\n{error}")
        print(f"Build failed:\n{error}", file=sys.stderr)

    if args.serve:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), partial(PreviewHandler, directory=str(OUTPUT_DIR)))
        print(f"Preview at http://localhost:{args.port} (Ctrl+C to stop)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
