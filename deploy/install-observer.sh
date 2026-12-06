#!/usr/bin/env bash
set -Eeuo pipefail

base=/opt/oracle-automations
if [[ $EUID -ne 0 ]]; then
  printf '%s\n' 'Run this installer as root with sudo.' >&2
  exit 1
fi

exec 9>"$base/update.lock"
flock 9
release=$(readlink -f "$base/current")
if [[ "$release" != "$base"/releases/* || ! -f "$release/deploy/observer_agent.py" ]]; then
  printf '%s\n' 'Deploy the monitor revision before installing its host agent.' >&2
  exit 1
fi

install -d -o root -g root -m 0755 "$base/observer"
install -o root -g root -m 0644 "$release/deploy/observer_agent.py" "$base/observer_agent.py"
install -o root -g root -m 0644 "$release/deploy/oracle-automations-observer.service" \
  /etc/systemd/system/oracle-automations-observer.service
systemctl daemon-reload
systemctl enable oracle-automations-observer.service
systemctl restart oracle-automations-observer.service
systemctl is-active oracle-automations-observer.service
