#!/bin/sh
# Idempotent nftables (OpenWrt/ImmortalWrt fw4) DNAT/SNAT rules for Tmall Genie speakers.
#
# Usage:
#   PROXY_IP=192.168.1.50 ROUTER_IP=192.168.1.1 DEVICES="192.168.1.73 192.168.1.74" \
#     ssh root@192.168.1.1 'PROXY_IP=192.168.1.50 ROUTER_IP=192.168.1.1 DEVICES="192.168.1.73 192.168.1.74" sh -s' < deploy/router_rules.sh

set -eu

PROXY_IP="${PROXY_IP:?Set PROXY_IP to the host running genie-gateway (e.g. 192.168.1.50)}"
ROUTER_IP="${ROUTER_IP:?Set ROUTER_IP to your LAN router IP (e.g. 192.168.1.1)}"
DEVICES="${DEVICES:?Set DEVICES to space-separated speaker IPs (e.g. '192.168.1.73 192.168.1.74')}"
LAN_IFACE="${LAN_IFACE:-br-lan}"
GATEWAY_CIDR="${GATEWAY_CIDR:-59.82.112.0/23}"
GATEWAY_PORT="${GATEWAY_PORT:-8446}"

delete_by_prefix() {
  chain="$1"
  nft -a list chain inet fw4 "$chain" | grep 'comment "genie-bridge-' | sed -n 's/.*# handle \([0-9]*\)/\1/p' | while read -r h; do
    [ -n "$h" ] && nft delete rule inet fw4 "$chain" handle "$h"
  done
}

delete_by_prefix dstnat
delete_by_prefix srcnat

for ip in $DEVICES; do
  nft insert rule inet fw4 dstnat iifname "$LAN_IFACE" ip saddr "$ip" ip daddr "$GATEWAY_CIDR" tcp dport 443 dnat to "${PROXY_IP}:${GATEWAY_PORT}" comment "genie-bridge-gw-$ip"
  nft add rule inet fw4 srcnat ip saddr "$ip" ip daddr "$PROXY_IP" tcp dport "$GATEWAY_PORT" snat to "$ROUTER_IP" comment "genie-bridge-snat-$ip"
done

echo "Applied idempotent fw4 rules for devices: $DEVICES -> ${PROXY_IP}:${GATEWAY_PORT}"
