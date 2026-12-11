"""EdgeOS provider for ``boot_scripts``: files in ``/config/scripts/post-config.d/``.

EdgeOS runs every executable in ``/config/scripts/post-config.d/`` after the
configuration is loaded at boot; ``/config`` survives firmware upgrades. The
configuration tree (``vyatta_config``) cannot express files, so this provider
manages them with plain shell commands over the same persistent vbash session
(SSH or serial) the driver already drives.

cstate
    One op-mode command lists every regular file in the directory as
    ``BOOTSCRIPT <name> <sha256> <octal mode>`` (``sha256sum`` + ``stat``, run
    with ``sudo -n`` so root-only files are readable).

Applying
    Needs are NOT applied inside configure mode: vbash there gives no exit
    status for shell commands. ``fix_needs`` is a no-op; the driver calls
    :meth:`EdgeOSBootScriptsProvider.post_commit_tasks` after
    ``commit``/``save``/``exit``, back in op mode where every command's exit
    status is checked. Running after the commit also means a ``run_on_apply``
    script sees the freshly committed firewall, exactly as at boot.

    Content is never shell-interpolated: the bytes are base64-encoded and sent
    in fixed-size chunks inside single quotes (the base64 alphabet has no quote,
    ``$``, backslash, ``?`` or ``!``) appended to a private (umask 077) staging
    file, decoded with coreutils ``base64 -d``, installed as a dot-file in the
    target directory with ``sudo install -m <mode>``, then atomically renamed
    into place with ``mv`` (same filesystem). Every write is verified by
    re-listing and comparing sha256 + mode before its need is completed.

    Deletes touch only names the document declares ``absent: true``; files
    the document does not mention are never modified.
"""
import base64
import shlex
import uuid

from runcible.core.errors import RuncibleClientExecutionError, RuncibleNotImplementedError
from runcible.core.need import NeedOperation as Op
from runcible.modules.boot_scripts import BootScripts, BootScriptsResources, BootScriptKeys as K, NAME_RE
from runcible.providers.provider import ProviderBase

LIST_MARKER = 'BOOTSCRIPT'


def list_command(directory):
    """Op-mode command printing ``BOOTSCRIPT <name> <sha256> <mode>`` per regular file.

    Exits non-zero if any file cannot be hashed; a missing directory lists nothing.
    """
    d = shlex.quote(directory)
    return (
        f"D={d}; rc=0; "
        f"if test -d \"$D\"; then for f in \"$D\"/*; do "
        f"if test -f \"$f\"; then "
        f"h=$(sudo -n sha256sum \"$f\" | cut -d ' ' -f 1); "
        f"m=$(sudo -n stat -c %a \"$f\"); "
        f"if test -n \"$h\" && test -n \"$m\"; then printf '{LIST_MARKER} %s %s %s\\n' "
        f"\"$(basename \"$f\")\" \"$h\" \"$m\"; else rc=1; fi; "
        f"fi; done; fi; test $rc -eq 0"
    )


def parse_listing(output):
    files = []
    for line in (output or '').splitlines():
        parts = line.strip().split()
        if len(parts) != 4 or parts[0] != LIST_MARKER:
            continue
        name, digest, mode = parts[1], parts[2], parts[3]
        if not NAME_RE.match(name):
            # Not a name this module can declare; it can never be managed.
            continue
        files.append({K.NAME: name, K.SHA256: digest.lower(), K.MODE: mode.zfill(4)})
    return files


