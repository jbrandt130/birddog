// Help tab: shows the static/help pages the user may see (GET /help/<name>,
// rendered by birddog/help.py). Links between pages and to headings stay
// inside the tab; the server marks them with data-help-page/data-help-anchor.

(function () {
"use strict";

const $ = id => document.getElementById(id);
let current = null;
let loaded = false;

function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[c]);
}

function scrollToAnchor(anchor) {
  const target = anchor ? document.getElementById("help-" + anchor) : null;
  if (target) {
    target.scrollIntoView({behavior: "smooth", block: "start"});
  } else {
    window.scrollTo({top: 0});
  }
}

function renderNav(pages) {
  $("help-nav").innerHTML = pages.map(p =>
    `<a href="#" class="list-group-item list-group-item-action ${p.name === current ? "active" : ""}"
        data-help-page="${esc(p.name)}" ${p.name === current ? 'aria-current="page"' : ""}>${esc(p.title)}</a>`).join("");
}

async function showPage(name, anchor) {
  if (name && name === current) return scrollToAnchor(anchor);
  $("help-error").classList.add("d-none");
  try {
    const resp = await fetch(name ? `/help/${encodeURIComponent(name)}` : "/help", {credentials: "same-origin"});
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    current = data.name;
    $("help-content").innerHTML = data.html;
    renderNav(data.pages);
    scrollToAnchor(anchor);
  } catch (e) {
    $("help-error").textContent = `Couldn't load help: ${e.message}`;
    $("help-error").classList.remove("d-none");
  }
}

// one handler for the nav and links inside a page
document.addEventListener("click", e => {
  const a = e.target.closest("#nav-help a[data-help-page], #nav-help a[data-help-anchor]");
  if (!a) return;
  e.preventDefault();
  if (a.dataset.helpPage) showPage(a.dataset.helpPage, a.dataset.helpAnchor);
  else scrollToAnchor(a.dataset.helpAnchor);
});

// load on first open
const tab = $("nav-help-tab");
if (tab) {
  tab.addEventListener("shown.bs.tab", () => {
    if (!loaded) { loaded = true; showPage(null); }
  });
}

// lets other code open a help page, e.g. open_help("documents", "anomalies")
window.open_help = function (name, anchor) {
  if (tab) bootstrap.Tab.getOrCreateInstance(tab).show();
  loaded = true;
  showPage(name, anchor);
};
})();
