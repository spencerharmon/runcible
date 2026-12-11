"""EdgeOS provider for the vendor-neutral ``boot_scripts`` module.

EdgeOS runs every executable in ``/config/scripts/post-config.d/`` after the
configuration is loaded at boot, and ``/config`` survives firmware upgrades.
This provider manages files in that directory over the same persistent vbash
session (ssh or serial) the rest of the driver uses -- no scp, no second
channel.

Current state (op mode, during plan)
    ``sudo test -d <dir>``; if present, ``sudo find <dir> -maxdepth 1 -type f``
    for each file's mode, then ``sudo sha256sum`` of only the MANAGED names
    present (declared ``scripts`` + ``absent``). Unmanaged files are never
    read, hashed or modified.

Writes (inside the driver's configure session; vbash runs plain commands there)
    Content never travels as shell text. It is base64-encoded locally and sent
    in fixed-size chunks (``printf '%s' '<b64>' >> <tmp>``): the base64
    alphabet has no quote, ``$``, backtick, ``!`` or newline, so arbitrary bytes
    (quotes, ``$``, newlines, binary) cannot be interpolated by the shell and
    no line grows past the console's limits. On the device::

        install -m 600 /dev/null <tmp>.b64          # private staging (no umask games)
        printf '%s' <chunk> >> <tmp>.b64            # xN
        install -m 600 /dev/null <tmp>.bin
        base64 -d <tmp>.b64 > <tmp>.bin             # coreutils (EdgeOS 3.x is Debian)
        sudo mkdir -p <dir>
        sudo install -o root -g root -m <mode> <tmp>.bin <dir>/.<name>.runcible-new
        sudo mv -f <dir>/.<name>.runcible-new <dir>/<name>   # atomic rename(2)
        rm -f <tmp>.b64 <tmp>.bin

    The staging name is a dot-file so the boot runner never executes a
    half-written script. Every step's exit status is captured with a private
    marker (``${PIPESTATUS[0]}``) because vbash configure mode reports no
    status of its own; any non-zero step aborts the apply. The file is then
    re-hashed on the device and must match the declared sha256 and mode.

Run on apply (after ``commit``/``save``/``exit``, from ``post_commit_tasks``)
    Scripts with ``run_on_apply`` whose content was installed/replaced in this
    run are executed as root so their effect is live without a reboot, against
    the committed configuration -- the same position the boot runner gives
    them. A non-zero exit fails the run loudly.
"""
import base64
import logging
import re
import shlex
import uuid

from runcible.core.errors import RuncibleClientExecutionError
from runcible.core.need import NeedOperation as Op
from runcible.modules.boot_scripts import (
    BootScript, BootScripts, BootScriptsResources, format_mode,
)
from runcible.providers.provider import ProviderBase

logger = logging.getLogger(__name__)

POST_CONFIG_DIR = '/config/scripts/post-config.d'
# base64 characters per printf line; comfortably under serial/readline limits.
CHUNK = 512
_SHA_LINE_RE = re.compile(r'^([0-9a-f]{64})\s+\*?(.+)$')
_FIND_LINE_RE = re.compile(r'^([0-7]{1,4}) (.+)$')


