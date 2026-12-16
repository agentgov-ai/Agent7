"""Agent7 proxies: MCP tool gateway and OpenAI-compatible LLM gateway.

Modules: ``tokens`` (short-lived access tokens), ``policy`` (gateway pre-checks
over the shared ACAP decision), ``mcp`` and ``llm`` (the two proxies), ``store``
(proxy tables), ``upstream`` (the only outbound HTTP), ``router`` (HTTP routes).

Environment variables (none has a default that enables a call):

* ``AGENT7_PROXY_SIGNING_KEY``      32+ characters. Without it, tokens are not issued.
* ``AGENT7_PROVIDER_KEY_OPENAI``    provider key, read on the Agent7 side only.
* ``AGENT7_PROVIDER_KEY_ANTHROPIC`` provider key, read on the Agent7 side only.
* ``AGENT7_OPENAI_BASE_URL`` / ``AGENT7_ANTHROPIC_BASE_URL``  optional, for testing or a compatible gateway.
"""
