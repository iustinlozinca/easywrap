# easywrap `v0.1.1`

Lightweight, zero-dependency Linux sandbox launcher for running [OpenCode](https://opencode.ai/) (ACP) per-project inside [T3 Code](https://t3.codes/).

OpenCode's app-level permissions don't stop shell commands from reading files outside your repo, and T3's built-in OpenCode provider runs one shared daemon across all projects. **easywrap** wraps each project or Git worktree in its own [Bubblewrap](https://github.com/containers/bubblewrap) + Landlock ABI 6 sandbox:

- **Per-project isolation:** write access only inside the selected checkout (and its Git common dir for linked worktrees); host files, drives, abstract Unix sockets (X11), and host `opencode.db` session history stay inaccessible.
- **Zero project footprint:** creates no files in your repo and never modifies Git config. Per-project state lives under `$XDG_STATE_HOME/easywrap` (default `~/.local/state/easywrap`).
- **Fail-closed:** refuses to start if Landlock ABI 6 or Bubblewrap isolation cannot be set up.

## Requirements

Linux 6.12+ (x86-64/arm64, Landlock ABI 6), Python 3.9+, Bubblewrap at `/usr/bin/bwrap` (unprivileged user namespaces), and standalone OpenCode at `~/.opencode/bin/opencode` (or `EASYWRAP_OPENCODE`).

## Set up once

1. Install outside any project a worker can edit (keep the filename `opencode` — T3 uses it to recognize OpenCode questions):
   ```bash
   install -Dm755 easywrap ~/.local/lib/easywrap/opencode
   ```
2. In T3 Code: **Settings → Providers → + Add provider → Local ACP command**. Set instance label `easywrap`, command `/home/<user>/.local/lib/easywrap/opencode`, and leave arguments empty.
3. Pick any configured OpenCode model. Leave mode unset (`build` is default). The built-in OpenCode provider bypasses easywrap.

> **T3 256-model cap:** T3's Local ACP adapter keeps only the first 256 models alphabetically. With large gateways (`kilo`, `openrouter`, `vercel`), set `EASYWRAP_PROVIDERS` in the [settings file](#settings) (e.g. `opencode,github-copilot,google`), or click **Disable all** → **+ Add custom model** with `provider/model` (e.g. `opencode/deepseek-v4.1-flash-free`).

## Setup guide for AI agents

Do everything possible automatically so the user only fills in the T3 provider form:

1. **Probe & detect:** Check `/usr/bin/bwrap`, `python3 --version` (3.9+), OpenCode path (`~/.opencode/bin/opencode` or `which opencode` → note `EASYWRAP_OPENCODE` if non-default), and nvm Node (`EASYWRAP_NODE` if needed).
2. **Install & verify:** Run `install -Dm755 easywrap ~/.local/lib/easywrap/opencode` (keep filename `opencode`, never inside a project) and `timeout 65 python3 -B test_easywrap.py -v` to confirm Landlock ABI 6, Bubblewrap, and ACP all pass.
3. **Match the user's T3 OpenCode models (if running inside T3):** Call `orchestrator_capabilities` to read the models enabled on the user's built-in `opencode` provider, then derive the exact `EASYWRAP_PROVIDERS` list and `provider/model` IDs for them.
4. **Write the [settings file](#settings)** `~/.config/easywrap/env` with only what's needed: `EASYWRAP_OPENCODE` if non-default, `EASYWRAP_PROVIDERS` if over 256 models, or `EASYWRAP_HOST_OPENCODE=0` if they want free models only with zero host credentials.
5. **Hand the user a copy-paste block** for **Settings → Providers → + Add provider → Local ACP command** (T3 has no CLI/MCP tool to register providers):
   - Instance label: `easywrap` | Command: expanded `/home/<user>/.local/lib/easywrap/opencode` | Arguments: *(empty)*
   - If they only want specific models: **Disable all**, then toggle on or **+ Add custom model** with the exact `provider/model` IDs from step 3.
   - Tell them how to use it: open any project or Git worktree in T3 Code, pick **easywrap** + a model in the model picker, and start working — no per-project setup needed.

## Security model

- **Project & Git:** Full read/write/delete inside the selected folder; system directories and whole drives are refused. No backups or resource limits.
- **Network:** Internet works (web search runs without a prompt); host abstract sockets are blocked via Landlock ABI 6.
- **Host OpenCode config & auth:** By default, host config (`opencode.json`, `opencode.jsonc`, `config.json`) and active credentials (merged from OpenCode v2 `opencode.db` `credential` table + legacy `auth.json`) are mounted read-only; host session history is never exposed. **Any worker can read mounted credentials**, host MCP servers run inside the sandbox, and `{env:...}` / `{file:...}` references don't resolve in the minimal sandbox. Set `EASYWRAP_HOST_OPENCODE=0` to expose no host credentials.

## Settings

T3 can't pass environment variables to a Local ACP command, so easywrap also reads `KEY=VALUE` lines from `~/.config/easywrap/env` (or `$XDG_CONFIG_HOME/easywrap/env`). Blank lines and `#` comments are allowed. Real environment variables win over the file, and unknown keys stop startup. Changes apply to new threads. Example:

```
EASYWRAP_PROVIDERS=opencode,github-copilot
```

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `EASYWRAP_OPENCODE` | `~/.opencode/bin/opencode` | Absolute path to OpenCode binary |
| `EASYWRAP_HOST_OPENCODE` | `1` (`0`/`1`/`true`/`false`) | `0` disables host config/auth sharing (uses isolated per-project state) |
| `EASYWRAP_MODEL` | *(unset)* | Override default `provider/model` |
| `EASYWRAP_PROVIDERS` | *(unset)* | Comma-separated `enabled_providers` allowlist (keeps under T3's 256-model cap) |
| `EASYWRAP_NODE` | auto-detected nvm Node | Absolute Node binary under `~/.nvm/versions/node` |
| `EASYWRAP_GIT_CONFIG` | *(unset)* | Absolute path to read-only `.gitconfig` |
| `EASYWRAP_GIT_CREDENTIALS` | *(unset)* | Absolute path to read-only `.git-credentials` (**readable by workers**) |

## Verify

Run `timeout 65 python3 -B test_easywrap.py -v` (disposable folders, real Bubblewrap + Landlock + OpenCode ACP with a loopback model, local Git remote). Tested with Bubblewrap 0.11.1 and OpenCode 2.6.6.

## License

[MIT](LICENSE)
