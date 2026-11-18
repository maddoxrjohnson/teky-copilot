// A stand-in for react-select as Greenhouse renders it: the options exist in the DOM only while
// the menu is open, and the choice is kept in a hidden input for the form post.
//
// <div class="select-shell" data-name="..." data-options='["Yes","No"]' [data-async] [data-opens-on-key]>
// data-page-size="N" is a paged list (Greenhouse's schools): with nothing typed only the first
// N rows are drawn, and typing filters the whole list.
// data-opens-on-key is the job-boards location box: typing only records the text, and the
// menu opens on ArrowDown (or a click) a moment later, as the geocode lookup comes back.
//   ... <input role="combobox" id="..."> ...
// </div>
(() => {
  for (const shell of document.querySelectorAll(".select-shell")) {
    const input = shell.querySelector("input[role=combobox]");
    const control = shell.querySelector(".select__control");
    const values = shell.querySelector(".select__value-container");
    const placeholder = shell.querySelector(".select__placeholder");
    const options = JSON.parse(shell.dataset.options || "[]");
    const hidden = document.createElement("input");
    hidden.type = "hidden";
    hidden.name = shell.dataset.name;
    shell.appendChild(hidden);
    const listboxId = `react-select-${input.id}-listbox`;
    let menu = null;

    const close = () => {
      menu?.remove();
      menu = null;
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-controls");
    };

    const choose = (option) => {
      hidden.value = option;
      values.querySelector(".select__single-value")?.remove();
      const single = document.createElement("div");
      single.className = "select__single-value";
      single.textContent = option;
      values.prepend(single);
      placeholder.hidden = true;
      input.value = "";
      close();
    };

    const opensOnKey = shell.dataset.opensOnKey !== undefined;

    const open = () => {
      close();
      const typed = input.value.toLowerCase();
      // Location fields search as you type and show nothing until then.
      if (shell.dataset.async !== undefined && !typed) return;
      const pageSize = Number(shell.dataset.pageSize || 0);
      const matching = options
        .filter((o) => o.toLowerCase().includes(typed))
        .slice(0, typed || !pageSize ? undefined : pageSize);
      menu = document.createElement("div");
      menu.className = "select__menu";
      const list = document.createElement("div");
      list.className = "select__menu-list";
      list.setAttribute("role", "listbox");
      list.id = listboxId;
      matching.forEach((option, i) => {
        const item = document.createElement("div");
        item.className = "select__option";
        item.setAttribute("role", "option");
        item.id = `react-select-${input.id}-option-${i}`;
        item.textContent = option;
        item.addEventListener("mousedown", (event) => {
          event.preventDefault();
          choose(option);
        });
        list.appendChild(item);
      });
      menu.appendChild(list);
      shell.appendChild(menu);
      input.setAttribute("aria-expanded", "true");
      input.setAttribute("aria-controls", listboxId);
    };

    const openLater = () => setTimeout(open, opensOnKey ? 300 : 0);

    control.addEventListener("mousedown", openLater);
    input.addEventListener("focus", open);
    if (!opensOnKey) input.addEventListener("input", open);
    input.addEventListener("blur", close);
    input.addEventListener("keydown", (event) => {
      if (event.key === "ArrowDown" && opensOnKey && !menu) openLater();
      if (event.key === "Escape") close();
      if (event.key === "Enter" && menu) {
        event.preventDefault();
        const first = menu.querySelector("[role=option]");
        if (first) choose(first.textContent);
      }
    });
  }
})();
