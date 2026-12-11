Driver Index
============

.. _cumulus_driver:

Cumulus
-------

.. runcible_driver:: cumulus

.. _edgeos_driver:

EdgeOS
------

EdgeOS (Vyatta-derived) devices are managed over one persistent ``vbash``
session, via ``ssh`` or a ``serial`` console. Configuration is read with
``show configuration commands`` and changed with ``set``/``delete`` inside
``configure``, then ``commit`` and ``save``.

boot_scripts
************

``boot_scripts`` manages files in ``/config/scripts/post-config.d/``. EdgeOS
runs these after it loads the configuration at boot, and ``/config`` survives
firmware upgrades. Use it for effects the configuration tree cannot express,
such as ip6tables raw-table rules.

.. code-block:: yaml

    boot_scripts:
      scripts:
      - name: ipv6-hardening.sh
        source: files/ipv6-hardening.sh   # relative to runcible's working directory
        mode: '0755'                      # quoted octal string; default '0755'
        run_on_apply: true                # execute once after (re)install
      - name: inline.sh
        content: |
          #!/bin/sh
          echo "quotes, $ and newlines are safe"
      - name: old.sh
        absent: true                      # deleted if present

* **Current state**: each regular file's sha256 and octal mode, read with
  ``sudo -n sha256sum`` / ``sudo -n stat``. Needs are ``ADD`` (missing),
  ``SET`` (content differs; a mode-only difference just changes the mode) and
  ``DELETE`` (present but declared ``absent``). Files the document does not
  name are never modified.
* **Apply**: runs in op mode *after* ``commit``/``save``/``exit``, so each
  command's exit status is checked and a ``run_on_apply`` script sees the
  committed firewall, the same as at boot. Content is base64-encoded and sent
  in single-quoted chunks to a private staging file. It is then decoded with
  ``base64 -d``, installed with ``sudo -n install -m <mode>`` as a dot-file in
  the directory, and renamed into place with ``mv`` (atomic). Every change is
  re-listed and verified by sha256 and mode before it counts as done.
* **Requirements**: the login user must be able to run ``sudo -n``. This is
  the default for EdgeOS ``admin``-level users.
* Optional ``sha256`` on an entry pins its content, so validation fails if the
  source file changes unexpectedly.

See ``examples/edgeos_boot_scripts/``.

.. runcible_driver:: edgeos
