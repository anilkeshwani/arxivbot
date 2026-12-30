from datetime import date
import json
from pathlib import Path
import subprocess

import pytest
import yaml

from arxivbot import web_clipper
from arxivbot.web_clipper import (
    ClipError,
    NeedsBrowserError,
    build_clipping,
    clip_file,
    clip_html,
    clip_note_name,
    clip_url,
    sanitize_clip_filename,
)


URL = "https://www.speechmatics.com/company/articles-and-news/meet-oak"
PAGE = {
    "title": "Meet Oak: medical transcription",
    "author": "Ada Lovelace, Alan Turing",
    "published": "2026-10-14T10:14:53.528Z, 2026-10-14T00:00:00.000Z",
    "description": 'Oak is "first" for recall',
    "content": "Intro\n\n![fig](https://www.speechmatics.com/a.png)",
}


def test_build_clipping_matches_web_clipper_template():
    title, note = build_clipping(URL, PAGE, date(2026, 10, 21))
    assert title == "Meet Oak: medical transcription"
    assert note == (
        "---\n"
        'title: "Meet Oak: medical transcription"\n'
        f'source: "{URL}"\n'
        "author:\n"
        '  - "[[Ada Lovelace]]"\n'
        '  - "[[Alan Turing]]"\n'
        "published: 2026-10-14\n"
        "created: 2026-10-21\n"
        'description: "Oak is \\"first\\" for recall"\n'
        "tags:\n"
        '  - "clippings"\n'
        "---\n"
        "Intro\n\n![fig](https://www.speechmatics.com/a.png)\n"
    )


def test_build_clipping_leaves_missing_fields_empty():
    _, note = build_clipping(URL, {"content": "Body"}, date(2026, 10, 21))
    assert f'title: "{URL}"' in note
    assert "author:\npublished:\ncreated: 2026-10-21\ndescription:\ntags:" in note


def test_build_clipping_frontmatter_is_valid_yaml_with_control_characters():
    _, note = build_clipping(URL, {"title": "Bad\x7f title", "content": "Body"}, date(2026, 10, 21))
    assert yaml.safe_load(note.split("---\n")[1])["title"] == "Badtitle"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Meet Oak: medical transcription", "Meet Oak medical transcription"),
        ("A/B testing? [Part #1] | Blog", "AB testing Part 1  Blog"),
        ("  Trailing dots...  ", "Trailing dots"),
        (":::", "Untitled"),
        ("語" * 100, "語" * 80),
    ],
)
def test_sanitize_clip_filename(title, expected):
    assert sanitize_clip_filename(title) == expected


def test_clip_url_writes_note_and_skips_reclip(tmp_path, monkeypatch):
    monkeypatch.setattr(web_clipper, "run_defuddle", lambda url: PAGE)
    path, created = clip_url(URL, tmp_path, today=date(2026, 10, 21))
    assert created and path == tmp_path / "Meet Oak medical transcription.md"

    renamed = path.rename(tmp_path / "Oak.md")
    again, created = clip_url(URL, tmp_path)
    assert not created and again == renamed

    other, created = clip_url("https://other.example/meet-oak", tmp_path)
    assert created and other == tmp_path / "Meet Oak medical transcription.md"
    clip_url("https://third.example/meet-oak", tmp_path)
    assert (tmp_path / "Meet Oak medical transcription 2.md").exists()


@pytest.mark.parametrize(
    ("url", "title", "expected"),
    [
        ("https://en.wikipedia.org/wiki/Marie_Curie", "Marie Curie", "Marie Curie - Wikipedia"),
        ("https://en.wikipedia.org/wiki/Marie_Curie", "Marie Curie - Wikipedia", "Marie Curie - Wikipedia"),
        ("https://de.m.wikipedia.org/wiki/Marie_Curie", "Marie Curie", "Marie Curie - Wikipedia"),
        ("https://zh-yue.wikipedia.org/wiki/X", "X", "X - Wikipedia"),
        ("https://en.wikipedia.org/w/index.php?title=Marie_Curie&action=history", "History", "History"),
        ("https://en.wiktionary.org/wiki/radium", "radium", "radium"),
        ("https://example.com/wikipedia.org/wiki/X", "X", "X"),
        ("", "Marie Curie", "Marie Curie"),
    ],
)
def test_clip_note_name(url, title, expected):
    assert clip_note_name(url, title) == expected


