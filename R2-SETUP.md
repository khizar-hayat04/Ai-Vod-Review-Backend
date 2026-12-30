# Private Cloudflare R2 video storage

## Local server configuration

Add the R2 entries from `.env.example` to the existing `.env` in
`D:\VOD-Project-BE`; preserve the other backend settings already there. Set
`R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` in that local file. The endpoint
and credentials are read only by Flask; do not put them in the Angular
environment or use an `NG_`, `VITE_`, or other frontend-exposed prefix.

The default bucket is `vodly-videos`, the S3 signing region is `auto`, and the
maximum accepted file size is 2 GiB (`R2_MAX_UPLOAD_BYTES=2147483648`). The
bucket must remain private; do not enable `r2.dev` public access or a public
custom domain.

Apply these migrations to the existing Supabase project before starting
uploads:

1. `D:\VOD-Project-FE\supabase\migrations\20261223010000_r2_video_uploads.sql`
2. `D:\VOD-Project-FE\supabase\migrations\20261223020000_gameplay_r2_uploads.sql`

Existing Supabase video URLs remain unchanged and continue to use their
existing playback path. The gameplay migration adds private upload state and
provider/object metadata without moving existing files.

## Bucket CORS

In the Cloudflare dashboard, open **R2 Object Storage → vodly-videos → Settings
→ CORS Policy**, add the JSON from `r2-cors.json`, then save. The configured
origins are a placeholder for the final Cloudflare Pages `*.pages.dev` origin
and `http://localhost:4200` (the Angular serve port in
`video-uploader-app/angular.json`). Replace the Pages placeholder with the
exact assigned origin before applying the policy. If you explicitly run Angular
on another port, add that exact origin to `AllowedOrigins`.

When using a Pages preview URL, add that exact origin only if preview deployments
need upload access. Do not use `*` for `AllowedOrigins`. If the R2 access key is
object-scoped and cannot update CORS, apply the JSON through the Cloudflare
dashboard using an account with bucket-settings access.

## Upload behavior and manual verification

Uploads use 16 MiB multipart pieces, three concurrent requests, and bounded
retries. Flask issues short-lived part and playback URLs; video bytes travel
directly from the browser to R2. R2 references stored in Supabase are permanent
`r2://` object references. Existing session playback refreshes its URL while
preserving position, playback speed, and play/pause state. Gameplay review
sessions use the same authorized session playback path.

After applying the migrations and CORS policy:

1. Start the backend and Angular uploader as usual and open the configured
   local development origin or Pages URL.
2. Open **Workspace → Gameplays**, choose the local folder, and verify its
   videos are listed and can be previewed without uploading.
3. Select **Send** for one video, select one or more connected coaches, confirm
   the send, and verify progress. Confirm each coach sees one ready gameplay
   entry and can choose **Review** to open the existing review interface.
4. In review, seek to multiple positions and check playback controls, notes,
   flags, drawings, and saved history. Sign in as an unrelated account and
   verify it cannot open the submission or session video.
5. For the large-file check, send a finished 1 GiB VP9 MP4 from the selected
   folder. Confirm transfer completes, progress reaches 100%, and seeking
   works in review. The configured maximum remains 2 GiB.
6. Retry after a brief network interruption, then reload the page and reopen
   the same file with the same selected coaches to confirm upload recovery.
   Cancel another active upload and verify it cannot be completed.

The scheduled cleanup aborts incomplete multipart uploads older than six
hours. It never deletes completed R2 objects.
