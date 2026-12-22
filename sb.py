#!/usr/bin/env python3
"""sb: compose an `msb run` command from groups defined in a TOML file.

    sb [--config FILE] [--debug] [-i] [--no-picker] [--ephemeral]
       [-s] [--no-network-filter] [-p PORT] [-v MOUNT] [-e KEY=VALUE]
       [--GROUP ...] [PATH ...] [-- COMMAND ...]
    sb --list

Each PATH (default: the current directory) is mounted at the same absolute path
in the sandbox. The group named "default" is always applied. In a terminal,
use the picker to name the project and select other groups; --GROUP preselects
a group.
-p, -v and -e add to the ports, mounts and env of the selected groups.
See example.toml for the file format.
"""

import argparse
import fcntl
import hashlib
import json
import math
import os
import random
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path

DEFAULT_GROUP = "default"
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
DEFAULT_CONFIG = CONFIG_HOME / "sb" / "config.toml"
PROJECT_LABEL = "sb.project"

SECRET_KEYS = {"cmd", "hosts", "headers"}
BUILTIN_OPTIONS = {
    "config", "debug", "help", "port", "mount", "env", "skip-cwd", "no-network-filter", "no-picker",
    "ephemeral", "interactive", "list",
}


@dataclass
class ProjectLaunch:
    mount_hash: str
    name: str
    paths: list[str]
    skip_cwd: bool
    groups: list[str]  # Application order, including [default] at its original position.
    explicit_flags: list[str] | None = None

    def usage_groups(self):
        # Without a picker only the command-line flags count toward usage.
        if self.explicit_flags is not None:
            return self.explicit_flags
        return [name for name in self.groups if name != DEFAULT_GROUP]


def fail(message):
    sys.exit(f"sb: {message}")


def state_database_path():
    home = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not home.is_absolute():
        home = Path.home() / ".local/state"
    return home / "sb" / "state.sqlite3"


def load_group_usage(path, config):
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)) as db:
            return dict(db.execute("SELECT name, launches FROM group_usage WHERE config = ?", (config,)))
    except sqlite3.Error:
        return {}


def saved_order(value, groups):
    saved = json.loads(value)
    if isinstance(saved, list):
        # Older launches stored only the explicitly selected groups.
        return resolve(groups, [name for name in saved if name in groups])
    if not isinstance(saved, dict) or not isinstance(saved.get("order"), list):
        raise ValueError("invalid saved group order")
    order = [name for name in saved["order"] if name in groups]
    if DEFAULT_GROUP in groups and DEFAULT_GROUP not in order:
        order.insert(0, DEFAULT_GROUP)
    return order


def load_project_defaults(path, config, project, groups, *, inherit=False):
    base, separator, _ = project.partition("--")
    candidates = (project, base) if inherit and separator and base else (project,)
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)) as db:
            for name in candidates:
                row = db.execute("""
                    SELECT groups FROM project_config WHERE config = ? AND project = ?
                    ORDER BY last_used DESC, mount_hash LIMIT 1
                """, (config, name)).fetchone()
                if row is not None:
                    return saved_order(row[0], groups)
    except (sqlite3.Error, ValueError):
        pass
    return None


def load_project_config(path, config, mount_hash, groups):
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)) as db:
            row = db.execute("""
                SELECT project, custom_name, groups FROM project_config WHERE config = ? AND mount_hash = ?
            """, (config, mount_hash)).fetchone()
            if row is not None:
                project, custom_name, saved = row
                return (project if custom_name else None), saved_order(saved, groups)
    except (sqlite3.Error, ValueError):
        pass
    return None, None


def load_recent_projects(path, config, groups):
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)) as db:
            rows = db.execute("""
                SELECT mount_hash, project, paths, skip_cwd, groups
                FROM project_config WHERE config = ? AND paths IS NOT NULL
                ORDER BY last_used DESC, mount_hash
            """, (config,))
            return [ProjectLaunch(mount_hash, name, json.loads(paths), bool(skip_cwd), saved_order(saved, groups))
                    for mount_hash, name, paths, skip_cwd, saved in rows]
    except (sqlite3.Error, ValueError):
        return []


