# Handoff: ecosystem developer site (Phase 3)

Status (2026-12-30): **implemented and browser-checked. Uncommitted on the
local branch `feat/ecosystem-site` (from `feat/same-domain-schemas` HEAD
`d5efe845`) for human review. Nothing pushed.** Phase 3 of the ComfyStream
ecosystem build plan. No secrets and no private infrastructure details are in
this file or the diff.

## 1. What was added

Three new sections on the static developer preview site, reusing the existing
machinery (plain HTML + two script files, no build tooling, served from
`website/` alone):

| Section | Content | Source doc |
| --- | --- | --- |
| `#streampacks` — "03 / STREAM PACKS" | Hub-and-spoke pack model: the core hub (tensor I/O, manifest schema, pipeline index, capability catalog) and six spokes (media, speech, stream-sampler, streamdiffusion-trt, flux, segmentation), each with its `env_group` interpreter group; plus the four dependency conflicts (protobuf, transformers, diffusers, load path) that force separate interpreters | `docs/stream-pack-inventory.md` §2–3 |
| `#release` — "04 / BUILD & RELEASE" | The R1–R8 sequence with each task's review order and acceptance criteria; the pinned-revision model (the `hub.js` revision constant `b372d09…`, shown on the page, that every asset, bundle and document resolves against); the publishing flow — `scripts/build_workflow_bundles.py` (bundle ZIPs), `scripts/write_schemas.py` (schema bytes + digest manifest from runner code), `scripts/release_manifest.py` (manifest), `scripts/check_developer_hub.py` (browser evidence) | `docs/developer-release.md` |
| `#deploy` — "05 / DEPLOYMENT" | Operator-facing summaries of the three deployment guides: catalog runner (five batch apps, per-app OpenAPI documents, rollback container), voice agent (image from one commit, host settings outside version control, orchestrator-only port access), capability platform (App IDs, residency slot, shared capacity files, runner-contract v1). Links pinned to the same revision | `docs/deploy-catalog.md`, `docs/deploy-voice-agent.md`, `docs/capability-platform.md` |

The existing API reference section is renumbered `06 / RUNNER CONTRACTS`; its
content is unchanged.

### Files

| File | Change |
| --- | --- |
| `website/index.html` | Three new sections (conflicts/packs/release grids, deploy cards), nav links, renumbered API section, `ecosystem.js` script tag |
| `website/ecosystem.js` (new) | Renders the pack, conflict and release cards from data tables; reuses `hub.js`'s `get`/`revision`/`repo` globals so the pinned revision stays in one place |
| `scripts/check_developer_hub.py` | Forward-looking assertion (below); pipeline-card selectors scoped to `#cards article` so the new sections' cards don't break the bundle loop |

Every fact on the new sections is copied or lightly condensed from the named
doc; nothing is invented. Deployment cards contain no host-specific values.

## 2. Forward-looking capability assertion

`scripts/check_developer_hub.py` now reads `kind` from
`pipelines/index.yaml` and, for every `kind: capability` entry, asserts the
entry's id appears in the page text and its manifest path is linked from the
page. Today the index holds only `kind: realtime` entries (Phase 2, kind-
capability manifests, is not done), so the loop is empty and the assertion
passes trivially; it will start biting as soon as capability entries land.

The card-loop selector change (`article` → `#cards article`, twice) is
required because the new sections render `article` elements too; the
assertions' semantics are unchanged.

## 3. Verification evidence

- `uv run --no-project --with playwright --with pyyaml python
  scripts/check_developer_hub.py` — **exit 0, "Developer hub checks
  passed"**, including the 390px and 1440px overflow assertions, VRAM figures
  vs `pipelines/index.yaml`, bundle-ZIP contents, route inspection, digest and
  served-path assertions, and no page errors.
- Extra screenshot pass at 390px and 1440px over the three new sections: no
  page errors, no horizontal overflow.
- Grep of the whole diff (including the untracked `ecosystem.js`) for private
  infrastructure markers (internal hostnames, IPs, tunnels, SSH,
  fingerprints): no matches.
