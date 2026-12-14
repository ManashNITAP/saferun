# Egress proxy for allowlist-mode sandboxes (SPEC 8.11, ADR 0015).
# Squid only forwards to allowlisted domains and never to private/metadata IPs.
FROM alpine:3.21

RUN apk add --no-cache squid=6.12-r0 \
    # The config lives in the image; the allowlist is written at start-up into /tmp
    # (the container's root filesystem is read-only).
    && rm -f /etc/squid/squid.conf

COPY squid.conf /etc/squid/squid.conf
COPY entrypoint.sh /entrypoint.sh
RUN chmod 0555 /entrypoint.sh

# Squid's own unprivileged user; it never needs root (port 3128, no cache dir).
USER squid
EXPOSE 3128
ENTRYPOINT ["/entrypoint.sh"]
