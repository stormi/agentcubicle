#!/usr/bin/env python3
"""agentcubicle SSH gateway.

Runs in the ac-ssh-gateway container. It holds the SSH keys, and relays the
SSH sessions of agent containers to the hosts the user granted them, so that
no agent ever holds a key. See docs/DESIGN.md, "SSH gateway".

    ssh-gateway.py serve       the gateway itself (the container's entrypoint)
    ssh-gateway.py ctl ARGS    the gatewayctl command, run with `engine exec`:
        ping
        grant [--keep-dir] CONTAINER HOST...
        revoke CONTAINER
        status
        sweep

Paths are those of the gateway container: the host-side config directory is
mounted read-only at /config, the state directory at /state, and the runtime
directory (agents' socket directories, grant records, locks) at /run/gw.
"""

import asyncio
import dataclasses
import datetime
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import signal
import socket
import sys
import traceback

import asyncssh

CONFIG_DIR = os.environ.get('AC_GW_CONFIG_DIR', '/config')
STATE_DIR = os.environ.get('AC_GW_STATE_DIR', '/state')
RUNTIME_DIR = os.environ.get('AC_GW_RUNTIME_DIR', '/run/gw')
CTL_SOCKET = os.environ.get('AC_GW_CTL_SOCKET', '/tmp/gatewayctl.sock')
# Where an agent sees its own socket directory.
AGENT_MOUNT = '/run/ac-ssh'

CONNECT_TIMEOUT = 10        # to a target; under LOGIN_TIMEOUT, so a banner can still be sent
LOGIN_TIMEOUT = 30          # for an agent to get through authentication
KEEPALIVE_INTERVAL = 15     # to a target
KEEPALIVE_COUNT_MAX = 3
MAX_AGENT_CONNECTIONS = 32  # open at once, per agent
CHECK_INTERVAL = 5          # seconds between config checks and sweeps
LOG_MAX_BYTES = 10 * 1024 * 1024
COMMAND_LOG_MAX = 4096
SESSION_ERROR_STATUS = 255  # exit status of a session the gateway ends itself

NAME_RE = re.compile(r'[A-Za-z0-9._-]{1,32}\Z')
KEY_NAME_RE = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9._-]*\Z')
USER_RE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._-]*\$?\Z')
HOSTNAME_RE = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z')
IPV6_RE = re.compile(r'[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*\Z')
CONTAINER_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,254}\Z')
AGENT_ID_RE = re.compile(r'[0-9a-f]{16}\Z')
HOSTKEY_MODES = ('accept-new', 'pin', 'warn', 'off')


# ---------------------------------------------------------------------------
# Pure helpers (covered by the unit tests, no network needed)
# ---------------------------------------------------------------------------

def agent_id(container):
    """The id of an agent: 16 hex characters of the SHA-256 of its container
    name, computed the same way by the agentcubicle script."""
    return hashlib.sha256(container.encode()).hexdigest()[:16]


@dataclasses.dataclass(frozen=True)
class HostEntry:
    name: str
    user: str
    address: str      # without IPv6 brackets
    port: int
    key: str
    hostkey: str
    lineno: int

    def fingerprint_fields(self):
        return (self.user, self.address, self.port, self.key, self.hostkey)


@dataclasses.dataclass
class HostsConfig:
    entries: dict      # name -> HostEntry
    errors: dict       # name -> (lineno, message), for lines whose name is known
    other_errors: list  # (lineno, message), for lines without a usable name

    def error_for(self, name):
        """The error message for host `name` when its line is invalid, else None."""
        if name in self.errors:
            lineno, msg = self.errors[name]
            return f'line {lineno} of hosts is invalid: {msg}'
        return None


def parse_target(text):
    """Parse user@address[:port]. Returns (user, address, port); raises
    ValueError with a message."""
    user, sep, rest = text.partition('@')
    if not sep:
        raise ValueError(f"'{text}' is not user@address[:port]")
    if not USER_RE.match(user):
        raise ValueError(f"invalid user '{user}'")
    port = 22
    if rest.startswith('['):
        end = rest.find(']')
        if end < 0:
            raise ValueError(f"unclosed '[' in '{text}'")
        address = rest[1:end]
        tail = rest[end + 1:]
        if not IPV6_RE.match(address):
            raise ValueError(f"invalid IPv6 address '{address}'")
        if tail:
            if not tail.startswith(':'):
                raise ValueError(f"unexpected '{tail}' after ']'")
            port_text = tail[1:]
        else:
            port_text = None
    else:
        if rest.count(':') > 1:
            raise ValueError(f"IPv6 addresses go in brackets: {user}@[{rest}]")
        address, sep, port_text = rest.partition(':')
        if not sep:
            port_text = None
        if not HOSTNAME_RE.match(address):
            raise ValueError(f"invalid address '{address}'")
    if port_text is not None:
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ValueError(f"invalid port '{port_text}'")
        port = int(port_text)
    return user, address, port


