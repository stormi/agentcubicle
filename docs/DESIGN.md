# Design

Durable design rationale and architecture decisions for `agentcubicle`,
the "why" behind non-obvious choices, meant to outlive any single
session. This is git-tracked and permanent, unlike
`.agentcubicle/MEMORY.local.md` (private, ephemeral work memory), and
distinct from the other git-tracked docs: `README.md` (user-facing usage)
and `CONTRIBUTING.md` (contributor-facing policy). See
`.agentcubicle/AGENTS.local.md`'s "Memory" section for how the durable
docs and the ephemeral memory are meant to relate.

Deliberately avoids citing specific commit hashes or session dates,
because those rot (this repo's entire history was rewritten once already,
invalidating every hash cited anywhere at the time) or become
irrelevant. `git log`/`git blame` are the authoritative source for
"when" and "which commit"; this file is for "why," which doesn't change
just because the code around it does.

## Naming

Named `agentcubicle`, renamed from an earlier `opencode-docker`, chosen
after checking for GitHub name collisions, over roughly twenty other
rejected candidates that were already taken.

## Container `$HOME` vs. the project directory

The container's `$HOME` (`/home/user`) and the bind-mounted project
directory (`/home/user/project`) are deliberately separate paths, not
overlaid (an earlier design conflated them as `/work`). `$HOME` is
throwaway scratch space discarded when the container exits; the project
directory is the user's real, persisted work. Keeping them as distinct,
clearly-named paths means it's never ambiguous which files are
ephemeral container state and which are the user's actual files, which
matters both for correctness (nothing important should ever be
written under `$HOME`) and for the mount-narrowing decisions below
(scoping recursive operations like `chown -R` to skip the project mount
relies on it being a clearly separate subtree).

A side effect of the fixed mount path is that every project looks like a
directory named `project` from inside the container, and a project that is
not a git repo has no repo name either. Only the host knows the real name,
so the script passes `basename` of the host working directory as
`AGENTCUBICLE_PROJECT_NAME` (for both tools, through the same `EXTRA_ENVS`
list as everything else, so it reaches both engine paths without touching
the single-quoted entrypoint). The main consumer is a propagated
`statusLine` command. An explicit `--env AGENTCUBICLE_PROJECT_NAME=...`
wins.

## Claude Code project state persistence

Claude Code normally keeps per-project memory, transcripts, and
worktree state under `~/.claude/projects/<encoded-path>/`, but every
container gets a fresh throwaway `$HOME`, so that would be wiped every
run. `CLAUDE_CONFIG_DIR` is instead pointed at
`/home/user/project/.agentcubicle/claude-home`, inside the read-write
project mount, so it persists across container recreations without
ever giving the container host access outside the project directory,
a hard constraint from the project's inception, not something added
later for convenience.

The host `settings.json` is copied into `claude-home` **only on the
first seed**: the `cp` is guarded by
`[ ! -f "$CLAUDE_STATE_DIR/settings.json" ]`, so once the persisted
copy exists it is authoritative and the (still read-only-mounted) host
file is ignored for seeding on every subsequent run. Two consequences
follow, and they are the point: settings Claude Code writes
*in-container* (a `/model` choice, say) **persist for that container**
across recreations; and editing the host `settings.json` afterward does
**not** propagate back into an already-seeded container, so each
container captures the host state as of its own first run and then
diverges (two containers can legitimately end up on different models).
This is deliberately the opposite of `opencode`, whose config is
re-copied from the host on every run (see "opencode provider and model
configuration") and therefore always reflects the current host while
persisting nothing written in-container. Divergence is the price of
persistence, and persistence is exactly what `claude` needs, since it
accumulates real per-project state, whereas `opencode` does not.

This directory is the one exception to the "recursive `chown -R` skips
the project mount" rule above. The entrypoint creates and seeds
`claude-home` during its root phase (the `mkdir` and the
`settings.json` / `.claude.json` seeds happen before the `su` that
drops privileges), so unlike the user's own files (which the host
writes and which therefore already carry the host UID/GID), it is born
`root:root`. Because it lives *inside* the skipped project mount, the
blanket fixup never touches it, and the unprivileged user we drop to
would hit EACCES writing its own state. So `claude-home` gets its own
explicit `chown -R $HOST_UID:$HOST_GID` right after it's seeded. The
chown is unconditional, which also self-heals a directory left
`root:root` by an older, buggy build on the next run.

The whole root-phase-and-chown scheme above is the **Docker** model. Under
rootless **Podman** none of it applies (see "Container engine" below): the
process already runs as the mapped user, so `claude-home` is born owned by
that user and needs no chown.

### Keys that always follow the host

Seed-once is right for settings Claude Code writes about itself in a given
container, and wrong for settings the user thinks of as theirs rather than
that container's. A status line is the second kind: editing it per
container, or deleting `claude-home/settings.json` to force a re-seed (and
losing everything else in it) is not a reasonable way to change how a
prompt looks.

So there is a second channel next to the seed: `CLAUDE_PROPAGATE_KEYS`, an
allowlist of top-level keys read from the host `settings.json` on every run
and merged **last** into the persisted copy, so they win over both the seed
and anything written in-container. The merge is a shallow `+` in the same
`jq` invocation that sets `skipDangerousModePermissionPrompt`, so a
propagated key replaces its previous value wholesale rather than being deep
merged. Keys the host does not define are not in the merge object at all,
which is deliberately not the same as mirroring the host: removing a key on
the host leaves the container value alone rather than deleting it. Adding
the next key is one array entry, plus a `case` arm if it needs validating.

Extraction and validation happen on the **host** side, not in the
entrypoint, for two reasons: the entrypoints live inside a single-quoted
`sh -c '...'` string where a `jq` program of any complexity is painful to
quote, and a warning about the host's own config belongs where the user can
act on it. The accepted object is passed in base64 (`CLAUDE_PROPAGATE_B64`),
the same trick the redacted opencode config uses, so its JSON never has to
survive that quoting region.

`statusLine` is validated because only an inline command can run in the
container: a `command` whose first word is a path names a host script that
is not in the container's filesystem, and the resulting status line would
just fail silently every render. Such a value is skipped with a warning, and
the same key is also stripped from the *seed* copy
(`CLAUDE_SEED_STRIP_JQ`), since otherwise a fresh container would receive
through the seed exactly the value we just said we would not propagate. The
first-word test is a heuristic and knows nothing about what an inline
command calls: `python3 -c ...` passes even if the script it runs needs a
host-only file.

## User-configured packages

Users can add Alpine packages through a per-user file,
`~/.config/agentcubicle/packages`, and other tools through
`~/.config/agentcubicle/install.sh`.

- **Per user, outside the project.** Both files live in
  `~/.config/agentcubicle/`, not in `.agentcubicle/`. That directory is
  bind-mounted into the container (the agent's rules, memory and Claude
  state live there), so anything in it is editable by the agent. These files
  decide what is installed into the image as root, and `install.sh` is
  arbitrary code: a project-local copy would let the agent write a script
  that runs as root on the host's next `setup`, outside the sandbox. The
  host config directory is not mounted into the container. It also matches
  the image, which is a single shared `agentcubicle` for all
  projects: there is one list, so there is no "last project wins" ambiguity.
  The path is fixed at `$HOME/.config/agentcubicle`, like the existing
  `$HOME/.config/opencode` lookup, and `XDG_CONFIG_HOME` is not consulted.
  Per-project lists would need a per-project image, which is not worth it
  unless image size becomes a problem.
- **Plain text, not JSON.** One entry per line, in the same `pkg` or
  `pkg:binary` form as the built-in list. It is easy to write by hand and
  needs no `jq`, which the image-building path does not otherwise depend on.
  Entries are validated against a strict name pattern because they end up
  in a Dockerfile `RUN` line.
- **A hash label, not a rebuild.** `setup` used to exit as soon as the image
  existed, so an edited list would never have taken effect without
  `setup --clear` and a full rebuild. Instead, the image carries an
  `agentcubicle.user-packages` label holding a hash of the sorted package
  names. When it differs from the current file, `setup` builds a thin layer
  on top of the existing image, as `--claude` does, rather than starting
  over. An absent label equals an empty list, so existing images are not
  rebuilt by the upgrade.
- **Removal is not incremental.** A package deleted from the file stays in
  the image, because `apk del` in a new layer would not reclaim the space and
  could break things that came to depend on it. `setup --clear` is the way
  to drop one.
- **`gh` version from the web redirect, not the API.** The base image finds
  the latest GitHub CLI release from where `github.com/cli/cli/releases/latest`
  redirects, not from `api.github.com`: unauthenticated API calls are limited
  per IP, CI runners share IPs, and an empty answer once made the build fetch
  a URL with no version in it. The build now stops with a message when no
  `vX.Y.Z` tag comes back.
- **`install.sh` for non-apk tools, untracked.** A shell script at
  `~/.config/agentcubicle/install.sh` is passed to the build as a base64 build arg
  (the build reads its Dockerfile from stdin, so there is no context for
  `COPY`, and base64 avoids quoting problems) and run as root with
  `sh -eux` as the last build step. It follows `gh`: root, installing into
  `/usr/local/bin`. It gets no hash label, unlike `packages`: an arbitrary
  script cannot be diffed or applied incrementally, and re-running it on top
  of a previous layer would have to be idempotent. So it only runs on a
  fresh build, and the user applies changes with `setup --clear`. `setup`
  prints a reminder when the file exists and the image does not need
  building. `check` cannot verify what it installed. The cost of the build
  arg is that its value is recorded in the image history, so the script is
  not a place for secrets; the README says so.

