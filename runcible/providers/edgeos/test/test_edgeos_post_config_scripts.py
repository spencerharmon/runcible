"""EdgeOS ``boot_scripts`` provider: /config/scripts/post-config.d management.

Most tests drive the provider against :class:`FakeScriptHost`, an in-memory
Linux userland that interprets exactly the commands an EdgeOS shell would run
(``sudo``, ``test``, ``find``, ``sha256sum``, ``install``, ``printf >>``,
``base64 -d >``, ``mkdir``, ``mv``, ``chmod``, ``rm`` and executing a script).
One test runs the generated commands through a REAL ``bash`` against a temp
directory, and one runs the full Device plan -> execute -> plan cycle over the
simulated vbash console (skipped where the driver's paramiko/colorama runtime
deps are not installed).
"""
import base64
import hashlib
import os
import shlex
import shutil
import stat
import subprocess
import unittest

import pytest
import yaml

from runcible.core.errors import RuncibleClientExecutionError, RuncibleValidationError
from runcible.core.need import Need, NeedOperation as Op
from runcible.modules.boot_scripts import BootScripts, parse_mode
from runcible.providers.edgeos.boot_scripts import EdgeOSBootScriptsProvider, POST_CONFIG_DIR, CHUNK

DIR = POST_CONFIG_DIR
TRICKY = "#!/bin/bash\n# it's \"quoted\" `backticked` $HOME ${PATH} $(id) \\ ! ; && | > < *\n" \
         "echo 'single' \"double\" $1\n\nprintf '%s\\n' \"$@\"\nexit 0\n"
CVE = "#!/bin/sh\n# example CVE mitigation (placeholder addresses only)\niptables -t raw -A PREROUTING -s 192.0.2.0/24 -j DROP\n"
HARDEN = "#!/bin/sh\nip6tables -t raw -A PREROUTING -s 2001:db8::/32 -j DROP\n"


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


class FakeScriptHost(object):
    """In-memory files + the handful of commands the provider emits."""

    def __init__(self, files=None, dir_exists=True):
        # path -> [bytes, mode]
        self.files = {path: [data.encode() if isinstance(data, str) else data, mode]
                      for path, (data, mode) in (files or {}).items()}
        self.dirs = {'/tmp', '/dev'} | ({DIR} if dir_exists else set())
        self.log = []          # every command line received (tokens joined)
        self.ran = []          # scripts executed
        self.fail = {}         # verb -> exit status to force
        self.run_status = 0

    def _parent_ok(self, path):
        return path.rsplit('/', 1)[0] in self.dirs

    def shell(self, tokens):
        tokens = list(tokens)
        self.log.append(' '.join(tokens))
        if tokens and tokens[0] == 'sudo':
            tokens = tokens[1:]
        verb = tokens[0]
        if verb in self.fail:
            return f"{verb}: forced failure", self.fail[verb]
        if verb == 'test' and tokens[1] == '-d':
            return '', 0 if tokens[2] in self.dirs else 1
        if verb == 'find':
            base = tokens[1]
            if base not in self.dirs:
                return f"find: '{base}': No such file or directory", 1
            assert tokens[2:] == ['-mindepth', '1', '-maxdepth', '1', '-type', 'f', '-printf', '%m %f\\n'], tokens
            out = [f"{mode:o} {p.rsplit('/', 1)[1]}" for p, (data, mode) in sorted(self.files.items())
                   if p.rsplit('/', 1)[0] == base]
            return '\n'.join(out), 0
        if verb == 'sha256sum':
            assert tokens[1] == '--'
            out, status = [], 0
            for p in tokens[2:]:
                if p in self.files:
                    out.append(f"{sha(self.files[p][0])}  {p}")
                else:
                    out.append(f"sha256sum: {p}: No such file or directory")
                    status = 1
            return '\n'.join(out), status
        if verb == 'install':
            args = tokens[1:]
            mode = None
            while args and args[0].startswith('-'):
                flag = args.pop(0)
                if flag == '-m':
                    mode = int(args.pop(0), 8)
                elif flag in ('-o', '-g'):
                    args.pop(0)
            src, dst = args
            if not self._parent_ok(dst):
                return f"install: cannot create '{dst}'", 1
            data = b'' if src == '/dev/null' else self.files[src][0]
            self.files[dst] = [data, mode if mode is not None else 0o755]
            return '', 0
        if verb == 'printf':
            assert tokens[1] == '%s' and tokens[3] == '>>', tokens
            dst = tokens[4]
            self.files[dst][0] += tokens[2].encode()
            return '', 0
        if verb == 'base64':
            assert tokens[1] == '-d' and tokens[3] == '>', tokens
            self.files[tokens[4]][0] = base64.b64decode(self.files[tokens[2]][0], validate=True)
            return '', 0
        if verb == 'mkdir':
            self.dirs.add(tokens[-1])
            return '', 0
        if verb == 'mv':
            src, dst = tokens[-2], tokens[-1]
            self.files[dst] = self.files.pop(src)
            return '', 0
        if verb == 'chmod':
            self.files[tokens[2]][1] = int(tokens[1], 8)
            return '', 0
        if verb == 'rm':
            for p in tokens[1:]:
                if not p.startswith('-'):
                    self.files.pop(p, None)
            return '', 0
        if verb in self.files:
            data, mode = self.files[verb]
            if not mode & 0o100:
                return f"{verb}: Permission denied", 126
            self.ran.append(verb)
            return f"ran {verb}", self.run_status
        return None


