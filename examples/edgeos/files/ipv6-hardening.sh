#!/bin/sh
# Example post-config.d script: drop dangerous IPv6 traffic in the raw table
# before conntrack. Idempotent: the chain is flushed and rebuilt each run.
set -e
CHAIN=RUNCIBLE_V6_RAW
ip6tables -t raw -N "$CHAIN" 2>/dev/null || ip6tables -t raw -F "$CHAIN"
# Type 0 routing header (RFC 5095).
ip6tables -t raw -A "$CHAIN" -m rt --rt-type 0 -j DROP
# Documentation prefix as an example bogon source.
ip6tables -t raw -A "$CHAIN" -s 2001:db8::/32 -j DROP
ip6tables -t raw -C PREROUTING -j "$CHAIN" 2>/dev/null || ip6tables -t raw -I PREROUTING -j "$CHAIN"