def test_wikipedia_article_is_saved_with_a_suffix_its_title_lacks(tmp_path, monkeypatch):
    monkeypatch.setattr(web_clipper, "run_defuddle", lambda url: {"title": "Marie Curie", "content": "Body"})
    path, created = clip_url("https://en.wikipedia.org/wiki/Marie_Curie", tmp_path, today=date(2026, 12, 30))
    assert created and path == tmp_path / "Marie Curie - Wikipedia.md"
    assert 'title: "Marie Curie"\n' in path.read_text()

    exported = tmp_path / "exports" / "Radium.md"
    exported.parent.mkdir()
    exported.write_text('---\ntitle: "Radium"\nsource: "https://en.wikipedia.org/wiki/Radium"\n---\nBody\n')
    path, created = clip_file(exported, clippings_dir=tmp_path)
    assert created and path == tmp_path / "Radium - Wikipedia.md"


def test_clip_url_rejects_empty_extraction(tmp_path, monkeypatch):
    monkeypatch.setattr(web_clipper, "run_defuddle", lambda url: {"title": "Login", "content": "  "})
    with pytest.raises(ClipError):
        clip_url(URL, tmp_path)
    assert not list(tmp_path.iterdir())


def test_run_defuddle_sends_a_browser_user_agent(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "Error: Failed to fetch: 403 Forbidden")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ClipError, match="403 Forbidden"):
        web_clipper.run_defuddle(URL)
    assert calls[0][calls[0].index("--user-agent") + 1].startswith("Mozilla/5.0")


POST = "https://x.com/karpathy/status/1886192184808149383"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (POST, POST),
        ("https://twitter.com/karpathy/status/1886192184808149383?s=20&t=abc", POST),
        ("https://mobile.x.com/karpathy/status/1886192184808149383/photo/1", POST),
        ("https://x.com/AnthropicAI", "https://x.com/AnthropicAI"),
        ("https://example.com/a?s=20", "https://example.com/a?s=20"),
    ],
)
def test_canonical_url(url, expected):
    assert web_clipper.canonical_url(url) == expected


def test_x_post_clip_is_titled_with_its_opening_words_and_matched_across_hosts(tmp_path, monkeypatch):
    content = (
        '![photo](https://pbs.twimg.com/a.jpg) There\'s a new kind of coding I call "vibe coding", where you fully '
        "give in to the [vibes](https://e.com), embrace exponentials, and forget that the code even exists."
    )
    page = {"title": "Post by @karpathy on X", "author": "@karpathy", "content": content}
    monkeypatch.setattr(web_clipper, "run_defuddle", lambda url: page)

    path, created = clip_url("https://twitter.com/karpathy/status/1886192184808149383?s=20", tmp_path)
    title = '@karpathy on X: There\'s a new kind of coding I call "vibe coding", where you fully give in to…'
    assert created and path.name == sanitize_clip_filename(title) + ".md"
    assert f'source: "{POST}"' in path.read_text()

    again, created = clip_url(POST, tmp_path)
    assert not created and again == path


SAVED_PAGE = """<!doctype html><html><head><title>Quant | FT</title>
<link href="https://www.ft.com/content/bc6bba42" rel="canonical"></head><body>...</body></html>"""


def test_clip_html_uses_the_page_url_and_resolves_relative_links(tmp_path, monkeypatch):
    seen = {}

    def defuddle(source):
        seen["html"] = Path(source).read_text()
        return {"title": "The reclusive quant", "content": "Body"}

    monkeypatch.setattr(web_clipper, "run_defuddle", defuddle)
    page = tmp_path / "saved.html"
    page.write_text(SAVED_PAGE)
    clippings = tmp_path / "Clippings"

    path, created = clip_html(page, "https://giftarticle.ft.com/redeem/abc", clippings)
    assert created and path == clippings / "The reclusive quant.md"
    assert 'source: "https://www.ft.com/content/bc6bba42"' in path.read_text()
    assert '<head><base href="https://www.ft.com/content/bc6bba42"><title>' in seen["html"]
    assert clip_html(page, None, clippings) == (path, False)


def test_clip_html_falls_back_to_the_given_url_and_needs_one(tmp_path, monkeypatch):
    monkeypatch.setattr(web_clipper, "run_defuddle", lambda source: {"title": "T", "content": "Body"})
    page = tmp_path / "saved.html"
    page.write_text("<p>no head, no canonical</p>")
    with pytest.raises(ClipError, match="does not name its URL"):
        clip_html(page, None, tmp_path)
    path, _ = clip_html(page, "https://e.com/a", tmp_path)
    assert 'source: "https://e.com/a"' in path.read_text()


