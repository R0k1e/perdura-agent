import { bindSortable, element, get, grip, openApp } from "/dashboard/plugin-ui/blocks.js";

function renderBoard(columns, save) {
  const board = get("board");
  for (const column of columns) {
    const section = element("section", "", "board-column");
    const heading = element("h3", column.title);
    heading.id = `column-${column.id}`;
    const list = element("ul", "", "board-list");
    list.dataset.sortList = column.id;
    list.setAttribute("aria-labelledby", heading.id);
    for (const item of column.items) {
      const row = element("li", "");
      row.dataset.id = item.id;
      row.append(grip(item.title), element("span", item.title));
      list.append(row);
    }
    section.append(heading, list);
    board.append(section);
  }
  board.addEventListener("app-reorder", ({ detail }) => {
    const items = new Map(columns.flatMap(({ items }) => items.map((item) => [item.id, item])));
    for (const column of columns) column.items = detail.order[column.id].map((id) => items.get(id));
    void save();
  });
  bindSortable(board);
}

function renderCalendar(events, save) {
  const target = get("calendar");
  const buttons = [...document.querySelectorAll("[data-cal-view]")];
  const date = new Intl.DateTimeFormat("en", { month: "short", day: "numeric" });
  const calendar = new window.FullCalendar.Calendar(target, {
    plugins: window.FullCalendar.plugins,
    initialDate: "2026-11-18",
    headerToolbar: false,
    firstDay: 1,
    editable: true,
    eventDurationEditable: false,
    longPressDelay: 250,
    height: "auto",
    fixedWeekCount: false,
    slotMinTime: "06:00:00",
    slotMaxTime: "22:00:00",
    slotDuration: "01:00:00",
    dayHeaderFormat: { weekday: "short" },
    displayEventTime: false,
    eventDisplay: "block",
    events,
    datesSet({ view }) {
      const start = view.currentStart;
      const end = new Date(view.currentEnd.valueOf() - 1);
      const month = new Intl.DateTimeFormat("en", { month: "long", year: "numeric" });
      const titles = {
        dayGridMonth: month.format(start),
        timeGridDay: date.format(start),
        timeGridWeek: `${date.format(start)}–${date.format(end)}`,
      };
      get("cal-title").textContent = titles[view.type];
      for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.calView === view.type));
    },
    eventDidMount({ el, event }) {
      el.dataset.eventId = event.id;
      el.title = event.title;
    },
    eventDrop({ event }) {
      target.dispatchEvent(new CustomEvent("app-reschedule", {
        bubbles: true,
        detail: { id: event.id, start: event.startStr, allDay: event.allDay },
      }));
    },
  });
  target.addEventListener("app-reschedule", ({ detail }) => {
    const event = events.find(({ id }) => id === detail.id);
    Object.assign(event, detail);
    void save();
  });
  for (const button of buttons) button.addEventListener("click", () => calendar.changeView(button.dataset.calView));
  get("cal-prev").addEventListener("click", () => calendar.prev());
  get("cal-next").addEventListener("click", () => calendar.next());
  get("workout-tabs").addEventListener("wa-tab-show", () => requestAnimationFrame(() => calendar.updateSize()));
  calendar.render();
}

function renderChart(minutes) {
  const canvas = get("chart");
  canvas.setAttribute("aria-label", `Weekly training minutes: ${minutes.join(", ")}`);
  const tokens = getComputedStyle(canvas);
  const token = (name) => tokens.getPropertyValue(name).trim();
  const accent = token("--accent");
  new window.Chart(canvas, {
    type: "line",
    data: {
      labels: minutes.map((_, index) => `Week ${index + 1}`),
      datasets: [{ data: minutes, borderColor: accent, backgroundColor: accent, tension: 0.25 }],
    },
    options: {
      maintainAspectRatio: false,
      animation: false,
      color: token("--text-tertiary"),
      font: { family: token("--font-ui") },
      plugins: { legend: { display: false } },
      scales: { y: { beginAtZero: true, grid: { color: token("--line") } }, x: { grid: { display: false } } },
    },
  });
}

await customElements.whenDefined("wa-tab-group");
await openApp((data, save) => {
  renderBoard(data.columns, save);
  renderCalendar(data.events, save);
  renderChart(data.minutes);
  for (const { title, date } of data.records) {
    const row = element("tr", "");
    row.append(element("td", title), element("td", date));
    get("records").append(row);
  }
  get("empty").hidden = data.records.length !== 0;
});
