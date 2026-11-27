"""GPU broker awareness: the token-logger gate on apoc answers 503 while the broker has the card with
another tenant. Background work must yield (not wake the broker), and a gate hold that outlives
request_timeout must requeue the job, not burn an attempt. No network."""

import os
import sys
import tempfile
from unittest import mock

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
os.environ.setdefault("APP_ID", "recognize_llm")
os.environ.setdefault("APP_PERSISTENT_STORAGE", tempfile.mkdtemp())

import activity  # noqa: E402
import job_queue  # noqa: E402
import vision_client  # noqa: E402


class Cfg:
    chat_url = "http://gate:11434/v1/chat/completions"
    api_key = "k"
    llama_model = ""
    request_timeout = 180
    max_tokens = 64
    max_tags = 8
    prompt = "p"


def _resp(status):
    return httpx.Response(status, request=httpx.Request("GET", "http://gate:11434/v1/models"))


def test_models_url_next_to_chat_url():
    assert vision_client.models_url("http://h:11434/v1/chat/completions") == "http://h:11434/v1/models"
    assert vision_client.models_url("http://h:8080/v1/chat/completions/") == "http://h:8080/v1/models"


@pytest.mark.parametrize("status,state", [(200, "ready"), (404, "ready"), (401, "ready"),
                                          (503, "gpu_busy"), (502, "down"), (504, "down")])
def test_backend_state_reads_gate_status(status, state):
    with mock.patch.object(vision_client.httpx, "get", return_value=_resp(status)) as get:
        assert vision_client.backend_state(Cfg()) == state
        assert vision_client.backend_ready(Cfg()) is (state == "ready")
    assert get.call_args.args[0] == "http://gate:11434/v1/models"
    assert get.call_args.kwargs["headers"] == {"Authorization": "Bearer k"}


def test_backend_down_on_transport_error():
    with mock.patch.object(vision_client.httpx, "get", side_effect=httpx.ConnectError("refused")):
        assert vision_client.backend_state(Cfg()) == "down"


@pytest.mark.parametrize("state,busy", [("gpu_busy", True), ("down", False), ("ready", False)])
def test_only_gate_503_makes_the_queue_yield(state, busy):
    w = job_queue.Workers.__new__(job_queue.Workers)
    with mock.patch.object(job_queue.settings_mod, "load", return_value=Cfg()), \
         mock.patch.object(vision_client, "backend_state", return_value=state):
        assert w._gpu_busy(mock.MagicMock()) is busy


def _caption_with_timeout(ready: bool):
    client = mock.MagicMock()
    client.__enter__.return_value.post.side_effect = httpx.ReadTimeout("held")
    with mock.patch.object(vision_client.httpx, "Client", return_value=client), \
         mock.patch.object(vision_client, "backend_ready", return_value=ready):
        vision_client.VisionClient(Cfg()).caption(b"x", "image/jpeg")


def test_timeout_while_model_off_gpu_is_an_outage():
    with pytest.raises(vision_client.VisionUnavailable):
        _caption_with_timeout(ready=False)


def test_timeout_with_model_up_is_a_job_failure():
    with pytest.raises(vision_client.VisionError) as e:
        _caption_with_timeout(ready=True)
    assert not isinstance(e.value, vision_client.VisionUnavailable)


def test_yielding_worker_shows_waiting_gpu_and_resumes():
    activity._slots.clear()
    q = job_queue.Workers.__new__(job_queue.Workers)
    q._stop = mock.MagicMock()
    q._stop.is_set.return_value = False
    q._stop.wait.return_value = False
    q._outage_reason = job_queue.GPU_YIELD_REASON
    seen = []
    with mock.patch.object(job_queue.settings_mod, "load", return_value=Cfg()), \
         mock.patch.object(job_queue, "_vision_reachable", side_effect=[False, True]), \
         mock.patch.object(job_queue, "_safe_log") as log:
        orig = activity.set_slot
        with mock.patch.object(activity, "set_slot", side_effect=lambda *a, **k: (seen.append(a[1]), orig(*a, **k))):
            q._wait_for_vision(mock.MagicMock(), 0, yielding=True)
    assert seen == [activity.WAITING_GPU]
    log.assert_not_called()  # routine hand-over: no Nextcloud ERROR log
    assert all(c.args[0] == job_queue.GPU_YIELD_POLL for c in q._stop.wait.call_args_list)


def test_engine_status_yielding_is_not_paused():
    activity._slots.clear()
    activity.set_slot(0, activity.WAITING_GPU, detail="GPU busy")
    v = activity.engine_status(counts={"pending": 5}, throughput={}, workers_alive=1,
                               concurrency=1, include_details=True)
    assert v["health"] == "yielding"
    assert "5 queued" in v["message"]
    activity._slots.clear()
