import json
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.transcribe_recordings import alerts, audio, main, providers

WATCH = Path("Sounds/Watch")


class Pipeline:
    def __init__(self, tmp_path):
        self.root = tmp_path / "input"
        self.out = tmp_path / "output"
        self.folder = tmp_path / "state"
        (self.root / WATCH).mkdir(parents=True)
        self.folder.mkdir()
        self.db = main.open_db(self.folder)
        self.settings = main.Settings(
            recordings=self.root,
            transcripts=self.out,
            routes={
                Path("."): ("soniox", "stt-async-v6"),
                WATCH: ("sarvam", "saaras:v4"),
            },
            budget=30000,
        )

    def create(self, name, content, age=300):
        path = self.root / name
        path.write_bytes(content)
        os.utime(path, (time.time() - age,) * 2)
        return path

    def activate(self):
        main.activate(self.db, self.settings)

    def run(self, filename=None):
        return main.transcribe(self.db, self.folder, self.settings, filename)

    def stages(self):
        return {job["path"]: job["stage"] for job in main.status(self.db)["jobs"]}


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv("SONIOX_API_KEY", "test")
    monkeypatch.setenv("SARVAM_API_KEYS", '{"one": "first", "two": "second"}')
    monkeypatch.setattr(providers.time, "sleep", Mock())
    monkeypatch.setattr(providers.httpx, "request", Mock(side_effect=AssertionError))

    def prepare(source, target):
        target.write_bytes(source.read_bytes())
        return {"cuts": [], "seconds": 10, "original_seconds": 10}

    monkeypatch.setattr(audio, "prepare", Mock(side_effect=prepare))
    return Pipeline(tmp_path)


def use(monkeypatch, provider, result):
    adapter = Mock(return_value=result)
    monkeypatch.setitem(providers.ADAPTERS, provider, adapter)
    if provider == "soniox":
        monkeypatch.setitem(providers.CLEANUP, provider, Mock())
    return adapter


def reply(data):
    return Mock(json=lambda: data)


SONIOX = {"tokens": [{"start_ms": 100, "end_ms": 200, "text": "hi"}]}
SARVAM = {"segments": [{"start": 0, "end": 5, "text": "hello"}]}


def test_only_new_recordings_are_transcribed_once(pipeline, monkeypatch):
    pipeline.create("old.m4a", b"old")
    with pytest.raises(SystemExit, match="activate first"):
        pipeline.run()
    pipeline.activate()
    pipeline.create("renamed.M4A", b"old")
    pipeline.create("fresh.m4a", b"new", 0)
    pipeline.create(WATCH / "new.m4a", b"watch", 4 * 86400)
    pipeline.activate()
    watch = use(monkeypatch, "sarvam", SARVAM)
    phone = use(monkeypatch, "soniox", SONIOX)
    assert pipeline.run() == pipeline.run() == 0
    watch.assert_called_once()
    phone.assert_not_called()
    text = (pipeline.out / WATCH / "new.md").read_text()
    assert text.startswith("# Sounds/Watch/new.m4a\n\nsarvam/saaras:v4. Length 00:00:10")
    assert text.endswith("\n\n[00:00:00] hello\n")
    assert main.spent(pipeline.db) == 65


def test_old_recording_on_request(pipeline, monkeypatch):
    pipeline.create("1 Jan at 9_00\u202fpm.m4a", b"old")
    pipeline.activate()
    phone = use(monkeypatch, "soniox", SONIOX)
    assert pipeline.run("1 Jan at 9_00 pm.m4a") == 0
    assert pipeline.run("1 Jan at 9_00 pm.m4a") == 0
    phone.assert_called_once()
    assert main.spent(pipeline.db) == 30
    with pytest.raises(SystemExit, match="no such recording"):
        pipeline.run("missing.m4a")


def test_files_are_hashed_once(pipeline, monkeypatch):
    path = pipeline.create("old.m4a", b"old")
    digest = Mock(side_effect=main.digest)
    monkeypatch.setattr(main, "digest", digest)
    pipeline.activate()
    pipeline.run()
    pipeline.run()
    digest.assert_called_once_with(path)


