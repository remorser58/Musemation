# Muse2api operations

## Install and start

Download the release source archive and its SHA-256 file, verify the checksum, and extract into a versioned directory. Keep private state outside the source directory. Requirements are Python 3.10+, Node.js 22+ and Chrome/Chromium on macOS or Linux. A visible login session requires a desktop display; `--headless` is for a profile that is already signed in. Windows is not supported by this release.

From an interactive terminal run `python3 muse2api.py` to set up and start the product. The same command reuses a saved configuration or opens the live account menu when the server is already running. Use `start --home` with a directory for a separate installation. `doctor` checks local prerequisites without opening a browser, starting a server or submitting work. `manage` controls individual accounts on a running instance. A noninteractive invocation without a command still selects `serve`.

Run setup, login and serve as shown in README. Pass `--chromium /absolute/executable` if auto-discovery cannot locate the browser. Setup does not send a provider request or print keys. It creates owner-only files and reuses the existing job ledger without changing billing consent.

After signing in, press Ctrl+C in the terminal running `login`. This closes the dedicated browser while retaining its saved profile. Start `serve` only after that command exits; a second server cannot use a home still owned by `login`.

`setup` saves backend and browser configuration in the selected home. `serve` uses that configuration. Flags passed only to `login` or `serve` override that invocation; use `setup` to persist changes. Use the same `--home` for every product command. The default homes are `~/.duetomation` and `~/.musemation`.

Only one server/login process may own a home. The dedicated Chromium profile has a second exclusive lock and is controlled over a private pipe, without a TCP debug port. It is never a copied personal browser profile. Leave unrelated browser windows alone.

An account can instead send through an Aside Browser profile its owner is already signed in to. Use `setup --aside-profile ID` with an ID from `aside host profiles`, or take the first option `start` offers when it finds a signed-in profile. The product opens one tab in that profile through the Aside CLI and closes it when the session ends, however the product is stopped. It takes no address or content of any other tab, and no cookie or saved password, and keeps no profile directory for that account; the account's lock and receipts stay in the home. Aside must be running with that profile's window open. Each account needs a profile of its own, and `--aside-profile off` returns one to a dedicated window. Aside keeps that tab out of its owner's tab strip. When the owner has to act there, `start` and `login` have Aside hand the tab over: it appears in the tab strip with a notification that says why. Stop the product with Ctrl+C or SIGTERM. A forced kill of its processes leaves that tab open, and you close it by hand.

On macOS an account can also send through a Google Chrome profile its owner is already signed in to. Use `setup --chrome-profile "Profile 1"` with the profile's directory name (the end of the profile path in `chrome://version`), or take the option `start` offers. The product has Chrome open one window of its own in that profile and runs its fixed page functions in that tab through Apple Events, in a script world the page's own scripts cannot read. To find that window it looks at the address of windows that opened after it asked for its own, Chrome comes to the front for a moment as the window opens; the product then gives the front back to the Chrome window that had it and to the application the owner was working in, and does not bring the window in front of that application again. Chrome stops a page it shows nowhere: one whose window is covered whole, is in the Dock or is on another desktop. Such a session reports `browser_window_hidden`, takes no job, and types nothing; queued jobs wait for it. With a job waiting and another application in front, the product puts its window on top of Chrome's own windows, which takes neither the front nor the keyboard from that application, and puts back the window it covered when the turn ends. With Chrome itself in front it moves nothing, because the window would take what the owner types; if the owner comes to Chrome during a turn, the window goes back under theirs. A turn whose message had gone when the window stopped showing waits for it to show again, and ends `uncertain` with `browser_window_hidden` when its time runs out. Keep part of that window in view, or use an Aside profile, which needs no window. It takes no address or content of any other tab, and no cookie or saved password. It closes the tab when the session ends. The profile must allow this under View > Developer > Allow JavaScript from Apple Events. That setting lets every program macOS allows to control Chrome run scripts in any tab of that profile, so a profile kept for this use is the safer place for it; until then the status is `chrome_scripting_off`, and `start` waits there for the owner. macOS asks once whether the terminal may control Chrome, and a refusal shows as `chrome_automation_denied`. A tab the owner closes, or a Chrome that quits, ends the session with `restart_required`; the product does not start Chrome again by itself. `--chrome-profile off` returns the account to a dedicated window. Muse prepares its composer only in a visible tab, so do not cover that tab with another one in the same window.

