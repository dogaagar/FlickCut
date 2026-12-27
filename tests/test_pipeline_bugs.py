"""tests/test_pipeline_bugs.py - Regression tests for verified pipeline bugs (#2, #3, #6, #7, #10, #11, #12)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import _isolate  # noqa: E402

HOME = _isolate.temp_home("af_pipe_bugs_")

import captions  # noqa: E402
import facecam  # noqa: E402
import hype  # noqa: E402
from layout_types import Moment  # noqa: E402


def test_run_asr_no_concurrent_transcribe_on_same_model() -> None:
    """Finding #2: _run_asr and transcribe must not run .transcribe() concurrently on one WhisperModel."""
    class FakeModel:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.active = 0
            self.max_active = 0
            self.calls = 0

        def transcribe(self, audio, **kwargs):
            with self._lock:
                self.calls += 1
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                time.sleep(0.25)
                seg = SimpleNamespace(
                    start=0.0,
                    end=1.0,
                    text="hello world",
                    no_speech_prob=0.0,
                    avg_logprob=-0.1,
                    compression_ratio=1.0,
                    words=[SimpleNamespace(start=0.0, end=0.5, word="hello", probability=0.9),
                           SimpleNamespace(start=0.5, end=1.0, word="world", probability=0.9)],
                )
                return iter([seg]), SimpleNamespace(language="en")
            finally:
                with self._lock:
                    self.active -= 1

    m = FakeModel()
    audio = np.ones(captions.SR * 4, dtype=np.float32) * 0.1
    t0 = time.time()
    segs, _info, hit = captions._run_asr(
        m, audio, {}, deadline=t0 + 0.05, hard_deadline=t0 + 0.08
    )
    assert hit == 0.0, f"expected timeout hit at 0.0, got {hit}"
    assert segs == []
    # Launch a second _run_asr on the same model while the first worker is still inside transcribe().
    segs2, _info2, hit2 = captions._run_asr(m, audio, {}, deadline=time.time() + 2.0)
    assert hit2 is None
    assert len(segs2) == 1
    assert m.max_active == 1, f"concurrent transcribe calls detected: {m.max_active}"

    # Verify transcribe() skips tail retry when used_model == DETECT_MODEL (same model instance).
    m2 = FakeModel()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav_path = Path(tf.name)
    try:
        prof = captions.profile_for_language("en", model=captions.DETECT_MODEL)
        with mock.patch.object(captions, "load_audio", return_value=np.ones(captions.SR * 10, dtype=np.float32) * 0.1), \
             mock.patch.object(captions, "speech_regions", return_value=[(0.0, 9.0)]), \
             mock.patch.object(captions, "_load_model_with_fallback", return_value=(captions.DETECT_MODEL, m2)), \
             mock.patch.object(captions, "_run_asr", return_value=([], None, 2.0)) as mock_asr:
            tr = captions.transcribe(wav_path, profile=prof, time_budget_s=1.0, fill_gaps=False)
        assert mock_asr.call_count == 1, f"expected no tail retry on DETECT_MODEL, got {mock_asr.call_count}"
        assert "tail_filled_with" not in tr.debug
    finally:
        wav_path.unlink(missing_ok=True)


