#!/bin/bash
# build-image.sh NAME standard|fast REGION ZONES    build the image from source and save it in YOUR AWS account
#
# Called by "ocs build-image". Starts a temporary server from the template ocs-NAME-builder-MODE-ZONE (official Ubuntu 24.04),
# which compiles Firedancer and shuts down. It is then saved as a private image and deleted. No SSH, no open port, no key.
set -euo pipefail
name=${1:-}; mode=${2:-}; region=${3:-}; zones=${4:-}
case $mode in standard|fast) ;; *) mode= ;; esac
[ -n "$mode" ] && [ -n "$region" ] && [ -n "$zones" ] || { sed -n '2,5p' "$0" >&2; exit 2; }
ec2() { aws ec2 --region "$region" --output text "$@"; }
id=
cleanup() { if [ -n "$id" ]; then ec2 terminate-instances --instance-ids "$id" >/dev/null && echo "temporary server $id deleted"; fi; }
trap cleanup EXIT
for ((i=0; i<zones; i++)); do    # not every zone has every server type
  id=$(ec2 run-instances --launch-template "LaunchTemplateName=ocs-$name-builder-$mode-$i,Version=\$Latest" \
    --query 'Instances[0].InstanceId') && break
done
[ -n "$id" ] || { echo "AWS refused the build server in every zone" >&2; exit 1; }
echo "building on $id, this takes about 10 minutes"
console=
for _ in $(seq 240); do     # AWS shows the console only while the server runs: keep the newest copy
  c=$(ec2 get-console-output --latest --instance-id "$id" --query Output 2>/dev/null || true); if [ ${#c} -gt 10 ]; then console=$c; fi
  if grep -qE 'OCS-BUILD-(OK|FAILED)' <<<"$console"; then break; fi
  s=$(ec2 describe-instances --instance-ids "$id" --query 'Reservations[0].Instances[0].State.Name'); [ "$s" = stopped ] && break; sleep 15
done
# the last lines can be missing when the server stopped between two looks: AWS still has them for a while
for _ in $(seq 12); do
  if grep -qE 'OCS-BUILD-(OK|FAILED)' <<<"$console"; then break; fi
  sleep 10; for o in "" --latest; do c=$(ec2 get-console-output $o --instance-id "$id" --query Output 2>/dev/null || true); if [ ${#c} -gt ${#console} ]; then console=$c; fi; done
done
grep -q OCS-BUILD-OK <<<"$console" || { tail -40 <<<"$console" >&2; echo "BUILD FAILED, no image saved" >&2; exit 1; }
for _ in $(seq 60); do s=$(ec2 describe-instances --instance-ids "$id" --query 'Reservations[0].Instances[0].State.Name'); [ "$s" = stopped ] && break; sleep 5; done
[ "$s" = stopped ] || { echo "the build server did not stop" >&2; exit 1; }
grep -oE '(mode|source|patch|compiler|firedancer) .*' <<<"$console" | tail -8 || true
ami=$(ec2 create-image --instance-id "$id" --name "ocs-$mode-$(date -u +%Y%m%d-%H%M%S)" --query ImageId \
  --tag-specifications "ResourceType=image,Tags=[{Key=ocs,Value=$mode}]" "ResourceType=snapshot,Tags=[{Key=ocs,Value=$mode}]")
echo "saving image $ami"; for _ in 1 2 3; do ec2 wait image-available --image-ids "$ami" && break; done
aws ssm --region "$region" put-parameter --name "/ocs/$name/image" --value "$ami" --overwrite >/dev/null
echo "image $ami is ready and will be used for the next emergency server (private to your account)"
