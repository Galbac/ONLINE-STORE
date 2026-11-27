import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("scenario", ["new", "existing", "issuance_failure"])
def test_ssl_bootstrap_uses_shared_volume_and_recovers_after_ca_failure(tmp_path, scenario):
    tools = tmp_path / "bin"
    tools.mkdir()
    volume = tmp_path / "volume"
    certificate = volume / "live/grocery-audit.local"
    log = tmp_path / "docker-calls.jsonl"
    if scenario == "existing":
        certificate.mkdir(parents=True)
        (certificate / "fullchain.pem").write_text("existing-certificate")
        (certificate / "privkey.pem").write_text("existing-key")
    docker = tools / "docker"
    docker.write_text(f"#!{sys.executable}\n" + '''
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['DOCKER_CALLS'], 'a') as log: log.write(json.dumps(args)+'\\n')
if 'run' not in args: sys.exit(0)
entry = args[args.index('--entrypoint')+1]
if entry == 'certbot':
    if os.environ['SSL_SCENARIO'] == 'issuance_failure': sys.exit(4)
    directory = Path(os.environ['FAKE_VOLUME'])/'live/grocery-audit.local'
    directory.mkdir(parents=True)
    (directory/'fullchain.pem').write_text('issued-certificate')
    (directory/'privkey.pem').write_text('issued-key')
    sys.exit(0)
command = args[args.index('-c')+1].replace('/etc/letsencrypt', os.environ['FAKE_VOLUME'])
if '-v' in args:
    source = args[args.index('-v')+1].split(':')[0]
    command = command.replace('/bootstrap', source)
sys.exit(subprocess.run(['sh','-c',command,'sh',args[-1]]).returncode)
''')
    docker.chmod(0o755)
    env = {
        **os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
        "DOMAIN_NAME": "grocery-audit.local", "CERTBOT_EMAIL": "audit@example.invalid",
        "DOCKER_CALLS": str(log), "FAKE_VOLUME": str(volume), "SSL_SCENARIO": scenario,
    }
    result = subprocess.run(["sh", str(ROOT / "scripts/init_ssl.sh")], env=env, capture_output=True, text=True, timeout=15)
    assert (certificate / "privkey.pem").exists()
    assert (certificate / "fullchain.pem").exists()
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    issuance = [args for args in calls if "certonly" in args]
    assert bool(issuance) == (scenario != "existing")
    if issuance:
        assert issuance[0][issuance[0].index("--entrypoint") + 1] == "certbot"
        assert "--webroot" in issuance[0]
    if scenario == "issuance_failure":
        assert result.returncode != 0
        assert "finished successfully" not in result.stdout
        assert "BEGIN CERTIFICATE" in (certificate / "fullchain.pem").read_text()
        assert not any("exec" in args and "reload" in args for args in calls)
        assert (volume / ".bootstrap-grocery-audit.local").exists()
        retried = subprocess.run(["sh", str(ROOT / "scripts/init_ssl.sh")],
                                 env={**env, "SSL_SCENARIO": "new"}, capture_output=True, text=True, timeout=15)
        assert retried.returncode == 0, retried.stderr
        assert (certificate / "fullchain.pem").read_text() == "issued-certificate"
        assert not (volume / ".bootstrap-grocery-audit.local").exists()
        retried_calls = [json.loads(line) for line in log.read_text().splitlines()]
        assert sum("certonly" in args for args in retried_calls) == 2
    else:
        assert result.returncode == 0, result.stderr
        assert any(args[-3:] == ["up", "-d", "certbot"] for args in calls)
        if scenario == "new":
            assert any("exec" in args and "reload" in args for args in calls)
