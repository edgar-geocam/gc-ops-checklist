# GeoCam BPMN App — Usage

*Last updated: 2026-05-07 · 55 tests passing*

A browser-based BPMN modeler + mobile field-checklist for GeoCam reality-capture
projects. The modeler is for managers/PMs (canvas, templates, AI chat, team
management, version history). The mobile checklist is for field operators and
processing staff (tap-to-complete tasks, attach notes, jump to external apps).

The two views share one data model: every project is a versioned BPMN document
in SQLite (`bpmn.db`), mirrored to disk under `projects/`. Mutations made in
either view become a new version that the other view auto-picks-up via
polling.

---

## Quick start

1. **Run the backend.**
   ```bash
   cd ~/Documents/bpmn-app
   ~/Documents/.venv/bin/python server.py
   ```
   Listens on `http://localhost:8082`. Serves the modeler UI, the mobile UI,
   and the `/api/*` endpoints.

2. **Open the modeler** at `http://localhost:8082/`. Over SSH, port-forward
   first:
   ```bash
   ssh -L 8082:localhost:8082 <user>@<host>
   ```

3. **Open the mobile checklist** at `http://localhost:8082/m`. Inside the
   modeler, the **Show Checklist** toolbar button opens the same UI as an
   inline panel; **Checklist (new tab) ↗** opens it as a separate page.

4. **First-run setup (Team modal → Users tab).**
   - Toolbar → **Team** → Users → add yourself with a name, email, and one or
     more comma-separated roles (e.g. `PM, Office, Edgar`). Roles are how
     tasks get assigned to people.
   - Optional: AI provider settings live in the **Settings** tab of the right
     sidebar (Anthropic / OpenAI / Gemini API key + model override).

You're ready.

---

## The three tiers

GeoCam projects are modeled as three nested levels. The diagram you see at
any moment is one level; the blue `›` arrow on a Stage / HL drills into it.

```
Project (the pool)
  └── Stage          - one of 5 boxes (Pre-Plan, Collect, Process,
        |              Create GIS / CAD, Views / API). Each colored by phase.
        |
        └── High-Level Task   - inside a Stage. The "phase" of work that
              |                  has its own progress / owner.
              |
              └── Detailed Task   - the actual user/manual/service task
                                    with an optional form, notes, and app link.
```

Each box at every tier carries:
- **Owner Primary** + **Owner Secondary** (optional) + **POC** — role strings
  that resolve through the users table to actual people.
- **Progress**: stages and high-level tasks show `completed / total` pulled
  from spiff extension elements; detailed tasks show a status icon (`○`
  pending, `✓` done, `✗` blocked).

---

## Toolbar (modeler)

| Button | What it does |
|---|---|
| **Templates** | Open the picker for starting templates (auto-opens on first load when no project is selected). |
| **New** | Empty diagram. Saves as a new lineage. |
| **Open** | Pick a `.bpmn` from your laptop. Saves as a new lineage. |
| **Snapshot** | Save the current diagram as a new version under the current lineage (no AI). Use after manual edits. |
| **Download .bpmn** | Always downloads the **latest server version** for this lineage (so checklist submissions made after the canvas was loaded are reflected). |
| **Export SVG** | Download the diagram as SVG. |
| **Show / Hide Checklist** | Toggles the inline checklist panel that overlays the right side of the canvas. Auto-opens when a project loads. |
| **Checklist (new tab) ↗** | Opens the same checklist in a new browser tab — useful for a tablet or second monitor. |
| **Team** | Opens the Team modal — Users / Members / Activity sub-tabs. |
| **Hide Tools / Show Tools** | Show/hide the bpmn-js drawing palette on the left. State persists across reloads. |
| **Hide AI / Show AI** | Collapse the AI chat sidebar to widen the canvas. |

---

## Templates picker

Auto-opens on first load when no project is selected. Lists every
`*.bpmn` file in `bpmn-app/templates/`:

- **UCLA Sidewalk Mapping Survey** — original sidewalk capture template.
- **GeoCam Indoor Walking Capture** — Phase 1-8 indoor capture flow.
- **GeoCam Driving Capture** — driving capture flow with NTRIP/Avenza setup.

Plus two specials:
- **+ Start from scratch** — empty diagram.
- **↥ Open a file…** — pick a `.bpmn` from your computer.

