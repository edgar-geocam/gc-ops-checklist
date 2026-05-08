# GeoCam BPMN App

A browser-based **BPMN modeler** + **mobile field-checklist** for GeoCam
reality-capture projects. Two synchronized views over one versioned BPMN
document per project — managers/PMs author and oversee on the desktop modeler,
field operators tap through tasks on the mobile UI, both stay in sync.

```
   Modeler (index.html)                       Mobile / Inline panel (mobile.html)
   ┌────────────────────────┐                 ┌─────────────────────────────────┐
   │ BPMN canvas            │                 │ Tap-to-complete checklist       │
   │ Templates picker       │                 │ Edit mode: add/remove/move/     │
   │ AI chat editing        │  ←── shared ──→ │   rename steps                  │
   │ Team modal             │     SQLite +    │ Notes + app-link per task       │
   │ Version history        │     bpmn.db     │ "My tasks" filter (per user)    │
   │ Drill-in arrows        │                 │ Handoff email notifications     │
   └────────────────────────┘                 └─────────────────────────────────┘
```

## Quick start

```bash
cd ~/Documents/bpmn-app
~/Documents/.venv/bin/python server.py
```

- Modeler: <http://localhost:8082/>
- Mobile / field-checklist: <http://localhost:8082/m>

Over SSH, port-forward first:

```bash
ssh -L 8082:localhost:8082 <user>@<host>
```

For SMTP-backed handoff notifications, set env vars before starting:

```bash
SMTP_HOST=smtp.example.com SMTP_FROM='GeoCam <noreply@geocam.xyz>' \
SMTP_USER=noreply@geocam.xyz SMTP_PASS='<app-password>' \
~/Documents/.venv/bin/python server.py
```

Without SMTP, every notification is recorded as `dry-run` in the Activity tab
so you can develop without sending real mail.

## What's in the box

- **Three starter templates** — UCLA Sidewalk Mapping Survey, GeoCam Indoor
  Walking Capture, GeoCam Driving Capture. Drop a new `.bpmn` in
  `templates/` and the picker auto-lists it.
- **Three-tier project hierarchy** — every project is `Project → Stage → HL → Leaf`.
  The blue ›-arrow on a Stage/HL drills into it; the breadcrumb above the
  canvas walks back.
- **Per-task affordances** — owner roles, JSON-Schema forms, free-text notes
  (round-trip via `<bpmn:documentation>`), app-link to external systems.
- **Edit mode in mobile** — add / remove / reorder / inline-rename leaves
  without leaving the field UI. All edits become new versions in the BPMN.
- **Inspector tab** (modeler sidebar) — click any Stage / HL / leaf and
  edit name, owner roles (with live user-resolution below each input),
  status (pending / done / blocked), notes, and app-link inline. Auto-reveals
  on selection so you can always see what's editable about the current node.
- **Team management** — Users (master list, role-based) and Members
  (per-project visibility) live in a dedicated **Team** modal off the
  toolbar. Notification activity log surfaces SMTP status + send history.
- **AI chat** — Claude / OpenAI / Gemini, configurable in the Settings tab.
  Modify the BPMN by describing the change in natural language.
- **Version history** — every save (manual, AI, checklist submit, edit-mode
  mutation) is a new row in `versions`. Roll back via the Versions sidebar
  tab. Latest XML mirrors to `projects/<slug>-<lid8>.bpmn` for git/backup.
- **55-test pytest + Playwright suite** — see `tests/`.

## Repo layout

```
bpmn-app/
├── server.py                  Flask routes + entry point (~650 lines)
├── app/                       Pure-logic Python package
│   ├── __init__.py            Path constants
│   ├── db.py                  SQLite schema, db() context manager
│   ├── bpmn.py                BPMN namespace constants + parsing helpers
│   ├── tree.py                Project tree builder + version save + mirror
│   ├── mutators.py            Structural mutators (mark done, add/remove/move/rename, app-link, notes)
│   ├── email.py               SMTP transport + handoff dispatcher
│   └── ai.py                  System prompt + provider call dispatcher
├── index.html                 Modeler single-file UI
├── mobile.html                Mobile / inline-panel single-file UI
├── templates/                 Read-only seed templates (.bpmn)
├── projects/                  Auto-mirrored latest XML per project
├── forms/                     JSON-Schema forms attached to leaves
├── tests/                     pytest + Playwright suite
│   ├── conftest.py            Server-up check + fresh_project fixture
│   ├── test_api.py            Direct HTTP tests
│   ├── test_drilldown.py      Blue arrow + checklist sync
│   ├── test_modeler.py        Modeler E2E (Playwright)
│   ├── test_mobile.py         Mobile E2E (Playwright)
│   └── test_probe.py          Diagnostic (kept for debugging)
├── bpmn.db                    SQLite (gitignored — created on first run)
├── README.md                  You are here
└── USAGE.md                   Detailed reference (toolbar, API, schema, troubleshooting)
```

## Architecture in one paragraph

`server.py` holds Flask routes only — every helper that parses, mutates,
queries, sends mail, or talks to an LLM lives in `app/*.py`. The dependency
DAG is `bpmn`/`db` → `tree` → `mutators` (and `bpmn`/`db` → `email`); routes
import from any of them. State of record is `bpmn.db` (SQLite); every BPMN
write inserts a new `versions` row and mirrors the latest XML to
`projects/<slug>-<lid8>.bpmn`. The mobile UI polls
`/api/project/<lid>/tree` and the modeler polls `/api/versions/<lid>` so
either side picks up the other's changes within ~5 s without manual reload.

## Run the tests

```bash
cd ~/Documents/bpmn-app
~/Documents/.venv/bin/pytest tests/ -v
```

Assumes the dev server is up on `:8082`. Each test creates its own fresh
lineage so the suite is order-independent. Playwright tests fail any test
whose page logs a JS console error — a low-effort regression catcher.

## Known gaps

- Assignment is role-based — task `owner_primary` (set inline via the
  Inspector tab) resolves to all users with that role. There's no
  "pick one specific person" override per task; if you need that, easy to
  add as a new spiff prop.
- The "Users" pill in mobile is a *picker*, not auth. Membership scopes
  visibility but isn't a security boundary.
- **No file attachments per task yet** — planned. Likely shape:
  `bpmn-app/uploads/<lid>/<tid>/` + `attachments` table + multipart
  endpoints + mobile picker.
- Polling-based sync; no websockets.
- Reordering a leaf swaps document order so the mobile reflects it
  immediately, but the BPMN flow chain stays put — diagram may look
  back-tracked until re-laid-out via AI chat.

See **USAGE.md** for the full reference: toolbar buttons, API endpoint table,
spiff schema, common workflows, troubleshooting, and test-suite breakdown.
