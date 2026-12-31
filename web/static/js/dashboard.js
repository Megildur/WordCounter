// WordCounter's dashboard script: saves forms without reloading the page, keeps track of unsaved changes, and asks before they are lost. Every form still works without it, as a normal form post.
(() => {
  "use strict";

  document.documentElement.classList.add("js");

  const NETWORK_PROBLEM = "That didn't save. Check your connection and try again.";
  const TOO_FAST = "That's a lot of saves in a short time. Wait a few seconds and try again.";
  const tracked = new Map();
  const busy = new WeakSet();
  let leaving = false;

  const csrf = () => document.querySelector('input[name="csrf"]')?.value || "";
  const mainArea = () => document.querySelector("main#main");

  // Messages that pop up in a corner and go away by themselves. Errors stay longer and are read out at once.
  let toastBox = null;
  function toast(message, kind) {
    if (!toastBox) {
      toastBox = document.createElement("div");
      toastBox.className = "toasts";
      toastBox.setAttribute("aria-live", "polite");
      document.body.append(toastBox);
    }
    const item = document.createElement("div");
    item.className = `toast${kind === "error" ? " toast--error" : ""}`;
    if (kind === "error") item.setAttribute("role", "alert");
    const text = document.createElement("p");
    text.textContent = message;
    const close = document.createElement("button");
    close.type = "button";
    close.textContent = "×";
    close.setAttribute("aria-label", "Dismiss");
    close.addEventListener("click", () => item.remove());
    item.append(text, close);
    toastBox.append(item);
    setTimeout(() => item.remove(), kind === "error" ? 10000 : 5000);
  }

  // A form's state, without its CSRF token, to tell whether anything was changed since the page was drawn.
  function snapshot(form) {
    return JSON.stringify([...new FormData(form).entries()].filter(([name]) => name !== "csrf").map(([name, value]) => [name, String(value)]));
  }
  function dirtyForms() {
    return [...tracked.keys()].filter((form) => document.contains(form) && snapshot(form) !== tracked.get(form));
  }
  const isDirty = () => dirtyForms().length > 0;

  const bar = document.createElement("div");
  bar.className = "savebar";
  bar.hidden = true;
  bar.setAttribute("role", "region");
  bar.setAttribute("aria-label", "Unsaved changes");
  bar.innerHTML = '<p aria-live="polite">You have unsaved changes.</p><button type="button" class="btn btn--ghost" data-discard>Discard</button><button type="button" class="btn btn--primary" data-save>Save changes</button>';
  document.body.append(bar);
  const saveButton = bar.querySelector("[data-save]");

  function refreshBar() {
    bar.hidden = !isDirty();
    document.body.classList.toggle("has-savebar", !bar.hidden);
  }

  function setBusy(form, on) {
    for (const button of [...form.querySelectorAll('button[type="submit"], button:not([type])'), saveButton]) {
      button.disabled = on;
      if (on) button.setAttribute("aria-busy", "true");
      else button.removeAttribute("aria-busy");
    }
    if (on) busy.add(form); else busy.delete(form);
  }

  function clearErrors(form) {
    for (const slot of form.querySelectorAll(".form-error")) {
      slot.hidden = true;
      slot.textContent = "";
    }
    for (const field of form.querySelectorAll(".has-error")) field.classList.remove("has-error");
    for (const input of form.querySelectorAll('[aria-invalid="true"]')) input.removeAttribute("aria-invalid");
  }

  // Each problem goes next to its field; a problem with no field goes in the form's own slot. `fields` are values of the form that are out of date by now, with what they are for its next try: a box is ticked only when it is given its own value.
  function showErrors(form, reply) {
    const errors = reply.errors || {};
    for (const [name, value] of Object.entries(reply.fields || {})) {
      for (const input of form.querySelectorAll(`input[name="${CSS.escape(name)}"]`)) {
        if (input.type === "checkbox") input.checked = input.value === value;
        else input.value = value;
      }
    }
    let first = null;
    for (const [name, text] of Object.entries(errors)) {
      const field = form.querySelector(`[data-field="${CSS.escape(name)}"]`);
      if (!field) continue;
      // A question that is only asked once there is something to ask about.
      field.hidden = false;
      field.classList.add("has-error");
      const slot = field.querySelector(`#err-${CSS.escape(name)}`) || field.querySelector(".form-error");
      if (slot) {
        slot.textContent = text;
        slot.hidden = false;
      }
      for (const input of field.querySelectorAll("input, select, textarea")) input.setAttribute("aria-invalid", "true");
      first = first || field.querySelector("input:not([type=hidden]), select, textarea");
    }
    if (!Object.keys(errors).length) {
      const general = form.querySelector('[data-field="_"]');
      if (general) {
        general.textContent = reply.message;
        general.hidden = false;
      }
    }
    first?.focus({ preventScroll: false });
  }

  function formBody(form, submitter) {
    let body;
    try {
      body = new FormData(form, submitter || undefined);
    } catch {
      body = new FormData(form);
    }
    if (submitter?.name && !body.has(submitter.name)) body.append(submitter.name, submitter.value);
    return body;
  }

  // Sends one form as the browser would, asking for JSON, then shows what happened and redraws the page in place.
  async function send(form, submitter) {
    if (busy.has(form)) return { ok: false };
    setBusy(form, true);
    let reply;
    try {
      try {
        // Read as an attribute: most forms here hold an input named "action", which hides the form's own action property.
        const target = new URL(form.getAttribute("action") || "", window.location.href);
        const response = await fetch(target.href, {
          method: "POST",
          body: formBody(form, submitter),
          headers: { Accept: "application/json", "X-CSRF-Token": csrf() },
          credentials: "same-origin",
        });
        const type = response.headers.get("Content-Type") || "";
        reply = type.includes("application/json") ? await response.json() : { ok: false, message: response.status === 429 ? TOO_FAST : NETWORK_PROBLEM };
      } catch {
        reply = { ok: false, message: NETWORK_PROBLEM };
      }
      clearErrors(form);
      if (reply.csrf) {
        // The page was opened under another login, so its token never works again. With the new one the next press saves, and nothing that was typed is lost.
        for (const input of document.querySelectorAll('input[name="csrf"]')) input.value = reply.csrf;
      } else if (reply.navigate && reply.location) {
        leaving = true;
        window.location.assign(reply.location);
        return reply;
      }
      if (!reply.ok) {
        showErrors(form, reply);
        toast(reply.message || NETWORK_PROBLEM, "error");
        return reply;
      }
      for (const stale of document.querySelectorAll(".toast--error")) stale.remove();
      toast(reply.message || "Saved.", "success");
      if (reply.location) {
        await swap(reply.location);
      } else {
        tracked.set(form, snapshot(form));
        refreshBar();
      }
      return reply;
    } finally {
      setBusy(form, false);
    }
  }

  // Loads a page of the dashboard and puts its main part in place of this one's, keeping the scroll position, so a save never reloads the page.
  async function swap(url) {
    const target = new URL(url, window.location.href);
    const scroll = window.scrollY;
    let doc;
    try {
      const response = await fetch(target.href, { headers: { Accept: "text/html" }, credentials: "same-origin" });
      if (!response.ok) throw new Error(String(response.status));
      doc = new DOMParser().parseFromString(await response.text(), "text/html");
    } catch {
      leaving = true;
      window.location.assign(target.href);
      return;
    }
    const fresh = doc.querySelector("main#main");
    const here = mainArea();
    if (!fresh || !here) {
      leaving = true;
      window.location.assign(target.href);
      return;
    }
    here.replaceChildren(...fresh.childNodes);
    document.title = doc.title;
    for (const alert of document.querySelectorAll(".alert")) {
      if (!here.contains(alert)) alert.closest(".wrap")?.remove();
    }
    const changedPlace = target.pathname + target.search !== window.location.pathname + window.location.search;
    window.history.replaceState(null, "", target.pathname + target.search + target.hash);
    tracked.clear();
    setUp(here);
    const anchor = target.hash ? document.getElementById(decodeURIComponent(target.hash.slice(1))) : null;
    if (changedPlace && anchor) anchor.scrollIntoView({ block: "start" });
    else window.scrollTo(0, scroll);
  }

  async function saveAll(except) {
    for (const form of dirtyForms()) {
      if (form === except) continue;
      if (!form.reportValidity()) return false;
      const reply = await send(form);
      if (!reply.ok) return false;
    }
    return true;
  }

  function discardAll() {
    for (const form of dirtyForms()) {
      form.reset();
      clearErrors(form);
      showWhen(form);
      for (const note of form.querySelectorAll("[data-people-cleared]")) note.hidden = true;
      for (const part of form.querySelectorAll("[data-saved-people-mode]")) delete part.dataset.peopleSwitched;
      for (const marker of form.querySelectorAll("[data-people-fresh]")) marker.remove();
    }
    refreshBar();
    toast("Changes discarded.", "success");
  }

  saveButton.addEventListener("click", () => saveAll());
  bar.querySelector("[data-discard]").addEventListener("click", discardAll);

  // The question before unsaved changes would be lost, by leaving the page or by another form's save redrawing it: save them first, throw them away, or stay. `then` goes on after saving or discarding, and `except` is the form about to be sent, which is left to it.
  let dialog = null;
  function askFirst(then, saveLabel, except) {
    if (!dialog) {
      dialog = document.createElement("dialog");
      dialog.className = "leave-dialog";
      dialog.setAttribute("aria-labelledby", "leave-title");
      dialog.innerHTML = '<form method="dialog"><h2 id="leave-title">Save your changes?</h2><p>You changed settings on this page and haven\'t saved them yet.</p><div class="form-actions"><button class="btn btn--primary" value="save">Save and leave</button><button class="btn btn--danger" value="discard">Discard</button><button class="btn btn--ghost" value="stay">Stay</button></div></form>';
      document.body.append(dialog);
    }
    dialog.querySelector('[value="save"]').textContent = saveLabel;
    dialog.returnValue = "stay";
    dialog.onclose = async () => {
      const choice = dialog.returnValue;
      if (choice === "save") {
        if (!(await saveAll(except))) return;
      } else if (choice !== "discard") {
        return;
      }
      then();
    };
    dialog.showModal();
    dialog.querySelector('[value="save"]').focus();
  }

  function askToLeave(href) {
    askFirst(() => {
      leaving = true;
      window.location.assign(href);
    }, "Save and leave");
  }

  // Shows the lists a choice needs (the channels for "Only the channels picked") and hides the rest; without the script they all show.
  function showWhen(scope) {
    for (const part of scope.querySelectorAll("[data-show-when]")) {
      const [name, values] = part.dataset.showWhen.split("=");
      const form = part.closest("form");
      const picked = form?.querySelector(`input[name="${CSS.escape(name)}"]:checked`)?.value;
      part.hidden = !values.split(",").includes(picked);
    }
  }

  function setUp(scope) {
    for (const form of scope.querySelectorAll("form[data-track]")) tracked.set(form, snapshot(form));
    showWhen(scope);
    for (const box of scope.querySelectorAll("[data-filter-box]")) box.hidden = false;
    refreshBar();
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || (form.getAttribute("method") || "").toLowerCase() !== "post" || !mainArea()?.contains(form)) return;
    event.preventDefault();
    const submitter = event.submitter;
    // A save redraws the page in place, which would throw away changes waiting in another form on it (a keyword's rule while a keyword is added), so ask first, as leaving the page does.
    if (dirtyForms().some((other) => other !== form)) {
      askFirst(() => send(form, submitter), "Save them first", form);
      return;
    }
    send(form, submitter);
  });

  document.addEventListener("input", (event) => {
    const form = event.target.closest?.("form");
    if (form && tracked.has(form)) refreshBar();
    const filter = event.target.closest?.("[data-filter]");
    if (filter) {
      const words = filter.value.trim().toLowerCase();
      for (const row of document.querySelectorAll(`${filter.dataset.filter} [data-filter-text]`)) row.hidden = words !== "" && !row.dataset.filterText.includes(words);
    }
  });
  // Switching a keyword between "only" and "ignore" clears the previous member and role ticks so a left-out member isn't carried into a tracking list.
  function syncPeopleSwitch(target) {
    if (target?.name !== "people_mode") return;
    const part = target.closest("[data-saved-people-mode]");
    if (!part) return;
    const saved = part.dataset.savedPeopleMode;
    const next = target.value;
    const switching = (saved === "ignore" && next === "only") || (saved === "only" && next === "ignore");
    const note = part.querySelector("[data-people-cleared]");
    if (note) note.hidden = !switching;
    const boxes = part.querySelectorAll('input[name="user"], input[name="role"]');
    if (switching) {
      for (const box of boxes) box.checked = false;
      part.dataset.peopleSwitched = "1";
      // Tells the server every tick sent was made after the switch, so a role or member ticked again is kept rather than taken for a leftover.
      if (!part.querySelector("[data-people-fresh]")) part.insertAdjacentHTML("beforeend", '<input type="hidden" name="people_fresh" value="1" data-people-fresh>');
    } else if (part.dataset.peopleSwitched) {
      // Back from a switch: the saved ticks come back, so saving the saved choice again doesn't quietly drop the members and roles it lists.
      for (const box of boxes) box.checked = box.defaultChecked;
      delete part.dataset.peopleSwitched;
      part.querySelector("[data-people-fresh]")?.remove();
    }
  }

  document.addEventListener("change", (event) => {
    const form = event.target.closest?.("form");
    if (!form) return;
    syncPeopleSwitch(event.target);
    showWhen(form);
    if (tracked.has(form)) refreshBar();
  });

  document.addEventListener("click", (event) => {
    const link = event.target.closest?.("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const toggle = document.getElementById("side-toggle");
    if (toggle && link.closest(".side-nav")) toggle.checked = false;
    if (!isDirty() || link.target === "_blank" || link.hasAttribute("download")) return;
    const url = new URL(link.href, window.location.href);
    if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return;
    event.preventDefault();
    askToLeave(url.href);
  });

  window.addEventListener("beforeunload", (event) => {
    if (!leaving && isDirty()) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  document.addEventListener("keydown", (event) => {
    const toggle = document.getElementById("side-toggle");
    if (event.key === "Escape" && toggle?.checked) {
      toggle.checked = false;
      document.querySelector(".side-open")?.focus();
    }
  });

  // The ?msg= message was shown once; taking it out of the address keeps a reload from showing it again.
  const address = new URL(window.location.href);
  if (address.searchParams.has("msg")) {
    address.searchParams.delete("msg");
    window.history.replaceState(null, "", address.pathname + address.search + address.hash);
  }

  setUp(document);
})();
