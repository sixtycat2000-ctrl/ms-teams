"""Opt-in write smoke test. Only the first local drive lookup is forced to miss.

No cookies are modified by this test. The browser, subsequent drive probes,
upload, Teams send and receipt lookup all use the installed CLI's live services.
"""
import argparse
import io
import json
import tempfile
import time
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ms_teams import auth, cli, files
from ms_teams.config import STATE, CliError
from ms_teams.session import current_session, message_page


def run(args):
    out = io.StringIO()
    with redirect_stdout(out):
        try:
            cli.main(args)
        except SystemExit as exc:
            result = json.loads(out.getvalue())
            if exc.code:
                raise SystemExit(result.get("error", "CLI error")) from None
            return result
    raise SystemExit("Expected CLI output")


def smoke():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder, f"ms-teams-renewal-{uuid.uuid4().hex[:12]}.txt")
        path.write_text("OneDrive renewal smoke test. No action required.\n")
        args = ["send", "me", "--file", str(path), "--as-file", "--auto-refresh", "--agent", "ms-teams-smoke"]
        plan = run([*args, "--dry-run"])
        if plan["chat"] != "48:notes" or not plan["account"]:
            raise SystemExit("Expected self chat")
        probe = files._load_onedrive_session_once

        def first_miss(account):
            if first_miss.pending:
                first_miss.pending = False
                return None
            return probe(account)

        first_miss.pending = True
        with patch.object(files, "_load_onedrive_session_once", first_miss):
            result = run([*args, "--account", plan["account"]])
        if not STATE.drive_refresh.completed or result["chat"] != "48:notes":
            raise SystemExit("Could not confirm browser refresh or self chat. Do not resend automatically.")
        print("Browser refresh and upload completed. Checking self chat.", flush=True)
        session = current_session(auth.load_accounts(), plan["account"])
        for delay in (0, 2, 4, 8):
            time.sleep(delay)
            rows, _ = message_page(session, "48:notes", 20)
            matches = [row for row in rows if any(f["name"] == path.name for f in row.get("files", []))]
            if len(matches) == 1:
                print(json.dumps({"verified": True, "message_id": matches[0]["id"], "file": path.name}))
                return
        raise SystemExit("Upload sent, could not verify one matching attachment. Do not resend automatically.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send-to-self", required=True, action="store_true")
    parser.parse_args()
    try:
        smoke()
    except CliError as exc:
        raise SystemExit(exc.payload["error"]) from None
