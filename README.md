# sb

Personal tooling to run coding agents (Claude Code, opencode) in throwaway
[microsandbox](https://github.com/superradcompany/microsandbox) microVMs.
`sb` composes an `msb run` command from groups in a TOML file.

## Setup

Requires KVM, Podman, `pass` and Python 3.11+. The group picker uses Prompt Toolkit 3.

```bash
# Group picker on Arch Linux
sudo pacman -S python-prompt_toolkit

# msb, packaged with its matching libkrunfw
(cd microsandbox-bundle && makepkg -si)

# Image (rebuild with --no-cache to update the bundled tools)
podman build -t localhost/sb . && podman save localhost/sb:latest | msb load

# Composer and groups
ln -s "$PWD/sb.py" ~/.local/bin/sb
mkdir -p ~/.config/sb ~/.local/share/sb/{claude,opencode}
cp example.toml ~/.config/sb/config.toml
```

## Usage

```bash
sb                                       # choose groups and launch the sandbox
sb --list                                # list sandboxes and their projects
sb -i                                    # pick and launch a recent project
sb --claude -- claude --continue         # Claude Code, resuming the last session
sb --opencode --github ~/Workspace/proj  # opencode with a GitHub token
sb --debug --claude --java .             # print the msb command instead of running it
sb --no-picker --java                   # launch with Java without opening the picker
sb --ephemeral --opencode                # launch OpenCode without the picker or saving launch history
sb --claude -p 127.0.0.1:3001:3001       # extra port (also -v SRC[:DST] and -e KEY=VALUE)
sb -s                                    # work from sandbox home without mounting the current directory
sb --no-network-filter                   # ignore configured allowlists for this run
sb --help                                # list the groups
```

Run `sb --list` to see each Microsandbox name next to its project name. For
sandboxes started before `sb` added project labels, look at the `WORKDIR` column.
Use `msb list --label sb.project=my-project` to find sandboxes for one project.

Run `sb -i` to pick a saved project for the current configuration file. The
launcher lists the most recently used projects first. Type to filter by name
or path. Use the arrow keys or `j` and `k` to move. Press Backspace to clear the
search, Enter to launch with the saved paths and groups, or Esc to cancel.

You can add group flags or pass a command for this run. Projects saved before
the launcher was added appear after you launch them once without `-i`.

In a terminal, `sb` opens the startup picker ready to select groups.
Press Tab to switch to the project name. Type to replace the name.
If there are no optional groups, the picker starts with the project name selected.
Press Enter to launch from either field.

The picker selects the groups from the last launch with the same project
paths. Renaming a project keeps its groups. Flags such as `--java` also select
groups. For new paths, the picker can use the latest selection with the same
project name. If the current folder is the only project path, it also tries
the name before the first `--`. For example, `swan-lake-infra--implement-probes`
starts with the groups for `swan-lake-infra` until it has its own saved selection.

`[default]` always applies. When there is no saved selection, the picker selects
the groups that `[default]` includes, including nested groups. You can turn off
any of these groups.

Long group lists fill columns from top to bottom when the terminal is wide enough.

- Use the arrow keys or `h` (left), `j` (down), `k` (up), and `l` (right) to move.
- Type other characters to filter by letters in order. For example, `pythn` matches
  `python`. Use uppercase `H`, `J`, `K`, or `L` to search for those letters.
- Press Space to toggle the highlighted group and clear the search.
- Press Backspace to clear the entire search. Checked groups stay checked while you search.
- Press Ctrl+R in the group list to restore the current `[default]` selection.
  This clears the search and any extra selections, including group flags.
- Press Enter to launch, or Esc to cancel.

When you select a new group, the picker also selects its included groups.
Turning off a group leaves the other selections unchanged. For example, you
can select `web` and then turn off `npm`.

The picker and `sb -i` reuse the exact selection and order from the last launch,
even if you change `include` in the configuration. Changes to the settings
inside a selected group still apply. `sb` skips groups you delete from the file.

With `--no-picker` or redirected input or output, `sb` uses the saved or
default project name. It starts with the configured defaults and adds the
group flags in order. Included groups apply before the group that includes them.

`--ephemeral` works like `--no-picker` and leaves the state database unchanged.
You cannot combine `--ephemeral` with `-i`.

The picker lists the most-used groups first, even during a search. Each launch
from a picker counts each selected group once. Without a picker, only groups
named by flags count. `sb` saves the selection even if it is empty.
Canceling or using `--debug` leaves the saved state unchanged. Each configuration file
has its own state in `$XDG_STATE_HOME/sb/state.sqlite3` (default:
`~/.local/state/sb/state.sqlite3`).

`SB_PROJECT` is the name from the startup picker. When you give a set of
project paths a name and launch, `sb` prefills that name for the same paths
next time, even in a different order.

If there is no saved name, the current folder's name is the default when it
is the only project path. Other `PATH` arguments produce a short hash of their
absolute paths. The order of the paths does not change the hash. With `-s` and
no paths, the default name is `workspace`.

Paths are mounted at the same location as on the host. The sandbox starts in
their deepest shared directory, using each file's parent directory. This does
not mount any additional host paths. If the shared directory is `/`, the sandbox
starts in home. With `-s`, it starts in the first explicit directory or in home.
The `-s` option also disables automatic `git_metadata` mounts, even for explicit
paths. Secrets are read from `pass` (or the environment) and injected by msb on
the way out: the sandbox only sees placeholders. See `example.toml` for the group
syntax.

Microsandbox gives `/` a 4 GiB writable layer by default. To give new
sandboxes more space, add `root_disk` to `[default]` in `~/.config/sb/config.toml`:

```toml
root_disk = "16G"
```

A group can override this size. If `args` already passes `--root-disk`, remove
that flag and its value before adding `root_disk`. To see the new size, start
a new sandbox and run `df -h /` inside it.

`sb` asks before it creates a missing mount source. To skip confirmation
for a directory and its subdirectories, add `auto_create_mount_dirs` to
`[default]` or to a group such as `[opencode]`:

```toml
auto_create_mount_dirs = ["~/.local/share/sb/opencode"]
```

The list applies to host paths. Paths outside the listed directories still
require confirmation. `--debug` reports missing sources without creating them.

### Host services

`host_ports` allows the sandbox to connect to host TCP services at
`host.microsandbox.internal`. For clients that need a loopback address, add
`host_loopback_ports` to the group:

```toml
[mcp]
host_ports = [1869, 64342]
host_loopback_ports = [39457]
```

With `sb --mcp`, the sandbox can reach the host's port 39457 at
`127.0.0.1:39457`. Each relay also adds the corresponding host access rule.
The ports must be available on the sandbox's IPv4 loopback interface. Set a
`command` in the configuration or pass one after `--`. `sb` starts the relays
first and fails the launch if a relay can't bind. For other images, the guest
needs `socat` and `ss` (from iproute2).

### Guest services

Use `guest_loopback_ports` to publish TCP services that listen on `127.0.0.1`
inside the sandbox:

```toml
[callback]
guest_loopback_ports = [1455]
```

If `ports` already publishes `127.0.0.1:1455` on the host, remove that entry.
With `sb --callback`, connect to `127.0.0.1:1455` on the host. `sb` starts a relay
that listens on the sandbox network address and forwards to `127.0.0.1:1455`
inside the sandbox.

Set a `command` in the configuration or pass one after `--`. The sandbox needs
an IPv4 network address. If you use a custom image, include `socat`, `awk`, and
`iproute2` for `ip` and `ss`. Use different ports for `host_loopback_ports` and
`guest_loopback_ports`.

Both keys drive the same relay: `sb` starts a `socat` listener in the sandbox
for the configured ports before running the command, once per launch. The only
difference is the direction — `host_loopback_ports` binds the sandbox's
`127.0.0.1` and forwards to the host, while `guest_loopback_ports` binds the
sandbox network address and forwards to its `127.0.0.1`. Because one launch
runs a single relay target, a given `sb` invocation relays one direction; the
ports of the two keys must therefore be disjoint (a shared port is rejected).

### Guest commands

Configured commands can be strings, evaluated by `sh -c` inside the sandbox:

```toml
command = 'exec codex -c "projects.\"$(git rev-parse --show-toplevel)\".trust_level=trusted"'
```

`sb` expands `$$VAR` and `$${VAR}` on the host. A single `$` passes through
unchanged. Update existing configurations that use `$VAR` or `${VAR}` for host
expansion to use the doubled-dollar syntax.
Use an argument list instead of a string to run a command without a shell.

Sandboxes set `SB_SANDBOX=msb`. starship can't detect a microVM as a
container, so show the variable instead, in `~/.config/starship.toml`:

```toml
# Second line, just before the ❯ ($all still includes the line break).
format = "$all${env_var.SB_SANDBOX}$character"

[env_var.SB_SANDBOX]
format = "[\\[$env_value\\]]($style) "
style = "bold blue"
```

### OpenCode in Zed

To run OpenCode in Zed over Agent Client Protocol (ACP), add this group to your
`sb` configuration:

```toml
[acp-boot]
args = ["--detach", "--no-stdin", "--name", "$${SB_ACP_NAME}"]
```

Set the agent command in Zed to `python3`. Pass `/absolute/path/to/sb-acp.py`
as its first argument. The launcher selects `[opencode]` and accepts extra group
flags and project paths.
It stops and removes the sandbox when OpenCode exits or Zed kills the launcher.

## Plannotator

The image includes [Plannotator](https://github.com/backnotprop/plannotator)
for reviewing plans, documents, and code in a browser. The image installs the
latest release with `--minimal`, which adds the CLI without setting up agent
hooks, skills, or slash commands.

If you already have an `sb` configuration, copy the `[plannotator]` group from
`example.toml` into it.

```bash
sb --plannotator -- plannotator annotate README.md
```

Open the URL that Plannotator prints in your host browser. The group forwards
the review port to your host's loopback address.

The image also bundles the OpenCode 2 plugin. In the host's
`~/.config/opencode/opencode.json` or `opencode.jsonc`, add this path to
`plugins`. If the array already contains `@plannotator/opencode@latest`,
replace that entry with the path:

```json
"plugins": ["/home/fabien/.local/share/sb-plugins/node_modules/@plannotator/opencode"]
```

Run `sb --opencode --plannotator` and use the `plan` agent. OpenCode loads
the plugin from the image without contacting npm. For other agents, see the
[Plannotator setup instructions](https://github.com/backnotprop/plannotator#install).

## Known limitations (msb 0.8.4)

- Binaries can't be executed from mounted folders, so the tools live in the
  image and self-updates are disabled.
- File locks don't cross VMs: opencode uses one database per project.
