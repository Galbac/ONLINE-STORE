import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("scenario", ["dns_pending", "new", "existing", "issuance_failure"])
def test_certbot_waits_for_both_hosts_and_signals_nginx_only_after_success(tmp_path, scenario):
    conf = tmp_path / "conf"
    (conf / "renewal").mkdir(parents=True)
    renewal = conf / "renewal/shop.example.conf"
    if scenario == "existing":
        renewal.write_text("real certificate")
    log = tmp_path / "calls"
    marker = conf / ".reload-required"
    script = (ROOT / "scripts/certbot.sh").read_text().replace("/etc/letsencrypt", str(conf))
    for name, command in {
        "python": 'echo "probe $*" >> "$LOG"; [ "$SCENARIO" != dns_pending ]',
        "certbot": 'echo "certbot $*" >> "$LOG"; [ "$SCENARIO" != issuance_failure ]',
        "sleep": 'echo "sleep $1" >> "$LOG"; exit 75',
    }.items():
        tool = tmp_path / name
        tool.write_text("#!/bin/sh\n" + command + "\n")
        tool.chmod(0o755)

    def run(mode):
        result = subprocess.run(
            ["sh", "-c", script],
            env={
                **os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                "DOMAIN_NAME": "shop.example", "API_DOMAIN": "api.shop.example",
                "CERTBOT_EMAIL": "audit@example.invalid", "SCENARIO": mode, "LOG": str(log),
            },
            timeout=5,
        )
        assert result.returncode == 75  # End the loop at the first sleep.
        return log.read_text().splitlines()

    calls = run(scenario)
    assert marker.exists() == (scenario == "new")
    if scenario == "existing":
        assert calls[0].startswith("certbot renew ")
        assert f"--deploy-hook touch {marker}" in calls[0]
        assert calls[1] == "sleep 43200"
        assert renewal.read_text() == "real certificate"
        return
    assert calls[0].endswith("shop.example api.shop.example")
    if scenario == "dns_pending":
        assert calls[1:] == ["sleep 300"]
    else:
        assert calls[1].startswith("certbot certonly ")
        assert "--webroot -w /var/www/certbot" in calls[1]
        assert "-d shop.example -d api.shop.example" in calls[1]
        assert "--email audit@example.invalid" in calls[1]
    if scenario == "issuance_failure":
        assert calls[-1] == "sleep 3600"
        run("new")
        assert marker.exists()
