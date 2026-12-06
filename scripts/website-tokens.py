"""Write the website's and the docs' copies of Cliquet's design tokens, from the SDK's one source.

The SDK's `renderer/tokens.css` sets Cliquet's colours, radii and fonts for the screens, the
server's pages, the website and its docs. The website is static files, so it serves a copy, and
the docs another, in their own folder, as `zensical serve` serves only the docs. Tests of the
server keep both equal. Run this after a change to the tokens, then draw the docs' diagrams
again with `scripts/docs-diagrams.py`, which takes its colours from the same tokens:

    uv run python scripts/website-tokens.py
"""

from pathlib import Path

from cliquet.views import tokens_css

WEBSITE = Path(__file__).parents[1] / "website"
COPIES = (WEBSITE / "public/tokens.css", WEBSITE / "docs/stylesheets/tokens.css")


def main() -> None:
    """Write the tokens, as the server serves them, into the website and its docs."""
    for copy in COPIES:
        copy.write_text(tokens_css())
        print(f"wrote {copy}")


if __name__ == "__main__":
    main()
