# League replay preparation

## Backend service

1. Apply `supabase/migrations/20261223030000_replay_jobs.sql` from the FE repository in the existing Supabase project after the session R2 and gameplay R2 migrations.
2. Set `REPLAY_WORKER_TOKEN` as a private Render environment variable. Use a dedicated random secret of at least 32 characters. Use this same secret in the gaming PC's ignored `worker.local.json`. Change it in both places and restart the worker to revoke the old credential. Local development may keep the value in the ignored backend `.env`.
3. Optionally set `REPLAY_MAX_UPLOAD_BYTES` (default 134217728, 128 MiB). The finished MP4 uses the existing `R2_MAX_UPLOAD_BYTES` setting. Keep the current private R2 bucket settings and browser CORS.
4. The deployed Flask service is hosted at the Render URL configured in `worker.local.json`; it serves job control and issues signed URLs. No local Flask process or ngrok tunnel is required. League and FFmpeg run only on the gaming PC.

The backend checks the ROFL header, declared sizes and bounded metadata before queueing. League still decides whether the replay can play on the installed patch. For format background, see the [legacy container notes](https://github-wiki-see.page/m/robertabcd/lol-ob/wiki/ROFL-Container-Notes) and [format 2 notes](https://github.com/Toastaspiring/ROFL-X/blob/main/docs/ROFL_FORMAT.md).

## Gaming PC

1. Copy this entire `replay_worker` directory to the Windows gaming PC.
2. Install Python 3.11+ with the Windows `py` launcher. From this directory, run `py -3 -m venv .venv` and then `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`.
3. Copy `worker.example.json` to `worker.local.json` for a new installation. Set `backend_url` to `https://<service>.onrender.com` (without `/api`), set `worker_token` to Render's `REPLAY_WORKER_TOKEN`, and preserve the League install directory. The example puts downloaded replays and exports in job folders under `E:\VODly_Worker_Data`. The worker creates the directory and resolves relative paths from the folder containing `worker.py`. If the successful local recorder uses different camera settings, copy only its corresponding camera values.
4. Sign in to the League client, wait on its home screen, and keep the Windows desktop unlocked. Double click `START_REPLAY_WORKER.bat`. Leave the console open.
5. The worker polls the backend over outbound HTTPS using its dedicated token. The worker downloads the replay and uploads its MP4 from R2 using temporary job URLs. Keep League's local APIs on loopback. No R2 keys or student credentials are required on the gaming PC.

### Updating an existing worker

Stop the worker and replace `worker.py`, `review_camera.py`, and `requirements.txt`. The website owns player selection; these worker files must be updated together so the recorder returns the selected roster entry instead of prompting in CMD. Preserve the existing `worker.local.json`, token, Render URL, camera settings, work directory, virtual environment, and launcher. Replace `worker.example.json` if you want the updated template. Run `.\.venv\Scripts\python.exe -m pip install -r requirements.txt` from the worker folder to install the explicit Requests character detector.

On restart, the console lists the hostname, config path and resolved recording drive. The per-job disk check logs free space, required space and replay size in bytes and GiB. It requires 2 GiB plus the source replay size before downloading. A directory or drive access problem is reported separately. Copies staged for League are still placed in the replay directory reported by the League client.

Job directories hold reports and recovery media. A failed MP4 upload can retry the saved export. Failed files stay in place for recovery. When a job finishes, the worker removes its downloaded source copy. It removes staged copies it created after the League process exits, and preserves existing replays. The worker retries cleanup of a journaled copy once League is idle. If the process is killed before staging was journaled, check the job's `staged-replay.json` before clearing any remaining worker file. Existing League `game.cfg` backup and recorder diagnostics are in the job directory.

## Manual walkthrough

- **Coach live.** Open the live invitation preparation page, choose **League of Legends → .rofl file**, pick the original League replay and click **Upload replay**. Invite a connected student or share the link at any point. The student waits during preparation. Choose the player on the website when the roster appears, then wait for the playable video upload to finish. With a student joined, click **Start Session**.
- **Student live.** In a new League session, open the coach's invitation while no media has been selected. Pick **.rofl file** and choose a player on the website when the roster appears. Wait for the coach to start. Open a second session link before a coach upload and verify the open page follows the coach's preparation state.
- **Student to coach.** Go to **Workspace → Gameplays**, choose **League of Legends → .rofl file** in the replay section, select connected coaches and a local replay, then confirm. Choose the player on the website after the roster arrives. The selected coaches receive the generated video in workspace sessions after finalization.
- **Coach solo.** Open solo record preparation and choose **League of Legends → .rofl file**. Upload, choose the player on the website, and check the resulting video in the solo review screen.

Use the same compatible replay to check byte-identical reuse. A different file carrying an existing match ID should report a conflict. Refresh during recording or player selection to reconnect to the existing job. If interrupted during browser transfer, reopen the page and select the same file to resume. If the worker disappears, wait for the lease to expire, restart it after League exits, and use **Retry preparation**.