def test_clip_markdown_saves_web_clipper_notes_unchanged_and_once(tmp_path):
    note = '---\ntitle: "Quant"\nsource: "https://www.ft.com/content/bc6bba42?accessToken=x"\n---\nBody\n'
    upload = tmp_path / "upload" / "The reclusive quant: coming into the light.md"
    upload.parent.mkdir()
    upload.write_text(note)
    clippings = tmp_path / "Clippings"

    path, created = clip_file(upload, None, clippings)
    assert created and path == clippings / "The reclusive quant coming into the light.md"
    assert path.read_text() == note
    assert clip_file(upload, None, clippings) == (path, False)


def test_clip_file_rejects_other_files(tmp_path):
    with pytest.raises(ClipError, match="send a .html page or a .md note"):
        clip_file(tmp_path / "paper.pdf")


@pytest.mark.parametrize(
    ("error", "blocked", "reason"),
    [
        ("Error: Failed to fetch: 403 Forbidden", True, "403 Forbidden"),
        ("Error: Failed to fetch: 503 Service Unavailable", True, "503 Service Unavailable"),
        ("Error: Failed to fetch: 404 Not Found", False, None),
        ("Error: not HTML", False, None),
    ],
)
def test_run_defuddle_tells_pages_a_browser_may_get_from_other_failures(monkeypatch, error, blocked, reason):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", error))
    with pytest.raises(ClipError) as info:
        web_clipper.run_defuddle(URL)
    assert isinstance(info.value, NeedsBrowserError) == blocked
    assert getattr(info.value, "reason", None) == reason


class _Response:
    def __init__(self, text="", content=b"", status_code=200, url="", headers=None, encoding="utf-8"):
        self.text, self.content, self.status_code = text, content or text.encode(), status_code
        self.url, self.encoding, self.apparent_encoding = url, encoding, "utf-8"
        self.headers = {"content-type": "text/html; charset=utf-8"} if headers is None else headers

    def raise_for_status(self):
        if self.status_code >= 400:
            raise web_clipper.requests.HTTPError(f"{self.status_code} Error")

    def json(self):
        return json.loads(self.text)


DAILY = "https://www.daily.co/blog/deepgram/"


def _cdx(*timestamps):
    return _Response(json.dumps([["timestamp", "original"]] + [[ts, DAILY] for ts in timestamps]))


@pytest.mark.parametrize(
    ("timestamps", "expected"),
    [
        (
            ("20261103120000", "20261104100000", "20261104150000"),
            f"https://web.archive.org/web/20261104150000id_/{DAILY}",
        ),
        (("20261103120000", "20261105120000"), None),
        ((), None),
    ],
)
def test_wayback_snapshot_only_takes_one_from_the_same_day(monkeypatch, timestamps, expected):
    monkeypatch.setattr(web_clipper.requests, "get", lambda url, **kw: _cdx(*timestamps))
    assert web_clipper.wayback_snapshot(DAILY, date(2026, 11, 4)) == expected


def test_clip_url_falls_back_to_a_snapshot_from_today(tmp_path, monkeypatch):
    html = f'<html><head><link rel="canonical" href="{DAILY}"></head><body>x</body></html>'.encode()

    def get(url, **kw):
        return _cdx("20261104120000") if "cdx" in url else _Response(content=html)

    def defuddle(source):
        if source.startswith("http"):
            raise NeedsBrowserError("Defuddle failed: Error: Failed to fetch: 403 Forbidden", "403 Forbidden")
        return {"title": "Deepgram is acquiring Daily", "content": "Body"}

    monkeypatch.setattr(web_clipper.requests, "get", get)
    monkeypatch.setattr(web_clipper, "run_defuddle", defuddle)
    path, created = clip_url(DAILY, tmp_path, today=date(2026, 11, 4))
    assert created and f'source: "{DAILY}"' in path.read_text()

    monkeypatch.setattr(web_clipper.requests, "get", lambda url, **kw: _cdx("20261103120000"))
    with pytest.raises(NeedsBrowserError):
        clip_url("https://www.daily.co/blog/other/", tmp_path, today=date(2026, 11, 4))


