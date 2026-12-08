# EXIRA API

The whole app as an HTTP API, so any front end (Streamlit, React, PHP, mobile)
can use it. The logic lives in `exira_core/` (no Streamlit); this folder is the
HTTP layer.

## Run

    uvicorn api.main:app --port 8000

Open **http://localhost:8000/docs** to see and try every endpoint.

Uses the same `.env` as the app (`REDIS_URL`, `DATABASE_URL`, `OPENROUTER_API_KEY`,
Snowflake settings). Optional: `API_WORKERS` (parallel jobs, default 8),
`API_CORS_ORIGINS` (default `*`).

## How a UI uses it

1. **Sign in** — `POST /workspaces {"user_id": "..."}` → `workspace_id` + `view`.
   Keep the `workspace_id` for the browser tab.
2. **Render the view.** `view.stage` says which screen to show:

   | stage | screen | main actions |
   |---|---|---|
   | `onboarding` | add a company (wizard, see `view.onboarding.step`) | `POST /onboarding/{action}` |
   | `company_picker` | list `view.companies` | open / delete company, `onboarding/start` |
   | `session_picker` | list `view.sessions` | new / resume / delete session, navigate |
   | `scope` | choose HS code or product (`view.candidates`) | `POST /scope/start` |
   | `chat` | `view.chat.turns`, `options`, `clarification`, `selecting` | `POST /messages`, `/scope/change`, `/session/end` |
   | `done` | `view.session_notes` | navigate to companies, sign out |

3. **Every button is an action**, and actions run as **jobs**:

       POST /workspaces/{id}/messages {"text": "...", "source": "typed"}
         -> 202 {"job_id": "...", "status": "queued"}
       GET /jobs/{job_id}
         -> {"status": "running", "progress": [{"at": 1.2, "message": "Running trade analysis…"}]}
         -> {"status": "done", "view": {...}}        render this view

   `status` ends as `done`, `failed` (a user-facing problem, see `error`) or
   `error` (something crashed). Add `?wait=30` to any action to wait for the
   result in one call instead of polling.

4. `view.notices` carries info / warning / error messages from the last action.

## Chat message `source`

- `typed` — typed in the chat box
- `suggestion` — a suggested question or HS-domain button (`view.chat.options`)
- `clarification` — an option of `view.chat.clarification`

## POST /chat — the one endpoint for the main website

The website owns sign-in, companies and the session list; the bot only answers.
One call per message, and it waits for the full answer (allow ~3 minutes).
Onboarding is separate: `company_id` must already exist for the user.

Set `EXIRA_API_KEY=<secret>` in `.env`. Every call sends header `X-API-Key: <secret>`.

Request:

```json
{
  "user_id": "baxter_user_001",
  "company_id": 1,
  "session_id": null,
  "message": "Who are the top buyers of coffee in Germany?",
  "message_type": "typed",
  "hs_code": null,
  "end_session": false
}
```

| field | |
|---|---|
| `session_id` | empty = new session; always send back the one returned |
| `message_type` | `typed` · `suggestion` · `hs_pick` · `clarification` |
| `hs_code` | optional, skips the HS picker for this question |
| `end_session` | `true` saves the session summary (message optional) |

Response:

```json
{
  "session_id": 12,
  "status": "answered",
  "answer": "markdown text",
  "charts": [{"source": "trade", "type": "bar_chart", "title": "...", "x": "buyer", "y": "value_usd",
              "series": null, "trendline": null, "columns": ["buyer", "value_usd"], "rows": [{...}]}],
  "hs_options": [],
  "clarification": null,
  "suggestions": ["..."],
  "thinking_steps": [],
  "web_sources": [],
  "notes": [],
  "scope": {"label": "HS 0901", "hs_code": "0901"},
  "error": null
}
```

`status`: `answered` · `needs_hs_pick` (show `hs_options`, send the pick with
`message_type: hs_pick`) · `needs_clarification` (show `clarification.options`,
send the pick with `message_type: clarification`) · `session_ended`
(`session_summary` added) · `error` (bot-side failure, see `error`).

Chart `type`: `bar_chart` · `line_chart` · `pie_chart` · `scatter_chart` ·
`structured_table`. `x`/`y`/`series`/`trendline` are column names in `rows`.

HTTP errors: `400` bad input · `401` bad key · `404` company/session not found for
this user · `409` session still busy, or 10-session limit · `500` crash.

Postman: import `api/Exira_chat.postman_collection.json`, set the variables,
and raise Postman's request timeout. Request 1 saves `session_id` automatically.
`?debug=true` adds full traces under `debug`.

## Debug

Add `?debug=true` to any call to get full traces (SQL, prompts, flow, resolution)
in the view. Without it, assistant turns carry only what charts need
(`visualization`, `rows`, `charts`, `thinking`, `web_sources`).

## Not done yet

No authentication: the API trusts the `user_id` it is given.
