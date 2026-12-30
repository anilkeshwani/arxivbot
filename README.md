# arxivbot

A minimal paper clipper for Obsidian, powered by Semantic Scholar.

## Installation

Install as a tool (recommended for general use):

```bash
uv tool install git+https://github.com/anilkeshwani/arxivbot
```

Or into a project environment:

```bash
uv pip install .
# or
pip install .
```

## Configuration

### API key

Set `S2_API_KEY` in your environment, or copy `credentials_template.env` to `credentials.env` in the directory where you run `obsidian-import`:

```bash
cp credentials_template.env credentials.env
```

```
S2_API_KEY="your_key_here"
```

An S2 API key is optional — unauthenticated requests work but share a rate-limited pool. Request a key at https://www.semanticscholar.org/product/api#api-key-form.

### Environment variables

All paths can be overridden via environment variables (defaults shown):

| Variable | Default | Description |
|---|---|---|
| `OBSIDIAN_VAULT_DIR` | `~/Desktop/journal/` | Root of your Obsidian vault |
| `OBSIDIAN_PAPERS_DIR` | `$OBSIDIAN_VAULT_DIR/Papers` | Directory for paper notes |
| `OBSIDIAN_PDFS_DIR` | `$OBSIDIAN_VAULT_DIR/PDFs` | Directory for downloaded PDFs |
| `OBSIDIAN_CLIPPINGS_DIR` | `$OBSIDIAN_VAULT_DIR/Clippings` | Directory for clipped web pages |
| `OBSIDIAN_CLIP_QUEUE_PATH` | `$OBSIDIAN_VAULT_DIR/.clip-queue.json` | Pages the Telegram bot could not clip |
| `OBSIDIAN_CLIP_QUEUE_NOTE` | `$OBSIDIAN_VAULT_DIR/Clip Queue.md` | Note listing the clip queue |
| `S2_API_KEY` | _(none)_ | Semantic Scholar API key |

## Usage

```
obsidian-import <id> [<id> ...] [--no_pdf] [--force]
```

A paper is skipped, without calling the API, when a note in `Papers/` already has its Semantic Scholar ID, arXiv ID or DOI in its frontmatter (`s2_paper_id`, `arxiv_id` or the arXiv ID in `link`, `doi`). The notes are the only record of what the vault holds. What each note's frontmatter says is cached outside the vault, in `$XDG_CACHE_HOME/arxivbot/` (default `~/.cache/arxivbot/`), and a note is read again only when the file changes (its modification time, change time, size or inode). The cache is never committed; deleting it costs one slower run.

### Arguments

| Argument | Description |
|---|---|
| `id` | One or more paper identifiers: arXiv IDs, arXiv URLs, S2 paper IDs, S2 URLs, or DOIs |
| `--no_pdf` | Skip PDF download |
| `--force` | Re-fetch papers that already have a note in the vault |

### Examples

```bash
# Import by arXiv ID
obsidian-import 2408.16532

# Import by arXiv URL
obsidian-import https://arxiv.org/abs/1706.03762

# Import by Semantic Scholar URL
obsidian-import https://www.semanticscholar.org/paper/ebdbded60f48131ed7ba73807c3c086993a96f89

# Import by DOI
obsidian-import DOI:10.18653/v1/N18-3011

# Import multiple papers, skip PDF download
obsidian-import 2408.16532 1706.03762 --no_pdf

# Re-fetch a paper that already has a note
obsidian-import 2408.16532 --force
```

## Clipping web pages

`obsidian-clip` saves a page to `Clippings/` with the frontmatter of the Obsidian Web Clipper's default template. It extracts the page with the CLI of [Defuddle](https://github.com/kepano/defuddle), the library behind the Web Clipper:

```bash
npm install -g defuddle
obsidian-clip https://example.com/some-article [<url> ...]
```