## Container engine (Docker and Podman)

The engine is chosen once at startup: `AGENTCUBICLE_ENGINE` if set, otherwise
auto-detected preferring `podman`, falling back to `docker`, erroring if
neither is present. Every container call goes through a single `ENGINE`
variable. Two engine differences drive the rest:

- **UID mapping.** Docker (rootful) starts the container as root, remaps the
  baked `user` to your host UID/GID, `chown`s, then `su`s down. Rootless
  Podman cannot do that: its container "root" maps to a subordinate UID, not
  your host user, so a post-remap `user` would write files owned by an
  unusable subuid. Instead Podman runs with `--userns=keep-id:uid=1000,gid=1000`,
  which maps your host user straight onto the image's `user` (UID 1000), and
  the process runs as that user directly, with no root phase, `usermod`, or
  `chown`. Bind-mounted writes then land owned by you on the host in both
  models, by opposite mechanisms. The `su` call ends its own options with
  `--` before the user name: the image's `su` is BusyBox on musl, whose
  option parser keeps reading options after operands, so without it any
  tool argument shaped like a `su` option was taken by `su` (`--help`
  failed with a `su` error, and Claude's `-c` would have replaced the
  command `su` runs). The Podman path starts the tool with `sh -c`, so it
  never had this problem.
- **Config staging.** The Docker path reads host config from under `/root`
  (it is root at that point). The unprivileged Podman process cannot read
  `/root`, so config is staged read-only under `/home/user/.config-host/...`
  and copied into place by the entrypoint. The opencode config mount is
  guarded on the source directory existing, because Podman errors on a
  missing bind-mount source where Docker silently creates it (root-owned).

Supporting details: the locally built image is referenced as
`localhost/agentcubicle` under Podman so it is not mistaken for a registry
short name; `--security-opt label=disable` avoids relabeling the project on
SELinux hosts; and the Wayland socket is staged in a container-local runtime
dir rather than reusing the host `/run/user/<uid>` path. Both engine paths
(file ownership round-trip and host config forwarding) are exercised by the
`engines` CI workflow; the clipboard path is not (runners are headless).

## The tool is not PID 1

Without an init, the tool ended up as the container's PID 1: the entrypoint
shell `exec`s `su`, BusyBox `su` replaces itself with the inner shell, and
that shell `exec`ed the tool (it no longer does, see "Ctrl+Z" below). PID 1 adopts every orphaned process in the
container, and neither Claude Code (Node) nor opencode reaps children it did
not spawn itself, so orphans stayed zombies until the container exited.
Seen in practice: `xclip` (it forks to keep owning the clipboard selection),
`git`, and `timeout` wrappers. Both run paths pass `--init`, so the engine
puts its own init in front (tini as `docker-init`, `catatonit` under
podman), which reaps orphans and forwards signals to its child.

Using the engine's init rather than one baked into the image avoids an image
rebuild for existing users, at the cost of depending on the init binary
being installed with the engine. Docker Engine and podman packages usually
ship it; where one does not, the container fails to start with the engine's
own error, which the README covers. The short probe containers (`check`,
`setup`) do not need it and do not pass it.

## Ctrl+Z

Ctrl+Z in Claude Code or opencode does not reach the terminal driver (the
TUI keeps the terminal in raw mode): the tool restores the terminal and
stops itself with SIGTSTP. When the inner shell `exec`ed the tool, the
stopped tool's parent was the engine init, which reaps children but never
resumes a stopped one, so the session hung with no way back short of
`kill -CONT` from another shell, and that left the TUI's terminal state
broken.

The inner shell now turns on job control (`set -m`) and runs the tool in
the foreground instead of `exec`ing it. The tool gets its own process
group, which holds the terminal. When it stops, the shell takes the
terminal back and sees status 148 (128 + SIGTSTP); it then starts an
interactive `sh -i`, the closest thing to the host shell a real Ctrl+Z
returns to, and resumes the tool with `fg` once that shell exits. `jobs %1`
tells a stop from a tool that really exits with 148. The tool's own exit
status is passed on. Plain `fg` does not work inside that `sh -i`, since
the stopped job belongs to its parent shell; the message printed on
suspend says to exit instead.

The obvious alternative, `tool & wait $!`, does not work: without job
control a background command gets its stdin from `/dev/null`, and `wait`
only returns when the job ends, not when it stops.

The cost is on stop signals. `docker stop` or `podman stop` sends SIGTERM
to the init, which forwards it to its child, now the shell rather than the
tool. The shell exits, the init follows, and the tool is killed along with
the rest of the container without getting a SIGTERM of its own. A trap in
the shell cannot forward it: BusyBox `sh` runs traps only after the
foreground job returns. Quitting the tool normally, resizing the window
(SIGWINCH goes to the terminal's foreground process group, the tool) and
Ctrl+C (handled by the TUI as a key) are unaffected.

## Timezone

Containers used to run in UTC with no zone data at all, so local dates were
off and named-zone lookups failed (`zoneinfo.ZoneInfo("Europe/Paris")` raised
`ZoneInfoNotFoundError`). The image now installs `tzdata`, and the host zone
is forwarded as `TZ`, taken from the host `TZ` or else the `/etc/localtime`
symlink target, cut down to the part after `zoneinfo/` (absolute, relative
as systemd writes it, or the macOS location). Mounting `/etc/localtime`
instead was not chosen: it is a symlink on most hosts and its target is not
in the container, and it would not give programs that read `TZ` a name.

Only values that look like a zone name are forwarded. A POSIX rule string
would work without tzdata, but it is rare as a host setting, and the strict
pattern also keeps arbitrary paths out. `tzdata` has no executable, so its
`REQUIRED_PACKAGES` entry is `tzdata:` (empty binary), which `check` tests
with `apk info -e`. Existing images get it only through `setup --clear`
(the thin-layer update for new required packages was considered and left
out); with no zone data musl treats an unknown `TZ` as UTC, so an old image
just keeps the old behaviour.

## Git LFS

The image installs `git-lfs`, and the build runs `git lfs install --system
--skip-repo`. Installing the package alone is not enough: git only runs the
LFS filters when the `filter.lfs.*` config is set, so without it a clone in
the container leaves pointer files. The config goes in the system file
(`/etc/gitconfig`, root-owned in the image) rather than the user's global one,
because the global one is rewritten per container by the startup script and
the forwarded host config is an allowlist that does not, and need not,
include `filter.lfs.*`. `--skip-repo` keeps the build from touching a
repository in its working directory. As with `tzdata`, existing images get it
only through `setup --clear`.

## Terminal type and color depth

Both engines set `TERM=xterm` when given `-t` and leave `COLORTERM` unset.
Node tools read their color depth from those two (Claude Code uses
supports-color through chalk: `xterm` alone is 16 colors, `xterm-256color` is
256, `COLORTERM=truecolor` is 24-bit), so Claude Code in a container drew its
orange as red and its syntax highlighting mostly in the default foreground and
gray. The host values are now forwarded. They are read with `printenv`, not
`$TERM`, because bash sets an unexported `TERM=dumb` when the environment has
none, which would have sent `dumb` to headless runs. `COLORTERM` is forwarded
only when the host sets it, rather than defaulted to `truecolor`, so a
terminal without true color is not told it has it.

Forwarding `TERM` as is breaks curses programs when the image has no terminfo
entry for it: the opencode base image only had `ncurses-terminfo-base`, which
lacks `xterm-kitty`, `foot`, `wezterm` and others. The image now installs the
full `ncurses-terminfo` (about 2 MiB), and `TERM_SETUP`, which runs first in
the tool command, replaces a `TERM` with no entry in `/usr/share/terminfo` or
`/etc/terminfo` by `xterm-256color`. That covers images built before the
package was added (they only get it through `setup --clear`, as with
`tzdata`) and terminals newer than the image's database. Mounting the host's
terminfo database was not chosen: its location varies between hosts and
macOS, and a user's own `~/.terminfo` entries would still be missing.

## Environment values go through the engine's environment

Every value the container needs from the host (the Claude token, opencode
provider keys, the base64 blobs for the inner command, forwarded gitconfig
and propagated settings, `--env NAME=value`) used to be passed as
`-e NAME=VALUE`, which put it on the engine's command line. Any account on
the host can read that (`ps`, `/proc/<pid>/cmdline`) for as long as the
container runs; the Claude token was found that way in a plain `ps -edf`.
`_run_engine` now passes `-e NAME` and exports the value only in a subshell
that `exec`s the engine. Both engines take a bare `-e NAME` from their own
environment, and `/proc/<pid>/environ` is readable only by the owner and
root. The command is built before the exports, so a user `--env` name cannot
change a variable of the script itself (`--env IMAGE=...` stays a container
variable).

Some names keep their value on the command line: the ones the engine client
reads for itself (`HOME` for its config, `XDG_RUNTIME_DIR` for rootless
podman, `PATH`, `TMPDIR`, `LD_*`, `DOCKER_*`, `CONTAINER*`, `PODMAN_*`), names
that are not shell identifiers, and the few bash will not export (`UID`,
`BASH*` and so on). Exporting `HOME=/root` into the docker client, for
instance, would make it look for `/root/.docker/config.json`.

`--env-file` with a 0600 temporary file was the alternative. It needs
creating and removing, with a file left behind if the script is killed, and
its format cannot carry a value containing a newline. The environment needs
neither.

What this does not cover, stated in the README: values typed on
agentcubicle's own command line (`--env NAME=value`) stay visible there,
since the script keeps running for its EXIT trap, so the documented form for
a secret is an exported variable and `--env NAME`. And anyone who can reach
the engine API reads container environments with `inspect` regardless.

## Running as root is not supported

agentcubicle exits with an error if `id -u` is 0, before engine detection, for
every subcommand. The trigger was a user whose account was not in the `docker`
group running `sudo ./agentcubicle opencode`, which got as far as starting a
container and then failed with three errors that all pointed away from the cause:
`groupmod: GID '0' already exists`, `could not lock config file
/home/user/.gitconfig`, and `EACCES: permission denied, mkdir '/home/user/.local'`.

Everything here is keyed to the identity of the invoking user, and under `sudo`
that identity is root, which breaks the run in three places:

1. `$HOME` is `/root`, so the config-home lookup reads root's config rather than
   the user's. In the reported case that produced a "no providers configured in
   `/root/.config/opencode/`" warning: the user's own credentials and settings
   never reached the container.
2. `HOST_UID`/`HOST_GID` are both 0, so the root-phase `groupmod -g 0 user` and
   `usermod -u 0 user` collide with the container root account and fail. `user`
   keeps UID 1000.
3. The `chown`s run anyway with `0:0`, making `/home/user` and its contents
   root-owned, and then the `su` drops to UID 1000 into a home it cannot write.
   That is the gitconfig lock failure and the `EACCES`.

Supporting `sudo` was rejected rather than fixed. It would mean reconstructing
the invoking user from `SUDO_UID`/`SUDO_GID`/`SUDO_USER` and their home, then
doing the same for everything else keyed to the login session: `XAUTHORITY`,
`DISPLAY` and `XDG_RUNTIME_DIR` for the X11/Wayland/clipboard forwarding, plus
git identity forwarding. That is a second identity-resolution path to maintain
for a case that has two existing answers: join the `docker` group, or use
rootless Podman (already preferred when present). `sudo` also gains nothing over
`docker` group membership, since that membership is root-equivalent anyway.

The check is on UID 0, not on `SUDO_USER`, because being logged in as root fails
at step 2 in exactly the same way. There is deliberately no override environment
variable, since there is no working mode behind it to unlock.

Refusing every subcommand rather than only the run path keeps the rule one line
and one message, at the cost of one sharp edge: containers created by an earlier
root run cannot be cleared with `sudo agentcubicle cleanup` either. The error
message therefore points at removing them through the engine directly.

## Git identity forwarding

An explicit **allowlist** (not a blocklist) of the host's
`git config --global` settings is forwarded into the container, so
commits made by an agent carry correct authorship: `user.name`,
`user.email`, `init.defaultBranch`, `pull.rebase`, `push.default`,
`push.autoSetupRemote`, `core.editor`, `color.ui`, `rerere.enabled`,
`merge.conflictstyle`, and all `alias.*` entries. `credential.helper`
and any GPG/commit-signing settings are never forwarded, not because
they're blocked by a rule that could miss something, but because an
allowlist means there's nothing to accidentally leak in the first
place. Path-valued settings (`core.excludesfile`, `core.hooksPath`)
are skipped too, since honoring them would require mounting a host file
outside the project directory.

The forwarded values are decoded straight to a file and pointed at via
`git config --global include.path`, rather than reconstructed as
individual `git config` calls built from arbitrary text. Reconstructing
config from arbitrary values means re-parsing that text as shell
through the container entrypoint's `su -c` invocation, exactly the bug
class that has bitten this script for real (a corrupted JSON blob from
a double shell-reparse, and a stray apostrophe in a single-quoted
region prematurely terminating a string). Decoding a fixed blob
straight to a file sidesteps that class of bug entirely rather than
requiring careful escaping to avoid it.

## Local agent files: `AGENTS.local.md`, `CLAUDE.local.md`, `MEMORY.local.md`

These live under `.agentcubicle/` in the project, are seeded once and
never overwritten, and are **additive**: they apply even when the
project already has its own tracked `AGENTS.md`/`CLAUDE.md`, which
continue to load normally through each tool's own discovery.

The `.local.md` suffix is deliberate. The bare basenames
(`AGENTS.md`/`CLAUDE.md`/`MEMORY.md`) are exactly the ones a project may
track for its own purposes, so a reader (human or agent) couldn't tell
at a glance which files are agentcubicle-managed (local, never committed)
versus project-owned. `.local.md` marks the managed set unambiguously and
makes it uniform with the `CLAUDE.local.md` root symlink, which already
carried that convention. This is purely a naming distinction; the files
still live under `.agentcubicle/`, so the collision-avoidance reasoning
below is unchanged by it.

Because the suffix arrived after projects had already been seeded under
the bare names, the change is backward-compatible: on the next run,
agentcubicle auto-renames any legacy `.agentcubicle/*.md` files to
`*.local.md`, rewrites the `@`-import directives inside the migrated
`CLAUDE` file (they resolve relative to `.agentcubicle/`, so bare-name
imports would otherwise dangle and silently drop the imported content),
repoints the root symlink from the old target, and prints a one-line
notice. It's lossless, idempotent, and (matching how the files are
already seeded, symlinked, and excluded) done without prompting. Only
the load-bearing import directives are rewritten; stale self-referential
*prose* inside a file a user has already customized is left alone.

