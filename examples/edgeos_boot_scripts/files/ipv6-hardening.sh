#!/bin/sh
# Example boot script: raw-table ip6tables drops. Idempotent: flushes its own
# chain and re-adds the rules, so running it on every boot/apply is safe.
set -e
CHAIN=RUNCIBLE_V6_RAW
ip6tables -t raw -N "$CHAIN" 2>/dev/null || ip6tables -t raw -F "$CHAIN"
# Type 0 routing header (RFC 5095)
ip6tables -t raw -A "$CHAIN" -m rt --rt-type 0 -j DROP
# Documentation prefix as a bogon source (RFC 3849)
ip6tables -t raw -A "$CHAIN" -s 2001:db8::/32 -j DROP
ip6tables -t raw -C PREROUTING -j "$CHAIN" 2>/dev/null || ip6tables -t raw -I PREROUTING -j "$CHAIN"
