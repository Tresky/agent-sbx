import os

# The tests see host/defaults.conf only, never this setup's host/local.conf.
os.environ["SBX_LOCAL_CONF"] = os.devnull
# Nor this checkout's own templates (templates/local/, template/components/local/).
os.environ["SBX_IGNORE_LOCAL_TEMPLATES"] = "1"
# No Rex, even with the app on this Mac: a test that wants one patches sbxlib.rex.command.
os.environ["SBX_REX_COMMAND"] = ""
# The secrets go through `security`, which the tests fake, on every system.
# tests/test_secretstore.py covers the file store.
os.environ["SBX_SECRET_STORE"] = "keychain"
