"""Sphinx configuration for the pipx documentation."""

from __future__ import annotations

import importlib
import inspect
import os
import sys
from datetime import UTC, datetime
from html import escape as html_escape
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from docutils import nodes
from sphinx_design.shared import PassthroughTextElement
from sphinxcontrib.mermaid import mermaid

if TYPE_CHECKING:
    from sphinx.application import Sphinx
    from sphinx.util.typing import ExtensionMetadata

_REPO_ROOT: Final[Path] = Path(__file__).parent.parent

sys.path.insert(0, str(Path(__file__).parent / "_ext"))

project: Final[str] = "pipx"
author: Final[str] = "pipx contributors"
project_copyright: Final[str] = f"{datetime.now(tz=UTC):%Y}, pipx contributors"
release = distribution_version("pipx")
version = ".".join(release.split(".")[:2])

# Recipes across the how-to guides share one implicit import, so set it up once for every doctest group.
doctest_global_setup: Final[str] = "import pipx"

extensions = [
    "sphinx_llm.txt",
    "sphinx.ext.autodoc",
    "sphinx.ext.autosectionlabel",  # reference any section by its title, scoped per document to keep labels unique
    "sphinx.ext.doctest",  # run the testcode/testoutput examples so the docs cannot drift from the code
    "sphinx.ext.intersphinx",  # cross-link names into the CPython docs
    "sphinx.ext.linkcode",  # link each documented Python object to its source on GitHub
    "notfound.extension",  # a versioned 404 page that keeps its links absolute
    "sphinx_argparse_cli",  # generate the CLI reference from pipx.main.build_parser so it cannot drift
    "sphinx_autodoc_typehints",
    "sphinx_codeautolink",  # turn the names in code and doctest blocks into links to the reference
    "sphinx_copybutton",
    "sphinx_design",  # the card grid on the landing page
    "sphinx_issues",  # the :issue:/:pr: roles used in the changelog and notes
    "sphinx_last_updated_by_git",  # stamp each page with the date of its last git edit
    "sphinx_reredirects",  # 301 old URLs to their new home after a page moves
    "sphinx_sitemap",  # emit sitemap.xml over the built pages
    "sphinxcontrib.mermaid",  # the .. mermaid:: directive used across the explanation diagrams
    "sphinxcontrib.towncrier.ext",  # render unreleased news fragments as a draft changelog section
    "sphinxext.opengraph",  # OpenGraph tags so shared links preview well
    "llms_txt",  # generate llms.txt and llms-full.txt from the built tree at build-finished (docs/_ext)
]

html_theme: Final[str] = "furo"
html_title: Final[str] = "pipx"
# the logo is the pipx wordmark, so furo need not repeat the project name beside it in the sidebar
html_theme_options = {"sidebar_hide_name": True}
html_static_path = ["_static"]
html_css_files = ["custom.css"]
html_logo: Final[str] = "_static/logo.svg"
html_favicon: Final[str] = "_static/logo.svg"
# Read the Docs sets the versioned canonical URL; the fallback keeps canonical links and the sitemap working on a local
# or CI build. Sphinx emits a <link rel="canonical"> per page from this, and the sitemap and OpenGraph tags reuse it.
html_baseurl = os.environ.get("READTHEDOCS_CANONICAL_URL", "https://pipx.pypa.io/latest/")

# sphinx-sitemap reuses html_baseurl; the URL already carries the version segment, so the per-page scheme is the bare
# page path. sphinxext-opengraph and sphinx-notfound-page derive their absolute URLs from the same base.
sitemap_url_scheme: Final[str] = "{link}"
ogp_site_url = html_baseurl
notfound_urls_prefix = urlsplit(html_baseurl).path

# autosectionlabel would collide on identical section titles across pages (several guides open with a "Verify it
# worked" heading), so scope each label to its document and only label the top two heading levels.
autosectionlabel_prefix_document: Final[bool] = True
autosectionlabel_maxdepth: Final[int] = 2

# codeautolink threads the names in one page's code blocks together, so a name bound in an early block still resolves in
# a later one.
codeautolink_concat_default: Final[bool] = True