def test_budget_holds_without_decoding_again(pipeline, monkeypatch):
    pipeline.activate()
    pipeline.create("new.m4a", b"new")
    phone = use(monkeypatch, "soniox", SONIOX)
    pipeline.settings.budget = 29
    assert pipeline.run() == pipeline.run() == 0
    assert pipeline.stages() == {"new.m4a": "held"}
    assert alerts.job_issues(pipeline.folder, main.this_month()) == {("budget", main.this_month())}
    assert main.spent(pipeline.db) == 0
    audio.prepare.assert_called_once()
    phone.assert_not_called()
    pipeline.settings.budget = 30
    assert pipeline.run() == 0
    assert pipeline.stages() == {"new.m4a": "done"}
    assert not alerts.job_issues(pipeline.folder, main.this_month())


def test_budget_starts_again_each_month(pipeline, monkeypatch):
    month = Mock(return_value="2030-01")
    monkeypatch.setattr(main, "this_month", month)
    pipeline.activate()
    phone = use(monkeypatch, "soniox", SONIOX)
    pipeline.settings.budget = 30
    pipeline.create("a.m4a", b"a")
    pipeline.create("b.m4a", b"b")
    assert pipeline.run() == pipeline.run() == 0
    assert pipeline.stages() == {"a.m4a": "done", "b.m4a": "held"}
    phone.assert_called_once()
    month.return_value = "2030-02"
    assert pipeline.run() == 0
    assert pipeline.stages() == {"a.m4a": "done", "b.m4a": "done"}
    assert main.spent(pipeline.db, "2030-01") == main.spent(pipeline.db, "2030-02") == 30
    assert main.spent(pipeline.db) == 60


def test_monthly_budget_override(pipeline, monkeypatch, capsys):
    month = Mock(return_value="2030-01")
    monkeypatch.setattr(main, "this_month", month)
    pipeline.activate()
    use(monkeypatch, "soniox", SONIOX)
    pipeline.settings.budget = 30
    pipeline.settings.monthly_budgets = {"2030-01": 0, "2030-02": 60}
    for name in ("a", "b", "c", "d"):
        pipeline.create(f"{name}.m4a", name.encode())
    assert pipeline.run() == 0
    assert set(pipeline.stages().values()) == {"held"}
    assert "of ₹0.00 for 2030-01" in capsys.readouterr().out
    month.return_value = "2030-02"
    assert pipeline.run() == 0
    assert main.spent(pipeline.db, "2030-02") == 60
    assert "of ₹0.60 for 2030-02" in capsys.readouterr().out
    month.return_value = "2030-03"
    assert pipeline.run() == 0
    assert main.spent(pipeline.db, "2030-03") == 30
    assert "of ₹0.30 for 2030-03" in capsys.readouterr().out


def test_paid_jobs_keep_their_month(pipeline, monkeypatch):
    pipeline.activate()
    month = main.this_month()
    pipeline.settings.budget = 59
    pipeline.create("a.m4a", b"a")
    use(monkeypatch, "soniox", None).side_effect = providers.JobFailed("no")
    pipeline.run()
    assert pipeline.stages() == {"a.m4a": "failed"}
    assert pipeline.run("a.m4a") == 0
    assert pipeline.stages() == {"a.m4a": "held"}
    assert main.spent(pipeline.db, month) == 30
    # Jobs from before months were recorded count towards the month of activation.
    with pipeline.db:
        pipeline.db.execute("update jobs set data=json_remove(data,'$.month')")
    assert main.spent(pipeline.db, month) == 30
    assert main.spent(pipeline.db, "2030-01") == 0


def test_soniox_resumes_after_unclear_submission(pipeline, monkeypatch):
    pipeline.settings.terms = ["Example"]
    pipeline.activate()
    pipeline.create("new.m4a", b"audio")
    api = Mock(side_effect=[reply({"id": "file"}), TimeoutError()])
    monkeypatch.setattr(providers, "soniox_api", api)
    assert pipeline.run() == 1
    body = api.call_args.kwargs["json"]
    assert body["model"] == "stt-async-v6"
    assert body["context"] == {"terms": ["Example"]}
    assert body["language_hints"] == ["hi", "en"]
    job = {"client_reference_id": body["client_reference_id"], "id": "job"}
    api.side_effect = [
        reply({"transcriptions": [job]}),
        reply({"status": "completed"}),
        reply(SONIOX),
        None,
        None,
    ]
    assert pipeline.run() == 0
    assert sum(call.args == ("POST", "transcriptions") for call in api.call_args_list) == 1
    assert [call.args for call in api.call_args_list[-2:]] == [
        ("DELETE", "transcriptions/job"),
        ("DELETE", "files/file"),
    ]
    assert main.spent(pipeline.db) == 30


