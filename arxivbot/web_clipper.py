"""Clip web pages into the vault's Clippings/ folder, mimicking the Obsidian Web Clipper's default template."""

from __future__ import annotations

from argparse import ArgumentParser
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
import html as html_lib
import json
import logging
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urljoin, urlsplit

import requests
import yaml

from arxivbot.constants import CLIPPINGS_DIR


LOGGER = logging.getLogger(__name__)

DEFUDDLE_TIMEOUT = 120
# Sites such as Medium refuse Defuddle's default User-Agent but serve a browser's
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"

# Characters the Web Clipper strips from note filenames
_FILENAME_UNSAFE_RE = re.compile(r'[<>:"/\\|?*#^\[\]\x00-\x1f]')
# In bytes, leaving room for a " N.md" suffix within the usual 255-byte filename limit
_MAX_FILENAME_BYTES = 240
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_X_HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
_X_POST_PATH_RE = re.compile(r"^/(\w{1,15})/status/(\d+)")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_TWEET_TITLE_CHARS = 80
# An article in any language edition, on the desktop or mobile site
_WIKIPEDIA_ARTICLE_RE = re.compile(r"^https?://[a-z-]+\.(?:m\.)?wikipedia\.org/wiki/")
_WIKIPEDIA_SUFFIX = " - Wikipedia"
# A saved page's own URL, from its canonical link or og:url tag
_PAGE_URL_TAG_RE = re.compile(
    r"<link[^>]+rel=[\"']canonical[\"'][^>]*>|<meta[^>]+property=[\"']og:url[\"'][^>]*>", re.I
)
_URL_ATTR_RE = re.compile(r"(?:href|content)=[\"'](https?://[^\"']+)[\"']", re.I)
_SOURCE_RE = re.compile(r'^source: ("(?:[^"\\]|\\.)*")$', re.M)
CLIP_FILE_SUFFIXES = {".md": "markdown", ".markdown": "markdown", ".html": "html", ".htm": "html"}
# Characters YAML forbids even in double-quoted scalars, which json.dumps leaves unescaped
_YAML_UNSAFE_RE = re.compile("[\x7f-\x9f\u2028\u2029]")
# Statuses of a site refusing the server (bot checks, logins, rate limits) or failing, which a browser may get past
_FETCH_STATUS_RE = re.compile(r"Failed to fetch: (\d{3})(.*)")
_BROWSER_STATUSES = {401, 402, 403, 407, 429, 451}
WAYBACK_TIMEOUT = 30
# Defuddle swaps in a page's JSON-LD articleBody as plain text when that is much longer than what it extracted,
# as on pages whose hidden carousel slides it drops; the Markdown then comes out as one long line
_FLAT_BODY_CHARS = 2000
_SCHEMA_TEXT_KEYS = {"articleBody", "text"}
_JSON_LD_RE = re.compile(r"(<script\b[^>]*application/ld\+json[^>]*>)(.*?)(</script>)", re.I | re.S)
_CDATA_RE = re.compile(r"\A\s*(?://)?\s*<!\[CDATA\[(.*?)(?://)?\s*\]\]>\s*\Z", re.S)
_BASE_RE = re.compile(r"<base\b[^>]*\bhref\s*=\s*[\"']?https?://", re.I)
HF_TIMEOUT = 30
_HF_HOSTS = {"huggingface.co", "www.huggingface.co"}
_HF_MODEL_PATH_RE = re.compile(r"^/([\w.-]+)/([\w.-]+)/?$")
# First path segments of Hugging Face pages that are not <org>/<repo> model pages
_HF_SECTIONS = {"api", "blog", "collections", "datasets", "docs", "learn", "models", "organizations", "papers", "posts"}
_HF_SECTIONS |= {"settings", "spaces"}
_FRONT_MATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.S | re.M)
# Fenced code blocks, also indented under list items, and inline code spans, whose links are left alone
_CODE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,}).*?^[ \t]*\1[^\n]*$|`[^`\n]+`", re.S | re.M)
# A Markdown link or image, whose text may hold one level of brackets, as in a linked badge [![alt](img)](link)
_MD_TARGET_RE = re.compile(r"(!?)\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\(\s*([^)\s]+)")
_HTML_TARGET_RE = re.compile(r"\b(src|href)(\s*=\s*)([\"'])(.*?)\3", re.I)


class ClipError(RuntimeError):
    pass


class NeedsBrowserError(ClipError):
    """The server could not get the page, but a browser may: it was refused, timed out or showed no content."""

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


def run_defuddle(source: str) -> dict:
    """Extract a page, from a URL or a saved HTML file, with the Defuddle CLI (the Web Clipper's extractor)."""
    # Output goes via a file: the CLI exits before flushing a piped stdout, truncating long pages at 64 KiB
    with tempfile.TemporaryDirectory(prefix="arxivbot_clip_") as tmp_dir:
        out_path = Path(tmp_dir) / "page.json"
        try:
            result = subprocess.run(
                ["defuddle", "parse", source, "--json", "--markdown", "--output", str(out_path)]
                + ["--user-agent", USER_AGENT],
                capture_output=True,
                text=True,
                timeout=DEFUDDLE_TIMEOUT,
            )
        except FileNotFoundError as e:
            raise ClipError("Defuddle CLI not found. Install with: npm install -g defuddle") from e
        except subprocess.TimeoutExpired as e:
            raise NeedsBrowserError(f"Defuddle timed out after {DEFUDDLE_TIMEOUT}s", "timed out") from e
        if result.returncode != 0 or not out_path.exists():
            error = f"Defuddle failed: {(result.stderr or result.stdout).strip()[:300]}"
            if (m := _FETCH_STATUS_RE.search(error)) and (int(m[1]) in _BROWSER_STATUSES or int(m[1]) >= 500):
                raise NeedsBrowserError(error, f"{m[1]}{m[2]}".strip())
            raise ClipError(error)
        try:
            return json.loads(out_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ClipError(f"Defuddle returned invalid JSON: {e}") from e


def sanitize_clip_filename(title: str) -> str:
    name = _FILENAME_UNSAFE_RE.sub("", title).strip().strip(".")
    name = name.encode()[:_MAX_FILENAME_BYTES].decode(errors="ignore").rstrip()
    return name or "Untitled"


def _yaml_str(value: str) -> str:
    # A JSON string is a valid YAML double-quoted scalar
    return json.dumps(_YAML_UNSAFE_RE.sub("", value), ensure_ascii=False)


def _hf_repo_id(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.hostname not in _HF_HOSTS or not (m := _HF_MODEL_PATH_RE.match(parts.path)):
        return None
    return None if m.group(1) in _HF_SECTIONS else f"{m.group(1)}/{m.group(2)}"


def canonical_url(url: str) -> str:
    """The URL a page is clipped and matched under.

    An X post loses twitter.com hosts and share suffixes like ?s=20, and a Hugging Face model page its trailing slash
    and query.
    """
    parts = urlsplit(url)
    if parts.hostname in _X_HOSTS and (m := _X_POST_PATH_RE.match(parts.path)):
        return f"https://x.com/{m.group(1)}/status/{m.group(2)}"
    if repo_id := _hf_repo_id(url):
        return f"https://huggingface.co/{repo_id}"
    return url


def _x_post_title(url: str, content: str) -> str | None:
    """Title an X post "@handle on X: <opening words>", since Defuddle calls every post "Post by @handle on X"."""
    m = _X_POST_PATH_RE.match(urlsplit(url).path)
    words = " ".join(_MD_LINK_RE.sub(r"\1", _MD_IMAGE_RE.sub("", content)).split())
    if not url.startswith("https://x.com/") or not m or not words:
        return None
    if len(words) > _TWEET_TITLE_CHARS:
        words = words[:_TWEET_TITLE_CHARS].rsplit(" ", 1)[0] + "…"
    return f"@{m.group(1)} on X: {words}"


def clip_note_name(url: str, title: str) -> str:
    """The name a clipping of url is saved under: its title, with " - Wikipedia" appended once for a Wikipedia article.

    Wikipedia's page titles lost that suffix, and a note named for the bare article title collides with the vault's
    own note on the topic.
    """
    if not _WIKIPEDIA_ARTICLE_RE.match(url):
        return title
    return title.strip().removesuffix(_WIKIPEDIA_SUFFIX).rstrip() + _WIKIPEDIA_SUFFIX


def build_clipping(url: str, page: dict, created: date) -> tuple[str, str]:
    """Build (title, note text) from Defuddle output, matching the Web Clipper's default frontmatter."""
    title = _x_post_title(url, page.get("content") or "") or (page.get("title") or "").strip() or url
    authors = [a.strip() for a in (page.get("author") or "").split(",") if a.strip()]
    published = _DATE_RE.search(page.get("published") or "")
    description = (page.get("description") or "").strip()

    lines = ["---", f"title: {_yaml_str(title)}", f"source: {_yaml_str(url)}"]
    lines += ["author:"] + [f"  - {_yaml_str(f'[[{a}]]')}" for a in authors]
    lines.append(f"published: {published.group(0)}" if published else "published:")
    lines.append(f"created: {created.isoformat()}")
    lines.append(f"description: {_yaml_str(description)}" if description else "description:")
    lines += ["tags:", '  - "clippings"', "---"]
    return title, "\n".join(lines) + "\n" + (page.get("content") or "").strip() + "\n"


def _resolve_hf_links(markdown: str, repo_id: str) -> str:
    """Point a model card's relative links at the repo's file pages and its relative images at the files."""

    def resolve(target: str, image: bool) -> str:
        parts = urlsplit(target)
        if parts.scheme or parts.netloc or target.startswith("#"):
            return target
        if target.startswith("/"):
            return f"https://huggingface.co{target}"
        # Joined against a placeholder root so that ../ cannot climb out of the repo
        path = urljoin("https://repo/", target).removeprefix("https://repo/")
        return f"https://huggingface.co/{repo_id}/{'resolve' if image else 'blob'}/main/{path}"

    def md_target(m: re.Match) -> str:
        text = _MD_TARGET_RE.sub(md_target, m.group(2))
        return f"{m.group(1)}[{text}]({resolve(m.group(3), bool(m.group(1)))}"

    def html_target(m: re.Match) -> str:
        return f"{m.group(1)}{m.group(2)}{m.group(3)}{resolve(m.group(4), m.group(1).lower() == 'src')}{m.group(3)}"

    def rewrite(text: str) -> str:
        return _HTML_TARGET_RE.sub(html_target, _MD_TARGET_RE.sub(md_target, text))

    out, last = [], 0
    for code in _CODE_RE.finditer(markdown):
        out += [rewrite(markdown[last : code.start()]), code.group(0)]
        last = code.end()
    return "".join(out) + rewrite(markdown[last:])


def _strip_front_matter(card: str) -> str:
    card = card.removeprefix("\ufeff")
    if not (m := _FRONT_MATTER_RE.match(card)):
        return card
    try:
        # A README may open with a --- rule instead
        is_mapping = isinstance(yaml.safe_load(m.group(1)), dict)
    except yaml.YAMLError:
        is_mapping = False
    return card[m.end() :] if is_mapping else card


def hf_model_id(url: str) -> str | None:
    """The canonical id of the Hugging Face model whose page url is, or None for any other page.

    Repo ids are case-insensitive, and the API redirects to the id as the repo spells it.
    """
    if not (repo_id := _hf_repo_id(url)):
        return None
    try:
        resp = requests.get(f"https://huggingface.co/api/models/{repo_id}", timeout=HF_TIMEOUT)
        # Only a model has an API entry; other two-part paths and missing repos get a 401
        if resp.status_code in (401, 404):
            return None
        resp.raise_for_status()
        return resp.json().get("id") or repo_id
    except (requests.RequestException, ValueError) as e:
        LOGGER.warning(f"Could not look up {repo_id} on Hugging Face, clipping its page with Defuddle: {e}")
        return None


def hf_model_card(repo_id: str) -> dict | None:
    """A Defuddle-style page holding the model card of repo_id, from its README, or None if that cannot be fetched.

    Raises ClipError if the repo has no card. A gated or private repo's README needs a login, though its page shows it.
    """
    try:
        resp = requests.get(f"https://huggingface.co/{repo_id}/raw/main/README.md", timeout=HF_TIMEOUT)
    except requests.RequestException as e:
        LOGGER.warning(f"Could not get the model card of {repo_id}, clipping its page with Defuddle: {e}")
        return None
    card = _strip_front_matter(resp.content.decode("utf-8", errors="replace"))
    if resp.status_code == 404 or (resp.status_code == 200 and not card.strip()):
        raise ClipError(f"{repo_id} has no model card (README.md)")
    if resp.status_code != 200:
        LOGGER.info(f"The README of {repo_id} gave {resp.status_code}, clipping its page with Defuddle")
        return None
    return {"content": _resolve_hf_links(card, repo_id)}


def _model_page(repo_id: str | None, extract: Callable[[], dict]) -> dict:
    """The page of model repo_id built from its card, else from extract(), titled as the model. extract() if None."""
    if not repo_id:
        return extract()
    page = hf_model_card(repo_id) or extract()
    # The page's own title, as the Web Clipper saves it; Defuddle titles it "Hugging Face"
    return page | {"title": f"{repo_id} · Hugging Face", "author": repo_id.split("/")[0]}


def find_clipping(url: str, clippings_dir: Path) -> Path | None:
    """The note already clipped from url, found by its source field so renamed notes still match."""
    source_line = f"\nsource: {_yaml_str(url)}\n"
    for note_path in clippings_dir.glob("*.md"):
        with note_path.open(encoding="utf-8", errors="ignore") as f:
            if source_line in f.read(4096):
                return note_path
    return None


def clipping_source(note_path: Path) -> str | None:
    """The source URL in a clipping's frontmatter."""
    with note_path.open(encoding="utf-8", errors="ignore") as f:
        m = _SOURCE_RE.search(f.read(4096))
    return json.loads(m.group(1)) if m else None


def _new_note_path(clippings_dir: Path, stem: str) -> Path:
    note_path = clippings_dir / f"{stem}.md"
    n = 1
    while note_path.exists():
        n += 1
        note_path = clippings_dir / f"{stem} {n}.md"
    return note_path


def _save(note_path: Path, note: str) -> tuple[Path, bool]:
    note_path.parent.mkdir(exist_ok=True)
    note_path.write_text(note, encoding="utf-8")
    LOGGER.info(f"Clipped: {note_path}")
    return note_path, True


def _save_page(url: str, page: dict, clippings_dir: Path, today: date | None) -> tuple[Path, bool]:
    if not (page.get("content") or "").strip():
        message = "Defuddle extracted no content (page may need JavaScript or a login)"
        raise NeedsBrowserError(message, "no content, needs a login or JavaScript")
    title, note = build_clipping(url, page, today or date.today())
    return _save(_new_note_path(clippings_dir, sanitize_clip_filename(clip_note_name(url, title))), note)


def _without_schema_text(data):
    if isinstance(data, list):
        return [_without_schema_text(item) for item in data]
    if isinstance(data, dict):
        return {k: _without_schema_text(v) for k, v in data.items() if k not in _SCHEMA_TEXT_KEYS}
    return data


def _strip_schema_text(html: str) -> str:
    """The page without the articleBody and text fields of its JSON-LD, which Defuddle may use as the body."""

    def strip(m: re.Match) -> str:
        script = cdata.group(1) if (cdata := _CDATA_RE.match(m.group(2))) else m.group(2)
        try:
            data = json.loads(script)
        except ValueError:
            return m.group(0)
        return m.group(1) + json.dumps(_without_schema_text(data)).replace("</", "<\\/") + m.group(3)

    return _JSON_LD_RE.sub(strip, html)


def is_flattened(page: dict) -> bool:
    """Whether Defuddle's body is the page's JSON-LD text, a long single line, rather than the page itself."""
    schema = page.get("schemaOrgData")
    return _is_one_line(page) and _without_schema_text(schema) != schema


def _is_one_line(page: dict) -> bool:
    content = (page.get("content") or "").strip()
    return len(content) > _FLAT_BODY_CHARS and "\n" not in content


def _defuddle_html(html: str, url: str) -> dict:
    # Defuddle resolves a saved page's relative links and images against its <base>, the page's own if absolute
    if not _BASE_RE.search(html):
        base = f'<base href="{html_lib.escape(url)}">'
        based, n = re.subn(r"<head\b[^>]*>", lambda m: m.group(0) + base, html, count=1, flags=re.I)
        html = based if n else base + html
    with tempfile.TemporaryDirectory(prefix="arxivbot_page_") as tmp_dir:
        page_path = Path(tmp_dir) / "page.html"
        page_path.write_text(html, encoding="utf-8")
        return run_defuddle(str(page_path))


def _words(page: dict) -> int:
    return len((page.get("content") or "").split())


def _unflatten(url: str, page: dict, html: str | None = None) -> dict:
    """Extract the page again without its JSON-LD text if Defuddle used that as the body. html is fetched if None.

    The first extraction is kept, unformatted, if the second fails or is no better.
    """
    if not is_flattened(page):
        return page
    base = url
    try:
        if html is None:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=DEFUDDLE_TIMEOUT)
            resp.raise_for_status()
            declared = "charset" in resp.headers.get("content-type", "").lower()
            html = resp.content.decode((resp.encoding if declared else resp.apparent_encoding) or "utf-8", "replace")
            base = resp.url
        retry = _defuddle_html(_strip_schema_text(html), base)
    except (requests.RequestException, ClipError, LookupError) as e:
        LOGGER.warning(f"Saving {url} unformatted: Defuddle used its JSON-LD text as the body and a retry failed: {e}")
        return page
    if not (retry.get("content") or "").strip() or _is_one_line(retry):
        LOGGER.warning(f"Saving {url} unformatted: Defuddle used its JSON-LD text as the body, also on a retry")
        return page
    # The JSON-LD text may hold content the page hides, such as carousel slides, which the retry leaves out
    LOGGER.warning(
        f"{url}: Defuddle used its JSON-LD text as the body ({_words(page)} words, unformatted); "
        f"saving a second extraction without it ({_words(retry)} words)"
    )
    return retry


def _already_clipped(url: str, clippings_dir: Path) -> Path | None:
    if existing := find_clipping(url, clippings_dir):
        LOGGER.info(f"Already clipped: {existing}")
    return existing


def wayback_snapshot(url: str, day: date) -> str | None:
    """The address of the Wayback Machine's latest snapshot of url taken on day (local time), if there is one.

    The snapshot is the page as served, without the archive's toolbar or rewritten links.
    """
    # The archive's timestamps are UTC, so the query spans the UTC days the local day overlaps
    params = {"url": url, "from": f"{day - timedelta(days=1):%Y%m%d}", "to": f"{day + timedelta(days=1):%Y%m%d}"}
    params |= {"output": "json", "fl": "timestamp,original", "filter": "statuscode:200"}
    try:
        resp = requests.get("https://web.archive.org/cdx/search/cdx", params=params, timeout=WAYBACK_TIMEOUT)
        resp.raise_for_status()
        rows = resp.json()[1:] if resp.text.strip() else []  # the first row is the header
    except (requests.RequestException, ValueError) as e:
        LOGGER.warning(f"Wayback Machine lookup failed for {url}: {e}")
        return None

    def local_day(timestamp: str) -> date:
        return datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC).astimezone().date()

    same_day = [(timestamp, original) for timestamp, original in rows if local_day(timestamp) == day]
    if not same_day:
        return None
    timestamp, original = max(same_day)
    return f"https://web.archive.org/web/{timestamp}id_/{original}"


def clip_wayback(url: str, clippings_dir: Path, today: date) -> tuple[Path, bool] | None:
    """Clip url from a Wayback Machine snapshot taken today, or None if there is none.

    A snapshot from another day is never used, since the page may have changed since.
    """
    if not (snapshot := wayback_snapshot(url, today)):
        return None
    LOGGER.info(f"Clipping {url} from {snapshot}")
    try:
        resp = requests.get(snapshot, headers={"User-Agent": USER_AGENT}, timeout=WAYBACK_TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as e:
        LOGGER.warning(f"Could not fetch {snapshot}: {e}")
        return None
    with tempfile.TemporaryDirectory(prefix="arxivbot_wayback_") as tmp_dir:
        html_path = Path(tmp_dir) / "page.html"
        html_path.write_bytes(resp.content)
        return clip_html(html_path, url, clippings_dir, today)


def clip_url(
    url: str, clippings_dir: Path = CLIPPINGS_DIR, today: date | None = None, wayback: bool = True
) -> tuple[Path, bool]:
    """Clip url into clippings_dir. Returns (note path, created) where created is False if already clipped.

    A page the server cannot get is clipped from a Wayback Machine snapshot taken today, if wayback is set.
    """
    url, repo_id = _canonical_page(url)
    if existing := _already_clipped(url, clippings_dir):
        return existing, False
    today = today or date.today()
    try:
        page = _model_page(repo_id, lambda: _unflatten(url, run_defuddle(url)))
        return _save_page(url, page, clippings_dir, today)
    except NeedsBrowserError:
        if wayback and (clipped := clip_wayback(url, clippings_dir, today)):
            return clipped
        raise


def _canonical_page(url: str) -> tuple[str, str | None]:
    """(canonical URL, model id) of a page, the model id None unless it is a Hugging Face model page."""
    url = canonical_url(url)
    if repo_id := hf_model_id(url):
        url = f"https://huggingface.co/{repo_id}"
    return url, repo_id


def _page_url(html: str) -> str | None:
    for tag in _PAGE_URL_TAG_RE.findall(html):
        if m := _URL_ATTR_RE.search(tag):
            return html_lib.unescape(m.group(1))
    return None


def clip_html(
    html_path: Path, url: str | None = None, clippings_dir: Path = CLIPPINGS_DIR, today: date | None = None
) -> tuple[Path, bool]:
    """Clip a page saved from a browser, for pages only a logged-in browser can load.

    The source is the page's canonical URL, falling back to url when the page names none.
    """
    html = html_path.read_text(encoding="utf-8", errors="replace")
    if not (url := _page_url(html) or url):
        raise ClipError("The saved page does not name its URL. Send its link along with the file.")
    url, repo_id = _canonical_page(url)
    if existing := _already_clipped(url, clippings_dir):
        return existing, False
    page = _model_page(repo_id, lambda: _unflatten(url, _defuddle_html(html, url), html))
    return _save_page(url, page, clippings_dir, today)


def clip_markdown(md_path: Path, clippings_dir: Path = CLIPPINGS_DIR) -> tuple[Path, bool]:
    """Save a note the Web Clipper exported as a file, unchanged, unless a note with its source exists."""
    note = md_path.read_text(encoding="utf-8")
    if (source := clipping_source(md_path)) and (existing := _already_clipped(source, clippings_dir)):
        return existing, False
    name = clip_note_name(source or "", md_path.stem)
    return _save(_new_note_path(clippings_dir, sanitize_clip_filename(name)), note)


def clip_file(path: Path, url: str | None = None, clippings_dir: Path = CLIPPINGS_DIR) -> tuple[Path, bool]:
    """Clip a saved .html page or a Web Clipper .md note."""
    kind = CLIP_FILE_SUFFIXES.get(path.suffix.lower())
    if kind == "markdown":
        return clip_markdown(path, clippings_dir)
    if kind == "html":
        return clip_html(path, url, clippings_dir)
    raise ClipError(f"Cannot clip {path.name}: send a .html page or a .md note from the Web Clipper")


def main() -> None:
    parser = ArgumentParser(description="Clip web pages into the Obsidian vault's Clippings/ folder")
    parser.add_argument("sources", nargs="+", help="Page URLs, pages saved as .html, or Web Clipper .md notes")
    parser.add_argument("--url", help="Source URL for a saved .html page that does not name its own")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    failed = False
    for source in args.sources:
        try:
            if Path(source).is_file():
                clip_file(Path(source), args.url)
            else:
                clip_url(source)
        except (ClipError, OSError) as e:
            LOGGER.error(f"Failed to clip {source}: {e}")
            failed = True
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
