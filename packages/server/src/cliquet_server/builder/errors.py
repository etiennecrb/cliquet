"""The errors the builder's tools raise for a request that can't be done."""

from cliquet_server.db import AppInfo


def no_such_app(app: str) -> str:
    """Why a builder's tool finds no app of the owner's named `app`, and how to find or start
    one."""
    return (
        f"You have no app named {app}. Call list_apps to see your apps, or start one with "
        f'build_app(app="{app}", code="builder.create()").'
    )


def not_shared_yet(app: str, group: str, published: bool) -> str:
    """Why a token limited to the group, which started the person's app, can't use it yet:
    the group doesn't have it."""
    when = "" if published else " once it is published"
    return (
        f"{app} isn't shared with the group {group} yet, so its members don't reach it, with "
        f"this token too: share_app shares it with the group{when}, when the person asks."
    )


def made_elsewhere(app: str, group: str) -> str:
    """Why a token limited to the group doesn't change the person's app the group has: it
    wasn't started for the group, so the token only uses it."""
    return (
        f"{app} wasn't started for the group {group}, so this token only uses it: its owner "
        "changes it from a private conversation."
    )


class BuilderError(Exception):
    """A tool can't do what was asked. The message says why, and what to call next."""


class LiveData(BuilderError):
    """A write to the data of an app that is published, as `info` says it is now."""

    def __init__(self, message: str, info: AppInfo) -> None:
        super().__init__(message)
        self.info = info

    def __reduce__(self) -> tuple[type, tuple[str, AppInfo]]:
        return type(self), (str(self), self.info)