- No build tooling introduced: the site is still plain HTML/JS served from
  `website/` alone.

Phase 1's pytest subset (`test_catalog_runner.py`, `test_capability_client.py`,
`test_catalog_openapi.py`, `test_voice_openapi.py`, deployment tests) was
**not** re-run: this change touches only `website/` and
`scripts/check_developer_hub.py`, none of which those tests import or assert
on.

## 4. Follow-ups for the reviewer

- The R1–R8 card wording condenses `docs/developer-release.md`; if the review
  order or acceptance text there changes, update the table in
  `website/ecosystem.js` in the same change.
- When Phase 2 adds `kind: capability` entries to `pipelines/index.yaml`, the
  site needs real capability cards (the check will fail until they exist) and
  `build_workflow_bundles.py` will need a capability path — out of scope here.
- The pack table reflects `docs/stream-pack-inventory.md` as surveyed
  2026-12-01; PR #47 and the fork branches may move.

## 5. UX polish pass (2026-12-30)

A review pass using the ui-ux-pro-max guidance (dark-theme contrast,
focus-visible, reduced-motion, semantic HTML, layout at 390/1440px) over the
uncommitted Phase 3 work. Findings, fixes and deferrals:

### Findings and fixes applied

| Finding | Fix |
| --- | --- |
| **Critical:** duplicate `id="packs"` — the `#streampacks` grid div shared the id of the `#packs` section, so `ecosystem.js`'s `get("packs")` resolved to the *section* (first in document order) and `replaceChildren()` wiped the "02 / NODE PACKS" heading, paragraph and FFmpeg/schema links at runtime, replacing them with the seven stream-pack cards | Grid div renamed to `#pack-cards`; `ecosystem.js` updated. Verified: section intact, 7 cards render in the new grid, no duplicate ids |
| Card/aside borders `#344543` measured 1.80:1 against the page background — cards had no visible boundary | Border raised to `#5d706e` (3.04:1 vs card, 3.46:1 vs bg; WCAG non-text minimum 3:1) |
| GPU-bar track `#354342` was 1.54:1 vs the card — the empty bar was invisible | Track raised to `#5d7571` (3.22:1 vs card; fill contrast vs track 3.92:1) |
| No `:focus-visible` styling on links; selects had no focus state | `a:focus-visible,button:focus-visible,select:focus-visible` outline in the accent color; `select:focus` border already covered |
| `#load` width transition and anchor scrolling ignored reduced-motion preferences | `@media (prefers-reduced-motion: reduce)` disables the load-bar transition and smooth scrolling |
| Anchor jumps were instant with no visual continuity; section landing could sit flush under the nav | `scroll-behavior:smooth` on `html` (auto under reduced motion) |
| No landmark structure or skip link — screen-reader users had to traverse the nav to reach content | `<main>` wraps header through the last section; nav given `aria-label="Sections"`; visually-hidden-until-focused skip link to `#flows` |
| Body/secondary/accent text contrast | Audited, **passing** (body 14.5:1, paragraphs 9.6:1, accent 12.6:1 on cards) — no change needed |
| Overflow at 390px and 1440px | Audited, **passing** — no change needed |

`scripts/check_developer_hub.py` needed no change for this pass; its
selectors (`#cards article`) were already scoped around the new sections.

### Verification after the polish pass

- `uv run --no-project --with playwright --with pyyaml python
  scripts/check_developer_hub.py` — **exit 0, "Developer hub checks passed"**.
- Screenshots re-captured at 390px and 1440px (top, `#streampacks`,
  `#release`, `#deploy`, plus `#packs`): no overflow, no page errors.

### Deferred (recommendations, not implemented)

- A sticky nav with scroll-spy would improve long-page orientation, but it is
  a redesign beyond this pass.
- The nav's six links wrap to three rows at 390px; a collapsible menu would
  tidy this, also a redesign.
