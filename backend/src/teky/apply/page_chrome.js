// True for an element in the site's own page footer, shared across every page of the site. A
// <footer> inside a form, dialog, section or the like belongs to that part instead.
(el) => {
  const footer = el.closest("footer, [role=contentinfo]");
  return Boolean(
    footer &&
      !footer.parentElement?.closest(
        "form, dialog, [role=dialog], [aria-modal=true], main, article, section, fieldset"
      )
  );
}
