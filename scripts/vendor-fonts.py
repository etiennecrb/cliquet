"""Copy Inter and Inter Tight into the server and the website, for the console's and the
website's text and headings: the site's `--cq-font` and `--cq-site-font-display` name them.

Run it again only to upgrade them, from Google Fonts, which serves each as one variable font
per subset of characters:

    uv run python scripts/vendor-fonts.py

It keeps the Latin and Latin Extended subsets, in every weight, as Google serves the same file
whatever range is asked, and each family's licence, the SIL Open Font License, then writes
`fonts.css`, whose rules name the files beside it. A browser fetches Latin Extended only for a
page with a character from it. Each font's name has its family's version, as the website keeps
its vendored files for a year, except `fonts.css`, which the pages link to by its name.
"""

import re
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).parents[1]
TARGETS = (
    ROOT / "packages/server/src/cliquet_server/static/vendor/fonts",
    ROOT / "website/public/vendor/fonts",
)
# Each family, by its name on Google Fonts.
FAMILIES = ("Inter", "Inter Tight")
SUBSETS = ("latin-ext", "latin")
# Google Fonts serves woff2 only to a browser it knows.
AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0"
LICENCE = "https://raw.githubusercontent.com/google/fonts/main/ofl/{folder}/OFL.txt"
# One of Google's rules: the subset's name in a comment, then its @font-face.
RULE = re.compile(r"/\* ([\w-]+) \*/\s*@font-face \{(.*?)\}", re.S)
HEADER = """/* Inter and Inter Tight, from Google Fonts, written by scripts/vendor-fonts.py. Each is
   one variable font per subset, under the SIL Open Font License: see *-LICENSE. */
"""


def fetch(url: str) -> bytes:
    """The body at `url`, asked for as a browser does."""
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT})) as r:
        return r.read()


def slug(family: str) -> str:
    """A family's name in a file's: `Inter Tight` is `inter-tight`."""
    return family.lower().replace(" ", "-")


def main() -> None:
    """Download each family's subsets and licence, then write them and `fonts.css`."""
    query = "&".join(f"family={family.replace(' ', '+')}:wght@100..900" for family in FAMILIES)
    css = fetch(f"https://fonts.googleapis.com/css2?{query}&display=swap").decode()
    files: dict[str, bytes] = {}
    rules = []
    for subset, body in RULE.findall(css):
        if subset not in SUBSETS:
            continue
        family = re.search(r"font-family: '([^']+)'", body)
        url = re.search(r"url\((https://fonts\.gstatic\.com/s/(\w+)/(v\d+)/[\w-]+\.woff2)\)", body)
        if family is None or url is None:
            raise SystemExit(f"Google Fonts answered a rule this script can't read:\n{body}")
        name = f"{slug(family[1])}-{url[3]}-{subset}.woff2"
        files[name] = fetch(url[1])
        if not files[name].startswith(b"wOF2"):
            raise SystemExit(f"{url[1]} isn't a woff2 font")
        licence = f"{slug(family[1])}-LICENSE"
        if licence not in files:
            files[licence] = fetch(LICENCE.format(folder=url[2]))
            if b"SIL Open Font License, Version 1.1" not in files[licence]:
                raise SystemExit(f"{family[1]}'s licence isn't the SIL Open Font License")
        source = body.replace(f"url({url[1]})", f"url({name})").strip()
        rules.append(f"/* {family[1]}, {subset} */\n@font-face {{\n  {source}\n}}\n")
    if len(rules) != len(FAMILIES) * len(SUBSETS):
        raise SystemExit(f"Google Fonts answered {len(rules)} of the fonts this script asks for")
    files["fonts.css"] = (HEADER + "\n".join(rules)).encode()
    for target in TARGETS:
        target.mkdir(parents=True, exist_ok=True)
        # Each file is written beside the folder, then moved in whole, so a failed write leaves
        # the fonts as they were; then the files of an earlier version go, and nothing else.
        with tempfile.TemporaryDirectory(dir=target.parent) as staging:
            for name, content in files.items():
                (Path(staging) / name).write_bytes(content)
            for name in files:
                (Path(staging) / name).replace(target / name)
        for old in [*target.glob("*.woff2"), *target.glob("*-LICENSE")]:
            if old.name not in files:
                old.unlink()
    print("\n".join(f"{name}: {len(content):,} bytes" for name, content in sorted(files.items())))


if __name__ == "__main__":
    main()
