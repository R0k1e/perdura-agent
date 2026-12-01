const form = document.querySelector("form");
const request = document.querySelector("#request");
const result = document.querySelector("pre");
const buttons = form.querySelectorAll("button");

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!event.submitter || [...buttons].some((button) => button.disabled)) return;
  for (const button of buttons) button.disabled = true;
  result.textContent = "";
  try {
    const response = await window.perdura.plugin.call(event.submitter.value, JSON.parse(request.value));
    result.textContent = JSON.stringify(response, null, 2);
  } catch (problem) {
    result.textContent = problem.message;
  } finally {
    for (const button of buttons) button.disabled = false;
  }
});

for (const button of buttons) button.disabled = false;
