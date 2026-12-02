#!/bin/sh
set -eu

# Run on the Docker host. Protocol 186 identifies only routes managed by this helper.
container=${CODEARTS_BBR_CONTAINER:-coding2api}
hostname=${CODEARTS_BBR_HOSTNAME:-snap-access.cn-north-4.myhuaweicloud.com}
pid=$(docker inspect -f '{{.State.Pid}}' "$container" 2>/dev/null) || exit 0
[ "$pid" -gt 0 ] || exit 0
addresses=$(getent ahostsv4 "$hostname" | awk '{print $1}' | sort -u)
[ -n "$addresses" ] || exit 0
modprobe tcp_bbr
route=$(nsenter -t "$pid" -n ip -4 route show default | head -n 1)
gateway=$(printf '%s\n' "$route" | awk '{for(i=1;i<=NF;i++) if($i=="via") print $(i+1)}')
device=$(printf '%s\n' "$route" | awk '{for(i=1;i<=NF;i++) if($i=="dev") print $(i+1)}')
[ -n "$gateway" ] && [ -n "$device" ] || exit 0

for address in $addresses; do
    current=$(nsenter -t "$pid" -n ip -4 route show to "$address/32" proto 186)
    case "$current" in
        *"congctl lock bbr"*) continue ;;
    esac
    nsenter -t "$pid" -n ip -4 route replace "$address/32" via "$gateway" dev "$device" proto 186 congctl lock bbr
done
for previous in $(nsenter -t "$pid" -n ip -4 route show proto 186 | awk '{print $1}'); do
    address=${previous%/32}
    if ! printf '%s\n' "$addresses" | grep -Fxq "$address"; then
        nsenter -t "$pid" -n ip -4 route del "$previous" proto 186
    fi
done
