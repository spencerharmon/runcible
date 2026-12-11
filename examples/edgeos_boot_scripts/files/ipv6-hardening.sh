#!/bin/sh
# Example post-config script managed by runcible's boot_scripts module.
# EdgeOS runs every executable in /config/scripts/post-config.d/ after the
# configuration loads at boot; runcible also runs it once on apply
# (run_on_apply: true) so the rules are live without a reboot.
#
# Raw-table rules are evaluated before conntrack. Documentation prefixes only
# (RFC 3849 2001:db8::/32); replace with your own in a private config repo.
set -e

CHAIN=RUNCIBLE_V6_RAW

# Idempotent: (re)create our chain and hook it exactly once.
ip6tables -t raw -N "$CHAIN" 2>/dev/null || ip6tables -t raw -F "$CHAIN"
ip6tables -t raw -C PREROUTING -j "$CHAIN" 2>/dev/null || ip6tables -t raw -I PREROUTING 1 -j "$CHAIN"

# Drop deprecated type-0 routing headers.
ip6tables -t raw -A "$CHAIN" -m rt --rt-type 0 -j DROP
# Drop traffic claiming to come from the documentation prefix.
ip6tables -t raw -A "$CHAIN" -s 2001:db8::/32 -j DROP