ARTICLE = "https://qwenlm.github.io/blog/qwen2.5-turbo/"
SCHEMA = [{"@type": "BlogPosting", "headline": "Turbo", "articleBody": "Intro " * 500}]
FLAT = {"title": "Turbo", "content": "Intro " * 500, "schemaOrgData": SCHEMA}
STRUCTURED = {"title": "Turbo", "content": "## Intro\n\nBody", "schemaOrgData": [{"@type": "BlogPosting"}]}
JSON_LD_PAGE = f"""<html><head><link rel="canonical" href="https://elsewhere.example/turbo">
<script type="application/ld+json">{json.dumps(SCHEMA)}</script></head><body><h2>Intro</h2></body></html>"""


@pytest.mark.parametrize(
    ("page", "flattened"),
    [
        (FLAT, True),
        (STRUCTURED, False),
        ({**FLAT, "content": "Intro\n" + "Intro " * 500}, False),
        ({**FLAT, "schemaOrgData": [{"@type": "BlogPosting"}]}, False),
        # An X post is one short line, often with the same text in its JSON-LD
        ({"content": "Short post", "schemaOrgData": {"@type": "SocialMediaPosting", "text": "Short post"}}, False),
    ],
)
def test_is_flattened(page, flattened):
    assert web_clipper.is_flattened(page) == flattened


def test_clip_url_extracts_a_flattened_page_again_without_its_json_ld_text(tmp_path, monkeypatch, caplog):
    seen = []

    def defuddle(source):
        if source.startswith("http"):
            return FLAT
        seen.append(Path(source).read_text())
        return STRUCTURED

    redirected = "https://qwen.example/blog/turbo/"
    monkeypatch.setattr(web_clipper, "run_defuddle", defuddle)
    monkeypatch.setattr(web_clipper.requests, "get", lambda url, **kw: _Response(JSON_LD_PAGE, url=redirected))
    path, created = clip_url(ARTICLE, tmp_path)
    note = path.read_text()
    assert created and note.endswith("---\n## Intro\n\nBody\n") and f'source: "{ARTICLE}"' in note
    assert "articleBody" not in seen[0] and '"headline": "Turbo"' in seen[0]
    assert f'<base href="{redirected}">' in seen[0]
    assert "(500 words, unformatted); saving a second extraction without it (3 words)" in caplog.text


def test_clip_html_extracts_a_flattened_page_again_from_the_saved_file(tmp_path, monkeypatch):
    seen = []

    def defuddle(source):
        seen.append(Path(source).read_text())
        return STRUCTURED if len(seen) > 1 else FLAT

    monkeypatch.setattr(web_clipper, "run_defuddle", defuddle)
    page = tmp_path / "saved.html"
    page.write_text(JSON_LD_PAGE)
    path, _ = clip_html(page, None, tmp_path / "Clippings")
    assert path.read_text().endswith("## Intro\n\nBody\n")
    assert "articleBody" in seen[0] and "articleBody" not in seen[1]


def test_strip_schema_text_handles_a_cdata_wrapper_and_leaves_invalid_json():
    cdata = f'<script type="application/ld+json">//<![CDATA[\n{json.dumps(SCHEMA)}\n//]]></script>'
    assert "articleBody" not in web_clipper._strip_schema_text(cdata)
    broken = '<script type="application/ld+json">{"articleBody": </script>'
    assert web_clipper._strip_schema_text(broken) == broken


def test_defuddle_html_keeps_the_page_s_own_absolute_base(monkeypatch):
    seen = []
    monkeypatch.setattr(web_clipper, "run_defuddle", lambda source: seen.append(Path(source).read_text()) or {})
    own = '<html><head><base href="https://cdn.example/a/"></head></html>'
    web_clipper._defuddle_html(own, "https://e.com/page")
    web_clipper._defuddle_html('<html><head><base href="/a/"></head></html>', "https://e.com/page")
    assert seen[0] == own and seen[1].startswith('<html><head><base href="https://e.com/page">')


def _get_error(url, **kw):
    raise web_clipper.requests.ConnectionError("refused")


