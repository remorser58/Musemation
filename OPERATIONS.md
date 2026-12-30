# Muse2api operations

## Install and start

Use Python 3.10+ on Windows, macOS or Linux. The server needs no third-party Python packages. Download the source ZIP and `SHA256SUMS` from the same release. Compare the ZIP’s SHA-256 digest with its entry before extracting it into a versioned folder. In PowerShell, `Get-FileHash -Algorithm SHA256` takes the ZIP path. Run commands from the extracted folder or repository root.

Browser mode needs Node.js 22+ on `PATH`, including when using Aside. For a dedicated profile, install Chrome or Chromium on macOS or Linux. On Windows, use an installed copy of Google Chrome, Chromium or Microsoft Edge. If discovery fails, pass `--chromium` with the quoted absolute path to the browser executable. A first login requires a desktop session. Use `serve --headless` only after signing in to a dedicated profile.

**Windows (PowerShell)**

```powershell
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
python --version
node --version
python muse2api.py
```

The first line sets UTF-8 without a byte order mark for text piped to and from native programs in this session. Set it in each PowerShell window that handles text or JSON. Windows PowerShell 5.1 writes `>` output as UTF-16 by default. Use PowerShell 7 with `Set-Content -Encoding utf8NoBOM` for UTF-8 files.

**macOS and Linux**

```sh
python3 --version
node --version
python3 muse2api.py
```

Use `python` on Windows wherever a shell example shows `python3`. In an interactive terminal, the command above opens guided setup. Sign in to Muse and complete any account checks in the browser. Run the same command again to reuse the saved configuration, or to manage accounts while the server is running. `start` and `manage` require an interactive terminal. A noninteractive invocation without a command selects `serve`.

### Separate setup and startup

To skip the menu, follow the [README](README.md) and run `setup`, `login` and `serve` as separate commands. `setup` creates private state and reuses the existing ledger without sending a provider request or printing keys. Use `doctor` to check local prerequisites and saved settings without opening a browser, starting a server or submitting work.

For a dedicated profile, finish signing in, press Ctrl+C in the `login` terminal and wait for it to exit. This closes the dedicated browser while retaining its saved profile. Only then start `serve`.

For connector mode, select `setup --backend connector` and then `serve`. This path needs a registered worker and no local browser driver. For per-job file access, run `server.py serve --workspace` with a trusted absolute project path and grant each job the required access. Only macOS supports [confined commands](WORKSPACE.md), with both `--allow-write` and `--allow-exec` and a working sandbox. Only Linux supports `--backend gadget`. Pass `--gadget` the absolute path to the already paired official `musegadget` executable. Gadget mode has no workspace access.

### Private state

The default state folder is `~/.musemation` (`$HOME\.musemation` in PowerShell). Keep it outside the source and project folders on a trusted local disk. For separate state, pass `start --home` an unused folder path and use the same `--home` for every `muse2api.py` command. Let the gateway create the folder. Point separate CLI or MCP clients at the same folder and owner port with `MUSEMATION_HOME` and `MUSEMATION_PORT` if you changed the defaults.

- Windows uses an access control list (ACL) limited to the current account, SYSTEM and Administrators. If the program rejects an existing folder, check its Security tab for inherited and explicit grants to other users. Keep keys, settings, receipts and backups private.
- macOS and Linux use owner-only permissions (`0700` for the state directory and `0600` for key and settings files).

`setup` saves the backend and browser configuration in the selected home. `serve` uses that configuration. To persist changes, use `setup`. Overrides passed to `login` or `serve` apply to that invocation only.

### Optional CLI launcher

After starting the server, open another terminal in the same source folder. In PowerShell, apply the UTF-8 setting above, install the launcher and check the server status.

```powershell
$launcher = (python -B muse2cli.py install-cli --json | ConvertFrom-Json).path
& $launcher status --json
```

The installer returns the full path to `muse.cmd`. The PowerShell call operator `&` runs that path even if its folder is outside `PATH`. On macOS and Linux, run `python3 -B muse2cli.py install-cli --json` and use `~/.local/bin/muse status --json`. Use `--bin-dir` to choose a different directory. You can also run `python muse2cli.py status --json` directly on Windows or `python3 muse2cli.py status --json` on macOS and Linux.

## Browser sessions

Only one server/login process may own a home. The dedicated Chromium profile has a second exclusive lock and is controlled over a private pipe, without a TCP debug port. It is never a copied personal browser profile. Leave unrelated browser windows alone.

Aside Browser also works on Windows. Install the Aside CLI and keep the signed-in profile’s window open. Choose that profile during `start` or pass `setup --aside-profile ID` using an ID from `aside host profiles`. If all accounts use Aside, no separate Chromium installation is needed. The gateway opens one tab in the selected profile and closes it on normal shutdown. It does not inspect other tabs, copy cookies or saved passwords, or store a copy of that profile. Locks and receipts stay in the private home. Use a different profile per account. `setup --aside-profile off` returns an account to a dedicated window.

Aside hides the tab from the tab strip until `start` or `login` needs your attention. It then shows the tab with a notification. A forced stop can leave the tab open. Close it manually if needed.

