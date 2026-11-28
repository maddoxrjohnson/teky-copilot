// True for a control that belongs to the site itself, not to an application: its search box, its
// page footer (a newsletter box), the filter menus beside a search box, or a job-alert sign-up. The alert test looks for the nearest
// ancestor holding any button, and calls it an alert widget only when every button there
// (besides a close or cancel) reads like one, so an opt-in checkbox inside a real form (which has
// a Submit button) is still read.
(el) => {
  if (el.matches("[type=search]") || el.closest("[role=search]")) return true;
  if ((__PAGE_CHROME__)(el)) return true;
  // A header search box without a search type or role: a GET form with its own action, a search
  // path, whose only text-like control is this one. An action that is missing or resolves to the
  // page itself ("#", "?x=1") never means search.
  const own = el.closest("form");
  const action = own ? (own.getAttribute("action") || "").trim() : "";
  if (own && action && /^(get)?$/i.test(own.getAttribute("method") || "")) {
    let path = action;
    try {
      path = new URL(action, location.href).pathname;
    } catch (_) {}
    if (
      path !== location.pathname &&
      /(?<!re)search/i.test(path) &&
      ![...own.querySelectorAll("input, textarea")].some(
        (c) =>
          c !== el &&
          (c.matches("textarea") ||
            c.matches("input:is([type=text], [type=email], [type=tel], [type=file], :not([type]))"))
      )
    )
      return true;
  }
  // A role search page's filter chips sit outside any form, in a block whose only other control is
  // the search box. A text, email, tel, file or checkbox control there means it is an application,
  // and an application's phone country picker has its search box inside the form.
  if (!el.closest("form")) {
    let bar = el.parentElement;
    while (bar && !bar.querySelector("input[type=search], [role=search]")) bar = bar.parentElement;
    if (bar) {
      const others = [...bar.querySelectorAll("input, textarea")].filter(
        (c) =>
          !c.matches("[type=hidden], [type=search], [role=combobox]") && c.getClientRects().length
      );
      if (!others.length) return true;
    }
  }
  const alertButton =
    /^\s*((create|set( up)?|get|save|sign up( for)?)( (a|an|my|new|job|email))* alerts?|subscribe|get notified)\s*$/i;
  const dismiss = /^\s*(close|cancel|dismiss|no thanks|[x×✕])?\s*$/i;
  for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
    const buttons = [...node.querySelectorAll(
      "button, [role=button], input[type=submit], input[type=button]"
    )].map((b) => b.textContent || b.value || b.getAttribute("aria-label") || "");
    if (!buttons.length) continue;
    const rest = buttons.filter((b) => !dismiss.test(b));
    return rest.length > 0 && rest.every((b) => alertButton.test(b));
  }
  return false;
}
