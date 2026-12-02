# OpenVPN
## Giving internet access while on a restricted network
Scenario: 
* "A" has full internet access.
* "A" is on the same network as "B".
* "B" is restricted from internet access.

On "A" (internet unrestricted host) set up the OpenVPN:
```bash
openvpn --genkey secret /tmp/pivot.key
sudo openvpn --dev tun1 --ifconfig 10.8.0.1 10.8.0.2 --secret /tmp/pivot.key \
  --port 1194 --proto udp --keepalive 10 60 --daemon --log /tmp/pivot-server.log

sudo sysctl -w net.ipv4.ip_forward=1
sudo iptables -t nat -A POSTROUTING -o ens3 -j MASQUERADE
sudo iptables -A FORWARD -i tun1 -o ens3 -j ACCEPT
sudo iptables -A FORWARD -i ens3 -o tun1 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT


echo Move this key to the other server to /tmp/pivot.key
echo
cat /tmp/pivot.key
```

On "B" (restricted host):
```bash
vi /tmp/pivot.key

sudo nohup openvpn --remote 10.10.15.138 --dev tun --ifconfig 10.8.0.2 10.8.0.1 \
  --secret /tmp/pivot.key --port 1194 --proto udp \
  --redirect-gateway def1 --keepalive 10 60 &

```

