"""Batch speech-to-text APIs.

Each adapter takes the prepared audio, the job's saved state and a ``save`` callback. It saves
every remote ID before moving on, so an interrupted job resumes instead of paying twice. It
returns the provider's JSON, or None when the job is still running.
"""

import json
import os
import time
import uuid

import httpx

POLLS = 30
POLL_SECONDS = 10


class RequestError(RuntimeError):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


class JobFailed(RuntimeError):
    """The provider accepted the job and then gave up on it."""


class OutOfCredit(RuntimeError):
    """The provider wants more credit or a higher spending limit, so try again later."""


class CreditFallback(RequestError):
    """The current key refused to start the job and another key remains."""


def request(method, url, **kwargs):
    if not url.startswith("https://"):
        raise ValueError("invalid endpoint")
    response = httpx.request(
        method, url, timeout=httpx.Timeout(300, connect=15), follow_redirects=False, **kwargs
    )
    if not 200 <= response.status_code < 300:
        raise RequestError(response.status_code)
    return response


def soniox_api(method, path, **kwargs):
    return request(
        method,
        "https://api.soniox.com/v1/" + path,
        headers={"Authorization": "Bearer " + os.environ["SONIOX_API_KEY"]},
        **kwargs,
    )


def soniox_find(kind, reference):
    """Return the ID of our own upload or job, or None when Soniox never created it."""
    params = {"limit": 100}
    while True:
        page = soniox_api("GET", kind, params=params).json()
        for item in page[kind]:
            if item.get("client_reference_id") == reference:
                return item["id"]
        if not page.get("next_page_cursor"):
            return None
        params["cursor"] = page["next_page_cursor"]


def soniox_terms(terms):
    """Keep the list within the documented context limit of about 10,000 characters."""
    kept, size = [], 0
    for term in terms:
        size += len(term) + 1
        if size > 10_000:
            break
        kept.append(term)
    return kept


def soniox(audio, state, save, terms):
    if state.get("reference"):
        file = state.get("file") or soniox_find("files", state["reference"])
    else:
        file = None
        save(reference=uuid.uuid4().hex)
    if not file:
        with audio.open("rb") as stream:
            file = soniox_api(
                "POST",
                "files",
                data={"client_reference_id": state["reference"]},
                files={"file": ("audio.wav", stream, "audio/wav")},
            ).json()["id"]
    if not state.get("file"):
        save(file=file)
    if not state.get("job"):
        # Creating the transcription is the only paid step.
        job = state.get("submitted") and soniox_find("transcriptions", state["reference"])
        if not job:
            body = {
                "model": state["model"],
                "file_id": state["file"],
                "client_reference_id": state["reference"],
                "enable_speaker_diarization": False,
                "enable_language_identification": True,
                # Without these, Soniox can write a whole Hindi recording in Urdu script.
                "language_hints": ["hi", "en"],
            }
            if terms:
                body["context"] = {"terms": soniox_terms(terms)}
            if not state.get("submitted"):
                save(submitted=True)
            try:
                job = soniox_api("POST", "transcriptions", json=body).json()["id"]
            except RequestError as exc:
                if exc.status < 500:  # refused outright, so nothing was charged
                    save(
                        submitted=False,
                        credit_exhausted=exc.status == 402 or state.get("credit_exhausted", False),
                    )
                raise
        save(job=job, credit_exhausted=False)
    path = "transcriptions/" + state["job"]
    for _ in range(POLLS):
        job = soniox_api("GET", path).json()
        if job["status"] == "completed":
            return soniox_api("GET", path + "/transcript").json()
        if job["status"] in ("error", "failed"):
            reason = job.get("error_type")
            if str(reason).endswith(("_balance_exhausted", "_budget_exhausted")):
                # Forget the refused job but keep the upload, so the next run submits it again.
                # Save first: if the delete is cut short, the next run still submits a new job.
                save(job=None, submitted=False, credit_exhausted=True)
                soniox_delete(path)
                raise OutOfCredit(reason)
            raise JobFailed(reason)
        time.sleep(POLL_SECONDS)


def soniox_delete(path):
    try:
        soniox_api("DELETE", path)
    except RequestError as exc:
        if exc.status != 404:
            raise


def soniox_cleanup(state):
    """Delete our copies. Otherwise Soniox keeps them for 30 days."""
    for kind, item in (("transcriptions", state.get("job")), ("files", state.get("file"))):
        if item:
            soniox_delete(f"{kind}/{item}")


