"""The worker: runs one app's code on the files it is given.

`Worker`, in `engine`, is the SDK's engine: `Runtime` keeps the app's history in git and hands
the code to it. The server's engine does the same work in a sandbox, where `pipe` puts a worker
in a process of the app's own, `python -m cliquet.worker`. A worker never checks roles.
"""

from .engine import Worker
from .pipe import handle, main, serve

__all__ = ["Worker", "handle", "main", "serve"]
