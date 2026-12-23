"""The sandbox: keeps versions of apps and runs their workers.

The server talks to this service over HTTP. It keeps app code and built environments under
one root, never app data: every call brings the files it needs. Each version gets one warm
worker process, started when first used. A person's program, an agent's code over an app's
functions, runs in a process of its own, with `cliquet.interpreter`, kept until it ends: it
pauses at each call, which the server answers.

App code runs as this service's own user, unless the service is given a launcher. Then every
owner has a Unix user of their own, and each process that runs their code is started through
the launcher, as that user and in namespaces of its own: `cliquet.launcher` says what that
wall holds. The service then reads and writes no file an owner's code can write.
"""

from .owners import OWNER_ID_HEADER
from .pool import WorkerPool, monty_binary
from .processes import MEMORY_LIMIT, Direct, Launched, Started, Starter
from .service import SHARD_HEADER, create_sandbox, gzipped_answers
from .versions import bundle_of, version_id

__all__ = [
    "MEMORY_LIMIT",
    "OWNER_ID_HEADER",
    "SHARD_HEADER",
    "Direct",
    "Launched",
    "Started",
    "Starter",
    "WorkerPool",
    "bundle_of",
    "create_sandbox",
    "gzipped_answers",
    "monty_binary",
    "version_id",
]
