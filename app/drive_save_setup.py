"""Let the app save created CVs to Google Drive. The OAuth client's JSON file goes to stdin:

    python -m app.drive_save_setup < client_secret.json

The client must be of the type "TVs and Limited Input devices". You approve on any device, by
entering a short code. The access covers only files this app creates.
"""

import json
import sys
import time

import httpx

from app.config import get_config
from app.search.sources import new_client
from app.services.drive_save import DEVICE_URL, FOLDER_NAME, SCOPE, TOKEN_URL, DriveSaver, SaveError, login_path, write_login


def read_client(text: str) -> tuple[str, str]:
    try:
        client = next(iter(json.loads(text).values()))
        return str(client["client_id"]), str(client["client_secret"])
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        raise SaveError("This is not an OAuth client file (JSON) from Google Cloud.") from None


def sign_in(http: httpx.Client, client_id: str, client_secret: str, sleep=time.sleep) -> str:  # type: ignore[no-untyped-def]
    """Show the code, wait for the approval, return the refresh token."""
    answer = http.post(DEVICE_URL, data={"client_id": client_id, "scope": SCOPE})
    if answer.status_code != 200:
        raise SaveError(f"Google refused the client ({answer.status_code}). "
                        'Is its type "TVs and Limited Input devices"?')
    device = answer.json()
    print(f"\nOpen {device['verification_url']} on any device and enter this code: {device['user_code']}\n", flush=True)
    wait, waited = int(device.get("interval", 5)), 0
    while waited < int(device["expires_in"]):
        sleep(wait)
        waited += wait
        answer = http.post(TOKEN_URL, data={
            "client_id": client_id, "client_secret": client_secret, "device_code": device["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        })
        data = answer.json()
        if answer.status_code == 200:
            return str(data["refresh_token"])
        if data.get("error") == "slow_down":
            wait += 5
        elif data.get("error") != "authorization_pending":
            raise SaveError(f"Google did not approve ({data.get('error', answer.status_code)}).")
    raise SaveError("The code expired. Run this again.")


def main() -> int:
    config = get_config()
    path = login_path(config)
    try:
        client_id, client_secret = read_client(sys.stdin.buffer.read().decode("utf-8-sig", errors="replace"))
        with new_client() as http:
            refresh_token = sign_in(http, client_id, client_secret)
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        config.ensure_dirs()
        login = {"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token}
        if old.get("client_id") == client_id and old.get("folder_id"):
            login["folder_id"] = old["folder_id"]
        write_login(path, login)
        DriveSaver(path).save("Connected", [])  # creates the folder
    except (SaveError, httpx.HTTPError) as exc:
        print(f"Not connected. {exc}")
        return 1
    print(f'Connected. Created CVs go to the folder "{FOLDER_NAME}" in your Drive. You can move it anywhere.')
    return 0


if __name__ == "__main__":
    sys.exit(main())
