#!/usr/bin/env bash
# Update an installed ZOE EMS (install_pi4.sh ran once) from this source tree. Offline: no apt, no pip.
#   sudo scripts/deploy_pi4.sh --package dist/zoe-ems-X.zpkg   units + config + code via zoe-ems-update (M6:
#                                                             signed package, A/B slot, health check, auto rollback)
#   sudo scripts/deploy_pi4.sh --dev-code      code copied straight into the active slot (development only)
#   --trust-key keys/zoe-sign.pub.pem          trust a package signing key (once)
#   --bench-config                             also install config/*.bench.yaml (old files kept as .bak-<time>)
#   --skip-tests
# Restart always boots Core into MAINTENANCE with the PCS stopped; the operator must Enable again.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo." >&2
    exit 1
fi
bench=0 tests=1 package="" dev=0 trust=""
while (( $# )); do
    case $1 in
        --bench-config) bench=1 ;;
        --skip-tests) tests=0 ;;
        --dev-code) dev=1 ;;
        --package) package=$(realpath "$2"); shift ;;
        --trust-key) trust=$(realpath "$2"); shift ;;
        *) echo "unknown option $1" >&2; exit 1 ;;
    esac
    shift
done
if [[ -z $package ]] && (( ! dev )); then
    echo "Code is installed only from a signed package: --package FILE.zpkg (or --dev-code on a dev bench)." >&2
    exit 1
fi
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
python=/opt/zoe-ems/venv/bin/python
[[ -x $python ]] || { echo "Run install_pi4.sh first." >&2; exit 1; }

if (( tests )); then
    echo "== unit tests"
    (cd "$project" && PYTHONDONTWRITEBYTECODE=1 "$python" -m unittest -q tests.test_phase1 tests.test_web tests.test_cloud tests.test_station tests.test_ops tests.test_update tests.test_profile)
fi

stamp=$(date +%Y%m%d-%H%M%S)
staging=$(mktemp -d)
trap 'rm -rf "$staging"' EXIT
cp -a /etc/zoe-ems/. "$staging/"
if (( bench )); then
    for config in site safety; do
        install -m 0640 -o root -g zoe-ems "$project/config/$config.bench.yaml" "$staging/$config.yaml"
    done
fi
echo "== validate config"
(cd "$project" && "$python" -c 'import sys; from pathlib import Path; from zoe_ems.config import load; load(Path(sys.argv[1]))' "$staging")

if [[ -n $trust ]]; then
    (cd "$project" && "$python" -m zoe_ems.update trust "$trust")
