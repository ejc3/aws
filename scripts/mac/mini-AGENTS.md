# This Mac mini (agents read this first)

A shared build and test Mac. Agents reach it with `ssh mini` from a dev box. Installed and kept
current by ejc3/aws `scripts/mac-setup.sh mini`; the sections marked "found" below are written
by `mac-agents-md` from what is on the machine now (hourly, and at every setup). Do not edit this
file by hand: change `scripts/mac/mini-AGENTS.md` in ejc3/aws.

## Rules

- **A workspace of your own per task:** `(umask 077; mktemp -d ~/agent-work/task.XXXXXXXX)`. Copy
  the exact revision in; copy results out; remove only what you made.
- **Heavy builds take a slot:** `mac-build --status` shows the two, and whether CI runs. While a CI job
  runs in the VM here, only one host build starts at a time; one already running is never stopped.
  `swift`, `xcodebuild` and `xcrun` in `~/.local/bin` take a slot automatically; run anything else heavy
  through it yourself (`mac-build cargo build --release ...`), since a toolchain of your own on PATH, or
  a full path such as `/usr/bin/xcodebuild`, skips the shims.
- **A simulator takes a slot too.** `xcrun simctl boot` waits for one, and it is held until that simulator is
  shut down or your script ends; your script's builds run in it. Best is the whole script in one slot, simulator
  included: `mac-build ./my-ui-test.sh`. Shut down what you boot. After 30 minutes with no build the slot
  goes to others.
- **Usually there is one slot, because CI is busy most of the day.** A build that waits says who holds it and for
  how long, and starts by itself, first come, first served. Its place in line ends with it: one you stop and start
  again goes to the back. Do not go round it (a full path, `MAC_BUILD_SLOT`, `MAC_BUILD_SLOTS`): on
  2026-12-22 that load kept a merge batch's simulator from starting, with ten pull requests in it.
- **A waiting build looks like a running one in `ps`:** its elapsed time includes the wait. `mac-build --status`
  says who really holds a slot.
- **The CI runners come first.** They are VMs on this machine's cores, so everything you start over
  SSH runs at nice 10 and yields to them. Do not raise it back, and do not run two heavy builds of
  your own at once.
- **No keys or tokens are copied here.** An App Store Connect key stays on the box that holds it:
  make provisioning profiles there (through the API) and send only the profile.
- Other agents' directories under `~/agent-work` are theirs: read them for how something was done,
  never change or delete them.

## Building an iOS app on the host

The CI runners are VMs on this machine; the host has its own toolchain for a build a device
needs. In a build shell: `source ~/agent-tools/env.zsh` (Node, pnpm, XcodeGen, Ruby 3.3 and
CocoaPods; the system Ruby is too old for CocoaPods). Then as CI does: `pnpm install
--frozen-lockfile --ignore-scripts`, `xcodegen generate`, `pod install`, `xcodebuild`.

**Signing for a device.** The login keychain is locked to every session but the owner's own, so
`codesign` over SSH (or in a LaunchAgent) fails with `errSecInternalComponent`. Sign with a
development keychain made for agents (found below): unlock it for the build with the password
file beside it (read on this machine, never printed or copied off), and pass
`OTHER_CODE_SIGN_FLAGS="--keychain <path>"`. Point only the app's and its test target's signing
at their profiles, in your copy of the project, so the Pods targets keep theirs; a wildcard App
ID's profile covers a UI-test runner.

## Take a claim on a phone before you use it

Several projects share the same phones. A message is not a lock: sessions close, inboxes fill, and a
phone has sat free for hours while an agent waited for a reply that could not reach it (2026-12-02). Use
`mac-device`, which works like `mac-build --status` for build slots:

```sh
mac-device --status                                   # who holds each phone, since when, until when
mac-device take "<udid|name>" --owner "<project, agent, PR>" --minutes 30
mac-device release "<udid|name>" --owner "<project, agent, PR>"
```

