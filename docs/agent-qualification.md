# TTY and QTTY agent rollout evidence

The starting revisions were Quick Tunnel `df3fbdd29d17e68c4b8e1c07f4000dfd9ff66315` and TTY `c4e1e3c84961042988b386941a8807c4e9716372`.

TTY production serves `d2ddfdd5a626543eb21bfcdb7b28f0e0caad42bb`. Browser fixtures exercised the deployed sidebar on both origins with compatible and older host responses. The Quick Tunnel implementation remains under review. [TTY Pages deployment](https://github.com/robit-man/tty/actions/runs/52725728571) · [TTY Worker build](https://dash.cloudflare.com/6e710c9ca856c4a5c95b7937e6accac6/workers/services/view/tty/production/builds/f7d5ebed-c8ed-416b-85e2-bbf74812b9b2) · [Quick Tunnel draft](https://github.com/robit-man/quick-tunnel/pull/1)

## Verified behavior

| Area | Evidence |
|---|---|
| Passive discovery | Linux tests observed disposable QTTY and tmux processes. Process incarnation changes yield distinct IDs. UID filtering, bounded scans, and a same-account opt-out are covered. |
| Worktree state | Private SQLite state preserves opaque account IDs and worktree references across calls. Two sessions in one worktree retain separate process IDs. A linked Git worktree receives its own reference. |
| Saved FreeHand metadata | The local CLI lists native IDs and working directories from bounded metadata records. It excludes linked and malformed records and leaves transcripts untouched. |
| QTTY attachment | The native command reopens the identified detached QTTY session and declines an existing writer or a stale holder reference. |
| Authenticated control | The gateway fixture requires both a resume proof and an authenticated SSH control channel. A real loopback OpenSSH/Noise test retrieves inventory and then checks the terminal heartbeat. |
| Transport | TTY opens inventory on the existing encrypted host route multiplexer. Legacy browser, terminal, and carrier tests exercise the original control wire. |
| Sidebar | Chromium, Firefox, and WebKit exercised supported and legacy cases. Both public origins expose the Agents navigation and show the compatibility state for older terminals. Chromium also retrieved an actual QTTY process from a disposable SSH gateway over the browser’s encrypted terminal protocol on both origins. |
| MCP | A standard stdio client exercised local default deny, read-only inventory, argument validation, and revocation. The production guest test exercised invitation PIN validation, explicit approval, screen read, View-only mode, and disconnect. |
| Debian update | The installed v2.12.24 updater accepted the hashed AMD64 2.13.0 candidate from a disposable loopback feed, upgraded through apt, and kept the running QTTY agent discoverable. |
| npm wrapper | All official v2.12.24 assets, aliases, and SHA-256 entries matched. The existing npm metadata matches all five canonical files. Wrapper tests reject wrong size and wrong bytes before invoking the native installer. |

The Python suite ran 132 tests with two pre-existing relay tests skipped when their opted-in live endpoint was unset. The existing serial fixture reported an occupied bridge under concurrent build load and passed on a standalone rerun. TTY's Node suite passed 28 tests. [Quick Tunnel CI](https://github.com/robit-man/quick-tunnel/actions/runs/52726302330) · [TTY CI](https://github.com/robit-man/tty/actions/runs/52723111395)

## Release gates

The first build-only installer candidate passed Linux AMD64, Linux ARM64, and Windows AMD64 builds. Its Intel macOS build interrupted the Node runtime download. Packaging now retries that network failure while enforcing the existing digest, and the two macOS targets run independently. [First candidate](https://github.com/robit-man/quick-tunnel/actions/runs/52725098974) · [Current candidate](https://github.com/robit-man/quick-tunnel/actions/runs/52726640088)

The universal architecture's remaining acceptance work includes saved-session adapters, a supervised task queue, durable peer messaging and room membership over the existing multiplexed routes, managed MCP registration, destination-enforced tool federation, and native platform support. Stable native publication and npm canary and stable promotion remain gated on this qualification. The documented installer and updater assertions in this file describe the tested inventory slice.
