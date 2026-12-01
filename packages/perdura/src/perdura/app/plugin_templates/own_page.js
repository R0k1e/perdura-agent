(() => {
  const { page, plugin } = perdura;
  const html = (value) => String(value).replace(/[&<>]/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;",
  })[character]);
  let running = false;
  async function refresh() {
    if (running) return;
    running = true;
    page.render("status", "Loading…");
    try {
      const { data } = await plugin.call(__PORT__);
      page.render("items", data.items.map((item) => `<li>${html(item)}</li>`).join(""));
      page.render("status", data.items.length ? "" : "No items");
    } catch (error) {
      page.render("status", html(error.message));
    } finally {
      running = false;
    }
  }
  page.on("refresh", "click", refresh);
  void refresh();
})();