A naming distinction only helps if the agent reading the file honors it,
and agents drop the `.local` part. Two reasons, and neither needs a
legacy-seeded project: a model summarizing which instruction files it
loaded treats `AGENTS.local.md` and `AGENTS.md` as the same name worth
mentioning, and opencode's own system prompt primes the bare name hard
(it describes the `AGENTS.md` convention at length and tells the agent it
MUST keep `AGENTS.md` files updated, while its native discovery walks up
the tree for `AGENTS.md` specifically; the local files reach it through
the separate `instructions` config array). Left alone, that ends with an
agent writing rules meant for a local, never-committed file into a
tracked `AGENTS.md` at the project root, shared with everyone who clones,
which is the outcome the naming exists to prevent.

So each seeded template states its own identity in its header: this file
is `AGENTS.local.md`, a bare `AGENTS.md` is a different, tracked file,
refer to this one by its full name. The two destination rules that
legitimately mention the bare names say inline that they mean the
project's own shared file. This is a nudge like any other model
instruction, not a guarantee, but it puts the disambiguation in the same
context window as the mistake.

They're deliberately never placed at the literal `AGENTS.md`/`CLAUDE.md`
paths, even as a `.git/info/exclude`d symlink: if the upstream remote
ever adds a real tracked file at that exact path, git refuses to
silently overwrite an existing untracked/excluded file during a merge
or pull, so a working symlink today would break the next `git pull`
later. `CLAUDE.local.md` (a real symlink to `.agentcubicle/CLAUDE.local.md`)
is safe by contrast because it's Claude Code's own documented
convention for exactly this purpose, not a path something else might
someday claim.

`CLAUDE.local.md` `@`-imports `AGENTS.local.md` and `MEMORY.local.md` directly, rather
than a prose instruction telling the model to go read them separately.
This closes an architectural asymmetry: opencode's pickup of these
files is deterministic (a config array it always reads), while a prose
instruction could in principle be skipped under context pressure.
`@`-import makes Claude Code's pickup deterministic too.

Every run auto-sends a short kickoff prompt as the tool's first turn
(opencode's `--prompt`, Claude Code's positional `[prompt]` argument),
asking the agent to announce what it read. A passive instruction inside
`AGENTS.local.md`/`CLAUDE.local.md` alone is not sufficient for this: an interactive
TUI never gives the model an unprompted turn to act on it, so without
an explicit first message, the instruction just sits there unused until
the user happens to say something first.

### The three-tier documentation model

`.agentcubicle/MEMORY.local.md` is temporary work memory only (current
focus, recent decisions not yet written down elsewhere, and open
threads), not a place for anything meant to last. `README.md` is
user-facing usage documentation. This file is durable design rationale.
Content is expected to flow from the first into the other two over
time (a decision gets made and noted in MEMORY.local.md, then later promoted
into README.md or here once it's stable, and trimmed out of MEMORY.local.md
accordingly) rather than accumulating indefinitely in the ephemeral
one. See `.agentcubicle/AGENTS.local.md`'s "Memory" section for the actual
rule an agent follows.

`CONTRIBUTING.md` sits outside this model. It's a git-tracked,
contributor-facing policy doc (how to propose changes, the
human-owns-the-change stance on AI, commit conventions), not a tier that
knowledge flows into from MEMORY.local.md.

## Claude commit trailer

`agentcubicle` does not force-suppress Claude Code's
`Co-Authored-By: Claude` commit trailer. Whether to see that trailer in
commit history is a host-level, user-level preference, not something
a container-launching tool should decide on the user's behalf. The
README documents how to disable it on the host if wanted, but the tool
itself stays deliberately silent on the matter ("discreet about git").

This is a separate question from `CONTRIBUTING.md`'s rule that
contributors not attach an AI co-author trailer to commits they author.
That rule is about contribution authorship (a human owns the change, so
the AI is not a co-author); this section is only about what the launcher
tool imposes, which is nothing. The tool stays neutral on the trailer,
while the contribution policy asks the human to own authorship. The two
do not conflict.

## Claude Code first-run authentication

The container never receives the host's live Claude Code credentials:
only `~/.claude/settings.json` is ever mounted (read-only) and copied
out; the raw `.credentials.json` (a single-use, rotating refresh token)
is never mounted or copied at all, since a read-only copy would go
stale the moment it's refreshed anywhere. Instead, a long-lived static
token from `claude setup-token` is forwarded as an environment variable
(`CLAUDE_CODE_OAUTH_TOKEN`), read from `~/.claude/oauth-token` on the
host (or an already-exported variable, or `ANTHROPIC_API_KEY`). A
static token has no rotation problem, which is what makes it reusable
across many container runs.