@pytest.mark.parametrize(
    ("get", "retry"),
    [
        (_get_error, STRUCTURED),
        (lambda url, **kw: _Response("Forbidden", status_code=403), STRUCTURED),
        (lambda url, **kw: _Response(JSON_LD_PAGE), {"title": "Turbo", "content": " "}),
        (lambda url, **kw: _Response(JSON_LD_PAGE), {**FLAT, "content": "Other " * 500}),
    ],
)
def test_clip_url_keeps_a_flattened_page_when_the_retry_fails_or_is_no_better(
    tmp_path, monkeypatch, caplog, get, retry
):
    monkeypatch.setattr(web_clipper, "run_defuddle", lambda source: FLAT if source.startswith("http") else retry)
    monkeypatch.setattr(web_clipper.requests, "get", get)
    path, created = clip_url(ARTICLE, tmp_path, wayback=False)
    assert created and path.read_text().endswith("---\n" + FLAT["content"].strip() + "\n")
    assert f"Saving {ARTICLE} unformatted" in caplog.text


MODEL = "https://huggingface.co/Qwen/Qwen3-8B"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (MODEL, MODEL),
        (f"{MODEL}/", MODEL),
        (f"{MODEL}?library=transformers#quickstart", MODEL),
        ("https://www.huggingface.co/Qwen/Qwen3-8B", MODEL),
        (f"{MODEL}/tree/main", f"{MODEL}/tree/main"),
        (f"{MODEL}/blob/main/README.md", f"{MODEL}/blob/main/README.md"),
        (f"{MODEL}/discussions", f"{MODEL}/discussions"),
        ("https://huggingface.co/papers/2408.16532/", "https://huggingface.co/papers/2408.16532/"),
        ("https://huggingface.co/datasets/fleurs/", "https://huggingface.co/datasets/fleurs/"),
        ("https://huggingface.co/spaces/hf-audio/", "https://huggingface.co/spaces/hf-audio/"),
        ("https://huggingface.co/blog/open-r1/", "https://huggingface.co/blog/open-r1/"),
        ("https://huggingface.co/docs/hub/", "https://huggingface.co/docs/hub/"),
        ("https://huggingface.co/collections/Qwen/", "https://huggingface.co/collections/Qwen/"),
        ("https://huggingface.co/Qwen/", "https://huggingface.co/Qwen/"),
    ],
)
def test_canonical_url_of_hugging_face_pages(url, expected):
    assert web_clipper.canonical_url(url) == expected


CARD = """---
license: apache-2.0
pipeline_tag: text-generation
---

# Qwen3-8B
[![Chat](badge.svg)](LICENSE) <img src="./figures/arch.png"> <a href="config.json">config</a>
See [quickstart](#quickstart), [the blog](https://qwenlm.github.io/blog/qwen3/) and [docs](/docs/hub).
"""


def _hf_get(api_status=200, readme_status=200, card=CARD, calls=None):
    def get(url, **kw):
        if calls is not None:
            calls.append(url)
        if "/api/models/" in url:
            if api_status is None:
                raise web_clipper.requests.ConnectionError("offline")
            return _Response(json.dumps({"id": "Qwen/Qwen3-8B"}), status_code=api_status)
        assert url == f"{MODEL}/raw/main/README.md"
        return _Response(card, status_code=readme_status)

    return get


def test_clip_url_builds_a_hugging_face_model_page_from_its_readme(tmp_path, monkeypatch):
    def defuddle(source):
        raise AssertionError("a model page is not extracted by Defuddle")

    monkeypatch.setattr(web_clipper, "run_defuddle", defuddle)
    monkeypatch.setattr(web_clipper.requests, "get", _hf_get())
    path, created = clip_url(f"{MODEL}/", tmp_path, today=date(2026, 11, 28))
    assert created and path == tmp_path / "QwenQwen3-8B · Hugging Face.md"
    blob, resolve = f"{MODEL}/blob/main", f"{MODEL}/resolve/main"
    assert path.read_text() == (
        "---\n"
        'title: "Qwen/Qwen3-8B · Hugging Face"\n'
        f'source: "{MODEL}"\n'
        "author:\n"
        '  - "[[Qwen]]"\n'
        "published:\n"
        "created: 2026-11-28\n"
        "description:\n"
        "tags:\n"
        '  - "clippings"\n'
        "---\n"
        "# Qwen3-8B\n"
        f'[![Chat]({resolve}/badge.svg)]({blob}/LICENSE) <img src="{resolve}/figures/arch.png"> '
        f'<a href="{blob}/config.json">config</a>\n'
        "See [quickstart](#quickstart), [the blog](https://qwenlm.github.io/blog/qwen3/) and "
        "[docs](https://huggingface.co/docs/hub).\n"
    )
    assert clip_url(f"{MODEL}?library=transformers", tmp_path) == (path, False)
    # Repo ids are case-insensitive: the API gives the repo's own spelling
    assert clip_url("https://huggingface.co/qwen/qwen3-8b", tmp_path) == (path, False)


