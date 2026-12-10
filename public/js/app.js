document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy]");
  if (!button) return;

  const original = button.textContent;
  try {
    await navigator.clipboard.writeText(button.dataset.copy);
    button.textContent = "Copied";
    button.setAttribute("aria-live", "polite");
  } catch {
    const field = document.createElement("textarea");
    field.value = button.dataset.copy;
    field.setAttribute("readonly", "");
    field.style.position = "fixed";
    field.style.opacity = "0";
    document.body.appendChild(field);
    field.select();
    document.execCommand("copy");
    field.remove();
    button.textContent = "Copied";
  }
  window.setTimeout(() => { button.textContent = original; }, 1400);
});

document.addEventListener("keydown", (event) => {
  const isTyping = event.target.matches("input, textarea, select, [contenteditable='true']");
  if ((event.key === "/" && !isTyping) || ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k")) {
    const search = document.querySelector("#search-records");
    if (search) {
      event.preventDefault();
      search.focus();
    }
  }
});

document.querySelectorAll("[data-open-assistant]").forEach((link) => {
  link.addEventListener("click", (event) => {
    const panel = document.querySelector("#operations-assistant");
    if (!panel) return;
    event.preventDefault();
    panel.open = true;
    panel.scrollIntoView({ behavior: "smooth", block: "center" });
  });
});

const assistantForm = document.querySelector("[data-assistant-form]");
if (assistantForm) {
  assistantForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = assistantForm.querySelector("button[type='submit']");
    const answer = document.querySelector("[data-assistant-answer]");
    const token = assistantForm.querySelector("[name='_csrf_token']")?.value;
    const question = document.querySelector("#assistant-question")?.value.trim();
    button.disabled = true;
    button.textContent = "Preparing…";
    answer.textContent = "Reviewing the aggregate queue…";
    try {
      const response = await fetch("/assistant", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
        body: JSON.stringify({ question }),
        credentials: "same-origin"
      });
      const result = await response.json();
      answer.textContent = result.answer || result.error || "The assistant returned no response.";
    } catch {
      answer.textContent = "The assistant is unavailable. Your delivery data is unchanged.";
    } finally {
      button.disabled = false;
      button.textContent = "Generate brief";
    }
  });
}

function updateDeadlines() {
  document.querySelectorAll("[data-countdown]").forEach((node) => {
    const stamp = Date.parse(node.dataset.deadline.replace(" ", "T"));
    if (!Number.isFinite(stamp)) return;
    const seconds = Math.floor((stamp - Date.now()) / 1000);
    if (seconds <= 0) {
      const late = Math.abs(seconds);
      node.textContent = `Overdue · ${Math.floor(late / 3600)}h ${Math.floor((late % 3600) / 60)}m`;
      node.classList.add("deadline-live-overdue");
      const key = `muthoot-alert-${node.dataset.deadline}-${node.closest("tr")?.querySelector(".record-link")?.textContent || "item"}`;
      if ("Notification" in window && Notification.permission === "granted" && !sessionStorage.getItem(key)) {
        new Notification("Delivery deadline passed", { body: `${node.closest("tr")?.querySelector(".record-link")?.textContent || "A consignment"} needs an immediate update.` });
        sessionStorage.setItem(key, "sent");
      }
    } else {
      const hours = Math.floor(seconds / 3600);
      const minutes = Math.floor((seconds % 3600) / 60);
      node.textContent = `${hours ? `${hours}h ` : ""}${minutes}m remaining`;
    }
  });
}
updateDeadlines();
window.setInterval(updateDeadlines, 30000);

document.querySelectorAll("[data-enable-alerts]").forEach((button) => {
  if (!("Notification" in window)) {
    button.hidden = true;
    return;
  }
  button.addEventListener("click", async () => {
    if (Notification.permission === "granted") {
      button.textContent = "Desktop alerts enabled";
      return;
    }
    const permission = await Notification.requestPermission();
    button.textContent = permission === "granted" ? "Desktop alerts enabled" : "Alerts not enabled";
    if (permission === "granted") updateDeadlines();
  });
});

document.querySelectorAll("[data-file-name]").forEach((label) => {
  const input = label.parentElement?.querySelector("input[type='file']");
  input?.addEventListener("change", () => {
    label.textContent = input.files?.[0]?.name || "No workbook selected · .xlsx or .xlsm";
  });
});

document.querySelectorAll("input[type='file'][capture='environment']").forEach((input) => {
  input.addEventListener("change", () => {
    const file = input.files?.[0];
    let preview = input.parentElement.querySelector("[data-capture-preview]");
    if (!preview) {
      preview = document.createElement("img");
      preview.dataset.capturePreview = "";
      preview.alt = "Captured slip preview";
      preview.className = "capture-preview";
      input.insertAdjacentElement("afterend", preview);
    }
    if (file?.type.startsWith("image/")) {
      preview.src = URL.createObjectURL(file);
      preview.hidden = false;
    } else if (preview) {
      preview.hidden = true;
      preview.removeAttribute("src");
    }
  });
});

function sortTable(header) {
  const table = header.closest("table");
  const body = table?.tBodies[0];
  if (!body) return;
  const columnIndex = Array.from(header.parentElement.children).indexOf(header);
  const ascending = header.getAttribute("aria-sort") !== "ascending";
  const headers = Array.from(header.parentElement.children);
  headers.forEach((item) => item.setAttribute("aria-sort", "none"));
  header.setAttribute("aria-sort", ascending ? "ascending" : "descending");
  const rows = Array.from(body.rows);
  rows.sort((left, right) => {
    const a = left.cells[columnIndex]?.innerText.trim() ?? "";
    const b = right.cells[columnIndex]?.innerText.trim() ?? "";
    const kind = header.dataset.sort;
    let comparison;
    if (kind === "date") comparison = (Date.parse(a) || 0) - (Date.parse(b) || 0);
    else comparison = a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" });
    return ascending ? comparison : -comparison;
  });
  rows.forEach((row) => body.appendChild(row));
}

document.addEventListener("click", (event) => {
  const header = event.target.closest("th[data-sort]");
  if (header) sortTable(header);
});

document.addEventListener("keydown", (event) => {
  if ((event.key === "Enter" || event.key === " ") && event.target.matches("th[data-sort]")) {
    event.preventDefault();
    sortTable(event.target);
  }
});
