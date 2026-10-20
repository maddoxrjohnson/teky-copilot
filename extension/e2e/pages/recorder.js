// Counts every way the page could have been submitted or sent, so the suite can assert none.
window.recorded = { submits: 0, clicks: [] };
document.addEventListener(
  "submit",
  (event) => {
    event.preventDefault();
    window.recorded.submits++;
  },
  true,
);
document.addEventListener(
  "click",
  (event) => {
    const target = event.target instanceof Element ? event.target.closest("button") : null;
    if (target) window.recorded.clicks.push(target.textContent.trim());
  },
  true,
);
