# Agent inventory

On Linux, run `qtty agents list --json` under the account that owns the sessions. The command queries an existing QTTY holder and existing tmux sockets under that account. It also checks PATH and reads bounded process metadata from procfs. A recognized executable or process name is an unverified runtime candidate. Multiple running candidates in the same directory can have distinct IDs. The IDs identify process incarnations within a boot.

If a candidate shares a session leader with a QTTY PTY, its row includes the held session name. A candidate in a system tmux pane includes an opaque server reference and the pane and session IDs when the association is unambiguous. Older QTTY holders and tmux sockets outside the supported socket directory may only yield process rows. The scan returns up to 16 process rows and marks partial results when the process or time budget is reached.

A TTY client can offer `agent_control_v1` in the normal version 1 SSH hello, fork, or resume. The gateway echoes the feature on eligible Linux sessions. Inventory uses a separate, host-only connection through the existing encrypted transport. The request must prove ownership with the active session's resume secret. The gateway runs the fixed QTTY inventory command through the authenticated OpenSSH control socket, with a three-second timeout and a 15-second per-terminal cache. The SSH channel determines the local account. Root inventory is disabled.

Set the account's opt-out marker at `${XDG_CONFIG_HOME:-$HOME/.config}/pointblank-tty/agents-disabled` to disable remote and local inventory. Cached gateway snapshots expire within 15 seconds. Remove the marker to enable inventory again.

Inventory carries no executable arguments, environment values, or transcripts. `qtty agents attach SESSION_ID` opens an available Linux terminal for an observed agent. A detached QTTY terminal retains its existing process. The holder checks the exact observed session and keeps an existing writer attached.

## Agent workspaces

A TTY client can negotiate `agent_workspace_v1` alongside `agent_control_v1`. Through that capability, `agent.workspace.inventory` includes the additional supported CLI candidates and the observed Git worktree path. The original `agent.inventory.get` keeps the original runtime and field set.

An authenticated terminal can request `agent.launch.options` for a supported runtime. The gateway runs that framework's installed `--help` through the account's own SSH control connection. Discovery has a bounded time and output budget. The launcher sends the selected folder and argument array to a fixed QTTY command. QTTY starts the installed executable directly inside the selected folder, using the account's credentials and normal framework defaults. The new terminal stays with the QTTY holder after a browser disconnect.

The gateway offers `agent_capture_v1` with `agent_workspace_v1` on hosts with native capture support. Clients can ask for `agent.capture.inventory` and open exact tmux panes and GNU Screen windows as well as QTTY sessions. tmux capture reads the pane's rendered state and forwards input to that pane without switching or resizing existing clients. GNU Screen opens a second display on the agent's own window. The gateway resolves these sources under the authenticated Unix account and keeps the socket and process identifiers on the host.

Terminal emulators without a native capture bridge can be shared through the host's existing Desktop provider. Select the terminal window before TTY starts forwarding its display and input.

## Account registry

The Linux scanner keeps its latest observation set and an opaque account ID in `inventory.sqlite3` under `${XDG_STATE_HOME:-$HOME/.local/state}/quick-tunnel/agents`. The directory and database are private to the authenticated account. Inventory revisions advance when the observation set changes. When a current working directory belongs to a Git worktree, the registry assigns a stable reference to that exact worktree. This groups candidates without merging two processes or changing browser workspace layouts. The existing wire version 1 continues to carry its original snapshot fields.

Agent traffic uses the relay multiplexer's configured routes, authenticated connections, carrier profiles, and fallback order. Durable state records observations and future delivery progress; it does not select routes or create a separate relay roster.

## Local MCP inventory

An account owner can grant local stdio clients read-only inventory access with `qtty mcp allow-inventory` and revoke it with `qtty mcp revoke-inventory`. A client may then configure a server named `tty` with the installed QTTY command and arguments `mcp serve --stdio`. The tool is `tty_agent_list`, with no arguments. Its scope is the current Unix account, and access is checked on every call. This bridge opens no network listener. The grant covers local inventory metadata and carries no execution, history, messaging, or remote capability authority.

The stdio bridge negotiates the versioned initialization lifecycle supported by the pinned TTY MCP client. [MCP lifecycle specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)

## Protocol verification

The canonical schema and fixtures live in `protocols/agent-control-v1`. Copy the directory into the TTY repository and advance both companion revision pins when the protocol changes. Both CI workflows compare the protocol files against a pinned companion commit. Run the following commands with both repositories checked out.

```sh
diff -r quick-tunnel/protocols/agent-control-v1 tty/protocols/agent-control-v1
(cd quick-tunnel/protocols/agent-control-v1 && sha256sum -c SHA256SUMS)
(cd tty && npm test)
```

Quick Tunnel's `python -m unittest discover -s tests -v` verifies the digests, account filtering, request validation, the gateway path, and isolated live Linux QTTY and tmux processes.

Run `python tests/agent-inventory-live.py` as a non-root Linux account with OpenSSH Server available and `/run/sshd` present. The fixture generates temporary keys, starts an isolated loopback SSH listener, queries an actual QTTY process through Noise and SSH, and checks that terminal control remains responsive.

## Saved FreeHand sessions

`qtty agents saved freehand --json` reads bounded session metadata under the account's FreeHand home. It reports native IDs, working directories, and creation times without opening transcripts, credentials, or prompt files. Saved records describe the native history available to that account. The live process scan remains independent until it has an exact native session binding. [FreeHand session metadata](https://github.com/robit-man/FreeHand/blob/4b8ba180212a7be3c9c9f15c427d2f7edb509193/src/freehand/session.py#L621-L652)

For an end-to-end browser check, set `TTY_PLAYWRIGHT` to the installed Playwright module path before running the same loopback fixture. Set `TTY_SITE_URL` to select the public TTY origin and `TTY_BROWSER_EXECUTABLE` when using a locally installed Chromium binary. The browser loads the deployed page and routes the fixture's encrypted WebSocket bytes to the disposable loopback SSH gateway. Production relays are not reconfigured by the fixture.
