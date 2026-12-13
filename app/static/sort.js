// Click a column header in any table.sortable to sort its rows; click again
// to reverse. Empty cells always go last.
(() => {
  const BLANK = new Set(["", "—", "?", "…"]);
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

  function sortBy(table, th) {
    const column = th.cellIndex;
    const descending = th.getAttribute("aria-sort") === "ascending";
    table.querySelectorAll("th[aria-sort]").forEach(h => h.removeAttribute("aria-sort"));
    th.setAttribute("aria-sort", descending ? "descending" : "ascending");

    const body = table.tBodies[0];
    const rows = [...body.rows].map(row => ({ row, text: row.cells[column].textContent.trim() }));
    rows.sort((a, b) => {
      const blankA = BLANK.has(a.text), blankB = BLANK.has(b.text);
      if (blankA || blankB) return blankA - blankB;
      return collator.compare(a.text, b.text) * (descending ? -1 : 1);
    });
    body.append(...rows.map(r => r.row));
  }

  document.querySelectorAll("table.sortable").forEach(table => {
    table.querySelectorAll("thead th").forEach(th => {
      if (!th.textContent.trim()) return;  // picture and button columns
      const button = document.createElement("button");
      button.type = "button";
      button.className = "sort";
      button.append(...th.childNodes);
      button.addEventListener("click", () => sortBy(table, th));
      th.append(button);
    });
  });
})();
