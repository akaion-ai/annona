# Codex through Annona

Annona serves OpenAI's Responses API on `POST /v1/responses`, the protocol
Codex CLI speaks (`wire_api = "responses"`, its only supported value). Every
Codex request goes through the same perimeter as Claude Code's
`/v1/messages`: identity, classification, the session's working set, rules,
`max_class`, hold, ledger and team report.

- **Public work** placed on a `kind: openai` substrate crosses byte for byte to
  `<endpoint>/responses` and the stream comes back untouched (reasoning,
  caching and tool calls keep working).
- **Restricted work** is translated to the local model and answered in the
  Responses format, streaming included. Codex's `apply_patch` (a freeform
  tool) is offered to the local model as a function with one `input` string.
- **Held** work is a `400` whose message starts with `Annona held this step`.
  Nothing is sent. Codex prints it and does not retry.

One Codex conversation is one session: Annona keys its working set on the
`session-id` (or older `session_id` / `conversation_id`) header Codex sends,
or on the body's `prompt_cache_key`. Once a conversation has carried restricted
material, it stays on the local model.

`/v1/chat/completions` is not served: Codex no longer speaks it.

## Configure Codex

In `~/.codex/config.toml`:

```toml
model_provider = "annona"
model = "gpt-5-codex"

[model_providers.annona]
name = "Annona"
base_url = "http://127.0.0.1:7070/v1"
wire_api = "responses"
# The developer's own key, forwarded only when the substrate has no company key.
env_key = "OPENAI_API_KEY"
# On a shared machine with identity.required, say who is asking:
env_http_headers = { "X-Forwarded-Email" = "ANNONA_EMAIL", "X-Annona-Proxy-Secret" = "ANNONA_PROXY_SECRET" }
```

`http_headers` sets static values instead (`http_headers = { "X-Forwarded-Email"
= "dev@example.com" }`); keep the proxy secret in `env_http_headers` so it is
read from the environment, not written in a file.

## Configure Annona

A `kind: openai` substrate with `max_class: public`, next to the local model.
A complete policy to copy is in
[`examples/codex/policy.yaml`](https://github.com/akaion-ai/annona/blob/main/examples/codex/policy.yaml):

```yaml
substrates:
  - id: openai
    kind: openai
    endpoint: https://api.openai.com/v1
    model: gpt-5-codex
    # api_key_env: TEAM_OPENAI_KEY   # one company key; default OPENAI_API_KEY
    jurisdiction: us
    max_class: public
    quality: 95
```

Keys follow the same rules as the Anthropic passthrough:

- if the variable named by `api_key_env` (default `OPENAI_API_KEY`) is set
  where Annona runs, that key is sent and the developer's is dropped. It is not
  lent to an anonymous caller from the network;
- otherwise the developer's own `Authorization` is forwarded as it is;
- with a `jwt` identity provider and no company key, nothing is forwarded: the
  bearer token is a company identity token, not an OpenAI key.

Signing in to Codex with a ChatGPT account does not work through Annona: that
login talks to ChatGPT's backend, not to the API. Use an API key.
