#!/usr/bin/env python3
"""Call the running app's API without showing the sign-in token.

    python3 scripts/api.py GET /api/themes
    python3 scripts/api.py PUT /api/themes/my-chat '{"title": "New title"}'
    python3 scripts/api.py POST /api/themes - < body.json

The token goes only to 127.0.0.1, and is replaced with *** if a response contains it.
Uses port 8765, or LLMD_PORT if set. Exit code 1 when the call fails.
"""
import http.client
import os
import sys
from pathlib import Path

SECRET_FILE = Path(__file__).resolve().parent.parent / "chats" / ".app-secret"


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3) or not argv[1].startswith("/api/"):
        print(__doc__, file=sys.stderr)
        return 2
    method, path = argv[0].upper(), argv[1]
    body = None
    if len(argv) == 3:
        body = sys.stdin.buffer.read() if argv[2] == "-" else argv[2].encode()
    try:
        secret = SECRET_FILE.read_text().strip()
    except OSError as e:
        print(f"Can't read the sign-in token: {e.strerror}. Has the app been started?", file=sys.stderr)
        return 1
    if not secret:
        print("The sign-in token is empty. Restart the app to make a new one.", file=sys.stderr)
        return 1

    port = int(os.environ.get("LLMD_PORT", "8765"))
    headers = {"Host": f"localhost:{port}", "Origin": f"http://localhost:{port}",
               "Cookie": f"ld_session={secret}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    # http.client uses no proxy and follows no redirects, so the token can't leave this computer
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        print(f"HTTP {resp.status}", file=sys.stderr)
        for line in resp:  # line by line, so event streams show up as they arrive
            sys.stdout.buffer.write(line.replace(secret.encode(), b"***"))
            sys.stdout.buffer.flush()
    except (OSError, http.client.HTTPException) as e:
        print(f"Call failed: {type(e).__name__}. Is the app running on port {port}?", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0 if resp.status < 400 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