Only macOS can reuse a signed-in Google Chrome profile through Apple Events. Use `setup --chrome-profile "Profile 1"` with the profile's directory name (the end of the profile path in `chrome://version`), or take the option `start` offers. The product has Chrome open one window of its own in that profile and runs its fixed page functions in that tab, in a script world the page's own scripts cannot read. To find that window it looks at the address of windows that opened after it asked for its own, Chrome comes to the front for a moment as the window opens; the product then gives the front back to the Chrome window that had it and to the application the owner was working in, and does not bring the window in front of that application again. Chrome stops a page it shows nowhere: one whose window is covered whole, is in the Dock or is on another desktop. Such a session reports `browser_window_hidden`, takes no job, and types nothing; queued jobs wait for it. With a job waiting and another application in front, the product puts its window on top of Chrome's own windows, which takes neither the front nor the keyboard from that application, and puts back the window it covered when the turn ends. With Chrome itself in front it moves nothing, because the window would take what the owner types; if the owner comes to Chrome during a turn, the window goes back under theirs. A turn whose message had gone when the window stopped showing waits for it to show again, and ends `uncertain` with `browser_window_hidden` when its time runs out. Keep part of that window in view, or use an Aside profile, which needs no window. It takes no address or content of any other tab, and no cookie or saved password. It closes the tab when the session ends. The profile must allow this under View > Developer > Allow JavaScript from Apple Events. That setting lets every program macOS allows to control Chrome run scripts in any tab of that profile, so a profile kept for this use is the safer place for it; until then the status is `chrome_scripting_off`, and `start` waits there for the owner. macOS asks once whether the terminal may control Chrome, and a refusal shows as `chrome_automation_denied`. A tab the owner closes, or a Chrome that quits, ends the session with `restart_required`; the product does not start Chrome again by itself. `--chrome-profile off` returns the account to a dedicated window. Muse prepares its composer only in a visible tab, so do not cover that tab with another one in the same window.

## Browser accounts

While the server is stopped, set up the default account and then repeat `setup --account NAME` for each additional account. Use `login --account NAME` for each dedicated profile. Sign in through Meta Muse. Names use 1 to 32 lowercase letters, digits, underscores or hyphens and begin with a letter or digit. Up to 32 accounts including `default` share one ledger. Use separate homes for named connector keys and browser pools.

`--account-cap` limits each account and `--dispatch-cap` limits the whole route over the same rolling five hours. Set them on `setup` to persist the limits. Check the original conversation before resuming a worker held for uncertain delivery. Finish or cancel outstanding browser jobs before changing membership or URLs. `account-remove --account NAME` unregisters a named worker without deleting its private profile. Re-registering that name reuses its profile and receipts.

## Status

Use `python muse2api.py status` on Windows or `python3 muse2api.py status` on macOS and Linux to check authenticated readiness without submitting a request to the model. Process health, browser readiness and a completed live reply are separate observations. A signed-in session may later expire, reach a quota or encounter a changed web UI.

Common browser issues include an expired login, a changed page layout, a disconnected driver or a hidden Chrome window on macOS. Check the affected profile and restart if requested. An attached Aside profile adds four more: the Aside CLI is missing, Aside is not running, the profile's window is closed, or the profile ID is unknown. Each profile's `session` shows `dedicated_profile` or `existing_profile`. `browser_human_check_required` also covers Muse's age check at `muse.ai/access/verification`, which only the account owner can complete.

## Interruption and recovery

A durable accepted job is recorded before the driver can click Send. The driver writes a private receipt before dispatch and uses the receipt to prevent a second click for the same job. A completed receipt can replay its stored text. An incomplete receipt cannot prove non-delivery and becomes uncertain.

After a crash, previously running browser jobs become `uncertain` and the route is held. Confirm the earlier turn in the provider UI, inspect the job with `client.py get`, and then explicitly resume the route using the existing owner API/CLI. Resuming allows subsequent jobs; it does not retry the old job. A transport timeout/cancel closes the driver; after owner resume the runner can recreate it with the same profile and receipts.

For a changed profile, channel or transport, old queued jobs stay on their original route. Restore the original setup to process them, or cancel them and make a deliberate new request. Active connector or gadget jobs must be finished or cancelled before entering browser mode.

Stop the foreground server with Ctrl+C. On macOS and Linux, SIGTERM also requests a clean shutdown. Held API streams are notified before the listeners close. Private state and completed job results remain. It does not install a daemon, tunnel, login hook or system service.

## Update and rollback

1. Stop the foreground server and confirm no request is still being delivered.
2. Back up the entire private home while stopped, including the ledger, keys, settings, browser receipts and profile. This backup can contain browser credentials. Keep it private and check permissions or ACLs again after restoring it.
3. Extract the new version into a separate directory; keep the same private home.
4. Run its offline tests, start it, and check capabilities/readiness before submitting a new request.

Responses metadata is stored alongside existing jobs. Existing connector state remains valid. Before rolling back, resolve or cancel queued work and investigate uncertain turns with the current version. Older versions may lack browser recovery or support for the current ledger format. Never replace a live ledger with an older backup to retry a request.

## Build and validation

Use `python` in place of `python3` on Windows. Building a release also requires Git.

```sh
python3 -B -m unittest discover -s tests -v
node --test tests/browser_driver.test.mjs
python3 tools/build_release.py --output dist
```

The builder requires a clean Git checkout and creates a deterministic source ZIP, a file manifest and SHA-256 checksums. It excludes private state, keys, browser profiles and local logs. The offline Python tests and Node.js protocol and DOM fixtures use synthetic responses. Check native browser operation and provider account availability separately for each release.