- Conflict cards use `<small>` + `<p>` while pack cards add `<h3>`; making
  all ecosystem cards share one anatomy (h3 title everywhere) would improve
  screen-reader navigation of the conflict list, worth doing when the content
  next changes.

## 6. Visual system (2026-12-30)

A concrete visual system applied on top of the Phase 3 sections and the
polish pass above — tokens replace the hardcoded values in `index.html`'s
`<style>`; no colors, sizes or spacings outside the token set are used by the
site chrome. Grounded in the ui-ux-pro-max skill searches recorded below.

### Palette (CSS custom properties in `:root`)

| Token | Value | Role | Measured contrast |
| --- | --- | --- | --- |
| `--bg` | `#101718` | page background | — |
| `--surface` | `#192425` | cards, asides, `pre` | — |
| `--raised` | `#212f30` | chips, meter tracks | — |
| `--meter-track` | `#5d7571` | GPU bar track | 3.22:1 vs card (non-text ≥3:1) |
| `--border` | `#5d706e` | card borders | 3.04:1 vs card, 3.46:1 vs bg |
| `--border-strong` | `#608078` | control borders | — |
| `--line` | `#364342` | section/nav rules | — |
| `--text` | `#f2f6ef` | primary | 16.6:1 on bg, 14.5:1 on card |
| `--text-secondary` | `#bdccca` | body copy | 10.9:1 on bg, 9.6:1 on card |
| `--text-muted` | `#94a8a4` | muted labels | 7.3:1 on bg |
| `--text-label` | `#8fb8a2` | `<small>` caps labels | 8.2:1 on bg |
| `--text-on-accent` | `#10251c` | text on accent fill | 13.7:1 on `#aeffbf` |
| `--accent` / `--accent-strong` | `#a5f7bf` / `#aeffbf` | single accent family | 14.4:1 on bg |
| `--ok` | `#8fe6a5` | resident/warm/success | 10.6:1 on card |
| `--busy` | `#7dd0f0` | busy/loading | 9.2:1 on card |
| `--warn` | `#f2c078` | evict demand | 9.5:1 on card |
| `--error` | `#f08f8f` | errors/conflicts | 6.8:1 on card |
| `--info` | `#93b4f0` | reclaiming, mapping arrows | 7.6:1 on card |