def test_soniox_refusal_is_retried(pipeline, monkeypatch):
    pipeline.activate()
    pipeline.create("new.m4a", b"audio")
    api = Mock(side_effect=[reply({"id": "file"}), providers.RequestError(402)])
    monkeypatch.setattr(providers, "soniox_api", api)
    assert pipeline.run() == 1
    assert main.status(pipeline.db)["jobs"][0]["error"] == "RequestError: HTTP 402"
    assert alerts.job_issues(pipeline.folder, main.this_month()) == {("credit", "soniox")}
    api.side_effect = [
        reply({"id": "job"}),
        reply({"status": "completed"}),
        reply(SONIOX),
        None,
        None,
    ]
    assert pipeline.run() == 0
    assert pipeline.stages() == {"new.m4a": "done"}
    assert not alerts.job_issues(pipeline.folder, main.this_month())
    assert main.spent(pipeline.db) == 30


@pytest.mark.parametrize(
    "reason, deleted, error",
    [
        ("organization_monthly_budget_exhausted", None, "OutOfCredit: organization_monthly"),
        ("organization_balance_exhausted", None, "OutOfCredit: organization_balance"),
        ("project_monthly_budget_exhausted", TimeoutError("lost"), "TimeoutError: lost"),
    ],
)
def test_soniox_job_waits_for_credit(pipeline, monkeypatch, reason, deleted, error):
    pipeline.activate()
    pipeline.create("new.m4a", b"audio")
    refused = {"status": "error", "error_type": reason}
    api = Mock(side_effect=[reply({"id": "file"}), reply({"id": "a"}), reply(refused), deleted])
    monkeypatch.setattr(providers, "soniox_api", api)
    assert pipeline.run() == 1
    assert api.call_args.args == ("DELETE", "transcriptions/a")
    assert pipeline.stages() == {"new.m4a": "pending"}
    assert main.status(pipeline.db)["jobs"][0]["error"].startswith(error)
    assert alerts.job_issues(pipeline.folder, main.this_month()) == {("credit", "soniox")}
    api.side_effect = [
        reply({"id": "b"}),
        reply({"status": "completed"}),
        reply(SONIOX),
        None,
        None,
    ]
    assert pipeline.run() == 0
    assert pipeline.stages() == {"new.m4a": "done"}
    assert sum(call.args == ("POST", "files") for call in api.call_args_list) == 1
    assert main.spent(pipeline.db) == 30


def test_soniox_failed_job_is_not_polled_again(pipeline, monkeypatch):
    pipeline.activate()
    pipeline.create("new.m4a", b"audio")
    failed = {"status": "error", "error_type": "bad_audio"}
    api = Mock(side_effect=[reply({"id": "f"}), reply({"id": "j"}), reply(failed), None, None])
    monkeypatch.setattr(providers, "soniox_api", api)
    assert pipeline.run() == 1
    assert pipeline.run() == 0
    assert main.status(pipeline.db)["jobs"][0]["error"] == "JobFailed: bad_audio"
    use(monkeypatch, "soniox", SONIOX)
    assert pipeline.run("new.m4a") == 0
    assert main.spent(pipeline.db) == 60


def test_sarvam_resumes_the_same_job(pipeline, monkeypatch):
    pipeline.settings.terms = [f"term {n}" for n in range(60)]
    pipeline.activate()
    pipeline.create(WATCH / "a.m4a", b"a")
    done = {
        "job_state": "Completed",
        "job_details": [{"state": "Success", "outputs": [{"file_name": "a.json"}]}],
    }
    api = Mock(
        side_effect=[
            {"job_id": "a"},
            {"upload_urls": {"audio.wav": {"file_url": "https://storage"}}},
            {"job_state": "Accepted"},
            TimeoutError(),
            {"job_state": "Running"},
            done,
            {"download_urls": {"a.json": {"file_url": "https://storage"}}},
        ]
    )
    monkeypatch.setattr(providers, "sarvam_api", api)
    result = {
        "timestamps": {
            "chunks": ["hello"],
            "start_time_seconds": [1],
            "end_time_seconds": [2],
        }
    }
    storage = Mock(side_effect=[None, reply(result)])
    monkeypatch.setattr(providers, "request", storage)
    assert pipeline.run() == 1
    assert pipeline.run() == 0
    assert "[00:00:01] hello" in (pipeline.out / WATCH / "a.md").read_text()
    assert storage.call_count == 2
    assert sum(call.args == ("first", "POST", "/a/start") for call in api.call_args_list) == 1
    parameters = api.call_args_list[0].kwargs["json"]["job_parameters"]
    assert parameters["model"] == "saaras:v4"
    assert parameters["mode"] == "codemix"
    assert len(parameters["keyterms"]) == 50
    assert main.spent(pipeline.db) == 65


