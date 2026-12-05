# Tenali tutorial videos and PDF guide

Everything a user sees about "how to use Tenali" is generated from two files:

- `web/src/content/tutorials/overview.json`: the short (about 5 minutes) video on the public home page.
- `web/src/content/tutorials/detailed.json`: the step-by-step video and PDF on **Help & Guides** (`/portal/help`).

Each step has its spoken `narration`, a short on-screen `explain`, the numbered `how` instructions, the
`menu` path and the app `screen` it shows. The build writes the `start`/`end`/`duration` timings back into
these files. The home page, the Help page, the captions, the chapters and the PDF all read from them, so they
always stay in step.

## When the app changes

1. Edit the matching steps in the JSON files: change the words, add or remove steps, or point at a new `screen`.
2. If a screen now needs different sample data, update `seed_demo.py`.
3. Run the four steps below, check the result, then commit the JSON files and `web/public/tutorials`.

`web/tests/help-page.test.cjs` and `web/tests/platform-home.test.cjs` fail if a step points at a screen
that has no route, if the timings are out of order, or if a video, caption, chapter or PDF file is missing.

## Regenerate

Use the **test** API (port 8011) and web app (port 5180), connected to the TEST database. Never use production.

```powershell
cd tools/tutorial
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python -m playwright install msedge   # only if Microsoft Edge is not installed

$env:TENALI_DEMO_PASSWORD = "<12+ character demo password>"

# 1. Create (or empty with --reset) the "tenali-demo" sample workspace. Run with the API's Python.
$env:TENALI_TUTORIAL_DATABASE_URL = "<TEST database URL>"
..\..\api\.venv\Scripts\python create_demo_workspace.py --reset

# 2. Fill it with sample products, purchases, sales, expenses and books through the API.
.\.venv\Scripts\python seed_demo.py

# 3. Take a screenshot of every screen used by the guides (--only /portal/billing for one screen).
.\.venv\Scripts\python capture.py

# 4. Build the narration, videos, captions, chapters, posters and the PDF.
$env:TENALI_TUTORIAL_MUSIC = "<path to the veena background music mp3>"
.\.venv\Scripts\python build.py overview detailed
```

Notes:

- `create_demo_workspace.py` refuses to run against the `DATABASE_URL` in `api/.env` (production).
- Sign-in is rate limited (20 tries in 15 minutes); avoid running the scripts in a tight loop.
- The voice is `en-IN-NeerjaExpressiveNeural` (needs internet). Spoken clips are cached in `.cache/voice`,
  so a rebuild after small text changes is quick.
- The music file is not stored in the repository. `build.py` keeps it about 19 dB under the voice and stops
  if the gap drops below 18 dB.
- The PDF uses the Windows Segoe UI fonts.
- Outputs go to `web/public/tutorials/`. Run `npx vite build` in `web/` afterwards so `web/dist` gets them too.
- Recapture `/portal/help` after a build and build again so the Help screen in the video shows the new videos.
