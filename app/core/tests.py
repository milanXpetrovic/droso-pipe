from django.test import TestCase

from .formats import CROP_VIDEO, RAW_VIDEO, asset_type, validate_raw_video


class FormatTests(TestCase):
    def test_asset_type_created_once(self):
        self.assertEqual(asset_type(RAW_VIDEO).pk, asset_type(RAW_VIDEO).pk)
        self.assertEqual(str(asset_type(RAW_VIDEO)), "raw_video/1")

    def meta(self, **kw):
        m = {"duration_s": 1800.0, "fps": 24.0, "n_frames": 43200, "width": 4024, "height": 3036}
        m.update(kw)
        m["measured_fps"] = m["n_frames"] / m["duration_s"]
        return m

    def test_consistent_video(self):
        self.assertEqual(validate_raw_video(self.meta()), ([], []))

    def test_dropped_frames_warn(self):
        errors, warnings = validate_raw_video(self.meta(n_frames=42000))
        self.assertEqual(errors, [])
        self.assertIn("dropped", warnings[0])

    def test_missing_fps_is_an_error(self):
        errors, _ = validate_raw_video(self.meta(fps=None))
        self.assertTrue(errors)

    def test_check_fps(self):
        from .formats import check_fps, video_fps
        # the real case: 60 min recorded, 106071 frames, file says 24 fps
        fps, warning = check_fps(106071, 24.0, 3601.9)
        self.assertAlmostEqual(fps, 29.449, places=2)
        self.assertIn("29.45 fps", warning)
        self.assertIn("60.0 min", warning)
        self.assertEqual(check_fps(86400, 24.0, 3601.0), (24.0, None))          # 1 s to write the file: fine
        self.assertEqual(check_fps(86400, 24.0, None), (24.0, None))            # no start in the name
        fps, warning = check_fps(86400, 24.0, 90 * 24 * 3600)                    # file time lost in a copy
        self.assertEqual(fps, 24.0)
        self.assertIn("Could not check", warning)
        self.assertEqual(video_fps({"fps": 24.0, "fps_used": 29.449}), 29.449)
        self.assertEqual(video_fps({"fps": 24.0}), 24.0)                         # assets from before the check

    def test_crop_relabels_frames_at_the_real_rate(self):
        """A file that says 10 fps but was recorded at 12.5: every frame kept, written as 12.5 fps."""
        import importlib.util
        spec = importlib.util.spec_from_file_location("crop_tool", REPO / "tools" / "crop" / "crop.py")
        crop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(crop)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "raw.mp4"
            subprocess.run([FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=6:size=320x240:rate=10",
                            "-pix_fmt", "yuv420p", "-y", str(src)], check=True)
            arenas = [{"index": 1, "crop_px": [0, 0, 160, 120], "window_s": [None, None]},
                      {"index": 2, "crop_px": [160, 0, 160, 120], "window_s": [0.8, 4.0]}]   # real seconds
            enc = {"codec": "libx264", "crf": 18, "preset": "ultrafast", "pix_fmt": "yuv420p"}
            subprocess.run(crop.build_command(str(src), arenas, Path(tmp), 12.5, enc), check=True)
            a1, a2 = Path(tmp) / "A01.mp4", Path(tmp) / "A02.mp4"
            self.assertEqual((count_frames(a1), probe(a1)["fps"]), (60, 12.5))      # no duplicated frames
            self.assertEqual(count_frames(a2), 40)                                  # frames 10..49

    def test_crop_finds_the_arena_in_its_cell(self):
        """Off-centre arena, reaching past its cell; a dark divider wall across it; an empty cell."""
        import importlib.util
        import numpy as np
        spec = importlib.util.spec_from_file_location("crop_tool", REPO / "tools" / "crop" / "crop.py")
        crop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(crop)
        yy, xx = np.mgrid[0:300, 0:400]
        bg = np.where(np.hypot(xx - 150, yy - 70) < 60, 220.0, 15.0)          # cell (0, 0, 200, 150)
        bg[:, 148:152] = 15.0                                                    # divider wall
        bg[300 - 20:, 400 - 20:] = 220.0                                         # a reflection in another cell
        self.assertEqual(crop.find_arena(bg, (0, 0, 200, 150)), (91, 11, 119, 119))
        self.assertIsNone(crop.find_arena(np.full((300, 400), 15.0), (0, 0, 200, 150)))

    def test_thin_bright_line_at_the_cell_edge_does_not_hide_the_arena(self):
        """crop 1.1.0 cut the whole cell here: the line, the full cell height, outweighed the arena."""
        import importlib.util
        import numpy as np
        spec = importlib.util.spec_from_file_location("crop_tool", REPO / "tools" / "crop" / "crop.py")
        crop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(crop)
        yy, xx = np.mgrid[0:300, 0:400]
        bg = np.where(np.hypot(xx - 70, yy - 70) < 50, 220.0, 15.0)            # arena in cell (0, 0, 200, 150)
        bg[:, 192:194] = 240.0                                                   # plate edge, top to bottom
        bg[2:4, :] = 240.0                                                       # and one along the top
        self.assertEqual(crop.find_arena(bg, (0, 0, 200, 150)), (21, 21, 99, 99))


