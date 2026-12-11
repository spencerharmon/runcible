"""Declarative boot scripts: files a device runs on every boot / config load.

Vendor-neutral module. A driver binds it to the directory its platform executes
at start-up (EdgeOS: ``/config/scripts/post-config.d/``). Use it for effects the
configuration language cannot express (e.g. raw-table ip6tables rules).

Each entry of ``scripts``:

* ``name``         -- file name inside the managed directory
  (``[A-Za-z0-9][A-Za-z0-9._-]*``; no paths).
* ``content``      -- the exact file body (a string, written as UTF-8), OR
* ``source``       -- a path to a local file whose BYTES are installed verbatim.
  A relative path resolves against the current working directory of the
  runcible process (run runcible from the directory your device documents
  reference, or give an absolute path). Exactly one of content/source.
* ``mode``         -- octal permission string, default ``'0755'``. Quote it in
  YAML: an unquoted ``0755`` is parsed as an integer and is rejected.
* ``run_on_apply`` -- execute the script once after it is (re)installed so the
  effect is live without a reboot (default false). The script must be
  idempotent. Requires an owner-executable mode.
* ``sha256``       -- optional pin: validation fails unless the content hashes
  to this digest.
* ``absent``       -- ``true`` declares the file must NOT exist; it is deleted
  if present. Only names listed this way are ever deleted: undeclared files in
  the managed directory are never touched.

Needs (attribute ``scripts``, value is a dict, never the file body):

* ``ADD``    -- file missing: ``{name, sha256, mode, run_on_apply}``
* ``SET``    -- content differs: ``{name, sha256, mode, run_on_apply}``;
  mode-only drift: ``{name, mode}`` (permissions fixed, script not re-run)
* ``DELETE`` -- declared absent but present: ``{name}``
"""
import hashlib
import os
import re

from runcible.core.errors import RuncibleValidationError
from runcible.core.need import Need, NeedOperation as Op
from runcible.modules.module import Module


class BootScriptsResources(object):
    SCRIPTS = 'scripts'


class BootScriptKeys(object):
    NAME = 'name'
    CONTENT = 'content'
    SOURCE = 'source'
    MODE = 'mode'
    RUN_ON_APPLY = 'run_on_apply'
    SHA256 = 'sha256'
    ABSENT = 'absent'


_ALLOWED_KEYS = {BootScriptKeys.NAME, BootScriptKeys.CONTENT, BootScriptKeys.SOURCE, BootScriptKeys.MODE,
                 BootScriptKeys.RUN_ON_APPLY, BootScriptKeys.SHA256, BootScriptKeys.ABSENT}
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')
_MODE_RE = re.compile(r'^[0-7]{3,4}$')
_SHA_RE = re.compile(r'^[0-9a-f]{64}$')
DEFAULT_MODE = '0755'


def normalize_mode(mode):
    """``'755'`` / ``'0755'`` -> ``'0755'``; raises on anything that is not an octal string."""
    if not isinstance(mode, str) or not _MODE_RE.match(mode):
        raise RuncibleValidationError(msg=f"boot script mode {mode!r} must be a quoted octal string like '0755'")
    return mode.zfill(4)


def sha256_hex(data: bytes):
    return hashlib.sha256(data).hexdigest()


def _load_entry(entry):
    if not isinstance(entry, dict):
        raise RuncibleValidationError(msg=f"boot_scripts entry {entry!r} must be a mapping")
    unknown = set(entry) - _ALLOWED_KEYS
    if unknown:
        raise RuncibleValidationError(msg=f"boot_scripts entry has unknown keys {sorted(unknown)}")
    name = entry.get(BootScriptKeys.NAME)
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise RuncibleValidationError(msg=f"boot script name {name!r} must match {NAME_RE.pattern}")
    absent = entry.get(BootScriptKeys.ABSENT, False)
    if not isinstance(absent, bool):
        raise RuncibleValidationError(msg=f"boot script {name}: absent must be a boolean")
    if absent:
        extra = set(entry) - {BootScriptKeys.NAME, BootScriptKeys.ABSENT}
        if extra:
            raise RuncibleValidationError(msg=f"boot script {name} is declared absent but also sets {sorted(extra)}")
        return {BootScriptKeys.NAME: name, BootScriptKeys.ABSENT: True}

    has_content = BootScriptKeys.CONTENT in entry
    has_source = BootScriptKeys.SOURCE in entry
    if has_content == has_source:
        raise RuncibleValidationError(msg=f"boot script {name} needs exactly one of 'content' or 'source'")
    if has_content:
        content = entry[BootScriptKeys.CONTENT]
        if not isinstance(content, str):
            raise RuncibleValidationError(msg=f"boot script {name}: content must be a string")
        data = content.encode('utf-8')
    else:
        source = entry[BootScriptKeys.SOURCE]
        if not isinstance(source, str) or not source:
            raise RuncibleValidationError(msg=f"boot script {name}: source must be a file path")
        try:
            with open(os.path.expanduser(source), 'rb') as handle:
                data = handle.read()
        except OSError as e:
            raise RuncibleValidationError(msg=f"boot script {name}: cannot read source {source!r}: {e}")

    mode = normalize_mode(entry.get(BootScriptKeys.MODE, DEFAULT_MODE))
    run_on_apply = entry.get(BootScriptKeys.RUN_ON_APPLY, False)
    if not isinstance(run_on_apply, bool):
        raise RuncibleValidationError(msg=f"boot script {name}: run_on_apply must be a boolean")
    if run_on_apply and not int(mode, 8) & 0o100:
        raise RuncibleValidationError(msg=f"boot script {name}: run_on_apply needs an owner-executable mode, "
                                          f"got {mode}")
    digest = sha256_hex(data)
    pinned = entry.get(BootScriptKeys.SHA256)
    if pinned is not None and (not isinstance(pinned, str) or pinned.lower() != digest):
        raise RuncibleValidationError(msg=f"boot script {name}: content sha256 {digest} does not match pinned "
                                          f"{pinned!r}")
    return {
        BootScriptKeys.NAME: name,
        BootScriptKeys.ABSENT: False,
        'data': data,
        BootScriptKeys.SHA256: digest,
        BootScriptKeys.MODE: mode,
        BootScriptKeys.RUN_ON_APPLY: run_on_apply,
    }


