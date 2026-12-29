"""Connect a Claude subscription: python -m app.ai.setup

Runs Claude Code's own sign-in, which prints a token valid for one year, saves the
token to .env and makes one small call to check it.
"""

import subprocess
import sys
from getpass import getpass

from app.ai.check import check
from app.ai.claude_code import ClaudeCodeClient, clean_env, find_claude
from app.config import PROJECT_ROOT
from app.telegram_setup import update_env

PREFIX = "sk-ant-oat"
ATTEMPTS = 3


def main() -> int:
    command = find_claude()
    if command is None:
        print("Claude Code is not installed. See https://code.claude.com/docs/en/setup")
        return 1
    print("1. Open the link that appears, approve, and paste the code you get back here.")
    print(f"2. A long token starting with {PREFIX} is printed. Copy all of it.\n")
    env = clean_env("")
    del env["CLAUDE_CODE_OAUTH_TOKEN"]
    subprocess.run([command, "setup-token"], env=env, check=False)
    for _ in range(ATTEMPTS):
        token = "".join(getpass("\nPaste the token and press Enter (nothing is shown while you paste): ").split())
        if not token.startswith(PREFIX):
            print(f"That is not the token. It starts with {PREFIX}.")
        elif check(ClaudeCodeClient(token, command=command)):
            # The API key goes: one way to reach Claude is enough, and this one is not billed per call.
            update_env(PROJECT_ROOT / ".env", {"CLAUDE_CODE_OAUTH_TOKEN": token, "ANTHROPIC_API_KEY": ""})
            print("Connected and saved to .env. Restart the app to start using it.")
            return 0
        else:
            print("If part of the token was missed, copy it again: it can span two lines.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
