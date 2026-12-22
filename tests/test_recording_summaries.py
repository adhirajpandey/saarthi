import json
import sqlite3
import sys
from contextlib import nullcontext
from itertools import count
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.transcribe_recordings import summaries


def fake_model(monkeypatch, *outcomes, returncode=0):
    """Make each model try time out (None) or reply with the given output."""
    process = Mock(returncode=returncode, pid=12345)
    effects = []
    for outcome in outcomes:
        if outcome is None:
            effects += [summaries.subprocess.TimeoutExpired("model", 0.5), ("", "")]
        else:
            effects.append((outcome, ""))
    process.communicate.side_effect = effects
    popen = Mock(side_effect=lambda *a, **kw: nullcontext(process))
    monkeypatch.setattr(summaries.subprocess, "Popen", popen)
    monkeypatch.setattr(summaries.os, "killpg", Mock())
    return popen, process


REPLY = '{"result": "# Summary"}'


@pytest.mark.parametrize(
    "body, elapsed, timed_out",
    [
        ("a" * 200, 300, False),
        ("a" * 200, 301, True),
        ("a" * 60_000, 599, False),
        ("a" * 60_000, 600, True),
        ("क" * 60_000, 599, False),
        ("क" * 60_000, 600, True),
        ("a" * 299_800, 1798, False),
        ("a" * 400_000, 1799, False),
        ("a" * 400_000, 1800, True),
    ],
    ids=[
        "short-input-just-before", "short-input-times-out", "just-before-scaled-deadline",
        "at-scaled-deadline", "hindi-counts-characters", "hindi-at-scaled-deadline",
        "just-before-cap", "over-cap-before-half-hour", "over-cap-at-half-hour",
    ],
)
def test_model_command_timeout_scales_with_input(monkeypatch, body, elapsed, timed_out):
    # A timed-out first try is followed by a second with its own full limit.
    outcomes = (None, None) if timed_out else (None,)
    _, process = fake_model(monkeypatch, *outcomes)
    if not timed_out:
        process.communicate.side_effect = [
            summaries.subprocess.TimeoutExpired("model", 0.5), (REPLY, ""),
        ]
    times = iter((0, elapsed, elapsed, 2 * elapsed))
    monkeypatch.setattr(summaries, "monotonic", lambda: next(times))
    args = (["model"], "instructions", body, Event())
    if timed_out:
        with pytest.raises(ValueError, match="model command timed out"):
            summaries.ask(*args)
        assert summaries.os.killpg.call_count == process.kill.call_count == 2
        summaries.os.killpg.assert_called_with(12345, summaries.signal.SIGKILL)
    else:
        assert summaries.ask(*args) == "# Summary"
        process.kill.assert_not_called()


def expire_at_once(monkeypatch):
    times = count(step=10_000)
    monkeypatch.setattr(summaries, "monotonic", lambda: next(times))


def test_timed_out_model_command_is_retried_once(monkeypatch, capsys):
    popen, _ = fake_model(monkeypatch, None, REPLY)
    expire_at_once(monkeypatch)
    assert summaries.ask(["model"], "x", "private words", Event()) == "# Summary"
    assert popen.call_count == 2
    assert capsys.readouterr().err == "model command timed out; retrying once\n"


def test_two_timeouts_fail_after_two_tries(monkeypatch):
    popen, _ = fake_model(monkeypatch, None, None, REPLY)
    expire_at_once(monkeypatch)
    with pytest.raises(ValueError, match="model command timed out"):
        summaries.ask(["model"], "x", "body", Event())
    assert popen.call_count == 2


def test_model_error_is_not_retried(monkeypatch):
    popen, _ = fake_model(monkeypatch, "broken", REPLY, returncode=1)
    with pytest.raises(ValueError, match="returned an error"):
        summaries.ask(["model"], "x", "body", Event())
    assert popen.call_count == 1


def test_no_retry_once_stop_is_set(monkeypatch):
    popen, process = fake_model(monkeypatch)
    stop = Event()

    def communicate(payload=None, timeout=None):
        if timeout is None:
            return "", ""
        stop.set()
        raise summaries.subprocess.TimeoutExpired("model", timeout)

    process.communicate.side_effect = communicate
    with pytest.raises(summaries.AccountUnavailable):
        summaries.ask(["model"], "x", "body", stop)
    assert popen.call_count == 1


def test_model_command_timeout_kills_children_holding_the_output(monkeypatch):
    expire_at_once(monkeypatch)
    from time import monotonic as clock

    begin = clock()
    with pytest.raises(ValueError, match="model command timed out"):
        summaries.ask(["sh", "-c", "sleep 30 & cat >/dev/null; sleep 30"], "x", "body", Event())
    assert clock() - begin < 10


