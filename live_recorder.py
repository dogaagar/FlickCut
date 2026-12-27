"""
Live stream recording and clipping helpers extracted from bot.py:
- LiveRecorder: records live HLS streams (Twitch / Kick) into rolling segments on disk and cuts clips.
- LiveRecordingAudio: feeds recorded segment audio to LiveHype and submits moments to ClipScheduler.
- LiveLook: optional face / motion / OCR closer look on live moments before clipping.
- ClipNowWatcher: handles manual "Clip that!" and "Widen" requests while a stream is live.
"""

from __future__ import annotations

import json
import math
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bot import ClipScheduler, State, Stream


def _bot():
    """Return the active bot module (supporting both `import bot` and `python bot.py` as __main__)."""
    m = sys.modules.get("bot")
    if m is not None:
        return m
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and Path(getattr(main_mod, "__file__", "") or "").name == "bot.py":
        return main_mod
    import bot
    return bot


class LiveRecorder(threading.Thread):
    """Twitch / Kick live streams have no rewind (DVR), so a moment can't be downloaded after the fact. While the
    stream is live this records it into short pieces on disk; the hype detector listens to them and clips are cut
    from them. Only the last KEEP_SECONDS are kept. Times are seconds since the broadcast started."""

    SEGMENT_SECONDS = 6
    KEEP_SECONDS = 30 * 60
    HLS_LATENCY = 8.0          # the recording starts this far behind real time (live playlist delay), roughly

    def __init__(self, stream: Stream, stop: threading.Event):
        super().__init__(name="record", daemon=True)
        b = _bot()
        self.stream, self.stop_evt = stream, stop
        info = stream.info()
        self.broadcast_id = str(info.get("id") or "live")
        self.broadcast_start = float(info.get("release_timestamp") or info.get("timestamp") or time.time())
        self.dir = b.WORK_DIR / f"{b._job_scope(stream.cfg)}_{stream.video_id}_rec"
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.segments: list[tuple[Path, float, float]] = []    # (file, start, end) in stream seconds, in order
        self.lock = threading.Lock()
        self._pinned_from: float | None = None                   # a clip is being cut from here on: don't delete
        self.finished = False
        self.disk_full = False
        self._proc: subprocess.Popen | None = None

    @property
    def edge(self) -> float:
        with self.lock:
            return self.segments[-1][2] if self.segments else 0.0

    @property
    def first(self) -> float | None:
        """Earliest stream second still in the recording."""
        with self.lock:
            return self.segments[0][1] if self.segments else None

    def _hls_url(self, force: bool) -> str:
        b = _bot()
        info = self.stream.info(force=force)
        fmts = [f for f in info.get("formats") or [] if f.get("url")
                and f.get("vcodec") not in (None, "none") and str(f.get("protocol", "")).startswith("m3u8")]
        ok = [f for f in fmts if (f.get("height") or 0) <= b.MAX_SOURCE_HEIGHT] or fmts
        if not ok:
            raise RuntimeError("no live video format found")
        return max(ok, key=lambda f: (f.get("height") or 0, f.get("fps") or 0, f.get("tbr") or 0))["url"]

    def _still_live(self) -> bool:
        try:
            return self.stream.info(force=True).get("live_status") == "is_live"
        except Exception:
            return True                  # can't tell (network): assume it's still on and keep trying

    def _collect(self, part: Path, base: float, seen: int) -> int:
        """Pick up pieces ffmpeg has finished (listed in its csv), with their stream times."""
        try:
            rows = [r.split(",") for r in (part / "list.csv").read_text(encoding="utf-8").splitlines() if r.strip()]
        except OSError:
            return seen
        new = []
        for r in rows[seen:]:
            try:
                new.append((part / r[0], base + float(r[1]), base + float(r[2])))
            except (IndexError, ValueError):
                break
        if new:
            with self.lock:
                self.segments.extend(new)
        return seen + len(new)

    def _prune(self) -> None:
        b = _bot()
        with self.lock:
            limit = (self.segments[-1][2] if self.segments else 0.0) - self.KEEP_SECONDS
            if self._pinned_from is not None:
                limit = min(limit, self._pinned_from)
            while self.segments and self.segments[0][2] < limit:
                old = self.segments.pop(0)
                b.safe_unlink(old[0])

    def run(self) -> None:
        b = _bot()
        part_no, fails, seen = 0, 0, 0
        url, reuse = "", False
        b.log.info("Recording the live stream so moments can be clipped (keeps the last %d min on disk)",
                   self.KEEP_SECONDS // 60)
        try:
            while not self.stop_evt.is_set():
                try:
                    # after a drop, first reconnect to the same playlist (its link stays valid for hours);
                    # only ask the site again if that fails straight away
                    if not (reuse and url):
                        url = self._hls_url(force=part_no > 0)
                except Exception as e:
                    if not self._still_live():
                        b.log.info("Stream ended")
                        break
                    fails += 1
                    if fails > 30:
                        b.log.error("Can't open the live stream (%s) - giving up", str(e)[:150])
                        break
                    self.stop_evt.wait(10)
                    continue
                part_no += 1
                part = self.dir / f"p{part_no:03d}"
                part.mkdir(parents=True, exist_ok=True)
                base = max(0.0, time.time() - self.broadcast_start - self.HLS_LATENCY)
                web = ["-user_agent", b.BROWSER_UA, "-rw_timeout", "20000000"] if url.startswith("http") else []
                cmd = [b.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", *web,
                       "-i", url, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                       "-f", "segment", "-segment_time", str(self.SEGMENT_SECONDS), "-segment_format", "mpegts",
                       "-reset_timestamps", "1", "-segment_list", str(part / "list.csv"),
                       "-segment_list_type", "csv", str(part / "s%06d.ts")]
                started = time.time()
                seen = 0
                with open(part / "ffmpeg.log", "wb") as errf:
                    self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                  stderr=errf, creationflags=b._NO_WINDOW)
                    checked = 0.0
                    while self._proc.poll() is None and not self.stop_evt.is_set():
                        self.stop_evt.wait(2)
                        seen = self._collect(part, base, seen)
                        self._prune()
                        if time.time() - checked > 30:
                            checked = time.time()
                            free = b.disk_free_gb(self.dir)
                            if free < b.LOW_DISK_GB:
                                b.log.error("Stopped recording: the disk is almost full (%.1f GB free). Free up space "
                                            "and Flickcut will pick the stream up again", free)
                                self.disk_full = True
                                break
                    if self._proc.poll() is None:
                        self._proc.terminate()
                        try:
                            self._proc.wait(10)
                        except subprocess.TimeoutExpired:
                            self._proc.kill()
                            try:
                                self._proc.wait(timeout=5)
                            except Exception:
                                pass
                self._collect(part, base, seen)
                if self.stop_evt.is_set() or self.disk_full:
                    break
                if not self._still_live():
                    b.log.info("Stream ended - recording finished")
                    break
                ran = time.time() - started
                fails = 0 if ran > 120 else fails + 1
                reuse = ran > 20 and not reuse        # alternate: same link once, then a fresh one
                err = (part / "ffmpeg.log").read_text(encoding="utf-8", errors="replace").strip()[-200:]
                if fails > 20:
                    b.log.error("Live recording keeps dropping (%s) - giving up", err or "no details")
                    break
                b.log.warning("Live recording interrupted (%s) - reconnecting", err or "connection lost")
                self.stop_evt.wait(3)
        finally:
            if self._proc is not None and self._proc.poll() is None:
                self._proc.kill()
                try:
                    self._proc.wait(timeout=5)
                except Exception:
                    pass
            self.finished = True

    def cut(self, start: float, end: float, out: Path) -> Path:
        """Clip [start, end] (stream seconds) out of the recording into an mp4."""
        b = _bot()
        deadline = time.time() + 180
        while self.edge < end and not self.finished and time.time() < deadline:
            time.sleep(2)                 # the end of the moment is still being recorded
        with self.lock:
            segs = [x for x in self.segments if x[2] > start and x[1] < end]
            if segs:
                self._pinned_from = segs[0][1]
        if not segs:
            raise RuntimeError("that part of the live stream is no longer in the recording")
        lst = out.with_suffix(".txt")
        try:
            def esc(path: Path) -> str:
                return path.as_posix().replace("'", "'\\''")

            lst.write_text("".join(f"file '{esc(x[0])}'\n" for x in segs), encoding="utf-8")
            ss = max(0.0, start - segs[0][1])
            dur = max(1.0, min(end, segs[-1][2]) - max(start, segs[0][1]))
            subprocess.run([b.ffmpeg_exe(), "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                            "-ss", f"{ss:.3f}", "-t", f"{dur:.3f}", "-map", "0:v:0", "-map", "0:a:0?",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-c:a", "aac", "-b:a", "160k",
                            "-movflags", "+faststart", str(out)],
                           check=True, stdin=subprocess.DEVNULL, creationflags=b._NO_WINDOW, timeout=900)
        finally:
            with self.lock:
                self._pinned_from = None
            b.safe_unlink(lst)
        return out


