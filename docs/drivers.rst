Driver Index
============

.. _cumulus_driver:

Cumulus
-------

.. runcible_driver:: cumulus

.. _edgeos_driver:

EdgeOS
------

Driver name ``edgeos`` (EdgeOS 1.x-3.x, Vyatta-derived). Protocols: ``ssh`` and
``serial``; both drive one persistent ``vbash`` session, so configure mode
(``configure`` -> ``set``/``delete`` -> ``commit`` -> ``save``) behaves the same
either way.

Modules: ``system``, ``users``, ``interfaces``, ``static_v4_routes``, ``bgp``,
``vyatta_config`` (raw ``set`` statements + exclusively-owned
``managed_paths``) and ``boot_scripts``.

boot_scripts
~~~~~~~~~~~~

Manages files in ``/config/scripts/post-config.d/``, which EdgeOS executes after
the configuration loads at every boot (``/config`` survives firmware upgrades).
Use it for what the configuration language cannot express: raw-table
``ip6tables`` hardening, CVE mitigations, sysctl tweaks.

.. code-block:: yaml

    boot_scripts:
      scripts:
        - name: ipv6-hardening.sh          # one path component
          source: files/ipv6-hardening.sh  # relative to the CWD; or inline `content: |`
          mode: '0755'                     # QUOTED octal; default '0755'
          run_on_apply: true               # execute after install, no reboot needed
      absent:
        - old-mitigation.sh                # deleted if present

Guarantees:

* After apply, each declared file's bytes (sha256), path and mode equal the
  declaration, and the next plan is empty.
* Only names in ``scripts`` or ``absent`` are read or written; any other file in
  the directory is never touched (no implicit purge).
* Content is sent base64-encoded in 512-character ``printf`` chunks to a private
  ``/tmp`` file, decoded with ``base64 -d``, installed as a root-owned dot-file
  in the target directory with ``sudo install -m <mode>`` and ``mv``-renamed over
  the target (atomic; the boot runner never sees a partial script). Quotes,
  ``$``, backticks and newlines in a script are never shell-interpolated.
* Every step's exit status is checked (vbash configure mode reports none of its
  own) and the file is re-hashed after writing.
* A mode-only drift is fixed with ``chmod`` and does not re-run the script.
* ``run_on_apply`` scripts run as root after ``commit``/``save``/``exit``, only
  when their content was installed or replaced in this run; a non-zero exit
  fails the apply. If a run failed, fix the script: the changed content is
  reinstalled and re-run on the next apply.

Example: ``examples/edgeos_boot_scripts/``.