@contextmanager
def lock_launch_state(path):
    """Serialize state updates and rollback until exec closes the non-inheritable lock."""
    with ExitStack() as stack:
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = stack.enter_context(path.with_suffix(".lock").open("ab"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:
            yield False
        else:
            yield True


def record_launch(path, config, launch, *, renamed):
    try:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS group_usage (
                    config TEXT NOT NULL,
                    name TEXT NOT NULL,
                    launches INTEGER NOT NULL,
                    PRIMARY KEY (config, name)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS project_config (
                    config TEXT NOT NULL,
                    mount_hash TEXT NOT NULL,
                    project TEXT NOT NULL,
                    custom_name INTEGER NOT NULL,
                    groups TEXT NOT NULL,
                    last_used INTEGER NOT NULL,
                    paths TEXT,
                    skip_cwd INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (config, mount_hash)
                )
            """)
            columns = {column[1] for column in db.execute("PRAGMA table_info(project_config)")}
            if "paths" not in columns:
                # A mount hash cannot recover the paths of a previously saved project.
                db.execute("ALTER TABLE project_config ADD COLUMN paths TEXT")
                db.execute("ALTER TABLE project_config ADD COLUMN skip_cwd INTEGER NOT NULL DEFAULT 0")
            db.execute("""
                CREATE INDEX IF NOT EXISTS project_config_by_name
                ON project_config (config, project, last_used DESC, mount_hash)
            """)
            previous = db.execute("""
                SELECT project, custom_name, groups, last_used, paths, skip_cwd
                FROM project_config WHERE config = ? AND mount_hash = ?
            """, (config, launch.mount_hash)).fetchone()
            # A launch that accepted the prefilled name must not undo a concurrent rename.
            project = launch.name
            if not renamed and previous is not None and previous[1]:
                project, renamed = previous[:2]
            db.execute("""
                INSERT INTO project_config (config, mount_hash, project, custom_name, groups, last_used, paths, skip_cwd)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (config, mount_hash) DO UPDATE SET
                    project = excluded.project, custom_name = excluded.custom_name,
                    groups = excluded.groups, last_used = excluded.last_used,
                    paths = excluded.paths, skip_cwd = excluded.skip_cwd
            """, (config, launch.mount_hash, project, renamed, json.dumps({"order": launch.groups}), time.time_ns(),
                  json.dumps(launch.paths), launch.skip_cwd))
            db.executemany("""
                INSERT INTO group_usage (config, name, launches) VALUES (?, ?, 1)
                ON CONFLICT (config, name) DO UPDATE SET launches = launches + 1
            """, ((config, name) for name in launch.usage_groups()))
            return previous or ()  # An empty tuple means this was the first launch.
    except (OSError, sqlite3.Error, UnicodeError):
        return None  # State tracking is optional.


def undo_launch(path, config, launch, previous):
    try:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if previous:
                db.execute("""
                    UPDATE project_config SET project = ?, custom_name = ?, groups = ?, last_used = ?,
                        paths = ?, skip_cwd = ?
                    WHERE config = ? AND mount_hash = ?
                """, (*previous, config, launch.mount_hash))
            else:
                db.execute("DELETE FROM project_config WHERE config = ? AND mount_hash = ?",
                           (config, launch.mount_hash))
            db.executemany("""
                UPDATE group_usage SET launches = launches - 1 WHERE config = ? AND name = ?
            """, ((config, name) for name in launch.usage_groups()))
            db.executemany("""
                DELETE FROM group_usage WHERE config = ? AND name = ? AND launches = 0
            """, ((config, name) for name in launch.usage_groups()))
    except (OSError, sqlite3.Error, UnicodeError):
        pass


# Validators take (key, value) and return an error message, or None when valid.

def check_command(key, value):
    if not (isinstance(value, str) or
            isinstance(value, list) and all(isinstance(arg, str) for arg in value)):
        return f"'{key}' must be a string or a list of strings"


def check_bool(key, value):
    if not isinstance(value, bool):
        return f"'{key}' must be true or false"


def check_allowlist(key, value):
    if not isinstance(value, list):
        return f"'{key}' must be a list of rule strings"
    for entry in value:
        allowlist_rule(entry)  # Fails with its own message.


def check_mount_dirs(key, value):
    if not (isinstance(value, list) and
            all(isinstance(path, str) and path.strip() and "\x00" not in path for path in value)):
        return f"'{key}' must be a list of non-empty directory paths"


def check_loopback_ports(key, value):
    if not (isinstance(value, list) and
            all(type(port) is int and 1 <= port <= 65535 for port in value)):
        return f"'{key}' must be a list of integer TCP ports from 1 to 65535"


def check_random_ports(key, value):
    if not isinstance(value, list):
        return f"'{key}' must be a list of environment variable names"
    for variable in value:
        if not isinstance(variable, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable):
            return f"invalid random port variable: {variable!r}"


def check_secrets(key, value):
    for secret, spec in value.items():
        if not isinstance(spec, dict) or not spec.get("hosts"):
            return f"secret {secret} needs a 'hosts' list"
        unknown = set(spec) - SECRET_KEYS
        if unknown:
            return f"secret {secret}: unknown key(s): {', '.join(sorted(unknown))}"
        if "cmd" in spec and (not isinstance(spec["cmd"], str) or not spec["cmd"].strip()):
            return f"secret {secret}: 'cmd' must be a non-empty string"


# How groups combine each key: lists are appended, tables merged (later keys
# win), single values replaced. The validator runs on each group's own value.
LIST, TABLE, VALUE = "list", "table", "value"
KEYS = {
    "include": (LIST, None),
    "mounts": (LIST, None),
    "auto_create_mount_dirs": (LIST, check_mount_dirs),
    "volumes": (LIST, None),
    "ports": (LIST, None),
    "host_ports": (LIST, None),
    "host_loopback_ports": (LIST, check_loopback_ports),
    "guest_loopback_ports": (LIST, check_loopback_ports),
    "args": (LIST, None),
    "allowlist": (LIST, check_allowlist),
    "random_ports": (LIST, check_random_ports),
    "env": (TABLE, None),
    "secrets": (TABLE, check_secrets),
    "image": (VALUE, None),
    "command": (VALUE, check_command),
    "cpus": (VALUE, None),
    "memory": (VALUE, None),
    "root_disk": (VALUE, None),
    "git_metadata": (VALUE, None),
    "tls_intercept": (VALUE, check_bool),
    "net_strict": (VALUE, check_bool),
}


def load_groups(path):
    try:
        with open(path, "rb") as file:
            groups = tomllib.load(file)
    except FileNotFoundError:
        fail(f"config file not found: {path} (use --config)")
    except tomllib.TOMLDecodeError as error:
        fail(f"{path}: {error}")
    for name, group in groups.items():
        if not isinstance(group, dict):
            fail(f"{path}: top-level key {name!r} must be a [group] table")
        unknown = set(group) - set(KEYS)
        if unknown:
            fail(f"group [{name}]: unknown key(s): {', '.join(sorted(unknown))}")
        for key, (_, check) in KEYS.items():
            if key in group and check and (message := check(key, group[key])):
                fail(f"group [{name}]: {message}")
    return groups


def resolve(groups, selected, *, initial=None):
    """Expand new selections in application order, leaving existing selections intact."""
    order = [] if initial is None else list(initial)
    visiting = set()

    def visit(name):
        if name in order:
            return
        if name not in groups:
            fail(f"unknown group: {name}")
        if name in visiting:
            fail(f"include cycle through group: {name}")
        visiting.add(name)
        for included in groups[name].get("include", []):
            visit(included)
        order.append(name)

    if initial is None and DEFAULT_GROUP in groups:
        visit(DEFAULT_GROUP)
    for name in selected:
        visit(name)
    return order


def merge(groups, names):
    """Combine groups in order, following each key's kind in KEYS."""
    merged = {key: [] if kind == LIST else {} for key, (kind, _) in KEYS.items() if kind != VALUE}
    for name in names:
        for key, value in groups[name].items():
            kind = KEYS[key][0]
            if kind == LIST:
                merged[key] += value
            elif kind == TABLE:
                merged[key] |= value
            else:
                merged[key] = value
    return merged


def expand(text):
    """Expand ~ and host variables written as $$VAR or $${VAR}."""
    def replace(match):
        name = match.group(1) or match.group(2)
        if name not in os.environ:
            fail(f"unset variable in {text!r}")
        return os.environ[name]

    return re.sub(r"\$\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))",
                  replace, os.path.expanduser(str(text)))


def create_directory(path):
    """Ask whether to create a missing mount source; fail if declined or not interactive."""
    if not sys.stdin.isatty():
        fail(f"mount source does not exist: {path}")
    answer = input(f"mount source does not exist: {path}\nCreate it? [y/N] ")
    if answer.strip().lower() not in ("y", "yes"):
        fail(f"mount source does not exist: {path}")
    os.makedirs(path)


def mount_flags(spec, debug, auto_create_dirs=()):
    """'SRC[:DST[:OPTIONS]]' -> msb flags; DST defaults to SRC."""
    source, _, rest = expand(spec).partition(":")
    target, _, options = rest.partition(":")
    target = target or source
    if not os.path.exists(source):
        resolved = Path(os.path.realpath(source))
        if debug:
            print(f"# warning: mount source does not exist: {source}", file=sys.stderr)
        elif source and any(resolved.is_relative_to(directory) for directory in auto_create_dirs):
            resolved.mkdir(parents=True, exist_ok=True)
            if not os.path.exists(source):
                # An intermediate component removed by `..` may still be missing.
                source = str(resolved)
        else:
            create_directory(source)
    mapping = ":".join(part for part in (source, target, options) if part)
    return ["--mount-file" if os.path.isfile(source) else "-v", mapping]


def allowlist_rule(entry):
    """Add allow@, infer TCP for TARGET:PORT[-PORT], and default a bare TARGET to tcp:443 (except dns)."""
    if not isinstance(entry, str):
        fail("allowlist entries must be non-empty strings")
    rule = entry.strip().removeprefix("allow@")
    if not rule or "@" in rule or "," in rule or any(char.isspace() for char in rule):
        fail(f"invalid allowlist entry: {entry!r}; use [allow@]TARGET[:PROTOCOL[:PORTS]]")

    if rule.startswith("["):
        target, close, rest = rule.partition("]")
        if not close or (rest and not rest.startswith(":")):
            fail(f"invalid allowlist entry: {entry!r}; use [IPv6][:PROTOCOL[:PORTS]]")
        target += close
        qualifiers = rest[1:]
    else:
        target, _, qualifiers = rule.partition(":")
    if not target:
        fail(f"invalid allowlist entry: {entry!r}; target is empty")
    if qualifiers and all(part.isdecimal() for part in qualifiers.split("-", 1)):
        rule = f"{target}:tcp:{qualifiers}"
    elif not qualifiers and target != "dns":
        rule = f"{target}:tcp:443"
    return f"allow@{rule}"


def allowlist_flags(entries):
    """Deny unlisted outbound traffic; domain rules also allow their own DNS lookups."""
    flags = ["--net-default-egress", "deny"]
    for entry in entries:
        flags += ["--net-rule", allowlist_rule(entry)]
    return flags


def network_flags(settings, filtered):
    """Network policy flags; `filtered` applies the allowlist (a selected group set one)."""
    flags = allowlist_flags(settings["allowlist"]) if filtered else []
    host_ports = map(str, settings["host_ports"] + settings["host_loopback_ports"])
    for port in dict.fromkeys(host_ports):
        flags += ["--net-rule", f"allow@host:tcp:{port}"]
    if settings.get("tls_intercept"):
        flags += ["--tls-intercept"]
    if "net_strict" in settings:
        flags += [f"--net-strict={str(settings['net_strict']).lower()}"]
    return flags


def loopback_command(host_ports, guest_ports, command):
    """Start the relays in the guest before executing the requested command."""
    if not command:
        setting = "guest_loopback_ports" if guest_ports else "host_loopback_ports"
        fail(f"{setting} requires a configured command or a command after --")

    # Both directions relay through socat and verify the listener with ss. The
    # guest direction additionally needs ip/awk to find the guest's network
    # address; without it socat can only bind loopback, which is useless here.
    tools = "socat ss" + (" ip awk" if guest_ports else "")
    script = """\\
set -e
for tool in $SB_LOOPBACK_TOOLS; do
    if ! command -v "$tool" >/dev/null; then
        printf 'sb: TCP loopback relays require %s in the sandbox\\n' "$tool" >&2
        exit 1
    fi
done

address=127.0.0.1
target=TCP:host.microsandbox.internal
if [ -n "$SB_LOOPBACK_GUEST" ]; then
    # Look up the source address of the default route without sending traffic.
    address=$(ip -4 -o route get 192.0.2.1 2>/dev/null |
        awk '{ for (i = 1; i < NF; i++) if ($i == "src") { print $(i+1); exit } }')
    case "$address" in
        ''|127.*)
            printf 'sb: guest_loopback_ports requires a guest IPv4 network address\\n' >&2
            exit 1
            ;;
    esac
    target=TCP4:127.0.0.1
fi

relays=
trap '[ -z "$relays" ] || kill $relays 2>/dev/null || :' EXIT
trap 'exit 1' HUP INT TERM

start_relay() {
    port=$1
    # The relays live with the VM and must not hold the command's I/O open.
    socat "TCP4-LISTEN:$port,bind=$address,fork,reuseaddr" \\
        "$target:$port" </dev/null >/dev/null 2>&1 &
    pid=$!
    relays="$relays $pid"

    # Check ownership as well as the address. An existing listener isn't ours.
    attempts=0
    while :; do
        listener=$(ss -H -ltnp "src $address:$port")
        case "$listener" in
            *"pid=$pid,"*) break ;;
        esac
        if ! kill -0 "$pid" 2>/dev/null || [ "$attempts" -ge 100 ]; then
            printf 'sb: could not start TCP relay on %s:%s\\n' "$address" "$port" >&2
            exit 1
        fi
        attempts=$((attempts + 1))
        sleep 0.02
    done
}

for port in $SB_LOOPBACK_PORTS; do
    start_relay "$port"
done
exec -- "$@"
"""
    # SB_LOOPBACK_PORTS is a space-separated list of validated decimal ports,
    # split deliberately by the unquoted `for port in` loop. SB_* names avoid
    # clashing with the guest command's own environment; `env` sets them for the
    # sh -c script without touching the sandbox's environment.
    env = {
        "SB_LOOPBACK_TOOLS": tools,
        "SB_LOOPBACK_GUEST": "1" if guest_ports else "",
        "SB_LOOPBACK_PORTS": " ".join(map(str, [*host_ports, *guest_ports])),
    }
    return ["env", *(f"{key}={value}" for key, value in env.items()),
            "sh", "-c", script, "sb-loopback", *command]


def fixed_tcp_ports(specs):
    """Collect configured host TCP ports, including ranges, to avoid reusing them."""
    ports = set()
    for spec in specs:
        mapping, _, protocol = str(spec).partition("/")
        if protocol not in ("", "tcp") or ":" not in mapping:
            continue
        host = mapping.rsplit(":", 2)[-2]
        start, _, end = host.partition("-")
        try:
            first, last = int(start), int(end or start)
        except ValueError:
            continue  # msb reports malformed fixed mappings.
        if 1 <= first <= last <= 65535:
            ports.update(range(first, last + 1))
    return ports


def choose_random_ports(names, published_ports, *, guest_reserved=()):
    """Choose distinct high TCP ports without checking or reserving host sockets."""
    names = list(dict.fromkeys(names))
    if not names:
        return {}
    excluded = fixed_tcp_ports(published_ports).union(guest_reserved)
    candidates = [port for port in range(49152, 65536) if port not in excluded]
    if len(names) > len(candidates):
        fail("not enough random TCP ports outside the fixed port mappings and loopback relays")
    return dict(zip(names, map(str, random.sample(candidates, len(names)))))


def git_common_dir(path):
    """The repository metadata directory of a linked worktree, when it lives outside `path`."""
    result = subprocess.run(
        ["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
        check=False, capture_output=True, text=True,
    )
    common = result.stdout.strip()
    if result.returncode != 0 or not common or Path(common).is_relative_to(path):
        return None
    return common


def image_cached(image):
    """Whether msb already has the image locally (then it won't pull it)."""
    try:
        result = subprocess.run(["msb", "image", "inspect", image], check=False, capture_output=True)
    except FileNotFoundError:
        return False
    return result.returncode == 0


def sandbox_config(name):
    result = subprocess.run(["msb", "inspect", "--format", "json", "--", name],
                            capture_output=True, text=True)
    if result.returncode != 0:
        return {}  # An ephemeral sandbox can exit after the list was fetched.
    details = json.loads(result.stdout)
    return details.get("active_config") or details.get("config") or {}


def list_sandboxes():
    try:
        result = subprocess.run(["msb", "list", "--format", "json"],
                                stdout=subprocess.PIPE, text=True, check=True)
        sandboxes = json.loads(result.stdout)
        if not sandboxes:
            print("No sandboxes found.")
            return

        rows = [("NAME", "PROJECT", "IMAGE", "STATUS", "CREATED", "WORKDIR")]
        for sandbox in sandboxes:
            name = sandbox["name"]
            config = sandbox_config(name)
            project = (config.get("labels") or {}).get(PROJECT_LABEL)
            workdir = (config.get("runtime") or {}).get("workdir")
            values = (name, project, sandbox["image"], sandbox["status"], sandbox["created_at"], workdir)
            cells = [value or "-" for value in values]
            rows.append(tuple(value if value.isprintable() else repr(value) for value in cells))
    except FileNotFoundError:
        fail("msb not found on PATH")
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except json.JSONDecodeError:
        fail("msb returned invalid JSON")

    widths = [max(map(len, column)) for column in zip(*rows)]
    for row in rows:
        print("  ".join(f"{value:<{width}}" for value, width in zip(row, widths)).rstrip())


def secret_flag(name, spec):
    headers = spec.get("headers", [])
    options = ""
    if len(headers) == 1:
        options = f":headers={headers[0]}"
    elif headers:
        options = f":headers=[{','.join(headers)}]"
    return ["--secret", f"{name}{options}@{','.join(spec['hosts'])}"]


def secret_command(name, spec):
    """The expanded argument list of a secret's 'cmd' entry."""
    try:
        command = [expand(arg) for arg in shlex.split(spec["cmd"])]
    except ValueError:
        fail(f"secret {name}: invalid command quoting")
    if not command:
        fail(f"secret {name}: command is empty")
    return command


def secret_value(name, spec):
    if "cmd" not in spec:
        if name not in os.environ:
            fail(f"secret {name}: not set in the environment and no 'cmd' entry given")
        return os.environ[name]
    try:
        result = subprocess.run(secret_command(name, spec), check=False, capture_output=True, text=True)
    except OSError:
        fail(f"secret {name}: could not execute command")
    if result.returncode != 0:
        fail(f"secret {name}: command failed with exit status {result.returncode}")
    return result.stdout.splitlines()[0] if result.stdout else ""


def parse_args(argv):
    # Everything after the first "--" is the command to run in the sandbox.
    command = []
    if "--" in argv:
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1:]

    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help=f"groups file (default: {DEFAULT_CONFIG})")
    pre.add_argument("--list", dest="list_sandboxes", action="store_true", help="list sandboxes and their projects")
    options = pre.parse_known_args(argv)[0]
    groups = {} if options.list_sandboxes else load_groups(options.config)

    parser = argparse.ArgumentParser(
        prog="sb", parents=[pre], allow_abbrev=False,
        description="Compose and run an `msb run` command from TOML groups.",
        epilog="Anything after -- is the command to run in the sandbox.",
    )
    parser.add_argument("--debug", action="store_true", help="print the msb command instead of running it")
    parser.add_argument("-i", "--interactive", action="store_true", help="choose a recent project to launch")
    parser.add_argument("--no-picker", action="store_true", help="use the saved or default project name and group flags")
    parser.add_argument("--ephemeral", action="store_true", help="skip the picker and run without saving launch history")
    parser.add_argument("-s", "--skip-cwd", action="store_true",
                        help="do not mount the current directory by default; work from home instead")
    parser.add_argument("--no-network-filter", action="store_true",
                        help="disable network filtering from configured allowlists")
    parser.add_argument("-p", "--port", dest="ports", action="append", default=[], metavar="PORT",
                        help="publish a port, e.g. 127.0.0.1:3001:3001 (like ports =)")
    parser.add_argument("-v", "--mount", dest="mounts", action="append", default=[], metavar="SRC[:DST[:OPTIONS]]",
                        help="mount a file or directory (like mounts =)")
    parser.add_argument("-e", "--env", dest="env", action="append", default=[], metavar="KEY=VALUE",
                        help="set an environment variable (like env =)")
    parser.set_defaults(groups=[])
    selectable = parser.add_argument_group("groups")
    for name in groups:
        if name == DEFAULT_GROUP:
            continue
        if name in BUILTIN_OPTIONS:
            fail(f"group name {name!r} clashes with a built-in option")
        selectable.add_argument(f"--{name}", dest="groups", action="append_const", const=name,
                                help="preselect this group")
    parser.add_argument("paths", nargs="*", metavar="PATH", help="files or directories to mount (default: .)")
    args = parser.parse_args(argv)
    if args.list_sandboxes and (argv != ["--list"] or command):
        parser.error("--list must be used on its own")
    if args.interactive and (args.paths or args.skip_cwd or args.no_picker or args.ephemeral):
        parser.error("-i cannot be combined with PATH arguments, --skip-cwd, --no-picker, or --ephemeral")
    for item in args.env:
        if "=" not in item:
            parser.error(f"-e/--env expects KEY=VALUE, got {item!r}")
    return args, groups, command


def project_mounts(paths, skip_cwd):
    cwd = str(Path.cwd().resolve())
    if not skip_cwd and cwd == str(Path.home().resolve()):
        fail("cannot run from the home directory without --skip-cwd. Change directory or use --skip-cwd.")
    mounts = list(dict.fromkeys(os.path.realpath(path) for path in paths))
    if not mounts and not skip_cwd:
        mounts = [cwd]
    paths_bytes = b"\0".join(sorted(map(os.fsencode, mounts)))
    mount_hash = hashlib.sha256(paths_bytes).hexdigest()
    cwd_only = mounts == [cwd]
    if cwd_only:
        project = os.path.basename(cwd) or "workspace"
    elif mounts:
        project = mount_hash[:16]
    else:
        project = "workspace"
    return mounts, project, cwd_only, mount_hash


def pick_startup(project, names, preselect, groups, usage):
    try:
        from prompt_toolkit.application import Application, get_app
        from prompt_toolkit.completion import CompleteEvent, FuzzyCompleter, WordCompleter
        from prompt_toolkit.document import Document
        from prompt_toolkit.filters import has_focus
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.keys import Keys
        from prompt_toolkit.layout import HSplit, Layout
        from prompt_toolkit.styles import Style
        from prompt_toolkit.utils import get_cwidth
        from prompt_toolkit.widgets import CheckboxList, Label, TextArea
    except ModuleNotFoundError:
        fail("install prompt_toolkit to open the startup picker, or use --no-picker")

    class GroupList(CheckboxList):
        def __init__(self, names):
            self.labels = {name: name if name.isprintable() else repr(name) for name in names}
            super().__init__(list(self.labels.items()), select_character="x")
            bindings = self.control.get_key_bindings()
            bindings.remove(Keys.Any)  # Use fuzzy search instead.

            @bindings.add("left")
            @bindings.add("h")
            def left(event):
                height, _ = self.grid()
                if self._selected_index >= height:
                    self._selected_index -= height

            @bindings.add("right")
            @bindings.add("l")
            def right(event):
                height, _ = self.grid()
                if (self._selected_index // height + 1) * height < len(self.values):
                    self._selected_index = min(self._selected_index + height, len(self.values) - 1)

        def grid(self):
            size = get_app().output.get_size()
            available = max(1, size.rows - 4)  # Project, instructions, title and search.
            width = max((get_cwidth(label) for _, label in self.values), default=0) + 6  # "[ ] " and gap
            count = len(self.values)
            # Reserve one cell for the scrollbar and omit the final two-cell gap.
            capacity = max(1, (size.columns + 1) // width)
            columns = min(capacity, math.ceil(count / available))
            return math.ceil(count / columns) if columns else 1, width

        def preselect(self, selected):
            self.current_values = list(dict.fromkeys(selected))
            self.show_matches(names)
            for name in self.current_values:
                if name in self.labels:
                    self._selected_index = names.index(name)
                    break

        def show_matches(self, names, keep_focus=False):
            focused = self.values[self._selected_index][0] if keep_focus and self.values else None
            self.values = [(name, self.labels[name]) for name in names]
            self._selected_index = names.index(focused) if focused in names else 0

        def _handle_enter(self):
            if not self.values:
                return
            name = self.values[self._selected_index][0]
            if name in self.current_values:
                self.current_values.remove(name)
            else:
                self.current_values = resolve(groups, [name], initial=self.current_values)

        def _get_text_fragments(self):
            if not self.values:
                return [("", "No matching groups")]
            height, width = self.grid()
            fragments = []
            for row in range(height):
                if row:
                    fragments.append(("", "\n"))
                for index in range(row, len(self.values), height):
                    name, label = self.values[index]
                    checked = name in self.current_values
                    style = self.checked_style if checked else ""
                    if index == self._selected_index:
                        fragments.append(("[SetCursorPosition]", ""))
                        style += " " + self.selected_style
                    text = f"[{'x' if checked else ' '}] {label}"
                    fragments.append((style, text))
                    if index + height < len(self.values):
                        fragments.append(("", " " * (width - get_cwidth(text))))
            return fragments

    names = sorted(names, key=lambda name: usage.get(name, 0), reverse=True)
    choices = GroupList(names) if names else None
    initial_groups = preselect(project) if choices is not None else resolve(groups, [])
    if choices is not None:
        choices.preselect(initial_groups)
    completer = FuzzyCompleter(WordCompleter(names, sentence=True), WORD=True)
    query = ""
    default_project = project
    project_field = TextArea(text=project, multiline=False, prompt="Project: ")
    project_focused = has_focus(project_field)
    group_focused = ~project_focused
    keys = KeyBindings()

    def select_project_text():
        buffer = project_field.buffer
        buffer.cursor_position = 0
        buffer.start_selection()
        buffer.cursor_position = len(buffer.text)
        buffer.selection_state.enter_shift_mode()

    if choices is None:
        select_project_text()

    @keys.add(Keys.BracketedPaste, filter=project_focused)
    def paste_project(event):
        buffer = project_field.buffer
        if buffer.selection_state:
            buffer.cut_selection()
        buffer.insert_text(" ".join(event.data.replace("\x00", "").splitlines()))

    def accept_project_name():
        nonlocal project, query, initial_groups
        name = project_field.text if project_field.text.strip() else default_project
        if name != project_field.text:
            project_field.buffer.document = Document(name, len(name))
        project_field.buffer.exit_selection()
        if name == project:
            return
        project = name
        if choices is not None:
            selected = preselect(project)
            if selected != initial_groups:
                initial_groups = selected
                query = ""
                choices.preselect(selected)

    @keys.add("tab", filter=project_focused if choices else False)
    @keys.add("s-tab", filter=project_focused if choices else False)
    def focus_groups(event):
        accept_project_name()
        event.app.layout.focus(choices)

    @keys.add("tab", filter=group_focused)
    @keys.add("s-tab", filter=group_focused)
    def focus_project(event):
        event.app.layout.focus(project_field)
        select_project_text()

    @keys.add(Keys.Any, filter=group_focused)
    def search(event):
        nonlocal query
        if event.data.isprintable():
            query += event.data
            matches = sorted(completer.get_completions(Document(query), CompleteEvent()),
                             key=lambda match: usage.get(match.text, 0), reverse=True)
            choices.show_matches([match.text for match in matches])

    @keys.add(" ", filter=group_focused, eager=True)
    @keys.add("backspace", filter=group_focused, eager=True)
    def toggle_or_clear(event):
        nonlocal query
        if event.data == " ":
            choices._handle_enter()
        if query:
            query = ""
            choices.show_matches(names, keep_focus=True)

    @keys.add("c-r", filter=group_focused, eager=True)
    def reset_groups(event):
        nonlocal query
        query = ""
        choices.preselect(resolve(groups, []))

    @keys.add("enter", eager=True)
    def confirm(event):
        accept_project_name()
        event.app.exit(result=(project, choices.current_values if choices is not None else initial_groups))

    @keys.add("escape", eager=True)
    @keys.add("c-c", eager=True)
    def cancel(event):
        event.app.exit()

    def instructions():
        if choices is None:
            return "Type to replace the name. Enter: launch   Esc: cancel"
        if project_focused():
            return "Type to replace the name. Tab: edit groups   Enter: launch   Esc: cancel"
        return "Arrows or hjkl: move  Space: toggle  Tab: edit name  Enter: launch  Esc: cancel"

    rows = [project_field, Label(instructions)]
    if choices is not None:
        title = "Select groups ([default] always applies)" if DEFAULT_GROUP in groups else "Select groups"
        rows += [
            Label(f"{title}   Ctrl+R: reset to defaults"),
            Label(lambda: f"Search: {query}" if query else "Type to search. Backspace clears the search."),
            choices,
        ]
    layout = Layout(HSplit(rows), focused_element=choices if choices is not None else project_field)
    style = Style.from_dict({"checkbox-selected": "reverse"})
    return Application(layout=layout, key_bindings=keys, style=style, erase_when_done=True).run()


def pick_project(projects):
    try:
        from prompt_toolkit.application import Application
        from prompt_toolkit.completion import CompleteEvent, FuzzyCompleter, WordCompleter
        from prompt_toolkit.document import Document
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.keys import Keys
        from prompt_toolkit.layout import HSplit, Layout
        from prompt_toolkit.styles import Style
        from prompt_toolkit.widgets import Label, RadioList
    except ModuleNotFoundError:
        fail("install prompt_toolkit to open the project launcher")

    class ProjectList(RadioList):
        def _get_text_fragments(self):
            if not self.values:
                return [("", "No matching projects")]
            return super()._get_text_fragments()

    entries = []
    for project in projects:
        paths = ", ".join(project.paths) or "no project paths"
        label = f"{project.name}  ·  {paths}"
        entries.append((project, label if label.isprintable() else repr(label)))
    choices = ProjectList(entries, open_character="", select_character=" ", close_character="")
    bindings = choices.control.get_key_bindings()
    bindings.remove(Keys.Any)
    bindings.remove(" ")
    completer = FuzzyCompleter(WordCompleter([label for _, label in entries], sentence=True),
                               pattern=r"^.+$")
    query = ""
    keys = KeyBindings()

    @keys.add(Keys.Any)
    def search(event):
        nonlocal query
        if event.data.isprintable():
            query += event.data
            matches = {match.text for match in completer.get_completions(Document(query), CompleteEvent())}
            choices.values = [(project, label) for project, label in entries if label in matches]
            choices._selected_index = 0

    @keys.add("backspace", eager=True)
    def clear_search(event):
        nonlocal query
        if query:
            query = ""
            choices.values = entries
            choices._selected_index = 0

    @keys.add("enter", eager=True)
    def launch(event):
        if choices.values:
            event.app.exit(result=choices.values[choices._selected_index][0])

    @keys.add("escape", eager=True)
    @keys.add("c-c", eager=True)
    def cancel(event):
        event.app.exit()

    layout = Layout(HSplit([
        Label("Launch a project (most recent first)"),
        Label("↑/↓ or j/k: move   Enter: launch   Esc: cancel"),
        Label(lambda: f"Search: {query}" if query else "Type to search. Backspace clears the search."),
        choices,
    ]), focused_element=choices)
    style = Style.from_dict({"radio-selected": "reverse"})
    return Application(layout=layout, key_bindings=keys, style=style, erase_when_done=True).run()


def build_command(args, groups, command, launch):
    """Return the msb command line and the secrets it needs, without running it.

    It sets SB_PROJECT and random port variables in os.environ for $${VAR}
    expansion, and asks git and msb about worktrees and cached images.
    """
    names = launch.groups
    settings = merge(groups, names)
    # Command-line additions behave like one more group applied last.
    settings["ports"] += args.ports
    settings["mounts"] += args.mounts
    settings["env"] |= dict(item.split("=", 1) for item in args.env)

    paths = launch.paths
    workdir = str(Path.home())
    if launch.skip_cwd:
        workdir = next((path for path in paths if os.path.isdir(path)), workdir)
    elif paths:
        ancestor = os.path.commonpath([os.path.dirname(path) if os.path.isfile(path) else path
                                       for path in paths])
        if ancestor != os.path.sep:
            workdir = ancestor
    os.environ["SB_PROJECT"] = launch.name

    if "image" not in settings:
        fail("no image set: add image = \"...\" to the [default] group")

    conflicts = set(settings["random_ports"]) & (set(settings["env"]) | set(settings["secrets"]) | {"SB_PROJECT"})
    if conflicts:
        fail(f"random port variable(s) already defined: {', '.join(sorted(conflicts))}")

    host_loopback_ports = list(dict.fromkeys(settings["host_loopback_ports"]))
    guest_loopback_ports = list(dict.fromkeys(settings["guest_loopback_ports"]))
    overlap = sorted(set(host_loopback_ports).intersection(guest_loopback_ports))
    if overlap:
        fail(f"host_loopback_ports and guest_loopback_ports share TCP ports: {', '.join(map(str, overlap))}")
    settings["ports"] += [f"127.0.0.1:{port}:{port}" for port in guest_loopback_ports]
    random_ports = choose_random_ports(settings["random_ports"], settings["ports"],
                                      guest_reserved=host_loopback_ports)
    os.environ.update(random_ports)  # Available to $${VAR} expansion in the configuration.
    settings["env"] |= random_ports
    for port in random_ports.values():
        settings["ports"].append(f"127.0.0.1:{port}:{port}")

    flags = [expand(arg) for arg in settings["args"]]
    flags += ["-w", workdir, "--label", f"{PROJECT_LABEL}={launch.name}"]
    if "cpus" in settings:
        flags += ["--cpus", str(settings["cpus"])]
    if "memory" in settings:
        flags += ["--memory", str(settings["memory"])]
    if "root_disk" in settings:
        flags += ["--root-disk", expand(settings["root_disk"])]
    mounts = paths.copy()
    if settings.get("git_metadata") and not launch.skip_cwd:
        mounts += [common for path in paths if os.path.isdir(path)
                   if (common := git_common_dir(path)) and common not in mounts]
    auto_create_dirs = []
    for entry in settings["auto_create_mount_dirs"]:
        directory = expand(entry)
        if not directory.strip():
            fail("auto_create_mount_dirs entries must expand to non-empty directory paths")
        auto_create_dirs.append(Path(os.path.realpath(directory)))
    for spec in mounts + settings["mounts"]:
        flags += mount_flags(spec, args.debug, auto_create_dirs)
    for spec in settings["volumes"]:
        flags += ["--mount-named", expand(spec)]
    for key, value in settings["env"].items():
        flags += ["-e", f"{key}={expand(value)}"]
    for port in settings["ports"]:
        flags += ["-p", str(port)]
    filtered = not args.no_network_filter and any("allowlist" in groups[name] for name in names)
    flags += network_flags(settings, filtered)
    for name, spec in settings["secrets"].items():
        flags += secret_flag(name, spec)

    # Hide the progress display unless the image actually has to be pulled.
    quiet = ["--quiet"] if image_cached(settings["image"]) else []
    cmd = ["msb", "run", *quiet, *flags, settings["image"]]
    if not command:
        configured_command = settings.get("command", [])
        if isinstance(configured_command, str):
            command = ["sh", "-c", expand(configured_command)]
        else:
            command = [expand(part) for part in configured_command]
    if host_loopback_ports or guest_loopback_ports:
        command = loopback_command(host_loopback_ports, guest_loopback_ports, command)
    if command:
        cmd += ["--", *command]
    return cmd, settings["secrets"]


def with_group_flags(saved, flags, groups):
    if saved is None:
        return resolve(groups, flags)
    # A repeated flag must not restore includes the user turned off.
    order = resolve(groups, flags, initial=saved)
    return [name for name in order if name not in flags] + flags


def choose_launch(args, groups, state_path, config):
    terminal = sys.stdin.isatty() and sys.stdout.isatty()
    flags = list(dict.fromkeys(args.groups))
    if args.interactive:
        if not terminal:
            fail("-i requires a terminal")
        projects = load_recent_projects(state_path, config, groups)
        if not projects:
            fail("no projects saved for this configuration; launch one without -i first")
        project = pick_project(projects)
        if project is None:
            sys.exit(130)
        return replace(project, groups=with_group_flags(project.groups, flags, groups)), False

    paths, project, cwd_only, mount_hash = project_mounts(args.paths, args.skip_cwd)
    saved_name, saved_groups = load_project_config(state_path, config, mount_hash, groups)
    prefilled_project = saved_name or project
    if not terminal or args.no_picker or args.ephemeral:
        return ProjectLaunch(mount_hash, prefilled_project, paths, args.skip_cwd,
                             resolve(groups, flags), explicit_flags=flags), False

    names = [name for name in groups if name != DEFAULT_GROUP]

    def preselect(name):
        saved = saved_groups
        if saved is None:
            saved = load_project_defaults(state_path, config, name, groups, inherit=cwd_only)
        return with_group_flags(saved, flags, groups)

    selection = pick_startup(prefilled_project, names, preselect, groups, load_group_usage(state_path, config))
    if selection is None:
        sys.exit(130)
    project, selected = selection
    return ProjectLaunch(mount_hash, project, paths, args.skip_cwd, selected), project != prefilled_project


def main(argv):
    args, groups, command = parse_args(argv)
    if args.list_sandboxes:
        list_sandboxes()
        return

    state_path = state_database_path()
    config = Path(os.path.realpath(args.config)).as_uri()
    launch, renamed = choose_launch(args, groups, state_path, config)
    cmd, secrets = build_command(args, groups, command, launch)

    if args.debug:
        # A runnable script: secrets are read like sb does (first output line), not here.
        for name, spec in secrets.items():
            if "cmd" in spec:
                print(f'export {name}="$({shlex.join(secret_command(name, spec))} | head -n 1)"')
            else:
                print(f"# {name} from host environment")
        print(shlex.join(cmd))
        return

    env = os.environ | {name: secret_value(name, spec) for name, spec in secrets.items()}
    track_launch = not args.ephemeral and shutil.which("msb", path=env.get("PATH", os.defpath)) is not None
    lock = lock_launch_state(state_path) if track_launch else nullcontext(False)
    with lock as locked:
        previous = None
        if locked:
            previous = record_launch(state_path, config, launch, renamed=renamed)
        try:
            os.execvpe("msb", cmd, env)
        except BaseException as error:
            if previous is not None:
                undo_launch(state_path, config, launch, previous)
            if isinstance(error, FileNotFoundError):
                fail("msb not found on PATH")
            raise


if __name__ == "__main__":
    main(sys.argv[1:])