For pages the server cannot load (paywalls, logins, bot checks), `obsidian-clip` uses a Wayback Machine snapshot taken the same day if there is one. Otherwise pass a page saved from your browser as `.html`, or a note saved from the Web Clipper as `.md`: `obsidian-clip saved-page.html`. A URL that is already the `source` of a note in `Clippings/` is skipped. X posts are saved under `https://x.com/<handle>/status/<id>` whichever host or share suffix the link had, and titled with the handle and the post's opening words. A Wikipedia article is saved as `<title> - Wikipedia.md`, since its page title lacks the suffix and the bare title would collide with your own note on the topic. A Hugging Face model page (`https://huggingface.co/<org>/<repo>`) is titled `<org>/<repo> · Hugging Face`, as the Web Clipper titles it, with the org as author. It is saved under that URL with the repo id spelled as the repo spells it and without a trailing slash or query, so links that differ only in those match the same note. Its body is the repo's `README.md`, with the card's YAML front matter dropped and relative links and images pointed at the repo. The README of a gated or private model needs a login, so such a page, or one whose README cannot be fetched, is extracted with Defuddle instead. A saved `.html` of a model page is built from the README too when it can be fetched. When Defuddle returns a page as one long unformatted line, because it fell back to the page's JSON-LD `articleBody`, `obsidian-clip` extracts the page again without that text and logs a warning with both word counts: the second extraction leaves out content the page hides, such as carousel slides. If the second extraction fails or is no better, the unformatted note is saved with a warning. Pages that need JavaScript or a login to render yield no content and fail, as they do in the Web Clipper.

## Telegram bot

`arxivbot-telegram` watches a Telegram chat or channel and routes every link or identifier posted to it:

- **Papers** (arXiv URLs and IDs, DOIs and publisher links containing one, Semantic Scholar URLs, Hugging Face and alphaXiv paper pages) are imported as by `obsidian-import`. A paper link that cannot be found is clipped instead.
- **Any other link** is clipped as by `obsidian-clip`, and so is a `.html` page or Web Clipper `.md` note sent as a file.

A page the server cannot get (a bot check, a login, no content) is clipped from a Wayback Machine snapshot taken the same day if there is one. Otherwise it goes on a clip queue, pinned in the channel and listed in `Clip Queue.md`, until you clip it from a browser; `/pending` lists it and `/done <number>` drops a page. See [the clip queue](docs/telegram-bot-setup.md#the-clip-queue).

Each paper or page becomes its own commit in the vault, containing only the files it wrote, and each post ends with one push. By default every imported paper is also analyzed with `claude -p` and the analysis appended to its note; set `ARXIVBOT_TELEGRAM_ANALYZE=0` to only import (PDFs are then not downloaded either).

### Setup

Create a bot with [@BotFather](https://t.me/BotFather) and a private channel, then on the host that holds the vault run:

```bash
OBSIDIAN_VAULT_DIR=~/journal arxivbot-telegram-setup --service
```

It checks the token, prints a link that adds the bot to your channel as an admin, finds the channel's chat ID from a test post, writes `~/.config/arxivbot/credentials.env` and, with `--service`, installs a systemd user service. [docs/telegram-bot-setup.md](docs/telegram-bot-setup.md) walks through every step, the manual alternative and troubleshooting.

## Directory structure

```
.
├── CHANGELOG.md
├── README.md
├── arxivbot/
│   ├── __init__.py
│   ├── arxiv_api.py
│   ├── clip_queue.py
│   ├── constants.py
│   ├── find_arxiv_links.py
│   ├── identifiers.py
│   ├── obsidian_importer.py
│   ├── paper_index.py
│   ├── s2_api.py
│   ├── telegram_bot.py
│   ├── telegram_setup.py
│   ├── web_clipper.py
│   └── utils.py
├── credentials_template.env
├── docs/
│   └── telegram-bot-setup.md
├── plans/
│   ├── additional_features.md
│   ├── ai_summary_generation.md
│   ├── feature_requests.md
│   ├── resources.md
│   └── s2_api_migration_reference.md
├── pyproject.toml
├── tests/
└── uv.lock
```

## Development

Install pre-commit hooks:

```bash
pre-commit install
```

Lint and format with [ruff](https://github.com/astral-sh/ruff):

```bash
ruff check --fix .
ruff format .
```

## Resources

See [`plans/resources.md`](plans/resources.md) for a full list of references and related projects.
