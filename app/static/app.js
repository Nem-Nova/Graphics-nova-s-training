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
