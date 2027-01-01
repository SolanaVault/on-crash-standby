#!/bin/bash
# install.sh: install the guard on the validator machine (as root). Write /etc/ocs/guard.json first, see the examples.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
[ -r /etc/ocs/guard.json ] || { echo "write /etc/ocs/guard.json first (examples: $here/guard.*.example.json)" >&2; exit 1; }
if grep -qE '<[A-Z_0-9]+>' /etc/ocs/guard.json; then echo "/etc/ocs/guard.json still contains <PLACEHOLDERS>" >&2; exit 1; fi
python3 -I -c 'import json;json.load(open("/etc/ocs/guard.json"))'
install -d /opt/ocs/guard; install -m 644 "$here/logic.py" "$here/ocs_guard.py" /opt/ocs/guard/
install -m 644 "$here/ocs-guard.service" /etc/systemd/system/; systemctl daemon-reload
if [ "${1:-}" = --dry-run ]; then exec python3 -I /opt/ocs/guard/ocs_guard.py /etc/ocs/guard.json --dry-run; fi
if [ "${1:-}" = --test-switch ]; then      # the same environment and limits as the service, not those of your shell
  exec systemd-run -q --wait --pipe --collect -p MemoryDenyWriteExecute=yes /usr/bin/python3 -I /opt/ocs/guard/ocs_guard.py /etc/ocs/guard.json --test-switch; fi
# a guard that is not running has not watched: what an earlier run or dry run left behind says nothing about the votes
systemctl is-active -q ocs-guard || rm -f "$(python3 -I -c 'import json;print(json.load(open("/etc/ocs/guard.json")).get("state_file","/run/ocs-guard/last-vote"))')"
systemctl enable -q ocs-guard; systemctl restart ocs-guard; sleep 2; systemctl --no-pager -n 5 status ocs-guard
