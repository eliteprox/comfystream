const get = id => document.getElementById(id);
const revision = "b372d09b51d3ee19cac45a021eac40464fe0dcfc";
const repo = "https://github.com/eliteprox/comfystream";
const tree = repo + "/tree/" + revision + "/";
get("policy").href = tree + "configs/realtime.yaml";
get("contract").href = tree + "contracts/pipeline-manifest.schema.json";
get("ffmpeg").href = tree + "workflows/comfystream/ffmpeg";

let resident = null, active = false;
// The hero state line carries a status dot per state; hub.js only sets the
// data-state attribute, the dot colors live in the CSS tokens.
function setState(state) { get("state-line").dataset.state = state; }
function start(name) {
  if (active) {
    setState("busy");
    get("state").textContent = "Busy. End the current session before requesting this slot.";
    return;
  }
  get("state").textContent = resident === name ? "Warm start. Reuse the loaded worker."
    : resident ? "Evict idle " + resident + " and cold-load " + name + "."
    : "Cold start. Load weights on the first request.";
  setState(resident === name ? "warm" : resident ? "evict" : "cold");
  resident = name;
  active = true;
  get("model").textContent = name + " · streaming";
  get("load").style.width = "100%";
}
function finish() {
  if (!active) return;
  active = false;
  setState("warm");
  get("model").textContent = resident + " · warm";
  get("state").textContent = "Session ended. Weights remain resident and the slot can be reclaimed.";
}

const flows = [
  ["SD Turbo",5000,"Fast camera restyling","streamdiffusion/sd-turbo","sd-turbo-streamdiffusion-trt-api.json"],
  ["SD 1.5 · Depth + Face",8000,"Guide a TensorRT restyle with depth and facial structure","sd15/depth-face-trt"],
  ["SD Turbo · ControlNet",10000,"Guide the generated frames with a control signal","streamdiffusion/sd-turbo-controlnet","sd-turbo-controlnet-streamdiffusion-trt-api.json"],
  ["SDXL Turbo",14000,"Run a larger StreamDiffusion graph","streamdiffusion/sdxl-turbo"],
  ["FLUX.2 Klein",17000,"Blend camera feedback with a text prompt","flux/flux-klein","flux-klein-api.json"]
];
function render() {
  get("cards").replaceChildren();
  for (const [name,mb,description,folder,file] of flows) {
    if (mb > Number(get("memory").value)) continue;
    const path = "pipelines/" + folder + "/";
    const graph = file ? "workflows/comfystream/" + file : path + "workflow-api.json";
    const card = document.createElement("article");
    card.innerHTML = `<small>MIN · ${mb} MB VRAM</small><h3>${name}</h3><p>${description}.</p>
      <div><a download href="downloads/${folder.split("/").pop()}.zip">Bundle ↓</a><a href="https://raw.githubusercontent.com/eliteprox/comfystream/${revision}/${graph}">Graph JSON</a>
      <a href="${tree}${path}pipeline.yaml">Manifest ↗</a></div>`;
    get("cards").append(card);
  }
}
get("memory").onchange = render;
render();
for (const name of Object.keys(routes)) get("app").add(new Option(name,name));
// Each runner serves its own document on its own domain, at this control path.
// The site ships the exact bytes; schemas/manifest.json records the digests.
const controlPaths = {
  "ace-music": "/catalog/ace-music/openapi.json",
  "birefnet": "/catalog/birefnet/openapi.json",
  "flux-image": "/catalog/flux-image/openapi.json",
  "triposr": "/catalog/triposr/openapi.json",
  "voice-agent": "/openapi.json",
  "whisper": "/catalog/whisper/openapi.json",
};
function inspect() {
  const name = Object.keys(routes)[get("app").selectedIndex];
  if (!name) return;
  get("paths").textContent = routes[name].join("\n");
  get("schema").href = "schemas/" + name + ".openapi.json";
  get("served").textContent = "Served by the runner at " + controlPaths[name] + " (free control-plane GET, same domain as the capability).";
}
get("app").onchange = inspect;
inspect();