class LiveRecordingAudio(threading.Thread):
    """Feeds the recording's audio to LiveHype piece by piece and queues moments as it decides them."""

    def __init__(self, rec: LiveRecorder, scheduler: ClipScheduler, lh, stop: threading.Event):
        super().__init__(name="live", daemon=True)
        self.rec, self.scheduler, self.lh, self.stop_evt = rec, scheduler, lh, stop
        self.fed_to = -1.0
        self.finished = False

    def run(self) -> None:
        b = _bot()
        b.log.info("Live hype detection running (the first minute of listening sets the baseline)")
        try:
            while not self.stop_evt.is_set():
                with self.rec.lock:
                    todo = [x for x in self.rec.segments if x[2] > self.fed_to + 0.01]
                for path, a, b_end in todo:
                    if self.stop_evt.is_set():
                        break
                    try:
                        x = b.decode_audio_16k(path)
                        if len(x):
                            self.lh.feed_audio(a, x)
                    except Exception as e:
                        b.log.debug("skipping unreadable live piece %s: %s", path.name, e)
                    self.fed_to = b_end
                for m in self.lh.poll(self.rec.edge):
                    self.scheduler.submit_moment(m, "live")
                if self.scheduler.look is not None:
                    for m in self.lh.take_near():
                        self.scheduler.look.add(m, rescue=True)
                if todo:
                    try:
                        b.write_live_meter(self.scheduler, self.lh, self.rec.edge)
                    except Exception as e:
                        b.log.debug("live meter: %s", e)
                if self.rec.finished and not todo:
                    b.log.info("Stream ended - deciding the last moments")
                    for m in self.lh.flush():
                        self.scheduler.submit_moment(m, "live")
                    break
                self.stop_evt.wait(5)
        finally:
            self.finished = True