## Browser accounts

While stopped, set up the default account, then repeat `setup --account NAME` and `login --account NAME` for each additional account. Use distinct private channel URLs for Duet and sign into each dedicated profile through the provider. Names use 1 to 32 lowercase letters, digits, underscores or hyphens and begin with a letter or digit. Up to 32 accounts including `default` share one ledger. Use separate homes for named connector keys and browser pools.

`--account-cap` limits each account and `--dispatch-cap` limits the whole route over the same rolling five hours. Set them on `setup` to persist the limits. Check the original conversation before resuming a worker held for uncertain delivery. Finish or cancel outstanding browser jobs before changing membership or URLs. `account-remove --account NAME` unregisters a named worker without deleting its private profile. Re-registering that name reuses its profile and receipts.

## Status

`python3 muse2api.py status` reads authenticated readiness without making a model request. Process health, browser readiness and a completed live reply are separate observations. A signed-in session may later expire, reach a quota or encounter a changed web UI.

Common browser reasons include login required, missing channel, changed account/channel, existing draft, layout mismatch, driver disconnected, a Chrome window that shows nowhere, or restart required. Inspect the same dedicated browser window. The gadget backend requires a previously paired official Linux SDK and does not install or pair it automatically. An attached Aside profile adds four more: the Aside CLI is missing, Aside is not running, the profile's window is closed, or the profile ID is unknown. Each profile's `session` shows `dedicated_profile` or `existing_profile`. `browser_human_check_required` also covers Muse's age check at `muse.ai/access/verification`, which only the account owner can complete.

## Interruption and recovery

A durable accepted job is recorded before the driver can click Send. The driver writes a private receipt before dispatch and uses the receipt to prevent a second click for the same job. A completed receipt can replay its stored text. An incomplete receipt cannot prove non-delivery and becomes uncertain.

After a crash, previously running browser jobs become `uncertain` and the route is held. Confirm the earlier turn in the provider UI, inspect the job with `client.py get`, and then explicitly resume the route using the existing owner API/CLI. Resuming allows subsequent jobs; it does not retry the old job. A transport timeout/cancel closes the driver; after owner resume the runner can recreate it with the same profile and receipts.

For a changed profile, channel or transport, old queued jobs stay on their original route. Restore the original setup to process them, or cancel them and make a deliberate new request. Active connector/device jobs must be finished or cancelled before entering browser mode.

The server stops with Ctrl+C or SIGTERM. Held API streams are notified before the listeners close. Private state and completed job results remain. It does not install a daemon, tunnel, login hook or system service.

## Update and rollback

1. Stop the foreground server and confirm no request is still being delivered.
2. Back up the entire private home while stopped, including the ledger, keys, settings, browser receipts and profile. This backup contains credentials managed by the browser and must remain private.
3. Extract the new version into a separate directory; keep the same private home.
4. Run its offline tests, start it, and check capabilities/readiness before submitting a new request.

Version 0.6.0 adds Responses metadata without replacing jobs or bumping the legacy SQLite user version. Existing connector state remains valid. For a rollback after using browser mode, first use the current version to resolve/cancel queued work and recover any uncertain turn; an older server cannot perform the new browser recovery. Never replace a live ledger with an older backup to make a request retry.

## Build and validation

```sh
python3 -B -m unittest discover -s tests -v
node --test tests/browser_driver.test.mjs
python3 tools/build_release.py --output dist
```

The builder requires a clean Git checkout and creates a deterministic source ZIP, a file manifest and SHA-256 checksums. It never packages a home directory, keys, browser profiles or local logs. CI runs Python regression suites on Linux/macOS and Node protocol/DOM fixtures. Offline fixtures use synthetic responses and never prove real provider availability. Native browser and provider account checks are release evidence recorded separately.