class AssetImmutabilityTests(TestCase):
    fixtures = ["catalogs", "lab"]

    def test_path_cannot_change(self):
        from .models import Asset, Run, Tool
        run = Run.objects.create(tool=Tool.objects.create(code="t", version="1"))
        a = Asset.objects.create(type=asset_type(RAW_VIDEO), rel_path="raw/x.mp4", sha256="0" * 64, size_bytes=1,
                                 produced_by=run)
        a.warnings = ["note"]                       # mutable fields may change
        a.save()
        a.rel_path = "raw/y.mp4"
        with self.assertRaises(ValueError):
            a.save()


# --- v0.8: API, worker, crop, commit ------------------------------------------------------------

import datetime as dt
import importlib.util
import json
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import LiveServerTestCase, SimpleTestCase, override_settings
from django.utils import timezone

from domain.models import ArenaLayout, Camera, Condition, Experiment, Recording, Rig

from .commit import commit_pending, requeue_stale
from .models import Asset, Run, Tool, Worker
from .rules import plan_runs
from .storage import sha256_of
from .video import FFMPEG, count_frames, probe

REPO = Path(settings.BASE_DIR).parent
T0 = dt.datetime(2026, 2, 3, 10, 15, 7, tzinfo=dt.timezone.utc)


class Store:
    """A recording with a real 640x480, 10 fps, 6 s raw video already ingested: four white arenas
    (radius 90 px, centred in the 2x2 grid cells) on black."""

    fixtures = ["catalogs", "lab"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for d in ("raw", "derived", "staging"):
            (self.root / d).mkdir()
        self.override = override_settings(VIDEOS_ROOT=self.root)
        self.override.enable()
        layout = ArenaLayout.objects.get(code="2x2")
        self.rec = Recording.objects.create(
            experiment=Experiment.objects.create(code="E", name="E"), rig=Rig.objects.get(code="R1"),
            camera=Camera.objects.get(code="1"), layout=layout, condition=Condition.objects.get(code="Control"),
            started_at=T0, n_flies=12)
        self.rec.populate_arenas()
        rel = f"raw/2026/02/{self.rec.code}/video.mp4"
        path = self.root / rel
        path.parent.mkdir(parents=True)
        subprocess.run([FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:size=640x480:rate=10:duration=6",
                        "-vf", "geq=lum='if(lt(hypot(mod(X,320)-160,mod(Y,240)-120),90),230,16)':cb=128:cr=128",
                        "-pix_fmt", "yuv420p", "-y", str(path)], check=True)
        ingest_run = Run.objects.create(tool=Tool.objects.create(code="ingest", version="1.0.0"),
                                        status=Run.Status.DONE, recording=self.rec)
        meta = {**probe(path), "n_frames": count_frames(path)}
        self.raw = Asset.objects.create(type=asset_type(RAW_VIDEO), rel_path=rel, sha256=sha256_of(path),
                                        size_bytes=path.stat().st_size, meta=meta, recording=self.rec,
                                        produced_by=ingest_run)
        self.worker = Worker(name="rig1-win", tools=["crop@1.1.1"])
        self.token = self.worker.new_token()
        self.worker.save()

    def tearDown(self):
        self.override.disable()
        self.tmp.cleanup()

    def api(self, path, body=None, token=None):
        return self.client.post(f"/api/{path}", json.dumps(body or {}), content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {token or self.token}")


class ApiTests(Store, TestCase):
    def test_token_required(self):
        self.assertEqual(self.client.post("/api/runs/claim", "{}", content_type="application/json").status_code, 401)
        self.assertEqual(self.api("runs/claim", {"tools": ["crop@1.1.1"]}, token="wrong").status_code, 401)

    def test_plan_and_claim_crop(self):
        self.assertEqual((plan_runs(), plan_runs()), (1, 0))                  # idempotent
        arena = self.rec.arenas.get(index=3)
        arena.status, arena.window_start_s, arena.window_end_s = "excluded", None, None
        arena.save()
        a2 = self.rec.arenas.get(index=2)
        a2.window_start_s, a2.window_end_s = 1.0, 4.0
        a2.save()
        spec = self.api("runs/claim", {"tools": ["crop@1.1.1"]}).json()
        self.assertEqual((spec["tool"], spec["recording"], spec["inputs"][0]["rel_path"]),
                         ("crop", self.rec.code, self.raw.rel_path))
        arenas = {a["index"]: a for a in spec["params"]["arenas"]}
        self.assertEqual(sorted(arenas), [1, 2, 4])                          # excluded arena 3 is not cropped
        self.assertEqual(arenas[1]["cell_px"], [0, 0, 320, 240])
        self.assertEqual(arenas[4]["cell_px"], [320, 240, 320, 240])
        self.assertEqual((spec["params"]["margin"], spec["params"]["duration_s"]), (0.05, 6.0))
        self.assertEqual(arenas[2]["window_s"], [1.0, 4.0])
        self.assertEqual(self.api("runs/claim", {"tools": ["crop@1.1.1"]}).status_code, 204)   # nothing left

    def test_worker_only_gets_tools_it_is_allowed(self):
        plan_runs()
        self.worker.tools = []
        self.worker.save()
        self.assertEqual(self.api("runs/claim", {"tools": ["crop@1.1.1"]}).status_code, 204)

    def test_fail_retries_then_gives_up(self):
        plan_runs()
        for attempt in range(1, 4):
            spec = self.api("runs/claim", {"tools": ["crop@1.1.1"]}).json()
            status = self.api(f"runs/{spec['run']}/fail", {"error": "boom"}).json()["status"]
        self.assertEqual(status, "failed")
        self.assertEqual(Run.objects.get(tool__code="crop").attempts, 3)

    def test_silent_worker_is_requeued(self):
        plan_runs()
        spec = self.api("runs/claim", {"tools": ["crop@1.1.1"]}).json()
        Run.objects.filter(pk=spec["run"]).update(heartbeat_at=timezone.now() - dt.timedelta(minutes=30))
        self.assertEqual(requeue_stale(), 1)
        self.assertEqual(Run.objects.get(pk=spec["run"]).status, Run.Status.PENDING)

    def test_commit_rejects_tampered_files(self):
        plan_runs()
        spec = self.api("runs/claim", {"tools": ["crop@1.1.1"]}).json()
        staging = self.root / spec["staging"]
        staging.mkdir()
        (staging / "A01.mp4").write_bytes(b"not what was reported")
        self.api(f"runs/{spec['run']}/complete", {
            "files": [{"path": "A01.mp4", "sha256": "0" * 64, "size_bytes": 21}],
            "outputs": [{"type": "crop_video/1", "file": "A01.mp4", "arena": 1, "meta": {}}]})
        commit_pending()
        run = Run.objects.get(pk=spec["run"])
        self.assertEqual(run.status, Run.Status.FAILED)
        self.assertIn("checksum", run.error)
        self.assertFalse(Asset.objects.filter(type__code="crop_video").exists())
        self.assertFalse((self.root / "derived" / self.rec.code).exists() and
                         any((self.root / "derived" / self.rec.code).rglob("*.mp4")))


def load_worker():
    spec = importlib.util.spec_from_file_location("droso_worker", REPO / "worker" / "droso_worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WorkerCancelTests(SimpleTestCase):
    def test_cancel_stops_what_the_tool_started(self):
        """Like FlyTracker: the tool starts MATLAB, which keeps the output pipe open. A cancel must stop both,
        or the worker waits (silent, offline) until MATLAB finishes on its own."""
        import threading
        import time
        w = load_worker()
        grandchild = "import time; time.sleep(120)"
        tool = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
                f"print('started', flush=True); time.sleep(120)")
        proc = w.start_tool([sys.executable, "-c", tool])
        cancelled, done = threading.Event(), threading.Event()
        threading.Thread(target=w.stop_when_cancelled, args=(proc, cancelled, done), daemon=True).start()
        t0 = time.monotonic()
        threading.Timer(1.0, cancelled.set).start()
        lines = list(proc.stdout)                       # ends only when every holder of the pipe is gone
        done.set()
        proc.wait()
        self.assertEqual(lines, ["started\n"])
        self.assertLess(time.monotonic() - t0, 30)


class FlyTrackerCoresTests(SimpleTestCase):
    def test_cores_fit_the_free_memory(self):
        spec = importlib.util.spec_from_file_location("track", REPO / "tools" / "flytracker" / "track.py")
        track = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(track)
        f = track.cores_to_use
        self.assertEqual(f(14, 2.5, 12, 200.0), 14)          # a big server: the core limit
        self.assertEqual(f(14, 2.5, 12, 28.0), 10)           # Rig 1 with 28 GB free: (28 - 3) / 2.5
        self.assertEqual(f(14, 2.5, 24, 28.0), 5)            # twice the flies, twice the memory per core
        self.assertEqual(f(14, 2.5, None, 28.0), 10)         # unknown fly count: the 12-fly figure
        self.assertEqual(f(14, 2.5, 12, 4.0), 1)             # never less than one
        self.assertEqual((f(3, 0, 12, 4.0), f(3, 2.5, 12, None)), (3, 3))   # check off / psutil missing

    def test_out_of_memory_is_recognised(self):
        spec = importlib.util.spec_from_file_location("track", REPO / "tools" / "flytracker" / "track.py")
        track = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(track)
        oom = "print('Error using track_segment'); print('Out of memory.'); raise SystemExit(1)"
        self.assertEqual(track.run_matlab([sys.executable, "-c", oom], None), (1, True))
        self.assertEqual(track.run_matlab([sys.executable, "-c", "raise SystemExit(2)"], None), (2, False))
        self.assertEqual(track.run_matlab([sys.executable, "-c", "print('FlyTracker finished')"], None), (0, False))


class WorkerEndToEnd(Store, LiveServerTestCase):
    """The real worker program, talking HTTP to a live server, running the real crop tool."""

    def test_crop_through_worker_and_commit(self):
        a2 = self.rec.arenas.get(index=2)
        a2.window_start_s, a2.window_end_s = 1.0, 4.0
        a2.save()
        a3 = self.rec.arenas.get(index=3)
        a3.status = "excluded"
        a3.save()
        plan_runs()

        w = load_worker()
        scratch = Path(self.tmp.name) / "scratch"
        cfg = {"name": "rig1-win", "server": self.live_server_url, "token": self.token, "scratch": str(scratch),
               "tools": {"crop@1.1.1": {"command": [sys.executable, str(REPO / "tools" / "crop" / "crop.py")]}},
               "storage": {"mode": "path", "root": str(self.root)}}
        self.assertTrue(w.work_once(cfg, w.Api(cfg["server"], cfg["token"]), w.Storage(cfg["storage"])))
        run = Run.objects.get(tool__code="crop")
        self.assertEqual(run.status, Run.Status.COMMITTING, run.error)

        self.assertEqual(commit_pending(), 1)
        run.refresh_from_db()
        self.assertEqual(run.status, Run.Status.DONE, run.error)
        crops = {a.arena.index: a for a in Asset.objects.filter(type__code="crop_video").select_related("arena")}
        self.assertEqual(sorted(crops), [1, 2, 4])
        self.assertEqual([crops[i].meta["n_frames"] for i in (1, 2, 4)], [60, 30, 60])   # window 1-4 s = 30 frames
        self.assertEqual((crops[2].meta["t_offset_s"], crops[2].meta["start_frame"]), (1.0, 10))
        # the arena (diameter ~180 px) plus 5 % on every side, not the whole 320x240 cell
        x, y, w, h = crops[4].meta["crop_px"]
        self.assertTrue(190 <= w <= 200 and 190 <= h <= 200, crops[4].meta["crop_px"])
        self.assertTrue(abs(x + w / 2 - 480) <= 4 and abs(y + h / 2 - 360) <= 4, crops[4].meta["crop_px"])
        self.assertEqual((crops[1].meta["width"], crops[1].meta["height"]), tuple(crops[1].meta["crop_px"][2:]))
        self.assertTrue(all(not c.warnings for c in crops.values()), [c.warnings for c in crops.values()])
        f = self.root / crops[1].rel_path
        self.assertEqual(sha256_of(f), crops[1].sha256)
        self.assertFalse(f.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        self.assertTrue((f.parent / "manifest.json").exists())
        self.assertEqual(list(run.inputs.all()), [self.raw])                  # lineage: crop <- raw
        self.assertFalse((self.root / run.staging_rel).exists())              # staging cleaned
        self.assertFalse(scratch.joinpath(f"run-{run.pk}").exists())          # worker cleaned up


# --- v0.9: tracker templates, FlyTracker wrapper, trajectories ------------------------------------

import numpy as np
import scipy.io as sio
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile

from .models import TrackerTemplate
from .rules import plan_tracking

FAKE_MATLAB = """#!{python}
# Stands in for MATLAB + FlyTracker in tests: writes outputs shaped like FlyTracker's.
import json, re, sys
from pathlib import Path
import numpy as np, scipy.io as sio
job = json.loads(Path(re.search(r"run_tracker\\('(.+?)'\\)", sys.argv[2]).group(1)).read_text())
out = Path(job["out_dir"]); out.mkdir(parents=True, exist_ok=True)
name = Path(job["video"]).stem
opts = job["options"]
n, frames = int(opts.get("n_flies") or 3), 20
names = ["pos x", "pos y", "ori", "major axis len", "minor axis len", "body area", "fg area", "img contrast", "min fg dist"]
data = np.zeros((n, frames, len(names)))
data[:, :, 0] = 100 + np.arange(n)[:, None] * 10      # x px
data[:, :, 1] = 200.0                                  # y px
data[:, :, 3] = 30.0                                   # major axis px
flags = np.array([[1, 2, 5, 8, 0.5, 6], [2, 3, 10, 12, 1.2, 11]], dtype=float)
sio.savemat(out / f"{{name}}-track.mat", {{"trk": {{"data": data, "names": np.array(names, dtype=object), "flags": flags}}}})
feat = np.ones((n, frames, 2))
sio.savemat(out / f"{{name}}-feat.mat", {{"feat": {{"data": feat, "names": np.array(["vel", "dist_to_wall"], dtype=object),
                                                 "units": np.array(["mm/s", "mm"], dtype=object)}}}})
if opts.get("force_arena_calib"):
    r_px = 300.0
    ppm = r_px / float(opts["arena_r_mm"]) * float(opts.get("ppm_error", 1.0))
    sio.savemat(out / f"{{name}}-calibration.mat", {{"calib": {{"PPM": ppm, "r": r_px, "centroids": np.array([240, 320]),
        "mask": np.zeros((480, 640)), "FPS": 10.0, "n_flies": n, "auto_detect": 1}}}})
print("fake FlyTracker done")
"""


def calibration_file(ppm=10.0, r=300.0, centre_yx=(350, 350), size=(700, 700), circle=True, old=False) -> bytes:
    """circle=False: like a full-frame calibration, which has no centroids and no r at all.
    old=True: like FlyTracker 1.0.5, whose params lack the fields today's tracker needs."""
    path = Path(tempfile.mkdtemp()) / "calibration.mat"
    params = {"vel_thresh": 2.0}
    if not old:
        params.update({"vel_fil": np.array([0.5, 0, -0.5]), "quartile_area": np.array([40.0, 60.0]),
                       "quartile_major_axis": np.array([8.0, 11.0]), "quartile_minor_axis": np.array([3.0, 4.0]),
                       "choose_orientations_weight_theta": 0.3})
    calib = {"PPM": ppm, "mask": np.ones(size[::-1]), "FPS": 10.0, "n_flies": 12, "params": params,
             "auto_detect": 1 if circle else 0, "roi_type": 2 if circle else 1}
    if circle:
        calib.update({"r": r, "centroids": np.array(centre_yx)})
    sio.savemat(path, {"calib": calib}, long_field_names=True)      # MATLAB allows up to 63 characters
    return path.read_bytes()


class TemplateAdminTests(Store, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(User.objects.create_superuser("admin", "", "x"))

    def upload(self, name, content, mode="circle"):
        return self.client.post("/admin/core/trackertemplate/add/", {
            "name": name, "layout": self.rec.layout.pk, "mode": mode, "active": "on",
            "min_fractional_arena_size": 0.9, "max_fractional_arena_size": 1.1, "notes": "",
            "calibration_file": SimpleUploadedFile("calibration.mat", content)}, follow=True)

    def test_upload_stores_template_as_asset(self):
        layout = self.rec.layout
        layout.arena_diameter_mm = 60
        layout.save()
        self.upload("2x2-circle", calibration_file(ppm=10.0, r=300.0))          # 60 mm arena, inside the image
        t = TrackerTemplate.objects.get()
        self.assertEqual((t.asset.type.code, t.asset.meta["ppm"], t.warnings), ("flytracker_calibration", 10.0, []))
        f = self.root / t.asset.rel_path
        self.assertTrue(f.exists())
        self.assertEqual(sha256_of(f), t.asset.sha256)

    def test_circle_size_against_the_arena(self):
        from .flytracker import template_warnings
        rim = {"ppm": 14.14, "arena_r_px": 459.0, "arena_centre_px": [504.0, 504.0], "image_size_px": [1006, 1006]}
        self.assertEqual(template_warnings(rim, "circle", 60), [])                # 65 mm rim around a 60 mm floor
        small = {**rim, "ppm": 18.0}                                              # 51 mm: smaller than the floor
        self.assertTrue(any("51.0 mm across" in w for w in template_warnings(small, "circle", 60)))

    def test_outer_border_template_is_flagged(self):
        r = self.upload("border", calibration_file(ppm=12.82, r=798.0, centre_yx=(553, 833), size=(2012, 1518)))
        t = TrackerTemplate.objects.get()
        self.assertTrue(any("outer border" in w for w in t.warnings))
        self.assertContains(r, "outer border")

    def test_fullframe_template_has_no_circle(self):
        self.upload("old", calibration_file(ppm=12.98, size=(2012, 1518), circle=False), mode="fullframe")
        t = TrackerTemplate.objects.get()
        self.assertEqual((t.mode, t.asset.meta["arena_r_px"], t.asset.meta["ppm"], t.warnings),
                         ("fullframe", None, 12.98, []))

    def test_calibration_without_circle_refused_for_circle_mode(self):
        r = self.upload("wrong", calibration_file(circle=False), mode="circle")
        self.assertContains(r, "No circular arena was detected")
        self.assertFalse(TrackerTemplate.objects.exists())

    def test_old_flytracker_calibration_refused(self):
        """FlyTracker 1.0.5 calibrations make every tracking run fail ('Unrecognized field name vel_fil')."""
        r = self.upload("old", calibration_file(old=True))
        self.assertContains(r, "old FlyTracker")
        self.assertFalse(TrackerTemplate.objects.exists())

    def test_not_a_calibration_file(self):
        self.upload("bad", b"not a mat file")
        self.assertFalse(TrackerTemplate.objects.exists())


class TrackingEndToEnd(Store, LiveServerTestCase):
    """Crop assets -> planned tracking run -> real worker + real wrapper (fake MATLAB) -> commit -> trajectories."""

    def setUp(self):
        super().setUp()
        layout = self.rec.layout
        layout.arena_diameter_mm = 60
        layout.save()
        self.fake_matlab = Path(self.tmp.name) / "matlab"
        self.fake_matlab.write_text(FAKE_MATLAB.format(python=sys.executable))
        self.fake_matlab.chmod(0o755)
        tmpl_run = Run.objects.create(tool=Tool.objects.create(code="upload", version="1.0.0"), status=Run.Status.DONE)
        tmpl_rel = "support/flytracker/templates/t.mat"
        (self.root / tmpl_rel).parent.mkdir(parents=True)
        (self.root / tmpl_rel).write_bytes(calibration_file(ppm=10.0, r=300.0))
        old_rel = "support/flytracker/templates/old.mat"
        (self.root / old_rel).write_bytes(calibration_file(ppm=10.0, circle=False))      # like the real old-setup file
        self.old_template_asset = Asset.objects.create(
            type=asset_type(("flytracker_calibration", 1)), rel_path=old_rel, sha256="1" * 64,
            size_bytes=(self.root / old_rel).stat().st_size, meta={"ppm": 10.0, "arena_r_px": None},
            produced_by=tmpl_run)
        self.template_asset = Asset.objects.create(
            type=asset_type(("flytracker_calibration", 1)), rel_path=tmpl_rel, sha256="0" * 64,
            size_bytes=(self.root / tmpl_rel).stat().st_size, meta={"ppm": 10.0, "arena_r_px": 300.0},
            produced_by=tmpl_run)
        # one crop per arena, as the crop step would have made them
        crop_run = Run.objects.create(tool=Tool.objects.create(code="crop", version="1.1.0"), status=Run.Status.DONE,
                                      recording=self.rec)
        for a in self.rec.arenas.all():
            rel = f"derived/{self.rec.code}/crop/1.0.0-run{crop_run.pk}/A{a.index:02d}.mp4"
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            subprocess.run([FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=64x48:rate=10",
                            "-pix_fmt", "yuv420p", "-y", str(self.root / rel)], check=True)
            Asset.objects.create(type=asset_type(CROP_VIDEO), rel_path=rel, sha256="0" * 64, size_bytes=1,
                                 meta={"fps": 10.0, "start_frame": 100, "n_frames": 20}, recording=self.rec, arena=a,
                                 produced_by=crop_run)
        self.worker.tools = ["flytracker@1.0.0"]
        self.worker.save()

    def worker_cfg(self, **extra):
        cmd = [sys.executable, str(REPO / "tools" / "flytracker" / "track.py"), "--matlab", str(self.fake_matlab),
               "--flytracker", self.tmp.name, "--cores", "3", "--gb-per-core", "0"]
        return {"name": "rig1-win", "server": self.live_server_url, "token": self.token,
                "scratch": str(Path(self.tmp.name) / "scratch"), "tools": {"flytracker@1.0.0": {"command": cmd}},
                "storage": {"mode": "path", "root": str(self.root)}, **extra}

    def run_worker(self):
        w = load_worker()
        cfg = self.worker_cfg()
        return w.work_once(cfg, w.Api(cfg["server"], cfg["token"]), w.Storage(cfg["storage"]))

    def test_no_template_no_tracking(self):
        self.assertEqual(plan_tracking(), 0)

    def test_circle_mode_end_to_end(self):
        TrackerTemplate.objects.create(name="t", layout=self.rec.layout, mode="circle", asset=self.template_asset)
        excluded = self.rec.arenas.get(index=4)
        excluded.status = "excluded"
        excluded.save()
        g = self.rec.arenas.get(index=1).fly_groups.get()
        g.n_flies = 5
        g.save()
        self.assertEqual((plan_tracking(), plan_tracking()), (3, 0))             # arena 4 excluded; idempotent

        run = Run.objects.filter(tool__code="flytracker", arena__index=1).get()
        Run.objects.filter(tool__code="flytracker").exclude(pk=run.pk).update(status=Run.Status.CANCELLED)
        self.assertTrue(self.run_worker())
        run.refresh_from_db()
        self.assertEqual(run.status, Run.Status.COMMITTING, run.error)
        p = run.params
        self.assertEqual((p["mode"], p["n_flies"], p["options"]["arena_r_mm"], p["options"]["force_arena_calib"]),
                         ("circle", 5, 30.0, True))
        self.assertEqual((p["fps"], p["start_frame"], p["expected_ppm"]), (10.0, 100, 10.0))
        self.assertNotIn("num_cores", p["options"])                            # the worker decides
        self.assertNotIn("num_chunks", p["options"])                           # chunks follow video length only
        self.assertEqual(p["options"]["granularity"], 2000)

        commit_pending()
        run.refresh_from_db()
        self.assertEqual(run.status, Run.Status.DONE, run.error)
        traj = Asset.objects.get(type__code="trajectories")
        self.assertEqual((traj.arena.index, traj.meta["n_flies"], traj.meta["n_frames"], traj.meta["n_flags"]), (1, 5, 20, 2))
        self.assertEqual(traj.meta["flags"][0], {"flies": [1, 2], "frames": [104, 107], "ambiguity": 0.5})
        self.assertEqual(traj.meta["frame_range"], [100, 119])                   # raw-video frames
        self.assertEqual(traj.warnings, [])
        self.assertEqual(traj.meta["cores"], 3)                                 # recorded, from the worker
        self.assertEqual(traj.meta["quality"]["flies_found"], 5)                  # computed when stored, for review
        self.assertIn(traj.meta["quality"]["verdict"], ("good", "check", "bad"))
        import pandas as pd
        df = pd.read_parquet(self.root / traj.rel_path)
        self.assertAlmostEqual(float(df.loc[df.fly == 1, "x_mm"].iloc[0]), 10.0, places=4)   # 100 px / 10 px/mm
        self.assertAlmostEqual(float(df["t_s"].iloc[0]), 10.0)                   # frame 100 at 10 fps
        types = set(Asset.objects.filter(produced_by=run).values_list("type__code", flat=True))
        self.assertEqual(types, {"trajectories", "flytracker_track", "flytracker_feat", "flytracker_calibration"})
        self.assertEqual(set(run.inputs.values_list("type__code", flat=True)), {"crop_video", "flytracker_calibration"})

        self.client.force_login(User.objects.create_superuser("op", "", "x"))
        page = self.client.get("/inbox/tracking/").content.decode()
        self.assertIn("A01", page)
        self.assertIn("<b>2</b>", page)

    def test_circle_size_comes_from_the_template(self):
        """The circle found is the outer rim (here 64 mm across, around a 60 mm floor): its size and the scale come
        from the calibration, not from the layout's arena diameter."""
        self.template_asset.meta = {"ppm": 9.375, "arena_r_px": 300.0}           # 300 px / 9.375 px/mm = 32 mm
        self.template_asset.save()
        TrackerTemplate.objects.create(name="t", layout=self.rec.layout, mode="circle", asset=self.template_asset)
        plan_tracking()
        run = Run.objects.filter(tool__code="flytracker", arena__index=1).get()
        Run.objects.filter(tool__code="flytracker").exclude(pk=run.pk).update(status=Run.Status.CANCELLED)
        self.run_worker()
        run.refresh_from_db()
        self.assertEqual((run.params["options"]["arena_r_mm"], run.params["expected_ppm"]), (32.0, 9.375))
        commit_pending()
        traj = Asset.objects.get(type__code="trajectories")
        self.assertFalse(any("Scale" in w for w in traj.warnings), traj.warnings)

    def test_wrong_scale_and_fly_count_are_flagged(self):
        TrackerTemplate.objects.create(name="t", layout=self.rec.layout, mode="circle", asset=self.template_asset)
        plan_tracking()
        run = Run.objects.filter(tool__code="flytracker", arena__index=1).get()
        Run.objects.filter(tool__code="flytracker").exclude(pk=run.pk).update(status=Run.Status.CANCELLED)
        self.template_asset.meta = {"ppm": 5.0}                                 # template expected 5 px/mm
        self.template_asset.save()
        self.run_worker()
        commit_pending()
        traj = Asset.objects.get(type__code="trajectories")
        self.assertTrue(any("Scale" in w for w in traj.warnings), traj.warnings)

    def test_fullframe_mode_keeps_template_scale(self):
        TrackerTemplate.objects.create(name="old", layout=self.rec.layout, mode="fullframe",
                                       asset=self.old_template_asset)
        plan_tracking()
        run = Run.objects.filter(tool__code="flytracker", arena__index=2).get()
        Run.objects.filter(tool__code="flytracker").exclude(pk=run.pk).update(status=Run.Status.CANCELLED)
        self.run_worker()
        commit_pending()
        run.refresh_from_db()
        self.assertNotIn("force_arena_calib", run.params["options"])
        traj = Asset.objects.get(type__code="trajectories")
        self.assertEqual(traj.meta["calibration"]["ppm"], 10.0)
        self.assertFalse(Asset.objects.filter(type__code="flytracker_calibration", produced_by=run).exists())


# --- Archive: raw videos moved off the NAS once cropped ------------------------------------------

from .commit import remove_nas_copies
from .rules import plan_archive
from .tools import CROP, tool


class ArchiveTests(Store, TestCase):
    def setUp(self):
        super().setUp()
        crop = Run.objects.create(tool=tool(CROP), status=Run.Status.DONE, recording=self.rec)
        crop.inputs.add(self.raw)
        self.archive = self.root / "archive"            # stands in for infocov:/srv/milky/droso-archive

    def allow_archive(self):
        self.worker.tools = ["crop@1.1.1", "archive@1.0.0"]
        self.worker.save()

    def run_tool(self, spec) -> dict:
        work = self.root / "work"
        (work / "out").mkdir(parents=True, exist_ok=True)
        inputs = [{**i, "path": str(self.root / i["rel_path"])} for i in spec["inputs"]]
        (work / "inputs.json").write_text(json.dumps(inputs))
        (work / "params.json").write_text("{}")
        p = subprocess.run([sys.executable, str(REPO / "tools" / "archive" / "archive.py"),
                            "--inputs", str(work / "inputs.json"), "--params", str(work / "params.json"),
                            "--out", str(work / "out"), "--dest", str(self.archive), "--keep-free-gb", "0"],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads((work / "out" / "outputs.json").read_text())

    def test_nothing_planned_until_a_machine_may_archive(self):
        self.assertEqual(plan_archive(), 0)
        self.allow_archive()
        self.assertEqual((plan_archive(), plan_archive()), (1, 0))

    def test_not_planned_while_a_crop_waits(self):
        self.allow_archive()
        again = Run.objects.create(tool=tool(CROP), recording=self.rec)
        again.inputs.add(self.raw)
        self.assertEqual(plan_archive(), 0)

    def test_archive_then_crop_again_only_on_the_archive_machine(self):
        self.allow_archive()
        plan_runs()
        nas_copy = self.root / self.raw.rel_path
        spec = self.api("runs/claim", {"tools": ["archive@1.0.0"]}).json()
        result = self.run_tool(spec)
        self.assertEqual(sha256_of(self.archive / self.raw.rel_path), self.raw.sha256)
        self.api(f"runs/{spec['run']}/complete", {"files": [], **result})
        commit_pending()
        self.assertTrue(nas_copy.exists())                                  # removed only by the next step
        self.assertEqual(remove_nas_copies(), 1)
        self.assertFalse(nas_copy.exists())
        self.raw.refresh_from_db()
        self.assertIsNotNone(self.raw.archived_at)
        self.assertIn(str(self.archive), self.raw.archived_on)
        self.assertEqual(Run.objects.get(pk=spec["run"]).status, Run.Status.DONE)

        crop = Run.objects.create(tool=tool(CROP), recording=self.rec)      # e.g. arenas changed: cut again
        crop.inputs.add(self.raw)
        self.assertEqual(self.api("runs/claim", {"tools": ["crop@1.1.1"]}).status_code, 204)
        spec = self.api("runs/claim", {"tools": ["crop@1.1.1"], "archive": True}).json()
        self.assertTrue(spec["inputs"][0]["archived"])

    def test_wrong_checksum_keeps_the_nas_copy(self):
        self.allow_archive()
        plan_runs()
        spec = self.api("runs/claim", {"tools": ["archive@1.0.0"]}).json()
        bad = {"archived": self.raw.rel_path, "sha256": "0" * 64, "size_bytes": self.raw.size_bytes, "where": "x"}
        self.api(f"runs/{spec['run']}/complete", {"files": [], "outputs": [bad]})
        commit_pending()
        remove_nas_copies()
        self.raw.refresh_from_db()
        self.assertIsNone(self.raw.archived_at)
        self.assertTrue((self.root / self.raw.rel_path).exists())
        self.assertEqual(Run.objects.get(pk=spec["run"]).status, Run.Status.FAILED)

    def test_tool_never_overwrites_a_different_file(self):
        self.allow_archive()
        plan_runs()
        spec = self.api("runs/claim", {"tools": ["archive@1.0.0"]}).json()
        other = self.archive / self.raw.rel_path
        other.parent.mkdir(parents=True)
        other.write_bytes(b"something else")
        work = self.root / "work"
        (work / "out").mkdir(parents=True)
        (work / "inputs.json").write_text(json.dumps([{**spec["inputs"][0], "path": str(self.root / self.raw.rel_path)}]))
        p = subprocess.run([sys.executable, str(REPO / "tools" / "archive" / "archive.py"), "--inputs",
                            str(work / "inputs.json"), "--params", "x", "--out", str(work / "out"),
                            "--dest", str(self.archive)], capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(other.read_bytes(), b"something else")

    def test_worker_reads_archived_input_from_its_archive(self):
        w = load_worker()
        self.archive.mkdir()
        (self.archive / "a.mp4").write_bytes(b"x")
        s = w.Storage({"mode": "rclone", "remote": "nas:videos", "archive": str(self.archive)})
        self.assertEqual(s.input_path("a.mp4", self.root, archived=True), self.archive / "a.mp4")
        with self.assertRaises(RuntimeError):
            w.Storage({"mode": "rclone", "remote": "nas:videos"}).input_path("a.mp4", self.root, archived=True)


class WorkerShareCheckTests(SimpleTestCase):
    def test_unreachable_share_pauses_instead_of_failing_runs(self):
        w = load_worker()
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(w.Storage({"mode": "path", "root": d}).problem(), "")
            self.assertIn("cannot open", w.Storage({"mode": "path", "root": str(Path(d) / "gone")}).problem())
        self.assertEqual(w.Storage({"mode": "rclone", "remote": "nas:videos"}).problem(), "")


# --- A new crop version: only recordings the old one cut badly are cropped again -----------------

from .commit import supersede_crops
from .rules import latest_crop_runs
from .formats import TRAJECTORIES


class RecropTests(Store, TestCase):
    def crop_run(self, version, warnings=(), status=Run.Status.DONE):
        run = Run.objects.create(tool=Tool.objects.get_or_create(code="crop", version=version)[0], status=status,
                                 recording=self.rec)
        run.inputs.add(self.raw)
        Asset.objects.create(type=asset_type(CROP_VIDEO), rel_path=f"derived/x/run{run.pk}/A01.mp4", sha256="0" * 64,
                             size_bytes=1, recording=self.rec, arena=self.rec.arenas.get(index=1), produced_by=run,
                             warnings=list(warnings))
        return run

    def test_good_old_crop_is_kept(self):
        self.crop_run("1.1.0")
        self.assertEqual(plan_runs(), 0)

    def test_crop_with_a_cut_out_cell_is_made_again(self):
        self.crop_run("1.1.0", ["Arena not found in its grid cell: the whole cell was cut."])
        plan_runs()
        self.assertTrue(Run.objects.filter(tool__version="1.1.1", status=Run.Status.PENDING).exists())

    def test_new_crop_makes_old_results_stale(self):
        old = self.crop_run("1.1.0", ["Arena not found in its grid cell: the whole cell was cut."])
        old_crop = old.outputs.get()
        track = Run.objects.create(tool=Tool.objects.get_or_create(code="flytracker", version="1.0.0")[0],
                                   status=Run.Status.DONE, recording=self.rec)
        track.inputs.add(old_crop)
        traj = Asset.objects.create(type=asset_type(TRAJECTORIES), rel_path="derived/x/A01.parquet", sha256="0" * 64,
                                    size_bytes=1, recording=self.rec, produced_by=track)
        waiting = Run.objects.create(tool=track.tool, recording=self.rec)
        waiting.inputs.add(old_crop)
        new = self.crop_run("1.1.1")
        self.assertEqual(latest_crop_runs(), [new.pk])
        self.assertEqual(supersede_crops(new), 2)
        self.assertEqual({a.status for a in Asset.objects.filter(pk__in=[old_crop.pk, traj.pk])}, {"stale"})
        self.assertEqual(new.outputs.get().status, "ok")
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, Run.Status.CANCELLED)