Picking a real template **prompts for a project name** before saving. The
participant name in the BPMN is updated to that string before the first
version is saved.

---

## Drill-in arrows + checklist sync

Every Stage and HL on the canvas has a small blue `›` arrow in its
bottom-right corner. Click it to:

1. **Drill into the BPMN** (canvas root switches to that subProcess; the
   breadcrumb above the canvas updates).
2. **Open the inline Checklist panel** deep-linked to the same node — the
   panel scrolls to the focused element, expands its parents, pulse-flashes
   the target.

Click any breadcrumb segment (`Project › Pre-Plan`) to navigate back.
Double-clicking a Stage/HL shape on the canvas also drills in.

---

## Mobile checklist (`/m` or inline panel)

The mobile UI lists Stages → HLs → Leaves with live status. Tap a leaf to
open its **task form sheet**.

### Top-bar pills
- **Users** (right) — opens the user picker. Pick yourself; choice persists
  in `localStorage`. The pill flips to your name. Sign out via the modal's
  bottom button.
- **My tasks / All tasks** (project view only, when signed in) — toggles a
  filter that shows only tasks whose `owner_primary` or `owner_secondary`
  matches one of your roles.

### Edit mode (per HL)
Tap the **Edit** pill on any HL header to enter edit mode for that HL:
- `⤴` `⤵` per leaf — reorder up/down (changes document order in the BPMN).
- `×` per leaf — remove and stitch the chain (refused for leaves on
  non-linear paths, e.g. behind gateways).
- Tap the leaf name to inline-rename. Enter saves, Escape cancels.
- A **+ Add** row at the bottom of the HL — type a step name, hit Enter or
  click + Add to append a new userTask at the end of the chain.
- Tap **Done** to leave edit mode.

### Task form sheet
Tap a leaf to open its form. From top to bottom:
- **App link** row — `Open ↗` button if a URL is set; `+`/`✎` to add or edit.
- **Notes** textarea — auto-saves on blur. Stored as `<bpmn:documentation>`
  in the BPMN, so it round-trips with `Download .bpmn`.
- **Form fields** — rendered from the optional JSON-Schema attached via the
  spiff `formJsonSchemaFilename` property.
- **Submitted by** — your name (auto-prefilled when signed in).
- **Submit / Mark complete** — flips status to `done`, recomputes parent
  counters, saves a new BPMN version, and (if applicable) fires a handoff
  notification (see Notifications below).

---

## Inspector tab (sidebar's first tab)

The right-hand AI sidebar's first tab is **Inspector** — the in-place editor
for whatever shape is selected on the canvas. Clicking a Stage / HL / leaf
auto-reveals the sidebar (if collapsed) and switches the active tab to
Inspector (unless you're currently using Chat — that's preserved so AI
context isn't lost).

The Inspector shows:
- A **tier badge** (Stage / High-level task / Detailed task) and the BPMN id.
- **Name** — inline edit; saves to the BPMN's `name` attribute on blur.
- **Owner — primary / secondary / POC** — text inputs for role strings, with
  a live "→ Edgar, Linus +N more" resolution line below each one. If no
  users match the role, the line points you to **Team → Users**.
- **Status** (leaves only) — three-button segmented control: Pending / Done
  / Blocked. Tapping flips the spiff `status` property and recomputes parent
  counters server-side. Done tints the canvas shape green via the existing
  `restyleHierarchy` pass.
- **Notes** — textarea, auto-saves on blur.
- **App link** — text input, auto-saves on blur.
- **Actions** — `📱 Open in checklist` opens the inline checklist panel
  scoped to this node; `Drill in →` navigates the canvas root into the
  selected Stage/HL.

Every save is a new BPMN version, the version-poll picks it up within ~5 s,
and the canvas re-imports so the rest of the diagram (counters, status
colors, badges) reflects the change.

## Team modal (toolbar → **Team**)

Three sub-tabs:

### Users
The master list of identities. Each row is `{name, email, roles}`. Edit
inline — clicking out of a field saves. The roles field is comma-separated
(case-insensitive) and is what gets matched against task `owner_primary` /
`owner_secondary`.

### Members
Per-project membership. Pick a user from the dropdown of "global users not
yet on this project" and click `+ Add`. × on a row removes the user from
the project (their global Users entry is untouched). Affects what the
mobile UI shows on its home page when that user is signed in.

### Activity
Recent notifications for the loaded project — the SMTP-or-dry-run log of
"new task ready" emails. Top of the tab shows whether SMTP is configured
and what host/from-address it'll use. Color-coded by status (green = sent,
amber = dry-run, red = failed).

