# Orange Pi OLED Status Dashboard

An animated, multi-page live status dashboard for a **0.96" SSD1306 128x64 I2C OLED** (yellow top band, blue lower area) on an **Orange Pi 4 Pro** home server. It also reads the **DS3231 RTC** on the same header.

Pages rotate every 5 s with slide transitions, and an **ALERT** page takes over when something is wrong.

| Page | Shows |
|---|---|
| HOME | clock (from the DS3231), hostname, health summary |
| SYSTEM | CPU load per core, temperature, RAM, swap |
| STORAGE | eMMC + NVMe usage |
| SERVICES (2 pages) | 16 services checked by TCP port, systemd unit or Docker container (NAS/SMB, Nextcloud, Immich, Jellyfin, OMV, Vaultwarden, SearXNG, AdGuard, Uptime Kuma, Scrutiny, Tailscale ...) |
| LAB 24H | Gitea, Grafana, Prometheus, Suricata, Cowrie state + IDS alerts and honeypot sessions of the last 24 h |
| TOOLS | CyberChef, NetAlertX, BentoPDF, ConvertX, Excalidraw, linkding state |
| NETWORK | Wi-Fi network, Tailscale state, live up/down speed graph |
| CLOUD | public link status, NVMe health from Scrutiny, age of the last backup |
| NPU AI | animated neural-net graphic + stats from the NPU photo tagger |
| ACTIVITY / SECURITY / DOCKER | recent activity, SSH mode (key-only vs password), firewall, container list |
| ALERT | high temperature, full disk, service down, SSH password login enabled ... |

Optional AdGuard Home stats via `/etc/oled-dashboard.env` (`ADGUARD_USER`, `ADGUARD_PASS`, `chmod 600`).

## Hardware / wiring (Orange Pi 4 Pro 40-pin header)

| Module | Bus | Address |
|---|---|---|
| SSD1306 OLED (4 jumper wires: VCC 3.3V, GND, SDA, SCL) | `/dev/i2c-1` | `0x3C` |
| DS3231 RTC (plugged directly on the header) | `/dev/i2c-0` | `0x68` |

Enable the I2C overlays in `/boot/orangepiEnv.txt`, reboot, then check with `i2cdetect -y 0` and `i2cdetect -y 1`.

## Install

```bash
sudo apt install python3-pil python3-psutil i2c-tools
sudo pip3 install luma.oled smbus2 --break-system-packages
python3 oled_dashboard.py --test     # all pixels on, then text
sudo cp oled_dashboard.py /usr/local/bin/
sudo cp oled-dashboard.service /etc/systemd/system/ && sudo systemctl enable --now oled-dashboard
```

## Problems I hit and how they were fixed

| Problem | Fix |
|---|---|
| Two-colour panel (fixed yellow band on top) | Layout grid: page titles only in rows 0-15, data only in rows 16-63 |
| Full redraws at high FPS used CPU on a 4 GB board | 6 FPS when idle, 16 FPS only during animations |
| One slow check (Docker, Scrutiny API) froze the screen | Data is collected in a background thread; the drawing loop only reads cached values |
| New services kept being added to the server | `SERVICES` is one list (name, kind, target); a second services page was added (v3) |
| RTC time vs system time | Clock is read from the DS3231 so it is right even before the network/NTP is up |

Part of my [Orange Pi 4 Pro homelab](https://github.com/mahimaransara/orangepi-4-pro-homelab).
