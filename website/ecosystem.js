// Ecosystem content, grounded in the repository docs. Each entry states where
// its facts come from; nothing here is invented. Uses hub.js's globals: get,
// revision, repo, tree (the pinned commit every asset resolves against).
const blob = repo + "/blob/" + revision + "/";

// docs/stream-pack-inventory.md §2 — dependency conflicts that decide the split.
const conflicts = [
  ["protobuf", "StreamDiffusion @233f866 and the livepeer gateway need protobuf ≥6.31.1; the segmentation fork pins 4.25.6. MediaPipe segmentation can't share an interpreter with StreamDiffusion."],
  ["transformers", "PR #47 already found that chat (≥5.2) and media (4.57) can't resolve together."],
  ["diffusers", "FLUX.2 Klein needs upstream ≥0.39; ComfyUI-StreamDiffusion's requirements name a diffusers fork. The live image currently runs both on upstream 0.39."],
  ["Load path", "ComfyUI imports every custom node into one process, so these conflicts mean separate interpreters (env_group), not separate folders."]
];
get("conflicts").replaceChildren();
for (const [name, text] of conflicts) {
  const row = document.createElement("article");
  row.innerHTML = `<small>${name}</small><p>${text}</p>`;
  get("conflicts").append(row);
}

// docs/stream-pack-inventory.md §3 — the proposed packs (hub and spoke).
// env_group: each group spawns its pipeline under its own interpreter
// ($COMFYSTREAM_ENV_ROOT/<group>/bin/python); "any (light)" needs none.
const packs = [
  ["stream-pack core", "hub", "Load/Save tensor I/O, manifest schema, pipeline index, capability catalog", "any (light)", "Stream-Pack PR #47 stream_pack package"],
  ["stream-pack media", "spoke", "FaceMesh, FeatureBank, SuperResolution, video tools", "media", "Stream-Pack extra media"],
  ["stream-pack speech", "spoke", "AudioTranscription, SRT", "speech", "Stream-Pack extra language"],
  ["stream-sampler", "spoke", "StreamBatchSampler / StreamScheduler / StreamFrameBuffer + RCFG, revived from the fix/rcfg-* branches", "sd-native", "new spoke, or a Stream-Pack extra once rebased on main"],
  ["streamdiffusion-trt", "spoke", "ComfyUI-StreamDiffusion fork", "streamdiffusion", "muxionlabs/ComfyUI-StreamDiffusion"],
  ["flux", "spoke", "FluxKleinStream", "flux", "Stream-Pack legacy today; spoke candidate"],
  ["segmentation", "spoke", "MediaPipe ImageSegmentation (protobuf 4.x)", "mediapipe-legacy", "the fork, until mediapipe supports protobuf ≥6"]
];
get("pack-cards").replaceChildren();
for (const [name, role, contents, env, home] of packs) {
  const card = document.createElement("article");
  card.innerHTML = `<small>${role.toUpperCase()} · ENV GROUP ${env}</small><h3>${name}</h3><p>${contents}.</p>
    <div><small>Home: ${home}</small></div>`;
  get("pack-cards").append(card);
}

// docs/developer-release.md — R1–R8 in order, with acceptance criteria.
const releases = [
  ["R1", "Review stack #40 → #41 → #42 → #39.", "Install on a clean host; run the realtime, live-runner, FFmpeg-tools, capability-client and catalog-runner tests; busy state survives competing sessions; FFmpeg produces a playable fixture."],
  ["R2", "Review #39 → #43.", "Single GPU run A, A, B, A; record load times and memory; confirm warm reuse, idle eviction and clean reload; a failed model recovers capacity and returns a server error."],
  ["R3", "Review #39 → #44 → #45.", "Run the pipeline tests and rebuild each manifest in isolation; reject changed asset digests and unsupported GPU profiles."],
  ["R4", "Review #45 → #46 → #47 → #48.", "Run the voice-agent, OpenAI-SDK and OpenAPI tests; verify cancellation and playback IDs across two replies."],
  ["R5", "Review #43 and #48 → #49.", "Run the catalog and voice deployment tests; validate generated documents with the OpenAPI workflow; check each advertised URL against the exact release digest."],
  ["R6", "Review #49 → the developer-hub branch.", "Run the browser check; verify graph links on staging, then serve the site over HTTPS."],
  ["R7", "After R3, parallel with R4.", "Review scope-batch audio-only and workspace changes first; extract reusable input handling to Stream Pack with fixtures, publish a revision, then refresh runtime pins, locks and affected manifests together; require parity with existing graphs."],
  ["R8", "After R5 and gateway support.", "Desktop node and paid canary."]
];
get("releases").replaceChildren();
for (const [task, order, acceptance] of releases) {
  const card = document.createElement("article");
  card.innerHTML = `<small>${task}</small><p>${order} ${acceptance}</p>`;
  get("releases").append(card);
}
// The pinned revision is the one hub.js pins; show it and link the doc.
get("pinned").textContent = revision;