def test_resolve_hf_links_leaves_code_alone_and_stays_in_the_repo():
    card = (
        "- step\n\n    ````python\n    x = '[a](README.md)'\n    ````\n"
        "Run `[b](c.md)` or see [up](../docs/x.md) and ![img](./a/../b.png)."
    )
    assert web_clipper._resolve_hf_links(card, "Qwen/Qwen3-8B") == (
        "- step\n\n    ````python\n    x = '[a](README.md)'\n    ````\n"
        f"Run `[b](c.md)` or see [up]({MODEL}/blob/main/docs/x.md) and ![img]({MODEL}/resolve/main/b.png)."
    )


@pytest.mark.parametrize(
    ("card", "body"),
    [
        ("﻿---\nlicense: mit\n---\n# Card\n", "# Card\n"),
        ("---\nA rule, not front matter\n\n---\n# Card\n", "---\nA rule, not front matter\n\n---\n# Card\n"),
        ("# Card\n---\n", "# Card\n---\n"),
    ],
)
def test_strip_front_matter(card, body):
    assert web_clipper._strip_front_matter(card) == body


@pytest.mark.parametrize("readme_status", [401, 403, 503])
def test_clip_url_clips_a_gated_model_page_with_defuddle_under_the_model_s_title(tmp_path, monkeypatch, readme_status):
    monkeypatch.setattr(web_clipper.requests, "get", _hf_get(readme_status=readme_status))
    monkeypatch.setattr(web_clipper, "run_defuddle", lambda url: {"title": "Hugging Face", "content": "Full card"})
    path, created = clip_url(MODEL, tmp_path, wayback=False)
    note = path.read_text()
    assert created and path.name == "QwenQwen3-8B · Hugging Face.md" and '  - "[[Qwen]]"' in note
    assert note.endswith("---\nFull card\n")


def test_clip_html_of_a_model_page_uses_its_readme_or_else_the_saved_page(tmp_path, monkeypatch):
    saved = tmp_path / "saved.html"
    saved.write_text(f'<html><head><link rel="canonical" href="{MODEL}"></head><body>card</body></html>')
    monkeypatch.setattr(web_clipper, "run_defuddle", lambda source: {"title": "Hugging Face", "content": "Saved"})

    monkeypatch.setattr(web_clipper.requests, "get", _hf_get())
    path, _ = clip_html(saved, None, tmp_path / "a")
    assert path.name == "QwenQwen3-8B · Hugging Face.md" and "# Qwen3-8B" in path.read_text()

    monkeypatch.setattr(web_clipper.requests, "get", _hf_get(readme_status=401))
    path, _ = clip_html(saved, None, tmp_path / "b")
    assert path.name == "QwenQwen3-8B · Hugging Face.md" and path.read_text().endswith("---\nSaved\n")


@pytest.mark.parametrize(("readme_status", "card"), [(404, ""), (200, "---\nlicense: mit\n---\n")])
def test_clip_url_rejects_a_model_without_a_card(tmp_path, monkeypatch, readme_status, card):
    monkeypatch.setattr(web_clipper.requests, "get", _hf_get(readme_status=readme_status, card=card))
    with pytest.raises(ClipError, match="has no model card"):
        clip_url(MODEL, tmp_path, wayback=False)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("api_status", [401, 404, 429, 503, None])
def test_clip_url_clips_a_page_the_api_does_not_confirm_as_a_model_with_defuddle(tmp_path, monkeypatch, api_status):
    calls, clipped = [], []

    def defuddle(url):
        clipped.append(url)
        return {"title": "Hugging Face", "content": "Body"}

    monkeypatch.setattr(web_clipper.requests, "get", _hf_get(api_status=api_status, calls=calls))
    monkeypatch.setattr(web_clipper, "run_defuddle", defuddle)
    path, created = clip_url(f"{MODEL}/", tmp_path)
    assert created and clipped == [MODEL] and path.name == "Hugging Face.md"
    assert calls == ["https://huggingface.co/api/models/Qwen/Qwen3-8B"]