@pytest.mark.parametrize("status", [402, 403])
def test_sarvam_uses_the_next_key(pipeline, monkeypatch, status, capsys):
    pipeline.activate()
    pipeline.create(WATCH / "a.m4a", b"a")
    api = Mock(side_effect=[providers.RequestError(status), {"job_id": "a"}, TimeoutError()])
    monkeypatch.setattr(providers, "sarvam_api", api)
    assert pipeline.run() == 1
    # The next run stays on the key that made the job, even if the first one has credit again.
    api.side_effect = [TimeoutError()]
    assert pipeline.run() == 1
    assert [call.args[:2] for call in api.call_args_list] == [
        ("first", "POST"), ("second", "POST"), ("second", "POST"), ("second", "POST"),
    ]
    assert main.status(pipeline.db)["jobs"][0]["key"] == "two"
    assert not alerts.job_issues(pipeline.folder, main.this_month())
    output = capsys.readouterr().out
    assert f"one: HTTP {status}" in output
    assert "first" not in output and "second" not in output
    assert main.spent(pipeline.db) == 65


def test_sarvam_waits_when_no_key_has_credit(pipeline, monkeypatch):
    pipeline.activate()
    pipeline.create(WATCH / "a.m4a", b"a")
    api = Mock(side_effect=providers.RequestError(402))
    monkeypatch.setattr(providers, "sarvam_api", api)
    assert pipeline.run() == 1
    job = main.status(pipeline.db)["jobs"][0]
    assert job["stage"] == "pending"
    assert "no Sarvam key has credit" in job["error"]
    assert alerts.job_issues(pipeline.folder, main.this_month()) == {("credit", "sarvam")}
    assert api.call_count == 2
    api.side_effect = providers.RequestError(429)  # busy, so another key is not the answer
    assert pipeline.run() == 1
    assert api.call_count == 3


@pytest.mark.parametrize("last_key_works", [True, False])
def test_sarvam_start_refused_for_credit(pipeline, monkeypatch, last_key_works):
    keys = {"one": "first", "two": "second", "three": "third"}
    monkeypatch.setenv("SARVAM_API_KEYS", json.dumps(keys))
    pipeline.activate()
    pipeline.create(WATCH / "a.m4a", b"a")
    links = {"upload_urls": {"audio.wav": {"file_url": "https://storage"}}}
    started = []

    def api(key, method, path, **kwargs):
        """Every key creates jobs, but only the third can start one when funded."""
        if path == "/upload-files":
            return links
        if path.endswith("/start"):
            started.append(key)
            if key != "third" or not last_key_works:
                raise providers.RequestError(402)
            return {}
        if method == "POST":
            return {"job_id": "job-" + key}
        if key in started:
            raise TimeoutError
        return {"job_state": "Accepted"}

    monkeypatch.setattr(providers, "sarvam_api", api)
    monkeypatch.setattr(providers, "request", Mock())
    for _ in range(2):
        assert pipeline.run() == 1
        assert alerts.job_issues(pipeline.folder, main.this_month()) == {("credit-fallback", "sarvam")}
    assert pipeline.run() == 1
    expected = set() if last_key_works else {("credit", "sarvam")}
    assert alerts.job_issues(pipeline.folder, main.this_month()) == expected
    assert started == ["first", "second", "third"]
    assert main.status(pipeline.db)["jobs"][0]["key"] == "three"
    assert main.spent(pipeline.db) == 65
    assert pipeline.run() == 1
    assert alerts.job_issues(pipeline.folder, main.this_month()) == expected