`agentcubicle claude` detects, host-side, before the container even
starts, whether any of those credential sources will actually resolve.
If none will, it skips the normal session entirely (starting one would
just hit a login wall) and instead runs `claude setup-token` for the
user automatically, explains what's happening immediately before the
authorization URL is printed (not only once, earlier, on the host side,
where an explanation would scroll away from the actual link by the time
docker finishes starting the container), then tells the user exactly
asks them to paste the printed token.

The pasted token reaches the host through a pending file in the project
mount (`.agentcubicle/.oauth-token-pending`, written with umask 077),
which the host side moves to the token file with mode 600 once the
container exits. This keeps `~/.claude` out of the container entirely,
writable or not; the alternative of mounting it read-write would expose
`.credentials.json` again. The move runs from an EXIT trap so it still
happens when the engine exits non-zero, and any pending file is removed
both before the run and after it. If nothing is pasted, the bootstrap
falls back to printing the manual save steps and drops into an
interactive shell to do them, rather than exiting the container out
from under the user.

`--account NAME` swaps the token file for `~/.claude/oauth-token-NAME`,
which is the whole of multi-account support: the forwarded token is the
only thing that ties a container to an account. With `--account`, a
host-exported `CLAUDE_CODE_OAUTH_TOKEN` is ignored, because it most
likely belongs to the default account and would otherwise silently win
over the account the user explicitly named (and keep the bootstrap from
running for a new one). An explicit `--env` still takes precedence.

The config mount backing `settings.json` is scoped to that single file,
not the whole `~/.claude` directory. Mounting the whole directory only
to copy one file out of it meant `oauth-token` (already forwarded
separately) and the raw `.credentials.json` rode along into the
container's mount namespace too, redundant exposure serving no
purpose. The single-file mount is guarded on the file's existence,
since Docker creates an empty directory at the host path if you
bind-mount a single file that doesn't exist yet, which would corrupt a
future `claude setup-token` save into that same location.

## opencode provider and model configuration

opencode's own host config (`~/.config/opencode/opencode.json` or
`.jsonc`) already propagates into the container (mounted read-only and
copied in on every run), so provider/model configuration is edited on
the host exactly like a native install, no agentcubicle-specific step
needed. Without any provider configured, opencode falls back to its own
built-in free models.

Two things are true here that are easy to assume incorrectly:

- **`opencode auth login` does not work with agentcubicle.** It stores
  credentials at `~/.local/share/opencode/auth.json`, a completely
  different directory from `~/.config/opencode`, which agentcubicle
  never mounts or copies into the container. Anything saved there never
  reaches a session; this was checked directly (`opencode debug
  paths`), not assumed.
- **The mechanism that does work** is referencing the API key in the
  config as `{env:YOUR_VAR}` rather than a literal value, then
  forwarding the real value via `agentcubicle`'s existing `--env` flag.
  This was verified empirically (`opencode debug config` against a
  temp `HOME`) rather than inferred from opencode's docs alone, and it
  requires no agentcubicle-specific plumbing: `{env:VAR}` resolution is
  opencode's own config feature, and `--env` already existed for other
  purposes.

`agentcubicle` checks the host config for a non-empty `provider` entry
before starting an opencode container (tolerating `.jsonc` files with
comments, which `jq` cannot parse, via a text-based fallback check) and
prints a one-line reminder if none is found. This is purely
informational and never blocks a session from starting; the free
fallback models are a legitimate thing to want.

README leads with a self-hosted/local-model example (an OpenAI-
compatible gateway like LiteLLM, vLLM, or Ollama) before the
hosted-vendor case, since a hosted vendor's config is comparatively
trivial (opencode ships built-in support for the common ones, so it's
just an API key) while the self-hosted case needs the fuller shape
(`npm`, `name`, a custom `models` catalog) and benefits more from a
worked example.

**Literal API keys are auto-redacted.** If the host opencode config sets
a provider's `options.apiKey` to a literal value (not a `{env:...}` or
`{file:...}` reference), agentcubicle forwards the real value into the
container as a generated env var (`AC_OPENCODE_<PROVIDER>_APIKEY`) and
feeds the container a redacted copy of the config that references
`{env:<that var>}` instead. The literal therefore never lands in the
container's writable config copy (so it can't be captured by a
`docker commit`), and a user who keeps a literal key in their own config
doesn't have to hand-convert it to the `{env:VAR}` shape, nor type it
into a `--env` flag, where it would land in shell history. When
redaction applies, the raw config file is not mounted into the container
at all: the redacted copy is injected via a base64 env var and written
by the entrypoint, so even the container's read-only mount namespace
never sees the literal.

This is only attempted when `jq` can parse the config. A `.jsonc` file
with comments (which `jq` cannot parse) is deliberately left untouched
and falls back to the plain mount-and-copy path: attempting a
regex-based rewrite risks silently corrupting the config or failing to
redact, which would be worse than not redacting at all. Detection is
per-provider and keys off literal-vs-reference, so configs already using
`{env:...}`/`{file:...}` are unaffected.

## Scope: opencode session state is not persisted

Claude Code's per-project state is persisted via `CLAUDE_CONFIG_DIR`
(see "Claude Code project state persistence" above), but there is
deliberately no equivalent for opencode. opencode keeps its data and
state, such as sessions/history, provider credentials (`auth.json`), and
other state, under `~/.local/share/opencode` and `~/.local/state/opencode`,
both of which live under the container's ephemeral `/home/user` home and
are therefore discarded when the container exits.

This is a conscious scope decision, not an oversight: persistence was
built for claude because that is what was needed, and it is unclear
opencode has per-project state worth the same treatment. If it turns out
to matter, the same pattern applies: point opencode's data/state dirs
(via `XDG_DATA_HOME` / `XDG_STATE_HOME`, or bind mounts) at a location
inside the project mount, never at host paths outside it.

## Container lifetime: removed on exit

Containers are started with `--rm`, so a run cleans up after itself.
The alternative, which is what the script did originally, is to leave
every exited container in place and rely on the user remembering to run
`agentcubicle cleanup`; in practice they accumulate and take disk space.

Removal is the default because the container holds nothing that is not
already somewhere more durable. Files the user cares about are in the
bind-mounted project directory, which is untouched by removing the
container. Claude Code's per-project state lives in that same mount
(see "Claude Code project state persistence" above) precisely so that it
survives container recreation, which already happened on every run,
since each run creates a new container rather than restarting the last
one. What is left is the container's ephemeral `/home/user` (throwaway
by design, see "Container `$HOME` vs. the project directory") and any packages
installed during the session, which `commit` captures into the image.

`--keep-container` opts out. Two things shaped how the opt-out works:

- It is an explicit flag rather than something inferred from `--name`.
  Naming a container could plausibly be read as intent to reuse it, but
  `--name` has an unrelated everyday use: giving the container a fixed
  name so `shell` and `commit` can address it during the session. Tying
  lifetime to it would mean two rules to remember instead of one, and
  would make the common case (a stable name for one session) silently
  keep containers around again.
- No exit-time warning is printed when a container that diverged from
  its image is about to be removed. Detecting divergence cheaply and
  accurately is not straightforward, and a warning on every run that
  installed a package would be noise for the common case where the user
  did not want to keep it anyway.

The cost is that committing a container *after* it exits requires having
decided to keep it before starting. Committing a still-running container
from a second terminal, the interactive `commit` path, is unaffected,
and that is the usual way it is done.

## Read-only project mount (`--readonly`)

`--readonly` mounts the project `:ro` and bind-mounts `.agentcubicle/`
`:rw` on top of it. The nested mount has to be listed after its parent,
or the parent would hide it. `.agentcubicle/` stays writable because the
session cannot work without it: Claude Code keeps all of its state there
(`CLAUDE_CONFIG_DIR` is `claude-home/`, including the plan files plan
mode writes), the root phase seeds `settings.json` and `.claude.json`
into it on every start, the token bootstrap hands its token over through
it, and the agent's memory file is the one thing a thinking or review
session is still expected to update.

The mode limits writes to project files; it does not isolate the agent's
own configuration. The local rule files, memory and
`claude-home/settings.json` (hooks included) stay editable and apply to
later read-write sessions as well, which the README states. Other mounts
(`--share`, `--share-dir`, `--mount`) keep the mode they were given, so
the kickoff prompt only claims the project directory is read-only.

## First run in a directory asks first

The project is whatever directory agentcubicle is started from, and a
first run there writes into it: `.agentcubicle/`, the root
`CLAUDE.local.md` symlink, `.git/info/exclude` entries. Starting from the
wrong directory (a parent, a sibling repo) is easy, and the cleanup is
manual. So when `.agentcubicle/` is missing, the run path asks before any
of that happens, right after option parsing.

The marker is the `.agentcubicle/` directory alone: every run creates it,
and nothing else does. The default answer is no, since the question only
appears in the case that may be a mistake. `--new-project` skips it for
people who start new projects often or script their runs. Without a
terminal on stdin the run refuses instead of assuming yes, so a script that
starts in the wrong directory fails the same way a person would be stopped.
CI checks that refusal and passes `--new-project` on its first run.

## Tool auto-updates are disabled in the container