---

## Notifications (handoff emails)

When a task is marked done, the server finds the **next not-done leaf in
document order**. If that leaf's `owner_primary` differs from the
just-completed leaf's, that's a handoff — every user whose `roles` matches
the new owner gets a "new task ready" email containing:

- The project name and the new task's name.
- The notes and app link, if set.
- A deep-link of the form `/m#p=<lineage>&f=<task_id>` so the recipient
  lands on the right task.

### SMTP configuration

Set these env vars on the server process to enable real sends:

| Var | Required | Default | Notes |
|---|---|---|---|
| `SMTP_HOST` | yes | — | e.g. `smtp.gmail.com` or `smtp.office365.com` |
| `SMTP_FROM` | yes | — | e.g. `'GeoCam Workflow <noreply@geocam.xyz>'` |
| `SMTP_PORT` | no  | `587` | |
| `SMTP_USER` | no  | (none) | omit for unauthenticated relays |
| `SMTP_PASS` | no  | (none) | |
| `SMTP_USE_TLS` | no | `1` | set `0` to skip STARTTLS |

If `SMTP_HOST` or `SMTP_FROM` is unset, the system runs in **dry-run mode** —
each notification is recorded in the `notifications` table but no email is
sent. Use this mode to develop without external services; the Activity
sub-tab tells you which mode you're in.

---

## On-disk artifacts

```
bpmn-app/
├── server.py                          Flask backend (API + static)
├── index.html                         Modeler UI (single file)
├── mobile.html                        Mobile checklist UI (single file)
├── USAGE.md                           This file
├── bpmn.db                            SQLite (versions, submissions, users,
│                                       project_users, notifications)
├── templates/                         Read-only seed templates
│   ├── ucla-sidewalk-survey.bpmn
│   ├── indoor-walking-capture.bpmn
│   └── driving-capture.bpmn
├── projects/                          Auto-mirrored latest XML per project
│   └── <slug>-<lid8>.bpmn
├── forms/                             JSON-Schema forms attached to leaves
│   └── *-schema.json
└── tests/                             pytest + Playwright suite (48 tests)
    ├── conftest.py                    server check + fresh_project fixture
    ├── test_api.py                    direct HTTP tests, fast
    ├── test_drilldown.py              blue arrow + checklist sync
    ├── test_modeler.py                Playwright E2E for the modeler
    ├── test_mobile.py                 Playwright E2E for the mobile UI
    └── test_probe.py                  one diagnostic; kept for debugging
```

The `templates/` folder is the source of templates — drop a new `.bpmn`
file there and it shows up in the picker automatically. The `projects/`
folder is auto-populated by the server: every save mirrors the latest XML
to `<slug>-<lid8>.bpmn` so you can browse / git-track / back-up project
state without touching the database.

---

## API reference

### Templates + projects

| Method | Path | Purpose |
|---|---|---|
| `GET`  | `/api/templates` | List `.bpmn` files in `templates/` |
| `GET`  | `/templates/<filename>` | Serve a template file |
| `GET`  | `/api/lineages` | All projects |
| `GET`  | `/api/lineages?user_id=<id>` | Only projects user is a member of |
| `GET`  | `/api/versions/<lid>` | Versions for a lineage (oldest first) |
| `GET`  | `/api/version/<vid>` | Full version including XML |
| `POST` | `/api/save` | Manual snapshot |
| `POST` | `/api/chat` | AI edit (saves new version) |

### Project tree + per-task ops

