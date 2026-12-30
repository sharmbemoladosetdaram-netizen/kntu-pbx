#!/bin/sh
# End-to-end test of the alerting: real Prometheus, Loki and Grafana with the provisioned rules, the
# alert mailer and a local SMTP server. No mail leaves the lab. Takes about 20 minutes, because the
# rules wait as long as in production.   Usage: tests/lab/alerting.sh
set -eu
cd "$(dirname "$0")/../.."
repo=$(pwd)
engine=${LAB_ENGINE:-docker}
dir=${LAB_DIR:-${TMPDIR:-/tmp}/kntu-pbx-lab}/alerting-$(date +%s)
python=${LAB_PYTHON_IMAGE:-docker.io/library/python:3.9-slim}
grafana=${LAB_GRAFANA_IMAGE:-docker.io/grafana/grafana:11.4.0}
prometheus=${LAB_PROMETHEUS_IMAGE:-docker.io/prom/prometheus:v3.1.0}
loki=${LAB_LOKI_IMAGE:-docker.io/grafana/loki:3.3.2}

cleanup() {
    $engine rm -f kntu-alert-grafana kntu-alert-prometheus kntu-alert-loki kntu-alert-lab >/dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup
mkdir -p "$dir/provisioning/alerting"
cp -R Ansible/files/monitoring/grafana/provisioning/datasources "$dir/provisioning/"
ansible-playbook tests/lab/render_alerting.yml -e lab_dir="$dir" -e ansible_host=127.0.0.1 -e grafana_admin_password=lab \
    -e esl_password=lab-only-password -e alert_email_token=lab-token -e '{"alert_email_enabled": true,
    "alert_email_smtp_host": "127.0.0.1", "alert_email_smtp_port": 2525, "alert_email_smtp_tls": "none",
    "alert_email_from": "pbx@example.org", "alert_email_recipients": ["ops@example.org"],
    "alert_email_test_recipient": "qa@example.org"}' >"$dir/render.log" || { cat "$dir/render.log"; exit 1; }

$engine run -d --name kntu-alert-lab -v "$repo:/repo:ro" -v "$dir:/lab" -e KNTU_ALERTD_CONFIG=/lab/alertd.json \
    -e PYTHONDONTWRITEBYTECODE=1 "$python" sleep 2400 >/dev/null
net="--network container:kntu-alert-lab"
$engine run -d --name kntu-alert-loki $net -v "$repo/Ansible/files/monitoring/loki/loki-config.yml:/etc/loki/loki-config.yml:ro" \
    "$loki" -config.file=/etc/loki/loki-config.yml >/dev/null
$engine run -d --name kntu-alert-prometheus $net \
    -v "$repo/Ansible/files/monitoring/prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
    "$prometheus" --config.file=/etc/prometheus/prometheus.yml --web.listen-address=127.0.0.1:9090 >/dev/null
$engine run -d --name kntu-alert-grafana $net --env-file "$dir/grafana.env" -v "$dir/provisioning:/etc/grafana/provisioning:ro" \
    "$grafana" >/dev/null
$engine exec kntu-alert-lab python3 /repo/tests/lab/alerting_e2e.py || { $engine logs --tail 40 kntu-alert-grafana; exit 1; }
