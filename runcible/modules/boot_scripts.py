"""Declarative boot/post-config scripts (vendor-neutral).

Many network operating systems run every executable in a well-known directory
after the configuration is loaded at boot (EdgeOS/VyOS:
``/config/scripts/post-config.d``). Things the configuration language cannot
express -- raw-table ip(6)tables rules, sysctl tweaks, CVE mitigations -- live
there as small shell scripts. This module declares those files; the driver's
provider owns *where* the directory is and *how* bytes reach the device.

Schema::

    boot_scripts:
      scripts:
        - name: ipv6-hardening.sh        # file name inside the managed directory
          source: files/ipv6-hardening.sh  # local file (relative to the CWD) ...
          # content: |                   # ... or the script inline (exactly one of the two)
          #   #!/bin/sh
          mode: '0755'                   # octal STRING (quote it); default '0755'
          run_on_apply: true             # execute after install so it is live without reboot
      absent:
        - old-mitigation.sh              # files to delete if present

Semantics (the invariant the provider must keep):

* After apply, every declared script's on-device bytes, path and mode equal the
  declared source, so a second plan is empty.
* Only names listed in ``scripts`` or ``absent`` are ever touched. Any other
  file in the managed directory is left alone -- there is no implicit purge.
* ``run_on_apply`` scripts are executed (as root) only when their content was
  installed or replaced in this run; a mode-only fix does not re-run them.
"""
import hashlib
import re

from runcible.core.errors import RuncibleValidationError
from runcible.core.need import Need, NeedOperation as Op
from runcible.modules.module import Module


class BootScriptsResources(object):
    SCRIPTS = 'scripts'
    ABSENT = 'absent'


class BootScriptResources(object):
    NAME = 'name'
    CONTENT = 'content'
    SOURCE = 'source'
    MODE = 'mode'
    RUN_ON_APPLY = 'run_on_apply'


DEFAULT_MODE = 0o755
# A single path component, no hidden files, nothing a shell would expand.
NAME_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9._+-]{0,254}$')
_MODE_RE = re.compile(r'^0?[0-7]{3,4}$|^0o[0-7]{3,4}$')
_SCRIPT_KEYS = {BootScriptResources.NAME, BootScriptResources.CONTENT, BootScriptResources.SOURCE,
                BootScriptResources.MODE, BootScriptResources.RUN_ON_APPLY}


def validate_name(name):
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise RuncibleValidationError(
            msg=f"boot_scripts: invalid script name {name!r} (one path component of letters, digits, '._+-', "
                f"not starting with '.' or '-')")
    return name


def parse_mode(value):
    """Parse a declared mode (an octal string such as ``'0755'``) into an int."""
    if isinstance(value, bool) or not isinstance(value, str):
        raise RuncibleValidationError(
            msg=f"boot_scripts: mode {value!r} must be a quoted octal string such as '0755' "
                f"(an unquoted YAML number is ambiguous)")
    text = value.strip()
    if not _MODE_RE.match(text):
        raise RuncibleValidationError(msg=f"boot_scripts: mode {value!r} is not an octal permission string")
    mode = int(text[2:] if text.startswith('0o') else text, 8)
    if mode > 0o7777:
        raise RuncibleValidationError(msg=f"boot_scripts: mode {value!r} is out of range")
    return mode


def format_mode(mode):
    return format(mode, '04o')


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


