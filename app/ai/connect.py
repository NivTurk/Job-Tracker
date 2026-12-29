"""Pick how to reach Claude from .env: a subscription, an API key, or not at all."""

from app.ai.claude_code import ClaudeCodeClient
from app.ai.client import AiClient, ClaudeClient
from app.config import Config


def client_from(config: Config) -> AiClient | None:
    if token := config.claude_code_oauth_token.strip():
        return ClaudeCodeClient(token)
    if key := config.anthropic_api_key.strip():
        return ClaudeClient(key)
    return None
