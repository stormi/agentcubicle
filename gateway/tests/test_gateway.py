"""Unit tests of the SSH gateway's network-free parts.

Run inside the gateway image (it has asyncssh), from gateway/tests/run.sh:
    python3 -m unittest discover -s gateway/tests
"""

import datetime
import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location('ssh_gateway', os.path.join(HERE, '..', 'ssh-gateway.py'))
gw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gw)


class TestHostsParsing(unittest.TestCase):
    def test_valid_lines(self):
        cfg = gw.parse_hosts(
            '# name      user@address[:port]    options\n'
            '\n'
            'xcp1        root@192.168.1.50      key=default hostkey=accept-new\n'
            'xcp-lab-01  root@192.168.1.60:2222 key=default hostkey=pin   # comment\n'
            '  v6  admin@[fd00::50]:22   hostkey=warn key=lab\n'
            'v6b root@[fd00::51] key=k hostkey=off\n'
            'n.a_m-e root@host.example key=k hostkey=off\n')
        self.assertEqual(cfg.errors, {})
        self.assertEqual(cfg.other_errors, [])
        e = cfg.entries['xcp1']
        self.assertEqual((e.user, e.address, e.port, e.key, e.hostkey, e.lineno),
                         ('root', '192.168.1.50', 22, 'default', 'accept-new', 3))
        self.assertEqual(cfg.entries['xcp-lab-01'].port, 2222)
        v6 = cfg.entries['v6']
        self.assertEqual((v6.user, v6.address, v6.port, v6.key, v6.hostkey), ('admin', 'fd00::50', 22, 'lab', 'warn'))
        self.assertEqual(cfg.entries['v6b'].address, 'fd00::51')
        self.assertEqual(cfg.entries['n.a_m-e'].address, 'host.example')

    def assertLineError(self, line, fragment, name='h'):
        cfg = gw.parse_hosts(line + '\n')
        self.assertNotIn(name, cfg.entries)
        self.assertIn(name, cfg.errors, cfg)
        lineno, msg = cfg.errors[name]
        self.assertEqual(lineno, 1)
        self.assertIn(fragment, msg)
        self.assertIn('line 1 of hosts is invalid', cfg.error_for(name))

    def test_errors(self):
        self.assertLineError('h', 'missing user@address')
        self.assertLineError('h 192.168.1.1 key=k hostkey=pin', 'is not user@address')
        self.assertLineError('h root@ key=k hostkey=pin', 'invalid address')
        self.assertLineError('h root@-bad key=k hostkey=pin', 'invalid address')
        self.assertLineError('h -o@host key=k hostkey=pin', 'invalid user')
        self.assertLineError('h root@host:0 key=k hostkey=pin', 'invalid port')
        self.assertLineError('h root@host:65536 key=k hostkey=pin', 'invalid port')
        self.assertLineError('h root@host:x key=k hostkey=pin', 'invalid port')
        self.assertLineError('h root@fd00::50 key=k hostkey=pin', 'IPv6 addresses go in brackets')
        self.assertLineError('h root@[fd00::50 key=k hostkey=pin', "unclosed '['")
        self.assertLineError('h root@[fd00::50]x key=k hostkey=pin', 'after')
        self.assertLineError('h root@[nothex] key=k hostkey=pin', 'invalid IPv6')
        self.assertLineError('h root@host hostkey=pin', 'missing key=NAME')
        self.assertLineError('h root@host key=k', 'missing hostkey=MODE')
        self.assertLineError('h root@host key=k hostkey=yes', "invalid hostkey mode 'yes'")
        self.assertLineError('h root@host key=../x hostkey=pin', 'invalid key name')
        self.assertLineError('h root@host key=.hidden hostkey=pin', 'invalid key name')
        self.assertLineError('h root@host key=k hostkey=pin port=22', "unknown option 'port=22'")
        self.assertLineError('h root@host key=k hostkey=pin key=j', 'given twice')
        self.assertLineError('h root@host key=k hostkey=pin forward', "unknown option 'forward'")

    def test_invalid_name_and_duplicates(self):
        cfg = gw.parse_hosts('a' * 33 + ' root@h key=k hostkey=pin\n'
                             'bad/name root@h key=k hostkey=pin\n'
                             'ok root@h key=k hostkey=pin\n'
                             'dup root@h key=k hostkey=pin\n'
                             'dup root@h2 key=k hostkey=pin\n')
        self.assertEqual([n for n, _ in cfg.other_errors], [1, 2])
        self.assertIn('ok', cfg.entries)
        self.assertNotIn('dup', cfg.entries)
        self.assertEqual(cfg.errors['dup'][0], 5)
        self.assertIn('already defined on line 4', cfg.errors['dup'][1])

    def test_other_lines_keep_working(self):
        cfg = gw.parse_hosts('broken root@h\nfine root@h key=k hostkey=pin\n')
        self.assertIn('fine', cfg.entries)
        self.assertIn('broken', cfg.errors)