The dark palette foundation (#192425 surfaces, #a5f7bf accent) is kept: the
skill's design-system search recommended Dark Mode (OLED) for developer
tooling, whose palette (#0F172A / #22C55E) is a different hue family with no
measurable advantage here; the existing teal-green family already passes every
threshold. Semantic state tokens (`--ok/--busy/--warn/--error/--info`) are new.

### Type scale (1.25 modular, from a 14px mono base)

`--text-xs` 14px (labels, code, controls) · `--text-body` 17px ·
`--text-h3` 23px · `--text-h2` 28px · `--text-h1` clamp(44px→78px, 6vw).
Line-heights 1.08 (display) / 1.55 (body); tracking −.04em display, +.08em
labels. `--font-body` system-ui stack; `--font-mono` ui-monospace stack for
code paths, digests and control paths. (h2 tightened from 38px to the scale
step 28px; visually still dominant over h3.)

### Spacing rhythm (4/8px scale)

`--space-1..6` = 4/8/16/24/32/48px, applied to section padding (48), nav and
footer (32), card padding (32 desktop / 24 mobile), grid gaps (16), header
grid gap (32).

### Layout patterns

- `.grid` — existing card grid; auto-fit columns ≥285px, one column at
  ≤780px, fills the 1160px container at 1440px.
- `.diagram` — new full-width container for the hub-spoke SVG, capacity
  timeline and request-mapping arrows: surface background, card border,
  32/24px padding, `overflow-x:auto` only when a diagram genuinely exceeds
  the container. No `.diagram` instance exists yet; the class is ready for
  the parallel showcase track.

### Showcase token classes (ready for the parallel track)

`.chip` + `.chip-hub/-spoke/-conflict/-info` (hub-spoke pack chips),
`.badge-realtime` / `.badge-capability` (dynamic capabilities kind badges),
`.meter` + `.meter-fill` (VRAM meter, accent ramp), `.tl-resident/-warm/-evicted/-reclaiming`
(GPU reuse timeline residency tokens), `.bar-cold-warm` (cold→warm gradient;
reduced-motion fallback = instant swap), `.step-chip` (pipeline steps),
`.artifact-link`, `.arrow-map` (info token), `.digest` / `.digest-match`
(OpenAPI schema digests, success-tinted border on match), `.control-path`.

### Hero treatment

The simulator keeps its single-slot behavior; the state paragraph is now a
`.state-line` with a status dot per state (`data-state` = cold/warm/busy/evict,
colors from `--dot-*` tokens; color is never the only cue — the words carry
the state). `hub.js` sets `data-state` alongside the existing status text;
no other hub.js logic touched.

### Skill-search outputs relied on

- `search.py "developer tooling documentation dark minimal interactive"
  --design-system` → Dark Mode (OLED) style, "code dark + run green" accent
  pattern, checklist (focus-visible, reduced motion, 4.5:1 contrast).
- `search.py "dark mode contrast" --domain color` → dark-mode palette pairs
  with muted/border tokens.
- `search.py "minimalism dark" --domain style` → single-accent-on-near-black,
  text contrast 7:1+ target, no pure-black backgrounds.
- `search.py "accessibility animation z-index" --domain ux` → z-index scale
  (skip link uses 10), continuous animations only for loading.

### Verification

- `uv run --no-project --with playwright --with pyyaml python
  scripts/check_developer_hub.py` — **exit 0** after the token rewrite.
- Screenshots at 1440px and 390px (`/tmp/styling-system-*.png`): no overflow
  at either width, no page errors, state-dot transitions verified
  (cold→busy→warm→evict) via `data-state`.
- Computed-style spot check: tokens resolve (body bg rgb(16,23,24), card
  border rgb(93,112,110), label rgb(143,184,162), dot rgb(125,208,240)).

### Deferred

- No `.diagram` instance built (parallel showcase track owns the sections);
  only the container class and showcase token classes exist.
- The `.skip` link's z-index of 10 is within the skill's 10/20/30/50 scale;
  no other stacking contexts exist on the page.

## 7. Showcase demos (2026-12-30)

The demo sections the showcase spec asked for, built on the token system
above (§6) and the Phase 3 sections (§1). All local edits on
`feat/ecosystem-site`; nothing committed or pushed. Every claim traces to a
repo doc or code on this branch; the four dependency conflicts, the pack
table, the residency rules and the OpenAI request shapes are copied or
lightly condensed from `docs/stream-pack-inventory.md` §2–3,
`docs/capability-platform.md`, `docs/pipelines.md` and the shipped
`website/schemas/*.openapi.json` / `routes.js`. No colors are hardcoded in
the new markup: everything renders through the §6 token classes
(`.chip-*`, `.badge-*`, `.tl-*`, `.meter`, `.step-chip`, `.digest*`,
`.control-path`, `.arrow-map`, `.bar-cold-warm`) and the new demo CSS
(`#hub-svg`, `#cap-cards`, `#cw-timeline`, `.tl-row`, `.ctl-row`,
`#openai-map`), all in `index.html`'s `<style>`.

### Section-by-section

| # | Section | What was built | Source |
| --- | --- | --- | --- |
| 1 | `#streampacks` (03) | Upgraded: an interactive hub-and-spoke **SVG** in a `.diagram` container (`#hub-diagram` → `#hub-svg`). Hub node (stream-pack core: tensor I/O, manifest schema, pipeline index, capability catalog) centered; seven spokes on a ring, each labeled with its `env_group` and focusable (`tabindex=0`). Hover/focus reveals the spoke's dependency stack and why it cannot share the hub interpreter (a shared detail line below the ring) plus its `.chip-conflict` callouts. The four dependency conflicts render as `.chip-conflict` on the spokes they affect: protobuf ≥6.31.1 vs 4.25.6 (streamdiffusion-trt, segmentation), transformers chat ≥5.2 vs media 4.57 (media), diffusers ≥0.39 vs fork (streamdiffusion-trt, flux), load path forcing separate interpreters (the section copy + the diagram's caption). Copy angle: "conflicts force separate interpreters, not folders." The existing flat `#pack-cards` grid and `#conflicts` grid are kept below the diagram. | `docs/stream-pack-inventory.md` §2–3 |
| 2 | `#capabilities` (04) | New: one card per `pipelines/index.yaml` entry in `#cap-cards` — App ID, one-line outcome, a `.meter` VRAM bar (min VRAM vs a 24 GiB planning ceiling) and a `.badge-realtime`/`.badge-capability` kind badge. The five index entries are embedded in `ecosystem.js` (the site is served from `website/` alone and cannot fetch the index at runtime — this mirrors how `hub.js` embeds the flow cards); `check_developer_hub.py` re-derives the VRAM figures from the index and fails if the two drift. Copy angle: "one runner, many capabilities — the index is the menu." | `docs/capability-platform.md`, `pipelines/index.yaml` |
| 3 | `#gpu-reuse` (05) | New: a horizontal capacity-timeline in a `.diagram` container (`#capacity-diagram`). One GPU row with four residency blocks — A resident → A evicted by B → A returns warm → C reclaiming — using `.tl-resident`/`.tl-evicted`/`.tl-warm`/`.tl-reclaiming`. Clicking a block shows the residency rule that placed it (single residency slot, shared `capacity_file`, eviction on model change or another container's demand) in `#tl-rule`. Copy angle: "one physical GPU, a rotating cast of models." | `docs/capability-platform.md` |
| 4 | Hero simulator (cold vs warm) | Upgraded: the existing `#gpu` bar, `#state` text and FLUX/SD Turbo/End-session button sequence keep their single-slot semantics and `hub.js` logic untouched. A new `#cw-timeline` (a `.bar-cold-warm` track + a two-swatch legend) mirrors the hero `data-state` via a `MutationObserver`: cold-load grows the bar (weights loading, first request waits), warm fills it (instant reuse), evict drains it. `prefers-reduced-motion` is honored by the §6 token block (instant state swaps). Copy angle: "first request pays the load; every request after reuses it." The hub-check assertions on `#state`/`#load` still pass. | `docs/capability-platform.md`, existing `hub.js` |
| 5 | `#packs` (02) | Upgraded: a numbered build walkthrough (`ol` with `.step-chip`-style counters) — 1 pick a workflow graph, 2 bind graph inputs to named parameters (`param_inputs`), 3 pin model assets by revision and sha256, 4 declare memory requirements in the manifest, 5 package with `scripts/build_workflow_bundles.py`. Each step links the real artifact it produces (graph JSON under `workflows/comfystream/`, the `param_inputs`/pinned models/requirements in `pipelines/sd15/depth-face-trt/pipeline.yaml`, the bundle ZIP under `website/downloads/`). The manifest-schema link is kept. Copy angle: "five steps from graph to deployable bundle." | `docs/pipelines.md`, existing section content |
| 6 | `#openai` (08) | New: side-by-side mapping — OpenAI-shaped requests on the left, the runner apps that answer them on the right, joined by `.arrow-map` arrows. Only shapes the runners actually serve are shown (verified against `website/schemas/*.openapi.json` and `routes.js`): `images/generations` (flux-image), `images/edits` (birefnet), `audio/transcriptions` (whisper), `music/generations` (ace-music), `meshes/generations` (triposr), and the Realtime `client_secrets`/`realtime`/hang-up routes (voice-agent). No chat completions: the runners serve images, edits, audio, music and 3D, not chat. Copy angle: "you already know this API — point it at a runner." | `website/schemas/*.openapi.json`, `routes.js`, `docs/capability-platform.md` |
| 7 | `#api` (09) | Upgraded: each app's same-domain control path as a `.control-path` chip (`/catalog/<app>/openapi.json` for the five batch apps, `/openapi.json` for voice — verified against `src/comfystream/server/catalog_runner.py` and `voice_runner.py`), a `.digest.digest-match` badge with the sha256 prefix from `website/schemas/manifest.json`, and the note that the runner serves the document itself (free on the runner's own domain). The download link and manifest link are kept. Copy angle: "the contract travels with the runner." | `src/comfystream/server/catalog_runner.py`, `voice_runner.py`, `website/schemas/manifest.json` |

Nav order is now Workflows / Node packs / Stream packs / Capabilities / GPU
reuse / Build & release / Deployment / OpenAI / API reference, matching the
spec. Sections renumbered 01–09.

### Deviations from the spec

- **Capabilities grid shows only the five index entries.** The spec lists
  outcomes like "music, live voice" and a kind badge per card, but the
  catalog's five batch App IDs (text-to-image, image-edit, transcription,
  music, image-to-3d) and the voice agent have **no `pipelines/index.yaml`
  entry and no published VRAM figure** anywhere on this branch. Per the hard
  constraint "no card without a real index entry" and "no invented content",
  they are not rendered as cards; `docs/capability-platform.md` names them in
  the section copy instead. The `.badge-capability` token is still defined and
  ready for when Phase 2 adds `kind: capability` index entries (the
  forward-looking check assertion in §2 will start biting then).
