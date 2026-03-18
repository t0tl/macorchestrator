# Mac Xcode Server Bootstrap

This repo provisions a fresh Apple silicon Mac for Xcode-based server work:

- pinned Xcode installation via `xcodes`
- iOS runtime download via `xcodebuild -downloadPlatform iOS`
- local build tooling for simulator-targeted app builds
- optional local simulator creation and app install/launch on GUI-capable hosts

Remote desktop, VNC, noVNC, SSH tunnel, background agents, and fleet orchestration are out of scope.

## Layout

- `bin/bootstrap-host`: one-time host bootstrap for Homebrew, tool install, optional user creation, and filesystem prep
- `bin/bootstrap-user`: one-time user bootstrap for Xcode install, selection, licensing, first launch, and runtime download
- `bin/hostctl`: local CLI for status, build, and optional simulator commands
- `src/macsimworker`: local controller, config loader, build logic, and simulator helpers
- `config/worker.env.example`: configuration template

## Supported Modes

- Headless build server:
  - run `bootstrap-host`
  - run `bootstrap-user`
  - use `hostctl build`
- GUI-capable local simulator host:
  - same bootstrap flow
  - optionally configure simulator settings in `worker.env`
  - use `hostctl recreate-sim`, `install`, `launch`, and `reset`

## Bootstrap Flow

1. Clone this repo to a stable path on the Mac.
2. Copy `config/worker.env.example` to `config/worker.env` and fill in the values you need.
3. If you want the bootstrap to create a dedicated local user, set both `SERVICE_USER` and `SERVICE_USER_PASSWORD`.
4. Run the host bootstrap as your normal login user:

   ```bash
   ./bin/bootstrap-host
   ```

5. Run the user bootstrap as the chosen local user:

   ```bash
   ./bin/bootstrap-user
   ```

   If `SERVICE_USER` is set, this must be the actual Unix user running the command. Setting `SERVICE_USER=...` in the environment does not switch accounts.
   If `xcodes` still fails with a `DecodingError` mentioning `salt`, you can bypass `xcodes` login entirely by setting `XCODE_XIP_PATH` to a manually downloaded Xcode `.xip`, or `XCODE_APP_PATH` to an already installed Xcode app bundle.

6. Use the local CLI as needed:

   ```bash
   ./bin/hostctl status
   ./bin/hostctl build
   ./bin/hostctl recreate-sim
   ./bin/hostctl install
   ./bin/hostctl launch
   ./bin/hostctl reset
   ./bin/hostctl logs
   ```

## Secrets And Non-Repo Inputs

- `SERVICE_USER_PASSWORD`: optional; only needed if `bootstrap-host` should create a local user
- `XCODES_USERNAME` / `XCODES_PASSWORD`: optional; `xcodes` can also prompt interactively

Environment variables override matching keys from `config/worker.env`, so secrets can stay out of the repo.

## Configuration Model

The config contract is staged:

- `bootstrap-host` only needs machine/bootstrap values such as `WORKER_ROOT`, optional `SERVICE_USER`, and optional `SERVICE_USER_PASSWORD`. It will prompt for `sudo` only when a machine-level step requires it.
- if Apple’s Command Line Tools are older than the target Xcode line, `bootstrap-host` will try to install the matching CLT update from Software Update before it installs `xcodes`
- if FileVault remains enabled, `bootstrap-host` now warns and continues. That is fine for local Xcode provisioning, but unattended reboot behavior still requires FileVault to be disabled.
- `bootstrap-user` only needs Xcode install values such as `XCODE_VERSION` and `XCODES_DIRECTORY`
- `hostctl build` requires build-path values such as `REPO_PATH`, `XCODE_WORKSPACE` or `XCODE_PROJECT`, `XCODE_SCHEME`, and `CONFIGURATION`
- `hostctl recreate-sim`, `install`, `launch`, and `reset` require `IOS_RUNTIME_VERSION`, `SIM_DEVICE_TYPE`, and `SIM_NAME`

## Verification

Run the unit tests:

```bash
python3 -m unittest discover -s tests -v
```

Run shell syntax checks:

```bash
bash -n bin/bootstrap-host bin/bootstrap-user bin/hostctl
```

## Cerebras API chat app

This repository now includes a small CLI app that talks to a Cerebras chat-completions API.

### Setup

1. Export your API key:

   ```bash
   export CEREBRAS_API_KEY=<your_key>
   ```

2. Run a one-shot prompt:

   ```bash
   python3 -m cerebras_app.cli "Hello from Cerebras"
   ```

3. Or start interactive mode:

   ```bash
   python3 -m cerebras_app.cli --interactive
   ```

4. Optional configuration:

   - `--model` (default `llama3.1-8b`)
   - `--api-base` (default `https://api.cerebras.ai`)
   - `--endpoint` (default `/v1/chat/completions`)
   - `--system-prompt`
   - `--max-tokens`
   - `--temperature`

The entry point is also available as `cerebras-chat` if installed as a package.