| Method | Path | Purpose |
|---|---|---|
| `GET`  | `/api/project/<lid>/tree` | 3-tier tree (Stages → HLs → Leaves) for the latest version |
| `GET`  | `/api/project/<lid>/task/<tid>/form` | Form schema + last submission + notes/app_link |
| `POST` | `/api/project/<lid>/task/<tid>/submit` | Mark task done, dispatch handoff notifications |
| `POST` | `/api/project/<lid>/hl/<hlid>/leaves` | Add a new leaf to an HL (body `{name, type?, owner_primary?, poc?}`) |
| `POST` | `/api/project/<lid>/leaf/<tid>/remove` | Stitch out a leaf |
| `POST` | `/api/project/<lid>/leaf/<tid>/move` | Reorder one position (body `{direction: 'up' \| 'down'}`) |
| `POST` | `/api/project/<lid>/leaf/<tid>/rename` | Set the leaf's name (body `{name}`) |
| `POST` | `/api/project/<lid>/leaf/<tid>/owner` | Set/clear `owner_primary`/`owner_secondary`/`poc` spiff props (body `{primary?, secondary?, poc?}`; missing keys untouched, empty string clears) |
| `POST` | `/api/project/<lid>/leaf/<tid>/status` | Set leaf `status` (body `{status: 'pending'\|'done'\|'blocked'}`); recomputes parent counters |
| `POST` | `/api/project/<lid>/leaf/<tid>/app-link` | Set or clear app link (body `{url}`; `javascript:` / `data:` blocked) |
| `POST` | `/api/project/<lid>/leaf/<tid>/notes` | Set or clear `<bpmn:documentation>` (body `{notes}`) |

### Users + members + notifications

| Method | Path | Purpose |
|---|---|---|
| `GET`    | `/api/users` | List users |
| `POST`   | `/api/users` | Create (body `{name, email, roles?}`) |
| `PATCH`  | `/api/users/<id>` | Update one or more fields |
| `DELETE` | `/api/users/<id>` | Remove user (cascades into project_users) |
| `GET`    | `/api/project/<lid>/users` | List members of a project |
| `POST`   | `/api/project/<lid>/users` | Add member (body `{user_id}`; 409 if already member) |
| `DELETE` | `/api/project/<lid>/users/<uid>` | Remove member |
| `GET`    | `/api/notifications` | Recent across all projects (`?lineage_id=<lid>` filters) |

---

## Spiff extension elements (the metadata schema)

Every flow node in a GeoCam project carries this block:

```xml
<bpmn:extensionElements>
  <spiffworkflow:properties>
    <spiffworkflow:property name="tier"             value="stage|hl|leaf"/>
    <spiffworkflow:property name="owner_primary"    value="<role>"/>
    <spiffworkflow:property name="owner_secondary"  value="<role>"/>
    <spiffworkflow:property name="poc"              value="<role>"/>
    <spiffworkflow:property name="completed"        value="<int>"/>      <!-- subProcess only -->
    <spiffworkflow:property name="total"            value="<int>"/>      <!-- subProcess only -->
    <spiffworkflow:property name="status"           value="pending|done|blocked"/>  <!-- leaf only -->
    <spiffworkflow:property name="formJsonSchemaFilename" value="forms/X.json"/>    <!-- leaf only, optional -->
    <spiffworkflow:property name="app_link"         value="https://…"/>            <!-- leaf only, optional -->
  </spiffworkflow:properties>
</bpmn:extensionElements>
<bpmn:documentation>Free-text notes attached to this task.</bpmn:documentation>
```

`owner_primary` / `owner_secondary` / `poc` are free-text role strings.
The Team modal's Users tab maps role strings to real people for resolution
in the canvas, mobile UI, and email notifications.

---

## How the data model flows

```
   ┌──────────────┐     /api/save           ┌────────────────┐
   │ Templates    │ ──────────────────────→ │ versions table │
   │ (read-only)  │                         │ (multi-version │
   └──────────────┘                         │  history)      │
                                            └─────┬──────────┘
                                                  │ latest XML
                ┌─────────────────────┬───────────┴──────────────────┐
                ▼                     ▼                              ▼
       canvas (modeler)        /api/project/<lid>/tree        projects/<slug>.bpmn
       — bpmn-js render        — JSON for mobile UI            — auto-mirror file
                                       ▲
                                       │ submits, edits
                                       │
                                  mobile UI / inline panel
```

Every checklist submit is **two writes**: a `submissions` row (form data +
who + when) and a new BPMN version with `status=done` flipped on the leaf
and parent counters recomputed. The modeler's version-poll auto-loads the
new XML within ~5 seconds, so the canvas stays in sync without a manual
reload.

---

## Common workflows

### Adding a new project step
1. Mobile (or inline panel) → tap **Edit** on the HL → type the name in the
   "+ Add" row → Enter.
2. Or in modeler: AI chat → *"Add a step 'Verify drone insurance valid'
   inside the Pre-Trip Equipment phase, before the equipment-ready gateway."*

