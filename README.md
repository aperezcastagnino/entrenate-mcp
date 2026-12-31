<p align="center">
  <img src="assets/icon.png" alt="ENTRENATE MVD app icon" width="128">
</p>

# MCP Entrenate (login + bookings)

MCP server that exposes, from Claude's chat, the **login and bookings** of the gym
(official app **ENTRENATE MVD**), as reconstructed by decompiling the APK. Built for the
**Entrenate** beta.

Core idea: **you don't need to know
anyone's `deviceId`/FID**. The server mints a deterministic `deviceId` per user (`uuid5`
over the email), stable and surviving a phone switch because it doesn't live on the
phone. That makes the beta "username + password once and done".

That works when the account was **never bound to the official app** (first login wins).
If someone already uses the official **ENTRENATE MVD** app, the synthetic id gets
`blocked_case_b` (the trusted device is their phone). For that case there's a **deviceId
capture wizard** (`entrenate_capture_*`) that grabs the phone's already-trusted real
`deviceId` so the MCP presents itself as that device — see
[deviceId capture wizard](#deviceid-capture-wizard-blocked_case_b).

## Tools

| Tool | What it does |
|------|----------|
| `entrenate_device_id(email)` | Returns the deterministic `deviceId` for that email. |
| `entrenate_login(nickname, password, device_id?, save?)` | Logs in and **stores** the credentials (Keychain + config) so you don't pass a token again. `save=False` only validates. |
| `entrenate_status()` | State of what's stored: account, `deviceId`, whether there's a password in Keychain, cached token, centers. No secrets. |
| `entrenate_forget(nickname?)` | Deletes the Keychain password + config + cached token. |
| `entrenate_login_check(nickname, password, device_id?)` | "Raw" login without persisting (returns `profiles[]`, `raw`, etc.). Useful to diagnose the device state. |
| `entrenate_capture_start(port?)` | Starts the deviceId capture wizard: spins up a local mitmproxy so you can grab the phone's real `deviceId`. Returns the proxy host/port + step-by-step. |
| `entrenate_capture_status(capture_id?)` | Checks the wizard: whether the proxy is still up and whether the `deviceId` was captured yet. |
| `entrenate_capture_stop(capture_id?, save?, nickname?)` | Ends the wizard: kills the proxy, saves the captured `deviceId`, cleans up temp files (and re-verifies login if a password is stored). |
| `entrenate_reservations(token?, center_id?, nickname?, include_raw?)` | Lists **my booked classes** (upcoming bookings + wait queue). |
| `entrenate_calendar(date, token?, center_id?, nickname?, end_date?, include_raw?)` | Lists calendar classes to book (a day or a range, `YYYY-MM-DD`). |
| `entrenate_class_details(id_schedule, token?, center_id?, nickname?)` | Detail of a class (seats, positions, guests). |
| `entrenate_book(id_schedule, token?, center_id?, nickname?, booked_seat?, id_position?, force_buy_with_credits?)` | **Books** (signs you up for) a class. |
| `entrenate_cancel(id_schedule, token?, center_id?, nickname?)` | **Cancels** / removes you from a class. |

In the booking tools, `token` and `center_id` are **optional**: if you omit them and you
already ran `entrenate_login`, the server uses the stored credentials and re-logs in on
its own. If you want to pass them by hand, they come from the login
(`profiles[].token`, `profiles[].centers[].id`). If there's a single center it's picked
automatically; if there are several and you don't pass `center_id`, the tool returns
`needs_center` with the list so you can choose.

### Shape of `entrenate_reservations` / `entrenate_calendar`

The backend's raw response carries ~30 fields per class, impractical for an LLM. So both
return a **compact summary** per class:

```jsonc
{
  "http_status": 200,
  "count": 4,
  "reservations": [   // "classes" in entrenate_calendar
    {
      "id_schedule": 81027402,   // <- what goes to book/cancel
      "activity": "Fitness (funcionales)",
      "date": "2026-08-08", "start": "10:30", "end": "11:20",
      "room": "Fitness", "booked": 6, "capacity": 18,
      "reservable": true, "credits": 0,
      "state": 3, "state_text": "Cancelar reserva"  // reveals your relationship with the class
    }
  ]
}
```

`state_text` (a literal value from the backend) = `"Reservar ya"` (you can sign up) /
`"Cancelar reserva"` (you're already signed up). Pass `include_raw=true` to also receive
the raw JSON in `raw`.

### Response of `entrenate_login_check`

```jsonc
{
  "usable": true,             // token present => device recognized
  "token": "…",              // token of the first usable profile (or null)
  "device_id_used": "…",
  "http_status": 200,
  "profiles": [ { "name", "lastname", "idUser", "token_present", "token", "centers":[…] } ],
  "hint": "usable | blocked_case_b | error",
  "raw": { … }                // raw backend response
}
```

- **`usable`** → the device is linked to that account, login OK.
- **`blocked_case_b`** → the account is already linked to ANOTHER device (typically the
  official app). Self-serve path: run the [deviceId capture
  wizard](#deviceid-capture-wizard-blocked_case_b) to grab the phone's real `deviceId`
  (no need to ask the gym to unlink).
- **`error`** → invalid credentials or an unexpected response.

### Booking / canceling: requires SignalR

Booking/canceling are **not** resolved over HTTP alone. The POST returns an empty `202`,
and the real result is pushed by a SignalR websocket (`bookinghub`). **Tested live:** the
`connectionClientId` can't be any string — with a random id the POST returns 202 but the
booking **never goes through**. The backend only executes it if that id is the
`connectionId` of a live SignalR connection.

So on every book/cancel the MCP:

1. opens the hub `/bookinghub?idcenter=<center>` (header `Authorization: <token>`),
2. takes the `connectionId` the server sends in `onConnectedAsync`,
3. does the POST with that `connectionClientId`,
4. waits for the push `scheduleBookingBooked` / `scheduleBookingCanceled` / `scheduleBookingError`,
5. **double-checks** by re-reading my bookings (ground truth).

They return `{ ok, signalr_event, booking_exception, verified_in_reservations,
http_status, connection_id, reservations_after }`. If the server rejects for a business
rule (e.g. *"Ya has reservado plaza en ese horario"*, no seats, out of window),
`signalr_event="error"` and `booking_exception` carries `{code, msg}`.

## Requirements

- [`uv`](https://docs.astral.sh/uv/) (already installed). It resolves deps on its own via
  the PEP 723 block inside `server.py` — no venv or `pip install` needed.
- **Optional:** [`mitmproxy`](https://mitmproxy.org/) (`brew install mitmproxy`) — only
  needed for the [deviceId capture wizard](#deviceid-capture-wizard-blocked_case_b).

## Install / update from the repo

The MCP runs `server.py` **straight from this repo** (`uv run --script`), so pointing
Claude Code at the repo path is enough. There's a script that registers it:

```bash
./install.sh            # registers the 'entrenate' MCP (user scope) pointing at this repo
```

Optional variables: `MCP_NAME` (default `entrenate`), `MCP_SCOPE` (default `user`; use
`local` to scope it to one project), `UV_BIN` (path to `uv` by hand).

**Update against `main`:** since the server runs from the repo path, just pull the
changes; nothing to re-register:

```bash
git checkout main && git pull      # the MCP always runs the current server.py
```

Re-run `./install.sh` only if the repo path or the `uv` version changes.

> **Gotcha (macOS + asdf):** registering with a bare `uv` may resolve to the asdf *shim*
> and make the server spawn fail (`-32000` "Failed to reconnect"). That's why
> `install.sh` resolves the **real binary** (`asdf which uv`).

Verify and reload:

```bash
claude mcp get entrenate
# then restart Claude Code so it loads the server
```

## Run standalone (debug)

```bash
uv run --script server.py      # starts the MCP server over stdio (waits)
```

Then you can ask things like: *"log in fulano@mail.com with entrenate_login"*.

## Persisted credentials + reconnect

To make the beta "username + password once and done":

1. You run `entrenate_login(nickname, password)` **once**. If the login is usable, the
   server:
   - stores the password in the **macOS Keychain** (service `entrenate-mcp`, base64-encoded
     so `security -w` returns it intact),
   - stores `{nickname, deviceId}` in `~/.config/entrenate-mcp/config.json` (perms
     `0600`, no secrets),
   - caches the token in memory.
2. After that, **all** booking tools work without passing a `token`.

**Reconnect.** The backend token is a **JWE** (JWT encrypted by the server): we can't read
its `exp` from the client. So the reconnect is **reactive**:

- On every start of the MCP process the cache is empty → the first tool re-logs in from
  the Keychain (this is the main "reconnect" case).
- If the backend returns `401` (expired/revoked token), the tool re-logs in and retries
  once, transparently. Works for listing and for booking/canceling (SignalR).

`entrenate_status()` shows what's stored; `entrenate_forget()` wipes everything.

## deviceId capture wizard (`blocked_case_b`)

If the synthetic `deviceId` returns `blocked_case_b`, the account is already bound to the
official app (its trusted device is the phone). Instead of asking the gym to unlink,
capture the phone's **already-trusted** `deviceId` and store it as our own — the phone and
the MCP then coexist under the same id. The `deviceId` travels in the request **body** of
the login (and magic-link / 2FA / change-center) flows, so we sniff it with a local proxy.

**Requires `mitmdump`** (`brew install mitmproxy`). Flow (the MCP drives it
conversationally):

1. `entrenate_capture_start()` → spins up `mitmdump` on your Mac and returns the LAN
   `proxy_host:proxy_port` plus the steps to hand to the phone.
2. On the **phone** (same Wi-Fi): set that manual proxy, open `http://mitm.it` and **trust**
   the mitmproxy CA (iOS: Settings → General → About → Certificate Trust Settings), then
   log into the official **ENTRENATE MVD** app.
3. `entrenate_capture_status()` → poll until `captured: true`.
4. `entrenate_capture_stop()` → saves the captured `deviceId` into `config.json`, kills the
   proxy, deletes the temp files, and (if a password is stored) re-logs in to confirm the
   id yields a usable token. Then remove the manual proxy from the phone's Wi-Fi.

After that, `entrenate_login` uses the captured id automatically (priority: explicit arg →
captured → synthetic; `entrenate_status().device_id_source` shows `captured` vs `derived`).

**Credential safety.** The capture addon (`capture_addon.py`) extracts **only** the
`deviceId` (+ nickname) — never the password or token. While the proxy runs, phone traffic
is decrypted in memory (nothing written); `entrenate_capture_stop` tears it down and wipes
the runtime files under `~/.config/entrenate-mcp/capture/`.

## Security

- Persisting is **opt-in**: only `entrenate_login` stores anything (and only if `save`
  isn't `False`). `entrenate_login_check` and passing `token` by hand persist nothing.
- The password lives in the Keychain (not in plain files, nor in logs). The `config.json`
  only has nickname + deviceId (`0600`).
- **The password you type in chat stays in the conversation history** — that's inherent to
  passing it as a tool argument. It's the only "cleartext" copy.
- The endpoint has no cert pinning; the use is legitimate interoperability (you're a member).

## Dependencies to test bookings

- A **usable token**: the login must return `token != null` (device recognized). With a
  blocked account (case B) there's no token → capture the phone's real `deviceId` with the
  [wizard](#deviceid-capture-wizard-blocked_case_b), or use a usable account.
- The **`center_id`** must be a center where the member is active.
- **`signalrcore`** for book/cancel (installed on its own via the PEP 723 block). Listing
  doesn't need it: they're pure GETs.

## Scope

Login (`/api/v2/auth/list`) + bookings (list/calendar/detail/book/cancel). Doesn't include
2FA, magic-link, or device management (those endpoints exist but require an already-valid
token, or are mediated by the gym).

## Icon

`assets/icon.png` is the official ENTRENATE MVD app icon, taken from its
[App Store listing](https://apps.apple.com/uy/app/entrenate-mvd/id6740245514); it belongs to
ENTRENATE S.R.L. The server also exposes it through the MCP `icons` metadata (whether it's
shown depends on the client).