def parse_hosts(text):
    """Parse the hosts file. Invalid lines are reported per host name, so that
    other lines keep working."""
    entries = {}
    errors = {}
    other_errors = []
    seen = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split('#', 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        name = fields[0]
        if not NAME_RE.match(name):
            other_errors.append((lineno, f"invalid host name '{name}' (letters, digits, '.', '_', '-', "
                                         "32 characters at most)"))
            continue
        if name in seen:
            errors[name] = (lineno, f"host {name} is already defined on line {seen[name]}")
            entries.pop(name, None)
            continue
        seen[name] = lineno
        try:
            if len(fields) < 2:
                raise ValueError('missing user@address[:port]')
            user, address, port = parse_target(fields[1])
            options = {}
            for opt in fields[2:]:
                key, sep, value = opt.partition('=')
                if not sep or key not in ('key', 'hostkey'):
                    raise ValueError(f"unknown option '{opt}' (expected key=NAME and hostkey=MODE)")
                if key in options:
                    raise ValueError(f"option {key}= given twice")
                options[key] = value
            if 'key' not in options:
                raise ValueError('missing key=NAME')
            if 'hostkey' not in options:
                raise ValueError('missing hostkey=MODE (one of ' + ', '.join(HOSTKEY_MODES) + ')')
            if not KEY_NAME_RE.match(options['key']):
                raise ValueError(f"invalid key name '{options['key']}'")
            if options['hostkey'] not in HOSTKEY_MODES:
                raise ValueError(f"invalid hostkey mode '{options['hostkey']}' (one of "
                                 + ', '.join(HOSTKEY_MODES) + ')')
        except ValueError as exc:
            errors[name] = (lineno, str(exc))
            continue
        entries[name] = HostEntry(name, user, address, port, options['key'], options['hostkey'], lineno)
    return HostsConfig(entries, errors, other_errors)


SSH_CONFIG_HEADER = """\
# Generated by agentcubicle. These hosts are reached through the
# agentcubicle SSH gateway, which holds the keys; there is no key in
# this container, and none should be created. Hosts not listed here
# are not available.
"""

NOT_REACHABLE = ('nc -U {mount}/{name}.sock || { echo "agentcubicle: the SSH gateway is not reachable; '
                 'ask the user to run agentcubicle gateway status" >&2; exit 1; }')
PORT_CHECK = ('[ "$1" = {port} ] || { echo "agentcubicle: {name} is reached on port {port} through the SSH '
              'gateway; another port cannot be chosen" >&2; exit 1; }; ')


def ssh_config_text(granted, hosts, mount=AGENT_MOUNT):
    """The ssh_config of an agent granted the host names `granted`, under the
    current `hosts` config. A granted host that is gone from the config, or
    whose line is invalid, keeps an entry, so that connecting to it reaches the
    gateway, which says why it cannot be used."""
    # An address is also a pattern for its host, unless another granted host
    # shares it, or it is itself the name of a host: ssh uses the first block
    # that matches, so `ssh db` would reach the host whose address is db.
    host_names = set(hosts.entries) | set(granted)
    by_address = {}
    for name in granted:
        entry = hosts.entries.get(name)
        if entry:
            by_address.setdefault(entry.address, []).append(name)
    blocks = [SSH_CONFIG_HEADER]
    for name in granted:
        entry = hosts.entries.get(name)
        lines = []
        if entry:
            patterns = [name]
            if len(by_address[entry.address]) == 1 and entry.address not in host_names:
                patterns.append(entry.address)
            check = PORT_CHECK.replace('{port}', str(entry.port)).replace('{name}', name)
            lines.append('Host ' + ' '.join(patterns))
            lines.append(f'    User {entry.user}')
            lines.append(f'    Port {entry.port}')
        else:
            check = ''
            lines.append(f'Host {name}')
        proxy = check + NOT_REACHABLE.replace('{mount}', mount).replace('{name}', name)
        lines.append(f'    HostKeyAlias {name}')
        lines.append(f"    ProxyCommand sh -c '{proxy}' _ %p")
        lines.append(f'    UserKnownHostsFile {mount}/known_hosts')
        blocks.append('\n'.join(lines) + '\n')
    return '\n'.join(blocks)


def known_hosts_text(granted, host_key_line):
    """The agent's known_hosts: the gateway's own host key, under each name."""
    return ''.join(f'{name} {host_key_line}\n' for name in granted)


def parse_known_hosts(text):
    """Parse a known_hosts file written by name. Returns {name: [key line]},
    where a key line is 'type base64'. Hashed names and marker lines (@...)
    are skipped: entries are looked up by config name only."""
    result = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or line.startswith('@'):
            continue
        fields = line.split()
        if len(fields) < 3:
            continue
        for name in fields[0].split(','):
            if name and not name.startswith('|'):
                result.setdefault(name, []).append(f'{fields[1]} {fields[2]}')
    return result


def format_known_hosts(mapping):
    return ''.join(f'{name} {key}\n' for name in sorted(mapping) for key in mapping[name])


def truncate_command(command):
    """Cut a command line at COMMAND_LOG_MAX bytes of UTF-8. Returns
    (logged text, full length in bytes, truncated?)."""
    data = command.encode('utf-8', 'surrogateescape')
    if len(data) <= COMMAND_LOG_MAX:
        return command, len(data), False
    return data[:COMMAND_LOG_MAX].decode('utf-8', 'ignore'), len(data), True


def audit_record(event, container=None, host=None, now=None, **fields):
    """One audit log record, as a single line of JSON. JSON escaping keeps a
    newline in agent-controlled text from starting a forged record."""
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    record = {'time': now.isoformat(timespec='milliseconds').replace('+00:00', 'Z'), 'event': event}
    if container is not None:
        record['container'] = container
    if host is not None:
        record['host'] = host
    if 'command' in fields:
        text, length, cut = truncate_command(fields.pop('command'))
        fields['command'] = text
        fields['command_length'] = length
        if cut:
            fields['command_truncated'] = True
    record.update(fields)
    return json.dumps(record, ensure_ascii=True, sort_keys=False) + '\n'


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def write_atomic(path, text, mode=0o600):
    tmp = f'{path}.tmp.{os.getpid()}'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        os.rename(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_text(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read()
    except FileNotFoundError:
        return None


class AuditLog:
    """JSON lines, rotated past LOG_MAX_BYTES, keeping one previous file."""

    def __init__(self, path):
        self.path = path
        self.file = None

    def _open(self):
        self.file = open(self.path, 'a', encoding='ascii')

    def write(self, event, container=None, host=None, **fields):
        try:
            if self.file is None:
                self._open()
            if self.file.tell() >= LOG_MAX_BYTES:
                self.file.close()
                os.replace(self.path, self.path + '.1')
                self._open()
            self.file.write(audit_record(event, container, host, **fields))
            self.file.flush()
        except OSError as exc:
            print(f'audit log: {exc}', file=sys.stderr, flush=True)

    def close(self):
        if self.file:
            self.file.close()
            self.file = None


def lock_is_free(path):
    """Whether no process holds the flock on `path`. Never unlinks it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


# ---------------------------------------------------------------------------
# The gateway
# ---------------------------------------------------------------------------

class GatewayError(Exception):
    """An error reported to gatewayctl's caller."""


class Refusal(Exception):
    """A connection refused before the session, reported as a banner."""


@dataclasses.dataclass
class Grant:
    id: str
    container: str
    hosts: list
    keep_dir: bool
    acceptors: dict = dataclasses.field(default_factory=dict)
    conns: set = dataclasses.field(default_factory=set)
    revoked: bool = False

    @property
    def dir(self):
        return os.path.join(RUNTIME_DIR, 'agents', self.id)

    def record(self):
        return {'container': self.container, 'hosts': self.hosts, 'keep_dir': self.keep_dir}


class Gateway:
    def __init__(self):
        self.grants = {}  # id -> Grant
        self.audit = AuditLog(os.path.join(STATE_DIR, 'gateway.log'))
        self.host_key = None
        self.host_key_line = None
        self.hosts = HostsConfig({}, {}, [])
        self.hosts_text = None
        self.fingerprints = {}
        self.stopping = asyncio.Event()
        self.ctl_server = None

    # -- config ------------------------------------------------------------

    def host_fingerprint(self, name):
        """What a connection to `name` depends on: its line and its key file.
        Open connections are closed when it changes."""
        entry = self.hosts.entries.get(name)
        if entry is None:
            return ('invalid', self.hosts.errors.get(name))
        try:
            with open(os.path.join(CONFIG_DIR, 'keys', entry.key), 'rb') as f:
                key_hash = hashlib.sha256(f.read()).hexdigest()
        except OSError as exc:
            key_hash = f'error {exc.errno}'
        return ('ok', entry.fingerprint_fields(), key_hash)

    def reload_config(self):
        """Re-read hosts (and key files); regenerate the agents' ssh_config when
        hosts changed, and close the connections whose host changed."""
        text = read_text(os.path.join(CONFIG_DIR, 'hosts')) or ''
        if text != self.hosts_text:
            self.hosts_text = text
            self.hosts = parse_hosts(text)
            for grant in self.grants.values():
                self.write_agent_files(grant)
        names = {conn.host for grant in self.grants.values() for conn in grant.conns}
        for name in names:
            fp = self.host_fingerprint(name)
            for grant in list(self.grants.values()):
                for conn in list(grant.conns):
                    if conn.host == name and conn.fingerprint is not None and conn.fingerprint != fp:
                        conn.terminate(f'the configuration of {name} changed or {name} was removed '
                                       'from it; connect again', 'config-changed')

    # -- agent files ---------------------------------------------------------

    def write_agent_files(self, grant):
        os.makedirs(grant.dir, mode=0o700, exist_ok=True)
        write_atomic(os.path.join(grant.dir, 'known_hosts'),
                     known_hosts_text(grant.hosts, self.host_key_line), 0o644)
        write_atomic(os.path.join(grant.dir, 'ssh_config'), ssh_config_text(grant.hosts, self.hosts), 0o644)

    async def open_sockets(self, grant):
        for name in grant.hosts:
            path = os.path.join(grant.dir, f'{name}.sock')
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(path)
                os.chmod(path, 0o600)
                sock.listen(64)
            except OSError:
                sock.close()
                raise
            grant.acceptors[name] = await asyncssh.listen(
                sock=sock,
                server_factory=lambda g=grant, n=name: AgentServer(self, g, n),
                server_host_keys=[self.host_key],
                login_timeout=LOGIN_TIMEOUT,
                encoding=None,
                agent_forwarding=False,
                x11_forwarding=False,
                allow_scp=False,
                config=None)

    def close_grant(self, grant, reason, message):
        """Close the sockets and connections of a grant; leaves files alone."""
        grant.revoked = True
        for acceptor in grant.acceptors.values():
            acceptor.close()
        grant.acceptors.clear()
        for conn in list(grant.conns):
            conn.terminate(message, reason)
        for name in grant.hosts:
            try:
                os.unlink(os.path.join(grant.dir, f'{name}.sock'))
            except FileNotFoundError:
                pass

    def remove_grant_files(self, gid, keep_dir):
        d = os.path.join(RUNTIME_DIR, 'agents', gid)
        if os.path.isdir(d):
            for entry in os.listdir(d):
                try:
                    os.unlink(os.path.join(d, entry))
                except IsADirectoryError:
                    pass
            if not keep_dir:
                try:
                    os.rmdir(d)
                except OSError as exc:
                    print(f'cannot remove {d}: {exc}', file=sys.stderr, flush=True)
        try:
            os.unlink(os.path.join(RUNTIME_DIR, 'grants', gid))
        except FileNotFoundError:
            pass

    def read_grant_record(self, gid):
        text = read_text(os.path.join(RUNTIME_DIR, 'grants', gid))
        if text is None:
            return None
        try:
            rec = json.loads(text)
            if not isinstance(rec.get('container'), str) or not isinstance(rec.get('hosts'), list):
                raise ValueError
            return rec
        except ValueError:
            return {'container': None, 'hosts': [], 'keep_dir': False}

    # -- grant, revoke, sweep ------------------------------------------------

    def revoke_id(self, gid, reason):
        grant = self.grants.pop(gid, None)
        rec = self.read_grant_record(gid)
        keep_dir = bool(rec and rec.get('keep_dir'))
        container = grant.container if grant else (rec or {}).get('container')
        if grant:
            keep_dir = grant.keep_dir
            self.close_grant(grant, reason, 'access to this host was revoked (the run that was granted it '
                             'ended)')
        self.remove_grant_files(gid, keep_dir)
        self.audit.write('revoke', container, reason=reason)

    def sweep(self):
        """Revoke every grant whose run's lock is free. The lock is held (not
        just tested) while revoking, so a new run with the same name cannot
        grant in between and lose its fresh grant."""
        locks = os.path.join(RUNTIME_DIR, 'locks')
        swept = []
        try:
            ids = os.listdir(os.path.join(RUNTIME_DIR, 'grants'))
        except FileNotFoundError:
            return swept
        for gid in ids:
            if not AGENT_ID_RE.match(gid):
                continue
            fd = os.open(os.path.join(locks, f'{gid}.lock'), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                grant = self.grants.get(gid)
                rec = self.read_grant_record(gid)
                swept.append((grant.container if grant else (rec or {}).get('container')) or gid)
                self.revoke_id(gid, 'sweep')
            finally:
                os.close(fd)
        return swept

    async def grant(self, container, hosts, keep_dir):
        if not CONTAINER_RE.match(container):
            raise GatewayError(f"invalid container name '{container}'")
        if not hosts:
            raise GatewayError('no host to grant')
        self.sweep()
        self.reload_config()
        problems = []
        for name in hosts:
            if not NAME_RE.match(name):
                problems.append(f"invalid host name '{name}'")
            elif name in self.hosts.errors:
                problems.append(f'host {name}: {self.hosts.error_for(name)}')
            elif name not in self.hosts.entries:
                problems.append(f'unknown host {name}: it is not defined in '
                                '~/.config/agentcubicle/ssh/hosts')
        if problems:
            raise GatewayError('\n'.join(problems))
        hosts = list(dict.fromkeys(hosts))
        gid = agent_id(container)
        rec = self.read_grant_record(gid)
        if rec is not None and rec.get('container') != container:
            raise GatewayError(f'the gateway directory {gid} is already used by container '
                               f"{rec.get('container')}")
        if lock_is_free(os.path.join(RUNTIME_DIR, 'locks', f'{gid}.lock')):
            raise GatewayError(f'no run holds locks/{gid}.lock: a grant is only made while its run '
                               'holds that lock')
        old = self.grants.pop(gid, None)
        if old:
            self.close_grant(old, 'replaced', 'access to this host was replaced by a new run with the '
                             'same container name')
        self.remove_grant_files(gid, keep_dir=True)
        grant = Grant(gid, container, hosts, keep_dir)
        self.write_agent_files(grant)
        try:
            await self.open_sockets(grant)
        except OSError as exc:
            self.close_grant(grant, 'error', 'grant failed')
            self.remove_grant_files(gid, keep_dir)
            raise GatewayError(f'cannot create the sockets: {exc}') from exc
        write_atomic(os.path.join(RUNTIME_DIR, 'grants', gid), json.dumps(grant.record()) + '\n')
        self.grants[gid] = grant
        self.audit.write('grant', container, hosts=hosts, keep_dir=keep_dir)
        return f'granted {", ".join(hosts)} to {container}'

    async def restore(self):
        """At start: sweep the grants whose run ended while the gateway was
        stopped, then recreate the sockets of the remaining ones."""
        self.sweep()
        self.reload_config()
        for gid in sorted(os.listdir(os.path.join(RUNTIME_DIR, 'grants'))):
            if not AGENT_ID_RE.match(gid):
                continue
            rec = self.read_grant_record(gid)
            if not rec or not rec.get('container') or agent_id(rec['container']) != gid:
                print(f'removing invalid grant record {gid}', file=sys.stderr, flush=True)
                self.remove_grant_files(gid, keep_dir=False)
                continue
            grant = Grant(gid, rec['container'], [h for h in rec['hosts'] if isinstance(h, str)
                                                  and NAME_RE.match(h)], bool(rec.get('keep_dir')))
            self.write_agent_files(grant)
            try:
                await self.open_sockets(grant)
            except OSError as exc:
                print(f'cannot recreate the sockets of {grant.container}: {exc}', file=sys.stderr, flush=True)
                self.close_grant(grant, 'error', '')
                continue
            self.grants[gid] = grant
            self.audit.write('restore', grant.container, hosts=grant.hosts)

    def status(self):
        lines = [f'asyncssh {asyncssh.__version__}']
        if not self.grants:
            lines.append('No agent has hosts granted.')
        for grant in sorted(self.grants.values(), key=lambda g: g.container):
            n = len(grant.conns)
            lines.append(f'{grant.container}: {", ".join(grant.hosts)} '
                         f'({n} connection{"" if n == 1 else "s"})')
        for lineno, msg in self.hosts.other_errors:
            lines.append(f'hosts, line {lineno}: {msg}')
        for name, (lineno, msg) in sorted(self.hosts.errors.items()):
            lines.append(f'hosts, line {lineno} ({name}): {msg}')
        return '\n'.join(lines)

    # -- host keys -----------------------------------------------------------

    def learned_path(self):
        return os.path.join(STATE_DIR, 'known_hosts')

    def learned_keys(self, name):
        return parse_known_hosts(read_text(self.learned_path()) or '').get(name, [])

    def pinned_keys(self, name):
        return parse_known_hosts(read_text(os.path.join(CONFIG_DIR, 'known_hosts')) or '').get(name, [])

    def store_learned_key(self, name, key_line, replace):
        """Store the key seen for `name`, under the known_hosts.lock lock, in a
        thread (it may wait). Returns (previous keys, stored?): with replace
        False, a key already stored for `name` is kept."""
        lock_path = os.path.join(STATE_DIR, 'known_hosts.lock')
        with open(lock_path, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            mapping = parse_known_hosts(read_text(self.learned_path()) or '')
            previous = mapping.get(name, [])
            if previous and (not replace or previous == [key_line]):
                return previous, False
            mapping[name] = [key_line]
            write_atomic(self.learned_path(), format_known_hosts(mapping), 0o600)
            return previous, True

    # -- control channel -----------------------------------------------------

    async def handle_ctl(self, reader, writer):
        try:
            req = json.loads(await reader.readline())
            cmd = req.get('cmd')
            if cmd == 'ping':
                result = 'pong'
            elif cmd == 'grant':
                result = await self.grant(str(req['container']), [str(h) for h in req['hosts']],
                                          bool(req.get('keep_dir')))
            elif cmd == 'revoke':
                container = str(req['container'])
                gid = agent_id(container)
                rec = self.read_grant_record(gid)
                if gid in self.grants or (rec and rec.get('container') == container):
                    self.revoke_id(gid, 'revoke')
                    result = f'revoked the grant of {container}'
                else:
                    result = f'{container} has no grant'
                self.sweep()
            elif cmd == 'status':
                self.sweep()
                result = self.status()
            elif cmd == 'sweep':
                swept = self.sweep()
                result = ''.join(f'revoked the leftover grant of {c}\n' for c in swept).rstrip('\n')
            else:
                raise GatewayError(f'unknown command {cmd}')
            reply = {'ok': True, 'output': result}
        except GatewayError as exc:
            reply = {'ok': False, 'error': str(exc)}
        except Exception as exc:  # pylint: disable=broad-except
            traceback.print_exc()
            reply = {'ok': False, 'error': f'internal error: {exc!r}'}
        try:
            writer.write((json.dumps(reply) + '\n').encode())
            await writer.drain()
            writer.close()
        except OSError:
            pass

    # -- lifetime ------------------------------------------------------------

    def load_host_key(self):
        path = os.path.join(STATE_DIR, 'gateway_host_key')
        if not os.path.exists(path):
            key = asyncssh.generate_private_key('ssh-ed25519', comment='agentcubicle-ssh-gateway')
            write_atomic(path, key.export_private_key().decode(), 0o600)
        self.host_key = asyncssh.read_private_key(path)
        self.host_key_line = ' '.join(self.host_key.export_public_key().decode().split()[:2])

    async def periodic(self):
        while not self.stopping.is_set():
            try:
                await asyncio.wait_for(self.stopping.wait(), CHECK_INTERVAL)
            except asyncio.TimeoutError:
                pass
            if self.stopping.is_set():
                break
            try:
                self.sweep()
                self.reload_config()
            except Exception:  # pylint: disable=broad-except
                traceback.print_exc()

    async def run(self):
        for sub in ('agents', 'grants', 'locks'):
            os.makedirs(os.path.join(RUNTIME_DIR, sub), mode=0o700, exist_ok=True)
        self.load_host_key()
        await self.restore()
        try:
            os.unlink(CTL_SOCKET)
        except FileNotFoundError:
            pass
        self.ctl_server = await asyncio.start_unix_server(self.handle_ctl, CTL_SOCKET)
        os.chmod(CTL_SOCKET, 0o600)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stopping.set)
        self.audit.write('gateway-start', asyncssh_version=asyncssh.__version__)
        print(f'gateway ready (asyncssh {asyncssh.__version__})', file=sys.stderr, flush=True)
        periodic = asyncio.ensure_future(self.periodic())
        await self.stopping.wait()
        periodic.cancel()
        await self.shutdown()

    async def shutdown(self):
        """Stop accepting, close sessions to the targets cleanly, unlink the
        sockets; grant records are kept for the next start."""
        self.ctl_server.close()
        conns = []
        for grant in self.grants.values():
            conns.extend(grant.conns)
            self.close_grant(grant, 'gateway-stop', 'the SSH gateway was stopped')
        for conn in conns:
            await conn.wait_closed(2)
        try:
            os.unlink(CTL_SOCKET)
        except FileNotFoundError:
            pass
        self.audit.write('gateway-stop')
        self.audit.close()
        print('gateway stopped', file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Agent side: one AgentServer per agent connection to a socket
# ---------------------------------------------------------------------------

class AgentServer(asyncssh.SSHServer):
    def __init__(self, gw, grant, host):
        self.gw = gw
        self.grant = grant
        self.host = host
        self.conn = None
        self.target = None
        self.sessions = set()
        self.fingerprint = None
        self.closing = False
        self.authorized = False

    def log(self, event, **fields):
        self.gw.audit.write(event, self.grant.container, self.host, **fields)

    # -- connection -------------------------------------------------

    def connection_made(self, conn):
        self.conn = conn
        self.grant.conns.add(self)

    def connection_lost(self, exc):
        self.closing = True
        self.grant.conns.discard(self)
        if self.target:
            self.target.close()
            self.target = None
        if self.authorized:
            self.log('disconnect', **({'reason': str(exc)} if exc else {}))

    def refuse(self, message, reason, **fields):
        self.conn.send_auth_banner(f'agentcubicle gateway: {message}\r\n')
        self.log('refused', reason=reason, message=message, **fields)
        return True

    async def begin_auth(self, username):
        # Returning True with no authentication method offered refuses the
        # login, after the banner explains why.
        gw = self.gw
        if self.grant.revoked or gw.grants.get(self.grant.id) is not self.grant:
            return self.refuse(f'access to {self.host} was revoked', 'revoked')
        if len(self.grant.conns) > MAX_AGENT_CONNECTIONS:
            return self.refuse(f'too many connections from this container through the gateway '
                               f'({MAX_AGENT_CONNECTIONS} at most); close some', 'connection-limit')
        gw.reload_config()
        name = self.host
        self.fingerprint = gw.host_fingerprint(name)
        entry = gw.hosts.entries.get(name)
        if entry is None:
            error = gw.hosts.error_for(name)
            if error:
                return self.refuse(f'{name} cannot be used: {error}; ask the user to fix '
                                   '~/.config/agentcubicle/ssh/hosts', 'invalid-config')
            return self.refuse(f'{name} was removed from the gateway configuration; ask the user',
                               'removed')
        if username != entry.user:
            return self.refuse(f'{name} is reached as {entry.user}, not {username}.', 'user',
                               user=username)
        try:
            self.target, notes = await connect_target(gw, entry, self)
        except Refusal as exc:
            return self.refuse(str(exc), 'target', address=entry.address, port=entry.port)
        if self.closing or self.grant.revoked:
            self.target.close()
            self.target = None
            return True
        for note in notes:
            self.conn.send_auth_banner(f'agentcubicle gateway: {note}\r\n')
        self.authorized = True
        self.log('connect', user=entry.user, address=entry.address, port=entry.port,
                 hostkey=entry.hostkey)
        return False

    # -- refused requests -------------------------------------------

    def _prohibited(self, what):
        self.log('refused', reason='forwarding', request=what)
        raise asyncssh.ChannelOpenError(asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED,
                                        'port forwarding is refused by the agentcubicle SSH gateway')

    def connection_requested(self, dest_host, dest_port, orig_host, orig_port):
        self._prohibited(f'direct-tcpip {dest_host}:{dest_port}')

    def unix_connection_requested(self, dest_path):
        self._prohibited(f'direct-streamlocal {dest_path}')

    def tun_requested(self, unit):
        self._prohibited('tun')

    def tap_requested(self, unit):
        self._prohibited('tap')

    def server_requested(self, listen_host, listen_port):
        self.log('refused', reason='forwarding', request=f'tcpip-forward {listen_host}:{listen_port}')
        return False

    def unix_server_requested(self, listen_path):
        self.log('refused', reason='forwarding', request=f'streamlocal-forward {listen_path}')
        return False

    # -- sessions ---------------------------------------------------

    def session_requested(self):
        if not self.target or self.closing:
            return False
        session = RelaySession(self)
        self.sessions.add(session)
        return session

    def target_lost(self, exc):
        """The connection to the target is gone: end the agent's sessions
        and its connection too, so that a ControlMaster connection does
        not stay up with nothing behind it."""
        self.target = None
        if not self.closing:
            reason = f' ({exc})' if exc else ''
            self.terminate(f'the connection to {self.host} was lost{reason}', 'target-lost')

    def terminate(self, message, reason):
        """End the agent's sessions with `message` on their stderr, then
        its connection, and the target's."""
        if self.closing:
            return
        self.closing = True
        if self.authorized:
            self.log('closed', reason=reason)
        for session in list(self.sessions):
            session.fail(message)
        if self.target:
            self.target.close()
            self.target = None
        asyncio.get_running_loop().call_later(1, self._close_conn)

    def _close_conn(self):
        if self.conn:
            self.conn.close()

    async def wait_closed(self, timeout):
        if self.conn:
            try:
                await asyncio.wait_for(self.conn.wait_closed(), timeout)
            except (asyncio.TimeoutError, Exception):  # pylint: disable=broad-except
                pass



class TargetClient(asyncssh.SSHClient):
    """Target side. No handler for channels or global requests opened by
    the target: asyncssh refuses them (forwarded-tcpip, X11, agent) and
    ignores host key updates as long as none is set up."""

    def __init__(self):
        self.agent = None
        self.ready = False

    def connection_lost(self, exc):
        if self.agent and self.ready:
            self.agent.target_lost(exc)



class RelaySession(asyncssh.SSHServerSession):
    """An agent's session, relayed to a session on the target."""

    def __init__(self, agent):
        self.agent = agent
        self.chan = None
        self.target_chan = None
        self.kind = None
        self.arg = None
        self.pty = None
        self.pending = []
        self.early_data = []
        self.pending_eof = False
        self.opening = None
        self.closed = False
        self.done = False
        self.exit_status = None
        self.exit_signal = None

    def connection_made(self, chan):
        self.chan = chan

    def pty_requested(self, term_type, term_size, term_modes):
        self.pty = (term_type, term_size, term_modes)
        return True

    def shell_requested(self):
        self.kind = 'shell'
        return True

    def exec_requested(self, command):
        self.kind, self.arg = 'exec', command
        return True

    def subsystem_requested(self, subsystem):
        self.kind, self.arg = 'subsystem', subsystem
        return True

    def session_started(self):
        # asyncssh resumes reading right after this returns; data_received
        # pauses it again until the target's session is open, so what the
        # agent sends meanwhile is one packet here plus the channel window
        # in asyncssh: bounded.
        self.opening = asyncio.ensure_future(self.open_target())

    async def open_target(self):
        agent = self.agent
        env = dict(self.chan.get_environment_bytes())
        fields = {}
        if env:
            fields['env'] = sorted(k.decode('utf-8', 'replace') for k in env)
        if self.pty:
            fields['pty'] = True
        if self.kind == 'exec':
            agent.log('exec', command=self.arg, **fields)
        elif self.kind == 'subsystem':
            agent.log('subsystem', subsystem=self.arg, **fields)
        else:
            agent.log('shell', **fields)
        kwargs = {'env': env, 'encoding': None}
        if self.pty:
            term_type, term_size, term_modes = self.pty
            kwargs.update(term_type=term_type or None, term_size=term_size, term_modes=term_modes,
                          request_pty='force' if not term_type else True)
        else:
            kwargs['request_pty'] = False
        if self.kind == 'exec':
            kwargs['command'] = self.arg
        elif self.kind == 'subsystem':
            kwargs['subsystem'] = self.arg
        target = agent.target
        if target is None or self.closed:
            self.fail(f'the connection to {agent.host} is gone')
            return
        try:
            chan, _ = await target.create_session(lambda: TargetSession(self), **kwargs)
        except (asyncssh.Error, OSError) as exc:
            what = {'exec': 'command', 'subsystem': f'subsystem {self.arg}'}.get(self.kind, 'shell')
            reason = getattr(exc, 'reason', None) or str(exc) or type(exc).__name__
            self.fail(f'{agent.host} refused to start the {what}: {reason}')
            return
        if self.closed:
            chan.close()
            return
        self.target_chan = chan
        for data in self.early_data:
            chan.write(data)
        self.early_data = []
        for action in self.pending:
            action(chan)
        self.pending = []
        if self.pending_eof:
            chan.write_eof()
        self.chan.resume_reading()

    def fail(self, message):
        """End the session with `message` on stderr and a non-zero status."""
        if self.done:
            return
        self.done = True
        self.agent.log('session-error', message=message)
        try:
            self.chan.write_stderr(f'agentcubicle gateway: {message}\r\n'.encode())
            self.chan.exit(SESSION_ERROR_STATUS)
        except OSError:
            pass
        if self.target_chan:
            self.target_chan.close()

    def _apply(self, action):
        if self.target_chan:
            action(self.target_chan)
        else:
            self.pending.append(action)

    def data_received(self, data, datatype):
        if self.target_chan:
            self.target_chan.write(data)
        else:
            self.early_data.append(data)
            self.chan.pause_reading()

    def eof_received(self):
        if self.target_chan:
            self.target_chan.write_eof()
        else:
            self.pending_eof = True
        return True  # half-close: the target's output still comes back

    def break_received(self, msec):
        self._apply(lambda c: c.send_break(msec))
        return True

    def signal_received(self, signal_name):
        self._apply(lambda c: c.send_signal(signal_name))

    def terminal_size_changed(self, width, height, pixwidth, pixheight):
        self._apply(lambda c: c.change_terminal_size(width, height, pixwidth, pixheight))

    def pause_writing(self):
        if self.target_chan:
            self.target_chan.pause_reading()

    def resume_writing(self):
        if self.target_chan:
            self.target_chan.resume_reading()

    def connection_lost(self, exc):
        self.closed = True
        self.agent.sessions.discard(self)
        if self.target_chan:
            self.target_chan.close()

    # Called by TargetSession.
    def target_closed(self, exc):
        if self.done or self.closed:
            return
        self.done = True
        try:
            if self.exit_signal:
                self.agent.log('exit', signal=self.exit_signal[0])
                self.chan.exit_with_signal(*self.exit_signal)
            elif self.exit_status is not None:
                self.agent.log('exit', status=self.exit_status)
                self.chan.exit(self.exit_status)
            elif exc:
                self.done = False
                self.fail(f'the session on {self.agent.host} ended: {exc}')
            else:
                self.agent.log('exit')
                self.chan.close()
        except OSError:
            pass

class TargetSession(asyncssh.SSHClientSession):
    def __init__(self, relay):
        self.relay = relay

    def data_received(self, data, datatype):
        try:
            if datatype == asyncssh.EXTENDED_DATA_STDERR:
                self.relay.chan.write_stderr(data)
            else:
                self.relay.chan.write(data)
        except OSError:
            pass

    def eof_received(self):
        try:
            self.relay.chan.write_eof()
        except OSError:
            pass
        return True

    def exit_status_received(self, status):
        self.relay.exit_status = status

    def exit_signal_received(self, signal_name, core_dumped, msg, lang):
        self.relay.exit_signal = (signal_name, core_dumped, msg, lang)

    def pause_writing(self):
        self.relay.chan.pause_reading()

    def resume_writing(self):
        self.relay.chan.resume_reading()

    def connection_lost(self, exc):
        self.relay.target_closed(exc)




# ---------------------------------------------------------------------------
# Connecting to a target
# ---------------------------------------------------------------------------

def load_client_key(entry):
    path = os.path.join(CONFIG_DIR, 'keys', entry.key)
    try:
        st = os.stat(path)
    except FileNotFoundError:
        raise Refusal(f'the key keys/{entry.key} used for {entry.name} does not exist; ask the user '
                      'to add it to ~/.config/agentcubicle/ssh/keys') from None
    if st.st_mode & 0o077:
        raise Refusal(f'the key keys/{entry.key} used for {entry.name} is readable by group or others, '
                      'so the gateway does not use it; ask the user to chmod 600 it') from None
    try:
        return asyncssh.read_private_key(path)
    except (asyncssh.KeyImportError, OSError) as exc:
        raise Refusal(f'the key keys/{entry.key} used for {entry.name} cannot be read ({exc}); it must '
                      'be an unencrypted private key; ask the user') from None


def import_host_keys(lines, message):
    """Import known_hosts key lines ('type base64'). A line that cannot be
    read raises Refusal with `message`, its {} replaced by the line's key
    type and the error."""
    keys = []
    for line in lines:
        try:
            keys.append(asyncssh.import_public_key(line))
        except (asyncssh.KeyImportError, ValueError) as exc:
            raise Refusal(message.format(f'{line.split()[0]}: {exc}')) from None
    return keys


def _key_line(key):
    return ' '.join(key.export_public_key().decode().split()[:2])


def _same_key(line_a, line_b):
    return line_a.split()[:2] == line_b.split()[:2]


async def connect_target(gw, entry, agent):
    """Open the gateway's connection to the target of `entry`, checking its
    host key in the entry's mode. Returns (connection, banner notes); raises
    Refusal with the message for the agent."""
    name = entry.name
    key = load_client_key(entry)
    notes = []
    known_hosts = None
    if entry.hostkey == 'pin':
        pinned = gw.pinned_keys(name)
        if not pinned:
            raise Refusal(f'{name} uses hostkey=pin but its key is not in the gateway\'s pinned '
                          f'known_hosts; ask the user to add a line for {name} to '
                          '~/.config/agentcubicle/ssh/known_hosts')
        known_hosts = (import_host_keys(
            pinned, f'a key for {name} in the gateway\'s pinned known_hosts cannot be read ({{}}); ask '
            f'the user to fix the line for {name} in ~/.config/agentcubicle/ssh/known_hosts'), [], [])
    elif entry.hostkey == 'accept-new':
        learned = gw.learned_keys(name)
        if learned:
            known_hosts = (import_host_keys(
                learned, f'the key the gateway learned for {name} cannot be read ({{}}); ask the user '
                f'to run agentcubicle host forget {name}'), [], [])
    client = TargetClient()
    client.agent = agent
    try:
        conn = await asyncio.wait_for(asyncssh.connect(
            entry.address, entry.port,
            username=entry.user,
            client_factory=lambda: client,
            client_keys=[key],
            known_hosts=known_hosts,
            agent_path=None,
            agent_forwarding=False,
            config=None,
            preferred_auth='publickey',
            password_auth=False,
            kbdint_auth=False,
            gss_auth=False,
            host_based_auth=False,
            x509_trusted_certs=None,
            connect_timeout=CONNECT_TIMEOUT,
            keepalive_interval=KEEPALIVE_INTERVAL,
            keepalive_count_max=KEEPALIVE_COUNT_MAX,
            encoding=None), CONNECT_TIMEOUT + 2)
    except asyncssh.HostKeyNotVerifiable:
        if entry.hostkey == 'pin':
            gw.audit.write('hostkey-mismatch', agent.grant.container, name, mode='pin')
            raise Refusal(f'the host key of {name} does not match the one pinned in the gateway\'s '
                          'known_hosts (host forget would not help); ask the user to check the '
                          f'machine and update ~/.config/agentcubicle/ssh/known_hosts') from None
        gw.audit.write('hostkey-changed', agent.grant.container, name, mode=entry.hostkey,
                       action='refused')
        raise Refusal(f'host key of {name} changed; ask the user to run agentcubicle host forget '
                      f'{name} if the machine was reinstalled') from None
    except asyncssh.PermissionDenied:
        raise Refusal(f'{name} ({entry.address}) refused the gateway\'s key keys/{entry.key} for user '
                      f'{entry.user}; ask the user to check that it is authorized there') from None
    except asyncio.TimeoutError:
        raise Refusal(f'{name} ({entry.address} port {entry.port}) did not answer within '
                      f'{CONNECT_TIMEOUT} s; ask the user to check that it is up') from None
    except (OSError, asyncssh.Error) as exc:
        reason = getattr(exc, 'strerror', None) or getattr(exc, 'reason', None) or str(exc) \
            or type(exc).__name__
        raise Refusal(f'cannot reach {name} ({entry.address} port {entry.port}): {reason}; ask the user '
                      'to check that it is up and its address in the gateway configuration') from None
    seen = _key_line(conn.get_server_host_key())
    try:
        if entry.hostkey in ('accept-new', 'warn') and known_hosts is None:
            replace = entry.hostkey == 'warn'
            previous, stored = await asyncio.get_running_loop().run_in_executor(
                None, gw.store_learned_key, name, seen, replace)
            if not previous:
                gw.audit.write('hostkey-learned', agent.grant.container, name, mode=entry.hostkey, key=seen)
            elif not any(_same_key(seen, p) for p in previous):
                if entry.hostkey == 'warn':
                    gw.audit.write('hostkey-changed', agent.grant.container, name, mode='warn',
                                   action='accepted', key=seen)
                    notes.append(f'host key of {name} changed since the last connection; accepted because '
                                 f'{name} uses hostkey=warn. This is expected if {name} was just '
                                 'reinstalled; otherwise, tell the user.')
                else:
                    # Learned by a concurrent first connection in the meantime.
                    gw.audit.write('hostkey-changed', agent.grant.container, name, mode=entry.hostkey,
                                   action='refused')
                    raise Refusal(f'host key of {name} changed; ask the user to run agentcubicle host '
                                  f'forget {name} if the machine was reinstalled')
        elif entry.hostkey == 'off':
            gw.audit.write('hostkey-not-checked', agent.grant.container, name, key=seen)
    except BaseException:
        conn.close()
        raise
    client.ready = True
    return conn, notes


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def serve():
    os.umask(0o077)
    err_path = os.path.join(STATE_DIR, 'gateway.err')
    try:
        if os.path.getsize(err_path) > LOG_MAX_BYTES:
            os.replace(err_path, err_path + '.1')
    except FileNotFoundError:
        pass
    if os.environ.get('AC_GW_ERR_TO_FILE', '1') == '1':
        fd = os.open(err_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
    print(f'--- gateway starting at {datetime.datetime.now(datetime.timezone.utc).isoformat()}',
          file=sys.stderr, flush=True)
    logging.getLogger('asyncssh').setLevel(logging.WARNING)
    gw = Gateway()

    def exception_handler(loop, context):
        print(f"event loop: {context.get('message')}", file=sys.stderr, flush=True)
        exc = context.get('exception')
        if exc:
            traceback.print_exception(type(exc), exc, exc.__traceback__)
        sys.stderr.flush()

    async def main():
        asyncio.get_running_loop().set_exception_handler(exception_handler)
        await gw.run()

    try:
        asyncio.run(main())
    except Exception:  # pylint: disable=broad-except
        traceback.print_exc()
        sys.stderr.flush()
        return 1
    return 0


CTL_USAGE = """\
usage: gatewayctl ping
       gatewayctl grant [--keep-dir] CONTAINER HOST...
       gatewayctl revoke CONTAINER
       gatewayctl status
       gatewayctl sweep"""


def ctl(args):
    if not args:
        print(CTL_USAGE, file=sys.stderr)
        return 2
    cmd, rest = args[0], args[1:]
    req = {'cmd': cmd}
    if cmd == 'grant':
        if rest and rest[0] == '--keep-dir':
            req['keep_dir'] = True
            rest = rest[1:]
        if len(rest) < 2:
            print(CTL_USAGE, file=sys.stderr)
            return 2
        req['container'], req['hosts'] = rest[0], rest[1:]
    elif cmd == 'revoke':
        if len(rest) != 1:
            print(CTL_USAGE, file=sys.stderr)
            return 2
        req['container'] = rest[0]
    elif cmd in ('ping', 'status', 'sweep'):
        if rest:
            print(CTL_USAGE, file=sys.stderr)
            return 2
    else:
        print(CTL_USAGE, file=sys.stderr)
        return 2
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(CTL_SOCKET)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ECONNREFUSED):
            print('gatewayctl: the gateway is not ready (no control socket)', file=sys.stderr)
        else:
            print(f'gatewayctl: {exc}', file=sys.stderr)
        return 1
    with sock:
        sock.sendall((json.dumps(req) + '\n').encode())
        data = b''
        while not data.endswith(b'\n'):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    try:
        reply = json.loads(data)
    except ValueError:
        print('gatewayctl: no answer from the gateway', file=sys.stderr)
        return 1
    if reply.get('ok'):
        if reply.get('output'):
            print(reply['output'])
        return 0
    print(reply.get('error', 'failed'), file=sys.stderr)
    return 1


def main(argv):
    if len(argv) >= 2 and argv[1] == 'serve':
        return serve()
    if len(argv) >= 2 and argv[1] == 'ctl':
        return ctl(argv[2:])
    print('usage: ssh-gateway.py serve | ctl ARGS', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))