// ── Showcase demos ──────────────────────────────────────────────────────
// Rendered from the same data tables above plus the repo's own docs; every
// fact traces to a named source. Uses the token classes defined in
// index.html's <style>; no colors are hardcoded here.

// 1. Hub-and-spoke SVG (docs/stream-pack-inventory.md §2–3). The hub node
// carries the shared core; seven spokes sit on a ring, each labeled with its
// env_group. Hover/focus a spoke to reveal its dependency stack and why it
// cannot share the hub interpreter; the four dependency conflicts render as
// .chip-conflict callouts on the spokes they affect.
const hubSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
hubSvg.setAttribute("id", "hub-svg");
hubSvg.setAttribute("viewBox", "0 0 920 640");
hubSvg.setAttribute("role", "group");
hubSvg.setAttribute("aria-label", "Hub-and-spoke diagram: the stream-pack core hub with seven dependency-isolated spokes");
const SVG_NS = "http://www.w3.org/2000/svg";
function svgEl(name, attrs, text) {
  const el = document.createElementNS(SVG_NS, name);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (text !== undefined) el.textContent = text;
  return el;
}
// Wrap text into <tspan> lines (SVG text does not wrap on its own). The
// parent <text> carries the first line's baseline; each tspan steps down by
// dy. x is absolute per line so text-anchor:middle centers every line.
function svgLines(attrs, lines, x, y, dy) {
  const t = svgEl("text", Object.assign({ x: x, y: y }, attrs));
  lines.forEach((line, i) => {
    const s = svgEl("tspan", { x: x, dy: i === 0 ? 0 : dy }, line);
    t.append(s);
  });
  return t;
}
// Seven spokes around the hub, per docs/stream-pack-inventory.md §3. Each
// entry is an object: name, env_group, contents (display lines), why (the
// reason it cannot share the hub interpreter), and conflicts (the
// .chip-conflict callout texts shown on hover/focus; empty when none).
const spokeData = [
  { name: "media", env: "media",
    contents: ["FaceMesh, FeatureBank,", "SuperResolution, video tools"],
    why: "One global requirements.txt: mediapipe, opencv-contrib, faster-whisper, diffusers. Shares the hub's light interpreter; the chat extra (transformers ≥5.2) cannot resolve with media (4.57) — PR #47.",
    conflicts: ["transformers ≥5.2 vs media 4.57"] },
  { name: "speech", env: "speech",
    contents: ["AudioTranscription, SRT"],
    why: "faster-whisper stack, its own extras lock. Separate interpreter from the media stack.",
    conflicts: [] },
  { name: "stream-sampler", env: "sd-native",
    contents: ["StreamBatchSampler / StreamScheduler /", "StreamFrameBuffer + RCFG"],
    why: "torch-only sampler nodes, revived from the fix/rcfg-* branches; no TensorRT build.",
    conflicts: [] },
  { name: "streamdiffusion-trt", env: "streamdiffusion",
    contents: ["ComfyUI-StreamDiffusion fork"],
    why: "StreamDiffusion @233f866 needs protobuf ≥6.31.1 and a diffusers fork; segmentation pins 4.25.6 and FLUX needs upstream ≥0.39.",
    conflicts: ["protobuf ≥6.31.1 vs 4.25.6", "diffusers ≥0.39 vs fork"] },
  { name: "flux", env: "flux",
    contents: ["FluxKleinStream"],
    why: "FLUX.2 Klein needs upstream diffusers ≥0.39; StreamDiffusion's requirements name a fork. The live image runs both on upstream 0.39.",
    conflicts: ["diffusers ≥0.39 vs fork"] },
  { name: "segmentation", env: "mediapipe-legacy",
    contents: ["MediaPipe ImageSegmentation"],
    why: "The fork pins protobuf==4.25.6; it cannot share an interpreter with StreamDiffusion (protobuf ≥6.31.1).",
    conflicts: ["protobuf 4.25.6 vs ≥6.31.1"] },
  { name: "core", env: "any (light)",
    contents: ["Load/Save tensor I/O, manifest schema,", "pipeline index, capability catalog"],
    why: "The hub itself: the shared core every spoke imports. Light enough to need no dedicated interpreter.",
    conflicts: [] }
];
const CX = 460, CY = 300, R = 205;
// Spokes first (under the hub), then the hub on top.
spokeData.forEach(({ name, env, contents, why, conflicts: chips }, i) => {
  const angle = (-90 + i * (360 / 7)) * Math.PI / 180;
  const x = CX + R * Math.cos(angle), y = CY + R * Math.sin(angle);
  const g = svgEl("g", { class: "spoke-node", tabindex: "0", "data-spoke": name,
    "aria-label": name + " — env group " + env + ". " + why });
  g.append(svgEl("line", { class: "spoke-line", x1: CX, y1: CY, x2: x, y2: y }));
  g.append(svgEl("circle", { class: "spoke-circle", cx: x, cy: y, r: 62 }));
  // Long names wrap at hyphens so they stay inside the circle.
  const nameLines = name.length > 13 && name.includes("-") ? name.split("-") : [name];
  const labelY = nameLines.length > 1 ? y - 16 : y - 6;
  nameLines.forEach((line, j) => {
    g.append(svgEl("text", { class: "spoke-label", x: x, y: labelY + j * 16 }, line));
  });
  g.append(svgEl("text", { class: "spoke-env", x: x, y: y + (nameLines.length > 1 ? 18 : 14) }, env));
  // Conflict callouts: stacked under the node, revealed on hover/focus.
  chips.forEach((conflict, j) => {
    const cy = y + 58 + j * 24;
    const chip = svgEl("g", { class: "conflict-chip" });
    chip.append(svgEl("rect", { x: x - 92, y: cy - 12, width: 184, height: 20, rx: 10 }));
    chip.append(svgEl("text", { x: x, y: cy + 2 }, conflict));
    g.append(chip);
  });
  // Detail panel: one shared line below the ring, revealed on hover/focus.
  // The parent <text> carries the first baseline; tspans step down by dy.
  const detail = svgEl("text", { class: "spoke-detail", x: 460, y: 590, "text-anchor": "middle", "data-spoke": name });
  detail.append(svgEl("tspan", { x: 460, dy: 0 }, name + " (" + env + ") — " + contents.join(" ")));
  detail.append(svgEl("tspan", { x: 460, dy: 18 }, why));
  detail.style.display = "none";
  hubSvg.append(detail);
  hubSvg.append(g);
});
// Hub node on top: the shared core.
const hub = svgEl("g", { class: "hub-node" });
hub.append(svgEl("circle", { class: "hub-core", cx: CX, cy: CY, r: 76 }));
hub.append(svgEl("text", { class: "hub-label", x: CX, y: CY - 16 }, "stream-pack core"));
hub.append(svgLines({ class: "hub-sub" },
  ["tensor I/O · manifest schema", "pipeline index · capability catalog"], CX, CY + 6, 16));