class TestAgentId(unittest.TestCase):
    def test_matches_the_script(self):
        name = 'ac-some-project-with-a-long-name-0123abcd'
        expected = hashlib.sha256(name.encode()).hexdigest()[:16]
        self.assertEqual(gw.agent_id(name), expected)
        out = subprocess.run(['sh', '-c', 'printf %s "$1" | sha256sum | cut -c1-16', '_', name],
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(gw.agent_id(name), out)
        self.assertRegex(gw.agent_id('x'), r'^[0-9a-f]{16}$')


class TestImportHostKeys(unittest.TestCase):
    def test_bad_line_is_a_refusal(self):
        good = 'ssh-ed25519 ' + gw.asyncssh.generate_private_key('ssh-ed25519') \
            .export_public_key().decode().split()[1]
        self.assertEqual(len(gw.import_host_keys([good], 'x {}')), 1)
        with self.assertRaises(gw.Refusal) as cm:
            gw.import_host_keys([good, 'ssh-ed25519 AAAAC3NzaC1lZDI1'], 'bad key ({}); fix it')
        self.assertTrue(str(cm.exception).startswith('bad key (ssh-ed25519: '))
        self.assertTrue(str(cm.exception).endswith('); fix it'))


class TestSshConfig(unittest.TestCase):
    HOSTS = gw.parse_hosts(
        'xcp1 root@192.168.1.50 key=k hostkey=accept-new\n'
        'vm1 root@10.0.0.9:2201 key=k hostkey=warn\n'
        'vm2 root@10.0.0.9:2202 key=k hostkey=warn\n'
        'xcp1-admin admin@192.168.1.50 key=k hostkey=pin\n'
        'six root@[fd00::50] key=k hostkey=off\n')

    def test_single_host_matches_design(self):
        text = gw.ssh_config_text(['xcp1'], self.HOSTS)
        expected = (
            '# Generated by agentcubicle. These hosts are reached through the\n'
            '# agentcubicle SSH gateway, which holds the keys; there is no key in\n'
            '# this container, and none should be created. Hosts not listed here\n'
            '# are not available.\n'
            '\n'
            'Host xcp1 192.168.1.50\n'
            '    User root\n'
            '    Port 22\n'
            '    HostKeyAlias xcp1\n'
            '''    ProxyCommand sh -c '[ "$1" = 22 ] || { echo "agentcubicle: xcp1 is reached on port 22 '''
            '''through the SSH gateway; another port cannot be chosen" >&2; exit 1; }; nc -U '''
            '''/run/ac-ssh/xcp1.sock || { echo "agentcubicle: the SSH gateway is not reachable; ask the '''
            '''user to run agentcubicle gateway status" >&2; exit 1; }' _ %p\n'''
            '    UserKnownHostsFile /run/ac-ssh/known_hosts\n')
        self.assertEqual(text, expected)

    def test_address_alias_only_when_unique(self):
        text = gw.ssh_config_text(['vm1', 'vm2', 'six'], self.HOSTS)
        self.assertIn('Host vm1\n', text)
        self.assertIn('Host vm2\n', text)
        self.assertNotIn('10.0.0.9', text)
        self.assertIn('Host six fd00::50\n', text)
        self.assertIn('    Port 2201\n', text)
        self.assertIn('[ "$1" = 2202 ]', text)
        text = gw.ssh_config_text(['xcp1', 'xcp1-admin'], self.HOSTS)
        self.assertIn('Host xcp1\n', text)
        self.assertIn('Host xcp1-admin\n    User admin\n', text)
        # Unique among the hosts granted to this agent, not in the whole config.
        self.assertIn('Host vm1 10.0.0.9\n', gw.ssh_config_text(['vm1'], self.HOSTS))

    def test_address_that_is_a_host_name_is_not_a_pattern(self):
        hosts = gw.parse_hosts(
            'web root@db key=k hostkey=accept-new\n'
            'db admin@10.0.0.2 key=k2 hostkey=accept-new\n')
        text = gw.ssh_config_text(['web', 'db'], hosts)
        self.assertIn('Host web\n', text)
        self.assertIn('Host db 10.0.0.2\n', text)
        # Not granted, but still a host name: ssh db must not reach web.
        self.assertIn('Host web\n', gw.ssh_config_text(['web'], hosts))
        # Nor the name of a granted host gone from the config.
        self.assertIn('Host web\n', gw.ssh_config_text(['web', 'db'], gw.parse_hosts(
            'web root@db key=k hostkey=accept-new\n')))

    def test_removed_host_keeps_an_entry(self):
        text = gw.ssh_config_text(['gone'], self.HOSTS)
        self.assertIn('Host gone\n    HostKeyAlias gone\n', text)
        self.assertIn("ProxyCommand sh -c 'nc -U /run/ac-ssh/gone.sock ||", text)
        self.assertNotIn('    User ', text.split('Host gone', 1)[1])

    def test_parses_with_openssh(self):
        """ssh -G reads the file and sees the ProxyCommand (skipped without ssh)."""
        try:
            subprocess.run(['ssh', '-V'], capture_output=True, check=True)
        except (OSError, subprocess.CalledProcessError):
            self.skipTest('no ssh client')
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'config')
            with open(path, 'w') as f:
                f.write(gw.ssh_config_text(['xcp1', 'vm1', 'vm2'], self.HOSTS))
            out = subprocess.run(['ssh', '-F', path, '-G', '192.168.1.50'], capture_output=True, text=True,
                                 check=True).stdout
            self.assertIn('hostkeyalias xcp1', out)
            self.assertIn('/run/ac-ssh/xcp1.sock', out)
            out = subprocess.run(['ssh', '-F', path, '-G', 'vm2'], capture_output=True, text=True,
                                 check=True).stdout
            self.assertIn('port 2202', out)

    def test_known_hosts(self):
        self.assertEqual(gw.known_hosts_text(['a', 'b'], 'ssh-ed25519 AAAA'),
                         'a ssh-ed25519 AAAA\nb ssh-ed25519 AAAA\n')
        parsed = gw.parse_known_hosts('# c\nxcp1 ssh-ed25519 AAAA c\n@cert-authority * ssh-rsa B\n'
                                      '|1|abc ssh-rsa C\na,b ssh-rsa D\nshort\n')
        self.assertEqual(parsed, {'xcp1': ['ssh-ed25519 AAAA'], 'a': ['ssh-rsa D'], 'b': ['ssh-rsa D']})
        self.assertEqual(gw.format_known_hosts({'b': ['k2'], 'a': ['k1']}), 'a k1\nb k2\n')


