"""EdgeOS provider for the vendor-neutral ``boot_scripts`` module.

EdgeOS runs every executable in ``/config/scripts/post-config.d/`` after the
configuration is loaded at boot, and ``/config`` survives firmware upgrades.
This provider manages the scripts the device document declares there.

Current state (``get_cstate``)
    One shell loop over the MANAGED names only (declared + declared-absent):
    for each, ``sudo stat`` the permission bits and ``sudo sha256sum`` the bytes,
    or report it absent. Files in the directory that the document does not name
    are never read, so they can never be rewritten or deleted.

Fixes (``fix_needs``), run inside the driver's configure session
    * write   -- the declared bytes are base64-encoded locally and appended to a
      private staging file in chunks of ``CHUNK`` characters with
      ``printf '%s' '<base64>'``. The base64 alphabet contains no shell
      metacharacters, so script content (quotes, ``$``, backticks, newlines,
      non-UTF-8 bytes) is never interpolated by any shell. The staging file is
      decoded with ``base64 -d`` (coreutils, present on EdgeOS' Debian
      userland), placed with ``sudo install -m <mode>`` as a hidden temp file
      in the scripts directory's PARENT (same ``/config`` filesystem, outside
      the run-parts directory), then ``sudo mv -f``'d over the target -- an
      atomic rename, so a reboot mid-apply never sees a half-written script.
    * chmod   -- bytes already identical, only the mode drifted.
    * delete  -- only for scripts declared ``absent: true``.

    Configure-mode vbash reports no exit status, so every fix is VERIFIED by
    re-reading the file's sha256 + mode; a mismatch raises
    :class:`RuncibleClientExecutionError` instead of silently completing.

``run_on_apply``
    Scripts written or chmod-ed with ``run_on_apply: true`` are queued and
    executed with ``sudo <path>`` by :func:`run_post_commit` after the driver has
    committed, saved and left configure mode, so they observe the committed
    configuration and a failing script surfaces as a non-zero exit status.
"""
import base64
import re
import shlex
import uuid

from runcible.core.errors import RuncibleClientExecutionError
from runcible.core.need import NeedOperation as Op
from runcible.modules.boot_scripts import BootScripts, BootScriptsResources, BootScriptAction
from runcible.providers.provider import ProviderBase

POST_COMMIT_KEY = 'boot_scripts_post_commit'
_STATE_MARK = '__RUNCIBLE_BOOTSCRIPT__'
_STATE_RE = re.compile(
    rf'^{_STATE_MARK} (\S+) (?:(absent)|([0-7]{{3,4}}) ([0-9a-f]{{64}}))\s*$', re.M)


def run_post_commit(device):
    """Execute (and clear) the commands queued by :class:`EdgeOSBootScriptsProvider`.

    Called by :meth:`EdgeOSDriver.post_exec_tasks` after ``commit``/``save``/``exit``.
    """
    try:
        queued = device.retrieve(POST_COMMIT_KEY)
    except KeyError:
        return []
    if not isinstance(queued, list) or not queued:
        return []
    device.store(POST_COMMIT_KEY, [])
    for command in queued:
        device.send_command(command)
    return queued


