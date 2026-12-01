export function bindSortable(group) {
  const lists = [...group.querySelectorAll("[data-sort-list]")];
  const groupName = { name: Symbol() };
  function moved(item, from, to) {
    const detail = {
      item: item.dataset.id,
      from: from.dataset.sortList,
      to: to.dataset.sortList,
      order: Object.fromEntries(lists.map((list) => [
        list.dataset.sortList,
        [...list.querySelectorAll(":scope > [data-id]:not(.sortable-fallback)")].map((row) => row.dataset.id),
      ])),
    };
    group.dispatchEvent(new CustomEvent("app-reorder", { bubbles: true, detail }));
  }

  for (const list of lists) {
    window.Sortable.create(list, {
      group: groupName,
      handle: ".grip",
      draggable: "[data-id]",
      animation: matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 120,
      forceFallback: true,
      fallbackTolerance: 3,
      emptyInsertThreshold: 12,
      scroll: true,
      bubbleScroll: true,
      ghostClass: "drag-ghost",
      onEnd({ item, from, to, oldDraggableIndex, newDraggableIndex }) {
        if (from !== to || oldDraggableIndex !== newDraggableIndex) moved(item, from, to);
      },
    });
    list.addEventListener("keydown", (event) => {
      const handle = event.target.closest(".grip");
      if (!handle) return;
      const item = handle.closest("[data-id]");
      const offset = lists.indexOf(list);
      const destinations = {
        ArrowLeft: lists[offset - 1],
        ArrowRight: lists[offset + 1],
      };
      const destination = destinations[event.key];
      if (destination) {
        destination.append(item);
      } else if (event.key === "ArrowUp" && item.previousElementSibling) {
        item.previousElementSibling.before(item);
      } else if (event.key === "ArrowDown" && item.nextElementSibling) {
        item.nextElementSibling.after(item);
      } else {
        return;
      }
      event.preventDefault();
      handle.focus();
      moved(item, list, item.parentElement);
    });
  }
}

export function grip(title) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "grip";
  button.setAttribute("aria-label", `Move ${title}`);
  button.setAttribute("aria-keyshortcuts", "ArrowUp ArrowDown ArrowLeft ArrowRight");
  button.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" stroke="currentColor" stroke-width="3" stroke-linecap="round" aria-hidden="true"><path d="M9 5h.01M15 5h.01M9 12h.01M15 12h.01M9 19h.01M15 19h.01"/></svg>';
  return button;
}

export function bindDrawer(link, drawer, count) {
  link.textContent = `All ${count} items →`;
  link.hidden = count === 0;
  link.addEventListener("click", (event) => {
    event.preventDefault();
    drawer.open = true;
  });
}

export const get = (id) => document.getElementById(id);

export function element(tag, text, className = "") {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

export async function openApp(render) {
  const app = document.querySelector(".app-page");
  const content = get("content");
  const status = get("status");
  const retry = get("retry");
  const bridge = (request) => window.perdura.plugin.call(app.dataset.port, request);
  retry.addEventListener("click", () => location.reload());
  let snapshot;
  let queue = Promise.resolve();
  let failed = false;

  function failure(message) {
    failed = true;
    status.setAttribute("role", "alert");
    status.textContent = message;
    retry.hidden = false;
    if (!content.hidden) content.inert = true;
  }

  function save() {
    const data = structuredClone(snapshot.data);
    queue = queue.then(async () => {
      if (failed) return;
      const revision = snapshot.revision;
      status.textContent = "Saving…";
      status.dataset.saveState = "saving";
      try {
        const result = await bridge({ save: { revision, data } });
        if (result.revision !== revision + 1) {
          failure("The app changed in another tab. Reload to see the latest version.");
          return;
        }
        snapshot.revision = result.revision;
        status.textContent = "Saved";
        status.dataset.saveState = "saved";
      } catch {
        failure("Could not save your changes. Reload to try again.");
      }
    });
    return queue;
  }

  try {
    snapshot = await bridge({});
    content.hidden = false;
    await render(snapshot.data, save);
    status.textContent = "";
  } catch {
    content.hidden = true;
    failure("Could not load this app.");
  }
}
