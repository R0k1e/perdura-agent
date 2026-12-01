import { element, get } from "/dashboard/plugin-ui/blocks.js";

const app = document.querySelector(".list-page");
const content = get("content");
const items = get("items");
const status = get("status");
const error = get("error");
const retry = get("retry");
const buttons = [...get("actions").querySelectorAll("[data-port]"), retry];
const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
let busy = false;

function externalUrl(value) {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    if (["https:", "http:"].includes(url.protocol) && url.origin !== location.origin) {
      return url.href;
    }
  } catch {
    // The row can still show its title if the supplied URL is invalid.
  }
  return null;
}

function row(item) {
  if (typeof item?.title !== "string" || !item.title.trim()) {
    throw new Error("Each list item needs a title.");
  }
  const heading = element("h2", item.title);
  const url = externalUrl(item.url);
  if (url) {
    const link = element("a", item.title);
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    heading.replaceChildren(link);
  }
  const body = element("div", "", "grow");
  body.append(heading);
  const facts = item.details ?? [];
  if (!Array.isArray(facts) || facts.some((fact) => typeof fact !== "string")) {
    throw new Error("List item details must be text.");
  }
  if (facts.length) {
    const details = element("div", "", "list-details");
    details.append(...facts.map((fact) => element("span", fact)));
    body.append(details);
  }
  const li = document.createElement("li");
  li.append(body);
  return li;
}

function render(result) {
  if (!Array.isArray(result?.items)) {
    throw new Error("The App command must return a list of items.");
  }
  const timestamp = result.updated_at;
  const date = new Date(timestamp);
  if (timestamp !== null && (typeof timestamp !== "string" || !Number.isFinite(date.getTime()))) {
    throw new Error("The App command must return a valid update time or null.");
  }
  const rows = result.items.map(row);
  const time = get("updated-at");
  time.dateTime = timestamp ?? "";
  time.textContent = timestamp === null ? "" : dateTime.format(date);
  get("updated").hidden = timestamp === null;
  get("never-updated").hidden = timestamp !== null;
  items.replaceChildren(...rows);
  items.hidden = rows.length === 0;
  get("empty").hidden = rows.length > 0;
  content.hidden = false;
}

async function run(port, runningMessage) {
  if (busy) return;
  busy = true;
  for (const button of buttons) button.setAttribute("aria-disabled", "true");
  content.setAttribute("aria-busy", "true");
  error.textContent = "";
  status.textContent = runningMessage;
  try {
    render(await window.perdura.plugin.call(port, {}));
    retry.hidden = true;
  } catch (problem) {
    error.textContent = problem.message;
    retry.hidden = !content.hidden;
  } finally {
    status.textContent = "";
    content.removeAttribute("aria-busy");
    for (const button of buttons) button.removeAttribute("aria-disabled");
    busy = false;
  }
}

for (const button of buttons) {
  button.addEventListener("click", () => run(
    button.dataset.port ?? app.dataset.port,
    button === retry ? "Loading…" : `Running ${button.textContent}…`,
  ));
}
await run(app.dataset.port, "Loading…");