fi
if (( dev )); then
    echo "== install code (dev, unsigned)"
    rm -rf /opt/zoe-ems/zoe_ems.new
    while IFS= read -r -d '' source_file; do
        relative=${source_file#"$project/zoe_ems/"}
        install -D -m 0644 "$source_file" "/opt/zoe-ems/zoe_ems.new/$relative"
    done < <(find "$project/zoe_ems" -type f \( -name '*.py' -o -path "$project/zoe_ems/web/static/*" -o -path "$project/zoe_ems/profiles/*.yaml" \) -print0)
    target=$(readlink -f /opt/zoe-ems/zoe_ems || echo /opt/zoe-ems/zoe_ems)   # active slot if A/B is in use
    rm -rf "$target" && mv /opt/zoe-ems/zoe_ems.new "$target"
    if [[ -L /opt/zoe-ems/zoe_ems ]]; then echo "dev-$stamp" > "$(dirname "$target")/VERSION"; fi
fi

if (( bench )); then
    for config in site safety; do
        cp -p "/etc/zoe-ems/$config.yaml" "/etc/zoe-ems/$config.yaml.bak-$stamp"
        install -m 0640 -o root -g zoe-ems "$staging/$config.yaml" "/etc/zoe-ems/$config.yaml"
    done
fi
for name in zoe-ems-guard zoe-ems-core zoe-ems-web zoe-ems-config-apply zoe-ems-update-apply; do
    install -m 0644 "$project/systemd/$name.service" /etc/systemd/system/
done
install -m 0644 "$project/systemd/zoe-ems-config-apply.path" /etc/systemd/system/
install -m 0644 "$project/systemd/zoe-ems-update-apply.path" /etc/systemd/system/
# M7: failure reports, accounts, persistent bounded journal
install -m 0644 "$project/systemd/zoe-ems-failed@.service" /etc/systemd/system/
install -D -m 0644 "$project/systemd/sysusers.d/zoe-ems.conf" /etc/sysusers.d/zoe-ems.conf
systemd-sysusers /etc/sysusers.d/zoe-ems.conf
install -D -m 0644 "$project/systemd/journald.conf.d/zoe-ems.conf" /etc/systemd/journald.conf.d/zoe-ems.conf
install -d -m 2755 -g systemd-journal /var/log/journal
systemctl restart systemd-journald
# M2: self-signed TLS certificate for the Web (kept across deploys; delete tls/ to regenerate).
if [[ ! -f /etc/zoe-ems/tls/web.key ]]; then
    echo "== TLS certificate"
    install -d -m 0700 -o root -g root /etc/zoe-ems/tls
    host=$(hostname)
    ips=$(hostname -I | tr ' ' '\n' | grep -E '^[0-9.]+$' | sed 's/^/IP:/' | paste -sd, -)
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 \
        -subj "/CN=$host.local/O=ZOE EMS bench" \
        -addext "subjectAltName=DNS:$host.local,DNS:localhost,IP:127.0.0.1${ips:+,$ips}" \
        -keyout /etc/zoe-ems/tls/web.key -out /etc/zoe-ems/tls/web.crt 2>/dev/null
    chmod 0600 /etc/zoe-ems/tls/web.key
    openssl x509 -in /etc/zoe-ems/tls/web.crt -noout -fingerprint -sha256
fi
# M3: bench MQTT broker (stands in for EMS Cloud) + zoe-ems-cloud adapter. apt install mosquitto once.
cloud=0
if command -v mosquitto_passwd >/dev/null; then
    cloud=1
    echo "== MQTT broker + zoe-ems-cloud"
    install -d -m 0700 -o root -g root /etc/zoe-ems/cloud
    if [[ ! -f /etc/zoe-ems/cloud/cloud.yaml ]]; then
        gateway_pass=$(openssl rand -hex 16)
        openssl rand -hex 16 > /etc/zoe-ems/cloud/ems-cloud.pass
        rm -f /etc/mosquitto/zoe.passwd
        install -m 0640 -o root -g mosquitto /dev/null /etc/mosquitto/zoe.passwd
        mosquitto_passwd -b /etc/mosquitto/zoe.passwd gateway "$gateway_pass"
        mosquitto_passwd -b /etc/mosquitto/zoe.passwd cloud "$(cat /etc/zoe-ems/cloud/ems-cloud.pass)"
        printf 'site_id: bench\ntelemetry_s: 5\nbroker: {host: 127.0.0.1, port: 1883, user: gateway, password: "%s"}\n' \
            "$gateway_pass" > /etc/zoe-ems/cloud/cloud.yaml
        chmod 0600 /etc/zoe-ems/cloud/*
    fi
    if [[ ! -f /etc/zoe-ems/cloud/ems-station.pass ]]; then  # M4
        openssl rand -hex 16 > /etc/zoe-ems/cloud/ems-station.pass
        chmod 0600 /etc/zoe-ems/cloud/ems-station.pass
        mosquitto_passwd -b /etc/mosquitto/zoe.passwd station "$(cat /etc/zoe-ems/cloud/ems-station.pass)"
    fi
    chown root:mosquitto /etc/mosquitto/zoe.passwd
    chmod 0640 /etc/mosquitto/zoe.passwd
    install -m 0644 "$project/config/mosquitto-zoe.acl" /etc/mosquitto/zoe.acl
    install -d -m 0750 -o root -g mosquitto /etc/mosquitto/certs
    install -m 0644 /etc/zoe-ems/tls/web.crt /etc/mosquitto/certs/zoe.crt
    install -m 0640 -o root -g mosquitto /etc/zoe-ems/tls/web.key /etc/mosquitto/certs/zoe.key
    install -m 0644 "$project/config/mosquitto-zoe.conf" /etc/mosquitto/conf.d/zoe.conf
    install -m 0644 "$project/systemd/zoe-ems-cloud.service" /etc/systemd/system/
    systemctl restart mosquitto
fi
systemctl daemon-reload
# Start on boot: Core always boots into MAINTENANCE with the PCS stopped, so a power cut never
# leaves the site without Guard/Core and never restarts the PCS by itself.
systemctl enable zoe-ems-guard zoe-ems-core zoe-ems-web
systemctl enable --now zoe-ems-config-apply.path zoe-ems-update-apply.path

echo "== restart"
services="zoe-ems-guard zoe-ems-core zoe-ems-web"
if (( cloud )); then
    systemctl enable zoe-ems-cloud
    services="$services zoe-ems-cloud"
fi
if [[ -n $package ]]; then
    echo "== install package (zoe-ems-update)"
    (cd "$project" && "$python" -m zoe_ems.update install "$package")
else
    systemctl restart $services
fi
sleep 4
failed=0
for name in $services; do
    state=$(systemctl is-active "$name" || true)
    echo "$name: $state"
    [[ $state == active ]] || failed=1
done
if (( failed )); then
    echo "A service did not start. Previous code: /opt/zoe-ems/zoe_ems.old" >&2
    journalctl -u zoe-ems-core -n 20 --no-pager >&2
    exit 1
fi
if (( bench )); then  # the bench files are now running: record them as a managed version
    (cd /opt/zoe-ems && "$python" -m zoe_ems.cli config-adopt --note "deploy --bench-config $stamp") || true
fi
echo "Deployed. Web: https://$(hostname -I | cut -d' ' -f1):8443 . Core is in MAINTENANCE."