hubSvg.append(hub);
// Copy angle, grounded in docs/stream-pack-inventory.md §2.
hubSvg.append(svgEl("text", { class: "hub-sub", x: 460, y: 628, "text-anchor": "middle" },
  "conflicts force separate interpreters, not folders — hover or focus a spoke"));
get("hub-diagram").replaceChildren(hubSvg);
// Reveal the hovered/focused spoke's detail line and conflict chips; hide
// the previous one. Keyboard focus gets the same treatment.
for (const g of hubSvg.querySelectorAll(".spoke-node")) {
  const show = () => {
    hubSvg.querySelectorAll(".spoke-detail").forEach(d => { d.style.display = "none"; });
    hubSvg.querySelectorAll(".spoke-node").forEach(n => n.classList.remove("active"));
    const d = hubSvg.querySelector('.spoke-detail[data-spoke="' + g.dataset.spoke + '"]');
    if (d) { d.style.display = ""; g.classList.add("active"); }
  };
  const hide = () => {
    const d = hubSvg.querySelector('.spoke-detail[data-spoke="' + g.dataset.spoke + '"]');
    if (d) d.style.display = "none";
    g.classList.remove("active");
  };
  g.addEventListener("mouseenter", show);
  g.addEventListener("focus", show);
  g.addEventListener("mouseleave", hide);
  g.addEventListener("blur", hide);
}