class BootScripts(Module):
    module_name = 'boot_scripts'
    configuration_attributes = {
        BootScriptsResources.SCRIPTS: {
            'type': list,
            'sub_type': dict,
            'allowed_operations': [Op.ADD, Op.SET, Op.DELETE],
            'examples': [[{'name': 'ipv6-hardening.sh', 'source': 'files/ipv6-hardening.sh', 'mode': '0755',
                           'run_on_apply': True},
                          {'name': 'legacy.sh', 'absent': True}]],
            'description': "Scripts installed in the platform's boot-script directory. Each entry: name, exactly one "
                           "of content (string) or source (local file path, relative to the working directory), "
                           "mode (quoted octal, default '0755'), run_on_apply (bool), optional sha256 pin, or "
                           "absent: true to delete. Undeclared files are never touched."
        },
    }

    def __init__(self, config_dictionary: dict):
        super().__init__(config_dictionary)
        entries = getattr(self, BootScriptsResources.SCRIPTS, None) or []
        loaded = [_load_entry(e) for e in entries]
        names = [e[BootScriptKeys.NAME] for e in loaded]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise RuncibleValidationError(msg=f"boot_scripts declares {duplicates} more than once")
        self.scripts = loaded

    @classmethod
    def observed(cls, files):
        """Build a current-state instance from ``[{name, sha256, mode}]`` read off a device."""
        instance = cls({})
        instance.scripts = [{BootScriptKeys.NAME: f[BootScriptKeys.NAME],
                             BootScriptKeys.SHA256: f[BootScriptKeys.SHA256],
                             BootScriptKeys.MODE: f[BootScriptKeys.MODE].zfill(4)} for f in files]
        return instance

    def get(self, name):
        for entry in self.scripts:
            if entry[BootScriptKeys.NAME] == name:
                return entry
        return None

    def determine_needs(self, other):
        current = {e[BootScriptKeys.NAME]: e for e in (getattr(other, 'scripts', None) or [])}
        needs = []
        for want in self.scripts:
            name = want[BootScriptKeys.NAME]
            have = current.get(name)
            if want[BootScriptKeys.ABSENT]:
                if have is not None:
                    needs.append(Need(None, BootScriptsResources.SCRIPTS, Op.DELETE,
                                      value={BootScriptKeys.NAME: name}))
                continue
            full = {BootScriptKeys.NAME: name, BootScriptKeys.SHA256: want[BootScriptKeys.SHA256],
                    BootScriptKeys.MODE: want[BootScriptKeys.MODE],
                    BootScriptKeys.RUN_ON_APPLY: want[BootScriptKeys.RUN_ON_APPLY]}
            if have is None:
                needs.append(Need(None, BootScriptsResources.SCRIPTS, Op.ADD, value=full))
            elif have[BootScriptKeys.SHA256] != want[BootScriptKeys.SHA256]:
                needs.append(Need(None, BootScriptsResources.SCRIPTS, Op.SET, value=full))
            elif have[BootScriptKeys.MODE] != want[BootScriptKeys.MODE]:
                needs.append(Need(None, BootScriptsResources.SCRIPTS, Op.SET,
                                  value={BootScriptKeys.NAME: name, BootScriptKeys.MODE: want[BootScriptKeys.MODE]}))
        return needs

    def __eq__(self, other):
        def key(module):
            return sorted((e[BootScriptKeys.NAME], e.get(BootScriptKeys.SHA256), e.get(BootScriptKeys.MODE),
                           e.get(BootScriptKeys.ABSENT, False)) for e in (getattr(module, 'scripts', None) or []))
        return key(self) == key(other)
