# Learning Hub (pycards)

A self-hosted Python learning app: spaced-repetition decks, lessons, code labs, a tutor chat, and a game layer — all in one PWA with **zero npm/build dependencies**.

![Learning Hub home](docs/screenshot-home.png)

Built while preparing for NIMCET/MCA and used daily for Python practice. ~14.8k lines, one Python stdlib server, a static frontend, and no framework.

## Features

**Study engine**
- Flashcard decks with **FSRS-4 spaced repetition** — four review grades, next-interval hints, due counts
- Built-in Python deck (37 cards) plus custom deck builder and JSON deck import with schema validation
- Daily challenge, active-recall cards, boss battles, XP + level + shop, quests, shareable milestone badges
- Offline-first PWA: installable, serves from cache, progress syncs when the server is up

**Learning content**
- Lessons, curated tracks, roadmaps, labs, and projects with progress tracking
- In-app code playground (JS/Python runner) and a GitHub repo reader

**AI tutor**
- Chat with a local **Ollama** model first, then optional cloud fallback (**Groq / Gemini / OpenRouter**)
- Keys live only in the gitignored `config.local.json` or environment variables

**Data**
- Learner profiles stored server-side, JSON backup/restore, theme switching

## Architecture

```
index.html + app.js + data/*.js   static frontend (no bundler, no framework)
        │
serve.py                          Python stdlib ThreadingHTTPServer
  ├─ static files + SPA routes
  ├─ /api/profiles                progress persistence
  └─ /api/chat                    proxy to Ollama (local) / Groq / Gemini / OpenRouter
```

- **Frontend:** vanilla JS (~8.4k lines), 15 data modules, service worker, WebCrypto for profile checksums
- **Backend:** `serve.py` — `http.server` + `http.client` only, no third-party packages
- **Storage:** JSON profiles on disk, browser `localStorage` cache
- **AI:** local-first; cloud keys are optional and never committed

## Quick start

Requires **Python 3.10+** (stdlib only).

```bash
python serve.py            # http://127.0.0.1:8137/
python serve.py --port 9000 --bind 0.0.0.0
```

Windows: double-click `start_learninghub.bat`.

### Optional AI chat

Create `config.local.json` in the project root (already in `.gitignore`):

```json
{
  "provider": "groq",
  "keys": { "groq": "YOUR_KEY" },
  "models": { "groq": "llama-3.3-70b-versatile" }
}
```

Or set `GROQ_API_KEY` / `GEMINI_API_KEY` in the environment. With neither, the app works fully offline except for chat.

## Deploy as a static site (GitHub Pages)

The frontend has no build step, so the folder can be served as-is:

1. Push this folder to a repo (e.g. `learning-hub`) on `main`
2. Settings → Pages → Deploy from branch → `main` / root
3. Site is live at `https://<user>.github.io/learning-hub/`

On static hosts the app detects the missing backend and adapts:

- Progress, XP and streaks save in the browser (`localStorage`) — use **Export Backup** in the profile menu to keep a JSON copy
- Server-only features are removed or labelled: saved profiles, local Ollama, the NVIDIA NIM proxy, and the server-side GitHub repo cache
- The AI tutor still works with your own free **Groq / Gemini / OpenRouter** key, entered in the Chat tab (stored in this browser only)
- All paths in `manifest.json` and `sw.js` are relative, so the PWA installs correctly from a subpath

After changing any file, bump `VERSION` in `sw.js` so returning visitors receive the new build instead of the cached one.

## Notes and next steps

- Single-user by default; multi-user auth is the next step before any public deploy
- No automated tests yet — the FSRS scheduler and import validator are the first targets for pytest
- Deploy plan: static frontend to any host, `serve.py` to a small VPS for profiles + AI proxy
