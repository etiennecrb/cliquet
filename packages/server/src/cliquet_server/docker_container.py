"""What an owner's sandbox container must be on this machine's Docker: its name and its volumes,
its limits, and whether one that is there is as this server would make it.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cliquet_server.db import SandboxInfo


@dataclass(frozen=True)
class ContainerSpec:
    """What this server asks of every owner's container."""

    # What the names of its containers and volumes start with.
    prefix: str
    # Where the daemon finds the folder of the sandboxes' sockets: a path on its machine, or the
    # volume the server's own container keeps them in. Each sandbox mounts only its owner's
    # subfolder.
    sockets_host: Path
    sockets_volume: str | None
    memory_mb: int

    def name(self, owner: str) -> str:
        """The name of this owner's container."""
        return f"{self.prefix}{owner}"

    def volume(self, owner: str) -> str:
        """The name of the volume this owner's app versions are kept in."""
        return f"{self.prefix}{owner}-root"

    def venv(self, owner: str) -> str:
        """The name of the volume the sandbox's own Python environment is kept in."""
        return f"{self.prefix}{owner}-venv"

    def host_config(self, owner: str) -> dict[str, Any]:
        """How the container runs: no network, no way up, a read-only root, and its own folders."""
        config: dict[str, Any] = {
            "NetworkMode": "none",
            "AutoRemove": False,
            "ReadonlyRootfs": True,
            # A scratch folder for Chromium, the previews and uv's cache, which the root lacks.
            "Tmpfs": {"/tmp": f"rw,size={max(64, self.memory_mb // 4)}m"},
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "Memory": self.memory_mb * 2**20,
            "Binds": [f"{self.volume(owner)}:/sandbox", f"{self.venv(owner)}:/app/.venv"],
        }
        if self.sockets_volume is None:
            config["Binds"].append(f"{self.sockets_host / owner}:/sock")
        else:
            config["Mounts"] = [
                {
                    "Type": "volume",
                    "Source": self.sockets_volume,
                    "Target": "/sock",
                    "VolumeOptions": {"Subpath": owner},
                }
            ]
        return config

    def labels(self, owner: str, sdk: str) -> dict[str, str]:
        """What the container is labelled with, set up for the SDK whose hash is `sdk`."""
        return {
            "cliquet.sandbox": "1",
            "cliquet.owner": owner,
            "cliquet.sdk": sdk,
            # The daemon may rewrite a bind path, so the folder is named here.
            "cliquet.sockets": self._sockets_label(owner),
        }

    def _sockets_label(self, owner: str) -> str:
        """Where this owner's sockets' folder is, as the daemon names it: a path or a volume's."""
        if self.sockets_volume is None:
            return str(self.sockets_host / owner)
        return f"volume:{self.sockets_volume}/{owner}"

    def as_made(self, info: SandboxInfo, found: dict[str, Any], wanted: str) -> bool:
        """Whether the container that is there is the one the owner's row describes, set up for
        this SDK as this server would, so that it is used as it is, running or stopped."""
        labels = (found.get("Config") or {}).get("Labels")
        return (
            info.sdk == wanted
            and info.name == self.name(info.login)
            and _created_before(found, info.ready_at)
            and isinstance(labels, dict)
            and labels.get("cliquet.sdk") == wanted
            and self._configured(found, info.login)
        )

    def _configured(self, found: dict[str, Any], owner: str) -> bool:
        """Whether the container has this version's limits, so an older one is made again."""
        host = found.get("HostConfig") or {}
        config = found.get("Config") or {}
        labels = config.get("Labels") or {}
        user = str(config.get("User") or "")
        security = host.get("SecurityOpt") or []
        wanted = self.host_config(owner)
        # A bind's source may be rewritten by the daemon, as Docker Desktop does: the target and
        # the two volumes' names are what can be compared, and the folder is in a label.
        mounted: dict[str, str] = {}
        for bind in host.get("Binds") or []:
            source, _, target = str(bind).rpartition(":")
            mounted[target] = source
        return (
            # An image that dropped its USER would run app code as root: refuse it.
            user not in ("", "root", "0")
            and not user.startswith("0:")
            and labels.get("cliquet.sockets") == self._sockets_label(owner)
            and mounted.get("/sandbox") == self.volume(owner)
            and mounted.get("/app/.venv") == self.venv(owner)
            and self._sockets_mounted(host, mounted, owner)
            and host.get("NetworkMode") == wanted["NetworkMode"]
            and host.get("ReadonlyRootfs") is True
            and (host.get("Tmpfs") or {}).get("/tmp") == wanted["Tmpfs"]["/tmp"]
            and set(host.get("CapDrop") or []) == set(wanted["CapDrop"])
            and ("no-new-privileges" in security or "no-new-privileges:true" in security)
            and host.get("Memory") == wanted["Memory"]
        )

    def _sockets_mounted(self, host: dict[str, Any], mounted: dict[str, str], owner: str) -> bool:
        """Whether the container mounts its owner's sockets' folder as this server would."""
        if self.sockets_volume is None:
            return "/sock" in mounted
        # Only the owner's subfolder: a container that mounts the whole volume is made again.
        return "/sock" not in mounted and any(
            one.get("Type") == "volume"
            and one.get("Source") == self.sockets_volume
            and one.get("Target") == "/sock"
            and (one.get("VolumeOptions") or {}).get("Subpath") == owner
            for one in host.get("Mounts") or []
        )


def _created_before(found: dict[str, Any], ready_at: datetime | None) -> bool:
    """Whether the container was made before the row was written, so the row describes it."""
    if ready_at is None:
        return False
    if ready_at.tzinfo is None:
        ready_at = ready_at.replace(tzinfo=UTC)
    created = found.get("Created")
    if not isinstance(created, str):
        return False
    try:
        made = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return False
    return made <= ready_at + timedelta(seconds=1)
