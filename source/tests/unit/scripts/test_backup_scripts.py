import gzip
import os
from pathlib import Path
import subprocess
import tarfile

import pytest

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("script", ["backup_db.sh", "backup_runner.sh"])
@pytest.mark.parametrize("failure", ["none", "dump", "gzip", "truncated"])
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
    if failure in {"gzip", "truncated"}:
        file = tools / "gzip"
        if failure == "gzip":
            file.write_text("#!/bin/sh\nexit 9\n")
        else:
            file.write_text('#!/bin/sh\nif [ "$1" = -c ]; then echo incomplete; exit 0; fi\nexit 1\n')
        file.chmod(0o755)
    # End the runner after one cycle without waiting for its production interval.
    file = tools / "sleep"
    file.write_text("#!/bin/sh\nexit 75\n")
    file.chmod(0o755)
    destination = tmp_path / "backups"
    env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
           "BACKUP_DIR": str(destination), "POSTGRES_USER": "audit", "POSTGRES_DB": "grocery_audit"}
    env.pop("BACKUP_INCLUDE_MEDIA", None)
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


@pytest.mark.parametrize("script", ["backup_db.sh", "backup_runner.sh"])
@pytest.mark.parametrize("failure", ["none", "archive", "truncated", "dump"])
def test_media_backup_is_paired_with_dump_and_safe_on_error(tmp_path, script, failure):
    tools = tmp_path / "bin"
    tools.mkdir()
    media = tmp_path / "media"
    original = media / "product" / "булка 1.webp"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"sample photo")
    (media / ".hidden").write_bytes(b"preserve")
    destination = tmp_path / "backups"
    destination.mkdir()
    old = destination / ("db_backup_19990101_000000.media.tar.gz" if script == "backup_runner.sh"
                         else "grocery_store_19990101_000000.media.tar.gz")
    old.write_bytes(b"previous")
    os.utime(old, (1, 1))
    commands = {
        "pg_dump": "exit 1" if failure == "dump" else "echo 'SELECT 45;'",
        "sleep": "exit 75",
        # BSD tar pads stdout with zeros. The Alpine container emits an unpadded gzip stream.
        "docker": """case " $* " in
            *" exec -T postgres "*) exec pg_dump ;;
            *" exec -T db_backup tar -czf - -C /media . "*) tar -czf "$BACKUP_MEDIA_DIR/../from-container.gz" -C "$BACKUP_MEDIA_DIR" . \\
                && cat "$BACKUP_MEDIA_DIR/../from-container.gz" ;;
            *) exit 2 ;;
        esac""",
    }
    if failure in {"archive", "truncated"}:
        commands["tar"] = """case "$2" in
            -) printf 'truncated' ;;
            *) printf 'truncated' > "$2" ;;
        esac
        """ + ("exit 1" if failure == "archive" else "exit 0")
    for name, body in commands.items():
        tool = tools / name
        tool.write_text("#!/bin/sh\n" + body + "\n")
        tool.chmod(0o755)
    env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
           "BACKUP_DIR": str(destination), "POSTGRES_USER": "audit", "POSTGRES_DB": "grocery_audit",
           "BACKUP_MEDIA_DIR": str(media)}
    args = ["sh", str(ROOT / "scripts" / script)]
    if script == "backup_db.sh":
        args.extend(["test", "--with-media"])
    else:
        env["BACKUP_INCLUDE_MEDIA"] = "true"
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=5)
    dumps = list(destination.glob("*.sql.gz"))
    archives = [p for p in destination.glob("*.media.tar.gz") if p != old]
    assert not list(destination.glob("*.tmp"))
    if failure == "none":
        assert len(dumps) == len(archives) == 1
        assert archives[0].name == dumps[0].name.removesuffix(".sql.gz") + ".media.tar.gz"
        assert not old.exists()
        assert gzip.decompress(dumps[0].read_bytes()) == b"SELECT 45;\n"
        for output in dumps + archives:
            assert output.stat().st_mode & 0o077 == 0
        with tarfile.open(archives[0]) as files:
            assert files.extractfile("./product/булка 1.webp").read() == original.read_bytes()
            assert files.extractfile("./.hidden").read() == b"preserve"
    else:
        assert result.returncode != 0
        assert "successfully" not in result.stdout
        assert not archives and old.read_bytes() == b"previous"
        if failure == "dump":
            assert not dumps
        else:
            assert "ERROR" in result.stdout + result.stderr
            assert len(dumps) == 1
            assert gzip.decompress(dumps[0].read_bytes()) == b"SELECT 45;\n"
