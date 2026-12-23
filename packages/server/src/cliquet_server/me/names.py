"""The names of the person's tools, which their texts and answers give each other."""

from cliquet.tools import SCREEN_CALL

LIST, DESCRIBE, SHOW, ACCEPT, DECLINE, LEAVE, RUN = (
    "list_apps",
    "describe_app",
    "show_app",
    "accept_share",
    "decline_share",
    "leave_group",
    "execute",
)
# The tool a screen calls its app with: the app's own `screen_call`, relayed, which the model
# never sees.
SCREEN = SCREEN_CALL
# The tool that asks the person for a file an action takes, by the app's `ask_for_file`,
# and the one its panel sends the file to, which the model never sees.
ASK_FILE, UPLOAD_FILE = "ask_for_app_file", "upload_app_file"