class LiveLook(threading.Thread):
    """Live streams: a closer look at a moment before it is clipped, from the stream's own recording.

    * a moment the sound/chat picked: skipped only when nothing backs it up - the streamer's face stays blank and
      the picture is calm (never a strong moment, never a chat explosion);
    * a near-miss (just under the bar, or held back by the hourly budget): clipped after all when the face
      clearly reacts or the picture explodes.
    Faces are given up on for the stream after a few looks without one (no facecam)."""

    MAX_WAITING = 4

    def __init__(self, stream: Stream, scheduler: ClipScheduler, lh, stop: threading.Event):
        super().__init__(name="livelook", daemon=True)
        b = _bot()
        self.stream, self.scheduler, self.lh, self.stop_evt = stream, scheduler, lh, stop
        self.q: queue.Queue = queue.Queue()
        self.faces = b.FACE_REACTIONS            # turned off after a few looks without a face
        self.looks = self.with_face = 0
        self.feeders: list = []                 # the live detector threads that hand moments to this one
        self.busy = False

    @property
    def finished(self) -> bool:
        """Done once the detectors are done and nothing is waiting here (lets the job end after the stream)."""
        return (self.q.empty() and not self.busy
                and all(getattr(t, "finished", False) or not t.is_alive() for t in self.feeders))

    def add(self, m, *, rescue: bool) -> bool:
        """Queue a moment. False = not taken (queue full / thread not running): the caller clips it directly."""
        if not self.is_alive():
            return False
        if self.q.qsize() >= self.MAX_WAITING:
            return rescue                       # busy: a near-miss is dropped, a real moment is clipped directly
        self.q.put((m, rescue))
        return True

    def _look(self, m):
        import facecam

        b = _bot()
        out = b.WORK_DIR / f"{b._job_scope(self.stream.cfg)}_{self.stream.video_id}_look_{int(m.peak)}.mp4"
        try:
            a = max(0.0, m.peak - 7.0)
            b.download_clip(self.stream, a, m.peak + 5.0, out, fast_cut=True)
            face = facecam.reaction_score(out) if self.faces else None
            motion = facecam.motion_score(out) if b.MOTION_SIGNAL else None
            if b.OCR_SIGNAL:
                b._apply_screen_text(m, out, m.peak - a)
        except Exception as e:
            b.log.debug("live look at %s failed: %s", b.hms(m.peak), e)
            return None, None
        finally:
            b.safe_unlink(out)
        self.looks += 1
        self.with_face += bool(face)
        if self.faces and self.looks >= 4 and self.with_face <= 1:
            self.faces = False
            b.log.info("No facecam face in the live picture - live checks use the picture only from now on")
        return face, motion

    def run(self) -> None:
        b = _bot()
        while not self.stop_evt.is_set():
            try:
                m, rescue = self.q.get(timeout=2)
            except queue.Empty:
                continue
            self.busy = True
            try:
                self._handle(m, rescue)
            except Exception as e:
                b.log.warning("live look failed (%s) - clipping without it", e)
                if not rescue:
                    self.scheduler.submit_moment(m, "live", looked=True)
            finally:
                self.busy = False
        while True:                             # stopping: clip what is still waiting, without a closer look
            try:
                m, rescue = self.q.get_nowait()
            except queue.Empty:
                break
            if not rescue:
                self.scheduler.submit_moment(m, "live", looked=True)

    def _handle(self, m, rescue: bool) -> None:
        b = _bot()
        r = m.reasons
        face, motion = self._look(m)
        fv = face["react"] if face else None
        mv = motion["motion"] if motion else None
        if fv is not None:
            r["face"], r["face_emotion"] = fv, face["emotion"]
            if fv >= 0.5 and r.get("kind") in ("audio", "loud", "chat", "action") and face["emotion"] in b._EMOTION_KIND:
                r["kind"] = b._EMOTION_KIND[face["emotion"]]
        if mv is not None:
            r["motion"] = mv
            if mv >= 0.6 and r.get("kind") in ("audio", "loud"):
                r["kind"] = "action"
        ocr = float(r.get("ocr", 0) or 0)
        if rescue:
            big_face = fv is not None and fv >= 0.55
            if (big_face or (mv is not None and mv >= 0.65) or ocr >= 0.8) and self.lh.accept(m.peak):
                b.log.info("Live: taking a near-miss at %s after all - %s", b.hms(m.peak),
                           f"big reaction ({fv:.2f})" if big_face else
                           f"on screen: {', '.join(r.get('ocr_words', []))}" if ocr >= 0.8 else f"lots of action ({mv:.2f})")
                r["source"] = "look+" + str(r.get("source", ""))
                self.scheduler.submit_moment(m, "live", looked=True)
            return
        if self.faces:
            nobody_reacts = fv is not None and fv < 0.15
        else:
            nobody_reacts = True
        calm = mv is not None and mv < 0.2
        if (r.get("quality") != "strong" and r.get("kind") in ("audio", "loud")
                and float(r.get("chat_z", 0) or 0) <= 1 and nobody_reacts and calm and not ocr):
            b.log.info("Live: skipping the moment at %s - the picture is calm and nobody reacts", b.hms(m.peak))
            return
        self.scheduler.submit_moment(m, "live", looked=True)


