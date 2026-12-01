import { bindDrawer, bindSortable, element, get, grip, openApp } from "/dashboard/plugin-ui/blocks.js";

function scheduleRow({ title, time }) {
  const row = element("li", "");
  row.append(element("time", time), element("span", title, "grow"));
  return row;
}

await customElements.whenDefined("wa-button");
await openApp((data, save) => {
  const list = get("todos");
  const section = list.closest("section");
  const undo = get("undo");
  let deleted;

  function updateNext() {
    get("next").textContent = data.next?.title ?? "Today’s priority is complete";
    get("description").textContent = data.next?.description ?? "";
    get("complete").hidden = !data.next;
  }

  function updateTodos() {
    list.replaceChildren(...data.todos.map((item) => {
      const row = element("li", "");
      row.dataset.id = item.id;
      const remove = element("wa-button", "Remove", "app-delete");
      remove.setAttribute("size", "s");
      remove.setAttribute("aria-label", `Remove ${item.title}`);
      remove.addEventListener("click", () => {
        const index = data.todos.indexOf(item);
        deleted = { item, index };
        data.todos.splice(index, 1);
        updateTodos();
        undo.focus();
        void save();
      });
      row.append(grip(item.title), element("span", item.title, "grow"), element("time", item.time), remove);
      return row;
    }));
    get("empty").hidden = data.todos.length !== 0;
    get("todo-hint").hidden = data.todos.length < 2;
    get("recovery").hidden = !deleted;
    get("removed").textContent = deleted ? `Removed ${deleted.item.title}` : "";
  }

  get("complete").addEventListener("click", () => {
    data.next = null;
    updateNext();
    void save();
  });
  undo.addEventListener("click", () => {
    if (!deleted) return;
    const { item, index } = deleted;
    data.todos.splice(index, 0, item);
    deleted = undefined;
    updateTodos();
    list.children[index].querySelector(".grip").focus();
    void save();
  });
  section.addEventListener("app-reorder", ({ detail }) => {
    const items = new Map(data.todos.map((item) => [item.id, item]));
    data.todos = detail.order.todos.map((id) => items.get(id));
    void save();
  });
  updateNext();
  updateTodos();
  bindSortable(section);
  const schedule = get("schedule");
  bindDrawer(get("show-all"), schedule, data.schedule.length);
  get("schedule-preview").replaceChildren(...data.schedule.slice(0, 1).map(scheduleRow));
  get("schedule-items").replaceChildren(...data.schedule.map(scheduleRow));
});
