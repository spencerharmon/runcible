Driver Index
============

.. _cumulus_driver:

Cumulus
-------

.. runcible_driver:: cumulus

.. _edgeos_driver:

EdgeOS
------

Ubiquiti EdgeOS / Vyatta-derived routers. State is read from
``show configuration commands`` and applied inside one interactive ``vbash``
configure session (``configure`` -> ``set``/``delete`` -> ``commit`` -> ``save``
-> ``exit``) over ``ssh`` or ``serial``. Modules: ``system``, ``users``,
``interfaces``, ``static_v4_routes``, ``bgp``, ``vyatta_config`` and
``boot_scripts``.

boot_scripts
^^^^^^^^^^^^

Manages executables in ``/config/scripts/post-config.d/`` -- the directory
EdgeOS runs after loading its configuration at every boot (and which survives
firmware upgrades). Use it for state the configuration language cannot express,
e.g. raw-table ``ip6tables`` rules.

Each entry of ``scripts`` has:

* ``name`` -- plain file name inside the directory (``[A-Za-z0-9._+-]``, no ``/``).
* ``content`` (inline text) **or** ``source`` (path to a file; relative paths
  resolve against ``$RUNCIBLE_FILES_ROOT``, else the working directory). The
  exact bytes are shipped, nothing is templated.
* ``mode`` -- quoted octal string, default ``'0755'`` (an unquoted YAML ``0755``
  is an integer and is rejected).
* ``run_on_apply`` -- execute the script (``sudo <path>``) after commit whenever
  it was installed or its mode fixed, so the effect is live without a reboot.
  Scripts must be idempotent.
* ``absent: true`` -- delete the script. This is the only way a script is removed.

Scripts the document does not name are never read, rewritten or deleted.

Behaviour: cstate is ``sudo stat -c %a`` + ``sudo sha256sum`` of each managed
name. A missing/changed file is transferred base64-encoded in bounded
``printf '%s'`` chunks (no script byte ever reaches a shell command line),
decoded with ``base64 -d``, staged with ``sudo install -m <mode>`` next to the
directory and atomically ``mv``'d into place. A mode-only drift is a
``chmod``. Every fix is verified by re-reading hash and mode, because
configure-mode ``vbash`` reports no exit status. A second plan after apply is
empty.

.. code-block:: yaml

    erlite:
      meta:
        device:
          driver: edgeos
          default_management_protocol: ssh
          ssh:
            hostname: 192.0.2.1
            username: ubnt
      boot_scripts:
        scripts:
          - name: ipv6-hardening.sh
            source: files/ipv6-hardening.sh
            mode: '0755'
            run_on_apply: true
          - name: legacy-workaround.sh
            absent: true

See ``examples/edgeos/`` for a runnable document.
