"""Declarative boot/post-config scripts (vendor-neutral).

Many network operating systems run every executable in a well-known directory
after the configuration has been loaded at boot (EdgeOS/VyOS:
``/config/scripts/post-config.d/``). Anything the configuration language itself
cannot express -- raw-table ``ip6tables`` rules, sysctl tweaks, one-off
mitigations -- is shipped as such a script. This module declares those scripts
so their bytes and permissions are managed like any other state; the driver's
provider decides WHERE they live on the device.

Document shape::

    boot_scripts:
      scripts:
        - name: ipv6-hardening.sh       # file name inside the scripts directory
          source: files/ipv6-hardening.sh   # OR  content: "#!/bin/sh\\n..."
          mode: '0755'                 # quoted octal string, default '0755'
          run_on_apply: true           # execute once after install (default false)
        - name: old-mitigation.sh
          absent: true                 # delete it from the device

Semantics:

* Only the scripts named here are managed. Every other file in the device's
  scripts directory is left untouched -- an undeclared script is never read,
  rewritten or deleted.
* A declared script converges when its on-device bytes equal the declared
  content and its permission bits equal ``mode``.
* ``absent: true`` is the ONLY way a script is deleted.
* ``source`` is a path to a file holding the content. Relative paths resolve
  against ``$RUNCIBLE_FILES_ROOT`` when set, otherwise against the current
  working directory (run runcible from the root of the config repository). The
  file is read once, when the desired state is loaded, and its exact bytes are
  shipped -- nothing is templated or interpolated.
* ``run_on_apply`` executes the script after it is (re)installed or its mode is
  corrected, so its effect is live without a reboot. Scripts must therefore be
  idempotent (they also run on every boot).
"""
import hashlib
import os
import re

from runcible.core.errors import RuncibleValidationError
from runcible.core.need import Need, NeedOperation as Op
from runcible.modules.module import Module

FILES_ROOT_ENV = 'RUNCIBLE_FILES_ROOT'
DEFAULT_MODE = '0755'

# A script name is a single path component made of shell-inert characters, so
# it can never escape the scripts directory or need quoting tricks on a device.
_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._+-]*$')
_MODE_RE = re.compile(r'^0?[0-7]{3,4}$')
_SCRIPT_KEYS = {'name', 'content', 'source', 'mode', 'run_on_apply', 'absent'}


class BootScriptsResources(object):
    SCRIPTS = 'scripts'


class BootScriptAction(object):
    """Values carried by ``scripts`` needs (``need.module`` is the script name)."""
    WRITE = 'write'   # content missing or different: install bytes + mode
    CHMOD = 'chmod'   # bytes identical, permission bits drifted
    DELETE = 'delete'  # declared absent and present on the device


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_mode(mode, name='script'):
    """Return ``mode`` as a canonical 4-digit octal string (``'0755'``).

    Only strings are accepted: YAML reads a bare ``0755`` as the integer 493 and
    ``755`` as 755, so an unquoted mode is ambiguous and rejected.
    """
    if isinstance(mode, bool) or not isinstance(mode, str) or not _MODE_RE.match(mode.strip()):
        raise RuncibleValidationError(
            msg=f"boot script {name}: mode {mode!r} must be a quoted octal string such as '0755'")
    return format(int(mode.strip(), 8), '04o')


def resolve_source(path):
    if os.path.isabs(path):
        return path
    root = os.environ.get(FILES_ROOT_ENV) or os.getcwd()
    return os.path.join(root, path)