class TestAuditLog(unittest.TestCase):
    NOW = datetime.datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=datetime.timezone.utc)

    def test_one_line_and_escaping(self):
        line = gw.audit_record('exec', 'ac-a', 'xcp1', now=self.NOW,
                               command='true\n{"event": "forged", "container": "ac-b"}')
        self.assertTrue(line.endswith('\n'))
        self.assertEqual(line.count('\n'), 1)
        rec = json.loads(line)
        self.assertEqual(rec['time'], '2026-01-02T03:04:05.678Z')
        self.assertEqual((rec['event'], rec['container'], rec['host']), ('exec', 'ac-a', 'xcp1'))
        self.assertEqual(rec['command'], 'true\n{"event": "forged", "container": "ac-b"}')
        self.assertNotIn('command_truncated', rec)

    def test_truncation(self):
        cmd = 'x' * 5000
        rec = json.loads(gw.audit_record('exec', 'c', 'h', now=self.NOW, command=cmd))
        self.assertEqual(len(rec['command']), 4096)
        self.assertEqual(rec['command_length'], 5000)
        self.assertTrue(rec['command_truncated'])
        # Cut on a character boundary.
        rec = json.loads(gw.audit_record('exec', 'c', 'h', now=self.NOW, command='é' * 3000))
        self.assertEqual(rec['command'], 'é' * 2048)
        self.assertEqual(rec['command_length'], 6000)

    def test_rotation(self):
        with tempfile.TemporaryDirectory() as d:
            old = gw.LOG_MAX_BYTES
            gw.LOG_MAX_BYTES = 1000
            try:
                log = gw.AuditLog(os.path.join(d, 'gateway.log'))
                for i in range(30):
                    log.write('exec', 'c', 'h', command=f'cmd {i}' + 'y' * 50)
                log.close()
            finally:
                gw.LOG_MAX_BYTES = old
            self.assertTrue(os.path.exists(os.path.join(d, 'gateway.log.1')))
            self.assertFalse(os.path.exists(os.path.join(d, 'gateway.log.2')))
            self.assertLess(os.path.getsize(os.path.join(d, 'gateway.log')), 1200)
            with open(os.path.join(d, 'gateway.log')) as f:
                last = [json.loads(line) for line in f][-1]
            self.assertTrue(last['command'].startswith('cmd 29'))


class TestLocks(unittest.TestCase):
    def test_lock_is_free(self):
        import fcntl
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'x.lock')
            self.assertTrue(gw.lock_is_free(path))
            with open(path) as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                self.assertFalse(gw.lock_is_free(path))
            self.assertTrue(gw.lock_is_free(path))
            self.assertTrue(os.path.exists(path))


if __name__ == '__main__':
    unittest.main()
