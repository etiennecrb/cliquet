"""The SDK as a sandbox installs it: an archive of its source, and the hash of its code."""

import gzip
import io
import tarfile
import threading
from collections.abc import Mapping
from pathlib import Path

from cliquet.scaffold import local_sdk, sdk_code_hash, sdk_files

from .errors import SandboxFault


def tar_of(files: Mapping[str, bytes]) -> bytes:
    """A tar of these files by name, with fixed metadata, as Docker's archive call takes."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in sorted(files):
            info = tarfile.TarInfo(name)
            info.size = len(files[name])
            info.mtime = 0
            info.mode = 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            archive.addfile(info, io.BytesIO(files[name]))
    return buffer.getvalue()


def sdk_archive(root: Path) -> bytes:
    """The SDK's source as a `.tar.gz`: what a sandbox needs to install it."""
    return gzip.compress(tar_of(sdk_files(root)), mtime=0)


class SdkArchive:
    """The hash of the SDK's code, and its archive, each made once and only when first asked
    for: the same for every owner.

    A sandbox is set up again only when the hash changes, so a change to the SDK's other
    files, such as the renderer's, leaves every sandbox as it is, and the archive is built
    only once one is set up.
    """

    def __init__(self, root: Path | None = None) -> None:
        self._root = root
        self._hash: str | None = None
        self._archive: bytes | None = None
        self._guard = threading.Lock()

    def hash(self) -> str:
        """The hash of the code of the SDK in `root`, or in this server's checkout."""
        with self._guard:
            if self._hash is None:
                self._hash = sdk_code_hash(self._sdk())
            return self._hash

    def archive(self) -> bytes:
        """The archive of the SDK in `root`, or in this server's checkout."""
        with self._guard:
            if self._archive is None:
                self._archive = sdk_archive(self._sdk())
            return self._archive

    def _sdk(self) -> Path:
        root = self._root or local_sdk()
        if root is None:
            raise SandboxFault("the server must run from a checkout of Cliquet to set up a sandbox")
        return root