def test_skips_broken_hidden_and_unfinished(pipeline, monkeypatch):
    pipeline.activate()
    for name in ("broken.m4a", "progress.part.m4a", "backup.old.m4a", ".hidden.m4a"):
        pipeline.create(name, name.encode())
    pipeline.create("empty.m4a", b"")
    prepare = Mock(side_effect=subprocess.CalledProcessError(1, "ffmpeg"))
    monkeypatch.setattr(audio, "prepare", prepare)
    assert pipeline.run() == pipeline.run() == 0
    prepare.assert_called_once()
    assert pipeline.stages() == {"broken.m4a": "invalid"}
    assert alerts.job_issues(pipeline.folder, main.this_month()) == {("broken", main.digest(pipeline.root / "broken.m4a"))}
    assert main.spent(pipeline.db) == 0


def test_repeated_processing_error_clears_on_recovery(pipeline, monkeypatch):
    pipeline.activate()
    path = pipeline.create("repeat.m4a", b"audio")
    adapter = use(monkeypatch, "soniox", None)
    adapter.side_effect = TimeoutError
    for _ in range(alerts.REPEATED_FAILURES - 1):
        assert pipeline.run() == 1
        assert not alerts.job_issues(pipeline.folder, main.this_month())
    assert pipeline.run() == 1
    assert alerts.job_issues(pipeline.folder, main.this_month()) == {("transcription", main.digest(path))}
    adapter.side_effect = None
    adapter.return_value = SONIOX
    assert pipeline.run() == 0
    assert not alerts.job_issues(pipeline.folder, main.this_month())


def test_recording_too_long_for_the_provider(pipeline, monkeypatch):
    pipeline.activate()
    pipeline.create(WATCH / "long.m4a", b"long")
    info = {"cuts": [], "seconds": 7201, "original_seconds": 9000}
    monkeypatch.setattr(audio, "prepare", Mock(return_value=info))
    assert pipeline.run() == 0
    job = main.status(pipeline.db)["jobs"][0]
    assert (job["stage"], job["error"]) == ("invalid", "longer than sarvam accepts")


def test_a_reused_name_does_not_overwrite(pipeline, monkeypatch):
    pipeline.activate()
    use(monkeypatch, "soniox", SONIOX)
    pipeline.create("new.m4a", b"one")
    assert pipeline.run() == 0
    pipeline.create("new.m4a", b"two")
    assert pipeline.run() == 1
    assert main.spent(pipeline.db) == 30


def test_trim_keeps_original_times(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock())
    (tmp_path / "tone.pcm").write_bytes(bytes(160000))
    monkeypatch.setattr(audio, "probabilities", lambda samples: [(0, 0.4), (64000, 0.4)])
    state = audio.prepare(tmp_path / "tone.m4a", tmp_path / "tone.wav")
    state |= {"provider": "sarvam", "model": "m", "path": "tone.m4a"}
    assert state["original_seconds"] == 5 and state["seconds"] < 3
    text, warning = audio.render({"segments": [{"start": 1.1, "end": 1.2, "text": "yes"}]}, state)
    assert "[00:00:04] yes" in text and not warning


@pytest.mark.parametrize(
    "segments",
    [
        [],
        [{"start": 0, "end": 1, "text": "short"}],
        [{"start": 29, "end": 28, "text": "backwards"}],
        [{"start": 0, "end": 99, "text": "too long"}],
    ],
)
def test_suspicious_transcripts_are_kept_and_flagged(segments):
    state = {
        "cuts": [],
        "seconds": 30,
        "original_seconds": 30,
        "provider": "sarvam",
        "model": "m",
        "path": "a.m4a",
    }
    text, warning = audio.render({"segments": segments}, state)
    assert warning and "Review for possible omissions" in text
    assert all(item["text"] in text for item in segments)


def test_soniox_words_are_never_split():
    state = {
        "cuts": [],
        "seconds": 40,
        "original_seconds": 40,
        "provider": "soniox",
        "model": "m",
        "path": "a.m4a",
    }
    tokens = [
        {"start_ms": n * 1000, "end_ms": n * 1000 + 900, "text": text}
        for n, text in enumerate([" one"] * 25 + ["s", " two", " three"])
    ]
    tokens.append({"start_ms": 39000, "end_ms": 39500, "text": " four"})
    text, _ = audio.render({"tokens": tokens}, state)
    lines = text.splitlines()
    assert lines[4].startswith("[00:00:00] one one") and lines[4].endswith(" ones")
    assert lines[6:] == ["[00:00:26] two three", "", "[00:00:39] four"]