### Reverting
1. Sidebar → Versions tab → click any prior version. The canvas loads it.
2. Subsequent chat / save creates a new branch off that version (parent
   linkage is preserved).

### Deploying to SpiffArena (legacy)
1. Download the `.bpmn` and any `forms/*.json` files.
2. Create a Process Group + Process Model in SpiffArena.
3. Upload the BPMN as the primary file; upload form schemas as additional
   files (drop the `forms/` prefix from `formJsonSchemaFilename`).
4. Hit **Start** to run an instance.

---

## Tests

```bash
cd ~/Documents/bpmn-app
~/Documents/.venv/bin/pytest tests/ -v
```

Assumes the dev server is running on `:8082`. The suite is **55 tests**:

- `test_api.py` (24) — every CRUD and mutation endpoint, the handoff trigger,
  the dry-run path, project membership, owner + status endpoints.
- `test_drilldown.py` (3) — the blue arrow drill-in + checklist activation,
  breadcrumb back, "arrows on subProcesses only".
- `test_mobile.py` (11) — home, project tree, focus param, form submit,
  edit-mode add/remove/move/rename, notes autosave, app-link button,
  My-tasks filter.
- `test_modeler.py` (16) — page boots without errors, templates picker,
  show/hide labels, checklist panel iframe, mobile new-tab URL helper,
  versions tab, Team modal (Users/Members/Activity sub-tabs, close paths),
  selection-strip checklist link, **Inspector tab** (renders for selected
  leaf, rename persists, status buttons flip the leaf).
- `test_probe.py` (1) — diagnostic that introspects bpmn-js to find the
  current plane-id convention. Kept around for future debugging.

Each test that touches the database mints its own fresh project via the
`fresh_project` fixture so the suite is order-independent. The `page`
fixture fails any test whose page logged a JS console error (a low-effort
regression catcher).

---

## Known gaps / not-yet-built

- **Direct user assignment to a task** — Phase 2 added the Inspector's role
  fields with live user-resolution, so you can edit `owner_primary`/secondary/
  POC inline on the canvas. There's still no "pick a person" dropdown that
  bypasses the role layer; assignment is always role → users matching that
  role. (A single-user picker is straightforward to add if needed.)
- **Authentication** — the mobile "Users" pill is a *picker*, not auth.
  Anyone can pick anyone. The `project_users` table scopes visibility but
  isn't a security boundary.
- **File attachments per task** — proposed but not built (would need
  `bpmn-app/uploads/` + multipart endpoints + mobile picker).
- **Real-time updates** — uses polling (~5 s); no websockets yet.
- **Reorder visualises poorly** — moving a leaf swaps document order so the
  mobile checklist reflects the new order, but the BPMN flow chain stays
  put. The diagram may show a back-tracked sequence flow until you ask the
  AI chat to re-lay-out.

---

## Troubleshooting

**"API key required"** — paste your key in Settings, click Save, retry.

**Diagram won't load** — check the BPMN parses:

```bash
~/Documents/.venv/bin/python -c "import xml.etree.ElementTree as ET; ET.parse('templates/indoor-walking-capture.bpmn'); print('OK')"
```

**Port 8082 already in use** — find and kill the old server:

```bash
pgrep -af 'bpmn-app/server.py' | awk '{print $1}' | xargs -r kill
```

**Reset the version history** — delete the SQLite file (you lose all
versions, submissions, users, members, and notifications):

```bash
rm bpmn-app/bpmn.db
```

The schema re-creates on next server start.

**Notifications not sending** — open Team → Activity tab and check the
status banner. If it says "SMTP not configured (dry-run only)" you need to
set `SMTP_HOST` and `SMTP_FROM` env vars and restart the server. The
Activity log will show `failed` rows with the error message if SMTP is
configured but the relay rejects.

---

## Design tokens

The UI applies tokens from `github.com/geocamxyz/design-system`:

- Navy `#042F50` — pool label, primary text, toolbar background.
- Blue `#4A90D9` — accent: buttons, focus rings, active tab, selection
  strip.
- Stage-phase palette (per-stage tints): amber (Pre-Plan), emerald
  (Collect), brand blue (Process), violet (Create GIS / CAD), teal
  (Views / API).
- Fonts: Degular Display / Degular Text / Roc Grotesk (proprietary), with
  Inter loaded from Google Fonts as the closest free fallback.