class EdgeOSBootScriptsProvider(ProviderBase):
    provides_for = BootScripts
    supported_attributes = [BootScriptsResources.SCRIPTS]

    script_dir = '/config/scripts/post-config.d'
    # Staging for the base64 text; private to the runcible login user.
    staging_dir = '/tmp'
    # Characters of base64 per shell line (keeps every line well under any tty limit).
    chunk_size = 512

    # -- current state --------------------------------------------------------

    def _list(self):
        return parse_listing(self.device.send_command(list_command(self.script_dir)))

    def get_cstate(self):
        return BootScripts.observed(self._list())

    # -- applying ---------------------------------------------------------------

    def fix_needs(self):
        """Deliberately empty: file needs are applied by :meth:`post_commit_tasks`."""
        return None

    def adhoc_need(self, need):
        if need.operation == Op.GET:
            return self.cstate.scripts
        raise RuncibleNotImplementedError(msg="boot_scripts changes are applied by a full plan/execute run, "
                                              "not ad-hoc needs")

    def _fail(self, command, msg):
        raise RuncibleClientExecutionError(msg=msg, command=command, system=str(self.device))

    def _write(self, name, data, mode):
        token = uuid.uuid4().hex[:12]
        b64 = shlex.quote(f"{self.staging_dir}/.runcible-{token}.b64")
        raw = shlex.quote(f"{self.staging_dir}/.runcible-{token}.raw")
        staged = shlex.quote(f"{self.script_dir}/.runcible-{token}")
        final = shlex.quote(f"{self.script_dir}/{name}")
        encoded = base64.b64encode(data).decode('ascii')
        try:
            # Create the staging file private to us, then append the payload.
            self.device.send_command(f"(umask 077 && : > {b64})")
            for start in range(0, len(encoded), self.chunk_size):
                self.device.send_command(f"printf '%s' '{encoded[start:start + self.chunk_size]}' >> {b64}")
            self.device.send_command(
                f"(umask 077 && base64 -d {b64} > {raw}) && "
                f"sudo -n mkdir -p {shlex.quote(self.script_dir)} && "
                f"sudo -n install -m {mode} {raw} {staged} && "
                f"sudo -n mv -f {staged} {final}")
        finally:
            self.device.send_command(f"rm -f {b64} {raw}; sudo -n rm -f {staged}")

    def _chmod(self, name, mode):
        self.device.send_command(f"sudo -n chmod {mode} {shlex.quote(f'{self.script_dir}/{name}')}")

    def _delete(self, name):
        self.device.send_command(f"sudo -n rm -f {shlex.quote(f'{self.script_dir}/{name}')}")

    def _run(self, name):
        self.device.send_command(f"sudo -n {shlex.quote(f'{self.script_dir}/{name}')}")

    def post_commit_tasks(self):
        """Apply file needs in op mode (called by the driver after commit/save/exit)."""
        needs = self.get_needs()
        if not needs:
            return
        for need in needs:
            if need.attribute != BootScriptsResources.SCRIPTS:
                continue
            name = need.value[K.NAME]
            if need.operation == Op.DELETE:
                self._delete(name)
            elif need.operation in (Op.ADD, Op.SET) and K.SHA256 in need.value:
                want = self.dstate.get(name)
                if want is None or want[K.SHA256] != need.value[K.SHA256]:
                    self._fail(name, f"boot script {name} is not in the desired state with sha256 "
                                     f"{need.value[K.SHA256]}")
                self._write(name, want['data'], want[K.MODE])
            elif need.operation == Op.SET:
                self._chmod(name, need.value[K.MODE])

        # Verify every touched file against the desired state before completing anything.
        listing = {f[K.NAME]: f for f in self._list()}
        to_run = []
        for need in needs:
            if need.attribute != BootScriptsResources.SCRIPTS:
                continue
            name = need.value[K.NAME]
            have = listing.get(name)
            if need.operation == Op.DELETE:
                if have is not None:
                    self._fail(name, f"boot script {name} still present after delete")
            else:
                want = self.dstate.get(name)
                if have is None or have[K.SHA256] != want[K.SHA256] or have[K.MODE] != want[K.MODE]:
                    self._fail(name, f"boot script {name} verification failed: device has {have}, wanted "
                                     f"sha256={want[K.SHA256]} mode={want[K.MODE]}")
                if K.SHA256 in need.value and want[K.RUN_ON_APPLY]:
                    to_run.append(name)
        # Run in declared order so dependent scripts behave as they would at boot.
        order = [e[K.NAME] for e in self.dstate.scripts]
        for name in sorted(to_run, key=order.index):
            self._run(name)
        for need in needs:
            self.complete(need)
