# Choose Your Agent

The conversational agent normally talks to a model running on your own Mac (a local
"vllm-mlx" server on port 6060). You can point it at a hosted model instead, such as
OpenAI (ChatGPT), xAI (Grok), or Google (Gemini). This guide shows how.

You need three things:

1. **An API key** from the provider. This is a long secret string that works like a password.
2. **The provider's address** (called the *base URL*).
3. **A model name** that the provider offers.

You do not need to change any code. Everything is set in one file, `settings.py`, plus one
line in your terminal for the key.

---

## Step 1: Get an API key

Sign in to the provider's developer site and create a key. Copy it somewhere safe. Most
sites show the key only once.

| Provider  | Where to create a key                    |
|-----------|------------------------------------------|
| OpenAI    | https://platform.openai.com/api-keys     |
| xAI Grok  | https://console.x.ai                     |
| Google    | https://aistudio.google.com/apikey       |

Hosted providers charge per use. Add a payment method or credits on their site, or your
requests will fail.

**Treat the key like a password.** Do not paste it into chat, email, or any file that goes
into git.

---

## Step 2: Edit `settings.py`

Open `conversational-agent/settings.py` in any text editor. Find the section that starts
with `# ── LLM ──`. Change the quoted text inside these lines:

```python
LLM_BASE_URL = os.getenv("LLM_BASE_URL",  "http://localhost:6060/v1")
LLM_MODEL    = os.getenv("LLM_MODEL","mlx-community/Qwen3.8-27B-4bit")
```

and, a few lines further down:

```python
LLM_EXTRA_BODY_TUNING = os.getenv("LLM_EXTRA_BODY_TUNING", "true").lower() == "true"
```

Change only the **second** quoted value on each line. Leave everything else as it is.

### Values for each provider

| Provider  | Base URL (2nd value of `LLM_BASE_URL`)                       | Example model (2nd value of `LLM_MODEL`) |
|-----------|--------------------------------------------------------------|------------------------------------------|
| OpenAI    | `https://api.openai.com/v1`                                  | `gpt-5-nano`                             |
| xAI Grok  | `https://api.x.ai/v1`                                        | `grok-4.7`                               |
| Google    | `https://generativelanguage.googleapis.com/v1beta/openai/`   | `gemini-3.8-flash`                       |

These names were checked against each provider's documentation in October 2026. Providers
rename and retire models often. If you get a "model not found" error, check the provider's
model list and copy the exact name:

- OpenAI: https://developers.openai.com/api/docs/models
- xAI: https://docs.x.ai/docs/models
- Google: https://ai.google.dev/gemini-api/docs/models

**Anthropic (Claude) does not work with this app yet.** Current Claude models reject two
settings the app's code uses: a temperature below 1, and forcing the model to call a tool.
You can set the temperatures to 1 (see the `LLM_TEMPERATURE_...` lines below), but you cannot
turn off the forced tool call.

For **every** hosted provider, also change `LLM_EXTRA_BODY_TUNING` from `"true"` to
`"false"`. The `"true"` setting sends extra options that only the local server understands.
Hosted providers reject them.

### Example: switching to Grok

Before:

```python
LLM_BASE_URL = os.getenv("LLM_BASE_URL",  "http://localhost:6060/v1")
LLM_MODEL    = os.getenv("LLM_MODEL","mlx-community/Qwen3.8-27B-4bit")
...
LLM_EXTRA_BODY_TUNING = os.getenv("LLM_EXTRA_BODY_TUNING", "true").lower() == "true"
```

After:

```python
LLM_BASE_URL = os.getenv("LLM_BASE_URL",  "https://api.x.ai/v1")
LLM_MODEL    = os.getenv("LLM_MODEL","grok-4.7")
...
LLM_EXTRA_BODY_TUNING = os.getenv("LLM_EXTRA_BODY_TUNING", "false").lower() == "true"
```

Save the file.

---

## Step 3: Give the app your key

