# A read-only view of this host's Docker API for Uptime Kuma's container monitors: container
# listing and inspection only (GET /containers/...), no changes (POST=0). Deployed with
# deploy/deploy-app.sh with EXTRA="mount=/var/run/docker.sock:/var/run/docker.sock:ro" (plus a
# network or a firewalled PUBLISH), and rebuilt weekly like everything else. Inspection includes
# containers' environment, so keep its reach to the monitoring host only: ALLOW_FROM (addresses or
# CIDRs, space-separated) makes the proxy itself refuse every other client, for hosts without a
# firewall of their own. The default is loopback only (fail closed), so every client gets a 403 until
# /etc/agents/docker-socket-proxy.env on the host sets ALLOW_FROM to the monitor's address, e.g.
# the kuma network's subnet where Kuma shares a network with the proxy; elsewhere the monitoring host's /32.
FROM tecnativa/docker-socket-proxy:latest

ARG PATCHED_AT=unknown
ARG REVISION=unknown
ENV CONTAINERS=1 POST=0 TZ=America/New_York ALLOW_FROM="127.0.0.1/32 ::1/128"
RUN echo "Patching the base OS ($PATCHED_AT)" && apk upgrade --no-cache && apk add --no-cache tzdata \
 && sed -i 's|^\(    bind \${BIND_CONFIG}\)$|\1\n    http-request deny deny_status 403 unless { src "${ALLOW_FROM[*]}" }|' \
      /usr/local/etc/haproxy/haproxy.cfg.template \
 && grep -q 'unless { src "${ALLOW_FROM\[\*\]}" }' /usr/local/etc/haproxy/haproxy.cfg.template
