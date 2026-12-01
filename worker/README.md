# Worker

A worker asks the NAS for work, runs the tool locally and hands the results back to `staging/`.
The NAS checks them and stores them as assets. Recording always has priority: the worker waits while
recording software runs and, optionally, outside its active hours.

## Rig 1 PC (Windows)

1. **Register the worker.** Admin → Workers → Add: name `rig1-win`, tools `["crop@1.1.0"]`, Save.
   The token is shown once in a yellow message; copy it.

2. **Code and Python.** Put the repository at `C:\droso-pipe` (git clone, or copy `worker\` and `tools\`).
   Python 3.11 or newer, then:

        py -m pip install imageio-ffmpeg psutil numpy scipy h5py pandas pyarrow

   For tracking, also FlyTracker (MATLAB with the Image Processing Toolbox must already be installed):

        git clone https://github.com/kristinbranson/FlyTracker.git C:\FlyTracker

   In the admin, add `flytracker@1.0.0` to the worker's tools.

3. **Access as `worker`.** Z: is connected as `lab`, which may not write to `staging\`. Windows allows only
   one user per server *name*, so connect the second user through another name for the same NAS. Store the
   password in Windows (Credential Manager), so the connection comes back by itself after every restart; a plain
   `net use` is lost on restart and the worker then waits ("cannot open \\TRUENAS\videos" on Machines):

        cmdkey /add:TRUENAS /user:worker /pass
        dir \\TRUENAS\videos\staging

   (`/pass` without a value asks for the password. Run both in a normal, not elevated, window as the user the
   worker task runs as. If Z: uses `\\TRUENAS`, use `10.11.48.18` here instead; the two names must differ.)

4. **Config.** Copy `worker.example.toml` to `worker.toml` (never into git), set `token`,
   `root = '\\TRUENAS\videos'`, and the tool command with the full path to python if `python` is not on PATH.

5. **Test once,** with `active_hours` commented out:

        py C:\droso-pipe\worker\droso_worker.py --config C:\droso-pipe\worker\worker.toml --once

6. **Start automatically.** In a normal PowerShell window (not "Run as administrator", or the worker
   will not see the `worker` connection to the NAS):

        powershell -ExecutionPolicy Bypass -File C:\droso-pipe\worker\install-task.ps1

   This creates the task `droso-worker`: starts at log on without a window (`run-worker.ps1`), restarts the
   worker a minute after it stops, logs to `C:\w\worker.log`. Run it again after changing `worker.toml`. The Machines page shows what it does. Remove with
   `Unregister-ScheduledTask -TaskName droso-worker -Confirm:$false`.
   Antivirus: exclude `C:\w\` (temporary files).

## milky (Linux, no root)

Use `mode = "rclone"` with an rclone remote that logs in as `worker`, and `uv` for Python.
Same program, same config otherwise.

### Raw-video archive on infocov

The NAS is small, so raw videos move to `/srv/milky/droso-archive` on infocov once their arenas are cut out
(same relative path as in `raw/`). The copy is checked against the sha256 recorded at ingest, while copying and
once more read back from disk; only then does the NAS remove its own copy. Setup, once:

1. `mkdir -p /srv/milky/droso-archive` and `git pull` in `~/droso-pipe`.
2. In `worker.toml`: under `[storage]` add `archive = "/srv/milky/droso-archive"`, and add
   ```toml
   [tools."archive@1.0.0"]
   command = ["/home/milky/droso-venv/bin/python", "/home/milky/droso-pipe/tools/archive/archive.py",
              "--dest", "/srv/milky/droso-archive"]
   ```
   then restart the worker (`pkill -f droso_worker.py`; the loop starts it again).
3. Django admin -> Workers -> infocov: add `archive@1.0.0` to its tools. Archiving starts with the next keeper
   cycle; nothing is archived while no machine may do it.

Crops of an archived video made later (a new crop version, changed arenas) are only given to a machine with
`archive` set, which reads the video from there. The tool keeps 100 GB free on the archive disk
(`--keep-free-gb`). Deleting a test recording in the app leaves its archived copy; remove that by hand.