`settings.py` also has an `LLM_API_KEY` line. **Do not type your key into that file.** The
file is tracked by git, so the key could end up shared with everyone who sees the project.

Give the key to the app through the terminal instead. Open Terminal, go to the
`conversational-agent` folder, and type:

```bash
export LLM_API_KEY="paste-your-key-here"
```

This lasts until you close that Terminal window. Run it again each time you open a new one.

---

## Step 4: Start the app

Do **not** use `launch.sh` with a hosted provider. That script waits for the local model
server to start, and with a hosted provider it would wait forever.

In the same Terminal window where you ran `export`, start the app directly:

```bash
venv/bin/python app.py --web-port 9026 -U redis://localhost:6379
```

Change the `-U` address if your Dragonfly database is somewhere else (use the same address
you would give `launch.sh`). Then open http://localhost:9026 in your browser.

---

## Switching back to the local model

Undo the Step 2 edits:

- `LLM_BASE_URL` back to `"http://localhost:6060/v1"`
- `LLM_MODEL` back to your local model name (the `MODEL=` line in `launch.sh`)
- `LLM_EXTRA_BODY_TUNING` back to `"true"`

Then use `launch.sh` as usual. The local server ignores the API key, so you can leave it set.

---

## Try a provider without editing the file

You can also set these values in Terminal. This leaves `settings.py` untouched, and the
settings last only until you close the window:

```bash
export LLM_BASE_URL="https://api.openai.com/v1"
export LLM_MODEL="gpt-5-nano"
export LLM_API_KEY="paste-your-key-here"
export LLM_EXTRA_BODY_TUNING="false"
# gpt-5-nano only accepts a temperature of 1:
export LLM_TEMPERATURE_CHAT="1"
export LLM_TEMPERATURE_EXTRACTION="1"
export LLM_TEMPERATURE_TOOLS="1"
venv/bin/python app.py --web-port 9026 -U redis://localhost:6379
```

Values set with `export` take priority over the values in `settings.py`.

---

## When something goes wrong

The error appears in the Terminal window running the app.

| Message mentions…                          | What it means and what to do                                                                         |
|--------------------------------------------|------------------------------------------------------------------------------------------------------|
| `401`, `Unauthorized`, `invalid api key`   | The key is wrong or missing. Run the `export LLM_API_KEY=...` line again in the same window.         |
| `402`, `429`, `quota`, `billing`, `credits`| Your provider account needs credits or a payment method, or you sent too many requests too quickly.  |
| `404`, `model not found`                   | The model name is misspelled or retired. Copy the exact name from the provider's model list.         |
| `400` and `repetition_penalty`             | `LLM_EXTRA_BODY_TUNING` is still `"true"`. Change it to `"false"` (Step 2).                          |
| `400` and `temperature`                    | The model only accepts a temperature of 1 (GPT-5 models such as `gpt-5-nano` do this). Run the three `export LLM_TEMPERATURE_...="1"` lines from "Try a provider without editing the file" and start the app again. |
| `400` and `tool_choice`                    | The model does not accept the settings this app uses. Pick a different model.                        |
| `400` and `max_tokens` or `max_completion_tokens` | The model allows fewer output tokens. Run `export TOKEN_LIMIT="8192"` and start the app again. |
| `Connection refused` or the page never loads | Check the base URL for typos, and check that you started `app.py` directly instead of `launch.sh`. |

---

## Good to know

- **Your questions and data leave your computer.** With a hosted provider, every prompt,
  plus any database results the agent reads, is sent to that company. Do not use a hosted
  provider with data that must stay private.
- **Only the chat model moves.** The search embeddings (`EMBEDDING_MODEL`) still run on your
  Mac and need no key.
- **The provider must speak the OpenAI format.** All three providers above do. Many others do
  too (for example, OpenRouter, Groq, Together, Mistral). Look for "OpenAI-compatible" in
  their documentation, then use the base URL they give.
