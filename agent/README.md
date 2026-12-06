# encore coding agent

A small headless program that lets your encore dashboard do coding work on another device: a laptop,
a home server, a Raspberry Pi, a VM or a container. You type the task in the dashboard; the agent
explores the code, edits files, runs tests and commands on the device, and streams every step back.

- **One file, no dependencies.** `encore_agent.py` uses only the Python standard library (3.8+).
  Idle, it uses no CPU and about 25 MB of RAM (most of that is the Python interpreter itself): it
  just holds one keep-alive HTTP request open to the server.
- **No open ports.** The agent connects out to your encore server (HTTPS long-polling), so it works
  behind NAT, firewalls and proxies.
- **The model stays on the server.** encore runs the model with the connections you set up in
  Settings → Models; the device never sees your API keys. The agent only carries out tool calls.
- **You stay in control.** The agent works only inside the folders you allow, and each session has a
  permission mode (read only, ask first, auto-edit, autonomous). Approvals happen in the dashboard.

## Set up

In the dashboard open **Coding agents → Add a device**. It shows a pairing code (valid 15 minutes)
and a ready-to-copy command. On the device, run:

```sh
# Linux, macOS, Raspberry Pi, WSL
curl -fsSL https://YOUR-ENCORE/agent/install.sh | sh -s -- --server https://YOUR-ENCORE --code ABCD-EFGH
```

```powershell
# Windows (PowerShell)
$env:ENCORE_SERVER='https://YOUR-ENCORE'; $env:ENCORE_CODE='ABCD-EFGH'; irm https://YOUR-ENCORE/agent/install.ps1 | iex
```

The installer downloads the agent, pairs it, and starts it at login (systemd user service on Linux,
launchd on macOS, Task Scheduler on Windows; on systems without a service manager it starts it in
the background and prints a crontab line). On a headless Linux server, run
`sudo loginctl enable-linger $USER` once so it keeps running when you're logged out.

Without the installer (any OS with Python):

```sh
curl -fsSLO https://YOUR-ENCORE/agent/encore_agent.py
python3 encore_agent.py --server https://YOUR-ENCORE --code ABCD-EFGH   # pairs, then runs
```

In Docker, working on a mounted folder: see the comments at the top of [`Dockerfile`](Dockerfile).

## Choosing what it may touch

Pair options (add them to the install command or to `encore_agent.py pair`):

| Option | Effect |
| --- | --- |
| `--root DIR` | Folder the agent may work in. Repeat for several. Default: your home folder. |
| `--read-only` | Never write files or run commands, whatever the dashboard asks. |
| `--allow-anywhere` | Allow any path. Not recommended. |
| `--name NAME` | Name shown in the dashboard. Default: the hostname. |
| `--insecure` | Accept a self-signed TLS certificate. |

These limits are enforced on the device, so they hold even if the server is compromised. Commands
run as your user, without stdin, with a timeout, and are killed (with their child processes) when
you press Stop. Paths are resolved through symlinks before they're checked.

## Commands

```
encore_agent.py pair --server URL --code CODE [options]   pair this device
encore_agent.py run [--root DIR] [--read-only] [--log FILE] [--detach]
encore_agent.py status                                     show pairing and check the server
encore_agent.py install-service | uninstall-service        start at login / stop doing that
encore_agent.py unpair                                     forget the pairing
```

Settings live in `~/.config/encore-agent/config.json` (macOS: `~/Library/Application Support/encore-agent`,
Windows: `%APPDATA%\encore-agent`; override with `ENCORE_AGENT_HOME`). `ENCORE_SERVER`,
`ENCORE_AGENT_TOKEN` and `ENCORE_AGENT_ROOTS` (path-separator list) override the file.

Removing a device in the dashboard revokes its token immediately; the agent then exits.

## Tools the model can use

`list_dir`, `read_file`, `search` (uses ripgrep when installed), `find_files`, `write_file`,
`edit_file` (exact-text replacement with a diff shown in the dashboard), `run_command` (output
streams live; `background=true` for dev servers) and `process` (status/stop for background
processes). If the session has Web turned on, it can also search the web and read pages through
the encore server. When a session starts, the agent also sends a snapshot of the project (top-level
files, git status, and `AGENTS.md` / `CLAUDE.md` / `ENCORE.md` instructions if present).

## Protocol

All requests are JSON over HTTPS with `Authorization: Bearer <device token>`:

- `POST /api/agent/pair` `{code, name, info}` → `{token, device_id, name}` (one-time code, no token needed)
- `POST /api/agent/poll` `{info, running}` → `{commands: [{id, tool, args, cwd}]}`, held open up to 25 s
- `POST /api/agent/result` `{id, ok, output, display}`
- `POST /api/agent/progress` `{id, chunk}` (live command output)

Commands the agent doesn't acknowledge are delivered again; the agent ignores duplicates and
re-sends results that got lost, so a flaky connection doesn't lose work.
