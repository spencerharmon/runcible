"""boot_scripts module + EdgeOS post-config.d provider.

The fake device runs every command the provider sends through a REAL bash
(coreutils base64/sha256sum/stat/install) against a temp directory standing in
for ``/config/scripts/post-config.d``, with a ``sudo`` shim that drops ``-n``.
So escaping, chunked base64 transfer, atomic install, mode and hashing are
exercised for real, not asserted as strings.
"""
import os
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import pytest

from runcible.core.errors import RuncibleClientExecutionError, RuncibleValidationError
from runcible.core.need import Need, NeedOperation as Op
from runcible.modules.boot_scripts import BootScripts, sha256_hex
from runcible.providers.edgeos.boot_scripts import (EdgeOSBootScriptsProvider, list_command, parse_listing)

SUDO_SHIM = '#!/bin/sh\nif [ "$1" = "-n" ]; then shift; fi\nexec "$@"\n'


class FakeEdgeOS(object):
    """Op/configure-mode device whose shell commands run in a real bash."""

    def __init__(self, root):
        self.root = root
        self.script_dir = os.path.join(root, 'config', 'scripts', 'post-config.d')
        self.staging = os.path.join(root, 'stage')
        self.runlog = os.path.join(root, 'runlog')
        os.makedirs(self.staging)
        bindir = os.path.join(root, 'bin')
        os.makedirs(bindir)
        shim = os.path.join(bindir, 'sudo')
        with open(shim, 'w') as handle:
            handle.write(SUDO_SHIM)
        os.chmod(shim, 0o755)
        self.env = dict(os.environ, PATH=f"{bindir}:{os.environ.get('PATH', '')}", RUNLOG=self.runlog)
        self.configure = False
        self.commands = []
        self.configure_shell_commands = []
        self.providers = []
        self._kv = {}
        self.name = 'router'

    def __str__(self):
        return self.name

    def store(self, key, value):
        self._kv[key] = value

    def retrieve(self, key):
        return self._kv[key]

    def send_command(self, command, memoize=False):
        # A real Vyatta console line: one line, no inline-help '?', no history '!'.
        assert '\n' not in command and '\r' not in command, command
        assert '?' not in command and '!' not in command, command
        assert len(command) < 4096, len(command)
        self.commands.append(command)
        if command == 'configure':
            self.configure = True
            return ''
        if command in ('commit', 'save'):
            return ''
        if command == 'exit':
            self.configure = False
            return ''
        if command == 'show configuration commands':
            return ''
        if self.configure:
            # vbash configure mode reports no exit status for shell commands.
            self.configure_shell_commands.append(command)
        result = subprocess.run(['bash', '--noprofile', '--norc', '-c', command], env=self.env,
                                cwd=self.root, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuncibleClientExecutionError(msg=f"exit status {result.returncode}: {result.stdout}"
                                                   f"{result.stderr}", command=command, system=self.name)
        return result.stdout

    # helpers for assertions
    def path(self, name):
        return os.path.join(self.script_dir, name)

    def put(self, name, data, mode=0o755):
        os.makedirs(self.script_dir, exist_ok=True)
        with open(self.path(name), 'wb') as handle:
            handle.write(data)
        os.chmod(self.path(name), mode)

    def read(self, name):
        with open(self.path(name), 'rb') as handle:
            return handle.read()

    def mode(self, name):
        return stat.S_IMODE(os.stat(self.path(name)).st_mode)

    def runs(self):
        if not os.path.exists(self.runlog):
            return []
        with open(self.runlog) as handle:
            return handle.read().split()


def make_provider(device, doc):
    provider = EdgeOSBootScriptsProvider(device, doc)
    provider.script_dir = device.script_dir
    provider.staging_dir = device.staging
    device.providers = [provider]
    return provider


def plan(device, doc):
    provider = make_provider(device, doc)
    provider.load_module_cstate()
    provider.determine_needs()
    return provider


def execute(device, provider):
    """The EdgeOS driver's execute lifecycle for this provider."""
    device.send_command('configure')
    provider.fix_needs()
    device.send_command('commit')
    device.send_command('save')
    device.send_command('exit')
    provider.post_commit_tasks()
    assert provider.needed_actions == []


def converge(device, doc):
    """plan -> execute -> plan; returns (first-plan needs, second-plan needs)."""
    provider = plan(device, doc)
    first = list(provider.needed_actions)
    execute(device, provider)
    return first, plan(device, doc).needed_actions


def runner_script(tag):
    return f'#!/bin/sh\necho {tag} >> "$RUNLOG"\n'


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.device = FakeEdgeOS(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def assertNoStaging(self):
        self.assertEqual([f for f in os.listdir(self.device.staging) if f.startswith('.runcible')], [])
        if os.path.isdir(self.device.script_dir):
            self.assertEqual([f for f in os.listdir(self.device.script_dir) if f.startswith('.runcible')], [])


class TestInstall(Base):

    def test_missing_file_is_installed_and_second_plan_is_empty(self):
        content = '#!/bin/sh\nip6tables -t raw -A PREROUTING -m rt --rt-type 0 -j DROP\n'
        doc = {'scripts': [{'name': 'ipv6-hardening.sh', 'content': content}]}
        first, second = converge(self.device, doc)
        self.assertEqual([(n.operation, n.value['name']) for n in first], [(Op.ADD, 'ipv6-hardening.sh')])
        self.assertEqual(first[0].value['sha256'], sha256_hex(content.encode()))
        self.assertEqual(self.device.read('ipv6-hardening.sh'), content.encode())
        self.assertEqual(self.device.mode('ipv6-hardening.sh'), 0o755)
        self.assertEqual(second, [])
        self.assertNoStaging()
        # nothing is sent as a shell command inside configure mode
        self.assertEqual(self.device.configure_shell_commands, [])
        # run_on_apply defaults to false
        self.assertEqual(self.device.runs(), [])

    def test_changed_file_is_replaced(self):
        self.device.put('cve.sh', b'#!/bin/sh\necho old\n')
        new = '#!/bin/sh\necho new\n'
        first, second = converge(self.device, {'scripts': [{'name': 'cve.sh', 'content': new}]})
        self.assertEqual([(n.operation, n.value['name']) for n in first], [(Op.SET, 'cve.sh')])
        self.assertIn('sha256', first[0].value)
        self.assertEqual(self.device.read('cve.sh'), new.encode())
        self.assertEqual(second, [])
        self.assertNoStaging()

    def test_identical_file_produces_no_needs_and_no_writes(self):
        content = '#!/bin/sh\necho same\n'
        self.device.put('same.sh', content.encode())
        provider = plan(self.device, {'scripts': [{'name': 'same.sh', 'content': content}]})
        self.assertEqual(provider.needed_actions, [])
        before = os.stat(self.device.path('same.sh')).st_ino
        execute(self.device, provider)
        self.assertEqual(os.stat(self.device.path('same.sh')).st_ino, before)
        # only the cstate listing ran against the device shell
        shell = [c for c in self.device.commands if c not in ('configure', 'commit', 'save', 'exit')]
        self.assertEqual(shell, [list_command(self.device.script_dir)])

    def test_mode_drift_is_fixed_without_rewrite_or_rerun(self):
        content = runner_script('drift')
        self.device.put('drift.sh', content.encode(), mode=0o644)
        doc = {'scripts': [{'name': 'drift.sh', 'content': content, 'mode': '0755', 'run_on_apply': True}]}
        first, second = converge(self.device, doc)
        self.assertEqual([(n.operation, n.value) for n in first],
                         [(Op.SET, {'name': 'drift.sh', 'mode': '0755'})])
        self.assertEqual(self.device.mode('drift.sh'), 0o755)
        self.assertEqual(self.device.read('drift.sh'), content.encode())
        self.assertEqual(self.device.runs(), [])
        self.assertEqual(second, [])

    def test_non_default_mode(self):
        doc = {'scripts': [{'name': 'lib.sh', 'content': 'f() { :; }\n', 'mode': '640'}]}
        first, second = converge(self.device, doc)
        self.assertEqual(self.device.mode('lib.sh'), 0o640)
        self.assertEqual(second, [])

    def test_directory_is_created_when_missing(self):
        self.assertFalse(os.path.exists(self.device.script_dir))
        provider = plan(self.device, {'scripts': [{'name': 'a.sh', 'content': 'x\n'}]})
        self.assertEqual(provider.cstate.scripts, [])
        execute(self.device, provider)
        self.assertEqual(self.device.read('a.sh'), b'x\n')


class TestRunOnApply(Base):

    def test_runs_once_after_install_and_not_on_idempotent_rerun(self):
        doc = {'scripts': [{'name': 'b.sh', 'content': runner_script('B'), 'run_on_apply': True},
                           {'name': 'a.sh', 'content': runner_script('A'), 'run_on_apply': True},
                           {'name': 'quiet.sh', 'content': runner_script('Q')}]}
        first, second = converge(self.device, doc)
        # declared order, quiet.sh not executed
        self.assertEqual(self.device.runs(), ['B', 'A'])
        self.assertEqual(second, [])
        # a further execute of the empty plan does not run anything again
        execute(self.device, plan(self.device, doc))
        self.assertEqual(self.device.runs(), ['B', 'A'])

    def test_reruns_when_content_changes(self):
        doc = {'scripts': [{'name': 'a.sh', 'content': runner_script('v1'), 'run_on_apply': True}]}
        converge(self.device, doc)
        doc = {'scripts': [{'name': 'a.sh', 'content': runner_script('v2'), 'run_on_apply': True}]}
        _, second = converge(self.device, doc)
        self.assertEqual(self.device.runs(), ['v1', 'v2'])
        self.assertEqual(second, [])

    def test_failing_script_raises(self):
        doc = {'scripts': [{'name': 'bad.sh', 'content': '#!/bin/sh\nexit 3\n', 'run_on_apply': True}]}
        provider = plan(self.device, doc)
        with self.assertRaises(RuncibleClientExecutionError):
            execute(self.device, provider)
        self.assertNotEqual(provider.needed_actions, [])


class TestHostileContent(Base):

    def test_quotes_dollars_newlines_roundtrip_byte_exact(self):
        pwned = os.path.join(self.device.root, 'PWNED')
        content = (
            "#!/bin/sh\n"
            "# it's \"quoted\" 'single' `backtick` $(touch " + pwned + ") ${HOME} $$ $? \\n \\\n"
            "echo 'a'\"b\"'c' ; exit 0 && rm -rf / || true ! ?\n"
            "cat <<'EOF'\nEOF\n$(printf %s x)\n\n\n"
            "unicode: \u00e9\u4e2d\u2603 tab\tend"   # no trailing newline
        )
        doc = {'scripts': [{'name': 'evil.sh', 'content': content}]}
        first, second = converge(self.device, doc)
        self.assertEqual(self.device.read('evil.sh'), content.encode('utf-8'))
        self.assertFalse(os.path.exists(pwned))
        self.assertEqual(second, [])
        # no fragment of the raw content was ever put on a command line
        for command in self.device.commands:
            self.assertNotIn('touch ' + pwned, command)
            self.assertNotIn('rm -rf /', command)

    def test_large_content_is_sent_in_chunks(self):
        data = bytes(range(256)) * 40  # 10 KiB, every byte value, not valid UTF-8 text
        src = os.path.join(self.device.root, 'blob.bin')
        with open(src, 'wb') as handle:
            handle.write(data)
        first, second = converge(self.device, {'scripts': [{'name': 'blob', 'source': src, 'mode': '0600'}]})
        self.assertEqual(self.device.read('blob'), data)
        self.assertEqual(self.device.mode('blob'), 0o600)
        self.assertGreater(sum(1 for c in self.device.commands if c.startswith("printf '%s'")), 10)
        self.assertEqual(second, [])
        self.assertNoStaging()


class TestOwnership(Base):

    def test_undeclared_files_untouched_and_absent_deleted(self):
        self.device.put('other-tool.sh', b'#!/bin/sh\nkeep\n', mode=0o700)
        self.device.put('legacy.sh', b'#!/bin/sh\nold\n')
        doc = {'scripts': [{'name': 'new.sh', 'content': 'n\n'},
                           {'name': 'legacy.sh', 'absent': True},
                           {'name': 'never-existed.sh', 'absent': True}]}
        first, second = converge(self.device, doc)
        self.assertEqual(sorted((n.operation.name, n.value['name']) for n in first),
                         [('ADD', 'new.sh'), ('DELETE', 'legacy.sh')])
        self.assertFalse(os.path.exists(self.device.path('legacy.sh')))
        self.assertEqual(self.device.read('other-tool.sh'), b'#!/bin/sh\nkeep\n')
        self.assertEqual(self.device.mode('other-tool.sh'), 0o700)
        self.assertEqual(sorted(os.listdir(self.device.script_dir)), ['new.sh', 'other-tool.sh'])
        self.assertEqual(second, [])

    def test_empty_document_has_no_needs(self):
        self.device.put('other.sh', b'x')
        self.assertEqual(plan(self.device, {}).needed_actions, [])
        self.assertEqual(plan(self.device, {'scripts': []}).needed_actions, [])


class TestVerificationAndCstate(Base):

    def test_write_that_does_not_land_fails_and_keeps_need(self):
        provider = plan(self.device, {'scripts': [{'name': 'a.sh', 'content': 'x\n'}]})
        with mock.patch.object(EdgeOSBootScriptsProvider, '_write', lambda self, name, data, mode: None):
            with self.assertRaises(RuncibleClientExecutionError):
                provider.post_commit_tasks()
        self.assertEqual(len(provider.needed_actions), 1)

    def test_cstate_reports_hash_and_mode(self):
        self.device.put('a.sh', b'abc', mode=0o750)
        files = parse_listing(self.device.send_command(list_command(self.device.script_dir)))
        self.assertEqual(files, [{'name': 'a.sh', 'sha256': sha256_hex(b'abc'), 'mode': '0750'}])

    def test_parse_listing_ignores_noise(self):
        out = "Welcome\nBOOTSCRIPT ok.sh " + 'a' * 64 + " 755\nBOOTSCRIPT ../x " + 'b' * 64 + " 755\n"
        self.assertEqual(parse_listing(out), [{'name': 'ok.sh', 'sha256': 'a' * 64, 'mode': '0755'}])

    def test_adhoc_changes_are_refused(self):
        provider = make_provider(self.device, {})
        with self.assertRaises(Exception):
            provider.adhoc_need(Need(None, 'scripts', Op.SET, value={'name': 'a.sh', 'mode': '0755'}))


class TestModuleValidation(unittest.TestCase):

    def test_source_file_is_read_as_bytes(self):
        with tempfile.NamedTemporaryFile('wb', delete=False) as handle:
            handle.write(b'#!/bin/sh\r\n')
        try:
            module = BootScripts({'scripts': [{'name': 's.sh', 'source': handle.name}]})
            self.assertEqual(module.scripts[0]['data'], b'#!/bin/sh\r\n')
            self.assertEqual(module.scripts[0]['mode'], '0755')
        finally:
            os.unlink(handle.name)

    def test_sha256_pin(self):
        digest = sha256_hex(b'x\n')
        BootScripts({'scripts': [{'name': 'a', 'content': 'x\n', 'sha256': digest}]})
        with self.assertRaises(RuncibleValidationError):
            BootScripts({'scripts': [{'name': 'a', 'content': 'y\n', 'sha256': digest}]})

    def test_invalid_documents(self):
        bad = [
            {'name': 'a', 'content': 'x', 'mode': 493},           # unquoted YAML 0755 -> int
            {'name': 'a', 'content': 'x', 'mode': '0999'},
            {'name': 'a', 'content': 'x', 'source': '/etc/hosts'},
            {'name': 'a'},
            {'name': '../escape', 'content': 'x'},
            {'name': '.hidden', 'content': 'x'},
            {'name': 'a b', 'content': 'x'},
            {'name': 'a', 'content': 'x', 'mode': '0644', 'run_on_apply': True},
            {'name': 'a', 'absent': True, 'content': 'x'},
            {'name': 'a', 'content': 'x', 'bogus': 1},
            {'name': 'a', 'source': '/nonexistent/runcible-test-file'},
        ]
        for entry in bad:
            with self.subTest(entry=entry), self.assertRaises(RuncibleValidationError):
                BootScripts({'scripts': [entry]})
        with self.assertRaises(RuncibleValidationError):
            BootScripts({'scripts': [{'name': 'a', 'content': 'x'}, {'name': 'a', 'absent': True}]})


class TestEdgeOSDriverIntegration(Base):
    """The provider through the real driver + Device engine (needs the runtime deps)."""

    def setUp(self):
        pytest.importorskip('paramiko')
        pytest.importorskip('colorama')
        super().setUp()

    def test_bound_in_driver(self):
        from runcible.drivers.edgeos import EdgeOSDriver
        self.assertIs(EdgeOSDriver.module_provider_map['boot_scripts'], EdgeOSBootScriptsProvider)

    def test_post_exec_runs_post_commit_after_exit(self):
        from runcible.drivers.edgeos import EdgeOSDriver
        device = mock.Mock()
        from runcible.providers.edgeos.config import EdgeOSConfigProvider
        plain = EdgeOSConfigProvider(device, {})
        boot = EdgeOSBootScriptsProvider(device, {})
        device.providers = [plain, boot]
        order = []
        device.send_command.side_effect = lambda c: order.append(c)
        with mock.patch.object(EdgeOSBootScriptsProvider, 'post_commit_tasks',
                               lambda self: order.append('post_commit')):
            EdgeOSDriver.post_exec_tasks(device)
        self.assertEqual(order, ['commit', 'save', 'exit', 'post_commit'])

    def test_device_plan_execute_plan_converges(self):
        from runcible.core.device import Device
        doc = {
            'meta': {'device': {'driver': 'edgeos', 'default_management_protocol': 'ssh',
                                'ssh': {'hostname': '192.0.2.1', 'username': 'admin'}}},
            'boot_scripts': {'scripts': [
                {'name': 'ipv6-hardening.sh', 'content': runner_script('hardened'), 'run_on_apply': True}]},
        }
        device = Device('router', doc)
        fake = self.device
        device.protocol = mock.Mock()
        device.protocol.run_command.side_effect = fake.send_command
        provider = device.providers[0]
        provider.script_dir = fake.script_dir
        provider.staging_dir = fake.staging
        device.plan()
        self.assertTrue(device.needs_changes)
        device.execute()
        device.needs_changes = False
        device.plan()
        self.assertFalse(device.needs_changes)
        self.assertEqual(fake.read('ipv6-hardening.sh'), runner_script('hardened').encode())
        self.assertEqual(fake.runs(), ['hardened'])
        self.assertEqual(fake.configure_shell_commands, [])


if __name__ == '__main__':
    unittest.main()
