#!/bin/bash
# install.sh: install the guard on the validator machine (as root). Write /etc/ocs/guard.json first, see the examples.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
[ -r /etc/ocs/guard.json ] || { echo "write /etc/ocs/guard.json first (examples: $here/guard.*.example.json)" >&2; exit 1; }
if grep -qE '<[A-Z_0-9]+>' /etc/ocs/guard.json; then echo "/etc/ocs/guard.json still contains <PLACEHOLDERS>" >&2; exit 1; fi
python3 -I -c 'import json;json.load(open("/etc/ocs/guard.json"))'
# the service cannot see home folders (ProtectHome): a junk key in there would make every switch fail, and the guard would kill the validator
if grep -qE '(^|[^A-Za-z0-9_.-])/(home|root|run/user)/' /etc/ocs/guard.json; then
  echo "guard.json uses a file under /home, /root or /run/user, which the guard cannot read. Copy the junk key to /etc/ocs/ and use that path." >&2; exit 1; fi
install -d /opt/ocs/guard; install -m 644 "$here/logic.py" "$here/ocs_guard.py" /opt/ocs/guard/
install -m 644 "$here/ocs-guard.service" /etc/systemd/system/; systemctl daemon-reload
if [ "${1:-}" = --dry-run ]; then exec python3 -I /opt/ocs/guard/ocs_guard.py /etc/ocs/guard.json --dry-run; fi
systemctl enable -q ocs-guard; systemctl restart ocs-guard; sleep 2; systemctl --no-pager -n 5 status ocs-guard
