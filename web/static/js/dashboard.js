// WordCounter's dashboard script: saves forms without reloading the page, keeps track of unsaved changes, and asks before they are lost. Every form still works without it, as a normal form post.
(() => {
  "use strict";

  document.documentElement.classList.add("js");

  const NETWORK_PROBLEM = "That didn't save. Check your connection and try again.";
  const TOO_FAST = "That's a lot of saves in a short time. Wait a few seconds and try again.";
  const STILL_SAVING = "Another change is still being saved. Try again in a second.";
  const STALE_PAGE = "Your change was saved, but the page couldn't be loaded again. Your other changes are still here.";
  const TICKS_WAIT = "The items you ticked are still waiting. Press a button for them, or untick them.";
  // The forms whose changes are kept track of (`data-track`, with a name that finds the same form on the redrawn page), each with its state as it was drawn or last saved.
  const tracked = new Map();
  let sending = false;
  let leaving = false;
  // The address, without its #part, of what the page shows now.
  let shown = "";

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

  // A form's state, to tell whether anything was changed since the page was drawn. Hidden fields don't count, because nobody types in them.
  function snapshot(form) {
    const hidden = new Set([...form.querySelectorAll('input[type="hidden"]')].map((input) => input.name));
    return JSON.stringify([...new FormData(form).entries()].filter(([name]) => !hidden.has(name)).map(([name, value]) => [name, String(value)]));
  }
  // What the hidden fields the script changed were drawn with. A form's own reset doesn't bring that back, because a new value takes the place of the drawn one.
  const drawn = new WeakMap();
  function setHidden(input, value) {
    if (!drawn.has(input)) drawn.set(input, input.value);
    input.value = value;
  }
  function restoreHidden(input) {
    if (drawn.has(input)) input.value = drawn.get(input);
  }
  function dirtyForms() {
    return [...tracked.keys()].filter((form) => document.contains(form) && snapshot(form) !== tracked.get(form));
  }
  // A list to tick with several buttons (`data-picks`) can't be saved for someone, because only they know which button they want.
  const savable = (form) => form.dataset.picks === undefined;

  const bar = document.createElement("div");
  bar.className = "savebar";
  bar.hidden = true;
  bar.setAttribute("role", "region");
  bar.setAttribute("aria-label", "Unsaved changes");
  bar.innerHTML = '<p aria-live="polite">You have unsaved changes.</p><button type="button" class="btn btn--ghost" data-discard>Discard</button><button type="button" class="btn btn--primary" data-save>Save changes</button>';
  document.body.append(bar);
  const saveButton = bar.querySelector("[data-save]");

  function refreshBar() {
    bar.hidden = !dirtyForms().some(savable);
    document.body.classList.toggle("has-savebar", !bar.hidden);
  }

  // Notes where the keyboard is and returns what puts it back there. A save takes it away: the pressed button is switched off meanwhile, and the page is redrawn. It goes to where it was if that is still there, then to the control of the page that is the same as `like` was, then to the title of that one's section. Somebody who has moved on to something else meanwhile is left there.
  function holdFocus(at = document.activeElement, like = at) {
    const usable = (element) => element && element !== document.body && !element.disabled && element.getClientRects().length > 0;
    const section = (element) => element.closest("section[aria-labelledby]")?.getAttribute("aria-labelledby") || "";
    const control = (element) => {
      const pick = ["checkbox", "radio"].includes(element.type) ? element.value : "";
      return JSON.stringify([section(element), element.id, element.name, element.type, pick, element.tagName === "BUTTON" ? element.textContent.trim() : ""]);
    };
    if (!at || !like || at === document.body) return () => {};
    const [wanted, title, tag, caret] = [control(like), section(like), like.tagName, [like.selectionStart, like.selectionEnd]];
    return () => {
      if (usable(document.activeElement)) return;
      if (document.contains(at) && usable(at)) {
        at.focus({ preventScroll: true });
        return;
      }
      const here = mainArea();
      const same = [...here.querySelectorAll(tag)].find((element) => usable(element) && control(element) === wanted);
      if (same) {
        same.focus({ preventScroll: true });
        // Only a text field has a caret.
        if (Number.isInteger(caret[0])) same.setSelectionRange(...caret);
        return;
      }
      const heading = document.getElementById(title) || here;
      if (!heading.hasAttribute("tabindex")) heading.setAttribute("tabindex", "-1");
      heading.focus({ preventScroll: true });
    };
  }

  // One form is sent at a time, because its answer redraws the page under the others. A button the page drew switched off stays off.
  function setBusy(form, on) {
    for (const button of [...form.querySelectorAll('button[type="submit"], button:not([type])'), saveButton]) {
      if (on ? button.disabled : !button.hasAttribute("aria-busy")) continue;
      button.disabled = on;
      if (on) button.setAttribute("aria-busy", "true");
      else button.removeAttribute("aria-busy");
    }
    sending = on;
  }

  function clearErrors(form) {
    for (const slot of form.querySelectorAll(".form-error")) {
      slot.hidden = true;
      slot.textContent = "";
    }
    for (const field of form.querySelectorAll(".has-error")) field.classList.remove("has-error");
    for (const input of form.querySelectorAll('[aria-invalid="true"]')) input.removeAttribute("aria-invalid");
  }

  // Each problem goes next to its field; one without a field, or whose field has no place for it, goes in the form's own slot. `fields` are values of the form that are out of date by now, with what they are for its next try: a box is ticked only when it is given its own value.
  function showErrors(form, reply) {
    const errors = reply.errors || {};
    for (const [name, value] of Object.entries(reply.fields || {})) {
      for (const input of form.querySelectorAll(`input[name="${CSS.escape(name)}"]`)) {
        if (input.type === "checkbox") input.checked = input.value === value;
        else if (input.type === "hidden") setHidden(input, value);
        else input.value = value;
      }
    }
    let first = null;
    const elsewhere = Object.keys(errors).length ? [] : [reply.message];
    for (const [name, text] of Object.entries(errors)) {
      const field = form.querySelector(`[data-field="${CSS.escape(name)}"]`);
      const slot = field?.querySelector(`#err-${CSS.escape(name)}`) || field?.querySelector(".form-error");
      if (slot) {
        slot.textContent = text;
        slot.hidden = false;
      } else {
        elsewhere.push(text);
      }
      if (!field) continue;
      // A question that is only asked once there is something to ask about.
      field.hidden = false;
      field.classList.add("has-error");
      const inputs = [...field.querySelectorAll("input:not([type=hidden]), select, textarea")];
      // In a list to tick, the list as a whole is wrong and not each of its boxes.
      for (const wrong of field.tagName === "FIELDSET" ? [field] : inputs) wrong.setAttribute("aria-invalid", "true");
      first = first || inputs[0];
    }
    const general = form.querySelector('[data-field="_"]');
    if (general && elsewhere.length) {
      general.textContent = elsewhere.join(" ");
      general.hidden = false;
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

  // Sends one form as the browser would, asking for JSON, then shows what happened and redraws the page in place. As one of several (`alone` off) it leaves the redraw and keeping other forms waiting to `saveAll`.
  async function send(form, submitter, alone = true) {
    const refocus = holdFocus();
    if (alone) {
      if (sending) {
        toast(STILL_SAVING, "error");
        return { ok: false };
      }
      setBusy(form, true);
    }
    // What is typed from here on isn't in what is sent, so it still counts as unsaved afterwards.
    const sent = snapshot(form);
    const stale = document.querySelectorAll(".toast--error");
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
        // What was picked may be gone, or the box to tick may not be on this page yet.
        if (alone && reply.reload && reply.location) await swap(reply.location);
        return reply;
      }
      for (const old of stale) old.remove();
      toast(reply.message || "Saved.", "success");
      if (tracked.has(form)) tracked.set(form, sent);
      if (alone && reply.location) await swap(reply.location);
      else refreshBar();
      return reply;
    } finally {
      if (alone) {
        setBusy(form, false);
        refocus();
      }
    }
  }

  async function load(target) {
    try {
      const response = await fetch(target.href, { headers: { Accept: "text/html" }, credentials: "same-origin" });
      if (!response.ok) return null;
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      return doc.querySelector("main#main") && doc;
    } catch {
      return null;
    }
  }

  const sameForm = (page, form) => page.querySelector(`main#main form[data-track="${CSS.escape(form.dataset.track)}"]`);

  // Whether a field to type in or a menu says something else than the page was drawn with.
  function typed(input) {
    if (input.tagName === "SELECT") return ![...input.options].every((option) => option.selected === option.defaultSelected);
    return input.value !== input.defaultValue;
  }
  // The field a hidden field with `data-as-typed` belongs to: the hidden one says what that one was typed for, such as the currency of an amount.
  const typedFor = (form, hidden) => form.querySelector(`[name="${CSS.escape(hidden.dataset.asTyped || "")}"]`);

  // Makes the changes waiting in a form in the same form of the redrawn page, over what is saved by now. A yes (`confirm`) isn't carried over: it was given for what the page said before. What a changed field was typed for (`typedFor`) goes along with it.
  function carryOver(from, to) {
    const key = (input) => JSON.stringify([input.name, input.type, ["checkbox", "radio"].includes(input.type) ? input.value : ""]);
    const fields = (form) => [...form.querySelectorAll("input[name], select[name], textarea[name]")].filter((input) => input.name !== "confirm");
    const before = new Map(fields(from).map((input) => [key(input), input]));
    const pairs = fields(to).map((input) => [before.get(key(input)), input]).filter(([old]) => old);
    for (const [old, input] of pairs) {
      if (old.type !== "radio" || !old.checked || old.defaultChecked) continue;
      input.checked = true;
      syncSwitch(input);
    }
    for (const [old, input] of pairs) {
      if (old.type === "radio") continue;
      if (old.type === "checkbox") {
        if (old.checked !== old.defaultChecked || old.closest("[data-turned]")) input.checked = old.checked;
      } else if (old.type === "hidden") {
        const about = typedFor(from, old);
        if (about && typed(about)) setHidden(input, old.value);
      } else if (typed(old)) {
        input.value = old.value;
      }
    }
  }

  // Leaves only the rows of a list that hold what is typed in its filter, and says how many those are.
  function filterRows(filter) {
    const words = filter.value.trim().toLowerCase();
    const rows = [...document.querySelectorAll(`${filter.dataset.filter} [data-filter-text]`)];
    for (const row of rows) row.hidden = !row.dataset.filterText.includes(words);
    const left = rows.filter((row) => !row.hidden).length;
    document.getElementById(`${filter.id}-count`).textContent = !words ? "" : left ? `Showing ${left} of ${rows.length}.` : "Nothing here matches that.";
  }

  const onScreen = (element) => {
    const box = element.getBoundingClientRect();
    return box.bottom > 0 && box.top < window.innerHeight;
  };

  // Loads a page of the dashboard and puts its main part in place of this one's, keeping the scroll position and the changes waiting in other forms, so a save never reloads the page or loses any. Returns which form of the new page each of those forms became.
  async function swap(url) {
    const moved = new Map();
    let target = new URL(url, window.location.href);
    const scroll = window.scrollY;
    let doc = await load(target);
    const loses = (page) => dirtyForms().some((form) => !sameForm(page, form));
    if (doc && loses(doc)) {
      // The answer shows something else, such as another word list than the one with ticks in it: the page stays on what it shows now.
      const same = new URL(window.location.href);
      const page = await load(same);
      if (page && !loses(page)) [target, doc] = [same, page];
    }
    const here = mainArea();
    if (!doc || !here) {
      if (dirtyForms().length) {
        toast(STALE_PAGE, "error");
        refreshBar();
        return moved;
      }
      leaving = true;
      window.location.assign(target.href);
      return moved;
    }
    const waiting = dirtyForms();
    const refocus = here.contains(document.activeElement) ? holdFocus() : null;
    const filters = [...here.querySelectorAll("[data-filter]")].map((filter) => [filter.id, filter.value]);
    here.replaceChildren(...doc.querySelector("main#main").childNodes);
    document.title = doc.title;
    for (const alert of document.querySelectorAll(".alert")) {
      if (!here.contains(alert)) alert.closest(".wrap")?.remove();
    }
    const changedPlace = target.pathname + target.search !== shown;
    // Another address is another page to the browser's Back, such as the keyword list before an added keyword's rule.
    window.history[changedPlace ? "pushState" : "replaceState"](null, "", target.pathname + target.search + target.hash);
    shown = target.pathname + target.search;
    if (!changedPlace) {
      for (const [id, text] of filters) {
        const filter = document.getElementById(id);
        if (!filter) continue;
        filter.value = text;
        filterRows(filter);
      }
    }
    tracked.clear();
    setUp(here);
    for (const form of waiting) {
      const now = sameForm(document, form);
      if (!now) continue;
      carryOver(form, now);
      moved.set(form, now);
    }
    showWhen(here);
    refreshBar();
    refocus?.();
    const anchor = target.hash ? document.getElementById(decodeURIComponent(target.hash.slice(1))) : null;
    if (!changedPlace || !anchor) window.scrollTo({ top: scroll, behavior: "instant" });
    // The page stays where it was, unless it got so much shorter that the form's part of it is off the screen.
    if (anchor && (changedPlace || !onScreen(anchor.closest("section") || anchor))) anchor.scrollIntoView({ block: "start" });
    return moved;
  }

  // Saves every changed form, up to the first that can't be. The page is redrawn once, at the end: a redraw in between would take the forms still to be sent off the page. With `redraw` off, for a page that is left next, it isn't redrawn once everything is saved.
  async function saveAll(redraw = true) {
    if (sending) {
      toast(STILL_SAVING, "error");
      return false;
    }
    const forms = dirtyForms().filter(savable);
    // All are looked at before the first is sent, so an empty field doesn't leave half of them saved.
    if (!forms.every((form) => form.reportValidity())) return false;
    let shows = null;
    const refocus = holdFocus(document.activeElement, forms[0]?.querySelector('button[type="submit"]'));
    for (const form of forms) setBusy(form, true);
    try {
      for (const form of forms) {
        const reply = await send(form, null, false);
        if (leaving) return false;
        if (!reply.ok) {
          if (reply.reload) shows = reply.location || shows;
          const now = shows && (await swap(shows)).get(form);
          if (now) showErrors(now, reply);
          return false;
        }
        shows = reply.location || shows;
      }
      if (shows && redraw) await swap(shows);
      return !leaving;
    } finally {
      for (const form of forms) setBusy(form, false);
      refocus();
    }
  }

  function discardAll() {
    for (const form of dirtyForms().filter(savable)) {
      form.reset();
      for (const input of form.querySelectorAll('input[type="hidden"]')) restoreHidden(input);
      clearErrors(form);
      showWhen(form);
      for (const part of form.querySelectorAll("[data-switch]")) forgetSwitch(part);
    }
    refreshBar();
    toast("Changes discarded.", "success");
  }

  saveButton.addEventListener("click", () => saveAll());
  bar.querySelector("[data-discard]").addEventListener("click", discardAll);

  // The question before unsaved changes would be lost by leaving the page: save them first, throw them away, or stay. Items that were only ticked can't be saved, so with nothing else changed it offers the other two.
  let dialog = null;
  function askToLeave(href) {
    if (dialog?.open) return;
    if (!dialog) {
      dialog = document.createElement("dialog");
      dialog.className = "leave-dialog";
      dialog.setAttribute("aria-labelledby", "leave-title");
      dialog.innerHTML = '<form method="dialog"><h2 id="leave-title"></h2><p></p><div class="form-actions"><button class="btn btn--primary" value="save">Save and leave</button><button class="btn btn--danger" value="discard">Discard</button><button class="btn btn--ghost" value="stay">Stay</button></div></form>';
      document.body.append(dialog);
    }
    const save = dialog.querySelector('[value="save"]');
    save.hidden = !dirtyForms().some(savable);
    dialog.querySelector("h2").textContent = save.hidden ? "Leave this page?" : "Save your changes?";
    dialog.querySelector("p").textContent = save.hidden ? "You ticked items on this page and haven't pressed a button for them yet." : "You changed settings on this page and haven't saved them yet.";
    dialog.returnValue = "stay";
    dialog.onclose = async () => {
      const choice = dialog.returnValue;
      if (choice === "save") {
        if (!(await saveAll(false))) return;
        if (dirtyForms().length) {
          // Something is left that can't be saved for them, or was typed during the save, so the page stays.
          await swap(window.location.href);
          const ticks = dirtyForms().find((form) => !savable(form));
          if (ticks) {
            toast(TICKS_WAIT, "error");
            ticks.scrollIntoView({ block: "nearest" });
          }
          return;
        }
      } else if (choice !== "discard") {
        return;
      }
      leaving = true;
      window.location.assign(href);
    };
    dialog.showModal();
    dialog.querySelector(`[value="${save.hidden ? "stay" : "save"}"]`).focus();
  }

  // Shows the lists a choice needs (the channels for "Only the channels picked") and hides the rest; without the script they all show. A hidden part with `data-unsent` is left out of what is sent, so nothing in it can hold up the save.
  function showWhen(scope) {
    for (const part of scope.querySelectorAll("[data-show-when]")) {
      const [name, values] = part.dataset.showWhen.split("=");
      const form = part.closest("form");
      const picked = form?.querySelector(`input[name="${CSS.escape(name)}"]:checked`)?.value;
      part.hidden = !values.split(",").includes(picked);
      if (part.dataset.unsent === undefined) continue;
      for (const input of part.querySelectorAll("input, select, textarea")) input.disabled = part.hidden;
    }
  }

  function setUp(scope) {
    showWhen(scope);
    for (const form of scope.querySelectorAll("form[data-track]")) tracked.set(form, snapshot(form));
    for (const box of scope.querySelectorAll("[data-filter-box]")) box.hidden = false;
    refreshBar();
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || (form.getAttribute("method") || "").toLowerCase() !== "post" || !mainArea()?.contains(form)) return;
    event.preventDefault();
    send(form, event.submitter);
  });

  document.addEventListener("input", (event) => {
    const form = event.target.closest?.("form");
    // With the drawn value back in a field, nothing is left of what it was typed for.
    for (const hidden of form?.querySelectorAll("[data-as-typed]") || []) {
      if (typedFor(form, hidden) === event.target && !typed(event.target)) restoreHidden(hidden);
    }
    if (form && tracked.has(form)) refreshBar();
    const filter = event.target.closest?.("[data-filter]");
    if (filter) filterRows(filter);
  });
  // A keyword's mode turned around, from leaving its list out to counting only its list or back, unticks that list, so what was left out doesn't become the only thing counted.
  function syncSwitch(target) {
    const part = target.closest(`[data-switch="${CSS.escape(target.name)}"]`);
    if (!part) return;
    const { saved, opposites, lists, fresh } = part.dataset;
    const turned = target.value !== saved && [target.value, saved].every((mode) => opposites.split(",").includes(mode));
    const boxes = part.querySelectorAll(lists.split(",").map((name) => `input[name="${name}"]`).join(", "));
    if (turned) {
      for (const box of boxes) box.checked = false;
      part.dataset.turned = "1";
      part.querySelector("[data-cleared]").hidden = false;
      // A member who was left out can't be put straight on the list of those counted, so they aren't there to be ticked.
      if (saved === "ignore") for (const listed of part.querySelectorAll('[data-field="user"]')) listed.hidden = true;
      // Tells the server every tick sent was made after the switch, so one that is ticked again is kept rather than taken for a leftover.
      if (!part.querySelector(`input[name="${fresh}"]`)) part.insertAdjacentHTML("beforeend", `<input type="hidden" name="${fresh}" value="1" data-added>`);
    } else if (part.dataset.turned) {
      // Back from a switch: the saved ticks come back, so saving the saved choice again doesn't quietly drop what it lists.
      for (const box of boxes) box.checked = box.defaultChecked;
      forgetSwitch(part);
    }
  }
  function forgetSwitch(part) {
    delete part.dataset.turned;
    part.querySelector("[data-cleared]").hidden = true;
    for (const listed of part.querySelectorAll('[data-field="user"]')) listed.hidden = false;
    part.querySelector("[data-added]")?.remove();
  }

  document.addEventListener("change", (event) => {
    const form = event.target.closest?.("form");
    if (!form) return;
    syncSwitch(event.target);
    showWhen(form);
    if (tracked.has(form)) refreshBar();
  });

  document.addEventListener("click", (event) => {
    const link = event.target.closest?.("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const toggle = document.getElementById("side-toggle");
    if (toggle && link.closest(".side-nav")) toggle.checked = false;
    if (!dirtyForms().length || link.target === "_blank" || link.hasAttribute("download")) return;
    const url = new URL(link.href, window.location.href);
    if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return;
    event.preventDefault();
    askToLeave(url.href);
  });

  window.addEventListener("beforeunload", (event) => {
    if (!leaving && dirtyForms().length) {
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
  shown = address.pathname + address.search;

  // Back or Forward between addresses this page has shown: what belongs to the address is loaded, and changes that would be lost are asked about first.
  window.addEventListener("popstate", () => {
    const { pathname, search, href } = window.location;
    if (pathname + search === shown) return;
    if (!dirtyForms().length) {
      leaving = true;
      window.location.reload();
      return;
    }
    window.history.pushState(null, "", shown);
    askToLeave(href);
  });

  setUp(document);
})();