def test_soniox_closing_mark_stays_with_its_line():
    state = {
        "cuts": [],
        "seconds": 8,
        "original_seconds": 8,
        "provider": "soniox",
        "model": "m",
        "path": "a.m4a",
    }
    spoken = [(0, " Is it"), (4, "?"), (4.2, " Yes"), (4.5, "."), (4.6, " Good"), (4.7, "\u093e")]
    tokens = [{"start_ms": t * 1000, "end_ms": t * 1000 + 100, "text": x} for t, x in spoken]
    text, _ = audio.render({"tokens": tokens}, state)
    assert text.splitlines()[4:] == ["[00:00:00] Is it?", "", "[00:00:04] Yes. Good\u093e"]


def environment(tmp_path, **changes):
    (tmp_path / "in").mkdir(exist_ok=True)
    return {
        "RECORDINGS_DIR": str(tmp_path / "in"),
        "TRANSCRIPTS_DIR": str(tmp_path / "in/transcripts"),
        "TRANSCRIPTION_STATE_DIR": str(tmp_path / "state"),
        "TRANSCRIPTION_ROUTES": json.dumps({".": "soniox/stt-async-v6"}),
        "TRANSCRIPTION_BUDGET_PAISE": "30000",
    } | changes


def test_settings(tmp_path, monkeypatch):
    terms = tmp_path / "terms.txt"
    terms.write_text("First\n\n Second \n")
    for name, value in environment(
        tmp_path, TRANSCRIPTION_TERMS_FILE=str(terms),
        TRANSCRIPTION_MONTHLY_BUDGETS_PAISE='{"2030-01": 250000}',
    ).items():
        monkeypatch.setenv(name, value)
    settings = main.Settings.load()
    assert settings.routes == {Path("."): ("soniox", "stt-async-v6")}
    assert settings.terms == ["First", "Second"]
    assert settings.monthly_budgets == {"2030-01": 250000}
    for name, value in [
        ("TRANSCRIPTION_ROUTES", '{".": "other/model"}'),
        ("TRANSCRIPTION_ROUTES", '{"../elsewhere": "soniox/m"}'),
        ("TRANSCRIPTION_BUDGET_PAISE", "-1"),
        ("TRANSCRIPTION_MONTHLY_BUDGETS_PAISE", '{"2030-13": 1}'),
        ("TRANSCRIPTION_MONTHLY_BUDGETS_PAISE", '{"2030-01": true}'),
        ("TRANSCRIPTION_MONTHLY_BUDGETS_PAISE", '{"2030-01": -1}'),
        ("TRANSCRIPTS_DIR", str(tmp_path / "in")),
    ]:
        with monkeypatch.context() as patch:
            patch.setenv(name, value)
            with pytest.raises(SystemExit):
                main.Settings.load()
    monkeypatch.delenv("TRANSCRIPTION_BUDGET_PAISE")
    with pytest.raises(KeyError):
        main.Settings.load()


def test_status_works_during_a_run(tmp_path, monkeypatch, capsys):
    for name, value in environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("sys.argv", ["transcribe-recordings", "activate"])
    assert main.main() == 0
    with (tmp_path / "state/lock").open("a") as lock:
        main.fcntl.flock(lock, main.fcntl.LOCK_EX)
        monkeypatch.setattr("sys.argv", ["transcribe-recordings", "run"])
        assert main.main() == 75
        monkeypatch.setattr("sys.argv", ["transcribe-recordings", "status"])
        assert main.main() == 0
    output = capsys.readouterr()
    assert output.err == "another run is active\n"
    assert json.loads(output.out)["reserved_inr"] == 0