// 2. Capabilities grid — one card per pipelines/index.yaml entry. The page
// cannot fetch the index at runtime (the site is served from website/ alone),
// so the entries are embedded here, mirroring how hub.js embeds the flow
// cards; scripts/check_developer_hub.py re-derives them from the index and
// fails if the two drift. VRAM figures come from the index's min_vram_mb.
// Only the five index entries get cards: the catalog's five batch App IDs
// (text-to-image, image-edit, transcription, music, image-to-3d) and the
// voice agent are served by their runners but have no index entry and no
// published VRAM figure, so per "no card without a real index entry" they
// are not rendered here. docs/capability-platform.md names them.
const capEntries = [
  { id: "flux.flux-klein", kind: "realtime", outcome: "FLUX.2 Klein 4B camera restyle with prompt/camera feedback blend", vram: 17000, env: "flux" },
  { id: "sd15.depth-face-trt", kind: "realtime", outcome: "SD1.5 DMD TensorRT restyle with depth + face ControlNets and feature bank", vram: 8000, env: "sd15" },
  { id: "streamdiffusion.sd-turbo", kind: "realtime", outcome: "SD-Turbo light restyle (prompt only)", vram: 5000, env: "streamdiffusion" },
  { id: "streamdiffusion.sd-turbo-controlnet", kind: "realtime", outcome: "SD-Turbo restyle with live depth / soft-edge / color ControlNets", vram: 10000, env: "streamdiffusion" },
  { id: "streamdiffusion.sdxl-turbo", kind: "realtime", outcome: "SDXL-Turbo restyle at 512x512 (dynamic engines serve 384-1024)", vram: 14000, env: "streamdiffusion" }
];
const CEILING = 24000; // 24 GiB planning ceiling for the meter scale.
get("cap-cards").replaceChildren();
for (const e of capEntries) {
  const card = document.createElement("article");
  const pct = Math.round(e.vram / CEILING * 100);
  card.innerHTML = `<div class="cap-head"><small class="cap-id">${e.id}</small>
    <span class="cap-badge ${e.kind === "realtime" ? "badge-realtime" : "badge-capability"}">${e.kind}</span></div>
    <h3>${e.outcome}</h3>
    <div class="vram-row"><div class="meter" role="img" aria-label="Minimum VRAM ${e.vram} megabytes"><div class="meter-fill" style="width:${pct}%"></div></div>
    <small>${e.vram} MB</small></div>
    <div><small>env_group ${e.env}</small></div>`;
  get("cap-cards").append(card);
}

// 3. GPU reuse timeline (docs/capability-platform.md). One GPU row: model A
// resident → evicted by B → A returns warm. Clicking a block shows the
// residency rule that placed it there.
const tlBlocks = [
  ["A", "tl-resident", "Model A resident", "A worker is evicted when the model changes or another container requests its shared capacity. Successful workers otherwise retain their model weights."],
  ["B", "tl-evicted", "A evicted by B", "Switching capabilities replaces the worker in the single residency slot. Active requests are never evicted by capacity demand."],
  ["A′", "tl-warm", "A returns warm", "Competing containers using the same capacity file publish locked waiter files on its shared volume; an idle owner joins its worker before releasing the slot."],
  ["C", "tl-reclaiming", "C reclaiming", "The live runner joins the same protocol when its realtime.yaml lists the GPU under capacity.shared_locks. Batch demand evicts idle pipelines, which respawn cold."]
];
get("tl-blocks").replaceChildren();
for (const [label, cls, title, rule] of tlBlocks) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "tl-block " + cls;
  b.textContent = label + " · " + title;
  b.setAttribute("aria-label", title + " — show the residency rule");
  b.addEventListener("click", () => {
    get("tl-rule").innerHTML = "<p><strong>" + title + ".</strong> " + rule + "</p>";
  });
  get("tl-blocks").append(b);
}

// 4. Cold vs warm — the hero simulator keeps its single-slot semantics and
// button script (hub.js); this renders the state as a timeline visual:
// cold-load (weights loading, first request waits) vs warm reuse (instant),
// using the .bar-cold-warm gradient and the data-state dots. hub.js only
// sets data-state on #state-line; this observes it. Reduced motion is
// honored by the token system's @media block (instant state swaps).
const coldWarm = document.createElement("div");
coldWarm.id = "cw-timeline";
coldWarm.setAttribute("aria-hidden", "true");
coldWarm.innerHTML =
  '<div class="cw-track"><div id="cw-bar" class="bar-cold-warm"></div></div>' +
  '<div class="cw-legend"><span><i class="cw-cold"></i>cold-load · weights loading, first request waits</span>' +
  '<span><i class="cw-warm"></i>warm · every request after reuses it</span></div>';
