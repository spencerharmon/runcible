"""Tests for the EdgeOS ``boot_scripts`` provider (/config/scripts/post-config.d).

The fake device EXECUTES every command the provider emits with a real ``bash``
against a private temp tree (the provider's directories are re-pointed there and
``sudo`` is a pass-through shim on PATH). That exercises the actual quoting,
base64 transfer, atomic install and sha256/mode state parsing -- not a mock's
idea of them. Like the real Vyatta session, exit statuses are ignored while in
configure mode and raise in operational mode.
"""
import os
import stat
import subprocess
import tempfile
import unittest

from runcible.core.errors import RuncibleClientExecutionError, RuncibleValidationError
from runcible.core.need import NeedOperation as Op
from runcible.modules.boot_scripts import (BootScripts, BootScriptAction, BootScriptsResources,
                                           FILES_ROOT_ENV, sha256_hex)
from runcible.providers.edgeos.boot_scripts import (EdgeOSBootScriptsProvider, POST_COMMIT_KEY,
                                                    run_post_commit)


class FakeEdgeOS(object):
    name = 'fake-edgeos'

    def __init__(self, root):
        self.root = root
        self.commands = []
        self.in_configure = False
        self._kv = {}
        shim_dir = os.path.join(root, 'shim')
        os.makedirs(shim_dir)
        sudo = os.path.join(shim_dir, 'sudo')
        with open(sudo, 'w') as handle:
            handle.write('#!/bin/sh\nexec "$@"\n')
        os.chmod(sudo, 0o755)
        self.env = dict(os.environ, PATH=shim_dir + os.pathsep + os.environ.get('PATH', ''))

    def store(self, key, value):
        self._kv[key] = value

    def retrieve(self, key):
        return self._kv[key]

    def send_command(self, command, memoize=False):
        self.commands.append(command)
        if command == 'configure':
            self.in_configure = True
            return ''
        if command in ('commit', 'save'):
            return ''
        if command == 'exit':
            self.in_configure = False
            return ''
        result = subprocess.run(['bash', '-c', command], cwd=self.root, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = result.stdout.decode('utf-8', errors='replace')
        if result.returncode != 0 and not self.in_configure:
            raise RuncibleClientExecutionError(msg=f"exit status {result.returncode}: {output}",
                                               command=command, system=self.name)
        return output


class BootScriptsTestBase(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.scripts_dir = os.path.join(self.root, 'config', 'scripts', 'post-config.d')
        self.staging_dir = os.path.join(self.root, 'config', 'scripts')
        self.tmp_dir = os.path.join(self.root, 'tmp')
        os.makedirs(self.scripts_dir)
        os.makedirs(self.tmp_dir)
        self.device = FakeEdgeOS(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def provider(self, scripts):
        prov = EdgeOSBootScriptsProvider(self.device, {'scripts': scripts})
        prov.scripts_dir = self.scripts_dir
        prov.staging_dir = self.staging_dir
        prov.tmp_dir = self.tmp_dir
        return prov

    def put(self, name, data, mode):
        path = os.path.join(self.scripts_dir, name)
        with open(path, 'wb') as handle:
            handle.write(data)
        os.chmod(path, mode)
        return path

    def read(self, name):
        with open(os.path.join(self.scripts_dir, name), 'rb') as handle:
            return handle.read()

    def mode(self, name):
        return stat.S_IMODE(os.stat(os.path.join(self.scripts_dir, name)).st_mode)

    def plan(self, scripts):
        prov = self.provider(scripts)
        prov.load_module_cstate()
        prov.determine_needs()
        return prov

    def apply(self, scripts):
        """plan + execute the way Device/EdgeOSDriver do; returns the planned provider."""
        prov = self.plan(scripts)
        if prov.needed_actions:
            self.device.send_command('configure')
            prov.fix_needs()
            self.device.send_command('commit')
            self.device.send_command('save')
            self.device.send_command('exit')
            run_post_commit(self.device)
        self.assertEqual(prov.needed_actions, [], "every planned need must be completed")
        return prov

    def assert_idempotent(self, scripts):
        second = self.plan(scripts)
        self.assertEqual(second.needed_actions, [], "second plan after apply must be empty")

    def assert_no_leftovers(self):
        self.assertEqual(os.listdir(self.tmp_dir), [], "base64/raw scratch files must be removed")
        hidden = [f for f in os.listdir(self.staging_dir) if f.startswith('.runcible-')]
        self.assertEqual(hidden, [], "staged temp files must be renamed or removed")


class TestMissingChangedIdentical(BootScriptsTestBase):

    def test_missing_file_is_written_with_bytes_and_mode(self):
        content = "#!/bin/sh\nip6tables -t raw -A PREROUTING -m rt --rt-type 0 -j DROP\n"
        scripts = [{'name': 'ipv6-hardening.sh', 'content': content, 'mode': '0755'}]
        prov = self.plan(scripts)
        self.assertEqual(len(prov.needed_actions), 1)
        need = prov.needed_actions[0]
        self.assertEqual((need.module, need.attribute, need.operation, need.value),
                         ('ipv6-hardening.sh', BootScriptsResources.SCRIPTS, Op.SET, BootScriptAction.WRITE))
        self.apply(scripts)
        self.assertEqual(self.read('ipv6-hardening.sh'), content.encode())
        self.assertEqual(self.mode('ipv6-hardening.sh'), 0o755)
        self.assert_no_leftovers()
        self.assert_idempotent(scripts)

    def test_changed_file_is_replaced(self):
        self.put('ipv6-hardening.sh', b"#!/bin/sh\necho old\n", 0o755)
        scripts = [{'name': 'ipv6-hardening.sh', 'content': "#!/bin/sh\necho new\n"}]
        prov = self.plan(scripts)
        self.assertEqual([n.value for n in prov.needed_actions], [BootScriptAction.WRITE])
        self.apply(scripts)
        self.assertEqual(self.read('ipv6-hardening.sh'), b"#!/bin/sh\necho new\n")
        self.assertEqual(self.mode('ipv6-hardening.sh'), 0o755)
        self.assert_no_leftovers()
        self.assert_idempotent(scripts)

    def test_identical_file_plans_nothing_and_sends_no_writes(self):
        data = b"#!/bin/sh\necho same\n"
        self.put('same.sh', data, 0o755)
        prov = self.plan([{'name': 'same.sh', 'content': data.decode(), 'mode': '0755'}])
        self.assertEqual(prov.needed_actions, [])
        before = list(self.device.commands)
        prov.fix_needs()
        self.assertEqual(self.device.commands, before)

    def test_cstate_reports_hash_and_mode(self):
        data = b"#!/bin/sh\n"
        self.put('a.sh', data, 0o700)
        prov = self.provider([{'name': 'a.sh', 'content': 'x'}, {'name': 'b.sh', 'content': 'y'}])
        cstate = prov.get_cstate()
        self.assertEqual(cstate.scripts, [{'name': 'a.sh', 'absent': False,
                                           'sha256': sha256_hex(data), 'mode': '0700'}])

    def test_large_content_is_chunked_and_round_trips(self):
        content = "#!/bin/sh\n" + "".join(f"echo line {i} 'q' \"d\" $HOME\n" for i in range(800))
        scripts = [{'name': 'big.sh', 'content': content}]
        prov = self.provider(scripts)
        chunks = [c for c in prov.write_commands('big.sh', content.encode(), '0755') if c.startswith('printf')]
        self.assertGreater(len(chunks), 3, "content must be transferred in several bounded chunks")
        self.assertTrue(all(len(c) < prov.CHUNK + 200 for c in chunks))
        self.apply(scripts)
        self.assertEqual(self.read('big.sh'), content.encode())
        self.assert_idempotent(scripts)


class TestModeDrift(BootScriptsTestBase):

    def test_mode_only_drift_is_a_chmod_not_a_rewrite(self):
        data = b"#!/bin/sh\necho hi\n"
        self.put('drift.sh', data, 0o644)
        scripts = [{'name': 'drift.sh', 'content': data.decode(), 'mode': '0755'}]
        prov = self.plan(scripts)
        self.assertEqual([(n.operation, n.value) for n in prov.needed_actions],
                         [(Op.SET, BootScriptAction.CHMOD)])
        start = len(self.device.commands)
        self.apply(scripts)
        sent = self.device.commands[start:]
        self.assertFalse(any('base64' in c for c in sent), "a mode fix must not re-transfer content")
        self.assertEqual(self.mode('drift.sh'), 0o755)
        self.assertEqual(self.read('drift.sh'), data)
        self.assert_idempotent(scripts)

    def test_declared_restrictive_mode_is_enforced(self):
        scripts = [{'name': 'secret.sh', 'content': "#!/bin/sh\n", 'mode': '0700'}]
        self.apply(scripts)
        self.assertEqual(self.mode('secret.sh'), 0o700)
        self.assert_idempotent(scripts)


class TestRunOnApply(BootScriptsTestBase):

    def _script(self, marker):
        return f"#!/bin/sh\necho ran >> '{marker}'\n"

    def test_run_on_apply_executes_after_commit_once(self):
        marker = os.path.join(self.root, 'ran.log')
        scripts = [{'name': 'live.sh', 'content': self._script(marker), 'run_on_apply': True}]
        self.apply(scripts)
        with open(marker) as handle:
            self.assertEqual(handle.read(), "ran\n")
        # Ran in operational mode, i.e. after commit/save/exit.
        run_index = max(i for i, c in enumerate(self.device.commands) if c.endswith('/live.sh'))
        self.assertGreater(run_index, self.device.commands.index('exit'))
        self.assertEqual(self.device.retrieve(POST_COMMIT_KEY), [], "queue is drained")
        # Converged: a second apply neither rewrites nor re-runs it.
        self.apply(scripts)
        with open(marker) as handle:
            self.assertEqual(handle.read(), "ran\n")

    def test_without_run_on_apply_script_is_not_executed(self):
        marker = os.path.join(self.root, 'ran.log')
        self.apply([{'name': 'quiet.sh', 'content': self._script(marker)}])
        self.assertFalse(os.path.exists(marker))

    def test_failing_run_on_apply_script_raises(self):
        scripts = [{'name': 'bad.sh', 'content': "#!/bin/sh\nexit 3\n", 'run_on_apply': True}]
        with self.assertRaises(RuncibleClientExecutionError):
            self.apply(scripts)


class TestHostileContent(BootScriptsTestBase):

    def test_quotes_dollars_backticks_newlines_are_never_interpolated(self):
        pwned = os.path.join(self.root, 'pwned')
        content = (
            "#!/bin/sh\n"
            "# it's \"quoted\" and 'single' '\\'' and $HOME ${PATH} $(touch " + pwned + ")\n"
            "echo `touch " + pwned + "` ; exit 0 && rm -rf / || true\n"
            "printf '%s\\n' \"a\\tb\" 'EOF'\nEOF\n"
            "\n\n  trailing spaces   \n"
        )
        scripts = [{'name': 'hostile.sh', 'content': content}]
        self.apply(scripts)
        self.assertEqual(self.read('hostile.sh'), content.encode())
        self.assertFalse(os.path.exists(pwned), "script content must never be evaluated during transfer")
        self.assertFalse(any('touch' in c for c in self.device.commands),
                         "raw content must never appear on a command line")
        self.assert_idempotent(scripts)

    def test_binary_source_without_trailing_newline(self):
        files = os.path.join(self.root, 'repo', 'files')
        os.makedirs(files)
        data = b"#!/bin/sh\n\xff\xfe\x00 raw bytes $'x'"
        with open(os.path.join(files, 'raw.sh'), 'wb') as handle:
            handle.write(data)
        old = os.environ.get(FILES_ROOT_ENV)
        os.environ[FILES_ROOT_ENV] = os.path.join(self.root, 'repo')
        try:
            scripts = [{'name': 'raw.sh', 'source': 'files/raw.sh', 'mode': '0750'}]
            self.apply(scripts)
            self.assertEqual(self.read('raw.sh'), data)
            self.assertEqual(self.mode('raw.sh'), 0o750)
            self.assert_idempotent(scripts)
        finally:
            if old is None:
                del os.environ[FILES_ROOT_ENV]
            else:
                os.environ[FILES_ROOT_ENV] = old


class TestOwnershipBoundary(BootScriptsTestBase):

    def test_undeclared_scripts_are_untouched_and_never_read(self):
        cve = self.put('cve-mitigation.sh', b"#!/bin/sh\n# hand-installed\n", 0o700)
        before = os.stat(cve)
        scripts = [{'name': 'ipv6-hardening.sh', 'content': "#!/bin/sh\n"},
                   {'name': 'gone.sh', 'absent': True}]
        self.apply(scripts)
        after = os.stat(cve)
        self.assertEqual(self.read('cve-mitigation.sh'), b"#!/bin/sh\n# hand-installed\n")
        self.assertEqual((after.st_mode, after.st_mtime_ns, after.st_ino),
                         (before.st_mode, before.st_mtime_ns, before.st_ino))
        self.assertFalse(any('cve-mitigation' in c for c in self.device.commands))
        self.assert_idempotent(scripts)

    def test_declared_absent_script_is_deleted(self):
        self.put('old.sh', b"#!/bin/sh\n", 0o755)
        self.put('keep.sh', b"#!/bin/sh\n", 0o755)
        scripts = [{'name': 'old.sh', 'absent': True}]
        prov = self.plan(scripts)
        self.assertEqual([(n.module, n.operation) for n in prov.needed_actions], [('old.sh', Op.DELETE)])
        self.apply(scripts)
        self.assertFalse(os.path.exists(os.path.join(self.scripts_dir, 'old.sh')))
        self.assertTrue(os.path.exists(os.path.join(self.scripts_dir, 'keep.sh')))
        self.assert_idempotent(scripts)

    def test_absent_script_already_missing_plans_nothing(self):
        self.assertEqual(self.plan([{'name': 'never.sh', 'absent': True}]).needed_actions, [])

    def test_empty_document_plans_nothing_and_reads_nothing(self):
        self.put('x.sh', b"#!/bin/sh\n", 0o755)
        prov = self.plan([])
        self.assertEqual(prov.needed_actions, [])
        self.assertEqual(self.device.commands, [])


class TestSilentFailureIsDetected(BootScriptsTestBase):

    def test_write_failure_in_configure_mode_raises_instead_of_completing(self):
        prov = self.plan([{'name': 'x.sh', 'content': "#!/bin/sh\n"}])
        prov.tmp_dir = os.path.join(self.root, 'does-not-exist')
        self.device.send_command('configure')
        with self.assertRaises(RuncibleClientExecutionError):
            prov.fix_needs()
        self.assertEqual(len(prov.needed_actions), 1, "a failed write must not be marked complete")

    def test_unparseable_state_output_raises(self):
        class Silent(FakeEdgeOS):
            def send_command(self, command, memoize=False):
                return ''
        prov = EdgeOSBootScriptsProvider(Silent(os.path.join(self.root, 's')), {
            'scripts': [{'name': 'x.sh', 'content': 'y'}]})
        with self.assertRaises(RuncibleClientExecutionError):
            prov.get_cstate()


class TestValidation(unittest.TestCase):

    def _module(self, scripts):
        return BootScripts({'scripts': scripts})

    def test_unquoted_integer_mode_rejected(self):
        with self.assertRaises(RuncibleValidationError):
            self._module([{'name': 'a.sh', 'content': 'x', 'mode': 493}])

    def test_mode_is_normalised(self):
        self.assertEqual(self._module([{'name': 'a.sh', 'content': 'x', 'mode': '755'}]).scripts[0]['mode'], '0755')
        self.assertEqual(self._module([{'name': 'a.sh', 'content': 'x'}]).scripts[0]['mode'], '0755')

    def test_name_must_be_plain_file_name(self):
        for bad in ('../etc/passwd', 'a/b.sh', '', '-rf', 'a b.sh', "a'b"):
            with self.assertRaises(RuncibleValidationError, msg=bad):
                self._module([{'name': bad, 'content': 'x'}])

    def test_exactly_one_of_content_or_source(self):
        with self.assertRaises(RuncibleValidationError):
            self._module([{'name': 'a.sh'}])
        with self.assertRaises(RuncibleValidationError):
            self._module([{'name': 'a.sh', 'content': 'x', 'source': 'f'}])

    def test_absent_excludes_content(self):
        with self.assertRaises(RuncibleValidationError):
            self._module([{'name': 'a.sh', 'absent': True, 'content': 'x'}])

    def test_duplicate_names_rejected(self):
        with self.assertRaises(RuncibleValidationError):
            self._module([{'name': 'a.sh', 'content': 'x'}, {'name': 'a.sh', 'absent': True}])

    def test_unknown_key_rejected(self):
        with self.assertRaises(RuncibleValidationError):
            self._module([{'name': 'a.sh', 'content': 'x', 'owner': 'root'}])

    def test_missing_source_file_rejected(self):
        with self.assertRaises(RuncibleValidationError):
            self._module([{'name': 'a.sh', 'source': '/nonexistent/runcible/a.sh'}])


if __name__ == '__main__':
    unittest.main()


class TestShippedExample(unittest.TestCase):
    """examples/edgeos/router.yaml must stay a valid boot_scripts document."""

    def test_example_document_loads(self):
        import yaml
        here = os.path.dirname(os.path.abspath(__file__))
        example_dir = os.path.normpath(os.path.join(here, '..', '..', '..', '..', 'examples', 'edgeos'))
        with open(os.path.join(example_dir, 'router.yaml')) as handle:
            doc = yaml.safe_load(handle)
        old = os.environ.get(FILES_ROOT_ENV)
        os.environ[FILES_ROOT_ENV] = example_dir
        try:
            module = BootScripts(doc['router']['boot_scripts'])
        finally:
            if old is None:
                del os.environ[FILES_ROOT_ENV]
            else:
                os.environ[FILES_ROOT_ENV] = old
        with open(os.path.join(example_dir, 'files', 'ipv6-hardening.sh'), 'rb') as handle:
            expected = handle.read()
        self.assertEqual(module.script('ipv6-hardening.sh')['content'], expected)
        self.assertTrue(module.script('legacy-workaround.sh')['absent'])