def test_library(tmp_path, monkeypatch, capsys):
    for name, value in environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    root = tmp_path / "in"
    out = root / "transcripts"
    out.mkdir()
    name = "Copy of 31 Dec at 11_50\u202fpm.m4a"
    (root / name).write_bytes(b"audio")
    (root / "duplicate.m4a").write_bytes(b"audio")
    (root / "missing.m4a").write_bytes(b"other")
    (out / "part.md").write_text("[00:00:03] फ़ॉक्स तीन\ncontinued\n\n[00:00:07] Foxes")
    (out / "duplicate.md").write_text("[00:00:03] Fox")
    (out / "spellings.json").write_text(json.dumps({"फ़ॉक्स": "fox"}))
    topics = out / "topics.json"
    topics.write_text(json.dumps({" ".join(name.split()): {
        "office": True, "parts": [{"path": "part.md", "offset": 60}]
    }}))
    probe = Mock(return_value=("2024-12-31 23:50:00", 8))
    monkeypatch.setattr(main.library, "probe", probe)

    def cli(*args):
        monkeypatch.setattr("sys.argv", ["recordings", *args])
        assert main.main() == 0
        return capsys.readouterr().out

    with pytest.raises(SystemExit, match="activate first"):
        cli("run")
    assert "unchanged" in cli("rebuild")
    assert probe.call_count == 3
    path = out / "recordings.db"
    assert path.stat().st_mode & 0o777 == 0o600
    with main.library.readonly(out / "jobs-backup.sqlite3") as backup:
        assert backup.execute("select count(*) from jobs").fetchone() == (0,)
    assert len(cli("list", "--all").splitlines()) == 3
    assert len(cli("list").splitlines()) == 2
    lines = cli("search", "foxes", "--office", "--from", "2024-12-31",
                "--to", "2024-12-31", "--source", "phone", "--min-minutes", "7").splitlines()
    assert len(lines) == 3 and "00:01:07" in lines[1]
    assert "00:01:03 [फ़ॉक्स]" in lines[2] and "continued" in lines[2]
    for word in ("फ़ॉक्स", "फ़ॉक्स", "fox"):
        assert len(cli("search", word).splitlines()) == 3
    assert "1 recordings" in cli("search", "zebra")
    (out / "part.md").write_text("[00:00:01] Updated")
    cli("rebuild")
    assert probe.call_count == 3
    assert "Updated" in cli("search", "updated")
    previous = path.read_bytes()
    topics.write_text("{")
    with pytest.raises(SystemExit, match="catalog update failed"):
        cli("rebuild")
    assert path.read_bytes() == previous


def test_library_dates(monkeypatch):
    result = Mock(stdout=b'{"format":{"duration":"120","tags":{"creation_time":"2025-01-01T00:01:00Z"}}}')
    monkeypatch.setattr(subprocess, "run", Mock(return_value=result))
    assert main.library.probe(Path("Copy of 31 Dec at 11_50 pm.m4a")) == ("2024-12-31 23:50:00", 2)
    watch = Path("clip_W_20250101_000100.m4a")
    assert main.library.probe(watch) == ("2024-12-31 23:59:00", 2)
    result.stdout = b"{}"
    assert main.library.probe(watch) == ("2025-01-01 00:01:00", None)

@pytest.mark.parametrize("damage", ["empty", "garbage", "legacy"])
def test_disposable_catalog(tmp_path, damage):
    path = tmp_path / "recordings.db"
    path.write_bytes(b"garbage" if damage == "garbage" else b"")
    if damage == "legacy":
        with main.sqlite3.connect(path) as old:
            old.executescript("create table metadata(signature); create table recordings(path)")
    with main.open_db(tmp_path) as jobs:
        main.library.rebuild(jobs, tmp_path, [], main.digest)
    with main.library.readonly(path) as db:
        assert db.execute("select minutes from recordings").fetchall() == []


def test_catalog_limits_and_duplicate(tmp_path, monkeypatch, capsys):
    for name, value in environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    root = tmp_path / "in"
    out = root / "transcripts"
    out.mkdir()
    monkeypatch.setattr(main.library, "probe", lambda p: ("2024-06-01 10:00:00", 5))
    for i in range(11):
        (root / f"{i}.m4a").write_text(str(i))
        (out / f"{i}.md").write_text("[00:00:02] Lamps\n" * (5 if i == 10 else 1))
    (root / "copy.m4a").write_text("0")

    def cli(*args):
        monkeypatch.setattr("sys.argv", ["recordings", *args])
        assert main.main() == 0
        return capsys.readouterr().out

    cli("rebuild")
    assert "copy.m4a duplicate" in cli("list", "--all")
    assert "0 recordings" in cli("search", "zebra")
    result = cli("search", "lamp")
    assert "5 matches" in result.splitlines()[0]
    assert "2 more passages" in result and "1 more recording" in result
    assert result.count("Lamps") == 12
    assert cli("search", "lamp", "--full").count("Lamps") == 15


