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
  let counted = false;
  const sync = (announce) => {
    const isMail = mail.checked;
    details.hidden = isMail;
    panel.hidden = !isMail;
    if (!announce) return;
    if (isMail) {
      live.textContent = "Mailed copies are coming soon. A short form to tell us you need them is below.";
      if (!counted) {
        counted = true;
        try { navigator.sendBeacon ? navigator.sendBeacon("/interest/mail") : fetch("/interest/mail", { method: "POST" }); } catch (e) {}
      }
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