Both tools update themselves in the background. In a container that is
removed on exit (see "Container lifetime: removed on exit" above), that
update has nowhere to land: Claude Code installs the new build into
`~/.local/share/claude/versions/` and re-points `~/.local/bin/claude` at
it, both inside the container's throwaway `/home/user`, and both gone the
moment the tool exits. The restart it then asks for cannot help either,
since the container exits when the tool does. Measured in a real session: an image
built with `2.1.250` had fetched `2.1.272` (221MB) within minutes, and
would have fetched it again on the next run, and the one after that.

So the run path sets `DISABLE_AUTOUPDATER=1` for Claude Code, and the
generated opencode config sets `autoupdate: false`. opencode would have
failed at it anyway: its binary is root-owned in `/usr/local/bin` and the
tool runs as the unprivileged user.

Three details of how, rather than whether:

- It is an environment variable on the run path, not a key written into
  the seeded `claude-home/settings.json`. That file is persistent state
  the user (and the agent) may edit, seeded once and never rewritten, so
  writing into it would both mutate something owned by the user and miss
  every project seeded before the change. The variable applies to every
  container without touching any file.
- The value is `${DISABLE_AUTOUPDATER:-1}`, expanded by the inner shell
  after the `su` on the Docker path, so `--env DISABLE_AUTOUPDATER=0`
  still wins and the escape hatch needs no extra code.
- `DISABLE_AUTOUPDATER` rather than `DISABLE_UPDATES`: it stops the
  background check while leaving a deliberate `claude update` inside a
  container working. That update is still discarded on exit, but it is
  the user asking for it, which is a different thing from the tool doing
  it unbidden.

The consequence is that the tool version is pinned by the image, and the
image goes stale silently. That is why `check` reports versions for
`claude`, `opencode` and `gh` rather than a bare tick: the refresh path is
a host-side rebuild (`agentcubicle setup --clear --claude`), so the check
has to be what makes staleness visible.

Two alternatives were considered and rejected:

- Persist `~/.local/share/claude/versions` on the host and install a
  custom launcher at `~/.local/bin/claude` picking the newest version
  found there (Claude Code leaves a launcher it did not create alone,
  and keeps installing into `versions/`). Updates would then survive and
  apply on the next run. It costs a new host-side state directory outside
  the project, roughly 220MB per version kept with no pruning story, and
  another uid-ownership question under rootless Podman.
- Install Claude Code from Anthropic's Alpine `apk` repository, which
  does not auto-update at all, instead of `install.sh`. That is a signing
  key plus a repository line plus a different install path in the build,
  for the same end state the environment variable already reaches.

## Named shares

Some workflows need two containers (usually two projects) to exchange
files under the user's control. `--mount` could already do it, but with
two traps: a target under `/home/user` is caught by the Docker root
phase's recursive `chown` of the home (which also errors on a read-only
mount), and a named engine volume starts root-owned, so the unprivileged
user cannot write to it.

A share is a plain host directory under one fixed root,
`${XDG_DATA_HOME:-$HOME/.local/share}/agentcubicle/shares/NAME`, managed
with `agentcubicle share create|list|rm`, and enabled per container with
`--share NAME[:ro|:rw]`, which mounts it at `/shares/NAME`.

- **Fixed location, no registry.** Defining a share is creating a
  directory; the name alone locates it. A registry file mapping names to
  arbitrary paths would add the script's first config file for little
  gain, since `--mount` already covers arbitrary paths.
- **Host directory, not an engine volume.** The user can inspect it from
  the host, it survives image and engine resets, and ownership comes out
  right on both engines with no extra step: Docker remaps the container
  user to the host UID, Podman maps it with `keep-id`.
- **Mounted at `/shares`, not inside the project or the home.** A target
  inside the project bind mount makes the engine create an empty
  mountpoint directory in the host project tree (root-owned under
  rootful Docker), and a target under `/home/user` gets the recursive
  `chown`. `/shares` avoids both.
- **Access control is the mount mode only.** Both containers run as the
  same host user, so ownership cannot separate them; `:ro` per container
  is what decides who writes.
- **`--share` never creates a share, and `share rm` never deletes
  contents.** A typo in `--share` fails instead of silently mounting a
  fresh empty directory, and removing data stays a deliberate step the
  user takes on the host.
- **`--share-dir` for one-off access.** Sharing part of another agent's
  workspace for a session does not need a named share: `--share-dir
  PATH[:ro|:rw]` mounts any host directory at `/shares/<basename>`, with
  the same `--add-dir` handling. It is read-only by default, unlike
  `--share`, because the usual source is another agent's live working
  tree, where an unintended write lands in someone else's work. Any host
  directory is accepted (restricting it to project directories was
  considered and dropped as not worth the friction); only `/` is refused,
  having no basename, and paths with `:` or `,`, which `-v` cannot
  express. Two shares mapping to the same container path are refused
  rather than silently shadowing each other. A live mount cannot be added
  to a running container, so the flag only applies at start.
- **Access outside the working directory.** Mounting outside the
  project means the tools see shares as external paths. Claude Code
  asks before touching files outside its working directories, so each
  enabled share is passed as `--add-dir /shares/NAME`. `--add-dir` takes
  a variable number of values and would swallow the kickoff prompt if it
  came right before it (checked against the real binary: `claude
  --add-dir /tmp hello -p` reads `hello` as a directory), so it is placed
  first, ended by `--permission-mode`. Each path is single-quoted for
  the inner shell, since `--share-dir` paths can contain spaces or
  quotes. Claude Code does not load
  `CLAUDE.md` from added directories by default, so a share written by
  another container does not become instructions. opencode needs
  nothing: its built-in `external_directory: ask` rule is followed by
  the blanket `"*": "allow"` from `OPENCODE_CONFIG_CONTENT`, and its
  permissions are last-match-wins (checked with `opencode agent list`
  for the `plan` and `build` agents).
- **The agent is not told what shares are for.** No env var or seeded
  instruction mentions them (Claude Code only sees them listed as
  additional directories); the user points the agent at `/shares/NAME`
  when it matters. Keeps the seeded templates unchanged.
- **Mailbox seed is opt-in (`share create NAME --mailbox`).** A share
  stays a plain directory unless the user asks for the agent mailbox
  convention, which writes a README, a shared skill and `memory.md` into
  it (the convention came from real use between a Claude Code and an
  opencode agent). It reuses `create` rather than adding a subcommand:
  `create` is already a no-op on an existing share, so the same command
  seeds a share created earlier. Seeding never overwrites a file, like
  the project templates, so users edit the result freely and a rerun
  changes nothing. The previous point still holds: agents learn about
  the share from the user, who points them at the seeded skill. Who owns
  the rules afterwards is not decided by the template: the README has a
  "Rules owner" section for the user to fill in, and until then agents
  change the rules only when the user asks.

## Commits, not pushes

The workflow this tool is designed for is commit-only inside the
container: an agent can commit freely, but pushing (and anything else
that assumes push access, like opening a PR) is meant to happen
outside the container, by the user, after reviewing what was committed.
The point is that the user stays the one responsible for what leaves
their machine.

This is a workflow expectation, not a technical guarantee, and it's
worded that way deliberately: the `credential.helper` exclusion (see
"Git identity forwarding" above) means push over HTTPS will not
authenticate out of the box, but a user can still mount host SSH keys
themselves (`--mount /etc/ssh:/etc/ssh:ro`) and push over SSH; nothing
makes that technically impossible, it's just not what the tool is set
up to encourage.

Since the tool itself has no awareness of this workflow by default,
`.agentcubicle/AGENTS.local.md` carries an explicit instruction telling the
agent never to push or suggest pushing (e.g. Claude Code's own "push to
origin" follow-up suggestion after a commit). This reaches both tools,
not just Claude Code, since it lives in the shared `AGENTS.local.md` rather
than the Claude-specific file. Like any model instruction, this is a
strong nudge, not a hard guarantee.

## Update check

The script carries its version (`AGENTCUBICLE_VERSION`) and compares it to
the latest GitHub release. Two other ways were considered and dropped:

- Comparing the clone's `HEAD` to the upstream `main` (`git ls-remote`,
  then an ancestry check). It gives a real "newer", but only works when the
  script runs from a git clone, and users may one day install the script
  on its own.
- For a script copied on its own, comparing its git blob hash to the one
  of the file on `main`. That only tells "different", not "older": a local
  edit triggers it too, and so does a clone ahead of `main`.

A version number works the same for both install modes and gives an
ordering, at the cost of a release step. Releases come from a workflow on
tag push, which refuses a tag that does not match the script's version, so
the two cannot drift apart.

The lookup must not slow startup or get in the way:

- It runs detached in the background and only writes a cache file
  (`~/.config/agentcubicle/update-check`: epoch of the last attempt, latest
  version seen). Startup reads that file and prints the notice from it, so a
  new release is reported one run late, never with a network wait.
- At most one attempt a day. A failed attempt updates the timestamp and
  keeps the version seen before, so an offline host does not retry on
  every run and a known newer release keeps being reported.
- Only for `opencode`, `claude` and `setup`, and only when stderr is a
  terminal and `AGENTCUBICLE_TEST_CMD` is unset, so CI and scripted runs
  stay quiet and their engine calls stay the same.
  `AGENTCUBICLE_NO_UPDATE_CHECK=1` turns it off.
- Versions are compared numerically, field by field, in bash, rather than
  with `sort -V`, which not every `sort` has.

## Nested containers

Build tools such as `xcp-ng-dev container` start containers themselves. Three
ways to let the agent run them were weighed:

- The host engine socket, mounted into the container. Rejected: whoever talks
  to it can start a container that mounts `/` or `$HOME`, which ends the
  sandbox.
