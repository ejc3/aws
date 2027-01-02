# tmux + Eternal Terminal setup

How dev sessions are organized on the dev boxes and jumpbox, plus the `t-claude`
launcher. All of this is written by terraform (`dev-user-data.tf`) — `~/.tmux.conf`
and the `t-claude` function (`t-claude.zsh`, sourced from `~/.zshrc`) — so it
survives instance recreation.

## Connecting (no disconnects + native scroll)

- **Connection:** In Prompt (Panic), use an **Eternal Terminal (ET)** connection to
  `<box>:2022` with the `fcvm-ec2` key. ET auto-reconnects and survives sleep, IP
  changes, and flaky networks — over one TCP connection on port 2022 (already open in
  the security group). Plain **SSH on :22 is always the fallback** — you can't be locked out.
- **Scrolling — native swipe, no copy-mode.** `~/.tmux.conf` is tuned so a two-finger
  swipe scrolls **Prompt's own scrollback**, as if tmux weren't there. Three settings
  make this work, and all three are load-bearing:
  1. `smcup@/rmcup@` — tmux never enters the alternate screen (which has no scrollback)
  2. `status off` — the single pane is exactly full-screen, so tmux never scrolls
     inside a DECSTBM region (region-scrolled lines are discarded by the terminal)
  3. `indn@` — tmux scrolls with plain linefeeds, never `CSI S` (Prompt drops
     CSI-S-scrolled lines from its scrollback)
  **The invariant: ONE pane, filling the whole terminal.** Splitting panes silently
  stops output from reaching Prompt's scrollback (it comes back when you return to a
  single full-screen pane). Switching windows/sessions interleaves redraws of a
  different buffer into the scrollback — usable, but expect visual seams. `mouse off`
  is deliberate and pinned: with `mouse on`, tmux steals wheel events into copy-mode,
  and tmux 3.8 flips the default to on.
  Do **not** attach with `tmux -CC`: no iOS client implements control mode (verified —
  Prompt included); a plain `tmux attach` is correct here.
  Keyboard fallback that always works: `Ctrl-b [`, then PageUp / arrows, `q` to exit.
- **Rotation / second clients:** every resize (phone rotation, attaching from a
  laptop at a different size) triggers a full redraw and can leave duplicated rows in
  the scrollback, hard-wrapped at the old width. Cosmetic, not data loss. When it gets
  noisy, `clear` starts a clean stretch. Prefer detaching other clients while driving
  from the phone.

## The tmux model (quick reference)

```
tmux SERVER (one per USER: the socket lives in the user's own private
             ~/.local/state/tmux directory, visible only to that user)
└── SESSION    a group of related projects — you attach/detach here (this is what persists)
    └── WINDOW one project (a folder) — a "tab"; one visible at a time, fills the screen
        └── PANE a split running one program (claude, a shell, …)
```

**Per-user servers.** Every account on a box (colton, connor, colin, ejc3, …, and ubuntu
on the metal hosts) keeps its tmux socket directory under its own home:

- the socket directory is `~/.local/state/tmux` (mode `0700`, owned by the account), and
  tmux creates its `tmux-<uid>` socket subdirectory inside it with mode `0700`;
- while tmux already creates `/tmp/tmux-<uid>` with mode `0700` and `nextjs-ct` already
  isolates `/tmp` per container, keeping the socket directory under `$HOME` avoids shared
  `/tmp` visibility and pre-creation issues on multi-user hosts and keeps long-lived sockets
  out of 7-day `systemd-tmpfiles` `/tmp` cleanup;
- one shared resolver (`~/.config/tmux-tmpdir.sh`, sourced from `~/.zshenv`, `~/.zshrc`,
  `~/.bashrc`, and `~/.profile`) sets `TMUX_TMPDIR` across interactive shells, non-interactive
  SSH (`cmux`), bash, and `machinectl shell`, matching `agents-start`, `fcvm-claude-active-repos`,
  `claude-rc-ensure`, `agent-session-sync`, `agent-claude-retire`, `opencode-seed-session`,
  `dev-box-triage.sh`, and the live-session upgrade guard in `dev-bin-update.sh`.