class EdgeOSBootScriptsProvider(ProviderBase):
    provides_for = BootScripts
    supported_attributes = [BootScriptsResources.SCRIPTS]

    scripts_dir = '/config/scripts/post-config.d'
    # Where the decoded file is staged before the atomic rename. Must be on the
    # same filesystem as scripts_dir and outside it (never picked up at boot).
    staging_dir = '/config/scripts'
    # Private scratch for the base64 text (not secret, but kept 0600 via umask).
    tmp_dir = '/tmp'
    sudo = 'sudo'
    CHUNK = 3072

    # -- helpers -------------------------------------------------------------

    def _path(self, name):
        return f"{self.scripts_dir}/{name}"

    def _state_command(self, names):
        q = shlex.quote
        sudo = self.sudo
        return (
            f"for n in {' '.join(q(n) for n in names)}; do f={q(self.scripts_dir)}/\"$n\"; "
            f"if {sudo} test -f \"$f\"; then "
            f"echo \"{_STATE_MARK} $n $({sudo} stat -c %a \"$f\") $({sudo} sha256sum \"$f\" | cut -d' ' -f1)\"; "
            f"else echo \"{_STATE_MARK} $n absent\"; fi; done"
        )

    def _read_state(self, names):
        """Return ``{name: {'sha256', 'mode'} | None}`` for every name in ``names``."""
        output = self.device.send_command(self._state_command(names)) or ''
        observed = {}
        for match in _STATE_RE.finditer(output):
            name, absent, mode, digest = match.groups()
            if name not in names:
                continue
            observed[name] = None if absent else {'sha256': digest, 'mode': format(int(mode, 8), '04o')}
        missing = [n for n in names if n not in observed]
        if missing:
            raise RuncibleClientExecutionError(
                msg=f"could not read state of boot scripts {missing}; output: {output[-500:]!r}",
                command=self._state_command(names), system=getattr(self.device, 'name', None))
        return observed

    def _send(self, command):
        return self.device.send_command(command)

    def _verify(self, name, expected):
        """Re-read ``name`` and raise unless it matches ``expected`` (None = absent)."""
        got = self._read_state([name])[name]
        if got != expected:
            raise RuncibleClientExecutionError(
                msg=f"boot script {name} did not converge: expected {expected}, device has {got}",
                command=f"verify {self._path(name)}", system=getattr(self.device, 'name', None))

    def write_commands(self, name, content, mode):
        """Shell commands that atomically install ``content`` at ``scripts_dir/name`` with ``mode``."""
        q = shlex.quote
        sudo = self.sudo
        token = uuid.uuid4().hex[:12]
        b64_tmp = f"{self.tmp_dir}/runcible-bootscript-{token}.b64"
        raw_tmp = f"{self.tmp_dir}/runcible-bootscript-{token}.raw"
        staged = f"{self.staging_dir}/.runcible-{name}.{token}"
        encoded = base64.b64encode(content).decode('ascii')
        # Subshell: the umask must not leak into the shared session (``save`` etc.).
        commands = [f"(umask 077 && : > {q(b64_tmp)})"]
        for start in range(0, len(encoded), self.CHUNK):
            # base64 is [A-Za-z0-9+/=]: inert inside single quotes.
            commands.append(f"printf '%s' '{encoded[start:start + self.CHUNK]}' >> {q(b64_tmp)}")
        commands.append(
            f"{sudo} mkdir -p {q(self.scripts_dir)} && base64 -d {q(b64_tmp)} > {q(raw_tmp)} && "
            f"{sudo} install -m {mode} {q(raw_tmp)} {q(staged)} && "
            f"{sudo} mv -f {q(staged)} {q(self._path(name))}; "
            f"rm -f {q(b64_tmp)} {q(raw_tmp)}; {sudo} rm -f {q(staged)}"
        )
        return commands

    def _queue_run(self, name):
        try:
            queued = self.device.retrieve(POST_COMMIT_KEY)
        except KeyError:
            queued = None
        if not isinstance(queued, list):
            queued = []
        command = f"{self.sudo} {shlex.quote(self._path(name))}"
        if command not in queued:
            queued.append(command)
        self.device.store(POST_COMMIT_KEY, queued)

    # -- provider API --------------------------------------------------------

    def get_cstate(self):
        names = self.dstate.managed_names()
        if not names:
            return BootScripts({})
        return BootScripts.from_observed(self._read_state(names))

    def fix_needs(self):
        for need in self.get_needs():
            if need.attribute != BootScriptsResources.SCRIPTS:
                continue
            name = need.module
            spec = self.dstate.script(name)
            if spec is None:
                continue
            if need.operation == Op.SET and need.value == BootScriptAction.WRITE:
                for command in self.write_commands(name, spec['content'], spec['mode']):
                    self._send(command)
            elif need.operation == Op.SET and need.value == BootScriptAction.CHMOD:
                self._send(f"{self.sudo} chmod {spec['mode']} {shlex.quote(self._path(name))}")
            elif need.operation == Op.DELETE and spec['absent']:
                self._send(f"{self.sudo} rm -f {shlex.quote(self._path(name))}")
                self._verify(name, None)
                self.complete(need)
                continue
            else:
                continue
            self._verify(name, {'sha256': spec['sha256'], 'mode': spec['mode']})
            if spec['run_on_apply']:
                self._queue_run(name)
            self.complete(need)
