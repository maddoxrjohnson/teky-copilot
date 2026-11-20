// Lever swaps the attach caption for the chosen file's name.
for (const input of document.querySelectorAll(".application-file-input")) {
  input.addEventListener("change", () => {
    const label = input.closest("label");
    label.querySelector(".filename").textContent = input.files[0]?.name || "";
    label.querySelector(".default-label").hidden = input.files.length > 0;
  });
}

// Lever's location lookup (retrieveLocations.js): a key press searches after a pause, a
// blur while the list is open wipes the box, and only a mousedown on a suggestion keeps it.
// Lever's search sometimes takes several seconds; a test can set window.searchDelay.
const PLACES = ["Columbus, OH, USA", "Columbus, GA, USA", "Columbia, SC, USA", "Austin, TX, USA"];
const box = document.querySelector("input.location-input");
const selected = document.querySelector("#selected-location");
const dropdown = document.querySelector(".dropdown-container");
const results = document.querySelector(".dropdown-results");
const noResults = document.querySelector(".dropdown-no-results");
const show = (el, on) => { el.style.display = on ? "flex" : "none"; };
let searched;
let timer;
const empty = () => { results.replaceChildren(); show(noResults, false); searched = undefined; };
const search = () => {
  empty();
  const text = box.value.toLowerCase();
  if (!text) return;
  setTimeout(() => {
    searched = PLACES.filter((name) => name.toLowerCase().includes(text)).map((name) => ({ name }));
    searched.forEach((place, index) => {
      const item = document.createElement("div");
      item.className = "dropdown-location";
      item.id = `location-${index}`;
      item.textContent = place.name;
      results.append(item);
    });
    show(noResults, !searched.length);
  }, window.searchDelay || 100);
};
box.addEventListener("input", () => show(dropdown, true));
box.addEventListener("keydown", (event) => {
  if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Enter"].includes(event.key)) return;
  clearTimeout(timer);
  timer = setTimeout(search, 500);
});
box.addEventListener("blur", () => {
  if (dropdown.style.display !== "none") {
    show(dropdown, false);
    empty();
    box.value = "";
    selected.value = "";
  }
});
document.addEventListener("mousedown", (event) => {
  if (!event.target.matches(".dropdown-location")) return;
  show(dropdown, false);
  box.value = event.target.textContent;
  selected.value = JSON.stringify(searched[event.target.id.split("-")[1]]);
  empty();
});

// Lever's resume reader (parseResume.js): the spinner shows at once, and some time later the
// answer writes the resume's city into the location box. A test can set window.resumeCity.
const working = document.querySelector(".resume-upload-working");
if (working) {
  document.querySelector("#resume-upload-input").addEventListener("change", () => {
    working.style.display = "inline";
    setTimeout(() => {
      const city = window.resumeCity || "Austin, TX, USA";
      box.value = city;
      selected.value = JSON.stringify({ name: city });
      working.style.display = "none";
      document.querySelector(".resume-upload-success").style.display = "inline";
    }, 700);
  });
}
