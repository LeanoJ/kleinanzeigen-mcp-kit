import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import TEST_PASS, TEST_USER, read_records

from runner import ENV_PASS, ENV_USER, BotBusyError, BotGuardError, decode_output


def ad(project: Path, slug: str) -> Path:
    return project / "anzeigen" / slug / f"ad_{slug}.yaml"


def test_scoped_config_contains_exactly_target(runner, project, record_file):
    res = runner.run("update", ads="3000000001", scoped_files=[ad(project, "online-ad")])
    assert res.ok, res.tail
    rec = read_records(record_file)[-1]
    assert rec["ad_files_patterns"] == ["./anzeigen/online-ad/ad_online-ad.yaml"]
    assert rec["ad_files"] == ["anzeigen/online-ad/ad_online-ad.yaml"]
    assert rec["config_name"].startswith(".scoped-")
    assert {"ad_defaults", "login", "download"} <= set(rec["config_keys"])  # Rest der Config bleibt erhalten
    assert rec["ads"] == "3000000001"
    assert not list(project.glob(".scoped-*.yaml")), "Scoped Config muss danach gelöscht sein"


def test_fixed_options_always_set(runner, record_file):
    runner.run("verify")
    argv = read_records(record_file)[-1]["argv"]
    assert "--workspace-mode=portable" in argv and "--lang=de" in argv
    assert any(a.startswith("--config=") for a in argv)
    assert any(a.startswith("--logfile=") and "logs" in a for a in argv)


@pytest.mark.parametrize(
    ("command", "ads", "files"),
    [
        ("publish", "all", 1), ("publish", "due", 1), ("publish", "changed", 1), ("publish", "3000000001", 1),
        ("publish", "new", 0), ("publish", "new", 2), ("publish", None, 1),
        ("update", "all", 1), ("update", "changed", 1), ("update", "3000000001", 0),
        ("delete", "due", 1), ("delete", "all", 1), ("delete", "3000000001", 0),
        ("extend", "all", 1), ("reserve", "all", 1), ("activate", None, 1),
        ("download", "all", 0), ("download", "5000000001", 0),
        ("verify", "all", 0), ("update-content-hash", None, 0),
        ("create-config", None, 0), ("rm", None, 0),
    ],
)
def test_blocked_invocations_never_reach_bot(runner, project, record_file, command, ads, files):
    scoped = [ad(project, "online-ad"), ad(project, "entwurf")][:files] or None
    with pytest.raises(BotGuardError):
        runner.run(command, ads=ads, scoped_files=scoped)
    assert read_records(record_file) == []


@pytest.mark.parametrize("extra", [["--force"], ["--ads=all"], ["--config=x.yaml"], ["--workspace-mode=xdg"]])
def test_forbidden_options(runner, project, record_file, extra):
    with pytest.raises(BotGuardError):
        runner.run("update", ads="3000000001", scoped_files=[ad(project, "online-ad")], extra=extra)
    assert read_records(record_file) == []


def test_archive_and_foreign_files_rejected(runner, project, tmp_path, record_file):
    arch = project / "anzeigen" / "_archiv" / "alt"
    arch.mkdir(parents=True)
    (arch / "ad_alt.yaml").write_text("title: x\n", encoding="utf-8")
    outside = tmp_path / "ad_x.yaml"
    outside.write_text("title: x\n", encoding="utf-8")
    for f in (arch / "ad_alt.yaml", outside):
        with pytest.raises(BotGuardError):
            runner.run("delete", ads="1", scoped_files=[f])
    assert read_records(record_file) == []


def test_credentials_only_in_bot_env(runner, project, record_file):
    res = runner.run("verify")
    rec = read_records(record_file)[-1]
    assert rec["user"] == TEST_USER and rec["password"] == TEST_PASS
    assert ENV_USER not in os.environ and ENV_PASS not in os.environ
    assert TEST_USER not in "\n".join(res.tail) and "***" in "\n".join(res.tail)  # Log-Ausschnitt geschwärzt
    for f in project.rglob("*"):
        if f.is_file() and f.suffix in {".yaml", ".json", ".jsonl"}:
            assert TEST_PASS not in f.read_text(encoding="utf-8", errors="ignore"), f


