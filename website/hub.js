const get = id => document.getElementById(id);
const revision = "b372d09b51d3ee19cac45a021eac40464fe0dcfc";
const repo = "https://github.com/eliteprox/comfystream";
const tree = repo + "/tree/" + revision + "/";
get("release").href = repo + "/releases/tag/openapi-" + revision;
get("policy").href = tree + "configs/realtime.yaml";
get("contract").href = tree + "contracts/pipeline-manifest.schema.json";
get("ffmpeg").href = tree + "workflows/comfystream/ffmpeg";

let resident = null, active = false;
function start(name) {
  if (active) {
    get("state").textContent = "Busy. End the current session before requesting this slot.";
    return;
  }
  get("state").textContent = resident === name ? "Warm start. Reuse the loaded worker."
    : resident ? "Evict idle " + resident + " and cold-load " + name + "."
    : "Cold start. Load weights on the first request.";
  resident = name;
  active = true;
  get("model").textContent = name + " · streaming";
  get("load").style.width = "100%";
}
function finish() {
  if (!active) return;
  active = false;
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
function inspect() {
  const name = Object.keys(routes)[get("app").selectedIndex];
  if (!name) return;
  get("paths").textContent = routes[name].join("\n");
  get("schema").href = "schemas/" + name + ".openapi.json";
}
get("app").onchange = inspect;
inspect();
