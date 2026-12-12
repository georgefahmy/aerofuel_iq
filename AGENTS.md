# Project Workflow Rules (`aerofuel_iq`)

Any code, template, or static asset change in this repository must follow a local-first test and verification workflow.

## Local Testing & Development Server (Mandatory Gate)

1. Run the automated test suite and JavaScript syntax checks before serving or deploying:
   - `~/.virtualenvs/aerofuel/bin/python3 -m pytest`
   - `node --check static/js/app.js`
   - `node --check static/js/duo_layout.js`
2. Whenever `static/js/app.js`, `static/js/duo_layout.js`, or `static/css/style.css` is modified, bump the `?v=...` cache-buster query string in `templates/index.html` and `APP_VERSION` in `app.py` when preparing a release.
3. Start the local Flask development server on `http://127.0.0.1:5009` for manual verification:
   - `PORT=5009 FLASK_DEBUG=1 ~/.virtualenvs/aerofuel/bin/python3 app.py`
4. Verify `http://127.0.0.1:5009/api/health`, `http://127.0.0.1:5009/`, and `http://127.0.0.1:5009/api/airport/KSQL`.
5. **Pause for user verification**: do not commit, push, or deploy live until the user confirms manual testing succeeded.

## Deployment (Once Confirmed)

1. Commit and push intended code/config changes to `origin main` (never commit `data/.airnav_cache/`, CSVs, `.env`, or logs).
2. Run `./deploy/deploy-pi.sh` to sync code, seed any missing data files (`--ignore-existing`), rebuild `aerofuel-iq` on port `5009`, and verify `/api/health`.
3. Run `./deploy/register-homepage.sh` if the `n890gf-home` catalog entry changed.
