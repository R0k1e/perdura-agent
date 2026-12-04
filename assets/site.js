// Main results, from the paper's Table 1: score (%) and cost per run ($), means of three runs.
const HARNESSES = ["Claude Code", "Codex", "Hermes", "OpenClaw", "Perdura"];
const RESULTS = {
  terra: [
    ["WildClaw", 60, [63.60, 66.74, 67.11, 62.06, 63.98], [17.03, 13.57, 16.12, 25.60, 11.33]],
    ["ToolMaze", 400, [32.25, 29.25, 43.50, 24.75, 44.00], [20.10, 24.87, 21.46, 33.11, 21.70]],
    ["BEAM", 400, [34.15, 30.25, 31.62, 38.32, 39.73], [44.56, 10.45, 34.70, 38.01, 14.62]],
    ["SentinelBench", 100, [80.00, 82.33, 70.33, 67.67, 76.33], [40.39, 28.87, 15.54, 45.19, 17.26]],
  ],
  glm: [
    ["WildClaw", 60, [47.21, 43.86, 51.26, 53.78, 55.34], [2.52, 3.91, 1.93, 4.30, 1.65]],
    ["ToolMaze", 400, [37.50, 31.75, 41.08, 37.83, 49.17], [1.67, 1.37, 1.69, 2.77, 1.62]],
    ["BEAM", 400, [49.29, 34.43, 39.22, 47.05, 48.73], [3.27, 3.63, 2.19, 3.77, 3.63]],
    ["SentinelBench", 100, [67.00, 41.33, 60.67, 67.33, 65.33], [3.91, 3.92, 1.41, 5.74, 2.41]],
  ],
};

const table = document.getElementById("main-table");
const ours = HARNESSES.length - 1;
const cell = (value, best, i) => `<td class="${[best ? "best" : "", i === ours ? "us" : ""].join(" ").trim()}">${value.toFixed(2)}</td>`;

function render(model) {
  const rows = RESULTS[model];
  const head = `<thead><tr><th>${table.dataset.benchmark}</th>` + HARNESSES.map((h, i) => `<th class="${i === ours ? "us" : ""}">${h}</th>`).join("") + "</tr></thead>";
  const body = rows.map(([name, tasks, scores]) => {
    const top = Math.max(...scores);
    return `<tr><td>${name} <span class="n-tasks">${tasks}</span></td>` + scores.map((s, i) => cell(s, s === top, i)).join("") + "</tr>";
  }).join("");
  const totals = HARNESSES.map((_, i) => rows.reduce((sum, row) => sum + row[3][i], 0));
  const low = Math.min(...totals);
  const total = `<tr class="total"><td>${table.dataset.total}</td>` + totals.map((t, i) => cell(t, Math.abs(t - low) < 1e-9, i)).join("") + "</tr>";
  table.innerHTML = head + "<tbody>" + body + total + "</tbody>";
}

if (table) {
  document.querySelectorAll(".tabs button").forEach(button => button.addEventListener("click", () => {
    document.querySelectorAll(".tabs button").forEach(b => b.setAttribute("aria-pressed", String(b === button)));
    render(button.dataset.model);
  }));
  render("terra");
}

document.querySelectorAll(".copy").forEach(button => button.addEventListener("click", async () => {
  const label = button.textContent;
  try {
    await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent);
    button.textContent = button.dataset.done;
  } catch {
    button.textContent = "⌘C";
  }
  setTimeout(() => { button.textContent = label; }, 1600);
}));

const topBar = document.getElementById("top");
addEventListener("scroll", () => topBar.classList.toggle("scrolled", scrollY > 8), { passive: true });
