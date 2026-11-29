"""Copy Chart.js into the SDK, for the page that draws every screen, and daisyUI into the server,
for its own pages, and into the website. Screens and the builder's panels are drawn by
Cliquet's fork of Oat, in the SDK's `renderer/oat/`, which this script leaves alone.

Run it again only to upgrade one of them, from the packages npm publishes:

    npm pack daisyui@5.8.1 chart.js@4.6.1 --pack-destination /tmp/vendor
    uv run python scripts/vendor-screens.py /tmp/vendor

Both are copied as they come: the server's pages and the website fill a whole window, so they
keep daisyUI's own breakpoints. After an upgrade of daisyUI, change the version the server's
`base.html` and the website's pages link to.
"""

import re
import sys
import tarfile
from pathlib import Path

from cliquet.vocabulary import CHART_JS

DAISYUI = "5.8.1"
ROOT = Path(__file__).parents[1]
TARGET = ROOT / "packages/sdk/src/cliquet/renderer"
SERVER = ROOT / "packages/server/src/cliquet_server/static/vendor"
WEBSITE = ROOT / "website/public/vendor"


def member(archive: Path, name: str) -> bytes:
    """A file of an npm package's archive, by its path inside the package."""
    with tarfile.open(archive) as tar:
        found = tar.extractfile(f"package/{name}")
        if found is None:
            raise SystemExit(f"{archive.name} has no {name}")
        return found.read()


def main(folder: str) -> None:
    source = Path(folder)
    daisyui = source / f"daisyui-{DAISYUI}.tgz"
    chart = source / f"chart.js-{CHART_JS}.tgz"
    css = member(daisyui, "daisyui.css").decode()
    if not css.startswith(f"/*! 🌼 daisyUI {DAISYUI} "):
        raise SystemExit(f"{daisyui.name} isn't daisyUI {DAISYUI}")
    for old in TARGET.glob("chart-*.umd.min.js"):
        old.unlink()
    script = member(chart, "dist/chart.umd.min.js")
    # The source map isn't shipped: drop the line that names it.
    script = re.sub(rb"\n?//# sourceMappingURL=\S+\s*$", b"\n", script)
    (TARGET / f"chart-{CHART_JS}.umd.min.js").write_bytes(script)
    (TARGET / "chartjs-LICENSE.md").write_bytes(member(chart, "LICENSE.md"))
    for whole in (SERVER, WEBSITE):
        for old in whole.glob("daisyui-*.css"):
            old.unlink()
        (whole / f"daisyui-{DAISYUI}.css").write_text(css)
        (whole / "daisyui-LICENSE").write_bytes(member(daisyui, "LICENSE"))
    written = [
        *sorted(TARGET.glob("chart*")),
        *sorted(SERVER.glob("daisyui*")),
        *sorted(WEBSITE.glob("daisyui*")),
    ]
    sizes = {str(path.relative_to(ROOT)): len(path.read_bytes()) for path in written}
    print("\n".join(f"{name}: {size:,} bytes" for name, size in sizes.items()))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