# The console blocks keep a literal "$ " prompt so Pygments detects the prompt and highlights the command after it
# (custom.css restyles that glyph). Strip the prompt on copy and drop the output lines, so the clipboard holds only the
# command. The trailing space keeps the match from catching shell variables like $HOME.
copybutton_prompt_text: Final[str] = "$ "
copybutton_prompt_is_regexp: Final[bool] = False

# Read the Docs builds from a shallow clone, so sphinx-last-updated-by-git cannot see far enough back to stamp some
# pages and warns "Git clone too shallow"; under -W that would fail the build. The stamp still resolves for pages within
# the clone depth and degrades to the build date otherwise.
suppress_warnings = ["git.too_shallow"]

# sphinx-reredirects maps a moved page's old docname to its new location; add an entry here whenever a page's path
# changes.
redirects: Final[dict[str, str]] = {
    "explanation/making-packages-compatible": "../how-to/make-packages-compatible.html",
}

intersphinx_mapping = {"python": ("https://docs.python.org/3", None)}
nitpicky: Final[bool] = True
always_document_param_types: Final[bool] = True
python_use_unqualified_type_names: Final[bool] = True
autodoc_member_order: Final[str] = "bysource"

issues_github_path: Final[str] = "pypa/pipx"
towncrier_draft_autoversion_mode: Final[str] = "draft"
towncrier_draft_include_empty: Final[bool] = True
towncrier_draft_working_directory = _REPO_ROOT


def linkcode_resolve(domain: str, info: dict[str, str]) -> str | None:
    if domain != "py" or not info["module"]:
        return None
    try:
        target = importlib.import_module(info["module"])
    except ImportError:
        return None
    for part in info["fullname"].split("."):
        target = getattr(target, part, None)
    try:
        unwrapped = inspect.unwrap(target)
        lines, start = inspect.getsourcelines(unwrapped)
        relative: Final[Path] = Path(inspect.getsourcefile(unwrapped)).resolve().relative_to(_REPO_ROOT)
    except (TypeError, OSError, ValueError):
        return None
    ref: Final[str] = os.environ.get("READTHEDOCS_GIT_IDENTIFIER", "main")
    return f"https://github.com/pypa/pipx/blob/{ref}/{relative.as_posix()}#L{start}-L{start + len(lines) - 1}"


def setup(app: Sphinx) -> ExtensionMetadata:
    app.connect("html-page-context", _add_page_description)
    app.connect("doctree-resolved", _render_markdown_nodes)
    return {"parallel_read_safe": True, "parallel_write_safe": True}


def _add_page_description(
    _app: Sphinx,
    _pagename: str,
    _templatename: str,
    context: dict[str, str],
    doctree: nodes.document | None,
) -> None:
    # a <meta name="description"> from the first paragraph gives search results a readable summary
    if doctree is None:
        return
    for paragraph in doctree.findall(nodes.paragraph):
        if not (text := " ".join(paragraph.astext().split())):
            continue
        limit: Final[int] = 160
        summary: Final[str] = text if len(text) <= limit else f"{text[: limit - 1].rstrip()}…"
        tag: Final[str] = f'<meta name="description" content="{html_escape(summary, quote=True)}" />'
        context["metatags"] = f"{context.get('metatags', '')}\n    {tag}"
        return


def _render_markdown_nodes(app: Sphinx, tree: nodes.document, _docname: str) -> None:
    if app.builder.format != "markdown":
        return
    for diagram in tree.findall(mermaid):
        diagram.replace_self(nodes.literal_block("", diagram["code"], language="mermaid"))
    for card in tree.findall(PassthroughTextElement):
        card.replace_self(nodes.paragraph("", "", *card.children))
    # A credit inside the block quote runs into the next testimonial in Markdown.
    for attribution in list(tree.findall(nodes.attribution)):
        quote = attribution.parent
        quote.remove(attribution)
        quote.parent.insert(quote.parent.index(quote) + 1, nodes.paragraph("", "— ", *attribution.children))


markdown_http_base = os.environ.get("READTHEDOCS_CANONICAL_URL", "")