class BootScript(object):
    """One script: desired (with ``content`` bytes) or observed (``content`` is None)."""

    def __init__(self, name, sha256, mode, content=None, run_on_apply=False):
        self.name = name
        self.sha256 = sha256
        self.mode = mode
        self.content = content
        self.run_on_apply = run_on_apply

    @classmethod
    def from_declaration(cls, item):
        if not isinstance(item, dict):
            raise RuncibleValidationError(msg=f"boot_scripts: each script must be a mapping, got {item!r}")
        unknown = set(item) - _SCRIPT_KEYS
        if unknown:
            raise RuncibleValidationError(msg=f"boot_scripts: unknown script keys {sorted(unknown)}")
        name = validate_name(item.get(BootScriptResources.NAME))
        has_content = item.get(BootScriptResources.CONTENT) is not None
        has_source = item.get(BootScriptResources.SOURCE) is not None
        if has_content == has_source:
            raise RuncibleValidationError(
                msg=f"boot_scripts: script {name} needs exactly one of 'content' or 'source'")
        if has_content:
            content = item[BootScriptResources.CONTENT]
            if not isinstance(content, str):
                raise RuncibleValidationError(msg=f"boot_scripts: content of {name} must be a string")
            data = content.encode('utf-8')
        else:
            source = item[BootScriptResources.SOURCE]
            if not isinstance(source, str):
                raise RuncibleValidationError(msg=f"boot_scripts: source of {name} must be a path string")
            try:
                with open(source, 'rb') as handle:
                    data = handle.read()
            except OSError as e:
                raise RuncibleValidationError(msg=f"boot_scripts: cannot read source {source!r} for {name}: {e}")
        mode = parse_mode(item.get(BootScriptResources.MODE, format_mode(DEFAULT_MODE)))
        run_on_apply = item.get(BootScriptResources.RUN_ON_APPLY, False)
        if not isinstance(run_on_apply, bool):
            raise RuncibleValidationError(msg=f"boot_scripts: run_on_apply of {name} must be true or false")
        if run_on_apply and not mode & 0o100:
            raise RuncibleValidationError(
                msg=f"boot_scripts: {name} has run_on_apply but mode {format_mode(mode)} is not owner-executable")
        return cls(name, sha256_hex(data), mode, content=data, run_on_apply=run_on_apply)

    def __eq__(self, other):
        return isinstance(other, BootScript) and (self.name, self.sha256, self.mode) == \
            (other.name, other.sha256, other.mode)

    def __repr__(self):
        return f"<BootScript {self.name} {format_mode(self.mode)} {self.sha256[:12]}>"


class BootScripts(Module):
    module_name = 'boot_scripts'
    configuration_attributes = {
        BootScriptsResources.SCRIPTS: {
            'type': list,
            'sub_type': dict,
            'allowed_operations': [Op.ADD, Op.SET],
            'examples': [[{'name': 'ipv6-hardening.sh', 'source': 'files/ipv6-hardening.sh', 'mode': '0755',
                           'run_on_apply': True}]],
            'description': "Scripts that must exist in the device's boot/post-config script directory: "
                           "{name, content | source, mode (quoted octal, default '0755'), run_on_apply}. "
                           "Content, path and mode are enforced; run_on_apply executes a script after it is "
                           "(re)installed so the effect is live without a reboot."
        },
        BootScriptsResources.ABSENT: {
            'type': list,
            'sub_type': str,
            'allowed_operations': [Op.DELETE],
            'examples': [['old-mitigation.sh']],
            'description': "Script names that must NOT exist in the managed directory. Files that are neither "
                           "declared in 'scripts' nor listed here are never touched."
        },
    }

    def __init__(self, config_dictionary: dict):
        super().__init__(config_dictionary)
        self.scripts = [BootScript.from_declaration(item)
                        for item in (getattr(self, BootScriptsResources.SCRIPTS, None) or [])]
        self.absent = [validate_name(name) for name in (getattr(self, BootScriptsResources.ABSENT, None) or [])]
        names = [s.name for s in self.scripts]
        duplicates = sorted({n for n in names + self.absent if (names + self.absent).count(n) > 1})
        if duplicates:
            raise RuncibleValidationError(
                msg=f"boot_scripts: names declared more than once (in scripts and/or absent): {duplicates}")

    @classmethod
    def observed(cls, scripts):
        """Current state: the managed files found on the device (``content`` unknown)."""
        state = cls({})
        state.scripts = list(scripts)
        return state

    def managed_names(self):
        return [s.name for s in self.scripts] + list(self.absent)

    def by_name(self):
        return {s.name: s for s in self.scripts}

    def determine_needs(self, other):
        current = other.by_name()
        needs = []
        for want in self.scripts:
            run = ', run' if want.run_on_apply else ''
            have = current.get(want.name)
            if have is None:
                needs.append(Need(want.name, BootScriptsResources.SCRIPTS, Op.ADD,
                                  value=f"install mode {format_mode(want.mode)} sha256 {want.sha256[:12]}{run}"))
            elif have.sha256 != want.sha256:
                needs.append(Need(want.name, BootScriptsResources.SCRIPTS, Op.SET,
                                  value=f"replace sha256 {have.sha256[:12]} -> {want.sha256[:12]} "
                                        f"mode {format_mode(want.mode)}{run}"))
            elif have.mode != want.mode:
                needs.append(Need(want.name, BootScriptsResources.SCRIPTS, Op.SET,
                                  value=f"chmod {format_mode(have.mode)} -> {format_mode(want.mode)}"))
        for name in self.absent:
            if name in current:
                needs.append(Need(name, BootScriptsResources.ABSENT, Op.DELETE, value='remove'))
        return needs