get("gpu").before(coldWarm);
// Mirror the hero state onto the timeline: cold-load grows the bar through
// the busy→cold gradient; warm fills it with the accent; evict drains it.
const cwBar = get("cw-bar");
const cwStates = {
  cold: { width: "35%", cls: "bar-cold-warm" },
  warm: { width: "100%", cls: "bar-cold-warm" },
  busy: { width: "70%", cls: "bar-cold-warm" },
  evict: { width: "0%", cls: "bar-cold-warm" }
};
function syncColdWarm() {
  const state = get("state-line").dataset.state;
  const s = cwStates[state] || cwStates.cold;
  cwBar.style.width = s.width;
  cwBar.className = s.cls;
}
new MutationObserver(syncColdWarm).observe(get("state-line"), { attributes: true, attributeFilter: ["data-state"] });
syncColdWarm();

// 5. Custom pipelines — the #packs section becomes a numbered build
// walkthrough (docs/pipelines.md). Each step carries a .step-chip number
// and links the real artifact it produces. Kept in sync with the section's
// existing copy.
const steps = [
  ["Pick a workflow graph", "Start from a ComfyUI API graph under workflows/comfystream/ — the FFmpeg graphs cover batch and live examples.", tree + "workflows/comfystream/", "graph JSON"],
  ["Bind graph inputs to named parameters", "Route a param to the prompt node's input of the same name via param_inputs (e.g. prompt → \"5.text\" for CLIPTextEncode graphs).", tree + "pipelines/sd15/depth-face-trt/pipeline.yaml", "param_inputs"],
  ["Pin model assets by revision and sha256", "Every model entry names url, paths and a SHA256 hash; the loader rejects unquoted hashes and revisions.", tree + "pipelines/sd15/depth-face-trt/pipeline.yaml", "pinned models"],
  ["Declare memory requirements in the manifest", "x-comfystream.requirements carries min_vram_mb and min_compute_capability; comfystream-fit packs pipelines against them.", tree + "pipelines/sd15/depth-face-trt/pipeline.yaml", "requirements"],
  ["Package with scripts/build_workflow_bundles.py", "The script packages each manifest from pipelines/index.yaml into the ZIPs you download — the API graph plus its manifest, unchanged.", "downloads/sd-turbo.zip", "bundle ZIP"]
];
const packList = document.createElement("ol");
steps.forEach(([title, body, href, artifact], i) => {
  const li = document.createElement("li");
  li.innerHTML = `<span class="step-chip" aria-hidden="true">${i + 1}</span><h3>${title}</h3><p>${body}</p>
    <a class="artifact-link" href="${href}">${artifact} ↗</a>`;
  packList.append(li);
});
get("packs").querySelector("p").after(packList);

// 6. OpenAI-format mapping — rendered statically in index.html (the request
// shapes are verified against website/schemas/*.openapi.json and routes.js);
// nothing to generate here. The .arrow-map arrows and runner cards live in
// the section markup.

// 7. OpenAPI schema functionality — the #api section gains a control-path
// row per app: the same-domain control path, the sha256 digest prefix from
// schemas/manifest.json, and the note that the runner serves the document
// itself. The download link and manifest link are kept from the existing UI.
const ctlApps = [
  ["ace-music", "/catalog/ace-music/openapi.json", "d10ddd1e"],
  ["birefnet", "/catalog/birefnet/openapi.json", "17ef643f"],
  ["flux-image", "/catalog/flux-image/openapi.json", "a9955eb3"],
  ["triposr", "/catalog/triposr/openapi.json", "291867bb"],
  ["voice-agent", "/openapi.json", "a10929af"],
  ["whisper", "/catalog/whisper/openapi.json", "5c4fd55f"]
];
const ctlWrap = document.createElement("div");
ctlWrap.id = "ctl-paths";
for (const [app, path, digest] of ctlApps) {
  const row = document.createElement("div");
  row.className = "ctl-row";
  row.innerHTML = `<small>${app}</small><code class="control-path">${path}</code>
    <span class="digest digest-match" title="sha256 ${digest}…">sha256 ${digest}…</span>`;
  ctlWrap.append(row);
}
get("served").before(ctlWrap);