def test_version_needs_no_credentials(runner, record_file):
    def boom():
        raise AssertionError("keyring darf für version nicht gefragt werden")

    runner.credentials = boom
    res = runner.run("version")
    assert res.ok and "2026+fake" in res.output
    assert read_records(record_file)[-1]["password"] is None


def test_pipe_mode_has_no_tty_and_captures_output(runner, record_file):
    res = runner.run("status")
    assert res.mode == "pipe" and "Status: 2 Anzeigen" in res.output
    assert read_records(record_file)[-1]["stdin_isatty"] is False


def test_status_and_list_output_without_banner_and_info(runner):
    for cmd, expected in (("status", "Status: 2 Anzeigen"), ("list", "ID: 3000000001")):
        out = runner.run(cmd).output
        assert expected in out
        assert "BANNER" not in out and "[INFO]" not in out and "FAKE STDOUT NOISE" not in out


def test_hints_for_unconfirmed_result_and_closed_browser(runner, monkeypatch, project):
    monkeypatch.setenv("FAKE_BOT_CRASH_AFTER_SUCCESS", "1")
    res = runner.run("update", ads="3000000001", scoped_files=[ad(project, "online-ad")])
    assert not res.ok
    assert any("Nachkontrolle" in h for h in res.hints)
    assert any("Bot-Browser abgebrochen" in h for h in res.hints)


def test_lock_blocks_parallel_run(runner, project, record_file):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (project / ".bot.lock").write_text(json.dumps({"pid": sleeper.pid, "command": "x", "owner": "scripts/bot.py"}))
        with pytest.raises(BotBusyError):
            runner.run("verify")
        assert read_records(record_file) == []
    finally:
        sleeper.kill()
        sleeper.wait()


def test_stale_lock_is_removed(runner, project, record_file):
    (project / ".bot.lock").write_text(json.dumps({"pid": 999999, "command": "alt"}))
    assert runner.run("verify").ok
    assert not (project / ".bot.lock").exists()


def test_timeout_kills_bot(runner, monkeypatch):
    monkeypatch.setenv("FAKE_BOT_SLEEP", "20")
    runner.timeout_s = 1
    t0 = time.monotonic()
    res = runner.run("verify")
    assert res.timed_out and not res.ok
    assert time.monotonic() - t0 < 10
    assert "Zeitlimit" in res.hints[0]


def test_failure_reports_log_and_tail(runner, monkeypatch, project):
    monkeypatch.setenv("FAKE_BOT_FAIL", "verify")
    res = runner.run("verify")
    assert not res.ok and res.exit_code == 1
    assert res.log_file and (project / res.log_file).exists()
    assert any("simulierter Fehler" in line for line in res.tail)


def test_hints_detect_uncertain_publish(runner, monkeypatch, project):
    monkeypatch.setenv("FAKE_BOT_PUBLISH_NOID", "1")
    f = ad(project, "entwurf")
    f.write_text(f.read_text(encoding="utf-8").replace("active: false", "active: true"), encoding="utf-8")
    res = runner.run("publish", ads="new", scoped_files=[f])
    assert any(h.startswith("ACHTUNG") for h in res.hints)


def test_stale_scoped_files_cleanup(runner, project):
    (project / ".scoped-alt.yaml").write_text("x: 1")
    (project / "anzeigen" / "entwurf" / ".verify-entwurf.yaml").write_text("x: 1")
    removed = runner.cleanup_stale_files()
    assert sorted(removed) == [".scoped-alt.yaml", "anzeigen/entwurf/.verify-entwurf.yaml"]


@pytest.mark.skipif(os.name != "nt", reason="nur Windows")
def test_launch_via_cmd_chain_against_double_click_guard():
    from runner import Runner

    cl = Runner._launch_cmdline([r"C:\x\kleinanzeigen-bot.exe", "extend", "--ads=1,2"], "Kleinanzeigen-Bot - extend")
    assert cl == 'cmd.exe /d /s /c "title Kleinanzeigen-Bot - extend & cmd.exe /d /c C:\\x\\kleinanzeigen-bot.exe extend --ads=1,2"'
    for bad in ("a&b", "x|y", "50%", 'q"uote'):
        with pytest.raises(BotGuardError):
            Runner._launch_cmdline(["bot.exe", bad], "T")


def test_decode_cp1252_fallback():
    assert decode_output("Binärdatei".encode("cp1252")) == "Binärdatei"
    assert decode_output("Binärdatei".encode("utf-8")) == "Binärdatei"
