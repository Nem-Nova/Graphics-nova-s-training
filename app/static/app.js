// Order form: say that the upload is under way, and stop a second press from sending it twice.
document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("form").forEach((form) => {
    const btn = form.querySelector("button[data-busy-text]");
    if (!btn) return;
    const live = document.getElementById("submit-live");
    let sent = false;
    form.addEventListener("submit", (e) => {
      if (sent) { e.preventDefault(); return; }
      sent = true;
      btn.setAttribute("aria-disabled", "true");
      const text = btn.dataset.busyText;
      if (live) live.textContent = text;
      btn.textContent = "Uploading…";
      setTimeout(() => { sent = false; btn.removeAttribute("aria-disabled"); btn.textContent = "Get my free proof"; }, 120000);
    });
  });
});

// Move focus to the error summary after a failed submit, and announce when a proof is ready.
document.addEventListener("DOMContentLoaded", () => {
  const summary = document.getElementById("error-summary");
  if (summary) summary.focus();
  const st = document.getElementById("status");
  if (!st) return;
  const busy = ["queued", "processing", "revising"];
  if (!busy.includes(st.dataset.status)) return;
  const tick = async () => {
    try {
      const r = await fetch(st.dataset.url, { cache: "no-store" });
      const j = await r.json();
      if (j.status !== st.dataset.status) {
        st.dataset.status = j.status;
        st.textContent = j.text;
        if (!busy.includes(j.status)) {
          const link = document.getElementById("ready-link");
          if (link) link.hidden = false;
          return;
        }
      }
    } catch (e) { /* network blip: keep trying */ }
    setTimeout(tick, 5000);
  };
  setTimeout(tick, 5000);
});

// Header menu on small screens.
document.documentElement.classList.add("js");
document.addEventListener("DOMContentLoaded", () => {
  const btn = document.querySelector(".menu-toggle");
  const nav = document.getElementById("primary-nav");
  if (btn && nav) {
    btn.hidden = false;
    nav.dataset.open = "false";
    btn.addEventListener("click", () => {
      const open = btn.getAttribute("aria-expanded") !== "true";
      btn.setAttribute("aria-expanded", String(open));
      nav.dataset.open = String(open);
    });
  }

  // Delivery choice: "mail me printed copies" is coming soon.
  const digital = document.getElementById("delivery-digital");
  const mail = document.getElementById("delivery-mail");
  const details = document.getElementById("order-details");
  const panel = document.getElementById("mail-panel");
  const live = document.getElementById("delivery-live");
  if (!digital || !mail || !details || !panel) return;
  const sync = (announce) => {
    const isMail = mail.checked;
    details.hidden = isMail;
    panel.hidden = !isMail;
    if (!announce) return;
    if (isMail) {
      live.textContent = "Mailed copies are coming soon. A short form to tell us you need them is below.";
      try { navigator.sendBeacon ? navigator.sendBeacon("/interest/mail") : fetch("/interest/mail", { method: "POST" }); } catch (e) {}
    } else {
      live.textContent = "Digital download selected. The order form is below.";
    }
  };
  digital.addEventListener("change", () => sync(true));
  mail.addEventListener("change", () => sync(true));
  sync(false);
  document.querySelectorAll("[data-choose-digital]").forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault();
    digital.checked = true;
    sync(true);
    digital.focus();
  }));
});

// Resources submenu in the header (disclosure button, like novastraining.com's dropdown).
document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".submenu-toggle").forEach((btn) => {
    const menu = document.getElementById(btn.getAttribute("aria-controls"));
    if (!menu) return;
    btn.hidden = false;
    menu.hidden = true;
    const set = (open) => { btn.setAttribute("aria-expanded", String(open)); menu.hidden = !open; };
    btn.addEventListener("click", () => set(btn.getAttribute("aria-expanded") !== "true"));
    const li = btn.closest("li");
    li.addEventListener("keydown", (e) => { if (e.key === "Escape" && btn.getAttribute("aria-expanded") === "true") { set(false); btn.focus(); } });
    li.addEventListener("focusout", (e) => { if (!li.contains(e.relatedTarget)) set(false); });
    li.addEventListener("mouseenter", () => { if (window.matchMedia("(hover: hover) and (min-width: 961px)").matches) set(true); });
    li.addEventListener("mouseleave", () => { if (window.matchMedia("(hover: hover) and (min-width: 961px)").matches) set(false); });
  });
});


// Admin: announce when Claude's reply is ready instead of making the admin keep refreshing
(function () {
  var waits = document.querySelectorAll('[data-claude-wait]');
  Array.prototype.forEach.call(waits, function (el) {
    var oid = el.getAttribute('data-claude-wait');
    var box = document.getElementById('claude-ready-' + oid);
    var tries = 0;
    function check() {
      tries += 1;
      fetch('/admin/order/' + oid + '/state', {credentials: 'same-origin', cache: 'no-store'})
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (s) {
          if (s && !s.working) {
            var url = location.pathname + '#claude';
            el.textContent = 'Claude has finished.';
            box.innerHTML = '';
            var a = document.createElement('a');
            a.href = url;
            a.textContent = "Claude's reply is ready. Show it";
            a.addEventListener('click', function (e) { e.preventDefault(); location.replace(url); location.reload(); });
            box.appendChild(a);
          } else if (tries < 90) {
            setTimeout(check, 8000);
          }
        })
        .catch(function () { if (tries < 90) setTimeout(check, 15000); });
    }
    setTimeout(check, 8000);
  });
})();