def _load_script(spec):
    if not isinstance(spec, dict):
        raise RuncibleValidationError(msg=f"boot script entry {spec!r} must be a mapping")
    unknown = set(spec) - _SCRIPT_KEYS
    if unknown:
        raise RuncibleValidationError(msg=f"boot script entry has unknown keys {sorted(unknown)}")
    name = spec.get('name')
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise RuncibleValidationError(
            msg=f"boot script name {name!r} must be a plain file name ([A-Za-z0-9._+-], no '/')")
    for flag in ('run_on_apply', 'absent'):
        if flag in spec and not isinstance(spec[flag], bool):
            raise RuncibleValidationError(msg=f"boot script {name}: {flag} must be true or false")
    absent = spec.get('absent', False)
    has_content = 'content' in spec
    has_source = 'source' in spec
    if absent:
        if has_content or has_source or spec.get('run_on_apply'):
            raise RuncibleValidationError(
                msg=f"boot script {name}: absent: true cannot be combined with content/source/run_on_apply")
        return {'name': name, 'absent': True}
    if has_content == has_source:
        raise RuncibleValidationError(msg=f"boot script {name}: exactly one of 'content' or 'source' is required")
    if has_content:
        content = spec['content']
        if not isinstance(content, str):
            raise RuncibleValidationError(msg=f"boot script {name}: content must be a string")
        data = content.encode('utf-8')
    else:
        if not isinstance(spec['source'], str) or not spec['source']:
            raise RuncibleValidationError(msg=f"boot script {name}: source must be a file path")
        path = resolve_source(spec['source'])
        try:
            with open(path, 'rb') as handle:
                data = handle.read()
        except OSError as e:
            raise RuncibleValidationError(msg=f"boot script {name}: cannot read source {path}: {e}")
    return {
        'name': name,
        'absent': False,
        'content': data,
        'sha256': sha256_hex(data),
        'mode': normalize_mode(spec.get('mode', DEFAULT_MODE), name),
        'run_on_apply': bool(spec.get('run_on_apply', False)),
    }


class BootScripts(Module):
    module_name = 'boot_scripts'
    configuration_attributes = {
        BootScriptsResources.SCRIPTS: {
            'type': list,
            'sub_type': dict,
            'allowed_operations': [Op.SET, Op.DELETE],
            'examples': [[{'name': 'ipv6-hardening.sh', 'source': 'files/ipv6-hardening.sh',
                           'mode': '0755', 'run_on_apply': True}]],
            'description': "Scripts installed in the device's boot/post-config scripts directory. Each entry has "
                           "'name' plus either 'content' (inline text) or 'source' (file path, relative to "
                           "$RUNCIBLE_FILES_ROOT or the working directory), optional 'mode' (quoted octal, default "
                           "'0755') and 'run_on_apply' (execute after install), or 'absent: true' to delete it. "
                           "Undeclared scripts are never touched."
        },
    }

    def __init__(self, config_dictionary: dict):
        super().__init__(config_dictionary)
        self.scripts = [_load_script(s) for s in (getattr(self, BootScriptsResources.SCRIPTS, None) or [])]
        names = [s['name'] for s in self.scripts]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise RuncibleValidationError(msg=f"boot scripts declared more than once: {duplicates}")

    @classmethod
    def from_observed(cls, observed):
        """Build a current-state module from ``{name: {'sha256', 'mode'} | None}`` (None = absent)."""
        inst = cls({})
        inst.scripts = [
            {'name': name, 'absent': False, 'sha256': info['sha256'], 'mode': info['mode']}
            for name, info in sorted(observed.items()) if info is not None
        ]
        return inst

    def script(self, name):
        for spec in self.scripts:
            if spec['name'] == name:
                return spec
        return None

    def managed_names(self):
        return [s['name'] for s in self.scripts]

    def determine_needs(self, other):
        current = {s['name']: s for s in (getattr(other, BootScriptsResources.SCRIPTS, None) or [])
                   if not s.get('absent')}
        needs = []
        for spec in self.scripts:
            name = spec['name']
            have = current.get(name)
            if spec['absent']:
                if have is not None:
                    needs.append(Need(name, BootScriptsResources.SCRIPTS, Op.DELETE, value=BootScriptAction.DELETE))
                continue
            if have is None or have.get('sha256') != spec['sha256']:
                needs.append(Need(name, BootScriptsResources.SCRIPTS, Op.SET, value=BootScriptAction.WRITE))
            elif have.get('mode') != spec['mode']:
                needs.append(Need(name, BootScriptsResources.SCRIPTS, Op.SET, value=BootScriptAction.CHMOD))
        return needs

    def __eq__(self, other):
        def key(module):
            return sorted((s['name'], s.get('absent', False), s.get('sha256'), s.get('mode'))
                          for s in (getattr(module, BootScriptsResources.SCRIPTS, None) or []))
        return key(self) == key(other)
