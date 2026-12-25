# Router Interception & TLS Certificate Setup

Stock Tmall Genie speakers expose no open LAN TCP/UDP services. To connect them to a local `genie-gateway` without modifying device firmware, traffic destined for the AliGenie cloud gateway (`g-aicloud.alibaba.com`, port `443`) is redirected at your LAN router.

## 1. Router Prerequisites (OpenWrt / ImmortalWrt `fw4`)

1. Disable software/hardware flow offloading so `nftables` NAT rules inspect all packets:
   ```sh
   uci set firewall.@defaults[0].flow_offloading=0
   uci set firewall.@defaults[0].flow_offloading_hw=0
   /etc/init.d/firewall reload
   ```
2. Disable ICMP redirects on the LAN bridge so speakers do not bypass the router:
   ```sh
   sysctl -w net.ipv4.conf.all.send_redirects=0
   sysctl -w net.ipv4.conf.br-lan.send_redirects=0
   ```
3. (Optional) Install `conntrack` to force immediate reconnect after applying rules:
   ```sh
   opkg update && opkg install conntrack
   ```

## 2. Applying DNAT + SNAT Rules

Both DNAT and SNAT are required when the speaker and gateway host reside in the same LAN subnet (hairpin NAT):

- **DNAT**: Redirect speaker TCP `443` traffic targeting `59.82.112.0/23` to `<PROXY_IP>:8446`.
- **SNAT**: Rewrite the source IP of redirected packets to `<ROUTER_IP>` so replies return through the router instead of going directly to the speaker (which would otherwise drop the unrecognized TCP reply).

Use the idempotent script provided in `deploy/router_rules.sh`:

```sh
ssh root@192.168.1.1 \
  'PROXY_IP=192.168.1.50 ROUTER_IP=192.168.1.1 DEVICES="192.168.1.73 192.168.1.74" sh -s' \
  < deploy/router_rules.sh
```

Then either power-cycle the speakers or flush their existing gateway connections:

```sh
ssh root@192.168.1.1 'conntrack -D -s 192.168.1.73 -p tcp --dport 443; conntrack -D -s 192.168.1.74 -p tcp --dport 443'
```

## 3. TLS Certificate Requirements

`genie-gateway` terminates TLS on port `8446` using the files configured by:

- `gateway.tls_cert` (or `GENIE_TLS_CERT`) — full certificate chain in PEM format
- `gateway.tls_key` (or `GENIE_TLS_KEY`) — matching private key in PEM format

The leaf certificate must include `DNS:g-aicloud.alibaba.com` in its Subject Alternative Name (SAN) and chain to a root CA trusted by your speaker's firmware trust store (or your own CA if you have root access to update `/etc/ssl/certs` on the device).

Place your files at `./certs/fullchain.pem` and `./certs/server.key` (ignored by `.gitignore`).
