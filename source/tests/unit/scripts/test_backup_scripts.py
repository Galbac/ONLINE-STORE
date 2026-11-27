import gzip
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("script", ["backup_db.sh", "backup_runner.sh"])
@pytest.mark.parametrize("failure", ["none", "dump", "gzip"])
def test_backup_publishes_only_a_complete_successful_dump(tmp_path, script, failure):
    tools = tmp_path / "bin"
    tools.mkdir()
    sql = "CREATE TABLE audit_restore_check (id integer);\nINSERT INTO audit_restore_check VALUES (42);\n"
    dump = '#!/bin/sh\nprintf "%s\\n" "CREATE TABLE audit_restore_check (id integer);" "INSERT INTO audit_restore_check VALUES (42);"\n'
    if failure == "dump":
        dump += "exit 7\n"
    for name in ("docker", "pg_dump"):
        file = tools / name
        file.write_text(dump)
        file.chmod(0o755)
    if failure == "gzip":
        file = tools / "gzip"
        file.write_text("#!/bin/sh\nexit 9\n")
        file.chmod(0o755)
    # End the runner after one cycle without waiting for its production interval.
    file = tools / "sleep"
    file.write_text("#!/bin/sh\nexit 75\n")
    file.chmod(0o755)
    destination = tmp_path / "backups"
    env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
           "BACKUP_DIR": str(destination), "POSTGRES_USER": "audit", "POSTGRES_DB": "grocery_audit"}
    result = subprocess.run(["sh", str(ROOT / "scripts" / script)], env=env, capture_output=True, text=True, timeout=5)
    files = list(destination.glob("*.sql.gz"))
    if failure == "none":
        assert len(files) == 1
        assert gzip.decompress(files[0].read_bytes()).decode() == sql
        assert "successfully" in result.stdout
    else:
        assert files == []
        assert "successfully" not in result.stdout
        assert result.returncode != 0
    assert list(destination.glob("*.tmp")) == []
