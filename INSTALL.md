# Install the Entrenate MCP (for a friend)

Quick guide to install the `entrenate` MCP in Claude Code straight from this repo.
For the full picture of what it does, see [`README.md`](./README.md).

> **macOS only** as it stands: the password is stored in the macOS **Keychain**
> (`security`) and the capture wizard uses `ipconfig` for the LAN IP. On Linux/Windows
> it won't work without adapting it.

## 1. Prerequisites

- **[`uv`](https://docs.astral.sh/uv/)** — the server resolves its own deps via the PEP 723
  block inside `server.py` (no venv, no `pip install`):
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```
- **[`mitmproxy`](https://mitmproxy.org/)** — *optional*, only for the deviceId capture
  wizard (`blocked_case_b`, when the account is already bound to the official app):
  ```bash
  brew install mitmproxy
  ```

## 2. Get access to the repo

The repo is **private**, so you need one of:

- an invite as a **collaborator** (accept it, then clone over SSH), or
- a **fine-grained Personal Access Token** with read access to the repo (clone over HTTPS).

## 3. Clone + install

```bash
# SSH (collaborator) — or use the HTTPS URL with your token
git clone git@github.com:aperezcastagnino/entrenate-mcp.git
cd entrenate-mcp

./install.sh            # registers the 'entrenate' MCP (user scope) pointing at this repo
```

Optional env vars for `install.sh`: `MCP_NAME` (default `entrenate`), `MCP_SCOPE`
(default `user`; use `local` to scope it to one project), `UV_BIN` (path to `uv` by hand).

> **Gotcha (asdf users):** if `uv` is managed by asdf, a bare `uv` resolves to the asdf
> *shim* and the MCP spawn fails (`-32000`). Run it as:
> ```bash
> UV_BIN="$(asdf which uv)" ./install.sh
> ```
> If you don't use asdf, plain `./install.sh` is fine.

## 4. Verify + reload

```bash
claude mcp get entrenate     # should show it connected
```

Then **restart Claude Code** so it loads the server (new tools only appear after a restart).

## 5. First use

In Claude Code, just ask in natural language:

- *"log me into Entrenate with fulano@mail.com"* → runs `entrenate_login` (stores your
  credentials once; after that all booking tools work without a token).
- *"show me my booked classes"* → `entrenate_reservations`
- *"what classes are there on 2026-08-12?"* → `entrenate_calendar`

If login comes back as **`blocked_case_b`**, your account is already tied to the official
**ENTRENATE MVD** app. `entrenate_login` will point you to the capture wizard
(`entrenate_capture_start`) to grab your phone's real `deviceId` — see the
[wizard section](./README.md#deviceid-capture-wizard-blocked_case_b) in the README.

## Updating

The MCP runs `server.py` **straight from the repo path**, so to get new changes just pull:

```bash
git pull        # the MCP always runs the current server.py
```

Re-run `./install.sh` only if the repo path or the `uv` version changes.
