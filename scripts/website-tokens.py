"""Write the website's copy of Cliquet's design tokens, from the SDK's one source.

The SDK's `renderer/tokens.css` sets Cliquet's colours, radii and fonts for the screens, the
server's pages and the website. The website is static files, so it serves a copy, which a test
of the server keeps equal. Run this after a change to the tokens:

    uv run python scripts/website-tokens.py
"""

from pathlib import Path

from cliquet.views import tokens_css

WEBSITE = Path(__file__).parents[1] / "website/public/tokens.css"


def main() -> None:
    """Write the tokens, as the server serves them, into the website."""
    WEBSITE.write_text(tokens_css())
    print(f"wrote {WEBSITE}")


if __name__ == "__main__":
    main()
