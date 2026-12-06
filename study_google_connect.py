"""Authorize the Study planner from the computer with your web browser."""

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from study_google import GoogleError, SCOPES, token_request, validate_credentials


def authorize(client):
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            values = parse_qs(url.query)
            if url.path != "/" or not hmac.compare_digest(values.get("state", [""])[0], state):
                self.send_error(400, "Invalid authorization callback")
                return
            result.update(values)
            reply = b"Google authorization received. Close this tab and return to PowerShell."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect_uri = f"http://127.0.0.1:{server.server_port}/"
        query = urlencode({"client_id": client["client_id"], "redirect_uri": redirect_uri,
                           "response_type": "code", "scope": " ".join(SCOPES), "access_type": "offline",
                           "prompt": "consent", "state": state, "code_challenge": challenge,
                           "code_challenge_method": "S256"})
        url = "https://accounts.google.com/o/oauth2/v2/auth?" + query
        if not webbrowser.open(url):
            print("Open this authorization URL in your browser on this computer:")
            print(url)
        else:
            print("Authorize Calendar access in the browser. Waiting for up to five minutes.")
        deadline = time.monotonic() + 300
        server.timeout = 1
        while not result and time.monotonic() < deadline:
            server.handle_request()
    if not result.get("code"):
        raise ValueError("Google authorization was declined or timed out. Run the command again to retry.")
    tokens = token_request({"client_id": client["client_id"], "client_secret": client["client_secret"],
                            "redirect_uri": redirect_uri, "code": result["code"][0],
                            "code_verifier": verifier, "grant_type": "authorization_code"})
    credentials = {"client_id": client["client_id"], "client_secret": client["client_secret"],
                   "refresh_token": tokens.get("refresh_token"), "scopes": tokens.get("scope", "").split()}
    validate_credentials(credentials)
    return credentials


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client_json", type=Path, help="The Desktop app OAuth client JSON from Google Cloud")
    parser.add_argument("output", type=Path, help="A new private JSON file to upload in Study planner setup")
    args = parser.parse_args()
    if args.output.exists():
        parser.exit(1, "Choose a new output filename. The script does not overwrite existing connection files.\n")
    try:
        raw = json.loads(args.client_json.read_text(encoding="utf-8-sig"))
        client = raw.get("installed") if isinstance(raw, dict) else None
        if not isinstance(client, dict) or not all(isinstance(client.get(key), str) and client[key] for key in ("client_id", "client_secret")):
            raise ValueError("Download the JSON for a Google Desktop app OAuth client.")
        result = authorize(client)
        descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(result, output, indent=2)
        print(f"Created {args.output}. Upload it in Automation Hub → Study planner → Setup.")
    except (OSError, ValueError, GoogleError) as error:
        if isinstance(error, (OSError, json.JSONDecodeError)):
            parser.exit(1, "Could not read the OAuth client or write the connection file. Check both paths.\n")
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