- **Hub-spoke "core as applicable per docs":** the spec's seven-spoke list
  names six packs "plus core as applicable". The inventory §3 table lists
  exactly seven rows (core hub + six spokes), so the diagram renders all
  seven as spokes on the ring, with the hub node drawn on top carrying the
  same core content. This keeps the count at seven and matches the table.
- **OpenAI mapping is static markup, not generated.** The request shapes are
  fixed by the shipped schemas, so they live in `index.html` rather than
  `ecosystem.js`; the check asserts the mapping is non-empty at both widths.

### Verification evidence

- `uv run --no-project --python 3.12 --with playwright --with pyyaml python
  scripts/check_developer_hub.py` — **exit 0, "Developer hub checks
  passed"**, at 390px and 1440px. The extended assertions cover: hub-spoke
  SVG present with ≥7 spoke nodes and a hub; capabilities grid ≥1 card with
  a VRAM meter, each card's VRAM matching `pipelines/index.yaml`; timeline
  ≥3 blocks and a rule panel; OpenAI mapping arrows and runners non-empty;
  cold/warm timeline present and driven by the state line; control-path rows
  matching the shipped schema count. All prior assertions (VRAM-vs-index,
  bundle ZIP, digest/served, route inspection, forward-looking
  kind:capability) still pass; the `#cards article` scoping is intact.
- Screenshots at 1440px and 390px into `/tmp/showcase-{top,capabilities,
  gpu-reuse,streampacks,openai,packs,api}-{1440,390}.png`: no horizontal
  overflow at either width, no page errors.
- State cycle re-verified programmatically (FLUX→Cold, SD Turbo→Busy, End
  session→Session, FLUX→Warm, End session→Session, SD Turbo→Evict): all six
  steps assert the expected `#state` prefix and drive `#cw-bar`.
- Geometry spot check: no SVG element outside the viewBox, no spoke label
  wider than its circle, all local links resolve, timeline rule panel and
  spoke focus/detail interaction work.
- No build tooling or frameworks introduced; the site is still plain
  HTML/JS served from `website/` alone. No git commits, pushes, PRs or
  deployments. No private infrastructure details in the diff.

### Deferred

- Catalog capability cards (text-to-image, image-edit, transcription, music,
  image-to-3d, live voice) await `kind: capability` index entries with
  published VRAM figures; the check's forward-looking assertion will enforce
  them when they land.
- The hub-spoke diagram is a static SVG with hover/focus reveal; a fully
  animated transition between spokes is out of scope for this pass.
