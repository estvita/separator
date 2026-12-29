"""Sphinx settings of the documentation site (Read the Docs, .readthedocs.yaml).

The pages stay plain Markdown that GitHub shows as well; docs/index.md is the menu of the site.
"""

import os

project = "Separator"
author = "estvita"
copyright = "2024–2026, estvita"

extensions = ["myst_parser"]
# As on GitHub: bare URLs are links, headings have anchors.
myst_enable_extensions = ["linkify"]
myst_linkify_fuzzy_links = False
myst_heading_anchors = 3
# Quotes and dashes in the examples stay as written: people copy them.
smartquotes = False

# Rules for the development of this repository, not documentation of the product: read on GitHub.
exclude_patterns = ["_build", "compatibility.md", "development.md", "placements.md"]

html_theme = "furo"
html_title = "Separator"
html_baseurl = os.environ.get("READTHEDOCS_CANONICAL_URL", "")
html_theme_options = {
    "source_repository": "https://github.com/estvita/separator/",
    "source_branch": "main",
    "source_directory": "docs/",
}
