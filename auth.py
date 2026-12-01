"""One-time Google sign-in from the terminal. Run: uv run auth.py

stdout is fine here: this script is never run as the MCP server.
"""
import sys

from google_auth import AuthError, get_credentials, token_path

if __name__ == "__main__":
    try:
        get_credentials(interactive=True)
    except AuthError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    print(f"Signed in. Token saved to {token_path()}")