class EdgeOSBootScriptsProvider(ProviderBase):
    provides_for = BootScripts
    supported_attributes = [
        BootScriptsResources.SCRIPTS,
        BootScriptsResources.ABSENT,
    ]

    # Overridable for tests (a temp dir, no sudo); never from a device document.
    script_dir = POST_CONFIG_DIR
    tmp_dir = '/tmp'
    sudo = 'sudo '

    def __init__(self, device_instance, dstate):
        super().__init__(device_instance, dstate)
        self.pending_runs = []

    # -- command plumbing ----------------------------------------------------

    def _path(self, name):
        return f"{self.script_dir}/{name}"

    def _sh(self, command, redact=False):
        """Run one simple shell command; return ``(status, output)``.

        The status comes from our own marker so it is reliable in both op mode
        and vbash configure mode (where the protocol cannot see exit codes).
        """
        token = uuid.uuid4().hex[:12]
        output = self.device.send_command(f"{command}; echo __BS_{token}=${{PIPESTATUS[0]}}__")
        output = output or ''
        match = re.search(rf'__BS_{token}=(\d+)__', output)
        if not match:
            raise RuncibleClientExecutionError(
                msg=f"no exit-status marker in output: {output!r}",
                command='<content chunk>' if redact else command, system=self.device.name)
        text = output[:match.start()]
        # Drop an echoed copy of the command line, if the terminal echoed it.
        lines = [line for line in text.split('\n') if f'__BS_{token}' not in line]
        return int(match.group(1)), '\n'.join(lines).strip('\n')

    def _check(self, command, redact=False):
        status, output = self._sh(command, redact=redact)
        if status != 0:
            raise RuncibleClientExecutionError(
                msg=f"exit status {status}: {output}",
                command='<content chunk>' if redact else command, system=self.device.name)
        return output

    # -- current state -------------------------------------------------------

    def read_state(self, names):
        """Return ``{name: BootScript}`` for the managed ``names`` present on the device."""
        directory = shlex.quote(self.script_dir)
        status, output = self._sh(f"{self.sudo}test -d {directory}")
        if status == 1:
            return {}
        if status != 0:
            raise RuncibleClientExecutionError(msg=f"exit status {status}: {output}",
                                               command=f"test -d {self.script_dir}", system=self.device.name)
        listing = self._check(f"{self.sudo}find {directory} -mindepth 1 -maxdepth 1 -type f -printf '%m %f\\n'")
        modes = {}
        for line in listing.splitlines():
            match = _FIND_LINE_RE.match(line.strip())
            if match:
                modes[match.group(2)] = int(match.group(1), 8)
        present = [name for name in names if name in modes]
        if not present:
            return {}
        hashed = self._check(f"{self.sudo}sha256sum -- " + ' '.join(shlex.quote(self._path(n)) for n in present))
        state = {}
        for line in hashed.splitlines():
            match = _SHA_LINE_RE.match(line.strip())
            if not match:
                continue
            name = match.group(2).rsplit('/', 1)[-1]
            if name in modes:
                state[name] = BootScript(name, match.group(1), modes[name])
        missing = [n for n in present if n not in state]
        if missing:
            raise RuncibleClientExecutionError(msg=f"sha256sum returned no digest for {missing}: {hashed!r}",
                                               command='sha256sum', system=self.device.name)
        return state

    def get_cstate(self):
        return BootScripts.observed(self.read_state(self.dstate.managed_names()).values())

    # -- changes -------------------------------------------------------------

    def _verify(self, script):
        have = self.read_state([script.name]).get(script.name)
        if have is None or have.sha256 != script.sha256 or have.mode != script.mode:
            raise RuncibleClientExecutionError(
                msg=f"after apply {script.name} is {have!r}, expected {script!r}",
                command=f"verify {self._path(script.name)}", system=self.device.name)

    def install(self, script):
        token = uuid.uuid4().hex[:12]
        b64 = shlex.quote(f"{self.tmp_dir}/runcible-{token}.b64")
        binary = shlex.quote(f"{self.tmp_dir}/runcible-{token}.bin")
        staged = shlex.quote(f"{self.script_dir}/.{script.name}.runcible-new")
        target = shlex.quote(self._path(script.name))
        payload = base64.b64encode(script.content).decode('ascii')
        try:
            self._check(f"install -m 600 /dev/null {b64}")
            for start in range(0, len(payload), CHUNK):
                self._check(f"printf '%s' '{payload[start:start + CHUNK]}' >> {b64}", redact=True)
            self._check(f"install -m 600 /dev/null {binary}")
            self._check(f"base64 -d {b64} > {binary}")
            self._check(f"{self.sudo}mkdir -p {shlex.quote(self.script_dir)}")
            self._check(f"{self.sudo}install -o root -g root -m {format_mode(script.mode)} {binary} {staged}"
                        if self.sudo else f"install -m {format_mode(script.mode)} {binary} {staged}")
            self._check(f"{self.sudo}mv -f {staged} {target}")
        finally:
            status, output = self._sh(f"rm -f {b64} {binary}")
            if status != 0:
                logger.warning(f"boot_scripts: could not remove staging files on {self.device.name}: {output}")
        self._verify(script)

    def chmod(self, script):
        self._check(f"{self.sudo}chmod {format_mode(script.mode)} {shlex.quote(self._path(script.name))}")
        self._verify(script)

    def remove(self, name):
        self._check(f"{self.sudo}rm -f -- {shlex.quote(self._path(name))}")
        if name in self.read_state([name]):
            raise RuncibleClientExecutionError(msg=f"{name} still present after removal",
                                               command=f"rm {self._path(name)}", system=self.device.name)

    def fix_needs(self):
        desired = self.dstate.by_name()
        current = self.cstate.by_name() if self.cstate is not None else {}
        for need in self.get_needs():
            name = need.module
            if need.attribute == BootScriptsResources.SCRIPTS and need.operation in (Op.ADD, Op.SET):
                script = desired.get(name)
                if script is None:
                    continue
                have = current.get(name)
                if have is not None and have.sha256 == script.sha256:
                    self.chmod(script)
                else:
                    self.install(script)
                    if script.run_on_apply:
                        self.pending_runs.append(script)
                self.complete(need)
            elif need.attribute == BootScriptsResources.ABSENT and need.operation == Op.DELETE:
                self.remove(name)
                self.complete(need)

    def post_commit_tasks(self):
        """Run freshly (re)installed ``run_on_apply`` scripts, after commit/save/exit."""
        pending, self.pending_runs = self.pending_runs, []
        for script in pending:
            output = self._check(f"{self.sudo}{shlex.quote(self._path(script.name))}")
            logger.info(f"boot_scripts: ran {script.name} on {self.device.name}: {output}")
