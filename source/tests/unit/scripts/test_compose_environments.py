import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.skipif(not shutil.which("docker"), reason="Docker Compose CLI required")
def test_server_stacks_do_not_use_local_settings_or_share_storage(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("POSTGRES_DB", "local-only")
    monkeypatch.setenv("POSTGRES_USER", "local-only")
    monkeypatch.setenv("POSTGRES_PASSWORD", "local-only")
    secrets = ("JWT_SECRET_KEY", "PASSWORD_RESET_TOKEN_SECRET", "HEALTH_INTERNAL_TOKEN")
    for key in secrets:
        monkeypatch.setenv(key, "local-only")
    monkeypatch.setenv("PUBLIC_PROXY_NETWORK", "test-proxy")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("compose.sh", "compose-shared.sh", "create_server_env.sh"):
        shutil.copy(ROOT / "scripts" / name, scripts)
    for path in ROOT.glob("docker-compose.*.yml"):
        shutil.copy(path, tmp_path)

    (tmp_path / ".env").write_text(
        "POSTGRES_PASSWORD=local-only\nPOSTGRES_IMAGE=local-image\nSITE_DOMAIN=local.invalid\n"
    )
    configs = {}
    for stage in ("test", "prod"):
        shutil.copy(ROOT / f".env.{stage}.example", tmp_path)
        create = [scripts / "create_server_env.sh", stage]
        subprocess.run(create, check=True)
        env_file = tmp_path / f".env.{stage}"
        original = env_file.read_bytes()
        assert env_file.stat().st_mode & 0o077 == 0
        assert subprocess.run(create, capture_output=True).returncode != 0
        assert original == env_file.read_bytes()
        config = json.loads(subprocess.check_output([scripts / "compose.sh", stage, "config", "--format", "json"]))
        configs[stage] = config
        services = config["services"]
        api = services["api"]["environment"]
        assert api["SERVER_STAGE"] == stage
        assert api["APP_ENV"] == ("production" if stage == "prod" else "test")
        shared = json.loads(subprocess.check_output(
            [scripts / "compose-shared.sh", stage, "config", "--format", "json"]
        ))
        shared_api = shared["services"]["api"]["environment"]
        for stack in (config, shared):
            mounts = [(name, volume) for name, service in stack["services"].items()
                      for volume in service.get("volumes", []) if volume["target"] == "/run/pobeda/fcm"]
            assert len(mounts) == 1
            name, mount = mounts[0]
            assert name == "api" and mount["read_only"]
            assert Path(mount["source"]).resolve() == (tmp_path / "secrets" / stage / "fcm").resolve()
            env = stack["services"]["api"]["environment"]
            assert env["WEB_PUSH_ENABLED"] == "false"
            assert not env.get("FCM_PROJECT_ID") and not env.get("GOOGLE_APPLICATION_CREDENTIALS")
        for key in ("APP_ENV", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD", *secrets):
            assert shared_api[key] == api[key]
        assert api["POSTGRES_PASSWORD"] == services["postgres"]["environment"]["POSTGRES_PASSWORD"]
        assert "local-only" not in str(config) and "local-image" not in str(config)
        assert {name for name, service in services.items() if service.get("ports")} == {"nginx"}
        if stage == "prod":
            router = services["store-routes"]
            assert api["STORE_BROUTER_URL"] == "http://store-routes:17777"
            assert router["volumes"][0]["source"] == "/opt/pobeda/routing-prod"
            assert router["volumes"][0]["read_only"]
            assert router["logging"]["driver"] == "none"
            assert set(router["networks"]) == {"routing"}
            assert config["networks"]["routing"]["internal"]
            assert "routing" in services["api"]["networks"]
        else:
            assert "store-routes" not in services
            assert not api["STORE_BROUTER_URL"]
        assert services["certbot"]["environment"]["API_DOMAIN"] == services["nginx"]["environment"]["API_DOMAIN"]
        for key in ("networks", "volumes"):
            assert all(item["name"].startswith(f"grocerystore-{stage}_") for item in config[key].values())
        backup = services["db_backup"]
        media = next(v for v in backup["volumes"] if v["target"] == "/media")
        assert media["source"] == "media_data" and media["read_only"]
        assert backup["environment"]["BACKUP_INCLUDE_MEDIA"] == "false"
        assert any(f"/backups/{stage}/" in v["source"] for v in services["db_backup"]["volumes"])
    for key in (*secrets, "POSTGRES_PASSWORD"):
        assert configs["prod"]["services"]["api"]["environment"][key] != configs["test"]["services"]["api"]["environment"][key]
