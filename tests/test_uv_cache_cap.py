"""The hourly retention pass keeps the bytes only the uv cache holds under a bound."""

import fcntl
import os
import subprocess
import time

from steward_harness.config.schema import UntrustedExecutionConfig
from steward_harness import retention
from steward_harness.retention import cap_uv_cache
from steward_harness.runtime.execution import UntrustedExecutionBroker

MIB = 2**20
TAG = "Signature: 8a477f597d28d172789f06886806bc55"


def _cache(tmp_path):
    """uv's layout: buckets at the top, one entry per unpacked or built thing inside."""
    cache = tmp_path / "uv"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text(f"{TAG}\n# This file is a cache directory tag.\n")
    (cache / ".lock").write_text("")
    return cache


def _age(path, seconds):
    old = time.time() - seconds
    for item in (path, *path.rglob("*")):
        os.utime(item, (old, old), follow_symlinks=False)


def _entry(cache, name, size, age_seconds, bucket="archive-v0"):
    entry = cache / bucket / name
    entry.mkdir(parents=True)
    (entry / "package").write_bytes(b"x" * size)
    _age(entry, age_seconds)
    return entry


def _broker():
    return UntrustedExecutionBroker(UntrustedExecutionConfig())


def test_an_over_limit_cache_loses_its_oldest_entries_and_stops_at_the_bound(tmp_path):
    cache = _cache(tmp_path)
    _entry(cache, "recent", MIB, 2 * 3600)
    _entry(cache, "old", MIB, 10 * 86400)
    _entry(cache, "oldest", 2 * MIB, 20 * 86400, bucket="sdists-v10")

    cap_uv_cache(_broker(), int(3.5 * MIB), cache_dir=cache)

    assert not (cache / "sdists-v10" / "oldest").exists()
    assert (cache / "archive-v0" / "old").exists() and (cache / "archive-v0" / "recent").exists()
    # Buckets and uv's own files stay: only entries inside buckets are the unit.
    assert (cache / "sdists-v10").is_dir()
    assert (cache / "CACHEDIR.TAG").exists() and (cache / ".lock").exists()


def test_an_under_limit_cache_is_untouched(tmp_path):
    cache = _cache(tmp_path)
    _entry(cache, "old", MIB, 20 * 86400)

    cap_uv_cache(_broker(), 10 * MIB, cache_dir=cache)

    assert (cache / "archive-v0" / "old").exists()