class FakeDevice(object):
    """Device stand-in: ``send_command`` behaves like a bash prompt (``cmd; echo marker``)."""

    name = 'router.example.com'

    def __init__(self, host):
        self.host = host
        self.commands = []

    def send_command(self, command, memoize=False):
        self.commands.append(command)
        out = []
        status = 0
        for part in command.split('; '):
            if part.startswith('echo '):
                out.append(part[5:].replace('${PIPESTATUS[0]}', str(status)))
                status = 0
                continue
            result = self.host.shell(shlex.split(part))
            if result is None:
                out.append(f"-vbash: {part.split()[0]}: command not found")
                status = 127
            else:
                text, status = result
                if text:
                    out.append(text)
        return '\n'.join(out)


def doc(*scripts, absent=None):
    d = {'scripts': list(scripts)}
    if absent is not None:
        d['absent'] = absent
    return d


def plan(host, dstate):
    provider = EdgeOSBootScriptsProvider(FakeDevice(host), dstate)
    provider.load_module_cstate()
    provider.determine_needs()
    return provider


def apply(host, dstate):
    """plan -> fix -> post-commit; returns (provider, needs that were planned)."""
    provider = plan(host, dstate)
    planned = list(provider.needed_actions)
    provider.fix_needs()
    provider.post_commit_tasks()
    assert provider.needed_actions == []
    return provider, planned


class TestBootScriptsModule(unittest.TestCase):

    def test_mode_must_be_quoted_octal(self):
        self.assertEqual(parse_mode('0755'), 0o755)
        self.assertEqual(parse_mode('644'), 0o644)
        self.assertEqual(parse_mode('0o700'), 0o700)
        for bad in (493, 755, '0789', 'rwx', '99999', True):
            with self.assertRaises(RuncibleValidationError):
                parse_mode(bad)

    def test_unquoted_yaml_mode_is_rejected(self):
        loaded = yaml.safe_load("scripts:\n  - {name: a.sh, content: x, mode: 0755}\n")
        with self.assertRaises(RuncibleValidationError):
            BootScripts(loaded)

    def test_names_are_single_safe_components(self):
        for bad in ('../etc/passwd', 'a/b', '.hidden', '-rf', 'a b', "a'b", 'a$b', ''):
            with self.assertRaises(RuncibleValidationError, msg=bad):
                BootScripts(doc({'name': bad, 'content': 'x'}))
        with self.assertRaises(RuncibleValidationError):
            BootScripts({'absent': ['../x']})

    def test_exactly_one_of_content_or_source(self):
        with self.assertRaises(RuncibleValidationError):
            BootScripts(doc({'name': 'a.sh'}))
        with self.assertRaises(RuncibleValidationError):
            BootScripts(doc({'name': 'a.sh', 'content': 'x', 'source': 'x'}))
        with self.assertRaises(RuncibleValidationError):
            BootScripts(doc({'name': 'a.sh', 'content': 'x', 'bogus': 1}))

    def test_duplicates_and_declared_and_absent_conflict(self):
        with self.assertRaises(RuncibleValidationError):
            BootScripts(doc({'name': 'a.sh', 'content': 'x'}, {'name': 'a.sh', 'content': 'y'}))
        with self.assertRaises(RuncibleValidationError):
            BootScripts(doc({'name': 'a.sh', 'content': 'x'}, absent=['a.sh']))

    def test_run_on_apply_requires_executable_mode(self):
        with self.assertRaises(RuncibleValidationError):
            BootScripts(doc({'name': 'a.sh', 'content': 'x', 'mode': '0644', 'run_on_apply': True}))

    def test_source_is_read_as_bytes(self):
        path = os.path.join(os.path.dirname(__file__), '..', '..', '..', '..', 'examples', 'edgeos_boot_scripts',
                            'files', 'ipv6-hardening.sh')
        module = BootScripts(doc({'name': 'ipv6-hardening.sh', 'source': path}))
        with open(path, 'rb') as handle:
            self.assertEqual(module.scripts[0].sha256, sha(handle.read()))
        with self.assertRaises(RuncibleValidationError):
            BootScripts(doc({'name': 'x.sh', 'source': '/nonexistent/runcible-test/x.sh'}))


