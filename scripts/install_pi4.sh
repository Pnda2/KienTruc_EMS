#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo on Debian 13 aarch64."
    exit 1
fi
source /etc/os-release
if [[ $ID != debian || $VERSION_ID != 13 || $(uname -m) != aarch64 ]]; then
    echo "Expected Debian 13 aarch64."
    exit 1
fi

project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
apt-get update
apt-get install -y python3-venv python3-yaml python3-serial python3-libgpiod gpiod tzdata

getent group zoe-ems >/dev/null || groupadd --system zoe-ems
getent group gpio >/dev/null || groupadd --system gpio
for account in zoe-ems-core zoe-ems-guard; do
    id "$account" >/dev/null 2>&1 || useradd --system --gid zoe-ems --no-create-home --shell /usr/sbin/nologin "$account"
done

install -d -m 0755 /opt/zoe-ems /etc/zoe-ems
install -d -m 0750 -o zoe-ems-core -g zoe-ems /var/lib/zoe-ems
python3 -m venv --system-site-packages /opt/zoe-ems/venv

while IFS= read -r -d '' source_file; do
    relative=${source_file#"$project/"}
    install -D -m 0644 "$source_file" "/opt/zoe-ems/$relative"
done < <(find "$project/zoe_ems" -type f \( -name '*.py' -o -path "$project/zoe_ems/web/static/*" \) -print0)

for config in site.yaml safety.yaml; do
    if [[ ! -e /etc/zoe-ems/$config ]]; then
        install -m 0640 -o root -g zoe-ems "$project/config/$config" /etc/zoe-ems/
    fi
done

cat > /etc/udev/rules.d/70-zoe-ems-gpio.rules <<'RULE'
SUBSYSTEM=="gpio", KERNEL=="gpiochip*", GROUP="gpio", MODE="0660"
RULE
udevadm control --reload
udevadm trigger --subsystem-match=gpio --action=add

for name in zoe-ems-guard zoe-ems-core zoe-ems-web; do
    install -m 0644 "$project/systemd/$name.service" /etc/systemd/system/
done

cd /opt/zoe-ems
venv/bin/python -c 'import gpiod, serial, yaml; from pathlib import Path; from zoe_ems.config import load; assert hasattr(gpiod, "request_lines"); load(Path("/etc/zoe-ems"))'
systemd-analyze verify /etc/systemd/system/zoe-ems-guard.service /etc/systemd/system/zoe-ems-core.service /etc/systemd/system/zoe-ems-web.service
systemctl daemon-reload
echo "Installed. Configure site.yaml before starting Core and Guard. Web is optional."