def test_catalog_summaries(tmp_path, monkeypatch, capsys):
    for name, value in environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    root = tmp_path / "in"
    out = root / "transcripts"
    out.mkdir()
    monkeypatch.setattr(main.library, "probe", lambda p: ("2030-01-03 10:00:00", 5))
    (root / "one.m4a").write_bytes(b"first")
    (root / "two.m4a").write_bytes(b"second")
    transcript = out / "one.md"
    transcript.write_text("[00:00:04] Lamp speech\n")
    (out / "two.md").write_text("[00:00:01] Lamp too\n")
    (out / "topics.json").write_text(json.dumps({"one.m4a": {"topic": "Legacy topic"}}))

    def cli(*args, code=0):
        monkeypatch.setattr("sys.argv", ["recordings", *args])
        assert main.main() == code
        return capsys.readouterr()

    cli("rebuild")
    listing = cli("list").out
    assert "one.m4a" in listing and "two.m4a" in listing and "Legacy topic" not in listing
    assert "one.m4a" in cli("search", "lamp").out
    assert "No summary" in cli("show", "one.m4a", code=1).err

    folder = root / "summaries"
    folder.mkdir()
    target = folder / "one.md"
    fields = {
        "recording": "one.m4a",
        "place": "Studio",
        "transcript": main.library.summaries.transcript_hash([(4, "Lamp speech")]),
        "written_by": "Fake model, checked",
        "written_on": "2030-01-03",
    }
    head = "".join(f"{key}: {json.dumps(value)}\n" for key, value in fields.items())
    summary = f"---\n{head}---\n# Lighting decisions\n\nThe lamps were moved.\n"
    target.write_text(summary)
    # Recorders put a narrow space in some names.
    (root / "at\u202fnight.m4a").write_bytes(b"third")
    (out / "at\u202fnight.md").write_text("[00:00:04] Lamp speech\n")
    (folder / "at\u202fnight.md").write_text(
        summary.replace('"one.m4a"', '"at\u202fnight.m4a"').replace("Lighting", "Night")
        .replace('"Studio"', '"Garage"').replace("lamps", "doors")
    )
    assert "Indexed" in cli("rebuild").out
    assert cli("show", "at night.m4a").out.startswith("# Night decisions")
    assert "unchanged" in cli("rebuild").out
    assert "Lighting decisions" in cli("list").out
    assert "two.m4a" not in cli("list", "--place", "studio").out
    assert cli("show", "one.m4a").out == "# Lighting decisions\n\nThe lamps were moved.\n"
    assert "summary" in cli("search", "decisions").out
    results = cli("search", "lamp", "--place", "Studio").out.splitlines()
    assert len(results) == 3
    assert "Lighting decisions" in results[0]
    assert "summary [lamps]" in results[1]
    assert "00:00:04" in results[2]

    stat = target.stat()
    target.write_text(summary.replace("Lighting", "Fixtures"))
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    cli("rebuild")
    assert "Fixtures decisions" in cli("list").out

    transcript.write_text("[00:00:04] Lamp changed\n")
    cli("rebuild")
    assert "Fixtures decisions [out of date]" in cli("list").out
    assert "Fixtures decisions [out of date]" in cli("search", "lamp").out
    assert cli("show", "one.m4a").out.startswith("[out of date]\n")

    custom = tmp_path / "custom"
    custom.mkdir()
    target.rename(custom / target.name)
    cli("rebuild")
    assert "Fixtures decisions" not in cli("list").out
    monkeypatch.setenv("SUMMARIES_DIR", str(custom))
    cli("rebuild")
    assert "Fixtures decisions" in cli("list").out
    (custom / target.name).write_text(summary.replace("Fake model", "\\ud800"))
    assert "Skipping broken summary for one.m4a" in cli("rebuild").err
    (custom / target.name).write_text("invalid")
    assert "Skipping broken summary for one.m4a" in cli("rebuild").err
    assert "one.m4a" in cli("list").out
    assert "summary" not in cli("search", "lamp").out