def test_bytes_an_environment_still_links_are_neither_counted_nor_evicted(tmp_path, caplog):
    # A venv hardlinks the files it installed from the cache. Evicting such an
    # entry frees nothing, so it must not count toward the bound either.
    cache = _cache(tmp_path)
    linked = _entry(cache, "linked", 4 * MIB, 30 * 86400)
    venv = tmp_path / "venv"
    venv.mkdir()
    os.link(linked / "package", venv / "package")
    _entry(cache, "held", MIB // 2, 20 * 86400)

    with caplog.at_level("INFO"):
        cap_uv_cache(_broker(), MIB, cache_dir=cache)

    assert (cache / "archive-v0" / "linked").exists()
    assert (cache / "archive-v0" / "held").exists()
    assert "capped uv cache" not in caplog.text


def test_evicting_reports_only_bytes_actually_freed(tmp_path, caplog):
    cache = _cache(tmp_path)
    _entry(cache, "oldest", 2 * MIB, 20 * 86400)
    _entry(cache, "recent", MIB, 2 * 3600)

    with caplog.at_level("INFO"):
        cap_uv_cache(_broker(), int(1.5 * MIB), cache_dir=cache)

    assert not (cache / "archive-v0" / "oldest").exists()
    assert "removed 1 entries, freed 2 MiB" in caplog.text


def test_entries_inside_the_quiet_window_are_never_evicted(tmp_path, caplog):
    cache = _cache(tmp_path)
    _entry(cache, "fresh-a", 2 * MIB, 60)
    _entry(cache, "fresh-b", 2 * MIB, 120)

    cap_uv_cache(_broker(), MIB, cache_dir=cache)

    assert (cache / "archive-v0" / "fresh-a").exists() and (cache / "archive-v0" / "fresh-b").exists()
    assert "over its" in caplog.text and "quiet window" in caplog.text


def test_a_running_uv_command_defers_the_cap_to_the_next_pass(tmp_path, caplog):
    # uv holds its cache lock shared while any uv command runs, including the
    # child of `uv run`. The cap takes it exclusive or leaves the cache alone.
    cache = _cache(tmp_path)
    _entry(cache, "oldest", 4 * MIB, 20 * 86400)
    with open(cache / ".lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        with caplog.at_level("INFO"):
            cap_uv_cache(_broker(), MIB, cache_dir=cache)
        assert (cache / "archive-v0" / "oldest").exists()
        assert "a uv command holds it" in caplog.text

    cap_uv_cache(_broker(), MIB, cache_dir=cache)

    assert not (cache / "archive-v0" / "oldest").exists()


def test_symlinks_are_never_followed(tmp_path):
    cache = _cache(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keeper").write_bytes(b"x" * 4 * MIB)
    os.symlink(outside, cache / "archive-v0" / "linked")
    os.symlink(outside, cache / "linked-v1")
    _entry(cache, "oldest", 2 * MIB, 20 * 86400)

    cap_uv_cache(_broker(), MIB, cache_dir=cache)

    assert (cache / "archive-v0" / "linked").is_symlink() and (cache / "linked-v1").is_symlink()
    assert (outside / "keeper").exists()
    assert not (cache / "archive-v0" / "oldest").exists()


def test_a_missing_cache_directory_is_a_no_op(tmp_path):
    cap_uv_cache(_broker(), 2**30, cache_dir=tmp_path / "absent")

    assert not (tmp_path / "absent").exists()


def test_a_host_without_uv_leaves_the_cache_uncapped(caplog):
    class NoUv:
        python_executable = "python3"

        def run(self, command, **_):
            raise FileNotFoundError("uv")

    with caplog.at_level("INFO"):
        cap_uv_cache(NoUv(), 2**30)

    assert "left uncapped" in caplog.text


def test_a_failing_uv_report_leaves_the_cache_uncapped(caplog):
    class BrokenUv:
        python_executable = "python3"

        def run(self, command, **_):
            assert command[:3] == ["uv", "cache", "dir"]
            return subprocess.CompletedProcess(command, 1, "", "")

    with caplog.at_level("INFO"):
        cap_uv_cache(BrokenUv(), 2**30)

    assert "left uncapped" in caplog.text


def test_a_directory_uv_did_not_tag_as_its_cache_is_never_touched(tmp_path, caplog):
    # A misreported `uv cache dir`, or a configuration pointing somewhere else,
    # must not turn the cap into deletion of whatever lives there.
    home = tmp_path / "home"
    _entry(home, "notes", 4 * MIB, 20 * 86400, bucket="archive-v0")
    (home / "CACHEDIR.TAG").write_text("not a tag\n")

    cap_uv_cache(_broker(), MIB, cache_dir=home)

    assert (home / "archive-v0" / "notes").exists()
    assert "no cache directory tag" in caplog.text


def test_only_buckets_named_like_uv_buckets_are_entered(tmp_path):
    cache = _cache(tmp_path)
    _entry(cache, "kept", 4 * MIB, 20 * 86400, bucket="projects")
    _entry(cache, "oldest", 2 * MIB, 20 * 86400)

    cap_uv_cache(_broker(), MIB, cache_dir=cache)

    assert (cache / "projects" / "kept").exists()
    assert not (cache / "archive-v0" / "oldest").exists()


def test_removal_renames_the_entry_away_first_and_a_later_pass_finishes_it(tmp_path, monkeypatch):
    cache = _cache(tmp_path)
    _entry(cache, "oldest", 2 * MIB, 20 * 86400)
    # An earlier pass renamed this entry away and died before deleting it.
    leftover = _entry(cache, ".retiring-older", MIB, 30 * 86400)
    renamed = []
    script = retention._CAP_UV_CACHE.replace(
        "    try:\n        delete(retiring)",
        "    print(json.dumps(sorted(os.listdir(bucket_path))), file=sys.stderr)\n"
        "    try:\n        delete(retiring)")
    assert script != retention._CAP_UV_CACHE
    monkeypatch.setattr(retention, "_CAP_UV_CACHE", script)
    broker = _broker()
    run = broker.run
    def recording(command, **kwargs):
        done = run(command, **kwargs)
        renamed.extend(done.stderr.splitlines())
        return done
    monkeypatch.setattr(broker, "run", recording)

    cap_uv_cache(broker, MIB, cache_dir=cache)

    # At deletion time uv's name was already gone: the entry was whole or absent.
    assert renamed == ['[".retiring-oldest"]']
    assert not leftover.exists() and list((cache / "archive-v0").iterdir()) == []


def test_a_cap_that_never_gets_the_lock_is_warned_about(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(retention, "_uv_cache_busy", {})
    cache = _cache(tmp_path)
    with open(cache / ".lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        with caplog.at_level("INFO"):
            for _ in range(retention.UV_CACHE_BUSY_WARN_PASSES):
                cap_uv_cache(_broker(), MIB, cache_dir=cache)
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "passes in a row" in warnings[0].getMessage()

    cap_uv_cache(_broker(), MIB, cache_dir=cache)
    assert retention._uv_cache_busy == {}