**Zero-split-brain migration:** live boxes do not restart tmux when this deploys. While a
pre-migration server is still answering on `/tmp/tmux-<uid>/default` (and no socket exists in
`~/.local/state/tmux` yet), every shell and helper automatically keeps `TMUX_TMPDIR=/tmp` so
existing sessions, `t-claude`, Remote Control repair, repo auto-launch, idle retirement, and
OpenCode seeding stay attached to the same server. Once a box reboots (or that `/tmp` server
exits), new sessions automatically start in `~/.local/state/tmux`.

## t-claude — launch / organize claude in tmux

```
t-claude [SESSION] [--resume <id>]
```

| Level | Named / keyed by |
|---|---|
| **session** | the name you pass (`Apps`, `Backend`, `AWS`); omit it → `<folder>-<hash>` (unique per directory) |
| **window** | the **folder** you launch from. Identity is the folder *path* (a hidden `@tclaude_key` window option), so two same-named folders never collide, and the same folder in two sessions is two windows |
| **pane** | t-claude never creates panes. You *can* split (`Ctrl-b %` / `Ctrl-b "`), but **splits break native swipe scrollback** (see above) — prefer separate windows |

Each window runs `claude --resume --dangerously-skip-permissions` (or
`claude --resume <id> --dangerously-skip-permissions` when you pass `--resume`).

### Examples

```
cd ~/web-frontend && t-claude Apps                 # session Apps, window web-frontend
cd ~/mobile-app   && t-claude Apps                 # + window mobile-app (same session)
cd ~/api-gateway  && t-claude Backend              # session Backend, window api-gateway
cd ~/infra        && t-claude AWS                  # session AWS, window infra
cd ~/web-frontend && t-claude Apps --resume conv7  # 2nd window "web-frontend-conv7"
cd ~/scratch      && t-claude                      # session "scratch-<hash>" (per-dir default)
```

Result on one machine:

```
├── SESSION Apps      ├── web-frontend  ├── mobile-app  └── web-frontend-conv7
├── SESSION Backend   └── api-gateway
└── SESSION AWS       └── infra
```

### Guarantees
- **Idempotent** — re-running from the same folder+args reuses that window; no duplicates.
- **Manual-safe** — only windows t-claude creates carry `@tclaude_key`. Windows or sessions
  you create by hand are never found, reused, renamed, or closed — t-claude only selects its
  own or adds a new one.
- Verified with an adversarial suite: bash + zsh, exotic folder names (spaces / dots / colons /
  leading-dash / unicode / `PWD=/`), every argument form, manual-window collisions, and a
  400-op randomized fuzz.

## Relationship to cmux linked-view

cmux (the Mac terminal, `manaflow-ai/cmux`) has a **linked-view** mode that aggregates all of
a host's tmux sessions into one hidden `cmux-view-*` session — using `link-window` — and drives
them over a single `-CC` connection (ejc3 PRs #7021 / #7022 / #7107 / #8428). `t-claude` is the
**server-side organizer** that emits exactly the clean shape linked-view aggregates and renders:
session = project group, window = project, pane = your splits. **t-claude organizes; cmux
linked-view displays.**

## Where it lives
- **`t-claude.zsh` and `nosync-wrap` now live in their own repo:
  [github.com/ejc3/t-claude](https://github.com/ejc3/t-claude).** They used to be vendored
  here; see `t-claude.MOVED.md`. Edit them there, not in this repo.
- `dev-user-data.tf` → `local.shell_setup` writes `~/.tmux.conf` and **fetches**
  `t-claude.zsh` (→ `~/.config/t-claude.zsh`, sourced from `~/.zshrc`) and `nosync-wrap`
  (→ `/usr/local/bin`) from the raw GitHub URLs at boot. The fetch is guarded (non-empty
  check) and non-fatal: on failure the source line no-ops and t-claude falls back to bare
  claude.
- The running jumpbox + dev boxes already have it; recreated boxes fetch it on setup, and
  the self-update service re-fetches so boxes track the repo's `main`.