def test_gpu_libs_and_device_cache_thread_safety() -> None:
    """Finding #3: _use_downloaded_gpu_libs and detect_whisper_device are guarded by _MODEL_LOCK."""
    assert isinstance(captions._MODEL_LOCK, type(threading.RLock()))

    orig_added = captions._GPU_LIBS_ADDED
    orig_cache = captions._DEVICE_CACHE
    try:
        captions._GPU_LIBS_ADDED = False
        captions._DEVICE_CACHE = None

        with tempfile.TemporaryDirectory(prefix="af_gpulib_") as td:
            lib_dir = Path(td)
            fake_gpu = types.SimpleNamespace(LIB_DIR=lib_dir, lib_dir_if_ready=lambda: lib_dir)
            add_calls = 0

            def slow_add_dll(_p: str):
                nonlocal add_calls
                # While inside add_dll_directory, _GPU_LIBS_ADDED must still be False.
                assert not captions._GPU_LIBS_ADDED
                time.sleep(0.05)
                add_calls += 1

            with mock.patch.dict(sys.modules, {"gpu": fake_gpu}), \
                 mock.patch.object(os, "add_dll_directory", side_effect=slow_add_dll, create=True):
                results: list[bool] = []
                barrier = threading.Barrier(4)

                def worker():
                    barrier.wait()
                    captions._use_downloaded_gpu_libs()
                    results.append(captions._GPU_LIBS_ADDED)

                threads = [threading.Thread(target=worker) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5)
                assert all(results)
                assert add_calls == 1, f"expected 1 setup call, got {add_calls}"

            # If add_dll_directory raises, _GPU_LIBS_ADDED must stay False.
            captions._GPU_LIBS_ADDED = False
            with mock.patch.dict(sys.modules, {"gpu": fake_gpu}), \
                 mock.patch.object(os, "add_dll_directory", side_effect=OSError("boom"), create=True):
                captions._use_downloaded_gpu_libs()
                assert not captions._GPU_LIBS_ADDED

        # detect_whisper_device() concurrency under _MODEL_LOCK (with _cuda_runtime_ready calling _use_downloaded_gpu_libs).
        captions._DEVICE_CACHE = None
        captions._GPU_LIBS_ADDED = False
        probe_calls = 0
        fake_ct2 = types.SimpleNamespace(
            get_cuda_device_count=lambda: 1,
            get_supported_compute_types=lambda _dev: ["float16", "int8"],
        )

        def fake_runtime_ready():
            nonlocal probe_calls
            probe_calls += 1
            captions._use_downloaded_gpu_libs()
            time.sleep(0.03)
            return False

        with mock.patch.dict(sys.modules, {"ctranslate2": fake_ct2}), \
             mock.patch.dict(os.environ, {"FLICKCUT_WHISPER_DEVICE": ""}), \
             mock.patch.object(captions, "_cuda_runtime_ready", side_effect=fake_runtime_ready):
            devs = []
            barrier = threading.Barrier(4)

            def d_worker():
                barrier.wait()
                devs.append(captions.detect_whisper_device())

            threads = [threading.Thread(target=d_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            assert probe_calls == 1, f"expected 1 device probe, got {probe_calls}"
            assert devs == [("cpu", "int8")] * 4
    finally:
        captions._GPU_LIBS_ADDED = orig_added
        captions._DEVICE_CACHE = orig_cache


def test_ensure_font_lock_and_permission_error_and_idle_timer() -> None:
    """Finding #10: ensure_font lock + PermissionError fallback; get_model/release_models_when_idle locking."""
    with tempfile.TemporaryDirectory(prefix="af_fonts_") as td:
        fdir = Path(td)
        target = fdir / captions.CAPTION_FONT_FILE
        payload = b"OTTO" + b"\x00" * 1_100_000
        dl_calls = 0
        dl_lock = threading.Lock()

        class FakeResp:
            def __init__(self, data: bytes):
                self._data = data
                self._pos = 0

            def read(self, n: int = -1) -> bytes:
                if n is None or n < 0:
                    chunk = self._data[self._pos:]
                    self._pos = len(self._data)
                    return chunk
                chunk = self._data[self._pos:self._pos + n]
                self._pos += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=120):
            nonlocal dl_calls
            with dl_lock:
                dl_calls += 1
            time.sleep(0.04)
            return FakeResp(payload)

        with mock.patch.object(captions, "FONTS_DIR", fdir), \
             mock.patch.object(captions.urllib.request, "urlopen", side_effect=fake_urlopen):
            barrier = threading.Barrier(4)
            got_paths: list[Path] = []

            def f_worker():
                barrier.wait()
                got_paths.append(captions.ensure_font())

            threads = [threading.Thread(target=f_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            assert dl_calls == 1, f"expected 1 concurrent download, got {dl_calls}"
            assert all(p == target for p in got_paths)

        # PermissionError on os.replace when target already exists & is valid must succeed and remove .part temp file.
        target2_dir = Path(td) / "perm"
        target2_dir.mkdir()
        target2 = target2_dir / captions.CAPTION_FONT_FILE

        def fake_replace_perm(src, dst):
            Path(dst).write_bytes(payload)
            raise PermissionError("file in use")

        with mock.patch.object(captions, "FONTS_DIR", target2_dir), \
             mock.patch.object(captions.urllib.request, "urlopen", side_effect=fake_urlopen), \
             mock.patch.object(captions.os, "replace", side_effect=fake_replace_perm):
            res = captions.ensure_font()
            assert res == target2
            leftover = list(target2_dir.glob(".font.*.part"))
            assert leftover == [], f"temp font file leaked: {leftover}"

    # Verify get_model updates _LAST_USED after load completes and release_models_when_idle frees cleanly.
    orig_models = dict(captions._MODELS)
    orig_last = captions._LAST_USED
    orig_timer = captions._IDLE_TIMER
    orig_cache = captions._DEVICE_CACHE
    try:
        captions._MODELS.clear()
        captions._DEVICE_CACHE = ("cpu", "int8")
        if captions._IDLE_TIMER is not None:
            captions._IDLE_TIMER.cancel()
            captions._IDLE_TIMER = None

        def slow_whisper_model(*args, **kwargs):
            time.sleep(0.15)
            return object()

        fake_fw = types.SimpleNamespace(WhisperModel=slow_whisper_model)
        t_before = time.monotonic()
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw}):
            m = captions.get_model("tiny", force_cpu=True)
        assert m is not None
        assert captions._LAST_USED - t_before >= 0.12, "_LAST_USED was not updated after model load"

        captions.release_models_when_idle(after_s=0.1)
        deadline = time.monotonic() + 2.0
        while captions._MODELS and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(captions._MODELS) == 0, "idle timer did not release loaded model"
    finally:
        with captions._MODEL_LOCK:
            if captions._IDLE_TIMER is not None:
                captions._IDLE_TIMER.cancel()
            captions._IDLE_TIMER = orig_timer
            captions._LAST_USED = orig_last
            captions._MODELS.clear()
            captions._MODELS.update(orig_models)
            captions._DEVICE_CACHE = orig_cache


def test_facecam_fer_session_lock_reentrancy_and_single_init() -> None:
    """Finding #6: _fer_session initializes once under _model_lock without deadlocking ensure_models."""
    assert isinstance(facecam._model_lock, type(threading.RLock()))
    orig_sess = facecam._fer_sess
    try:
        facecam._fer_sess = None
        init_calls = 0

        def fake_ensure_models(names=("yunet", "anime")):
            with facecam._model_lock:
                return {"ferplus": Path("fake_ferplus.onnx")}

        class FakeSessionOptions:
            intra_op_num_threads = 1

        sentinel = object()

        def fake_inf_sess(path, so, providers=None):
            nonlocal init_calls
            init_calls += 1
            time.sleep(0.05)
            return sentinel

        fake_ort = types.SimpleNamespace(SessionOptions=FakeSessionOptions, InferenceSession=fake_inf_sess)
        with mock.patch.object(facecam, "ensure_models", side_effect=fake_ensure_models), \
             mock.patch.dict(sys.modules, {"onnxruntime": fake_ort}):
            barrier = threading.Barrier(6)
            got = []

            def worker():
                barrier.wait()
                got.append(facecam._fer_session())

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            assert init_calls == 1, f"expected 1 InferenceSession init, got {init_calls}"
            assert all(s is sentinel for s in got)
    finally:
        facecam._fer_sess = orig_sess


def test_facecam_reaction_score_skips_degenerate_box() -> None:
    """Finding #7: degenerate/out-of-bounds YuNet boxes must be skipped instead of crashing cvtColor."""
    aw, ah, n_frames = 320, 240, 6
    raw_bytes = np.zeros((n_frames, ah, aw, 3), dtype=np.uint8).tobytes()

    class FakeDet:
        def __init__(self, boxes_per_call):
            self._boxes = boxes_per_call
            self._idx = 0

        def detect(self, _frame):
            b = self._boxes[self._idx]
            self._idx += 1
            return 1, np.array(b, dtype=np.float32) if b else None

    class FakeSess:
        def get_inputs(self):
            return [SimpleNamespace(name="input")]

        def run(self, _out, feed):
            batch = next(iter(feed.values()))
            logits = np.zeros((len(batch), len(facecam.FER_LABELS)), dtype=np.float32)
            logits[:, 1] = 2.0  # happiness
            return [logits]

    # Frame 0 has an off-edge box (x=-30, w=30 -> x1=0, x0=0 => width 0); frames 1..5 have valid boxes.
    boxes_mixed = [
        [[-30.0, 10.0, 30.0, 30.0]],
        [[80.0, 60.0, 50.0, 50.0]],
        [[80.0, 60.0, 50.0, 50.0]],
        [[80.0, 60.0, 50.0, 50.0]],
        [[80.0, 60.0, 50.0, 50.0]],
        [[80.0, 60.0, 50.0, 50.0]],
    ]
    det_mixed = FakeDet(boxes_mixed)
    with mock.patch.object(facecam, "ensure_models", return_value={"yunet": Path("fake.onnx")}), \
         mock.patch.object(facecam, "_fer_session", return_value=FakeSess()), \
         mock.patch.object(facecam, "_probe", return_value=(aw, ah, 2.0)), \
         mock.patch.object(facecam, "_run", return_value=SimpleNamespace(stdout=raw_bytes)), \
         mock.patch.object(facecam.cv2.FaceDetectorYN, "create", return_value=det_mixed):
        res = facecam.reaction_score("dummy.mp4", fps=3.0)
        assert isinstance(res, dict), f"expected valid reaction dict despite degenerate frame 0, got {res}"
        assert res["emotion"] == "happiness"

    # All frames degenerate -> cleanly returns None without raising.
    det_all_bad = FakeDet([[[-30.0, 10.0, 30.0, 30.0]]] * n_frames)
    with mock.patch.object(facecam, "ensure_models", return_value={"yunet": Path("fake.onnx")}), \
         mock.patch.object(facecam, "_fer_session", return_value=FakeSess()), \
         mock.patch.object(facecam, "_probe", return_value=(aw, ah, 2.0)), \
         mock.patch.object(facecam, "_run", return_value=SimpleNamespace(stdout=raw_bytes)), \
         mock.patch.object(facecam.cv2.FaceDetectorYN, "create", return_value=det_all_bad):
        assert facecam.reaction_score("dummy.mp4", fps=3.0) is None


def test_iter_audio_file_closes_temp_on_popen_error() -> None:
    """Finding #11: iter_audio_file closes TemporaryFile even if Popen raises."""
    created_files: list = []
    orig_temp = tempfile.TemporaryFile

    def spy_temp(*args, **kwargs):
        fh = orig_temp(*args, **kwargs)
        created_files.append(fh)
        return fh

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        dummy_media = Path(tf.name)
    try:
        with mock.patch.object(hype, "ffmpeg_exe", return_value="ffmpeg"), \
             mock.patch.object(tempfile, "TemporaryFile", side_effect=spy_temp), \
             mock.patch.object(subprocess, "Popen", side_effect=OSError("spawn failed")):
            try:
                list(hype.iter_audio_file(dummy_media))
                raise AssertionError("expected OSError from Popen")
            except OSError as exc:
                assert "spawn failed" in str(exc)
        assert len(created_files) == 1
        assert created_files[0].closed, "TemporaryFile handle leaked on Popen failure"
    finally:
        dummy_media.unlink(missing_ok=True)


def test_make_moment_empty_and_blend_pick_invariants() -> None:
    """Finding #12: _score_block returns empty array dict on n <= 0; _make_moment returns Moment; _blend_pick preserves min_gap and _max_in_hour."""
    empty_F = np.zeros((0, len(hype.FEAT_KEYS)), np.float32)
    rb = hype._score_block(0, 0, empty_F, None, None)
    assert isinstance(rb, dict), f"expected dict from _score_block on empty F, got {type(rb)}"
    assert rb["valid"].dtype == bool and rb["valid"].shape == (0,)
    assert rb["raw"].dtype == np.float32 and rb["score"].shape == (0,)
    m = hype._make_moment(0, {}, empty_F, 0, 0, 0.0, (20.0, 60.0))
    assert isinstance(m, Moment), f"expected Moment, got {type(m)}"
    assert (m.peak, m.start, m.end, m.score, m.reasons) == (0.0, 0.0, 0.0, 0.0, {})

    # 1) _blend_pick min_gap test:
    # Suppose min_gap=20, pick 1 at i1=100 snaps right by BLEND_SNAP (+5 -> 105),
    # and pick 2 at i2=120 (within min_gap=20 of 105, though >= 20 from 100!) has peak at 120.
    # Previously fallback appended i2=120 anyway, violating min_gap (120 - 105 = 15 < 20).
    n = 300
    min_gap = 20
    score = np.zeros(n, np.float32)
    order = np.zeros(n, np.float32)
    score[100] = 3.5
    score[100 + hype.BLEND_SNAP] = 5.0
    score[120] = 4.0
    order[100] = 10.0
    order[120] = 9.0
    chosen: list[int] = []
    hype._blend_pick(score, order, None, chosen, budget=5, n=n, min_gap=min_gap, max_per_hour=10, min_score=3.2)
    for a_idx in range(len(chosen)):
        for b_idx in range(a_idx + 1, len(chosen)):
            assert abs(chosen[a_idx] - chosen[b_idx]) >= min_gap, f"min_gap broken in chosen={chosen}"

    # 2) _blend_pick _max_in_hour test:
    # Pre-seed chosen with max_per_hour=2 items at [100, 200] (so window [100, 3700) is full!).
    # A pick at i=3702 is outside [100, 3700) (since 3702 - 100 = 3602 >= 3600),
    # but snapping left by BLEND_SNAP (-5 -> 3697) pulls it into [100, 3700) where count would become 3!
    # Our fix must reject j=3697 and instead keep i=3702 (or reject if neither satisfies _max_in_hour).
    n2 = 4000
    score2 = np.zeros(n2, np.float32)
    order2 = np.zeros(n2, np.float32)
    score2[100] = 20.0
    score2[200] = 20.0
    score2[3702] = 4.0
    score2[3702 - hype.BLEND_SNAP] = 6.0
    order2[3702] = 10.0
    chosen2 = [100, 200]
    hype._blend_pick(score2, order2, None, chosen2, budget=5, n=n2, min_gap=20, max_per_hour=2, min_score=3.2)
    for idx, c in enumerate(chosen2):
        others = chosen2[:idx] + chosen2[idx + 1:]
        assert hype._max_in_hour(others, c) < 2, f"_max_in_hour exceeded for {c} in {chosen2}"
    assert 3697 not in chosen2, f"snap into full hour window should not be chosen: {chosen2}"


def main() -> int:
    tests = [
        test_run_asr_no_concurrent_transcribe_on_same_model,
        test_gpu_libs_and_device_cache_thread_safety,
        test_ensure_font_lock_and_permission_error_and_idle_timer,
        test_facecam_fer_session_lock_reentrancy_and_single_init,
        test_facecam_reaction_score_skips_degenerate_box,
        test_iter_audio_file_closes_temp_on_popen_error,
        test_make_moment_empty_and_blend_pick_invariants,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    print(f"ALL PASS ({len(tests)} tests)" if failed == 0 else f"FAILED {failed}/{len(tests)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