@pytest.fixture
def summary_job(tmp_path, monkeypatch, capsys):
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    folder = tmp_path / "summaries"
    with sqlite3.connect(transcripts / "recordings.db") as db:
        db.executescript("""
            create table recordings(path,source,started,minutes,status);
            create table passages(recording,time,text);
            insert into recordings values
                ('nested/new.m4a','watch','2030-01-03 10:00:00',5,'review'),
                ('old.m4a','phone','2030-01-02 10:00:00',2,'transcribed'),
                ('silent.m4a','phone','2030-01-01 10:00:00',2,'transcribed');
            insert into passages values
                ('nested/new.m4a',2,'Opening'), ('nested/new.m4a',64,'Decision'),
                ('old.m4a',0,'Earlier'), ('silent.m4a',0,'');
        """)
    model = tmp_path / "model.py"
    model.write_text("""
import json
import os
import sys

prompt = sys.argv[1]
body = sys.stdin.read()
checking = '<summary>' in body
assert ('check a summary' in prompt) == checking
assert checking or 'Summary Owner' in prompt
assert '<transcript>' in body
with open(os.environ['FAKE_MODEL_CALLS'], 'a') as log:
    print('check' if checking else 'write', file=log)
mode = os.environ.get('FAKE_MODEL_MODE')
if mode == 'quota':
    print(json.dumps({'is_error': True, 'result': "You've hit your weekly limit"}))
    sys.exit(1)
if mode == 'signed-out':
    sys.exit('Not logged in. Please run /login.')
if checking and mode == 'bad-check' and 'Decision' in body:
    print(json.dumps({'result': 'The draft has no title.'}))
elif checking and mode == 'cut-off' and 'Decision' in body:
    print(json.dumps({'result': '# Half a', 'stop_reason': 'max_tokens'}))
else:
    title = 'Checked decision' if 'Decision' in body else 'Earlier summary'
    text = f'# {title}\\n\\nA point [1:08] and [00:00:02].' if checking else '# Draft'
    print(json.dumps({'result': text, 'stop_reason': 'end_turn'}))
""")
    calls = tmp_path / "calls"
    for key, value in {
        "RECORDINGS_DIR": str(tmp_path),
        "TRANSCRIPTS_DIR": str(transcripts),
        "SUMMARIES_DIR": str(folder),
        "SUMMARY_COMMAND": json.dumps([sys.executable, str(model), "{system_prompt}"]),
        "SUMMARY_FROM": "2030-01-01",
        "SUMMARY_OWNER": "Summary Owner",
        "SUMMARY_WRITTEN_BY": "Fake model, checked",
        "FAKE_MODEL_CALLS": str(calls),
    }.items():
        monkeypatch.setenv(key, value)

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["summaries", *args])
        try:
            code = summaries.main()
        except SystemExit as exc:
            code = exc.code
            if isinstance(code, str):
                print(code, file=sys.stderr)
                code = 1
        output = capsys.readouterr()
        return SimpleNamespace(returncode=code, stdout=output.out, stderr=output.err)

    return cli, folder, transcripts / "recordings.db", calls


def test_new_current_and_changed_transcript(summary_job, monkeypatch):
    cli, folder, catalog, calls = summary_job
    dry = cli("--dry-run", "--limit", "1", "--to", "2030-01-03")
    assert dry.returncode == 0, dry.stderr
    assert dry.stdout.splitlines() == ["Would write nested/new.m4a", "1 to write"]
    assert not folder.exists() and not calls.exists()

    monkeypatch.setenv("SUMMARY_LIMIT", "1")
    result = cli()
    assert result.returncode == 0, result.stderr
    target = folder / "nested/new.md"
    contents = target.read_text()
    assert 'transcript: "6a43b63cabc3bcfe"' in contents
    assert 'written_by: "Fake model, checked"' in contents
    assert "speech_may_be_missing: true" in contents
    assert "# Checked decision" in contents
    assert "[01:04] and [00:02]" in contents
    assert not (folder / "old.md").exists()

    result = cli("--only", "nested")
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == ["write", "check"]
    with sqlite3.connect(catalog) as db:
        db.execute("update passages set text='New Decision' where time=64")
    result = cli("--only", "nested")
    assert result.returncode == 0, result.stderr
    assert target.read_text() != contents
    assert calls.read_text().splitlines() == ["write", "check"] * 2


@pytest.mark.parametrize(
    "mode, reason", [("bad-check", "must start with a Markdown title"), ("cut-off", "cut off")]
)
def test_failed_check_keeps_previous_summary_and_continues(
    summary_job, monkeypatch, mode, reason
):
    cli, folder, catalog, calls = summary_job
    assert cli("--only", "nested").returncode == 0
    target = folder / "nested/new.md"
    earlier = target.read_bytes()
    with sqlite3.connect(catalog) as db:
        db.execute("update passages set text='Another Decision' where time=64")
    monkeypatch.setenv("FAKE_MODEL_MODE", mode)
    result = cli()
    assert result.returncode == 1
    assert reason in result.stderr
    assert target.read_bytes() == earlier
    assert (folder / "old.md").exists()
    assert calls.read_text().splitlines() == ["write", "check"] * 3