class ClipNowWatcher(threading.Thread):
    """'Clip that!' while a stream is live: the app drops a request file (<state>/<video_id>.clipnow.<id>.json with
    {"seconds", "at"}) and this turns it into a clip of the last `seconds`, ending when the button was pressed."""

    MAX_AGE = 600              # older requests (job was down, etc.) are dropped

    def __init__(self, stream: Stream, scheduler: ClipScheduler, state: State, stop: threading.Event, edge_fn,
                 first_fn=None):
        super().__init__(name="clipnow", daemon=True)
        self.stream, self.scheduler, self.state, self.stop_evt, self.edge_fn = stream, scheduler, state, stop, edge_fn
        self.first_fn = first_fn            # earliest stream second still available (live recording), or None
        self.handled = 0

    def requests(self) -> list[Path]:
        return sorted(self.state.path.parent.glob(f"{self.stream.video_id}.clipnow.*.json"))

    def run(self) -> None:
        b = _bot()
        while not self.stop_evt.is_set():
            for f in self.requests():
                try:
                    req = json.loads(f.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    req = None
                b.safe_unlink(f)
                if not req:
                    continue
                try:
                    if req.get("start") is not None and req.get("end") is not None:
                        self.handle_range(float(req["start"]), float(req["end"]))
                    else:
                        self.handle(float(req.get("seconds") or 60), float(req.get("at") or time.time()))
                except Exception as e:
                    b.log.warning("Clip-now request failed: %s", e)
            self.stop_evt.wait(2)

    def handle_range(self, start: float, end: float) -> None:
        """An exact stream range (Widen a clip): must still be inside the recording."""
        b = _bot()
        if not (math.isfinite(start) and math.isfinite(end)):
            b.log.warning("Ignoring non-finite clip range")
            return
        start, end = max(0.0, start), max(0.0, end)
        if end - start < 5 or end - start > 180:
            b.log.warning("Ignoring a clip range of %.0f s", end - start)
            return
        self._queue(start, end, "✂️ Widened clip: %s - %s" % (b.hms(start), b.hms(end)))

    def _queue(self, start: float, end: float, msg: str) -> None:
        b = _bot()
        first = self.first_fn() if self.first_fn else None
        if first is not None and start < first:
            if end - first < 5:
                b.log.warning("Clip request is older than the recording - nothing to clip yet")
                return
            msg += " (only %.0f s of it recorded)" % (end - first)
            start = first                   # can't clip what wasn't recorded: the card shows the real length
        seconds = end - start
        offset = round(start + 0.6 * seconds, 1)
        with self.scheduler.lock:
            self.scheduler.accepted.append(offset)
        ev = b.ClipEvent(offset=offset, seq=next(self.scheduler.counter), start=round(start, 2), end=round(end, 2),
                         source="manual", score=10.0, kind="manual")
        self.state.mark_clip(offset, status="queued", source="manual", score=10.0, kind="manual",
                             start=ev.start, end=ev.end)
        self.scheduler.q.put(ev)
        self.handled += 1
        b.log.info(msg)

    def handle(self, seconds: float, at: float) -> None:
        b = _bot()
        lag = time.time() - at
        if lag > self.MAX_AGE:
            b.log.info("Ignoring an old clip request (%.0f min ago)", lag / 60)
            return
        seconds = max(10.0, min(120.0, seconds))
        edge = float(self.edge_fn())
        if edge <= 0:
            b.log.warning("Clip now: the recording has only just started - try again in a few seconds")
            return
        end = edge - max(0.0, lag)                                    # the stream second when the button was pressed
        start = max(0.0, end - seconds)
        if end - start < 5:
            b.log.warning("Clip now: only %.0f s recorded so far - try again in a few seconds", max(0.0, end - start))
            return
        # the detector won't clip this moment again (offset goes into scheduler.accepted)
        self._queue(start, end, "✂️ Clip now: the last %.0f s (%s - %s)" % (end - start, b.hms(start), b.hms(end)))