class TestEdgeOSBootScriptsProvider(unittest.TestCase):

    def test_missing_file_installed_then_plan_empty(self):
        host = FakeScriptHost()
        dstate = doc({'name': 'ipv6-hardening.sh', 'content': HARDEN, 'mode': '0755'})
        provider, planned = apply(host, dstate)
        self.assertEqual([(n.module, n.attribute, n.operation) for n in planned],
                         [('ipv6-hardening.sh', 'scripts', Op.ADD)])
        self.assertEqual(host.files[f'{DIR}/ipv6-hardening.sh'], [HARDEN.encode(), 0o755])
        # staging files are gone and nothing else was left in the directory
        self.assertEqual(sorted(host.files), [f'{DIR}/ipv6-hardening.sh'])
        self.assertEqual(plan(host, dstate).needed_actions, [])

    def test_missing_directory_is_created(self):
        host = FakeScriptHost(dir_exists=False)
        dstate = doc({'name': 'a.sh', 'content': CVE})
        self.assertEqual(len(plan(host, dstate).needed_actions), 1)
        apply(host, dstate)
        self.assertIn(DIR, host.dirs)
        self.assertEqual(host.files[f'{DIR}/a.sh'][0], CVE.encode())
        self.assertEqual(plan(host, dstate).needed_actions, [])

    def test_changed_file_replaced_atomically(self):
        host = FakeScriptHost({f'{DIR}/a.sh': ('#!/bin/sh\necho old\n', 0o755)})
        dstate = doc({'name': 'a.sh', 'content': CVE})
        provider, planned = apply(host, dstate)
        self.assertEqual([n.operation for n in planned], [Op.SET])
        self.assertEqual(host.files[f'{DIR}/a.sh'], [CVE.encode(), 0o755])
        # written to a dot-file in the same directory then rename(2)d over the target
        staged = f'{DIR}/.a.sh.runcible-new'
        installs = [c for c in host.log if c.startswith('sudo install -o root -g root -m 0755')]
        self.assertEqual(len(installs), 1)
        self.assertTrue(installs[0].endswith(staged))
        self.assertIn(f'sudo mv -f {staged} {DIR}/a.sh', host.log)
        self.assertEqual(plan(host, dstate).needed_actions, [])

    def test_identical_file_is_untouched(self):
        host = FakeScriptHost({f'{DIR}/a.sh': (CVE, 0o755)})
        provider = plan(host, doc({'name': 'a.sh', 'content': CVE, 'run_on_apply': True}))
        self.assertEqual(provider.needed_actions, [])
        provider.fix_needs()
        provider.post_commit_tasks()
        writes = [c for c in host.log if c.split()[0:2] != ['sudo', 'test'] and 'find' not in c
                  and 'sha256sum' not in c]
        self.assertEqual(writes, [])
        self.assertEqual(host.ran, [])

    def test_mode_drift_fixed_with_chmod_only(self):
        host = FakeScriptHost({f'{DIR}/a.sh': (CVE, 0o644)})
        dstate = doc({'name': 'a.sh', 'content': CVE, 'mode': '0750', 'run_on_apply': True})
        provider, planned = apply(host, dstate)
        self.assertEqual([(n.operation, n.value) for n in planned], [(Op.SET, 'chmod 0644 -> 0750')])
        self.assertIn(f'sudo chmod 0750 {DIR}/a.sh', host.log)
        self.assertFalse(any(c.startswith('printf') for c in host.log))
        self.assertEqual(host.files[f'{DIR}/a.sh'], [CVE.encode(), 0o750])
        # content did not change, so the script is not re-run
        self.assertEqual(host.ran, [])
        self.assertEqual(plan(host, dstate).needed_actions, [])

    def test_run_on_apply_runs_once_after_install(self):
        host = FakeScriptHost()
        dstate = doc({'name': 'a.sh', 'content': CVE, 'run_on_apply': True},
                     {'name': 'b.sh', 'content': HARDEN, 'run_on_apply': False})
        provider = plan(host, dstate)
        provider.fix_needs()
        # nothing runs until the driver's post-commit hook
        self.assertEqual(host.ran, [])
        provider.post_commit_tasks()
        self.assertEqual(host.ran, [f'{DIR}/a.sh'])
        apply(host, dstate)
        self.assertEqual(host.ran, [f'{DIR}/a.sh'])

    def test_run_on_apply_failure_is_loud(self):
        host = FakeScriptHost()
        host.run_status = 3
        provider = plan(host, doc({'name': 'a.sh', 'content': CVE, 'run_on_apply': True}))
        provider.fix_needs()
        with self.assertRaises(RuncibleClientExecutionError):
            provider.post_commit_tasks()

    def test_content_with_quotes_dollars_newlines_round_trips(self):
        host = FakeScriptHost()
        data = TRICKY + "\x00\xff binary-ish tail\n" * 3
        dstate = doc({'name': 'tricky.sh', 'content': data})
        apply(host, dstate)
        self.assertEqual(host.files[f'{DIR}/tricky.sh'][0], data.encode('utf-8'))
        # no line sent to the device carries raw script text: only base64 chunks
        for command in FakeDevice(host).commands + host.log:
            self.assertNotIn('$HOME', command)
        for line in host.log:
            if line.startswith('printf'):
                chunk = shlex.split(line)[2]
                self.assertRegex(chunk, r'^[A-Za-z0-9+/=]+$')
        self.assertEqual(plan(host, dstate).needed_actions, [])

    def test_large_content_is_chunked(self):
        host = FakeScriptHost()
        data = '#!/bin/sh\n' + ''.join(f"echo line {i} $((i))\n" for i in range(400))
        apply(host, doc({'name': 'big.sh', 'content': data}))
        chunks = [c for c in host.log if c.startswith('printf')]
        self.assertEqual(len(chunks), -(-len(base64.b64encode(data.encode())) // CHUNK))
        self.assertTrue(all(len(shlex.split(c)[2]) <= CHUNK for c in chunks))
        self.assertEqual(host.files[f'{DIR}/big.sh'][0], data.encode())

    def test_undeclared_scripts_left_untouched(self):
        other = f'{DIR}/operator-local.sh'
        host = FakeScriptHost({other: ('#!/bin/sh\necho mine\n', 0o700),
                               f'{DIR}/old.sh': ('#!/bin/sh\n', 0o755)})
        dstate = doc({'name': 'a.sh', 'content': CVE}, absent=['old.sh', 'never-existed.sh'])
        provider, planned = apply(host, dstate)
        self.assertEqual(sorted((n.module, n.attribute, n.operation.name) for n in planned),
                         [('a.sh', 'scripts', 'ADD'), ('old.sh', 'absent', 'DELETE')])
        self.assertEqual(host.files[other], [b'#!/bin/sh\necho mine\n', 0o700])
        self.assertNotIn(f'{DIR}/old.sh', host.files)
        # the unmanaged file was never hashed, read or written
        self.assertFalse(any('operator-local.sh' in c for c in host.log))
        self.assertEqual(plan(host, dstate).needed_actions, [])

    def test_failed_write_step_aborts(self):
        host = FakeScriptHost()
        host.fail['mv'] = 1
        provider = plan(host, doc({'name': 'a.sh', 'content': CVE}))
        with self.assertRaises(RuncibleClientExecutionError):
            provider.fix_needs()
        self.assertNotIn(f'{DIR}/a.sh', host.files)
        # temp staging files were cleaned up even though the install failed
        self.assertFalse([p for p in host.files if p.startswith('/tmp/')])

    def test_post_install_verification_detects_corruption(self):
        host = FakeScriptHost()
        original = host.shell

        def corrupting(tokens):
            result = original(tokens)
            if tokens[:2] == ['sudo', 'mv']:
                host.files[tokens[-1]][0] += b'#tampered\n'
            return result
        host.shell = corrupting
        provider = plan(host, doc({'name': 'a.sh', 'content': CVE}))
        with self.assertRaises(RuncibleClientExecutionError):
            provider.fix_needs()

    def test_missing_status_marker_is_an_error(self):
        host = FakeScriptHost()
        device = FakeDevice(host)
        device.send_command = lambda command, memoize=False: 'garbage'
        provider = EdgeOSBootScriptsProvider(device, doc({'name': 'a.sh', 'content': CVE}))
        with self.assertRaises(RuncibleClientExecutionError):
            provider.load_module_cstate()

    def test_needs_render_without_script_content(self):
        provider = plan(FakeScriptHost(), doc({'name': 'a.sh', 'content': TRICKY}))
        rendered = [n.get_formatted_string() for n in provider.needed_actions]
        self.assertEqual(len(rendered), 1)
        self.assertTrue(rendered[0].startswith('a.sh.scripts.ADD: install mode 0755 sha256 '))
        self.assertNotIn('$HOME', rendered[0])

    def test_ad_hoc_need_object(self):
        # the provider understands needs built by hand (runcible ad-hoc commands)
        host = FakeScriptHost({f'{DIR}/old.sh': ('x', 0o755)})
        provider = EdgeOSBootScriptsProvider(FakeDevice(host), doc(absent=['old.sh']))
        provider.load_module_cstate()
        provider.adhoc_need(Need('old.sh', 'absent', Op.DELETE, value='remove'))
        self.assertNotIn(f'{DIR}/old.sh', host.files)


@pytest.mark.skipif(shutil.which('bash') is None, reason='bash not available')
def test_generated_commands_run_under_real_bash(tmp_path):
    """The exact command lines the provider emits are valid bash and do what they claim."""
    script_dir = tmp_path / 'post-config.d'
    stage = tmp_path / 'tmp'
    stage.mkdir()

    class LocalProvider(EdgeOSBootScriptsProvider):
        sudo = ''
    LocalProvider.script_dir = str(script_dir)
    LocalProvider.tmp_dir = str(stage)

    class BashDevice(object):
        name = 'local-bash'

        def send_command(self, command, memoize=False):
            done = subprocess.run(['bash', '--noprofile', '--norc', '-c', command],
                                  capture_output=True, text=True, timeout=30)
            return done.stdout + done.stderr

    marker = tmp_path / 'ran-marker'
    runner = f"#!/bin/sh\nprintf '%s' \"applied $0\" > {shlex.quote(str(marker))}\n"
    keep = script_dir / 'unmanaged.sh'
    dstate = doc({'name': 'tricky.sh', 'content': TRICKY, 'mode': '0640'},
                 {'name': 'runner.sh', 'content': runner, 'mode': '0750', 'run_on_apply': True},
                 absent=['old.sh'])

    def cycle():
        provider = LocalProvider(BashDevice(), dstate)
        provider.load_module_cstate()
        provider.determine_needs()
        planned = list(provider.needed_actions)
        provider.fix_needs()
        provider.post_commit_tasks()
        assert provider.needed_actions == []
        return planned

    planned = cycle()   # directory does not exist yet
    assert sorted(n.module for n in planned) == ['runner.sh', 'tricky.sh']
    assert (script_dir / 'tricky.sh').read_bytes() == TRICKY.encode()
    assert stat.S_IMODE((script_dir / 'tricky.sh').stat().st_mode) == 0o640
    assert stat.S_IMODE((script_dir / 'runner.sh').stat().st_mode) == 0o750
    assert marker.read_text() == f"applied {script_dir}/runner.sh"
    assert list(stage.iterdir()) == []

    # drift: content, mode, an absent file, plus an unmanaged file that must survive
    marker.unlink()
    (script_dir / 'tricky.sh').write_text('tampered')
    os.chmod(script_dir / 'runner.sh', 0o700)
    (script_dir / 'old.sh').write_text('#!/bin/sh\n')
    keep.write_text('#!/bin/sh\necho operator\n')
    os.chmod(keep, 0o711)
    planned = cycle()
    assert sorted((n.module, n.operation.name) for n in planned) == \
        [('old.sh', 'DELETE'), ('runner.sh', 'SET'), ('tricky.sh', 'SET')]
    assert (script_dir / 'tricky.sh').read_bytes() == TRICKY.encode()
    assert not (script_dir / 'old.sh').exists()
    assert not marker.exists()             # mode-only fix does not re-run
    assert keep.read_text() == '#!/bin/sh\necho operator\n'
    assert stat.S_IMODE(keep.stat().st_mode) == 0o711

    assert cycle() == []                  # idempotent: second plan is empty


def test_driver_binds_boot_scripts_and_runs_post_commit():
    pytest.importorskip('paramiko', reason='EdgeOS driver runtime deps (paramiko) not installed')
    pytest.importorskip('colorama', reason='EdgeOS driver runtime deps (colorama) not installed')
    from unittest import mock
    from runcible.drivers.edgeos import EdgeOSDriver
    assert EdgeOSDriver.module_provider_map['boot_scripts'] is EdgeOSBootScriptsProvider
    device = mock.Mock()
    hooked = mock.Mock()
    device.providers = [hooked, object()]
    EdgeOSDriver.post_exec_tasks(device)
    assert [c.args[0] for c in device.send_command.call_args_list] == ['commit', 'save', 'exit']
    hooked.post_commit_tasks.assert_called_once_with()


def test_end_to_end_over_simulated_console():
    """Device plan -> execute -> plan over the vbash console simulator converges."""
    pytest.importorskip('paramiko', reason='EdgeOS driver runtime deps (paramiko) not installed')
    pytest.importorskip('colorama', reason='EdgeOS driver runtime deps (colorama) not installed')
    from unittest import mock
    from runcible.core.device import Device
    from runcible.protocols.vyatta_shell import VyattaSerialProtocol
    from runcible.protocols.test.fake_vyatta import FakeVyatta

    host = FakeScriptHost({f'{DIR}/operator-local.sh': ('#!/bin/sh\n', 0o755),
                           f'{DIR}/old.sh': ('#!/bin/sh\n', 0o755)})
    fake = FakeVyatta(username='ubnt', password='ubnt', hostname='ubnt',
                      config=["set system host-name ubnt"], shell=host.shell)
    device_doc = {
        'meta': {'device': {'driver': 'edgeos', 'default_management_protocol': 'serial',
                            'serial': {'device': '/dev/ttyUSB0', 'username': 'ubnt', 'password': 'ubnt',
                                       'quiet': 0.05, 'timeout': 5}}},
        'boot_scripts': doc({'name': 'ipv6-hardening.sh', 'content': TRICKY, 'run_on_apply': True},
                            absent=['old.sh']),
    }
    with mock.patch.object(VyattaSerialProtocol, 'open_transport', lambda self: fake), \
            mock.patch.object(VyattaSerialProtocol, 'close_transport', lambda self: None):
        device = Device('router', device_doc)
        device.plan()
        assert device.needs_changes
        device.execute()
        device.needs_changes = False
        device.plan()
        remaining = [n for p in device.providers for n in p.needed_actions]
        device.disconnect()
    assert remaining == []
    assert host.files[f'{DIR}/ipv6-hardening.sh'] == [TRICKY.encode(), 0o755]
    assert f'{DIR}/old.sh' not in host.files
    assert f'{DIR}/operator-local.sh' in host.files
    assert host.ran == [f'{DIR}/ipv6-hardening.sh']
    # the script ran after the configuration was committed and configure mode was left
    run_index = fake.commands.index(next(c for c in fake.commands if c.startswith(f'sudo {DIR}/ipv6')))
    assert fake.commands.index('commit') < run_index
    assert fake.commands.index('exit') < run_index
    assert fake.state == 'login'


def test_example_document_loads():
    root = os.path.join(os.path.dirname(__file__), '..', '..', '..', '..', 'examples', 'edgeos_boot_scripts')
    with open(os.path.join(root, 'router.yaml')) as handle:
        document = yaml.safe_load(handle)
    cwd = os.getcwd()
    try:
        os.chdir(root)
        module = BootScripts(document['router']['boot_scripts'])
    finally:
        os.chdir(cwd)
    assert [s.name for s in module.scripts] == ['ipv6-hardening.sh']
    assert module.scripts[0].run_on_apply is True
