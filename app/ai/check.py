"""One tiny call to check the connection to Claude, the model name and structured outputs.

    python -m app.ai.check

Nothing is written to the database.
"""

import json
import sys

from app.ai.client import AiApiError, AiClient, response_cost
from app.ai.connect import client_from
from app.config import get_config

SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "language": {"type": "string"}},
    "required": ["ok", "language"],
    "additionalProperties": False,
}


def check(client: AiClient) -> bool:
    print(f"Calling {client.model}...")
    try:
        response = client.complete(
            "Answer in JSON.",
            [{"role": "user", "content": 'Set ok to true and language to the language of this word: "שלום"'}],
            SCHEMA,
            1000,
        )
    except AiApiError as exc:
        print(f"Failed ({exc.outcome}): {exc.message}")
        return False
    try:
        data = json.loads(response.text)
    except json.JSONDecodeError:
        print(f"Got a reply, but it is not JSON: {response.text!r}")
        return False
    print(f"Reply: {data} ({response.latency_ms} ms, est. ${response_cost(response)})")
    ok = isinstance(data, dict) and data.get("ok") is True
    print("OK. AI scoring will work." if ok else "Unexpected reply, check the model name.")
    return ok


def main() -> int:
    client = client_from(get_config())
    if client is None:
        print("Claude is not connected. Run: python -m app.ai.setup")
        return 1
    return 0 if check(client) else 1


if __name__ == "__main__":
    sys.exit(main())
