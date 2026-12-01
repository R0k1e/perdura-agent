import { get, openApp } from "/dashboard/plugin-ui/blocks.js";

const units = {
  mi: ["Miles", 1609.344],
  km: ["Kilometers", 1000],
  m: ["Meters", 1],
  ft: ["Feet", 0.3048],
};

await customElements.whenDefined("wa-select");
await customElements.whenDefined("wa-input");
await customElements.whenDefined("wa-option");
await openApp(async (data, save) => {
  const amount = get("amount");
  const from = get("from-unit");
  const to = get("to-unit");
  const result = get("result");
  const copy = get("copy");

  for (const select of [from, to]) {
    for (const [value, [label]] of Object.entries(units)) {
      const option = document.createElement("wa-option");
      option.setAttribute("value", value);
      option.textContent = label;
      select.append(option);
    }
  }
  await Promise.all([from.updateComplete, to.updateComplete]);
  amount.value = data.amount;
  from.value = data.from;
  to.value = data.to;

  function convert() {
    const input = amount.value.trim();
    const factor = units[from.value][1] / units[to.value][1];
    const value = Number(input) * factor;
    const valid = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(input) && Number.isFinite(value);
    const state = input === "" ? "empty" : valid ? "valid" : "error";
    result.dataset.state = state;
    result.value = {
      empty: "Enter a value to convert",
      error: "Enter a valid number",
      valid: `${Number(value.toPrecision(10))} ${to.value}`,
    }[state];
    get("source-value").textContent = valid ? `${input} ${from.value}` : "";
    amount.toggleAttribute("data-invalid", state === "error");
    copy.hidden = !valid;
  }

  function update() {
    convert();
    Object.assign(data, { amount: amount.value, from: from.value, to: to.value });
    void save();
  }
  amount.addEventListener("input", convert);
  amount.addEventListener("change", update);
  from.addEventListener("change", update);
  to.addEventListener("change", update);
  get("swap").addEventListener("click", () => {
    [from.value, to.value] = [to.value, from.value];
    update();
  });
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(result.value);
    } catch {
      const range = document.createRange();
      range.selectNodeContents(result);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
    }
  });
  convert();
});
