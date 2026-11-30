"""flytracker@1.0.0 - track one arena video with FlyTracker and convert the result.

    python track.py --matlab PATH_TO_matlab --flytracker PATH_TO_FlyTracker \
                    --inputs inputs.json --params params.json --out OUT_DIR

Inputs: one crop_video/1 and one flytracker_calibration/1 (the template).
Params (filled in by the server): mode, n_flies, arena_r_mm, options, fps, start_frame, expected_ppm.
Writes A01-track.mat, A01-feat.mat, A01-calibration.mat (if the arena was re-detected),
A01-trajectories.parquet and outputs.json.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from convert import calibration_info, to_table, write_parquet  # noqa: E402

PPM_TOLERANCE = 0.05
# Each parallel MATLAB worker holds one chunk (options.granularity frames, set by the server) in memory.
# Measured on Rig 1: 2000-frame chunks of a 12-fly arena peak at 2.2 GB per worker in the first round, but when a
# worker moves on to its next chunk it needs more: 16 workers on 45 GB ran Windows out of memory at the start of the
# second round (2026-11-30). More flies, more memory.
GB_PER_CORE = 4
GB_PER_CORE_FLIES = 12
RESERVE_GB = 3          # MATLAB's own process and whatever else the machine runs
OUT_OF_MEMORY = ("out of memory", "lost connection to worker", "parallel pool that parfor was using has shut down")


def physical_cores() -> int:
    """MATLAB's local pool allows as many workers as PHYSICAL cores; os.cpu_count() counts logical ones."""
    try:
        import psutil
        n = psutil.cpu_count(logical=False)
        if n:
            return n
    except ImportError:
        pass
    return max(1, (os.cpu_count() or 2) // 2)


def available_gb():
    """Memory new processes can still get. On Windows that is the commit headroom (RAM + page file not yet promised
    to programs): running out of it is MATLAB's "Out of memory", while idle memory of browsers and editors is simply
    paged out. Elsewhere: free RAM plus free swap."""
    if sys.platform == "win32":
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + \
                       [(n, ctypes.c_ulonglong) for n in ("total_phys", "avail_phys", "total_commit", "avail_commit",
                                                          "total_virtual", "avail_virtual", "avail_ext_virtual")]
        st = MemoryStatus()
        st.dwLength = ctypes.sizeof(MemoryStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return st.avail_commit / 1e9
        return None
    try:
        import psutil
        return (psutil.virtual_memory().available + psutil.swap_memory().free) / 1e9
    except ImportError:
        return None


def cores_to_use(max_cores: int, gb_per_core: float, n_flies, free_gb) -> int:
    """As many parallel workers as fit in the memory free right now, at most max_cores, at least 1."""
    if not gb_per_core or free_gb is None:
        return max_cores
    need = gb_per_core * max(1.0, (n_flies or 0) / GB_PER_CORE_FLIES)
    return max(1, min(max_cores, int((free_gb - RESERVE_GB) // need)))


def run_matlab(cmd, env) -> tuple[int, bool]:
    """Run MATLAB, passing its output on; returns its exit code and whether it ran out of memory."""
    out_of_memory = False
    with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          errors="replace") as proc:
        for line in proc.stdout:
            print(line, end="", flush=True)
            out_of_memory = out_of_memory or any(m in line.lower() for m in OUT_OF_MEMORY)
    return proc.returncode, out_of_memory


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--matlab", default="matlab")
    ap.add_argument("--flytracker", required=True, help="folder with FlyTracker's modpath.m")
    ap.add_argument("--cores", type=int, default=physical_cores(),
                    help="at most this many CPU cores (default: all physical cores, like FlyTracker's own window); "
                         "fewer if the memory is not enough")
    ap.add_argument("--gb-per-core", type=float, default=GB_PER_CORE,
                    help=f"memory one FlyTracker worker needs for {GB_PER_CORE_FLIES} flies (0: do not check memory)")
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--params", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    inputs = json.loads(Path(args.inputs).read_text())
    params = json.loads(Path(args.params).read_text())
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    video = next(i for i in inputs if i["type"] == "crop_video/1")
    template = next(i for i in inputs if i["type"] == "flytracker_calibration/1")
    name = Path(video["rel_path"]).stem                       # A01
    # Work next to --out, in the worker's own run folder: FlyTracker's intermediate files (~20 GB for a 60 min
    # arena) then never pile up in the system temp folder, even when MATLAB is killed (the worker deletes it).
    work = Path(tempfile.mkdtemp(prefix="flytracker-", dir=out.parent))
    try:
        # FlyTracker names its outputs after the video file, so give it a local copy named A01.<ext>
        local_video = work / f"{name}{Path(video['path']).suffix}"
        shutil.copyfile(video["path"], local_video)
        local_calib = work / "template-calibration.mat"
        shutil.copyfile(template["path"], local_calib)
        tmp = work / "tmp"                                    # anything MATLAB puts in its tempdir
        tmp.mkdir()
        env = {**os.environ, "TMP": str(tmp), "TEMP": str(tmp), "TMPDIR": str(tmp)}
        here = str(Path(__file__).parent).replace("'", "''")
        job_file = work / "job.json"
        free = available_gb()
        cores = cores_to_use(args.cores, args.gb_per_core, params.get("n_flies"), free)
        print(f"using {cores} of at most {args.cores} cores"
              + (f" ({free:.1f} GB memory available)" if free is not None else ""), flush=True)
        while True:
            # Intermediates next to the result (in work), not in MATLAB's tempdir, and kept when MATLAB fails:
            # FlyTracker skips chunks whose file exists, so a second try with fewer cores goes on where it stopped.
            # Chunks are cut by frame count (granularity), never by cores, so they match between tries.
            options = {**params["options"], "num_cores": cores, "do_use_scratch_folder_for_intermediates": False,
                       "do_delete_intermediate_results": False}
            job_file.write_text(json.dumps({"flytracker_dir": args.flytracker, "video": str(local_video),
                                            "calibration": str(local_calib), "out_dir": str(work / "result"),
                                            "options": options}, indent=2))
            cmd = [args.matlab, "-batch", f"addpath('{here}'); run_tracker('{job_file.as_posix()}')"]
            print("running:", " ".join(cmd), flush=True)
            code, out_of_memory = run_matlab(cmd, env)
            if code == 0:
                break
            if not out_of_memory or cores == 1:
                sys.exit(f"MATLAB exited with {code}")
            cores = max(1, cores // 2)
            print(f"MATLAB ran out of memory: trying again with {cores} cores, keeping the chunks already tracked",
                  flush=True)

        result = work / "result"
        track, feat = result / f"{name}-track.mat", result / f"{name}-feat.mat"
        if not track.exists():
            sys.exit(f"FlyTracker produced no {track.name}")
        out_calib = result / f"{name}-calibration.mat"
        calib = calibration_info(out_calib if out_calib.exists() else local_calib)

        warnings = []
        expected = params.get("expected_ppm")
        if expected and abs(calib["ppm"] - expected) / expected > PPM_TOLERANCE:
            warnings.append(f"Scale {calib['ppm']:.2f} px/mm differs from the expected {expected:.2f} by more than "
                            f"{PPM_TOLERANCE:.0%}: the arena may have been detected wrongly.")
        df, summary = to_table(track, feat, ppm=calib["ppm"], fps=params["fps"], start_frame=params["start_frame"])
        if params.get("n_flies") and summary["n_flies"] != params["n_flies"]:
            warnings.append(f"Tracked {summary['n_flies']} flies, expected {params['n_flies']}.")
        write_parquet(df, out / f"{name}-trajectories.parquet")
        for f in (track, feat, out_calib):
            if f.exists():
                shutil.copyfile(f, out / f.name)

        arena = params["arena"]
        meta = {**summary, "calibration": calib, "mode": params["mode"], "cores": cores,
                "tool_warnings": warnings}
        outputs = [{"name": f"{name}-trajectories", "type": "trajectories/1", "file": f"{name}-trajectories.parquet",
                    "arena": arena, "meta": meta},
                   {"name": f"{name}-track", "type": "flytracker_track/1", "file": track.name, "arena": arena,
                    "meta": {"n_flags": summary["n_flags"]}}]
        if feat.exists():
            outputs.append({"name": f"{name}-feat", "type": "flytracker_feat/1", "file": feat.name, "arena": arena,
                            "meta": {}})
        if out_calib.exists():
            outputs.append({"name": f"{name}-calibration", "type": "flytracker_calibration/1", "file": out_calib.name,
                            "arena": arena, "meta": calib})
        (out / "outputs.json").write_text(json.dumps({"outputs": outputs}, indent=2))
        print(f"tracked {summary['n_flies']} flies, {summary['n_frames']} frames, {summary['n_flags']} flags", flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
