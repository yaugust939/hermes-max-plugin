# Hermes MAX Messenger Plugin

Gateway platform adapter that connects [Hermes Agent](https://hermes-agent.nousresearch.com) to **[MAX Messenger](https://max.ru)** (the Russian messenger from VK, formerly ICQ) via the official Bot API.

Connect your AI agent to MAX — send and receive text, images, video, audio, files, and generate images — all from one gateway process.

## Features

- **Text messaging** — send and receive messages with Markdown support
- **Media** — inbound images/video/audio/files are downloaded and cached for the agent (vision / OCR / STT)
- **Outbound media** — agent can send images, files, audio, video, GIFs as native MAX attachments
- **Image generation** — optional `image_generate` tool override that routes through Alibaba Cloud **qwen-image** (DashScope MaaS)
- **Group chats** — works in MAX group chats and channels
- **Access control** — `allowlist`, `open`, or `pairing` (6-digit code) policies
- **Long polling** — `GET /updates` with marker-based pagination and exponential backoff
- **Admin commands** — `/mode`, `/approve`, `/approve_list` for the owner
- **Zero pip dependencies** — uses `aiohttp` (already bundled in Hermes)

## Installation

Copy the plugin into Hermes' plugin directory and restart the gateway:

```bash
# inside the Hermes container/install
mkdir -p plugins/platforms/max
cp -r <this-repo>/* plugins/platforms/max/
```

Then enable the platform in `config.yaml` (or set env vars):

```yaml
platforms:
  max:
    enabled: true
    extra:
      token: "YOUR_BOT_TOKEN"
      bot_id: "idXXXXXXXX_bot"
      owner_id: "YOUR_USER_ID"
      dm_policy: "allowlist"     # allowlist | open | pairing
      allow_from: ["YOUR_USER_ID"]
      group_policy: "open"
```

Or use env vars (the plugin's `env_enablement_fn` seeds config from these):

```
MAX_BOT_TOKEN=...
MAX_BOT_ID=idXXXXXXXX_bot
MAX_OWNER_ID=...
MAX_DM_POLICY=allowlist
MAX_GROUP_POLICY=open
```

Restart the gateway: `hermes gateway restart`

## Getting a bot token

1. Open the MAX Messenger app
2. Find the **Master Bot** (search "@masterbot")
3. Send `/newbot`, follow the instructions, pick a name
4. Copy the token and `bot_id` (e.g. `idXXXXXXXX_bot`) into the config

## Access policies

| Policy | Behavior |
|--------|----------|
| `allowlist` | Only user IDs in `allow_from` (plus owner) can message the bot |
| `open` | Anyone can message the bot |
| `pairing` | New users receive a 6-digit code; owner approves via `/approve <code>` |

Owner commands (sent to the bot in MAX):

| Command | Effect |
|---------|--------|
| `/mode` | Show current DM policy |
| `/mode open` / `/mode allowlist` / `/mode pairing` | Switch DM policy |
| `/approve <code>` | Approve a pairing request |
| `/approve_list` | List pending pairing requests |

## Image generation (qwen-image)

The plugin can override Hermes' built-in `image_generate` tool (FAL-based) to route through **Alibaba Cloud qwen-image** — handy if you already have a DashScope MaaS workspace key. Configure via env or config:

```
QWEN_IMAGE_API_KEY=sk-ws-...
QWEN_IMAGE_BASE_URL=https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1
```

The override is registered only when the key is present (`check_fn` passes), so the default FAL path is untouched otherwise. Models: `qwen-image-3.0` (default) and `qwen-image-3.0-pro`.

## Model providers (OpenAI / Anthropic / DeepSeek / Qwen)

The MAX plugin is transport-only — the agent's brain runs on any Hermes-supported LLM provider. Configure the one you have a key for in `config.yaml` under `providers`, then set `model.provider` to it.

```yaml
model:
  default: gpt-4o            # whichever model you want
  provider: openai           # openai | anthropic | deepseek | qwen_maas

providers:
  openai:
    api_key: "sk-..."                      # OpenAI or any OpenAI-compatible endpoint
    base_url: "https://api.openai.com/v1"  # custom base_url supported
    models: { gpt-4o: {} }

  anthropic:
    api_key: "sk-ant-..."                  # Anthropic key
    models: { claude-sonnet-4-5: {} }

  deepseek:
    api_key: "sk-..."                      # DeepSeek
    base_url: "https://api.deepseek.com"
    models: { deepseek-chat: {}, deepseek-reasoner: {} }

  qwen_maas:
    api_key: "sk-ws-..."                   # Alibaba Cloud DashScope MaaS workspace key
    base_url: "https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1"
    models: { qwen3.8-max: {}, qwen-image-3.0: {} }
```

> Every provider block is a standard Hermes provider — the MAX plugin just delivers messages. See `examples/config.yaml.example` for a complete file. You can also configure providers via env (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `DASHSCOPE_API_KEY`, …).

## How it works

```
MAX Bot API (platform-api2.max.ru)
    │  Long polling: GET /updates?marker={marker}&timeout=30
    ▼
MAXAdapter._poll_loop()
    │  parse flat Update {update_type, message:{sender, recipient, body}}
    ▼
handle_message(MessageEvent)  →  agent
    ▼
send() / send_media() → POST /messages?chat_id={id}
```

Media upload uses the two-step raw flow: `POST /uploads` → multipart upload → `POST /messages` with the attachment token (bypasses the SDK token-loss bug).

## Project layout

```
├── __init__.py          # register export
├── adapter.py           # MAXAdapter (polling, message handling, media, access control)
├── upload.py            # raw multipart media upload helpers
├── pairing.py           # pairing flow (6-digit code, /approve)
├── qwen_image.py        # optional image_generate override → qwen-image
├── plugin.yaml          # Hermes plugin manifest
└── examples/
    ├── config.yaml.example   # full config with providers (OpenAI/Anthropic/DeepSeek/Qwen)
    └── memory.example.md     # generic MEMORY.md / USER.md template
```

## Compatibility

- Hermes Agent (any recent version with the platform plugin system)
- `aiohttp` (bundled with Hermes)
- Python 3.10+

## License

MIT — see [LICENSE](LICENSE).
