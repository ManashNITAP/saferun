#!/bin/sh
# Write the domain allowlist from SAFERUN_EGRESS_ALLOWLIST (comma separated), then
# run Squid in the foreground. Each entry must look like a domain name: anything
# else is refused, so the variable cannot inject Squid configuration.
set -eu

ALLOWLIST="${SAFERUN_EGRESS_ALLOWLIST:-pypi.org,files.pythonhosted.org}"
OUT=/tmp/allowed_domains.txt
: > "$OUT"

OLD_IFS=$IFS
IFS=','
for raw in $ALLOWLIST; do
    domain=$(printf '%s' "$raw" | tr -d ' ' | tr 'A-Z' 'a-z')
    [ -z "$domain" ] && continue
    case "$domain" in
        *[!a-z0-9.-]* | -* | *..*)
            echo "refusing invalid allowlist entry: $domain" >&2
            exit 1
            ;;
    esac
    printf '%s\n' "$domain" >> "$OUT"
done
IFS=$OLD_IFS

if [ ! -s "$OUT" ]; then
    echo "SAFERUN_EGRESS_ALLOWLIST is empty: nothing would be reachable" >&2
    exit 1
fi
echo "egress allowlist:" $(cat "$OUT") >&2

exec squid -N -f /etc/squid/squid.conf
