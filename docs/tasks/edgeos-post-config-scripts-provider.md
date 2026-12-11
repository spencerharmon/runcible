# edgeos-post-config-scripts-provider

Vendor-neutral `boot_scripts` module (`runcible/modules/boot_scripts.py`) + EdgeOS
provider (`runcible/providers/edgeos/boot_scripts.py`, bound as
`EdgeOSDriver.module_provider_map["boot_scripts"]`) managing
`/config/scripts/post-config.d/`.

- Schema: `scripts: [{name, content|source, mode: '0755', run_on_apply}]`, `absent: [name]`.
  `source` is read as bytes relative to the CWD at document load. Mode must be a quoted octal string.
- cstate: `sudo test -d`, `sudo find <dir> -maxdepth 1 -type f -printf '%m %f\n'`, then
  `sudo sha256sum` of managed names only. Unmanaged files are never touched.
- Needs: `<name>.scripts.ADD` (missing), `.SET` (content -> reinstall, or mode-only -> chmod),
  `<name>.absent.DELETE`.
- Writes: base64 chunks via `printf '%s' '<b64>' >> /tmp/runcible-<tok>.b64`, `base64 -d`,
  `sudo install -o root -g root -m <mode>` to `<dir>/.<name>.runcible-new`, `sudo mv -f` over target,
  re-hash verify. Each command gets `; echo __BS_<tok>=${PIPESTATUS[0]}__` because configure mode
  exposes no exit status.
- `run_on_apply`: driver `post_exec_tasks` calls `provider.post_commit_tasks()` after
  commit/save/exit; runs only scripts whose content was (re)installed this run.
- Tests: `pytest -q runcible/providers/edgeos/test/test_edgeos_post_config_scripts.py`
  (fake host, real bash in tmp_path, Device e2e over FakeVyatta `shell=` hook when paramiko/colorama present).