- A broker on the host, reading requests from a share and running a fixed
  command shape. It needs a daemon on the host, still runs the agent's build
  code on the host engine, and rules out interactive debugging. Kept as a
  fallback for what nested podman cannot do (`mock` is the open question).
- Rootless podman inside the agent's container, the option implemented. What
  it starts runs in that container's user namespace, so it reaches nothing the
  agent cannot already reach.

It loosens the outer container, so it is off unless asked for:
`--nested-containers` for a run, or the project's path in
`~/.config/agentcubicle/nested-containers` for every run. That file is
host-side config like `packages`: anything under `.agentcubicle/` is writable
by the agent, which could then grant itself the option. A run turned on by the
file says so, and `--no-nested-containers` overrides it.

What the outer container gets:

- Both engines: `--device /dev/fuse`. The host kernel may predate rootless
  overlay mounts (5.13), so storage uses `fuse-overlayfs`.
- Docker: `seccomp=unconfined`, since its default profile refuses `unshare`
  and `mount` without `CAP_SYS_ADMIN`; `apparmor=unconfined` only when the host
  has AppArmor enabled (`/sys/module/apparmor/parameters/enabled`). A narrower
  seccomp profile (docker's default plus the needed calls) is a possible
  follow-up once the CI test passes with this one.
- Podman: nothing more. `label=disable` is already there, and podman's
  default seccomp profile allows user namespaces, which also means the option
  is less of a gate under podman than under docker.

Inside, the image carries the configuration the upstream `podman/stable`
image uses for podman in a container: namespaces shared with the agent's
container (`netns`, `ipcns`, `utsns`, `cgroupns` = host), cgroups disabled,
`/proc` bind-mounted rather than mounted fresh (a fresh proc mount is refused
under the masked paths of the outer container), file-based logs and events.

Subordinate IDs differ by engine. Under rootless podman the outer container
only has the 65536 IDs of the host user's range, with `user` mapped to 1000,
so the image ships `user:1:999` and `user:1001:64535`. Under docker the
container has the whole ID space, but `user` is renumbered to the host UID at
startup, which could land inside that range, so the root phase rewrites both
files to a 65536-wide range starting at 100000, or above the host UID/GID when
those are higher.

Nested images are stored in an engine volume per project, at
`/var/lib/agentcubicle/containers` (`rootless_storage_path`). One volume per
project keeps one project's agent from changing images another project's
agent runs. The mount point is outside `/home/user` on purpose: the docker
root phase chowns `/home/user` recursively to the host user, which would
reassign files that belong to the subordinate range. Only the volume's top
directory is chowned there, and the image creates it owned by UID 1000 so a
new volume starts with that owner under podman.


## SSH gateway

Lets an agent SSH into test machines the user grants it for a run, without
the agent ever holding a key, nor a socket that can sign with one. A separate
container, the gateway, holds the keys, and only connects an agent to a host
that the host-side config defines and the agent's run was given. Restriction
is per host only: once granted, the agent gets a normal SSH session there
(shell, pty, commands, scp, sftp, rsync), with no filtering of commands.

### What it controls, and what it does not

The agent container is on the engine's default network: it already reaches
anything the host reaches, including the SSH port of hosts it was not
granted. What it lacks there is a credential, so the gateway controls
credentials, not reachability.

A grant on a host where the agent gets a shell is durable. With root there,
the agent can add a key of its own to `authorized_keys` and connect
directly, past the audit log and after the grant ends. The gateway limits
*which* hosts an agent can reach this way, not *for how long*. The header of
the agent's `ssh_config` asks it not to create keys; a nudge, not a
guarantee.

Hopping from a granted host to another one through the gateway's
credentials is not possible: the key never leaves the gateway, nothing is
written to the target, and agent forwarding is refused. Hopping through the
granted host itself is (a shell there can run `ssh`, `curl`, ...), so not
holding a key is enough only if granted hosts hold no credentials to other
hosts. Root on one XCP-ng pool member controls the whole pool through XAPI.

### Shape: a proxy that terminates the agent's session

The agent cannot do end-to-end SSH with a target without a way to sign for
the target's authorized key, so the gateway terminates the agent's session
and opens its own to the target, relaying between the two. It is a Python
program on asyncssh (`gateway/ssh-gateway.py`), in an Alpine image built from
`gateway/Containerfile`: asyncssh covers both sides (a server that skips
authentication, a client that authenticates with the key, relaying of
channels and requests) with no compile step. A Go proxy would do the same
with a compile stage; plain OpenSSH (`sshd -i` per connection with a
`ForceCommand` running `ssh`) needs no code but has more moving parts and two
layers of pty, and stays the fallback if asyncssh falls short.

- **One unix socket per granted host, per agent**, in a socket directory of
  that agent's own. The gateway knows which agent and which host each
  socket stands for; the agent cannot name a destination. No network
  between containers, so nothing engine-specific.
- **One target connection per agent connection**, opened while the agent
  authenticates, so a failure can still be reported as an authentication
  banner. Every session on the agent's connection (several with
  `ControlMaster`) becomes a session on the target connection. When either
  side closes, the gateway closes the other: a `ControlMaster` connection
  does not stay up with nothing behind it.