- **Take a claim before any UI test, CPU recording or TestFlight install on a phone, and release it
  after.** Check `--status` first; do not message another session to ask whether a phone is free.
- A claim expires by itself after its minutes (at most 240), so a dead session cannot hold a phone. Take
  only as long as the job needs; to run longer, take again with the same `--owner` to renew.
- Only the holder (the same `--owner` text) releases early. Never release another's claim: if it is
  stale it expires, and if it is not, wait or use the other phone. `take` on a held phone exits 1 and says
  who holds it and until when.
- **"Device service not answering" is not "no phone".** The hourly `mac-device health` restarts a hung
  `CoreDeviceService` by itself (never while a phone is claimed) and says so above the phones in `--status` and in
  this file's devices section. "Xcode's components are not installed" is not a hang: Xcode was updated, and the root
  daemon `com.ejc3.xcode-setup` installs them once no build runs and no phone is claimed. `cat
  /Library/com.ejc3.xcode-setup/state` says what it is doing. Do not run `devicectl` or `xcodebuild -runFirstLaunch`
  yourself meanwhile: they ask for an administrator, and `take` refuses until it is done. A phone flagged "needs a person" (unavailable for hours) needs a cable, an unlock or
  Trust This Computer: report it once to the owner instead of retrying.
- Claims are files under `~/agent-work/devices/`, one per UDID. Messages to another session are a
  courtesy, never the lock.

## Testing on the attached iPhones

The phones below are on USB with Developer Mode on, signed in to the owner's account. TestFlight is
**installed on the iPhone 14 Pro Max** (the owner, 2026-12-02); the iPhone 12 did not have it when last
checked (2026-11-25, ejc3/aws#1062), and installing it is the owner's. A check that needs a real device (a
universal link tapped, a sign-in sheet, push, the camera) is yours to run: never hand the owner a step
these phones can do.

Limits on those phones: work only in the app under test, TestFlight and the system prompts it raises. No
purchases, no payment or Apple Account sheets, no settings outside the app's own, and nothing in the
owner's other apps.

- `xcrun devicectl device info apps` does not list App Store or TestFlight apps, not even with
  `--include-all-apps`. An app missing from it proves nothing.
- On the iPhone 14 Pro Max, test the build testers run first: the project's TestFlight build,
  installed by a UI test driving `XCUIApplication(bundleIdentifier: "com.apple.TestFlight")`. Build and
  sign a development build only when TestFlight lacks the change.
- A development build signed here uses the agent keychain and the "Agent wildcard dev mini two phones"
  profile, which covers both phones. A wildcard profile cannot carry Push Notifications or Sign in with
  Apple, so an app with those entitlements will not sign with it. For a measurement-only build, leave
  them out of that copy and say so beside the numbers; to prove push or Sign in with Apple, use the
  TestFlight build. On a phone without TestFlight,
  `XCUIApplication(bundleIdentifier: "com.apple.TestFlight").activate()` fails.
- **A locked phone refuses every launch** ("Unable to launch … because the device is locked"). A
  phone asleep with no passcode asked for (`devicectl device info lockState`) wakes in the test with
  `XCUIDevice.shared.press(.home)` and a swipe up on the springboard; only a passcode needs the owner.
- Open a link in the app with a UI test, `XCUIApplication(bundleIdentifier:).open(url)`, as iOS hands
  it over once it has resolved a universal link. `XCUIDevice.shared.system.open(url)` opens an `https`
  URL in the browser, never through universal links. Whether iOS routes the domain rests on the signed
  entitlement and Apple's CDN copy of the association file; a real tap needs a link in another app.
  System prompts belong to `XCUIApplication(bundleIdentifier: "com.apple.springboard")`, a sign-in
  sheet's page to `com.apple.SafariViewService`; keep screenshots with `XCTAttachment(screenshot:)`.
  Pass values to the runner as `TEST_RUNNER_<NAME>` in `xcodebuild`'s environment (not as build
  settings); it sees `<NAME>`.