@pytest.mark.parametrize("mode", ["quota", "signed-out"])
def test_model_account_failure_stops_the_run(summary_job, monkeypatch, tmp_path, mode):
    cli, folder, _, calls = summary_job
    monkeypatch.setenv("FAKE_MODEL_MODE", mode)
    monkeypatch.setenv("TRANSCRIPTION_STATE_DIR", str(tmp_path))
    result = cli()
    assert result.returncode == 1
    assert result.stderr.splitlines() == ["The model account is out of quota or signed out."]
    assert calls.read_text().splitlines() == ["write"]
    assert not list(folder.rglob("*.md"))
    with sqlite3.connect(tmp_path / summaries.alerts.STATE_DB) as db:
        assert db.execute("select failures from stages where stage='summary-account'").fetchone() == (1,)


def test_places_use_offset_and_strict_majority(summary_job, monkeypatch, tmp_path):
    cli, folder, catalog, _ = summary_job
    locations = tmp_path / "locations.db"
    places = tmp_path / "places.json"
    places.write_text(json.dumps([{
        "name": "Studio", "latitude": 0, "longitude": 0, "radius_meters": 100,
    }]))
    with sqlite3.connect(locations) as db:
        db.execute("create table me_locations(recorded_at,latitude,longitude)")
        db.executemany("insert into me_locations values(?,?,?)", [
            ("2030-01-03T04:15:00+00:00", 0, 0),
            ("2030-01-03T04:25:00+00:00", 0, 0),
            ("2030-01-03T05:50:00+01:00", 0, 0),
            ("2030-01-03T04:45:00+00:00", 1, 1),
            ("2030-01-03T04:50:00+00:00", 1, 1),
            ("2030-01-03T04:51:00+00:00", 0, 0),
        ])
    monkeypatch.setenv("SUMMARY_LOCATION_DB", str(locations))
    monkeypatch.setenv("SUMMARY_PLACES_FILE", str(places))
    result = cli()
    assert result.returncode == 0, result.stderr
    target = folder / "nested/new.md"
    assert 'place: "elsewhere"' in target.read_text()
    assert 'place:' not in (folder / "old.md").read_text()
    with sqlite3.connect(locations) as db:
        db.execute("update me_locations set latitude=0,longitude=0 where recorded_at like '%04:45%'")
    with sqlite3.connect(catalog) as db:
        db.execute("update passages set text='Different Decision' where time=64")
    result = cli()
    assert result.returncode == 0, result.stderr
    assert 'place: "Studio"' in target.read_text()


def test_stuck_recording_does_not_hold_up_the_others(summary_job, monkeypatch):
    cli, _, catalog, _ = summary_job
    with sqlite3.connect(catalog) as db:
        for day in (4, 5, 6):
            db.execute(
                "insert into recordings values(?,'phone',?,2,'transcribed')",
                (f"{day}.m4a", f"2030-01-0{day} 10:00:00"),
            )
            db.execute("insert into passages values(?,0,'Words')", (f"{day}.m4a",))
    lock, release = Lock(), Event()
    running, most, finished, before_release = 0, 0, [], []

    def summarize(job, *_):
        nonlocal running, most
        path = job[0]["path"]
        with lock:
            running += 1
            most = max(most, running)
        if path == "6.m4a":
            # Stuck until the last recording releases it; the limit only bounds a failure.
            release.wait(2)
            before_release.extend(finished)
        with lock:
            running -= 1
            finished.append(path)
        if path == "old.m4a":
            release.set()
        return None

    monkeypatch.setattr(summaries, "summarize", summarize)
    result = cli("--workers", "2")
    assert result.returncode == 0, result.stderr
    assert before_release == ["5.m4a", "4.m4a", "nested/new.m4a", "old.m4a"]
    assert finished[-1] == "6.m4a"
    assert most == 2


def test_summary_run_lock(summary_job):
    cli, folder, _, calls = summary_job
    folder.mkdir()
    with (folder / ".summaries.lock").open("a") as lock:
        summaries.fcntl.flock(lock, summaries.fcntl.LOCK_EX)
        result = cli()
    assert result.returncode == 1
    assert result.stderr.strip() == "another summary run is active"
    assert not calls.exists()


def test_summaries_stay_in_their_own_folder(summary_job, monkeypatch, tmp_path):
    cli, folder, catalog, calls = summary_job
    transcripts = catalog.parent
    for shared in (transcripts, transcripts / "summaries", tmp_path):
        monkeypatch.setenv("SUMMARIES_DIR", str(shared))
        result = cli()
        assert result.returncode == 1
        assert "apart from the transcripts" in result.stderr
    assert not calls.exists()

    monkeypatch.setenv("SUMMARIES_DIR", str(folder))
    folder.mkdir()
    (folder / "nested").symlink_to(transcripts)
    result = cli("--only", "nested")
    assert result.returncode == 1
    assert "out of the summaries folder" in result.stderr
    assert not (transcripts / "new.md").exists()
