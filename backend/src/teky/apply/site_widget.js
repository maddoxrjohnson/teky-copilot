// True for a control that belongs to the site itself, not to an application: its search box, its
// page footer (a newsletter box), or a job-alert sign-up. The alert test looks for the nearest
// ancestor holding any button, and calls it an alert widget only when every button there
// (besides a close or cancel) reads like one, so an opt-in checkbox inside a real form (which has
// a Submit button) is still read.
(el) => {
  if (el.matches("[type=search]") || el.closest("[role=search]")) return true;
  if ((__PAGE_CHROME__)(el)) return true;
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