- **No authentication between agent and gateway**: being able to open the
  socket is the authorization. The user name is checked against the
  configured one, and a mismatch is refused ("xcp1 is reached as root, not
  admin.") rather than silently switched.
- **Allowlist.** Only `session` channels are accepted, and within them only
  `pty-req`, `env`, `shell`, `exec`, `subsystem`, `window-change`, `signal`
  and `break`. TCP and unix forwarding in both directions, `tun`/`tap`,
  agent and X11 forwarding, and anything added to the protocol later are
  refused. Forwarding is answered "administratively prohibited" (asyncssh's
  default reads "Connection refused"), which says it is a policy. Refusing
  it is a simplification (the gateway relays sessions only, and everything
  goes through the audit log as a session), not a security control: a shell
  on a granted host can open connections from there anyway.
- **The target is as untrusted as the agent**: the agent has root there and
  can replace `sshd`, and an impostor can answer for a `warn` or `off` host.
  On the client side, no channel opened by the target is accepted
  (`forwarded-tcpip`, X11, agent), global requests from it are ignored
  (including `hostkeys-00@openssh.com` host key updates), and only replies
  to relayed requests come back. asyncssh does this by default as long as
  the gateway sets up no remote forwarding, X11, agent forwarding or host
  key update handler, and passes `config=None`; a test target that tries
  all of these checks it.

### Host keys

Each `hosts` line names one of four modes; there is no default, so `warn` or
`off` is never picked by omission.

- **`accept-new`**: the first key seen is stored, a change refuses ("host key
  of xcp1 changed; ask the user to run agentcubicle host forget xcp1 if the
  machine was reinstalled"). Learned keys are stored under the config name,
  not the address, so a host that changes address keeps its check. asyncssh
  has no such mode. On a first connection the gateway connects without a
  check, then stores the key the connection presented, under the lock
  (below); a key stored meanwhile by a concurrent first connection that
  differs refuses. Later connections pass the stored key to asyncssh as the
  only trusted one, which also restricts the host key algorithm to that
  key's. (The design first fetched the key with a separate
  `get_server_host_key` connection, then connected with it pinned; using the
  key of the connection itself does the same in one connection and leaves no
  window for the key to change between the two. Either way the first contact
  is trust on first use, and the signature the gateway sends is bound to
  that connection, so an impostor cannot reuse it.)
  `agentcubicle host forget NAME` removes a host's learned key. It only
  edits that file, so it runs before engine detection like `share`; it
  rewrites the file atomically under the same `known_hosts.lock` as the
  gateway, which reads the file on each connection, so it applies at once.
  For a `pin` host it refuses and points at the pinned `known_hosts`.
- **`pin`**: the key is given in the config's `known_hosts`, by name; any
  other refuses, with a message that says `host forget` would not help.
- **`warn`**: for machines reinstalled so often that `accept-new` would block
  the agent on `host forget` every time (or lock it out when it reinstalls
  the machine itself). A changed key never refuses, but the new key is
  stored, the change goes to the audit log, and the agent is told with a
  banner, which `ssh` prints even when the login succeeds (not with `-q`):
  the agent usually knows whether it just reinstalled the machine.
- **`off`**: no check, nothing stored, nothing said; only the audit log notes
  per connection that the key was not checked. `warn` covers the frequent
  reinstall case while still reporting changes, so `off` should almost never
  be needed, and output from such a host cannot be trusted.

Authentication stays by public key in every mode, so an impostor can see
the session but neither steal the key nor reuse the login elsewhere.

### Config

Host-side, in `~/.config/agentcubicle/ssh/`, its own directory so the gateway
gets it with one read-only mount without seeing the rest of
`~/.config/agentcubicle/`, and never under `.agentcubicle/`, which the agent
can write (see "Nested containers" for the same reasoning). It holds
`hosts`, `keys/` and `known_hosts` (pinned keys). `hosts` uses a line format
like `packages`: `name user@address[:port] key=NAME hostkey=MODE`.

- Names: letters, digits, `.`, `_`, `-`, 32 characters at most (they end up
  in socket paths, limited to 108 bytes). Addresses: host name, IPv4, or
  IPv6 in brackets; host names are resolved inside the gateway container.
- An invalid line only affects its own host: `grant` fails with the line
  number when a requested name is affected, and a connection to a host
  whose line became invalid after the grant gets the reason as a banner.
- Everything is read per connection: removing a host, or changing its
  address or key, applies to the next connection of every agent without a
  restart, and open connections to a host whose line or key file changed
  or disappeared are closed (checked on each new connection and every 5 s).
- The gateway holds one key, possibly several, chosen per host with
  `key=NAME`. Keys are unencrypted, since the gateway runs detached with no
  agent; a key file readable by group or others is refused.

What the gateway writes lives in `~/.local/state/agentcubicle/ssh/` (honoring
`XDG_STATE_HOME`): its own ed25519 host key, generated on first start and
kept so a restart changes nothing for the agents; the learned
`known_hosts`; the audit log; and `gateway.err`, where its stdout and stderr
go (the container runs with `--rm`, so nothing is lost). The learned
`known_hosts` is read on each connection and written atomically (temporary
file, then rename) under a lock on a separate `known_hosts.lock`, since the
rename replaces the inode a lock on `known_hosts` itself would be on. Waiting
on that lock goes to a thread: one process serves every agent, so nothing
may block its event loop.

### Audit log

`gateway.log`, one JSON object per line: time, agent container, host, event
(connect, shell, exec with its command line, subsystem, refusals, host key
learned, changed or not checked, exit status or signal, disconnect, and the
grants). JSON escaping keeps a command line with a newline from forging a
record under another agent's name. A command line is cut at 4 KB, with its
full length in its own field, so an agent cannot fill the disk with large
requests. Environment variables are logged by name only, since values sent
with `SetEnv` can be secrets. Not recorded: what happens inside a shell or an
sftp session. Rotated past 10 MB, also while running, keeping one previous
file.

### Robustness

Found with a throwaway prototype, and each covered by a test:

- **Session start failures are reported**, never dropped: the agent's
  `shell`/`exec`/`subsystem` request is accepted before the target's session
  exists, so when opening it fails (an unknown subsystem, say), the gateway
  writes the reason to the session's stderr, prefixed `agentcubicle
  gateway:`, and ends it with status 255, as `ssh` does for its own errors.
  The same goes for errors after authentication (lost target, revoked grant,
  changed config line).
- **Timeouts and keepalives**: 10 s to connect to a target, well under the 30 s
  the gateway gives an agent to authenticate (asyncssh's default is 120 s),
  so a banner can still be sent; keepalives to the target every 15 s, 3
  missed closing it, for a machine that loses power and sends nothing.
- **Backpressure in both directions**: writes honour asyncssh's
  `pause_writing`/`resume_writing` and reading on the other side is paused
  accordingly, so a slow side (a multi-GB `scp`) does not make the shared
  gateway buffer without limit. What the agent sends before the target's
  session is open is held back the same way. (asyncssh resumes reading
  right after `session_started()`, so pausing there is undone; the first
  data that arrives pauses it instead.)
- Client options on the target side are explicit: only the host's key, no
  agent, no client config file (asyncssh reads `~/.ssh/config` by default),
  public key authentication only. A session's environment is passed on as a
  plain `dict`; with an empty `TERM` a pty is requested with
  `request_pty="force"`; data is binary (`encoding=None`) on both sides;
  exit status and exit signals are both relayed.
- At most 32 connections at once per agent, so one agent cannot exhaust the
  gateway's descriptors or a target's `MaxStartups`. Every byte is decrypted
  and re-encrypted in the one process, so one agent's large transfer slows
  the others; accepted.

### Grants and the control channel

Grants are made with `gatewayctl` (`grant [--keep-dir] CONTAINER HOST...`,
`revoke CONTAINER`, `status`, `sweep`, `ping`), run with `engine exec` in the
gateway container. It talks to the gateway process over a unix socket on the
container's own `/tmp`, so the control channel only exists inside the
gateway container: no agent can reach it, and the host needs no `socat` or
`nc`. Requests and replies are one JSON line each.

The runtime directory (`/run/gw` in the container) holds, per agent,
`agents/<id>/` (its sockets, `ssh_config` and `known_hosts`, the only part
mounted into that agent), `grants/<id>` (the container name, hosts and
`keep_dir` flag, as JSON) and `locks/<id>.lock`. `<id>` is the first 16 hex
characters of the SHA-256 of the container name, short enough for socket
paths. A grant tied to another container name in an existing record is
refused; a grant for the same name replaces the old one, never adds to it.
Directories are mode 700 and sockets 600, so other host users cannot connect.

A grant is tied to its run's lifetime by the lock, which the run takes
before `grant` and holds until after `revoke`. The gateway revokes every
grant whose lock is free: at start (runs can end while it is stopped), every
5 s, and at each `grant`, `revoke`, `status` and `sweep`. The sweep takes the
lock and holds it while revoking: testing it and revoking after releasing it
would let a new run with the same name grant in between and lose its fresh
grant. Lock files are never unlinked (unlinking a lock file is racy). `grant`
itself refuses when no one holds the lock, since the next sweep would revoke
such a grant at once. Revoking closes the agent's open connections and
sockets and removes its files; with `--keep-dir` the directory is emptied but
kept, since a kept container's mount source must stay.

Stopping the gateway (SIGTERM, which it handles: Python as the init's child
would otherwise be killed outright) stops accepting, closes the target
sessions cleanly and unlinks the sockets, but keeps the grant records; at
the next start it sweeps, then recreates the sockets of the remaining
grants at the same paths, unlinking stale socket files first.

### The images

The gateway's code is a separate Python program in the repository, not
embedded in the bash script: Python inside the script was not wanted, even
at the cost of the single-file install. How releases ship `gateway/` is left
for later; meanwhile `setup --gateway-dir DIR` covers a script installed on
its own. The script otherwise finds `gateway/` next to itself, resolving its
own path through symlinks.

The gateway image is built only on request, by `setup --gateway`, never by a
plain `setup`, by starting the gateway, or by a run: building it on the
first run that needs it, or in every `setup`, were both dropped. A prebuilt
image from a registry was dropped too, since users would run, next to their
keys, an image they did not build. Like the `agentcubicle.user-packages`
label of the main image, the gateway image carries a hash of its build
context (`agentcubicle.gateway-context`: file names and contents, `tests/`
left out, since the tests are mounted rather than built in), and `setup
--gateway` rebuilds only when it differs, or with `--clear`. asyncssh and
OpenSSL fixes therefore only arrive with a rebuild, which is why the
gateway's status shows the image's age. `setup --gateway --clear` refuses
while the gateway runs, before touching any image, as `setup --clear` does
for containers using the main image under podman.

In the agent image, `openssh-client` is a required package (`check` reports
it), and `/etc/ssh/ssh_config.d/agentcubicle.conf` holds `Include
/run/ac-ssh/ssh_config`, the file the gateway generates in the agent's socket
directory. Alpine's `ssh_config` includes `ssh_config.d/*.conf` (so the
`.conf` suffix is needed), and OpenSSH silently skips an `Include` of a
missing file, so it costs nothing in runs without hosts. Nothing is written
to the agent's home on either engine path, so there is nothing for `commit`
to bake into the image. An image built before this does not get it from a
plain `setup`, only from `setup --clear`.

### Running the gateway

One gateway, shared by every agent, started by the user with `agentcubicle
gateway start`; a gateway per agent container, started and removed with each
run, was dropped. Runs never start it. It is not started at boot either; a
systemd user unit or a podman quadlet could come later.

- **Fixed name, `ac-ssh-gateway`**, since there is one at a time. The `ac-`
  prefix puts it in `list` and `cleanup`. Every engine filter on it is
  anchored (`name=^ac-ssh-gateway$`): `--filter name=` matches substrings,
  and agent containers of a project called `ssh-gateway` are named
  `ac-ssh-gateway-<hex>`. On a rootful docker daemon shared by several users
  the name is global; the container carries its owner's UID as a label, and
  a gateway of another UID is refused rather than used. A name per user was
  dropped.
- **The pickers.** `shell` and `commit` list `^ac-` containers. `commit`
  never offers the gateway, and refuses it with `--name`: committing it would
  write the gateway over the agent image. The `shell` picker leaves it out,
  since it is for agents (the gateway would be the only choice when no agent
  runs), but `shell --name ac-ssh-gateway` works: it is not a protection (the
  user can read the keys on the host anyway), and a shell there helps
  debugging. When the gateway is the only `ac-` container running, the
  picker's message says so.
- **Started with `--rm`**, so a crash or a reboot never leaves a stopped
  container in the way of the next start; what the gateway prints goes to
  `gateway.err` in the state directory, so nothing is lost. `start` waits
  until `gatewayctl ping` answers (10 s at most, then it prints the end of
  `gateway.err`). It is started with `--init`, and handles SIGTERM itself.
- **Runs as the host user** (`--userns=keep-id` on podman, `--user UID:GID`
  on docker), so sockets and state files belong to the user. Under docker
  that UID has no passwd entry, and asyncssh refuses to start without one
  ("Unknown local username"), so `USER` and `HOME` are set.
- **Locked down**, since it holds the keys: `--read-only`, `--cap-drop=ALL`,
  `no-new-privileges`, a tmpfs on `/tmp` (where its control socket is), and
  `label=disable`, so that on SELinux hosts an agent can connect to a socket
  the gateway created. On the engine's default network, which it needs to
  reach the targets, with no published port.
- **Mounts**: `~/.config/agentcubicle/ssh/` read-only at `/config`, the state
  directory at `/state`, and `$XDG_RUNTIME_DIR/agentcubicle/ssh-gateway/` at
  `/run/gw`. The first start creates the directories (mode 700, and a
  commented `hosts`); the gateway generates its own host key.
- **The runtime directory goes away at logout.** logind removes
  `$XDG_RUNTIME_DIR` when the user's last session ends, unless lingering is
  on (it is off by default), and the sockets go with it, without any
  message. Rootless podman needs that directory too, but rootful docker
  containers are not tied to the session at all. So `start` warns when
  `loginctl` reports lingering off. When `XDG_RUNTIME_DIR` is unset (under
  `su`, `sudo -u`, cron), `/run/user/<uid>` is used when it exists and
  belongs to the user. A run (and `cleanup`) takes the directory from the
  running gateway's `/run/gw` mount rather than from its own environment,
  so that a shell whose `XDG_RUNTIME_DIR` differs from the one that started
  the gateway still locks and mounts the gateway's directory.
- **Stop keeps grants, restart keeps grants, not sessions**: see "Grants and
  the control channel". `restart` is also how a rebuilt image takes effect.
- **`status`** says whether it runs, lists the agents it serves with their
  hosts (sweeping leftover grants on the way), and shows the image's age and
  asyncssh version.
- **`cleanup`** has the gateway sweep, then removes, with each exited
  container it removes, the socket directory the gateway kept for it (a
  `--keep-container` run's), and, when the gateway is stopped, a grant left
  for it whose lock is free, under that lock.
- Linux only for now: `gateway start` (and runs with hosts) stop with a
  message elsewhere.

### A run with hosts

`--host NAME` (repeatable) grants a host from the gateway's config to one run.
Both levels are needed: the config, host-side, defines what can be granted
at all, with address, user, key and host key mode; the command line picks
from it. `--host` alone is enough: it is typed on the host by the user, so it
is already a deliberate grant, and a per-project list of allowed hosts was
dropped. The config is applied per connection, not at grant time: the grant
only says which names an agent may use.

Order of a run with hosts:

1. Check that the gateway runs and belongs to the user, before an existing
   container with the same `--name` is replaced.
2. Take the lock: `locks/<id>.lock` opened and `flock -w 10`ed, the
   descriptor kept open for the rest of the run. This comes after the
   existing `rm -f` of a container with the same explicit `--name`: removing
   it makes the old run's engine client exit, the old run revokes its grant,
   and its lock is released when that run is gone, so the new run waits for
   it rather than failing. Past 10 s it stops ("another run named ... is still
   using the gateway"). Generated names end with a random part, so runs
   without `--name` never collide.
3. `gatewayctl grant` (with `--keep-dir` for `--keep-container`, whose mount
   source must stay), through `engine exec`. An unknown or invalid name stops
   the run there, before anything starts, like `--share`.
4. Start the agent with `-v <runtime>/agents/<id>:/run/ac-ssh:ro`. When
   `/run/ac-ssh/ssh_config` exists, the container's startup script checks
   the result, not just the binary: `ssh -G <first host in it>` must show the
   gateway's `ProxyCommand`. Otherwise it stops before the tool starts, naming
   the likely causes: an image built before the feature, a custom `--img`
   without the `ssh_config.d` include, or `--mount /etc/ssh:...`, which hides
   the image's `ssh_config.d`. Without it, `ssh xcp1` would fail with "Could
   not resolve hostname" and nothing pointing at the cause. The check looks at
   the mount, not at an environment variable, since nothing tells the agent
   about its hosts. It runs as the agent's user: ssh refuses an included
   config file that belongs to neither root nor the user running it, and the
   gateway's files belong to the host user. Under docker that means after the
   root phase has renumbered `user` to the host UID, through `su`; root
   itself could not use the file (found on docker, where the check first ran
   as root).
5. When the run ends, `revoke`, from the EXIT trap. A failing `revoke` (the
   gateway was stopped meanwhile) only warns; the sweep removes the grant
   later.

The lock is what ties the grant to the run: the engine client inherits the
descriptor, so the lock stays held while the client runs, even when the
script itself is killed with SIGKILL, and it is released when the client
exits. Looking up whether the container exists would not work: `grant` runs
before the container exists (its directory is a mount source), so a
container that does not exist *yet* looks like one that is gone, and another
run's cleanup could remove a grant between `grant` and `run`. A grant also
ends when the run's engine client exits while the container lives on (killed
client, detached container): the lock is released, the sweep revokes the
grant, and the container keeps no connection.

The script's EXIT handlers (the Claude token save, and now `revoke`) go
through one trap, which saves the exit status first and exits with it: under
`set -e`, a failing last command in an EXIT trap replaces the script's
status. The EXIT trap also runs on HUP, INT and TERM sent to the process
group; runs with hosts trap those too, only to exit with 129, 130 or 143
rather than 0.

Hosts are granted when the run starts, not while it runs: granting hosts to
a running agent was left for later, since restarting with `--host` (and
`--continue` for Claude Code, whose state persists in `claude-home`) is
enough for now. The agent is not told which hosts it has (no environment
variable, nothing seeded into the rules): the user mentions them, as with
shares, and plain `ssh` needs no explaining.

Git hosts are not the intended use, and pushing is not blocked: granting a
host whose key can push would let the agent push, and "Commits, not pushes"
stays a rule the agent follows rather than a guarantee.

### What the agent sees

Plain OpenSSH works, so the agent needs no instructions, and when something
cannot work the error says why, where the agent looks.

- The agent image's `ssh_config.d` include pulls in the `ssh_config` the
  gateway writes in the agent's socket directory. One entry per granted
  host, matching its name, and its address when no other granted host uses
  that address (otherwise `ssh admin@<address>` would go to whichever entry
  comes first) and the address is not itself the name of a host in the
  config (otherwise, with `web` at address `db`, `ssh db` would reach `web`
  through the first matching entry). `HostKeyAlias` makes `ssh` look the gateway's key up under
  the name either way, in the `known_hosts` next to it, which holds the
  gateway's host key under each granted name. A granted host removed from
  the config keeps an entry, so that connecting to it reaches the gateway,
  which says why; the file is regenerated when `hosts` changes, so an
  address alias never points at an old address.
- The `ProxyCommand` is `nc -U` on the host's socket, inside `sh -c` with two
  messages: the configured port is compared with `%p`, which carries a `-p`
  given on the command line, so `ssh -p 2222 xcp1` fails with a message
  instead of silently reaching the configured port; and when `nc` fails,
  "the SSH gateway is not reachable; ask the user to run agentcubicle
  gateway status". That keys on `nc`'s exit status rather than on the socket
  file: `nc -U` exits 1 both for a missing socket and for a stale one left by
  a gateway that died, and 0 when a session ends normally.
- The file's header comment is the only explanation: these hosts go through
  the gateway, which holds the keys, there is no key in the container and
  none should be created, and hosts not listed are not available. It sits
  where an agent debugging an SSH failure usually looks.
- Problems before the session (changed, unpinned or unreadable host key,
  unreachable or silent target, refused key, host removed or invalid, another
  user, too many connections) come back as an authentication banner, which `ssh` prints on
  stderr whether the login then fails or succeeds (except with `-q` or a
  `LogLevel` quieter than `INFO`), naming the problem and who can fix it.
  Problems after authentication go to the session's stderr, as above.
- A host that was not granted has no entry, so `ssh xcp2` connects directly
  and fails with `Permission denied (publickey)`. Clients that ignore
  `ssh_config` (paramiko, libssh2, Go's `x/crypto/ssh`) do not go through
  the gateway.

The docker run path does not pass `label=disable` (the podman one does);
whether an agent under docker on an SELinux host can connect to the gateway's
sockets is untested. If it cannot, that path should get `label=disable` for
runs with hosts.

### Rejected alternatives

Besides those mentioned above (a gateway per agent, building the image on
the first run or in every `setup`, Python inside the script, a prebuilt
image, a Go proxy, a per-project list of hosts, granting hosts to a running
agent, a gateway name per user, telling the agent its hosts):

- **Limiting commands**, with a general allowlist or a fetch-only filter for
  git hosts: not wanted; per host is the level of control asked for.
- **`ssh-agent` with destination-constrained keys** (`ssh-add -h`), its socket
  shared into the agent: the agent would hold a socket that signs, and
  connect to targets directly.
- **An `ssh-agent` inside the gateway**, so that a compromised gateway could
  sign with the keys rather than copy them: the proxy and the agent would run
  as the same user in the same container, so the proxy could still read the
  key files. It would take a third container holding the keys, which is not
  worth it here.
- **Per-host port forwarding exceptions, or allowing `-W`/`-J` and logging
  them**: forwarding is refused in all cases. `-J` would not reach anything
  new anyway, since the agent has no key for the next host.
- **macOS**: not now.

Test hooks, like `AGENTCUBICLE_TEST_CMD` and not meant for users:
`AGENTCUBICLE_TEST_GATEWAY_DIR` moves the config, state and runtime
directories under one directory, and `AGENTCUBICLE_TEST_GATEWAY_NAME` and
`AGENTCUBICLE_TEST_GATEWAY_IMAGE` rename the container and the image, so that
`gateway/tests/run.sh` never touches the user's gateway. (Pointing
`XDG_RUNTIME_DIR` or `XDG_CONFIG_HOME` elsewhere would also move rootless
podman's own runtime and configuration.)

### Tests

`gateway/tests/run.sh` sets up everything with containers (sshd targets,
a target that accepts TCP and never answers, one that opens channels towards
the gateway and sends host key updates, agent containers), runs every case,
and cleans up, with either engine. `gateway/tests/test_gateway.py` holds the
unit tests of the parts that need no network (the `hosts` parser, the agent
id, `ssh_config` generation, audit records), run inside the gateway image
by `run.sh`. `.github/workflows/engines.yml` calls `run.sh` on both engines
rather than repeating the cases in YAML, so the docker path is checked with
the same cases. It is the project's first test file outside the CI
workflow.
