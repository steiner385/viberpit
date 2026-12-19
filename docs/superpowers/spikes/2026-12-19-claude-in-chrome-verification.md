# Claude in Chrome — vendor behaviour verification (2026-12-19)

Gate for `docs/superpowers/specs/2026-12-19-claude-in-chrome-design.md`. CLI on PATH: `claude` 2.1.339.
The Agent SDK launches its own bundled binary (`claude_agent_sdk/_bundled/claude`, reports 2.1.183).
No token or credential value was printed or stored; device IDs are omitted below.

## (a) `--chrome` via SDK `extra_args` exposes the Claude in Chrome MCP server — PASS

`ClaudeSDKClient(ClaudeAgentOptions(extra_args={"chrome": None}, env={"CLAUDE_CONFIG_DIR": <cfg>}))`,
`connect()`, then `get_mcp_status()`, then `disconnect()`. No prompt sent (no model call).
Account `tonystein85_gmail.com`.

- Server `claude-in-chrome`, status `connected`, serverInfo `Claude in Chrome 1.0.0`, run as
  `<bundled claude> --claude-in-chrome-mcp`. Tool names are therefore `mcp__claude-in-chrome__<tool>`.
- Tools (23): javascript_tool, read_page, find, form_input, computer, browser_batch, navigate,
  resize_window, gif_creator, upload_image, get_page_text, tabs_context_mcp, tabs_create_mcp,
  tabs_close_mcp, read_console_messages, read_network_requests, shortcuts_list, shortcuts_execute,
  file_upload, switch_browser, list_connected_browsers, select_browser.
- Control run with `extra_args={}`: no `claude-in-chrome` server at all.
- Evidence came from `get_mcp_status()` (the same server list the `init` message carries), not from
  parsing the raw `init` message. Script: `/tmp/cic_sdk_spike.py <cfg_dir>` (throwaway).

## (b) Setup-token launch — NOT EXERCISABLE today

`server.sessions.account_auth.oauth_launch_env(account)` returns kind `cfg` with no env for every real
account (`tonystein85_gmail.com`, `tony_cairnea.com`, `tony_steinonline.net`, `tstein_ibaset.com`),
so no account has a setup token (checked via the function; value never read out). The bridge result
for a `CLAUDE_CODE_OAUTH_TOKEN` launch is unknown. To check later: for an account where kind is
`setup`, run `/tmp/cic_probe.py` with `CLAUDE_CODE_OAUTH_TOKEN` set from the same function in the
child env, and compare to the `cfg` result. Until then, treat `cfg` as the only verified credential
kind and gate `--chrome` accordingly (a `setup`/`envelope` launch may fail with an auth error).

## (c) "Not connected" text — PASS

`claude --claude-in-chrome-mcp` with `CLAUDE_CONFIG_DIR=<cfg>`, `initialize` -> `tools/list` ->
`tools/call list_connected_browsers` (`/tmp/cic_probe.py <cfg_dir>`). For `tony_cairnea.com`,
`tony_steinonline.net` and `tstein_ibaset.com` the result is a single text block starting:

    Browser extension is not connected.

(full text: "...Please ensure the Claude browser extension is installed and running
(https://claude.ai/chrome), and that you are logged into claude.ai with the same account as Claude
Code..."). Match on the prefix `Browser extension is not connected`.

Other shapes:
- Connected: text block 1 is a JSON array of `{deviceId, name, osPlatform, connectedAt (ms epoch),
  isLocal}`. `tonystein85_gmail.com` returned 2 browsers this run (Linux isLocal=true, Windows
  isLocal=false); the spec saw 3 earlier, so counts change. Block 2 is an instruction text ("N browsers
  are connected and none is selected ... MUST call AskUserQuestion ...") — do not parse it as data.
- `tony_cairnea.com` returned `[]` once earlier (per spec), but "not connected" on three probes now.
  Both mean "no browser"; the poller must treat them the same and retry once on the first probe.

## (d) deviceId stability across a Chrome restart — MANUAL owner step, not run

Steps: note `deviceId`s from `list_connected_browsers`, restart Chrome on one machine, wait for the
extension to reconnect, re-probe, compare. If the id changes, Task 4's preferred-browser lookup falls
back to `(account, os_platform, label)` as planned.
