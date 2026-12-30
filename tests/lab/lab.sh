#!/bin/sh
# Test lab: the PBX configuration of this repository in a local FreeSWITCH container and the test
# phones in a second container that shares its network. Needs docker (or podman), ansible, internet
# access for the images. Nothing outside the lab is touched.
#
#   tests/lab/lab.sh up [-e hold_audio_mode=moh ...]     render the configuration and start FreeSWITCH
#   tests/lab/lab.sh hold <hold_audio_mode> [-e ...]     change the hold audio of the running lab
#   tests/lab/lab.sh test [pytest arguments]             run the live tests (default: all of them)
#   tests/lab/lab.sh cli '<fs_cli command>'              e.g. cli 'show channels'
#   tests/lab/lab.sh down                                remove the lab
set -eu
cd "$(dirname "$0")/../.."
repo=$(pwd)
engine=${LAB_ENGINE:-docker}
dir=${LAB_DIR:-${TMPDIR:-/tmp}/kntu-pbx-lab}
image=${LAB_FS_IMAGE:-docker.io/safarov/freeswitch:latest}
python=${LAB_PYTHON_IMAGE:-docker.io/library/python:3.9-slim}
ip=172.31.77.10

down() {
    $engine rm -f kntu-lab-calls kntu-lab-pbx >/dev/null 2>&1 || true
    $engine network rm kntu-lab >/dev/null 2>&1 || true
}

render() {
    target=$1
    shift
    ansible-playbook tests/lab/render.yml -e lab_dir="$target" -e ansible_host=$ip -e fs_internal_ip=$ip \
        -e esl_password=lab-only-password -e metrics_dir=/lab/state "$@" >"$target/render.log" ||
        { cat "$target/render.log"; exit 1; }
}

case "${1:-}" in
up)
    shift
    down
    run=$dir/run-$(date +%s)
    mkdir -p "$run/log" "$run/state" "$dir/pip"
    render "$run" "$@"
    echo "$run" >"$dir/current"
    $engine network create --subnet 172.31.77.0/24 kntu-lab >/dev/null
    $engine run -d --name kntu-lab-pbx --platform linux/amd64 --network kntu-lab --ip $ip \
        -v "$run/freeswitch:/etc/freeswitch" -v "$run/fs_cli.conf:/etc/fs_cli.conf:ro" -v "$run/log:/var/log/freeswitch" "$image" freeswitch -nonat >/dev/null
    # a login without -p also proves that the rendered fs_cli.conf works
    n=0
    until $engine exec kntu-lab-pbx fs_cli -x 'sofia status' 2>/dev/null | grep -q 'internal.*RUNNING'; do
        n=$((n + 1)); [ $n -lt 60 ] || { $engine logs --tail 30 kntu-lab-pbx; exit 1; }
        sleep 1
    done
    $engine run -d --name kntu-lab-calls --network container:kntu-lab-pbx -v "$repo:/repo:ro" -v "$run:/lab" \
        -v "$dir/pip:/pip" -e PYTHONPATH=/pip \
        -v "$repo/tests/lab/bin/podman:/usr/local/bin/podman:ro" \
        -e KNTU_CALLS_CONFIG=/lab/calls.json -e PYTHONDONTWRITEBYTECODE=1 \
        -e KNTU_PBX_HOST=$ip -e KNTU_SIP_PASSWORD=1234 -e PBX_SERVER=$ip \
        -e KNTU_CALLS_CLI="python3 /repo/Ansible/files/callcontrol/kntu_pbx_calls.py" "$python" \
        sh -c 'mkdir -p /var/lib/kntu-pbx/calls /run/kntu-pbx-calls
               exec python3 /repo/Ansible/files/callcontrol/kntu_pbx_calls.py serve' >/dev/null
    [ -d "$dir/pip/pytest" ] || $engine exec kntu-lab-calls pip install -q --disable-pip-version-check \
        --root-user-action=ignore --target /pip pytest
    echo "lab is up: $ip"
    ;;
hold)
    run=$(cat "$dir/current")
    mode=$2
    shift 2
    render "$run" -e hold_audio_mode="$mode" "$@"
    $engine exec kntu-lab-pbx fs_cli -x reloadxml
    ;;
test)
    shift
    $engine exec -w /repo kntu-lab-calls python3 -m pytest -p no:cacheprovider "${@:-tests}"
    ;;
cli) $engine exec kntu-lab-pbx fs_cli -x "$2" ;;
down) down ;;
*) sed -n '2,11p' "$0"; exit 2 ;;
esac