def sarvam_api(key, method, path, **kwargs):
    return request(
        method,
        "https://api.sarvam.ai/speech-to-text/job/v1" + path,
        headers={"api-subscription-key": key},
        **kwargs,
    ).json()


def sarvam(audio, state, save, terms):
    keys = json.loads(os.environ["SARVAM_API_KEYS"])  # label to key, in the order to try them
    refused_credit = set(state.get("refused_credit", ())) & keys.keys()
    if not state.get("job"):
        params = {
            "model": state["model"],
            "mode": "codemix",
            "language_code": "hi-IN",
            "with_timestamps": True,
            "timestamp_granularity": "segment",
            "with_diarization": False,
        }
        if terms:  # the API takes 50 terms of up to 64 characters
            params["keyterms"] = [term for term in terms if len(term) <= 64][:50]
        labels = list(keys)
        if state.get("key") in keys:  # it refused to start this recording, so try it last
            after = labels.index(state["key"]) + 1
            labels = labels[after:] + labels[:after]
        for label in labels:
            try:
                job = sarvam_api(keys[label], "POST", "", json={"job_parameters": params})["job_id"]
            except RequestError as exc:
                if exc.status not in (402, 403):  # out of credit, or not a valid key
                    raise
                refused_credit.add(label)
                print(f"  {label}: {exc}")
                continue
            refused_credit.discard(label)
            save(job=job, key=label, refused_credit=sorted(refused_credit))
            break
        else:
            save(refused_credit=[], credit_exhausted=True)
            raise OutOfCredit("no Sarvam key has credit")
    # Only the key that created a job can see it.
    job, key = state["job"], keys[state["key"]]
    if not state.get("uploaded"):
        name = "audio.wav"
        links = sarvam_api(key, "POST", "/upload-files", json={"job_id": job, "files": [name]})
        with audio.open("rb") as stream:
            # The signed URL carries its own credentials, so the API key is never sent there.
            request(
                "PUT",
                links["upload_urls"][name]["file_url"],
                content=stream,
                headers={
                    "Content-Length": str(audio.stat().st_size),
                    "Content-Type": "audio/wav",
                    "x-ms-blob-type": "BlockBlob",
                },
            )
        save(uploaded=True)
    if not state.get("started"):
        if not state.get("submitted"):
            save(submitted=True)
        # After an unclear reply the job may already be running, so ask before starting it.
        if sarvam_api(key, "GET", f"/{job}/status")["job_state"] in ("Accepted", "Pending"):
            try:
                sarvam_api(key, "POST", f"/{job}/start")
            except RequestError as exc:
                if exc.status == 402:  # never started, so the next run can use another key
                    refused_credit.add(state["key"])
                    exhausted = refused_credit == keys.keys()
                    save(
                        job=None, uploaded=False, submitted=False,
                        refused_credit=[] if exhausted else sorted(refused_credit),
                        credit_exhausted=exhausted or state.get("credit_exhausted", False),
                    )
                    if exhausted:
                        raise OutOfCredit("no Sarvam key has credit") from None
                    raise CreditFallback(exc.status) from None
                raise
        save(started=True, refused_credit=[], credit_exhausted=False)
    for _ in range(POLLS):
        status = sarvam_api(key, "GET", f"/{job}/status")
        if status["job_state"] in ("Completed", "PartiallyCompleted", "Failed"):
            for detail in status.get("job_details") or []:
                if detail.get("state") == "Success" and detail.get("outputs"):
                    name = detail["outputs"][0]["file_name"]
                    links = sarvam_api(
                        key, "POST", "/download-files", json={"job_id": job, "files": [name]}
                    )
                    return request("GET", links["download_urls"][name]["file_url"]).json()
            raise JobFailed(status["job_state"])
        time.sleep(POLL_SECONDS)


ADAPTERS = {"soniox": soniox, "sarvam": sarvam}
CLEANUP = {"soniox": soniox_cleanup}
KEYS = {"soniox": "SONIOX_API_KEY", "sarvam": "SARVAM_API_KEYS"}

# Paise reserved for each started minute. List prices plus 18% tax, rounded up. Soniox bills
# by token in dollars, and Hindi with a word list measured about 25 paise before tax.
RATES = {"soniox": 30, "sarvam": 65}

# The longest file each batch API accepts.
MAX_SECONDS = {"soniox": 300 * 60, "sarvam": 120 * 60}
