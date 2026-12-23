// Cliquet's renderer: it draws a screen from its tree, and speaks MCP Apps to the host.
//
// This script is the security boundary of every screen. It builds only the elements and
// attributes of the vocabulary Python gives it, with createElement, setAttribute and text
// nodes, and it never parses HTML. An icon is built the same way, from the drawing the server
// sent beside the tree. Forms and links call the app's tools through the host.
// See the builder's views guide and the Screens rules in ARCHITECTURE.md.
(() => {
  "use strict";

  const VOCABULARY = window.CLIQUET_VOCABULARY || {};
  const Chart = window.Chart;
  const html = document.documentElement;
  const root = document.getElementById("screen");
  // The bridge to the host, shared with Cliquet's other trusted pages: see bridge.js.
  const { request, notify } = window.CliquetBridge;
  const FORMAT = VOCABULARY.format;
  // The tool of the server that showed the screen that calls the app.
  const SCREEN_CALL = VOCABULARY.screen_call;

  // What a screen may be made of. The server checked the tree already: this is the second lock.
  const ELEMENTS = new Map(
    Object.entries(VOCABULARY.elements).map(([tag, names]) => [tag, new Set(names)]),
  );
  const GLOBAL = new Set(VOCABULARY.global);
  const VOID = new Set(VOCABULARY.void);
  const SCHEMES = VOCABULARY.link_schemes;
  const OPENS = new Set(["http:", "https:", "mailto:", "tel:"]);
  // Never set, whatever the vocabulary says: they load, run or send something.
  const NEVER = new Set([
    "style", "src", "srcset", "srcdoc", "href", "action", "formaction", "formtarget",
    "formmethod", "target", "ping", "background", "poster", "xlink:href", "xmlns",
  ]);
  // What an icon's parts may be: Lucide's shapes and their geometry, nothing that loads or runs.
  const ICON_PARTS = new Map(
    Object.entries(VOCABULARY.icon_parts).map(([tag, names]) => [tag, new Set(names)]),
  );
  const SVG = "http://www.w3.org/2000/svg";
  const INPUT_TYPES = new Set(VOCABULARY.input_types);
  const BUTTON_TYPES = new Set(VOCABULARY.button_types);
  const MAX_DEPTH = 100;
  // How long a click works before the bar at the top of the screen shows it: a quick one shows
  // nothing, so the bar doesn't flicker on every click.
  const SLOW_MS = 150;
  // How long a typed date stays still before its form lays its view out: typing a year
  // makes a valid date at each digit, and only the last one is wanted.
  const STILL_MS = 500;
  // The keys, beside digits, that change a date field's value as it is typed.
  const EDIT_KEYS = new Set(["Backspace", "Delete", "ArrowUp", "ArrowDown"]);
  // The font of Cliquet's tokens, for what the script draws on a canvas.
  const FONT =
    getComputedStyle(document.documentElement).getPropertyValue("--cq-font").trim() ||
    "system-ui, sans-serif";

  // A form's own methods can be hidden by a field named like them (`reset`, `elements`...):
  // call them from the prototypes instead.
  const ELEMENT = Element.prototype;
  const FORM = HTMLFormElement.prototype;
  const on = (method, target, ...args) => method.apply(target, args);

  // What the script knows about the elements it built, without reading their attributes back.
  // form -> {call, view, args, then, thenResult, picker, timer, typed, ticket}: `thenResult`
  // maps view arguments to fields of the call's result, `picker` if it is sent as it changes,
  // the `timer` that will send it, the date fields `typed` into since it was last sent, and
  // the `ticket` its latest layout took.
  const forms = new WeakMap();
  const viewLinks = new WeakMap(); // a -> {view, args}
  const openLinks = new WeakMap(); // a -> the address it opens
  const laidOpen = new WeakMap(); // details -> whether the layout opened it
  const problems = new WeakMap(); // form -> the alert it shows
  // a tablist of buttons -> {key, tabs, panels, laid}: its tabs, the panel each shows, in
  // order, and the tab the layout selected
  const tabSets = new WeakMap();
  // Whether the browser places a popover by its button itself: see `anchorPopovers`.
  const ANCHORS = typeof CSS !== "undefined" && CSS.supports("anchor-name: --a");
  // The popover button pressed last, and each open popover -> the button that opened it.
  let pressed = null;
  const openers = new WeakMap();
  const busy = new WeakSet(); // the forms whose call is running

  const state = {
    screen: null, // the screen drawn now
    replayed: false, // whether the host's first tool-result came
    ticket: 0, // the latest layout asked for: an older answer is dropped
    // That layout while it runs, as `layOut` was asked for it, with the refusals to say again
    // once it is drawn: {view, args, options, refusals}.
    next: null,
    calls: null, // settles once every action called so far has answered
    charts: [], // {canvas, spec, chart} for each chart on the screen
    grids: [], // each grid on the screen, with its sort, search, filters and page
    tablists: [], // each tablist on the screen, of buttons or of links
    problem: null, // the alert at the top of the screen
    working: 0, // the clicks whose calls run now
    slow: 0, // the timer that shows they work, once they work long enough to notice
    hostShows: false, // whether the host shows it, rather than the bar
  };
  // The slim bar along the top of the screen while a click works: a progress with no value,
  // which cliquet.css runs. Outside the screen's body, which no call rewrites: see `working`.
  const bar = document.createElement("progress");
  bar.className = "s-working";
  bar.hidden = true;
  bar.setAttribute("aria-hidden", "true");
  // The app's bar, over the screen's body: see `takeBar`. `given` is the bar the server sent
  // last, `drawn` the one built, and `tabs` each tab's view.
  const appBar = {
    element: document.createElement("header"),
    given: null,
    drawn: "",
    tabs: new Map(),
    button: null,
    menu: null,
    tucked: false,
    lastY: 0,
  };
  appBar.element.className = "s-appbar";
  appBar.element.hidden = true;
  // Its words are Cliquet's, whatever the app's language.
  appBar.element.lang = "en";
  // Where a view's result keeps the bar, in its `_meta`, which a model never reads.
  const BAR_META = "cliquet/bar";
  // A frame narrower than this draws the bar on two lines, its tabs on the second.
  const NARROW = window.matchMedia("(width < 600px)");
  // How far a scroll goes before the bar tucks its first line away, or brings it back.
  const TUCK_PX = 4;
  // The room the page keeps under the bar's open menu, in pixels.
  const MENU_ROOM = 8;

  // ---------------------------------------------------------------- Talking to the host

  // Shake hands with the host, then wait for the screen it replays.
  function start() {
    // The script sends every form itself: see `runForm`.
    root.addEventListener("submit", (event) => event.preventDefault());
    root.addEventListener("click", onClick);
    root.addEventListener("keydown", onKeyDown);
    root.addEventListener("change", onChange);
    root.addEventListener("beforetoggle", aimPopover, true);
    root.addEventListener("toggle", placePopover, true);
    document.body.append(bar);
    root.before(appBar.element);
    document.addEventListener("pointerdown", closeMenuOutside, true);
    window.addEventListener("scroll", tuckBar, { passive: true });
    if (typeof Chart === "function") {
      Chart.defaults.font.family = FONT;
      Chart.defaults.font.size = 12;
    }
    window.CliquetBridge.start(
      { name: "Cliquet", version: String(FORMAT) },
      { onToolResult, onHostContext: applyHostContext, onShowView },
    ).then((capabilities) => {
      // A page of Cliquet's own may show that a click works at the top of its window, which a
      // long screen in a frame as tall as itself scrolls past: then the renderer tells it.
      state.hostShows = isObject(capabilities) && capabilities.cliquetShowsWork === true;
    });
  }

  // Follow the host's theme. A change of context may leave the theme out.
  function applyHostContext(context) {
    if (!isObject(context)) return;
    const theme = context.theme;
    if ((theme === "light" || theme === "dark") && html.getAttribute("data-theme") !== theme) {
      html.setAttribute("data-theme", theme);
      redrawCharts();
    }
  }

  // Write the renderer's own words, numbers and dates in the app's language, English without a
  // language it knows. The page's lang says it too, for screen readers and hyphens.
  function applyLanguage(code) {
    const known = has(LANGUAGES, code) ? code : "en";
    html.lang = known;
    if (language === LANGUAGES[known]) return;
    language = LANGUAGES[known];
    words = language.words;
    collator = sorting(language.numbers);
    labelStyles = new Map();
  }

  // Give the theme the app's accent, or Cliquet's own without one: tokens.css makes it the
  // accent of the page, lighter in the dark theme.
  function applyAccent(accent) {
    const valid = isAccent(accent);
    if (valid) html.style.setProperty("--s-accent", accent);
    else html.style.removeProperty("--s-accent");
    html.classList.toggle("s-accent", valid);
  }

  // Tell the assistant what the person sees, in Cliquet's own words rather than the app's.
  function tellModel(screen) {
    const args = isObject(screen.arguments) ? screen.arguments : {};
    const text =
      `The person sees the screen ${JSON.stringify(String(screen.view))} of the app ` +
      `${JSON.stringify(String(screen.app ?? ""))}, laid out with the arguments ` +
      `${JSON.stringify(args)}.`;
    request("ui/update-model-context", {
      content: [{ type: "text", text }],
      structuredContent: { view: screen.view, arguments: args },
    }).catch(() => {});
  }

  // ---------------------------------------------------------------- Calls and layouts

  // What the screen says of one of its tools: its kind, its input and, for an action, what
  // its result offers. Empty for a tool the screen doesn't list.
  function toolOf(screen, name) {
    const tools = isObject(screen.tools) ? screen.tools : {};
    return has(tools, name) && isObject(tools[name]) ? tools[name] : {};
  }

  // Call one of the screen's actions or views, in its transaction and through its relay. The
  // bar calls a view the screen may not list, of `kind` view, and maybe as another `role`,
  // outside the screen's transaction, which is its role's.
  function callTool(name, args, { kind = null, role = null } = {}) {
    const screen = state.screen || {};
    const tool = kind ? { kind } : toolOf(screen, name);
    // Cliquet's own go beside the call's arguments, never among the app's: every call of a
    // screen shown in a transaction stays in it, and an action's has a request id.
    const added = {};
    if (typeof screen.transaction === "string" && !role) added.transaction = screen.transaction;
    if (tool.kind === "action") added.request_id = newRequestId();
    // A screen shown by another server than the app's names, in `fixed`, what that server
    // needs to reach the app, such as the app and the role.
    const relay = isObject(screen.relay) ? screen.relay : {};
    const fixed = { ...(isObject(relay.fixed) ? relay.fixed : {}), ...(role ? { role } : {}) };
    // A route sends a kind of call to a tool of its own, which takes the call's name.
    const routes = isObject(relay.routes) ? relay.routes : {};
    const route = has(routes, tool.kind) ? routes[tool.kind] : null;
    if (isObject(route) && typeof route.tool === "string") {
      const call = { ...fixed, ...added, [route.key]: name, arguments: { ...args } };
      return request("tools/call", { name: route.tool, arguments: call });
    }
    // Every other call goes through the server's screen_call, which never reaches a model.
    const call = { ...fixed, ...added, kind: tool.kind, name, arguments: { ...args } };
    return request("tools/call", { name: SCREEN_CALL, arguments: call });
  }

  // Show that a click works, from a form's call to the layout after it, or a link's layout,
  // and return what ends it. The bar shows once the click has worked `SLOW_MS`, until the
  // last one ends, so every app shows it without a loading state of its own. The layout the
  // frame asks for when it opens is Cliquet's, and quiet: it shows nothing.
  function working() {
    if (state.working++ === 0) state.slow = setTimeout(() => showWork(true), SLOW_MS);
    return () => {
      if (--state.working > 0) return;
      clearTimeout(state.slow);
      showWork(false);
    };
  }

  // Show the bar, or tell a host that shows it itself.
  function showWork(shown) {
    if (state.hostShows) notify("cliquet/notifications/working", { working: shown });
    else bar.hidden = !shown;
  }

  // Lay a view out with these arguments and draw the screen it returns. True if it was drawn.
  // `before` runs just before the new screen replaces the old one. A `quiet` layout, the
  // refresh of a screen just opened, shows no problem when the host can't make the call.
  // `scrolled` is the key of a grid that keeps its scroll, whatever rows it shows: see `draw`.
  // `kind` and `role` are the bar's: see `callTool`.
  async function layOut(view, args, options = {}) {
    const { before = null, quiet = false, scrolled = null, ...how } = options;
    const ticket = ++state.ticket;
    const next = { view, args, options, refusals: [] };
    state.next = next;
    let result = null;
    let failure = null;
    try {
      result = await callTool(view, args, how);
      // Drawn while an action runs, the refresh would replace the form or the grid that called
      // it: it waits for the answer too, and is dropped when that lays the view out.
      if (quiet) await state.calls;
    } catch (error) {
      failure = error;
    }
    if (ticket !== state.ticket) return false;
    state.next = null;
    if (failure) {
      if (!quiet) showScreenProblem(`The call couldn't be made: ${failure.message}`);
      return false;
    }
    if (!isObject(result) || result.isError) {
      showScreenProblem(problemText(result));
      return false;
    }
    if (!isScreen(result.structuredContent)) {
      showScreenProblem(`The view ${view} answered without a screen to draw.`);
      return false;
    }
    if (before) before();
    takeBar(result);
    draw(result.structuredContent, scrolled);
    for (const say of next.refusals) say();
    return true;
  }

  // Make the layout running give way: its answer is dropped, as a newer one's would be.
  function dropLayout() {
    state.ticket++;
    state.next = null;
  }

  // Draw the screen the host replays when the frame opens, then lay it out again, once, to
  // show today's data. Later results are drawn as they come.
  function onToolResult(result) {
    const first = !state.replayed;
    state.replayed = true;
    if (!isObject(result) || result.isError) {
      showScreenProblem(problemText(result));
      return;
    }
    const screen = result.structuredContent;
    if (!isScreen(screen)) {
      showScreenProblem("This result has no screen this page can draw. Open the view again.");
      return;
    }
    // The first one's refresh, still running, would draw its screen over this later one.
    if (state.next?.options.quiet) dropLayout();
    takeBar(result);
    draw(screen);
    if (first) layOut(screen.view, screen.arguments, { quiet: true });
  }

  // A form is sent by the script, never by the browser: a host's frame may leave out
  // `allow-forms`, and then the browser sends no form and fires no `submit` event. A click on
  // a form's submit button runs the form instead. Enter in a field needs nothing of its own:
  // the browser presses the form's first submit button, sandbox or not.
  async function runForm(form, submitter) {
    const info = forms.get(form);
    // A picker's new choice goes as soon as it is made: the layout drawn is the latest.
    if (!info || (busy.has(form) && !info.picker) || !state.screen) return;
    if (!form.noValidate && !fieldsOf(form).every((field) => field.reportValidity())) return;
    if (info.call) await submitCall(form, info, submitter);
    else if (info.view !== null) await submitView(form, info, submitter);
  }

  // A `data-call` form: call the tool, then show its refusal or lay the view out again. A link
  // or a picker used meanwhile may have put another form in its place, or none: the answer goes
  // to the form there now, and without one a refusal shows at the top of the screen.
  async function submitCall(form, info, submitter) {
    const { screen } = state;
    const args = { ...info.args, ...readFields(form, submitter, inputSchema(info.call)) };
    const key = formEntries().find(([, one]) => one === form)[0];
    const formNow = () => new Map(formEntries()).get(key);
    const done = setBusy(form, submitter);
    try {
      await callThenLayOut(info.call, args, {
        refused: (text) => {
          const now = formNow();
          if (now) showFormProblem(now, text);
          else showScreenProblem(text);
        },
        kept: () => {
          const now = formNow();
          if (now) {
            clearFormProblem(now);
            on(FORM.reset, now);
          }
        },
        after: (viewArgs, result) => afterCall(screen, info, viewArgs, result),
      });
    } finally {
      done();
    }
  }

  // Call one of the screen's actions, then lay the view out again: `kept` runs first, and
  // `after` makes the view's arguments of those it has and of the call's result. Or hand the
  // refusal's words to `refused`. A form calls so, and a grid, whose key `scrolled` is: it
  // keeps its scroll. True once the view is laid out.
  async function callThenLayOut(name, args, { refused, kept, after, scrolled = null }) {
    const from = state.screen;
    // A layout still running will draw its screen over the refusal: it is said again there.
    const refuse = (text) => {
      refused(text);
      state.next?.refusals.push(() => refused(text));
      return false;
    };
    let result;
    try {
      const call = callTool(name, args);
      state.calls = Promise.allSettled([state.calls, call]).then(() => null);
      result = await call;
    } catch (error) {
      return refuse(`The call couldn't be made: ${error.message}`);
    }
    if (!isObject(result) || result.isError) return refuse(problemText(result));
    if (kept) kept();
    // A layout still running, such as that of a year picked meanwhile, is the one the person
    // waits for: it is asked for again, to show what the call changed. `after` is for the view
    // the call was made from, not for one a link opened since.
    const { screen } = state;
    const next = state.next ?? { view: screen.view, args: screen.arguments, options: {} };
    const viewArgs = after && next.view === from.view ? after(next.args, result) : next.args;
    const options = { ...next.options, quiet: false };
    if (scrolled !== null) options.scrolled = scrolled;
    return layOut(next.view, viewArgs, options);
  }

  // The view's arguments after a form's call: changed by `data-then`, then by the fields of
  // the result `data-then-result` names. A field that is null or missing clears its argument,
  // so the view's default applies. What the result offers is said by the `screen` the form was
  // on, never guessed from the value: its fields, or the whole value as `result`. Values only
  // become arguments.
  function afterCall(screen, info, viewArgs, result) {
    let args = { ...viewArgs, ...info.then };
    const offers = toolOf(screen, info.call).result;
    const value = has(result.structuredContent, "result") ? result.structuredContent.result : null;
    for (const [name, field] of Object.entries(info.thenResult)) {
      let found = null;
      if (offers === "value" && field === "result") found = value;
      else if (offers === "fields" && typeof field === "string" && has(value, field)) {
        found = value[field];
      }
      // A computed key makes an own property, even for `__proto__`, never the prototype.
      if (found === null || found === undefined) delete args[name];
      else args = { ...args, [name]: found };
    }
    return args;
  }

  // A `data-view` form: lay this view out again, or another one, with the form's fields.
  async function submitView(form, info, submitter) {
    const screen = state.screen;
    const here = info.view === "";
    const view = here ? screen.view : info.view;
    const cleared = new Set();
    const fields = readFields(form, submitter, inputSchema(view), cleared);
    const args = { ...(here ? screen.arguments : {}), ...info.args, ...fields };
    // A field the person emptied clears that argument, so a cleared search shows everything.
    for (const name of cleared) if (!has(info.args, name)) delete args[name];
    const done = setBusy(form, submitter);
    const ticket = state.ticket + 1; // the one `layOut` takes
    info.ticket = ticket;
    try {
      const drawn = await layOut(view, args, { before: () => on(FORM.reset, form) });
      // Pickers have no button to press again: when their choice wasn't laid out, they show
      // the one the screen does, so the person can make it again. A grid in the form keeps
      // what the person did to it.
      if (!drawn && info.picker && ticket === state.ticket) unpick(form);
    } finally {
      done();
    }
  }

  // Show a form as busy while its call runs, and return what undoes it. Only the button that
  // sent it shows a spinner, by the fork's spinner.css: a picker, with no button, shows none.
  function setBusy(form, submitter) {
    busy.add(form);
    const pressed = pressing(submitter);
    on(ELEMENT.setAttribute, form, "aria-busy", "true");
    return () => {
      pressed();
      busy.delete(form);
      on(ELEMENT.removeAttribute, form, "aria-busy");
    };
  }

  // Show that a click works on the control pressed, if any, which is disabled and shows a
  // spinner, and return what undoes it: see `working`.
  function pressing(control) {
    const ended = working();
    if (!control) return ended;
    const wasDisabled = control.disabled;
    control.disabled = true;
    control.setAttribute("aria-busy", "true");
    return () => {
      ended();
      control.disabled = wasDisabled;
      control.removeAttribute("aria-busy");
    };
  }

  // Follow a link to a view, or open an address through the host.
  function follow(link) {
    const view = viewLinks.get(link);
    if (view && state.screen) {
      const screen = state.screen;
      const here = view.view === "";
      const args = { ...(here ? screen.arguments : {}), ...view.args };
      layOut(here ? screen.view : view.view, args).finally(working());
      return true;
    }
    const url = openLinks.get(link);
    if (url) {
      request("ui/open-link", { url }).catch(() => {});
      return true;
    }
    return false;
  }

  // A click on one of the screen's tabs or links, or on a form's submit button.
  function onClick(event) {
    const target = event.target instanceof Element ? event.target : null;
    // A popover opens after the click on its button: see `aimPopover`.
    const opener = target ? target.closest("button[popovertarget]") : null;
    if (opener) pressed = opener;
    const tab = target ? target.closest('[role="tab"]') : null;
    if (tab && tabSets.has(tab.parentElement)) {
      event.preventDefault();
      selectTab(tab.parentElement, tabSets.get(tab.parentElement).tabs.indexOf(tab));
      return;
    }
    const button = target ? target.closest("button") : null;
    if (button && button.type === "submit" && forms.has(button.form)) {
      event.preventDefault();
      runForm(button.form, button);
      return;
    }
    const link = target ? target.closest("a") : null;
    if (link && root.contains(link) && follow(link)) event.preventDefault();
  }

  // A form of pickers lays the view out as one of them changes, with all of them, so a choice
  // of year or day is one gesture: see `pickerOf`. A select goes at once, a date as `dated`.
  function onChange(event) {
    const field = event.target;
    const form = field.form;
    const info = forms.get(form);
    if (!info?.picker || field.closest("[data-grid]")) return;
    clearTimeout(info.timer);
    if (field instanceof HTMLSelectElement) sendPickers(form);
    else dated(form, info, field);
  }

  // A date picked in the calendar goes at once. A typed one changes at each digit: it goes once
  // it has been still for `STILL_MS`. An empty or invalid one, or one half typed, goes nowhere.
  function dated(form, info, field) {
    if (!field.value) return;
    if (!info.typed.has(field)) return sendPickers(form);
    // The date being typed overtakes the form's layout still running, which would draw an
    // older date under the person's fingers.
    if (state.next && info.ticket === state.ticket) dropLayout();
    // A layout of another view, or of other arguments, that replaced the form is the screen
    // now. One of the same, such as a refresh, kept the typed date in its own field: send it.
    const shown = JSON.stringify([state.screen.view, state.screen.arguments]);
    info.timer = setTimeout(() => {
      const same = JSON.stringify([state.screen.view, state.screen.arguments]) === shown;
      if (root.contains(form) || same) sendPickers(form);
    }, STILL_MS);
  }

  // Lay a form of pickers out, if all its fields are valid: a picker shows no bubble.
  function sendPickers(form) {
    forms.get(form).typed.clear();
    if (fieldsOf(form).every((field) => field.checkValidity())) runForm(form, null);
  }

  // Give a form of pickers back the choices the screen shows.
  function unpick(form) {
    for (const field of fieldsOf(form)) {
      if (field instanceof HTMLSelectElement) {
        for (const option of field.options) option.selected = option.defaultSelected;
      } else {
        field.value = field.defaultValue;
      }
    }
  }

  // Enter on a focused link follows it, as it would a real one. A key that edits a date field
  // types into it: see `dated`. Tab, Escape or the keys that open its calendar don't. The
  // arrows, Home and End move along a tablist, past its disabled tabs, showing each tab's
  // panel as they reach it.
  function onKeyDown(event) {
    const tab = event.target instanceof Element ? event.target : null;
    const set = tab && tab.getAttribute("role") === "tab" ? tabSets.get(tab.parentElement) : null;
    if (set) {
      const at = set.tabs.indexOf(tab);
      const count = set.tabs.length;
      const keys = {
        ArrowRight: () => openTab(set.tabs, at, 1), ArrowLeft: () => openTab(set.tabs, at, -1),
        Home: () => openTab(set.tabs, -1, 1), End: () => openTab(set.tabs, count, -1),
      };
      if (has(keys, event.key)) {
        event.preventDefault();
        selectTab(tab.parentElement, keys[event.key](), true);
      }
      return;
    }
    const date = event.target instanceof HTMLInputElement && event.target.type === "date";
    if (date && (/^\d$/.test(event.key) || EDIT_KEYS.has(event.key))) {
      forms.get(event.target.form)?.typed.add(event.target);
    }
    if (event.key !== "Enter" || !(event.target instanceof HTMLAnchorElement)) return;
    if (follow(event.target)) event.preventDefault();
  }

  // ---------------------------------------------------------------- Problems

  // The words of a refusal, without the prefixes meant for an agent.
  function problemText(result) {
    let text = textOf(result).trim();
    for (let round = 0; round < 2; round++) {
      text = text.replace(/^(Refused|Denied): /, "").replace(/^In transaction t-[^:]*: /, "");
    }
    return text || "The call didn't work, and said nothing about why.";
  }

  // An alert that shows a problem, in the error tone's soft colours.
  function problemAlert(text) {
    const alert = document.createElement("div");
    alert.className = "s-problem";
    alert.setAttribute("role", "alert");
    alert.setAttribute("data-variant", "error");
    const words = document.createElement("span");
    words.append(text);
    alert.append(words);
    return alert;
  }

  // Show a problem as the form's last child, in place of an earlier one.
  function showFormProblem(form, text) {
    clearFormProblem(form);
    const alert = problemAlert(text);
    problems.set(form, alert);
    on(ELEMENT.append, form, alert);
  }

  // Remove a form's problem, if it shows one.
  function clearFormProblem(form) {
    const alert = problems.get(form);
    if (alert) alert.remove();
    problems.delete(form);
  }

  // Show a problem at the top of the screen, keeping the screen as it is.
  function showScreenProblem(text) {
    if (state.problem) state.problem.remove();
    state.problem = problemAlert(text);
    root.prepend(state.problem);
  }

  // ---------------------------------------------------------------- Fields

  // The input schema of one of the screen's tools.
  function inputSchema(name) {
    const tool = toolOf(state.screen || {}, name);
    return isObject(tool.input) ? tool.input : {};
  }

  // A form's own fields: not those of a grid in it, which the grid reads itself.
  function fieldsOf(form) {
    return Array.from(on(ELEMENT.querySelectorAll, form, "input, select, textarea"))
      .filter((field) => field.closest("form") === form && !field.closest("[data-grid]"));
  }

  // The values of a form's named fields, and of its submitter, converted by the schema. The
  // names of the optional fields left empty go in `cleared`, when it is given.
  function readFields(form, submitter, schema, cleared = new Set()) {
    const values = {};
    for (const field of fieldsOf(form)) {
      const name = field.name;
      if (!name || field.matches(":disabled")) continue;
      const property = propertyOf(schema, name);
      if (field.type === "checkbox") {
        readCheckbox(values, schema, property, field);
      } else if (field.type === "radio") {
        if (field.checked) values[name] = convert(schema, property, field.value);
      } else if (field instanceof HTMLSelectElement && field.multiple) {
        const items = itemsOf(schema, property);
        values[name] = Array.from(field.selectedOptions, (o) => convert(schema, items, o.value));
      } else {
        putText(values, schema, name, field.value, cleared);
      }
    }
    if (submitter && submitter.name) {
      putText(values, schema, submitter.name, submitter.value, cleared);
    }
    return values;
  }

  // A checkbox: true or false for a boolean, the values of the checked ones for a list, else
  // its value only if it is checked.
  function readCheckbox(values, schema, property, field) {
    const types = typesOf(schema, property);
    if (types.has("boolean")) {
      values[field.name] = field.checked;
    } else if (types.has("array")) {
      if (!Array.isArray(values[field.name])) values[field.name] = [];
      const items = itemsOf(schema, property);
      if (field.checked) values[field.name].push(convert(schema, items, field.value));
    } else if (field.checked) {
      values[field.name] = convert(schema, property, field.value);
    }
  }

  // A typed value. Left empty, an optional one is left out, so that its default applies.
  function putText(values, schema, name, raw, cleared) {
    if (raw === "") {
      if (Array.isArray(schema.required) && schema.required.includes(name)) values[name] = "";
      else {
        delete values[name];
        if (cleared) cleared.add(name);
      }
      return;
    }
    values[name] = convert(schema, propertyOf(schema, name), raw);
  }

  // A string from a field, as the type its schema asks for. What doesn't convert is sent as it
  // is, and the server explains.
  function convert(schema, property, raw) {
    const types = typesOf(schema, property);
    if (types.has("string")) return raw;
    const number = raw.trim() === "" ? NaN : Number(raw);
    // A whole number too long for JavaScript to hold keeps its digits as text.
    if (types.has("integer") && /^-?\d+$/.test(raw)) {
      return Number.isSafeInteger(number) ? number : raw;
    }
    if (types.has("number") && Number.isFinite(number)) return number;
    if (types.has("boolean")) {
      if (["true", "on", "1"].includes(raw.toLowerCase())) return true;
      if (["false", "off", "0"].includes(raw.toLowerCase())) return false;
    }
    return raw;
  }

  // A schema node with its `$ref` followed into `$defs`.
  function resolve(schema, node) {
    for (let hops = 0; isObject(node) && typeof node.$ref === "string" && hops < 20; hops++) {
      const found = /^#\/(\$defs|definitions)\/(.+)$/.exec(node.$ref);
      const defs = found && isObject(schema[found[1]]) ? schema[found[1]] : null;
      node = defs && has(defs, found[2]) ? defs[found[2]] : null;
    }
    return isObject(node) ? node : null;
  }

  // The schema of one property of a tool's input.
  function propertyOf(schema, name) {
    const properties = isObject(schema) && isObject(schema.properties) ? schema.properties : {};
    return has(properties, name) ? resolve(schema, properties[name]) : null;
  }

  // Every type a schema node allows, looking through `anyOf`, `oneOf` and `allOf`.
  function typesOf(schema, node, depth = 0) {
    const types = new Set();
    node = resolve(schema, node);
    if (!node || depth > 10) return types;
    for (const type of [node.type].flat()) if (typeof type === "string") types.add(type);
    for (const key of ["anyOf", "oneOf", "allOf"]) {
      if (!Array.isArray(node[key])) continue;
      for (const part of node[key]) {
        for (const type of typesOf(schema, part, depth + 1)) types.add(type);
      }
    }
    return types;
  }

  // The schema of the items of an array property.
  function itemsOf(schema, node, depth = 0) {
    node = resolve(schema, node);
    if (!node || depth > 10) return null;
    if (isObject(node.items)) return resolve(schema, node.items);
    for (const part of [node.anyOf, node.oneOf].flat()) {
      const items = isObject(part) ? itemsOf(schema, part, depth + 1) : null;
      if (items) return items;
    }
    return null;
  }

  // ---------------------------------------------------------------- Drawing

  // Draw a screen in place of the one shown, keeping what the person typed, chose and opened.
  // The grid whose key is `scrolled`, laid out after its own call, keeps its scroll too, even
  // where its rows changed; any other grid that shows other rows is read from its top.
  function draw(screen, scrolled = null) {
    const kept = captureState();
    const context = {
      charts: [],
      grids: [],
      numbers: [],
      stats: new WeakSet(), // the <data> elements that are a stat's number
      tablists: [], // the elements with role="tablist", in the screen's order
      popoverButtons: [], // the buttons with popovertarget, in the screen's order
      icons: isObject(screen.icons) ? screen.icons : {},
      screen, // the screen being drawn: a grid draws the actions its tools list
      // What the person did to each grid, kept for the grid laid out in its place.
      kept: new Map(state.grids.map((grid) => [grid.key, gridState(grid)])),
      scrolled,
    };
    // The grids and charts are built in the screen's language.
    applyLanguage(screen.language);
    const fragment = document.createDocumentFragment();
    buildInto(fragment, screen.body, 0, context);
    // A number is written once its element knows where it is: a child is built first.
    for (const number of context.numbers) writeNumber(number, context.stats.has(number.element));
    for (const item of state.charts) if (item.chart) item.chart.destroy();
    for (const grid of state.grids) grid.watch.disconnect();
    state.screen = screen;
    state.problem = null;
    applyAccent(screen.accent);
    root.replaceChildren(fragment);
    // What a refused part of the tree held never reached the screen.
    state.tablists = context.tablists.filter((tablist) => root.contains(tablist));
    wireTabs(state.tablists);
    anchorPopovers(context.popoverButtons.filter((button) => root.contains(button)));
    // A grid's box scrolls once it is in the page: it goes back to where the person left it.
    for (const grid of context.grids) {
      grid.parts.scroll.scrollTop = grid.top;
      grid.parts.scroll.scrollLeft = grid.left;
    }
    state.charts = context.charts;
    state.grids = context.grids;
    restoreState(kept);
    for (const item of state.charts) item.chart = makeChart(item);
    drawBar(screen.view);
    tellModel(screen);
  }

  // Build a list of tree nodes into a parent, skipping what isn't allowed.
  function buildInto(parent, nodes, depth, context) {
    if (!Array.isArray(nodes)) return;
    for (const node of nodes) {
      const built = build(node, depth, context);
      if (built) parent.append(built);
    }
  }

  // Build one node: text as text, an element only if the vocabulary allows it.
  function build(node, depth, context) {
    if (typeof node === "string") return document.createTextNode(node);
    if (!Array.isArray(node) || typeof node[0] !== "string" || depth > MAX_DEPTH) return null;
    const tag = node[0];
    if (!ELEMENTS.has(tag)) return null;
    const element = document.createElement(tag);
    const withAttributes = isObject(node[1]);
    const attributes = withAttributes ? node[1] : {};
    for (const [name, value] of Object.entries(attributes)) setAllowed(element, tag, name, value);
    // Gathered before its children, so in the screen's order.
    if (element.getAttribute("role") === "tablist") context.tablists.push(element);
    if (tag === "button" && element.hasAttribute("popovertarget")) {
      context.popoverButtons.push(element);
    }
    if (!VOID.has(tag)) buildInto(element, node.slice(withAttributes ? 2 : 1), depth + 1, context);
    wire(element, tag, attributes, context);
    return element;
  }

  // Set an attribute only if the vocabulary allows it on this element, and it is safe.
  function setAllowed(element, tag, name, value) {
    if (typeof name !== "string" || typeof value !== "string") return;
    if (NEVER.has(name) || name.startsWith("on")) return;
    const own = ELEMENTS.get(tag);
    if (!GLOBAL.has(name) && !own.has(name) && !/^aria-[a-z]+$/.test(name)) return;
    if (name === "type" && tag === "input" && !INPUT_TYPES.has(value)) return;
    if (name === "type" && tag === "button" && !BUTTON_TYPES.has(value)) return;
    try {
      element.setAttribute(name, value);
    } catch {
      // A name the DOM refuses is left out, as anything else not allowed.
    }
  }

  // Remember what the script needs from an element it built: a form's call, a link's target,
  // a details' laid-out state, a chart, a number.
  function wire(element, tag, attributes, context) {
    const text = (name) => (typeof attributes[name] === "string" ? attributes[name] : null);
    if (tag === "form") {
      const call = text("data-call");
      const view = text("data-view");
      const picker = !call && view !== null && pickerOf(element);
      if (picker) element.classList.add("s-picker");
      forms.set(element, {
        call: call || null,
        view,
        args: parseObject(text("data-args")),
        then: parseObject(text("data-then")),
        thenResult: parseObject(text("data-then-result")),
        picker,
        timer: undefined,
        typed: new Set(),
        ticket: 0,
      });
    } else if (tag === "a") {
      wireLink(element, text("data-view"), text("data-args"), text("href"));
    } else if (tag === "details") {
      laidOpen.set(element, has(attributes, "open"));
    } else if (tag === "button" && (text("role") === "tab" || text("popovertarget") !== null)) {
      // A tab or a popover's button opens something in the screen: it never sends its form.
      element.type = "button";
    } else if (tag === "data") {
      context.numbers.push({ element, value: text("value"), format: text("data-format") });
    } else if (tag === "dl" && element.classList.contains("stats")) {
      // Its children are built: each part's number is in its first <dd>.
      for (const data of element.querySelectorAll(":scope > div > dd:first-of-type data")) {
        context.stats.add(data);
      }
    }
    const chart = text("data-chart");
    if (chart !== null && ELEMENTS.get(tag).has("data-chart")) {
      prepareChart(element, chart, context);
    }
    const grid = text("data-grid");
    if (grid !== null && ELEMENTS.get(tag).has("data-grid")) {
      prepareGrid(element, grid, context);
    }
    const icon = text("data-icon");
    if (icon !== null && ELEMENTS.get(tag).has("data-icon") && has(context.icons, icon)) {
      element.append(drawIcon(context.icons[icon]));
    }
  }

  // A number as the check reads one: decimal, with an exponent if any, such as 1E+6.
  const NUMBER = /^[-+]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$/;

  // Write a <data>'s value in its format, as a grid writes a cell. As the number of a stat, in
  // the first <dd> of a `<dl class="stats">`, it is written twice: whole from 480 pixels wide,
  // and short below, such as €1.3M, so that three stats fit a phone's row. The layout-only
  // classes show one.
  function writeNumber({ element, value, format }, stat) {
    const number = value !== null && NUMBER.test(value) ? Number(value) : NaN;
    const whole = numberFormat(format)(number);
    if (!stat) {
      element.textContent = whole;
      return;
    }
    const part = (name, written) => {
      const span = document.createElement("span");
      span.className = name;
      span.textContent = written;
      return span;
    };
    // Below a thousand, compact shortens nothing and would only round otherwise: -€4, not -€3.6.
    const short =
      Math.abs(number) < 1000 ? whole : numberFormat(format, { compact: true })(number);
    element.replaceChildren(part("layout-only-wide", whole), part("layout-only-narrow", short));
  }

  // An icon, built from the drawing the server sent beside the tree: Lucide's line, 1em high
  // in the text's colour. Only the shapes and the geometry of ICON_PARTS are built.
  function drawIcon(parts) {
    const svg = document.createElementNS(SVG, "svg");
    const frame = {
      viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "2",
      "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true",
      focusable: "false", class: "s-icon",
    };
    for (const [name, value] of Object.entries(frame)) svg.setAttribute(name, value);
    for (const part of Array.isArray(parts) ? parts : []) {
      if (!Array.isArray(part) || !ICON_PARTS.has(part[0]) || !isObject(part[1])) continue;
      const allowed = ICON_PARTS.get(part[0]);
      const shape = document.createElementNS(SVG, part[0]);
      for (const [name, value] of Object.entries(part[1])) {
        if (!allowed.has(name) || typeof value !== "string") continue;
        if (name === "fill" && value !== "currentColor") continue;
        shape.setAttribute(name, value);
      }
      svg.append(shape);
    }
    return svg;
  }

  // Whether a `data-view` form is sent as its fields change: it has no submit button, and
  // every field is a named picker, a select or a date. Not `month` or `week`: Firefox and
  // Safari show them as text. The check refuses any other form without a submit button. A
  // grid's own fields don't count: the check doesn't see them, and they don't send the form.
  function pickerOf(form) {
    if (on(ELEMENT.querySelector, form, "button:not([type]), button[type=submit]")) return false;
    const fields = fieldsOf(form);
    const picks = (field) => field.name && (field instanceof HTMLSelectElement
      || (field instanceof HTMLInputElement && field.type === "date"));
    return fields.length > 0 && fields.every(picks);
  }

  // A link never gets a real address: it lays out a view, or asks the host to open one. Without
  // an address, it needs the role of a link and a place in the tab order; a link tab keeps its
  // role, which tells screen readers it is one of its tablist's tabs, and is followed the same.
  function wireLink(element, view, args, href) {
    if (view !== null) {
      viewLinks.set(element, { view, args: parseObject(args) });
    } else if (href !== null) {
      const url = linkAddress(href);
      if (!url) return;
      openLinks.set(element, url);
      element.setAttribute("title", url);
    } else {
      return;
    }
    if (element.getAttribute("role") !== "tab") element.setAttribute("role", "link");
    element.setAttribute("tabindex", "0");
  }

  // A web, mail or phone address a link may open, or null.
  function linkAddress(value) {
    const address = value.trim();
    if (!SCHEMES.some((scheme) => address.toLowerCase().startsWith(scheme))) return null;
    try {
      const url = new URL(address);
      return OPENS.has(url.protocol) ? url.href : null;
    } catch {
      return null;
    }
  }

  // ---------------------------------------------------------------- Tabs and popovers

  // Pair each tablist of buttons with the panels that follow it, one for each tab in order,
  // as the check asks: give each its id and the ARIA that ties them, and show the tab the
  // layout selected, or the first.
  function wireTabs(tablists) {
    let count = 0;
    for (const tablist of tablists) {
      const tabs = Array.from(tablist.children);
      const buttons = (tab) => tab instanceof HTMLButtonElement && tab.getAttribute("role") === "tab";
      if (!tabs.length || !tabs.every(buttons)) continue;
      const panels = [];
      let next = tablist.nextElementSibling;
      while (next && panels.length < tabs.length && next.getAttribute("role") === "tabpanel") {
        panels.push(next);
        next = next.nextElementSibling;
      }
      if (panels.length !== tabs.length) continue;
      const key = count++;
      tabs.forEach((tab, at) => {
        const panel = panels[at];
        if (!tab.id) tab.id = `s-tab-${key}-${at}`;
        if (!panel.id) panel.id = `s-panel-${key}-${at}`;
        tab.setAttribute("aria-controls", panel.id);
        panel.setAttribute("aria-labelledby", tab.id);
        panel.tabIndex = 0;
      });
      // A disabled tab is never shown: the layout's choice falls to the first tab enabled.
      const chosen = selectedIndex(tabs);
      const laid = chosen >= 0 && !tabs[chosen].disabled ? chosen : openTab(tabs, -1, 1);
      tabSets.set(tablist, { key: `${key}:${tabs.length}`, tabs, panels, laid });
      selectTab(tablist, laid);
    }
  }

  // The place of the tab that is selected among its tabs, or -1.
  function selectedIndex(tabs) {
    return tabs.findIndex((tab) => tab.getAttribute("aria-selected") === "true");
  }

  // The place of the next tab enabled after `from`, by `step` and round from an end to the
  // other, or of the first tab when every one is disabled.
  function openTab(tabs, from, step) {
    for (let moved = 1; moved <= tabs.length; moved++) {
      const at = (((from + step * moved) % tabs.length) + tabs.length) % tabs.length;
      if (!tabs[at].disabled) return at;
    }
    return 0;
  }

  // Show one tab's panel and hide the others'. Only the tab shown is in the tab order: the
  // arrows reach the others.
  function selectTab(tablist, index, focus = false) {
    const set = tabSets.get(tablist);
    if (!set || index < 0 || index >= set.tabs.length) return;
    set.tabs.forEach((tab, at) => {
      tab.setAttribute("aria-selected", String(at === index));
      tab.tabIndex = at === index ? 0 : -1;
      set.panels[at].hidden = at !== index;
    });
    if (focus) set.tabs[index].focus();
  }

  // The tab each tablist of buttons shows, and the one its layout selected, by its place.
  function tabsShown() {
    const shown = new Map();
    for (const tablist of state.tablists) {
      const set = tabSets.get(tablist);
      if (!set) continue;
      const now = selectedIndex(set.tabs);
      shown.set(set.key, { laid: set.laid, now });
    }
    return shown;
  }

  // Each popover sits by the button that opens it: the fork's dropdown.css places it under
  // the button by CSS anchor positioning, or above it when there is no room below. The
  // script names each button an anchor, and a popover takes its first button's until one
  // opens it: see `aimPopover`.
  function anchorPopovers(buttons) {
    let count = 0;
    const anchored = new Set();
    for (const button of buttons) {
      const popover = document.getElementById(button.getAttribute("popovertarget"));
      if (!popover || !root.contains(popover)) continue;
      const name = `--s-popover-${count++}`;
      button.style.setProperty("anchor-name", name);
      if (anchored.has(popover)) continue;
      anchored.add(popover);
      popover.style.setProperty("position-anchor", name);
    }
  }

  // As a popover opens, anchor it to the button that opens it, of the several that may: the
  // event's source where the browser gives one, else the popover button pressed last, else
  // its first.
  function aimPopover(event) {
    const popover = event.target;
    const last = pressed;
    pressed = null;
    if (event.newState !== "open" || !(popover instanceof HTMLElement)) return;
    const opens = (button) =>
      button instanceof HTMLButtonElement && root.contains(button) &&
      button.getAttribute("popovertarget") === popover.id;
    const button = [event.source, last].find(opens) ||
      root.querySelector(`button[popovertarget="${CSS.escape(popover.id)}"]`);
    if (!button) return;
    openers.set(popover, button);
    const name = button.style.getPropertyValue("anchor-name");
    if (name) popover.style.setProperty("position-anchor", name);
  }

  // Where the browser has no anchor positioning, place a popover as it opens: under the
  // button that opened it, or above it when there is no room below, and inside the frame.
  function placePopover(event) {
    const popover = event.target;
    if (ANCHORS || event.newState !== "open" || !(popover instanceof HTMLElement)) return;
    const button = openers.get(popover);
    if (!button || !root.contains(button)) return;
    const around = button.getBoundingClientRect();
    const { width, height } = popover.getBoundingClientRect();
    const gap = 4;
    const below = around.bottom + gap + height <= window.innerHeight;
    const top = below ? around.bottom + gap : Math.max(gap, around.top - gap - height);
    const left = Math.max(gap, Math.min(around.left, window.innerWidth - width - gap));
    Object.assign(popover.style, { top: `${top}px`, left: `${left}px`, margin: "0" });
  }

  // ---------------------------------------------------------------- The app's bar

  // The app's bar over the screen: its logo and name, a tab for each of the role's views, and
  // a menu of the person's roles and of Cliquet's pages. The server sends it in the `_meta` of
  // a view's result, beside the screen, and the script builds it outside the screen's body,
  // in Cliquet's words, checking each value as a screen's. In the browser it stays at the top
  // of the window, and on a phone scrolling down tucks its first line away; in an assistant it
  // scrolls with the screen. A result without one keeps the last; with none yet, none is drawn.
  function takeBar(result) {
    const meta = isObject(result) && isObject(result._meta) ? result._meta : {};
    if (isObject(meta[BAR_META])) appBar.given = meta[BAR_META];
  }

  // Draw the bar the last result brought, with `view`'s tab the current one. A bar the same as
  // the one drawn is kept, so the tab pressed keeps its focus; a new one, as another role's,
  // gives it to the menu's button when the bar had it.
  function drawBar(view) {
    const given = appBar.given;
    if (!given) return;
    const drawn = JSON.stringify(given);
    if (drawn !== appBar.drawn) {
      const focused = appBar.element.contains(document.activeElement);
      buildBar(given);
      appBar.drawn = drawn;
      if (focused) appBar.button?.focus();
    }
    for (const [tab, name] of appBar.tabs) {
      if (name === view) {
        tab.setAttribute("aria-current", "page");
        showTab(tab);
      } else {
        tab.removeAttribute("aria-current");
      }
    }
  }

  // Build the bar: its logo and name, its tabs when the role has several views, and its menu.
  function buildBar(given) {
    closeMenu(false);
    const browser = given.host === "browser";
    const header = appBar.element;
    header.className = "s-appbar";
    header.classList.toggle("s-appbar-browser", browser);
    appBar.tucked = false;
    appBar.tabs = new Map();
    const pictures = isObject(given.drawings) ? given.drawings : {};
    const picture = (name) => (has(pictures, name) ? drawIcon(pictures[name]) : null);

    // The logo: the app's icon on its accent, as the console's, or its letter.
    const mark = make("span", "s-appbar-mark");
    mark.setAttribute("aria-hidden", "true");
    if (isAccent(given.accent)) {
      mark.classList.add("s-appbar-tinted");
      mark.style.setProperty("--s-appbar-mark", given.accent);
    }
    const logo = isText(given.icon) ? picture(given.icon) : null;
    mark.append(logo || (isText(given.letter) ? given.letter.slice(0, 1) : ""));
    const brand = make("div", "s-appbar-brand");
    brand.append(mark, make("span", "s-appbar-name", isText(given.title) ? given.title : ""));
    const parts = [brand];

    // A tab for each of the role's views, when it has several.
    const views = listOf(given.views);
    header.classList.toggle("s-appbar-tabbed", views.length > 1);
    if (views.length > 1) {
      const nav = make("nav", "s-appbar-tabs");
      nav.setAttribute("aria-label", "Screens");
      for (const { name, label } of views) {
        const tab = pageButton(null, isText(label) ? label : name, () => barView(name));
        appBar.tabs.set(tab, name);
        nav.append(tab);
      }
      parts.push(nav);
    }

    // The menu, when it has an item: a person with one role, on a server with no web pages,
    // has none.
    const roles = roleItems(given, browser, picture);
    const pages = pageItems(given, browser, picture);
    appBar.button = null;
    appBar.menu = null;
    if (roles.length || pages.length) parts.push(buildMenu(roles, pages, picture));
    header.replaceChildren(...parts);
    header.hidden = false;
  }

  // The bar's menu and its button, with the role switch's `roles`, then Cliquet's `pages`.
  function buildMenu(roles, pages, picture) {
    const button = pageButton("s-appbar-button", picture("ellipsis") || "…", () => {
      if (appBar.menu.hidden) openMenu(0);
      else closeMenu(true);
    });
    button.setAttribute("aria-label", "More");
    button.setAttribute("aria-haspopup", "menu");
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-controls", "s-appbar-menu");
    button.addEventListener("keydown", onMenuButtonKey);
    const menu = make("div", "s-appbar-menu");
    menu.id = "s-appbar-menu";
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-label", "More");
    menu.hidden = true;
    menu.addEventListener("keydown", onMenuKey);
    menu.append(...roles);
    if (roles.length && pages.length) {
      const line = make("div", "s-appbar-separator");
      line.setAttribute("role", "separator");
      menu.append(line);
    }
    menu.append(...pages);
    const more = make("div", "s-appbar-more");
    more.append(button, menu);
    appBar.button = button;
    appBar.menu = menu;
    return more;
  }

  // The menu's role switch, for a person with several roles, the current one checked: in the
  // browser, it opens the role's page; in an assistant, it lays the role's first view out as
  // that role, in place. There a role with no view has nothing to show, and isn't offered.
  function roleItems(given, browser, picture) {
    const roles = listOf(given.roles);
    if (roles.length < 2) return [];
    const links = isObject(given.links) && isObject(given.links.roles) ? given.links.roles : {};
    const items = [];
    for (const { name, first_view: first } of roles) {
      const current = name === given.role;
      let go = null;
      if (browser && isText(links[name])) go = () => openPage({ url: links[name] });
      else if (!browser && isText(first)) go = () => barView(first, name);
      if (!current && !go) continue;
      const item = menuItem(`As ${name}`, current ? picture("check") : null, current ? null : go);
      item.setAttribute("role", "menuitemradio");
      item.setAttribute("aria-checked", String(current));
      items.push(item);
    }
    return items;
  }

  // The menu's pages of Cliquet's: Manage for the app's owner, then in the browser the inbox
  // for a role that adds or handles items, named for adding unless the role only handles
  // them, and how to use the app from an AI assistant; in an assistant, the app's page in the
  // browser, on the view shown.
  function pageItems(given, browser, picture) {
    const links = isObject(given.links) ? given.links : {};
    const items = [];
    const offer = (label, icon, go) => items.push(menuItem(label, picture(icon), go));
    if (isText(links.manage)) offer("Manage", "settings", () => openPage({ url: links.manage }));
    if (browser) {
      if (isText(links.inbox)) {
        const label = given.inbox_adds === false ? "Inbox" : "Add to the inbox";
        offer(label, "inbox", () => openPage({ url: links.inbox }));
      }
      offer("Use from your AI assistant", "plug", () => openPage({ dialog: "connect" }));
    } else if (isText(links.page)) {
      offer("Open in browser", "external-link", () => {
        const view = state.screen ? `?view=${encodeURIComponent(state.screen.view)}` : "";
        openPage({ url: links.page + view });
      });
    }
    return items;
  }

  // Lay a view out from the bar, with no arguments, as its role's page opens it: as `role`,
  // when given.
  function barView(view, role = null) {
    layOut(view, {}, { kind: "view", role }).finally(working());
  }

  // Lay out one of the bar's views when the app's page asks, with the arguments it was laid out
  // with, as Back or Forward moved to its step. Only in the browser, and only the bar's.
  function onShowView({ view, arguments: args = {} } = {}) {
    const given = appBar.given;
    if (!isObject(given) || given.host !== "browser" || !isObject(args)) return;
    if (!listOf(given.views).some((one) => one.name === view)) return;
    layOut(view, args, { kind: "view" }).finally(working());
  }

  // One of the menu's items: its words, its icon and what it does, or nothing for the role the
  // screen is shown as. Either closes the menu, back on its button.
  function menuItem(label, icon, go) {
    const mark = make("span", "s-appbar-item-icon");
    if (icon) mark.append(icon);
    const item = pageButton(null, mark, () => {
      closeMenu(true);
      if (go) go();
    });
    item.append(make("span", null, label));
    item.setAttribute("role", "menuitem");
    item.tabIndex = -1;
    return item;
  }

  // Open a page of Cliquet's from the bar: in the browser, the page around the screen opens it
  // in place, or opens its dialog to connect an assistant; in an assistant, the host opens it
  // in the browser.
  function openPage({ url = null, dialog = null }) {
    if (appBar.given.host === "browser") {
      notify("cliquet/notifications/open", url ? { url } : { dialog });
      return;
    }
    const address = url ? linkAddress(url) : null;
    if (address) request("ui/open-link", { url: address }).catch(() => {});
  }

  // Bring a tab into sight in its strip, which scrolls sideways on a phone, without scrolling
  // the window or the page around the frame, as scrolling it into view would.
  function showTab(tab) {
    const strip = tab.parentElement;
    if (tab.offsetLeft < strip.scrollLeft) strip.scrollLeft = tab.offsetLeft;
    const end = tab.offsetLeft + tab.offsetWidth;
    if (end > strip.scrollLeft + strip.clientWidth) strip.scrollLeft = end - strip.clientWidth;
  }

  // The bar's views or roles that name one, from what the server sent.
  function listOf(value) {
    return (Array.isArray(value) ? value : []).filter((one) => isObject(one) && isText(one.name));
  }

  // The menu's items a key moves between.
  function menuItems() {
    return [...appBar.menu.querySelectorAll('[role^="menuitem"]')];
  }

  // Open the menu on its item at `at`, the last for -1. While it is open, the page reaches as
  // far down as the menu, so a host whose frame is as tall as the page shows it whole.
  function openMenu(at) {
    const { button, menu } = appBar;
    menu.hidden = false;
    button.setAttribute("aria-expanded", "true");
    const reach = menu.getBoundingClientRect().bottom + window.scrollY + MENU_ROOM;
    document.body.style.minHeight = `${Math.ceil(reach)}px`;
    const items = menuItems();
    if (items.length) items.at(at).focus();
  }

  // Close the menu, and give its button the focus back when the person closed it.
  function closeMenu(focus) {
    const { button, menu } = appBar;
    if (!menu || menu.hidden) return;
    menu.hidden = true;
    button.setAttribute("aria-expanded", "false");
    document.body.style.minHeight = "";
    if (focus) button.focus();
  }

  // A press anywhere but the menu and its button closes the menu.
  function closeMenuOutside(event) {
    const more = appBar.button ? appBar.button.parentElement : null;
    if (more && !(event.target instanceof Node && more.contains(event.target))) closeMenu(false);
  }

  // The arrows open the menu from its button, on its first item or its last.
  function onMenuButtonKey(event) {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    openMenu(event.key === "ArrowDown" ? 0 : -1);
  }

  // In the menu, the arrows, Home and End move between its items, Escape closes it, and Tab
  // leaves it closed.
  function onMenuKey(event) {
    if (moveAlong(menuItems(), event)) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closeMenu(true);
    } else if (event.key === "Tab") {
      closeMenu(false);
    }
  }

  // Move the focus along a menu's `items` as the arrows, Home and End say, around its ends:
  // whether the key was one of them.
  function moveAlong(items, event) {
    const at = items.indexOf(document.activeElement);
    const moves = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: items.length - 1 };
    if (!has(moves, event.key) || !items.length) return false;
    event.preventDefault();
    items[(moves[event.key] + items.length) % items.length].focus();
    return true;
  }

  // In the browser on a narrow frame, scrolling down tucks the bar's first line away, the logo
  // and the name, keeping its tabs and its menu's button in sight; scrolling up brings the line
  // back. The bar moves, never its room in the page, so the screen never jumps.
  function tuckBar() {
    const y = window.scrollY;
    const moved = y - appBar.lastY;
    appBar.lastY = y;
    const header = appBar.element;
    const tucks = header.classList.contains("s-appbar-browser") &&
      header.classList.contains("s-appbar-tabbed") && NARROW.matches;
    let tucked = appBar.tucked;
    if (!tucks || y <= header.offsetHeight) tucked = false;
    else if (moved > TUCK_PX) tucked = true;
    else if (moved < -TUCK_PX) tucked = false;
    if (tucked === appBar.tucked) return;
    appBar.tucked = tucked;
    header.classList.toggle("s-appbar-tucked", tucked);
    if (tucked) closeMenu(false);
  }

  // ---------------------------------------------------------------- Keeping state

  // Each form of the screen with a key that finds it again in the next layout: the action it
  // calls and the record it is for, or the view it lays out, then its place among forms with the
  // same key.
  function formEntries() {
    const counts = new Map();
    return Array.from(root.querySelectorAll("form"), (form) => {
      const info = forms.get(form) || {};
      let base = info.view != null ? `view:${info.view}` : "form";
      if (info.call) base = `call:${info.call} ${recordOf(form, info)}`;
      const index = counts.get(base) || 0;
      counts.set(base, index + 1);
      return [`${base}#${index}`, form];
    });
  }

  // The record a form's call is for, as the layout names it: the form's own arguments that are
  // one value, and its hidden fields. What the person typed for one never goes to another. A
  // list names none, so that a till's receipt is the same one as its lines grow.
  function recordOf(form, info) {
    const fixed = Object.entries(info.args).filter(([, value]) => typeof value !== "object");
    const hidden = fieldsOf(form).filter((field) => field.type === "hidden");
    return JSON.stringify([...fixed, ...hidden.map((field) => [field.name, field.value])]);
  }

  // Each field of the screen with a key that finds it again in the next layout: its form, its
  // name and, for a choice, its value, then its place among fields with the same key.
  function fieldEntries() {
    const formKeys = new Map(formEntries().map(([key, form]) => [form, key]));
    const entries = [];
    const counts = new Map();
    for (const field of root.querySelectorAll("input, select, textarea")) {
      // A grid keeps what the person did to it itself: see `gridState`.
      if (field.closest("[data-grid]")) continue;
      const form = field.closest("form");
      const choice = field.type === "radio" || field.type === "checkbox" ? field.value : "";
      const where = form ? formKeys.get(form) : "none";
      const base = [where, field.name || field.id, choice].join("\u0001");
      const index = counts.get(base) || 0;
      counts.set(base, index + 1);
      entries.push([`${base}\u0001${index}`, field]);
    }
    return entries;
  }

  // The search and the filters' fields of the screen's grids, each with its key: its grid's,
  // then its column and its label. Only the focus needs them: `gridState` keeps their values.
  function gridFieldEntries() {
    return state.grids.flatMap(({ key, parts }) => {
      const entries = parts.search ? [[`${key}\u0001search`, parts.search]] : [];
      for (const [at, fields] of parts.inputs ?? []) {
        for (const field of fields) {
          entries.push([`${key}\u0001${at}\u0001${field.parentElement.textContent}`, field]);
        }
      }
      return entries;
    });
  }

  // Each details of the screen with its key: its id, else its name and place, else its place.
  function detailsEntries() {
    const counts = new Map();
    return Array.from(root.querySelectorAll("details"), (details) => {
      const id = details.getAttribute("id");
      if (id) return [`id:${id}`, details];
      const base = `name:${details.getAttribute("name") || ""}`;
      const index = counts.get(base) || 0;
      counts.set(base, index + 1);
      return [`${base}#${index}`, details];
    });
  }

  // What kind of field this is, so that a value is only given back to the same kind.
  function kindOf(field) {
    return `${field.tagName}:${field.type}`;
  }

  // The value a field had as laid out: its attributes, not what the person did.
  function laidValue(field) {
    if (field.type === "checkbox" || field.type === "radio") return field.defaultChecked;
    if (field instanceof HTMLSelectElement) {
      const chosen = Array.from(field.options).filter((o) => o.defaultSelected);
      if (chosen.length || field.multiple) return chosen.map((o) => o.value);
      const first = Array.from(field.options).find((o) => !o.disabled);
      return first ? [first.value] : [];
    }
    return field.defaultValue;
  }

  // The value a field has now.
  function currentValue(field) {
    if (field.type === "checkbox" || field.type === "radio") return field.checked;
    if (field instanceof HTMLSelectElement) {
      return Array.from(field.options).filter((o) => o.selected).map((o) => o.value);
    }
    return field.value;
  }

  // Give a field a value it had before.
  function setValue(field, value) {
    if (field.type === "checkbox" || field.type === "radio") field.checked = value;
    else if (field instanceof HTMLSelectElement) {
      for (const option of field.options) option.selected = value.includes(option.value);
    } else field.value = value;
  }

  // What the person changed on the screen: fields, open details, and the field with the focus.
  function captureState() {
    const entries = fieldEntries();
    const focused = [...entries, ...gridFieldEntries()]
      .find(([, field]) => field === document.activeElement);
    const focus = focused ? { key: focused[0], selection: selectionOf(focused[1]) } : null;
    const fields = new Map();
    for (const [key, field] of entries) {
      if (field.type === "radio") continue;
      const laid = laidValue(field);
      const now = currentValue(field);
      if (!same(laid, now)) fields.set(key, { kind: kindOf(field), laid, now });
    }
    const details = new Map();
    for (const [key, element] of detailsEntries()) {
      details.set(key, { laid: laidOpen.get(element), open: element.open });
    }
    return { fields, radios: radioGroups(entries), details, focus, tabs: tabsShown() };
  }

  // The radios of the screen by group, their form and name: the key of the one the layout
  // checked, and of the one checked now. A group is kept only if the layout checks the same.
  function radioGroups(entries) {
    const groups = new Map();
    for (const [key, field] of entries) {
      if (field.type !== "radio") continue;
      const name = key.split("\u0001").slice(0, 2).join("\u0001");
      const group = groups.get(name) || { laid: null, now: null, radios: new Map() };
      group.radios.set(key, field);
      if (field.defaultChecked) group.laid = key;
      if (field.checked) group.now = key;
      groups.set(name, group);
    }
    return groups;
  }

  // Give back what the person changed, where the new layout lays a thing out as the old one
  // did. Where the layout changed it, the new layout wins.
  function restoreState(kept) {
    const entries = fieldEntries();
    for (const [key, field] of entries) {
      const old = kept.fields.get(key);
      if (old && old.kind === kindOf(field) && same(old.laid, laidValue(field))) {
        setValue(field, old.now);
      }
    }
    for (const [name, group] of radioGroups(entries)) {
      const old = kept.radios.get(name);
      if (!old || old.laid !== group.laid || old.now === old.laid) continue;
      if (group.radios.has(old.now)) group.radios.get(old.now).checked = true;
      else if (old.now === null) for (const radio of group.radios.values()) radio.checked = false;
    }
    for (const [key, element] of detailsEntries()) {
      const old = kept.details.get(key);
      if (old && old.laid === laidOpen.get(element)) element.open = old.open;
    }
    // A tablist shows the tab the person chose, while the layout selects the same as before.
    for (const tablist of state.tablists) {
      const set = tabSets.get(tablist);
      const old = set && kept.tabs.get(set.key);
      const usable = old && old.now >= 0 && !set.tabs[old.now].disabled;
      if (usable && old.laid === set.laid && old.now !== set.laid) selectTab(tablist, old.now);
    }
    // Last: a field can take the focus only once its tab, its details or its grid shows it.
    if (!kept.focus) return;
    const field = new Map([...entries, ...gridFieldEntries()]).get(kept.focus.key);
    if (!field) return;
    field.focus({ preventScroll: true });
    restoreSelection(field, kept.focus.selection);
  }

  // Where the caret is in a text field, if it has one.
  function selectionOf(field) {
    try {
      return field.selectionStart === null ? null : [field.selectionStart, field.selectionEnd];
    } catch {
      return null;
    }
  }

  // Put the caret back where it was.
  function restoreSelection(field, selection) {
    if (!selection) return;
    try {
      field.setSelectionRange(selection[0], selection[1]);
    } catch {
      // A field without a caret, such as a number, keeps the browser's.
    }
  }

  // ---------------------------------------------------------------- Charts

  // Make the room a chart is drawn in: a canvas of a fixed height, and a table of its numbers
  // for screen readers. The chart itself is drawn once the screen is in the page.
  function prepareChart(element, raw, context) {
    const spec = parseObject(raw);
    if (!Array.isArray(spec.series)) return;
    if (spec.kind === "scatter") {
      // A scatter has no labels: each of its series has points, each with its own x and y.
      spec.series = spec.series.filter((one) => isObject(one) && Array.isArray(one.points));
      for (const series of spec.series) series.points = series.points.filter(isObject);
    } else {
      if (!Array.isArray(spec.labels)) return;
      spec.series = spec.series.filter((one) => isObject(one) && Array.isArray(one.values));
    }
    const plot = document.createElement("div");
    plot.className = spec.kind === "donut" ? "s-plot s-plot-donut" : "s-plot";
    plot.setAttribute("aria-hidden", "true");
    const canvas = document.createElement("canvas");
    plot.append(canvas);
    const last = element.lastElementChild;
    if (last && last.tagName === "FIGCAPTION") element.insertBefore(plot, last);
    else element.append(plot);
    const axes = chartAxes(spec);
    const labels = chartLabels(spec, axes);
    element.append(chartTable(spec, axes, labels));
    context.charts.push({ canvas, spec, axes, labels, chart: null });
  }

  // A chart's labels, written once in the format its x axis gives them: the x's ticks, the
  // tooltip's title and the screen reader's table all read them.
  function chartLabels(spec, axes) {
    if (spec.kind === "scatter") return [];
    const write = axes.x.label ?? String;
    return spec.labels.map((label) => write(String(label)));
  }

  // The numbers of a chart as a table, hidden from sight but read by screen readers: one row
  // per label, one column per series. A scatter has one row per point instead: its series,
  // its label, its x and its y.
  function chartTable(spec, axes, labels) {
    const formats = seriesFormats(spec, axes);
    const table = document.createElement("table");
    table.className = "s-sr-only";
    if (isText(spec.title)) {
      const caption = document.createElement("caption");
      caption.append(spec.title);
      table.append(caption);
    }
    const cell = (tag, text, scope) => {
      const element = document.createElement(tag);
      if (scope) element.setAttribute("scope", scope);
      element.append(text);
      return element;
    };
    const head = document.createElement("tr");
    const body = document.createElement("tbody");
    if (spec.kind === "scatter") {
      const labelled = spec.series.some((series) =>
        series.points.some((point) => isText(point.label)),
      );
      head.append(cell("th", words.series, "col"));
      if (labelled) head.append(cell("th", words.label, "col"));
      head.append(cell("th", axes.x.title ?? "x", "col"));
      head.append(cell("th", axes.y.title ?? "y", "col"));
      spec.series.forEach((series, index) => {
        for (const point of series.points) {
          const row = document.createElement("tr");
          row.append(cell("th", String(series.name ?? ""), "row"));
          if (labelled) row.append(cell("td", isText(point.label) ? point.label : ""));
          row.append(cell("td", axes.x.write(point.x)), cell("td", formats[index](point.y)));
          body.append(row);
        }
      });
    } else {
      head.append(cell("th", axes.x.title ?? "", "col"));
      for (const series of spec.series) head.append(cell("th", String(series.name ?? ""), "col"));
      labels.forEach((label, index) => {
        const row = document.createElement("tr");
        // A row's name is its label as the x axis writes it, under the same ticks.
        row.append(cell("th", label, "row"));
        spec.series.forEach((series, column) =>
          row.append(cell("td", formats[column](series.values[index]))),
        );
        body.append(row);
      });
    }
    const thead = document.createElement("thead");
    thead.append(head);
    table.append(thead, body);
    // A table grows to its rows whatever its height: a box around it keeps it to one pixel.
    const box = document.createElement("div");
    box.className = "s-sr-only";
    box.append(table);
    return box;
  }

  // Draw every chart again, in the colours of the theme now.
  function redrawCharts() {
    for (const item of state.charts) {
      if (item.chart) item.chart.destroy();
      item.chart = makeChart(item);
    }
  }

  // Draw one chart with Chart.js.
  function makeChart({ canvas, spec, axes, labels }) {
    if (typeof Chart !== "function" || !canvas.isConnected) return null;
    const { kind } = spec;
    const donut = kind === "donut";
    const scatter = kind === "scatter";
    const colours = chartColours(spec);
    const { content } = colours;
    const plugins = [tooltipShadow];
    if (donut) plugins.push(donutTotal(centreFormat(spec.format), content));
    else if (!scatter) plugins.push(crosshair(rgb(content, 0.35), rgb(content, 0.05)));
    return new Chart(canvas, {
      type: scatter ? "scatter" : donut ? "doughnut" : LINES.has(kind) ? "line" : "bar",
      data: { labels, datasets: chartDatasets(spec, colours) },
      plugins,
      options: {
        animation: false,
        responsive: true,
        maintainAspectRatio: false,
        cutout: donut ? "70%" : undefined,
        // A scatter's tooltip shows the point nearest the pointer, and its label.
        interaction: scatter
          ? { mode: "nearest", axis: "xy", intersect: false }
          : { mode: donut ? "nearest" : "index", intersect: donut },
        layout: { padding: { top: 4 } },
        plugins: {
          legend: chartLegend(spec, colours),
          tooltip: chartTooltip(spec, axes, colours),
        },
        scales: chartScales(spec, axes, colours),
      },
    });
  }

  // The kinds of chart that draw every series as a line.
  const LINES = new Set(["line", "area"]);

  // The colours of a chart in the theme now: the text's and the page's, each series' and, for a
  // donut, each slice's.
  function chartColours({ kind, labels, series }) {
    const palette = chartPalette();
    const content = cssColor("--cq-screen-ink");
    // A series with a tone takes its colour and no slot, and the others take theirs by name.
    const slots = colourSlots(series.map((s) => (TONES.has(s.tone) ? null : String(s.name ?? ""))));
    return {
      content,
      ink: rgb(content, 0.7),
      surface: rgb(cssColor("--cq-screen-bg"), 1),
      series: series.map((s, index) =>
        slots[index] === null ? cssColor(toneColour(s.tone)) : palette[slots[index]],
      ),
      // A slice's colour comes from the label the view gave, not the one the axis wrote.
      slices: kind === "donut" ? colourSlots(labels.map(String)).map((slot) => palette[slot]) : [],
    };
  }

  // A chart's series as Chart.js draws them.
  function chartDatasets(spec, colours) {
    return spec.series.map((series, index) => {
      const label = String(series.name ?? "");
      if (spec.kind === "scatter") {
        return { label, data: series.points, ...pointsStyle(spec, colours, index) };
      }
      const base = { label, data: series.values, yAxisID: onY2(series) ? "y2" : "y" };
      if (spec.kind === "donut") return { ...base, ...slicesStyle(colours) };
      const line = LINES.has(spec.kind) || series.kind === "line";
      return { ...base, ...(line ? lineStyle : barStyle)(spec, colours, index) };
    });
  }

  // A point is ringed in the page's colour, so that it stands apart from the lines under it.
  function pointRing(surface) {
    return { pointBorderColor: surface, pointBorderWidth: 2, pointHoverBorderWidth: 2 };
  }

  // How a scatter draws a series: its points are its data, so they are always shown.
  function pointsStyle({ series }, colours, index) {
    const { surface } = colours;
    return {
      backgroundColor: rgb(colours.series[index], 1),
      borderColor: surface,
      ...pointRing(surface),
      pointBorderWidth: 1.5,
      pointRadius: series[index].points.length > 200 ? 3 : 5,
      pointHoverRadius: 7,
    };
  }

  // How a donut draws its one series: a slice for each value, each in its label's colour.
  function slicesStyle({ slices, surface }) {
    return {
      backgroundColor: slices.map((colour) => rgb(colour, 1)),
      borderColor: surface,
      borderWidth: 2,
      hoverOffset: 6,
    };
  }

  // How a line is drawn: one of a chart of lines or of areas, or one over bars.
  function lineStyle({ kind, series }, colours, index) {
    const colour = colours.series[index];
    const area = kind === "area";
    return {
      // A line over bars is drawn on top of them. Chart.js stacks a line apart from bars, and
      // a stack of its own keeps it apart from the other lines too.
      ...(series[index].kind === "line" ? { type: "line", order: -1, stack: `line ${index}` } : {}),
      borderColor: rgb(colour, 1),
      backgroundColor: area ? fading(colour) : rgb(colour, 1),
      // An area fills down to the one under it, and the first to zero.
      fill: area ? (index > 0 ? "-1" : "origin") : false,
      borderWidth: 2.5,
      // A monotone curve never overshoots a point, as a looser one would between two.
      cubicInterpolationMode: "monotone",
      // The points show where the pointer is, and only there, except a lone value, which has
      // no line to show it.
      ...pointRing(colours.surface),
      pointRadius: (context) => (isLonePoint(context) ? 3 : 0),
      pointHoverRadius: 5,
      pointBackgroundColor: rgb(colour, 1),
    };
  }

  // How a series of bars is drawn.
  function barStyle({ kind }, colours, index) {
    const colour = colours.series[index];
    const stacked = kind === "stacked-bar";
    return {
      backgroundColor: rgb(colour, 1),
      hoverBackgroundColor: rgb(colour, 0.85),
      borderColor: colours.surface,
      borderWidth: stacked ? { top: 2 } : 0,
      borderSkipped: "start",
      // Only the end of a bar is rounded: the top one of a stack, or a bar alone.
      borderRadius: stacked ? (context) => (isStackEnd(context) ? 4 : 0) : 4,
      maxBarThickness: 40,
    };
  }

  // A chart's axes as Chart.js draws them; a donut has none. A bar's length is its value, and
  // an area fills from zero, so their axis starts at zero. A line's axis fits its values, and
  // so do a scatter's and the second axis, which only lines use. A scatter's x is a value axis
  // too. An axis's min and max are a span it covers at least: it grows to show the values
  // beyond them.
  function chartScales({ kind, series }, axes, { content, ink }) {
    if (kind === "donut") return {};
    const scatter = kind === "scatter";
    const stacked = kind === "stacked-bar" || (kind === "area" && series.length > 1);
    const grid = rgb(content, 0.08);
    const axis = (id) => {
      const onRight = id === "y2";
      const isValue = id !== "x" || scatter;
      const own = axes[id];
      // Chart.js keeps its default for a key left out, not for one set to undefined.
      return {
        ...(scatter ? { type: "linear" } : {}),
        ...(isValue && Number.isFinite(own.min) ? { suggestedMin: own.min } : {}),
        ...(isValue && Number.isFinite(own.max) ? { suggestedMax: own.max } : {}),
        stacked: stacked && !onRight,
        position: onRight ? "right" : undefined,
        beginAtZero: isValue && kind !== "line" && !scatter && !onRight,
        title: own.title ? { display: true, text: own.title, color: ink } : { display: false },
        // Light dashed lines across, none down, and a solid line along the x axis.
        border: { display: id === "x", color: grid, dash: [4, 4] },
        // The second axis draws no grid of its own: the first one's lines are enough.
        grid: { display: id !== "x" && !onRight, color: grid, drawTicks: false },
        ticks: isValue
          ? {
              color: ink,
              padding: 6,
              maxTicksLimit: TICK_SPACES + 1,
              ...tickPrecision(own.format),
              callback: tickLabels(own.format),
            }
          : { color: ink, padding: 6, autoSkipPadding: 12, maxRotation: 0 },
        ...(isValue ? durationAxis(own.format, TICK_SPACES) : {}),
      };
    };
    // A line on y2 is drawn against a second axis, on the right.
    const right = series.some(onY2);
    return { x: axis("x"), y: axis("y"), ...(right ? { y2: axis("y2") } : {}) };
  }

  // A chart's legend, under it: a donut's items are its slices, and any other's its series.
  function chartLegend({ kind, series }, colours) {
    const donut = kind === "donut";
    return {
      display: donut || series.length > 1,
      position: "bottom",
      onClick: showOnly,
      labels: {
        // Slices are in order already.
        sort: donut ? undefined : bySeries,
        color: colours.ink,
        usePointStyle: true,
        pointStyle: "circle",
        boxWidth: 8,
        boxHeight: 8,
        padding: 14,
        // An area's own colour fades: its item takes the solid one.
        ...(kind === "area"
          ? {
              generateLabels: (chart) =>
                Chart.defaults.plugins.legend.labels.generateLabels(chart).map((item) => {
                  const solid = rgb(colours.series[item.datasetIndex], 1);
                  return { ...item, fillStyle: solid, strokeStyle: solid };
                }),
            }
          : {}),
      },
    };
  }

  // The legend and the tooltip follow the series' order, though a line over bars is drawn last.
  function bySeries(a, b) {
    return a.datasetIndex - b.datasetIndex;
  }

  // A click on an item of the legend shows its series alone, or every series again when it
  // was alone already. Cmd on a Mac, Ctrl elsewhere, with the click adds it to those shown, or
  // takes it away; taking the last one away shows them all. A donut's items are its slices.
  function showOnly(event, item, { chart }) {
    const slices = chart.config.type === "doughnut";
    const count = slices ? chart.data.labels.length : chart.data.datasets.length;
    const at = slices ? item.index : item.datasetIndex;
    const showing = Array.from({ length: count }, (_, i) =>
      slices ? chart.getDataVisibility(i) : chart.isDatasetVisible(i),
    );
    const adding = event.native?.ctrlKey || event.native?.metaKey;
    const alone = showing.every((on, i) => on === (i === at));
    let next = showing.map((on, i) => (adding ? on !== (i === at) : alone || i === at));
    if (!next.some(Boolean)) next = next.map(() => true);
    next.forEach((on, i) => {
      if (on === showing[i]) return;
      if (slices) chart.toggleDataVisibility(i);
      else chart.setDatasetVisibility(i, on);
    });
    chart.update();
  }

  // A chart's tooltip: a card in the theme's colours, with a round dot in each series' colour,
  // or in each slice's.
  function chartTooltip(spec, axes, colours) {
    const { content, surface } = colours;
    const donut = spec.kind === "donut";
    const formats = seriesFormats(spec, axes);
    const dots = {
      labelColor: (item) => {
        const { series, slices } = colours;
        const colour = rgb(donut ? slices[item.dataIndex] : series[item.datasetIndex], 1);
        return { borderColor: colour, backgroundColor: colour };
      },
      labelPointStyle: () => ({ pointStyle: "circle", rotation: 0 }),
    };
    return {
      backgroundColor: surface,
      borderColor: rgb(content, 0.12),
      borderWidth: 1,
      titleColor: rgb(content, 1),
      bodyColor: rgb(content, 0.85),
      titleFont: { weight: "600" },
      titleMarginBottom: 6,
      bodySpacing: 5,
      padding: { x: 12, y: 10 },
      cornerRadius: 8,
      caretSize: 0,
      caretPadding: 10,
      usePointStyle: true,
      boxWidth: 8,
      boxHeight: 8,
      boxPadding: 6,
      itemSort: bySeries,
      callbacks: spec.kind === "scatter"
        ? {
            ...dots,
            title: (items) => items.map((item) => item.raw.label).filter(isText),
            label: (item) =>
              ` ${item.dataset.label}: ${axes.x.write(item.raw.x)}, ` +
              formats[item.datasetIndex](item.raw.y),
          }
        : {
            ...dots,
            // A slice's line names it already.
            ...(donut ? { title: () => "" } : {}),
            label: (item) =>
              ` ${donut ? item.label : item.dataset.label}: ` +
              formats[item.datasetIndex](item.raw),
          },
    };
  }

  // Whether a series is drawn against the second axis: the check lets only a line there.
  function onY2(series) {
    return series.axis === "y2";
  }

  // An area's colour for Chart.js: the series' colour at the top of the chart, fading to
  // nothing at its foot. The chart has no area yet when its first draw is being laid out.
  function fading(colour) {
    return ({ chart }) => {
      const area = chart.chartArea;
      if (!area) return rgb(colour, 0.2);
      const gradient = chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
      gradient.addColorStop(0, rgb(colour, 0.4));
      gradient.addColorStop(1, rgb(colour, 0));
      return gradient;
    };
  }

  // Whether a bar is the end of its stack: the last one shown on its side of zero.
  function isStackEnd({ chart, datasetIndex, dataIndex }) {
    const value = chart.data.datasets[datasetIndex].data[dataIndex];
    if (!Number.isFinite(value) || value === 0) return false;
    return !chart.data.datasets.some(
      (dataset, index) =>
        index > datasetIndex &&
        dataset.type !== "line" &&
        chart.isDatasetVisible(index) &&
        Math.sign(dataset.data[dataIndex]) === Math.sign(value),
    );
  }

  // Whether a point of a line has no value on either side, so that no line reaches it.
  function isLonePoint(context) {
    const data = context.dataset.data;
    const index = context.dataIndex;
    const present = (at) => at >= 0 && at < data.length && Number.isFinite(data[at]);
    return present(index) && !present(index - 1) && !present(index + 1);
  }

  // A soft shadow under the tooltip, drawn just before it: Chart.js has none of its own.
  const tooltipShadow = {
    id: "cliquetTooltipShadow",
    beforeTooltipDraw(chart, { tooltip }) {
      const { ctx } = chart;
      ctx.save();
      ctx.shadowColor = "rgba(0, 0, 0, 0.12)";
      ctx.shadowBlur = 16;
      ctx.shadowOffsetY = 4;
      ctx.fillStyle = tooltip.options.backgroundColor;
      ctx.globalAlpha = tooltip.opacity;
      ctx.beginPath();
      // An older browser has no roundRect: its shadow is square.
      if (typeof ctx.roundRect === "function") {
        ctx.roundRect(tooltip.x, tooltip.y, tooltip.width, tooltip.height, 8);
      } else {
        ctx.rect(tooltip.x, tooltip.y, tooltip.width, tooltip.height);
      }
      ctx.fill();
      ctx.restore();
    },
  };

  // Where the pointer is on a chart with an x axis: a dashed line down a line's points, or a
  // soft band behind a column of bars.
  function crosshair(line, band) {
    return {
      id: "cliquetCrosshair",
      beforeDatasetsDraw(chart) {
        const active = chart.getActiveElements();
        if (active.length === 0) return;
        const { ctx, chartArea: area } = chart;
        const x = active[0].element.x;
        ctx.save();
        if (chart.config.type === "bar") {
          const width = (area.right - area.left) / Math.max(chart.data.labels.length, 1);
          ctx.fillStyle = band;
          ctx.fillRect(x - width / 2, area.top, width, area.bottom - area.top);
        } else {
          ctx.strokeStyle = line;
          ctx.lineWidth = 1;
          ctx.setLineDash([4, 4]);
          ctx.beginPath();
          ctx.moveTo(Math.round(x) + 0.5, area.top);
          ctx.lineTo(Math.round(x) + 0.5, area.bottom);
          ctx.stroke();
        }
        ctx.restore();
      },
    };
  }

  // How a donut writes its total: in its format, and a currency without digits with its cents
  // at most, so that the noise floats leave when added up never shows.
  function centreFormat(format) {
    return numberFormat(format, numberStyle(format)?.currency ? { most: 2 } : {});
  }

  // A donut's total in its middle, large and in the chart's format, with its series' name
  // under it. Both shrink to fit the hole.
  function donutTotal(format, content) {
    return {
      id: "cliquetDonutTotal",
      afterDatasetsDraw(chart) {
        const arc = chart.getDatasetMeta(0).data[0];
        if (!arc) return;
        const dataset = chart.data.datasets[0];
        const total = dataset.data
          .filter((value, index) => Number.isFinite(value) && chart.getDataVisibility(index))
          .reduce((sum, value) => sum + value, 0);
        const room = arc.innerRadius * 1.6;
        const { ctx } = chart;
        const fit = (text, size, weight) => {
          ctx.font = `${weight} ${size}px ${FONT}`;
          const width = ctx.measureText(text).width;
          if (width > room) ctx.font = `${weight} ${Math.floor((size * room) / width)}px ${FONT}`;
        };
        const written = format(total);
        const name = dataset.label;
        const size = Math.min(26, Math.round(arc.innerRadius * 0.36));
        ctx.save();
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        fit(written, size, 700);
        ctx.fillStyle = rgb(content, 1);
        ctx.fillText(written, arc.x, arc.y - (name ? size * 0.35 : 0));
        if (name) {
          fit(name, 12, 400);
          ctx.fillStyle = rgb(content, 0.6);
          ctx.fillText(name, arc.x, arc.y + size * 0.6);
        }
        ctx.restore();
      },
    };
  }

  // A chart's axes, as the view wrote them, each with its title or null, its span, its
  // format, and how it writes its numbers, made once: x, y (also spelled y1) and y2, the second
  // axis. A donut has no axes: its values are in the chart's own format. A scatter's x holds a
  // span of numbers, and every other chart's x holds its labels, which it writes in its format.
  function chartAxes(spec) {
    const of = (key) => (isObject(spec[key]) ? spec[key] : undefined);
    const resolve = (own = {}, labels = false) => ({
      ...own,
      title: isText(own.title) ? own.title : null,
      write: labels ? null : numberFormat(own.format),
      label: labels ? labelWriter(own.format) : null,
    });
    const y = spec.kind === "donut" ? { format: spec.format } : (of("y") ?? of("y1"));
    return { x: resolve(of("x"), spec.kind !== "scatter"), y: resolve(y), y2: resolve(of("y2")) };
  }

  // How each series writes its numbers: in the format of its axis.
  function seriesFormats(spec, axes) {
    return spec.series.map((series) => (onY2(series) ? axes.y2 : axes.y).write);
  }

  // The tones a series may have, each a colour of cliquet.css. No colour of the palette reads
  // as one, in either theme, so a series without a tone never looks like one.
  const TONES = new Set(["success", "warning", "error", "info", "neutral"]);
  // How many colours the palette has, in cliquet.css.
  const PALETTE_SIZE = 7;

  // The palette's slot of each name: a hash of the name, so that a series keeps its colour in
  // every chart of the app, whatever tones the chart uses, and the next free slot when two
  // names meet in one chart. A null name takes no slot.
  function colourSlots(names) {
    const used = new Set();
    return names.map((name) => {
      if (name === null) return null;
      // When every slot is taken, the next names share them.
      if (used.size >= PALETTE_SIZE) used.clear();
      let slot = hash(name) % PALETTE_SIZE;
      while (used.has(slot)) slot = (slot + 1) % PALETTE_SIZE;
      used.add(slot);
      return slot;
    });
  }

  // FNV-1a: a small, stable hash of a string.
  function hash(text) {
    let value = 0x811c9dc5;
    for (let index = 0; index < text.length; index++) {
      value ^= text.charCodeAt(index);
      value = Math.imul(value, 0x01000193);
    }
    return value >>> 0;
  }

  // The chart colours of the theme now, as red, green and blue.
  function chartPalette() {
    return Array.from({ length: PALETTE_SIZE }, (_, index) => cssColor(`--cq-chart-${index + 1}`));
  }

  // The token of a tone's colour in a chart: neutral is a grey that stands apart from the page
  // in both themes.
  function toneColour(tone) {
    return tone === "neutral" ? "--cq-chart-neutral" : `--cq-${tone}`;
  }

  const probe = document.createElement("canvas").getContext("2d", { willReadFrequently: true });

  // A CSS colour variable of the page as [red, green, blue], whatever notation it uses.
  function cssColor(variable) {
    const value = getComputedStyle(html).getPropertyValue(variable).trim();
    probe.clearRect(0, 0, 1, 1);
    probe.fillStyle = "#808080";
    probe.fillStyle = value || "#808080";
    probe.fillRect(0, 0, 1, 1);
    const [red, green, blue] = probe.getImageData(0, 0, 1, 1).data;
    return [red, green, blue];
  }

  // A colour as Chart.js reads it.
  function rgb([red, green, blue], alpha) {
    return `rgba(${red}, ${green}, ${blue}, ${alpha})`;
  }

  // A tick callback for Chart.js: each tick in the format, short, with the fewest decimals
  // that tell the axis's ticks apart, such as 99.2% and 99.4% on an axis from 99% to 100%.
  function tickLabels(format) {
    let seen = null;
    let written = [];
    return (value, index, ticks) => {
      if (ticks !== seen) {
        seen = ticks;
        const values = ticks.map((t) => t.value);
        for (let digits = 0; digits <= 4; digits += 1) {
          const write = numberFormat(format, { tick: digits });
          written = values.map(write);
          if (new Set(written).size === written.length) break;
        }
      }
      return written[index];
    };
  }

  // A number format and the digits it may take after a colon, as Angular's digitsInfo writes
  // them: {minIntegerDigits}.{minFractionDigits}-{maxFractionDigits}, such as
  // currency:EUR:1.0-0, signed with a + before them, such as currency:EUR:+1.0-0. Integer
  // takes none: it is number:1.0-0 already. Nor does duration, a number of seconds written as
  // a length of time: see durationWords.
  const NUMBER_FORMAT =
    /^(?:integer|duration|(number|percent|currency:([A-Z]{3}))(?::(\+?)([1-9])\.([0-6])-([0-6]))?)$/;

  // A number format as Intl reads it: its options; whether it is whole, a percent, a
  // currency or a duration; the digits it fixes, or null when it lets a number show every
  // decimal it has; its sign, which writes + before a positive value when its digits are
  // signed; and the most decimals of a value it shows, or undefined for every one: two more
  // than its digits for a percent, as 0.255 is 25.5%. Null for a format that isn't a number's.
  // A value that rounds to zero is written without a sign: 0, never -0 or +0.
  function numberStyle(format) {
    const found = typeof format === "string" ? NUMBER_FORMAT.exec(format) : null;
    if (!found) return null;
    if (format === "duration") {
      // Its words show whole seconds at most: a duration that rounds to 0 s has no sign.
      return { options: {}, whole: false, percent: false, currency: false, duration: true,
        digits: null, sign: {}, places: 0 };
    }
    const [, kind, currency, signed, integers, least, most] = found;
    const whole = !kind;
    const percent = kind === "percent";
    let options = {};
    if (whole) options = { maximumFractionDigits: 0, signDisplay: "negative" };
    else if (percent) options = { style: "percent" };
    else if (currency) options = { style: "currency", currency };
    const sign = signed ? { signDisplay: "exceptZero" } : {};
    const digits = integers && {
      minimumIntegerDigits: Number(integers),
      minimumFractionDigits: Number(least),
      maximumFractionDigits: Number(most),
      signDisplay: signed ? "exceptZero" : "negative",
    };
    let places;
    if (digits) places = Number(most) + (percent ? 2 : 0);
    else if (whole) places = 0;
    return {
      options, whole, percent, currency: Boolean(currency), duration: false, digits, sign, places,
    };
  }

  // A format with digits steps an axis's ticks by its most decimals at least: whole euros have
  // no tick at €1.50. Integer keeps Chart.js's own steps, as before digits. A duration steps
  // by its own: see durationAxis.
  function tickPrecision(format) {
    const style = numberStyle(format);
    return style?.digits ? { precision: style.places } : {};
  }

  // The most spaces between a value axis's ticks: six ticks at most.
  const TICK_SPACES = 5;

  // The steps of a duration axis, in seconds, from the smallest: each a whole number of the
  // units a duration is written in. Past them, a number of days that is 1, 2 or 5 times a
  // power of ten.
  const DURATION_STEPS = [
    1, 2, 5, 10, 15, 30,
    60, 2 * 60, 5 * 60, 10 * 60, 15 * 60, 30 * 60,
    3600, 2 * 3600, 3 * 3600, 6 * 3600, 12 * 3600,
    86400, 2 * 86400, 7 * 86400, 14 * 86400,
  ];

  // The step of a duration axis from `low` to `high`: the smallest that keeps it to `most`
  // spaces between ticks, once its ends move out to a tick, and that its words still tell
  // apart: an hour at least once they write days, and a minute once they write hours.
  function durationStep(low, high, most) {
    const top = Math.max(Math.abs(low), Math.abs(high));
    const least = top >= 86400 ? 3600 : top >= 3600 ? 60 : 1;
    const fits = (step) =>
      step >= least && Math.ceil(high / step) - Math.floor(low / step) <= most;
    const step = DURATION_STEPS.find(fits);
    if (step) return step;
    for (let power = 86400; ; power *= 10) {
      const days = [1, 2, 5, 10].map((times) => times * power).find(fits);
      if (days) return days;
    }
  }

  // The callbacks of a value axis in the duration format, or none for another format: its
  // ticks fall on whole durations, such as every 15 min or every 6 h, rather than on the
  // decimal steps Chart.js gives a number, and its ends on a tick. `most` is the most spaces
  // between its ticks.
  function durationAxis(format, most) {
    if (!numberStyle(format)?.duration) return {};
    let limits = null;
    return {
      afterDataLimits: (scale) => {
        limits = [scale.min, scale.max];
      },
      afterBuildTicks: (scale) => {
        const [low, high] = limits;
        if (!Number.isFinite(low) || !Number.isFinite(high)) return;
        const step = durationStep(low, high, most);
        const from = Math.floor(low / step);
        const to = Math.ceil(high / step);
        scale.min = from * step;
        scale.max = to * step;
        scale.ticks = Array.from({ length: to - from + 1 }, (_, at) => ({
          value: (from + at) * step,
        }));
      },
    };
  }

  // A function that writes a number in its format. A format with digits rounds to them, half
  // away from zero. Without, a number shows every decimal it has: an uptime of 99.998% reads
  // 99.998%, never 100%, and a currency at least its cents. A whole number is written whole.
  // `most` caps those decimals, for a number worked out, such as an average. A tick is written
  // short, with `tick` decimals at most: see tickLabels. A `compact` number is written short
  // as Intl rounds it, such as €1.3M, whatever the format's digits: see writeNumber.
  function numberFormat(format, { most = MAX_PLACES, tick, compact } = {}) {
    const style = numberStyle(format) ?? numberStyle("number");
    // A duration is written in its own words, the same on an axis, in a stat and on a phone.
    if (style.duration) return durationWords;
    const make = (more) => {
      try {
        return new Intl.NumberFormat(language.numbers, { ...style.options, ...more });
      } catch {
        return new Intl.NumberFormat(language.numbers, { maximumFractionDigits: 2 });
      }
    };
    const written = (formatter) => (value) =>
      Number.isFinite(value) ? formatter.format(value) : "–";
    if (tick !== undefined) {
      return written(make({
        notation: "compact", minimumFractionDigits: 0, maximumFractionDigits: tick, ...style.sign,
      }));
    }
    if (compact) {
      return written(make({
        notation: "compact", maximumFractionDigits: undefined, signDisplay: "negative",
        ...style.sign,
      }));
    }
    if (style.whole) return written(make({}));
    if (style.digits) return written(make(style.digits));
    const least = make({}).resolvedOptions().minimumFractionDigits;
    const made = new Map();
    return (value) => {
      if (!Number.isFinite(value)) return "–";
      const places = Math.max(least, Math.min(most, placesOf(style.percent, value)));
      if (!made.has(places)) {
        made.set(places, make({ minimumFractionDigits: least, maximumFractionDigits: places }));
      }
      return made.get(places).format(value);
    };
  }

  // The most decimals a number is written with.
  const MAX_PLACES = 20;

  // The units a duration is written in, in seconds, from the largest.
  const DURATION_UNITS = [["day", 86400], ["hour", 3600], ["minute", 60], ["second", 1]];

  // A number of seconds written as a length of time, in the app's language: its two largest
  // units that aren't zero, such as 1 h 35 min, 2 d 3 h or 45 s, rounded to the smaller one.
  // A unit that rounds up carries: 3599.6 seconds is 1 h, never 59 min 60 s. A duration that
  // rounds to zero is 0 s, and a negative one takes a minus. Its parts never break apart.
  function durationWords(value) {
    if (!Number.isFinite(value)) return "–";
    const left = Math.abs(value);
    // The largest unit, then the one below it, to which the duration rounds.
    let at = DURATION_UNITS.findIndex(([, size]) => left >= size);
    if (at < 0) at = DURATION_UNITS.length - 1;
    const below = Math.min(at + 1, DURATION_UNITS.length - 1);
    const rounded = Math.round(left / DURATION_UNITS[below][1]) * DURATION_UNITS[below][1];
    // Rounding up reaches the unit above at most, exactly: 59.6 s is 1 min.
    if (at > 0 && rounded >= DURATION_UNITS[at - 1][1]) at -= 1;
    const [unit, size] = DURATION_UNITS[at];
    const first = Math.floor(rounded / size);
    const parts = [`${durationCount(first)}\u00a0${words.units[unit]}`];
    const rest = rounded - first * size;
    if (rest && at + 1 < DURATION_UNITS.length) {
      const [next, nextSize] = DURATION_UNITS[at + 1];
      parts.push(`${durationCount(rest / nextSize)}\u00a0${words.units[next]}`);
    }
    return (value < 0 && rounded ? "-" : "") + parts.join("\u00a0");
  }

  // How each language writes a whole count of a duration's unit, made the first time a screen
  // asks for it: 1,200 d.
  const durationCounts = new Map();

  // A whole count of a duration's unit, in the app's language.
  function durationCount(count) {
    if (!durationCounts.has(language.numbers)) {
      const made = new Intl.NumberFormat(language.numbers, { maximumFractionDigits: 0 });
      durationCounts.set(language.numbers, made);
    }
    return durationCounts.get(language.numbers).format(count);
  }

  // How many decimals a number has, as its format shows it: 0.99998 has three as a percent.
  // The last digits that arithmetic leaves in a float, as in 0.1 + 0.2, are not its own.
  function placesOf(percent, value) {
    const shown = percent ? value * 100 : value;
    const [digits, exponent = "0"] = String(Number(shown.toPrecision(12))).split("e");
    const fraction = (digits.split(".")[1] || "").length;
    return Math.min(MAX_PLACES, Math.max(0, fraction - Number(exponent)));
  }

  // ---------------------------------------------------------------- Languages

  // The words the renderer writes itself, and the locales of its numbers and dates, in each
  // language an app may be written in: see `App(language=...)`. An app's own words are its own.
  const LANGUAGES = {
    en: {
      numbers: "en",
      dates: "en-GB", // 9 Nov 2026
      words: {
        search: "Search…", searchRows: "Search the rows", clearSearch: "Clear the search",
        filters: "Filters", filtersOn: (count) => `Filters, ${count} on`, chips: "Filters on",
        remove: (text) => `Remove ${text}`, colon: ": ", quoted: (text) => `“${text}”`,
        from: "From", to: "To", contains: "Contains", clear: "Clear filters", table: "Table",
        previous: "Previous", next: "Next", first: "First page", last: "Last page",
        shown: (from, to, all) => `${from}–${to} of ${all}`,
        none: "No rows", noMatch: "No row matches. ", yes: "Yes", no: "No",
        total: "Total", avg: "Avg", min: "Min", max: "Max", count: "Count",
        series: "Series", label: "Label", actions: "Actions", more: "More", cancel: "Cancel",
        select: "Select", selectAll: "Select all", unselect: "Clear the selection",
        selected: (count) => `${count} selected`,
        units: { day: "d", hour: "h", minute: "min", second: "s" },
      },
    },
    fr: {
      numbers: "fr",
      dates: "fr", // 9 nov. 2026
      words: {
        search: "Rechercher…", searchRows: "Rechercher dans les lignes",
        clearSearch: "Effacer la recherche", filters: "Filtres",
        filtersOn: (count) => `Filtres, ${count} ${count > 1 ? "actifs" : "actif"}`,
        chips: "Filtres actifs", remove: (text) => `Retirer ${text}`,
        // French sets a colon and its quotes apart with spaces that never break.
        colon: "\u00a0: ", quoted: (text) => `«\u00a0${text}\u00a0»`,
        from: "De", to: "À", contains: "Contient",
        clear: "Effacer les filtres", table: "Tableau", previous: "Précédente",
        next: "Suivante", first: "Première page", last: "Dernière page",
        shown: (from, to, all) => `${from}–${to} sur ${all}`,
        none: "Aucune ligne", noMatch: "Aucune ligne ne correspond. ", yes: "Oui", no: "Non",
        total: "Total", avg: "Moy.", min: "Min", max: "Max", count: "Nombre",
        series: "Série", label: "Libellé", actions: "Actions", more: "Plus", cancel: "Annuler",
        select: "Sélectionner", selectAll: "Tout sélectionner",
        unselect: "Effacer la sélection",
        selected: (count) => `${count} ${count > 1 ? "sélectionnés" : "sélectionné"}`,
        units: { day: "j", hour: "h", minute: "min", second: "s" },
      },
    },
  };
  let language = LANGUAGES.en;
  let words = language.words;
  let collator = sorting(language.numbers);
  let labelStyles = new Map();

  // How a language sorts text: numbers by value, and without case or accents.
  function sorting(locale) {
    return new Intl.Collator(locale, { numeric: true, sensitivity: "base" });
  }

  // A label's format: the kind of label a chart's x axis or a grid's date column shows, and how
  // much of it, short unless it says long. A bare name is short, so date is date:short.
  const LABEL_FORMAT = /^(date|month|weekday)(?::(short|long))?$/;
  const LABEL_NUMBER = /^[0-9]{1,2}$/;
  const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;
  // The part of a date each kind of label names, and the language's own words for it. A month
  // or a weekday alone keeps the language's casing, as French writes nov. and lundi.
  const LABEL_OPTIONS = {
    date: {
      short: { day: "numeric", month: "short", year: "numeric" }, // 9 Nov 2026
      long: { day: "numeric", month: "long", year: "numeric" }, // 9 November 2026
    },
    month: { short: { month: "short" }, long: { month: "long" } },
    weekday: { short: { weekday: "short" }, long: { weekday: "long" } },
  };

  // How the app's language writes one kind of label in one style, made the first time a screen
  // asks for it: a screen with no labelled chart and no date column writes none.
  function labelStyle(kind, style) {
    const key = `${kind}:${style}`;
    if (!labelStyles.has(key)) {
      const options = { ...LABEL_OPTIONS[kind][style], timeZone: "UTC" };
      labelStyles.set(key, new Intl.DateTimeFormat(language.dates, options));
    }
    return labelStyles.get(key);
  }

  // What a label's format writes, and what it reads: a grid's date column reads dates whatever
  // it shows of them. Null for a format that isn't a label's.
  function labelFormat(format, reads) {
    const found = typeof format === "string" ? LABEL_FORMAT.exec(format) : null;
    if (!found) return null;
    const kind = found[1];
    return { reads: reads ?? kind, write: labelStyle(kind, found[2] ?? "short") };
  }

  // The day a label names, as UTC: a date as YYYY-MM-DD, a month as 1 to 12, a weekday as 1 to 7
  // from Monday. Null when the label isn't one its kind reads.
  function labelDay(kind, label) {
    if (kind === "date") {
      const found = ISO_DATE.exec(label);
      if (!found) return null;
      // Not `Date.UTC`, which reads the year 26 as 1926.
      const [year, month, day] = found.slice(1).map(Number);
      const time = new Date(0).setUTCFullYear(year, month - 1, day);
      return Number.isFinite(time) ? time : null;
    }
    if (!LABEL_NUMBER.test(label)) return null;
    const number = Number(label);
    // 2024 begins on a Monday, so its first week reads 1 for Monday and 7 for Sunday.
    if (kind === "weekday") return number >= 1 && number <= 7 ? Date.UTC(2024, 0, number) : null;
    return number >= 1 && number <= 12 ? Date.UTC(2024, number - 1, 1) : null;
  }

  // A label as its format writes it, or `unreadable` when the format doesn't read it.
  function labelText(form, label, unreadable) {
    const day = labelDay(form.reads, label);
    return day === null ? unreadable : form.write.format(day);
  }

  // How a format writes a label, or null for a format that isn't a label's. A label the format
  // doesn't read is left as the view wrote it.
  function labelWriter(format) {
    const form = labelFormat(format);
    if (!form) return null;
    return (label) => labelText(form, label, label);
  }

  // ---------------------------------------------------------------- Grids

  // A grid's rows per page; the most rows a grid shows without search, filters and pages, when
  // it doesn't list its tools; and the most values a text column has to be filtered by ticking
  // them.
  const GRID_PAGE = 25;
  const GRID_SMALL = 10;
  const GRID_TOOLS = ["sort", "search", "filters", "pages"];
  const GRID_CHOICES = 12;
  // How many of a grid's bulk actions its bar shows as buttons: the rest wait in a ⋯ menu.
  const BULK_SHOWN = 3;
  // The title of the group of a grouped grid's rows that have no value of the field.
  const GRID_NONE = "—";
  const GRID_NO_GROUP = Symbol("no group");
  // A text column is a category when each of its values comes back this often, on average.
  const GRID_REPEATS = 4;
  // A cell's text longer than this may be cut short, so it is given whole as a title too.
  const LONG_TEXT = 24;
  const TOTALS = new Set(["sum", "avg", "min", "max", "count"]);
  // The format of a text column that shows another field's text and sorts by its own value.
  const CUSTOM = "custom:";
  // How a number column colours its cells by their sign: signed colours both, negative only the
  // negatives.
  const CELL_TONES = new Set(["signed", "negative"]);
  // The words of a total other than a sum, which the first cell's "Total" names.
  const TOTAL_WORDS = new Set(["avg", "min", "max", "count"]);
  let grids = 0; // gives each grid's filters an id of their own

  // Build a grid from Cliquet's grid format: a table the person sorts, searches, filters and
  // pages through in the browser, on the rows the view sent. Every cell is written as text.
  function prepareGrid(element, raw, context) {
    const spec = parseObject(raw);
    if (!Array.isArray(spec.columns) || !Array.isArray(spec.rows)) return;
    const columns = spec.columns
      .filter((column) => isObject(column) && typeof column.field === "string")
      .map((column, index) => gridColumn(column, index, context.screen));
    if (!columns.length) return;
    const { rows, groups } = gridRows(spec, columns);
    for (const column of columns) column.filter = gridFilter(column, rows);
    const actions = gridActions(spec.actions, context.screen);
    const bulk = actions.filter((action) => action.list !== null);
    keyRows(rows, bulk);
    const grid = {
      key: `${context.grids.length}:${columns.map((c) => c.field).join(",")}`,
      id: `s-grid-${++grids}`,
      columns,
      actions: actions.filter((action) => action.list === null), // each row's own
      bulk, // those of the rows the person selects, in the bar above the table
      selected: new Set(), // the keys of the rows selected
      matching: [], // the rows that pass its search and filters, as last drawn
      rows,
      groups,
      tools: gridTools(spec.tools, rows.length),
      compact: spec.density === "compact",
      icons: context.icons, // the drawings of the icons its bar and its chips show
      sort: null, // {column, direction}, direction "ascending" or "descending"
      search: "",
      filters: new Map(), // a column's index -> a Set of values, {from, to}, or a text
      page: 0,
      open: false,
      parts: {},
      showing: "", // the rows drawn now, by their place in the view's rows
      top: 0, // how far its box is scrolled, down and sideways, to give back once drawn
      left: 0,
      watch: null, // the ResizeObserver of its scrolling box, stopped when the screen goes
    };
    restoreGrid(grid, context.kept.get(grid.key));
    element.append(buildGrid(grid, element.getAttribute("aria-label")));
    context.grids.push(grid);
    renderGrid(grid, context.scrolled === grid.key);
  }

  // A grid's rows, in the view's order, and its groups, by their value of the field it groups
  // by, in the order each first appears: one group of every row, with no title, when it groups
  // none.
  function gridRows(spec, columns) {
    const grouped = typeof spec.group_by === "string";
    const groups = new Map();
    const rows = spec.rows.filter(isObject).map((row, index) => {
      const field = (name) => (name !== null && has(row, name) ? row[name] : null);
      const values = columns.map((c) => cellValue(c, field(c.field)));
      // A custom: column shows the text of another field, and sorts by its own value.
      const shown = columns.map((c, at) =>
        c.custom ? sideText(field(c.custom)) : c.write(values[at]));
      // The address each cell opens, or null, and the detail under it, or "".
      const links = columns.map((c) => (isText(field(c.link)) ? linkAddress(field(c.link)) : null));
      const details = columns.map((c) => sideText(field(c.detail)));
      // Rows with no value of their own share one group, titled with a dash: its key is no
      // text, so a group whose value is a dash stays apart from it.
      const value = row[spec.group_by];
      const key = grouped ? (isText(value) ? value : GRID_NO_GROUP) : null;
      if (!groups.has(key)) {
        const title = key === GRID_NO_GROUP ? GRID_NONE : key;
        groups.set(key, { title, words: fold(title || ""), rows: [] });
      }
      const group = groups.get(key);
      const indent = grouped && [1, 2].includes(row.indent) ? row.indent : 0;
      // A search reads the details too, and a filter its column's cells alone.
      const words = shown.map(fold);
      const searched = [...words, ...details.filter(Boolean).map(fold)];
      const made = {
        index, record: row, values, shown, links, details, words, searched, indent, group,
      };
      group.rows.push(made);
      return made;
    });
    return { rows, groups: [...groups.values()] };
  }

  // Give a key to each row a bulk action takes, which is selected by it: where the action's
  // `when` allows it and the row has the value. Any other row has none. The key is the values
  // the bulk actions take of the row, and its place among the rows that share them, so that it
  // stays selected as the rows move and once the view is laid out again, and two rows that
  // share them are still two.
  function keyRows(rows, bulk) {
    const keyed = [...new Set(bulk.map((action) => action.args[action.list]))];
    const valueOf = (record, field) => (has(record, field) ? record[field] : null);
    const shared = new Map();
    for (const row of rows) {
      const taken = bulk.some((action) =>
        shows(action, row) && has(rowArguments(action, row.record), action.list));
      const values = JSON.stringify(keyed.map((field) => valueOf(row.record, field)));
      const place = shared.get(values) || 0;
      if (taken) shared.set(values, place + 1);
      row.key = taken ? `${values}#${place}` : null;
    }
  }

  // The actions of a grid's rows that the screen lists among its tools, each with its kind,
  // action or view, the words of its button, its icon, its arguments, each from a field of the
  // row, the field that shows it on a row, the question an action asks first, if any, and the
  // argument of a bulk action: an action whose one argument is a list, of the field of each
  // row selected. One the screen doesn't list as of its kind, as one the role may not use,
  // isn't drawn.
  function gridActions(actions, screen) {
    if (!Array.isArray(actions)) return [];
    const kindOf = (action) => (isText(action.call) ? "action" : "view");
    const nameOf = (action) => (isText(action.call) ? action.call : action.view);
    return actions.filter((action) => isObject(action) && isText(action.label)
      && isText(nameOf(action)) && toolOf(screen, nameOf(action)).kind === kindOf(action))
      .map((action) => ({
        kind: kindOf(action),
        name: nameOf(action),
        label: action.label,
        icon: isText(action.icon) ? action.icon : null,
        args: isObject(action.args) ? action.args : {},
        when: isText(action.when) ? action.when : null,
        confirm: isText(action.confirm) && kindOf(action) === "action" ? action.confirm : null,
        list: kindOf(action) === "action" ? listArgument(action.args, toolOf(screen, action.call))
          : null,
      }));
  }

  // The argument a bulk action takes the selected rows' values in, as the check reads it: the
  // one its `args` names, when it takes a list, or null.
  function listArgument(args, tool) {
    const names = isObject(args) ? Object.keys(args) : [];
    if (names.length !== 1 || !isObject(tool.input)) return null;
    const node = plainProperty(tool.input, names[0]);
    return node && node.type === "array" ? names[0] : null;
  }

  // The tools a grid shows: those it lists, or, when it lists none, every tool past a few
  // rows, and only sort for a small grid, which is read at a glance.
  function gridTools(tools, count) {
    if (Array.isArray(tools)) return new Set(GRID_TOOLS.filter((tool) => tools.includes(tool)));
    return new Set(count <= GRID_SMALL ? ["sort"] : GRID_TOOLS);
  }

  // A column of a grid as the script uses it: its kind (number, date or text), how it
  // writes a cell, and how its cells change their value, if they do. A custom: column is text
  // that shows another field: see gridRows.
  function gridColumn(spec, index, screen) {
    const format = typeof spec.format === "string" ? spec.format : "text";
    const custom = format.startsWith(CUSTOM) ? format.slice(CUSTOM.length) || null : null;
    // A label's format is a date column, however much of the date it shows: its cells are the
    // dates they are, so it still sorts and filters by them.
    const dates = labelFormat(format, "date");
    const number = numberStyle(format);
    let kind = "text";
    if (number) kind = "number";
    else if (dates) kind = "date";
    // Without a header, a column reads as its field, as a view's tab does: paid_to is "Paid to".
    const named = spec.field.replace(/_/g, " ");
    const header = typeof spec.header === "string" ? spec.header : capitalized(named);
    let write = cellText;
    if (kind === "number") write = cellNumbers(format);
    else if (dates) write = cellDates(dates);
    // A custom: column has no total and no colours: no format writes its total, and its
    // colours would follow its text, not its value.
    const total = TOTALS.has(spec.total) && !custom ? spec.total : null;
    // An amount coloured by its sign, and a state by a soft badge of its tone.
    const tone = kind === "number" && CELL_TONES.has(spec.tone) ? spec.tone : null;
    const tones =
      kind === "text" && !custom && isObject(spec.tones)
        ? new Map(Object.entries(spec.tones).filter(([, named]) => TONES.has(named)))
        : null;
    return {
      index,
      field: spec.field,
      header,
      format,
      kind,
      number, // how a number column writes its cells: see numberStyle
      write,
      total,
      tone, // signed or negative: how a number column colours its text
      tones, // a text column's values -> the tone of their badge
      custom, // the field of the text a custom: column shows, or null
      link: isText(spec.link) ? spec.link : null, // the field of the address a cell opens
      detail: isText(spec.detail) ? spec.detail : null, // the field of the line under a cell
      edit: gridEdit(spec.edit, screen), // the action that changes a cell's value, or null
      filter: null,
    };
  }

  // The action that changes the value of a column's cells, its argument that takes the new
  // value, the others from the row's fields, and the values it may set: a choice's, from the
  // action's own type, or null for a yes or no. Null when the screen lists no such action, as
  // for a role that may not call it, or its argument is neither: the cells show their values.
  function gridEdit(edit, screen) {
    if (!isObject(edit) || !isText(edit.call) || !isText(edit.arg)) return null;
    const tool = toolOf(screen, edit.call);
    const takes = tool.kind === "action" && isObject(tool.input) ? tool.input : null;
    const edited = takes && editedValues(takes, edit.arg);
    if (!edited) return null;
    const args = isObject(edit.args) ? edit.args : {};
    return { kind: "action", name: edit.call, arg: edit.arg, args, ...edited };
  }

  // What a cell may set the argument `name` of a tool's input to, as the check reads it:
  // {options} for a Literal or an enum, its values with null left out, {options: null} for a
  // bool, or null for any other type. An optional one, `| None`, is the same.
  function editedValues(schema, name) {
    const node = plainProperty(schema, name);
    if (!node) return null;
    if (Array.isArray(node.enum)) {
      const options = node.enum.filter((value) => value !== null);
      return options.length ? { options } : null;
    }
    return node.type === "boolean" ? { options: null } : null;
  }

  // The schema of one property of a tool's input without its `| None`, or null when it is
  // several types.
  function plainProperty(schema, name) {
    const node = propertyOf(schema, name);
    if (!node || !Array.isArray(node.anyOf)) return node;
    const others = node.anyOf.filter((part) => !(isObject(part) && part.type === "null"));
    return others.length === 1 ? resolve(schema, others[0]) : null;
  }

  // A text with its first letter in capitals.
  function capitalized(text) {
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  // A cell's value, as its column's kind reads it: null where it has none.
  function cellValue(column, value) {
    if (column.kind === "number") return Number.isFinite(value) ? value : null;
    if (column.kind === "date") {
      return typeof value === "string" && ISO_DATE.test(value) ? value : null;
    }
    if (typeof value === "string") return value === "" ? null : value;
    return typeof value === "number" || typeof value === "boolean" ? value : null;
  }

  // A function that writes a number cell in its column's format.
  function cellNumbers(format) {
    const write = numberFormat(format);
    return (value) => (value === null ? "" : write(value));
  }

  // How a column writes its date cells in its label's format: the whole date, as date:short
  // writes 9 Nov 2026, or its month or its weekday, as Nov or Mon.
  function cellDates(form) {
    return (value) => (value === null ? "" : labelText(form, value, ""));
  }

  // The text of a field a column names beside its own, such as its detail: text or a number,
  // else "".
  function sideText(value) {
    return typeof value === "string" || Number.isFinite(value) ? String(value) : "";
  }

  // A text cell: true and false read as Yes and No, in the app's language.
  function cellText(value) {
    if (value === null) return "";
    if (typeof value === "boolean") return value ? words.yes : words.no;
    return String(value);
  }

  // Text as a search compares it: without case or accents.
  function fold(text) {
    // French writes its numbers with unbreakable spaces, which a person types as plain ones.
    return text.normalize("NFD").replace(/[̀-ͯ]/g, "").replace(/[\u00a0\u202f]/g, " ")
      .toLowerCase();
  }

  // How a column is filtered, from its kind and its data: from–to for numbers and dates, the
  // values to tick for text with few of them, such as a category, and "contains" for other
  // text, which reads the text a cell shows. Null for a column with nothing to filter.
  function gridFilter(column, rows) {
    const text = column.kind === "text";
    const present = rows.filter((row) =>
      text ? row.shown[column.index] !== "" : row.values[column.index] !== null);
    if (!present.length) return null;
    if (!text) {
      const values = present.map((row) => row.values[column.index]);
      const low = values.reduce((a, b) => (b < a ? b : a));
      const high = values.reduce((a, b) => (b > a ? b : a));
      return low === high ? null : { kind: "range", low, high };
    }
    const values = [...new Set(present.map((row) => row.shown[column.index]))];
    if (values.length < 2) return null;
    if (values.length <= GRID_CHOICES && values.length * GRID_REPEATS <= rows.length) {
      return { kind: "values", values: values.sort(collator.compare) };
    }
    return { kind: "contains" };
  }

  // What the person did to a grid, to give back to the grid laid out in its place.
  function gridState(grid) {
    const filters = new Map();
    for (const [at, filter] of grid.filters) {
      if (filter instanceof Set) filters.set(at, new Set(filter));
      else filters.set(at, isObject(filter) ? { ...filter } : filter);
    }
    const { sort, search, page, open, showing } = grid;
    const { scrollTop: top, scrollLeft: left } = grid.parts.scroll;
    const selected = new Set(grid.selected);
    return { sort, search, filters, page, open, showing, top, left, selected };
  }

  // Give a grid what the person did to the one in its place before, where it still has the
  // tool and its columns still filter the same way, and the rows they selected that it still
  // has.
  function restoreGrid(grid, kept) {
    if (!kept) return;
    if (grid.bulk.length) {
      const keys = new Set(grid.rows.map((row) => row.key));
      grid.selected = new Set([...kept.selected].filter((key) => keys.has(key)));
    }
    const tools = grid.tools;
    if (tools.has("sort")) grid.sort = kept.sort;
    if (tools.has("search")) grid.search = kept.search;
    if (tools.has("pages")) grid.page = kept.page;
    Object.assign(grid, { showing: kept.showing, top: kept.top, left: kept.left });
    if (!tools.has("filters")) return;
    grid.open = kept.open;
    for (const [at, filter] of kept.filters) {
      const kind = grid.columns[at] && grid.columns[at].filter && grid.columns[at].filter.kind;
      if (kind === "values" && filter instanceof Set) {
        const values = new Set(grid.columns[at].filter.values);
        grid.filters.set(at, new Set([...filter].filter((value) => values.has(value))));
      } else if (kind === "range" && isObject(filter)) grid.filters.set(at, filter);
      else if (kind === "contains" && typeof filter === "string") grid.filters.set(at, filter);
    }
  }

  // A small helper: an element of this tag with these classes, and its text or child, if any.
  function make(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.append(text);
    return element;
  }

  // A button that does something in the page, never a form's submit.
  function pageButton(className, text, onPress) {
    const button = make("button", className, text);
    button.type = "button";
    button.addEventListener("click", onPress);
    return button;
  }

  // Build a grid's parts: its search and filters, a table that scrolls in its own box with its
  // header row and its first column pinned, and its pages, each as its tools say. `renderGrid`
  // fills in the rows.
  function buildGrid(grid, label) {
    const { parts, tools } = grid;
    const box = make("div", "s-grid");
    // Enter in the grid's own fields never sends a form the grid sits in.
    box.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && event.target instanceof HTMLInputElement) event.preventDefault();
    });
    const filtered = tools.has("filters") ? grid.columns.filter((column) => column.filter) : [];
    const bar = make("div", "s-grid-bar");
    if (tools.has("search")) bar.append(searchField(grid));
    if (filtered.length) bar.append(filtersToggle(grid));
    if (bar.childElementCount) box.append(bar);
    if (filtered.length) {
      // Each filter on shows under the bar, panel open or closed, as a chip that removes it.
      parts.chips = make("div", "s-grid-chips");
      parts.chips.setAttribute("role", "group");
      parts.chips.setAttribute("aria-label", words.chips);
      parts.panel = filterPanel(grid, filtered);
      box.append(parts.chips, parts.panel);
    }
    if (grid.bulk.length) box.append(selectionBar(grid));
    box.append(scrollBox(grid, label || words.table));
    // How many rows show, said aloud as a search or a filter changes them: in sight with the
    // pages, and to a screen reader alone without them.
    if (tools.has("pages") || tools.has("search") || parts.toggle) {
      parts.shown = make("span", tools.has("pages") ? "s-grid-shown" : "s-grid-shown s-sr-only");
      parts.shown.setAttribute("aria-live", "polite");
    }
    if (tools.has("pages")) box.append(gridPager(grid));
    else if (parts.shown) box.append(parts.shown);
    return box;
  }

  // A grid's search: a field of its own, with a magnifier and a button that empties it, set
  // apart from the Filters button, so that nobody takes the button for its submit.
  function searchField(grid) {
    const { parts } = grid;
    const search = make("input");
    search.type = "search";
    search.placeholder = words.search;
    search.setAttribute("aria-label", words.searchRows);
    search.value = grid.search;
    const searched = () => {
      grid.search = search.value;
      renderFirstPage(grid);
    };
    search.addEventListener("input", searched);
    parts.unsearch = pageButton("ghost small icon s-grid-unsearch", "", () => {
      search.value = "";
      searched();
      search.focus();
    });
    parts.unsearch.setAttribute("aria-label", words.clearSearch);
    parts.unsearch.append(...gridIcon(grid, "x"));
    const field = make("label", "s-grid-search");
    field.append(...gridIcon(grid, "search"), search, parts.unsearch);
    parts.search = search;
    return field;
  }

  // The button that opens a grid's filters, with how many are on.
  function filtersToggle(grid) {
    const { parts } = grid;
    const toggle = pageButton("ghost small s-grid-toggle", "", () => {
      grid.open = !grid.open;
      renderGrid(grid);
    });
    toggle.setAttribute("aria-controls", `${grid.id}-filters`);
    parts.count = make("span", "badge s-grid-count");
    // A phone shows the icon and the count alone: cliquet.css hides the word from sight only.
    const word = make("span", "s-grid-word", words.filters);
    toggle.append(...gridIcon(grid, "funnel"), word, parts.count);
    parts.toggle = toggle;
    return toggle;
  }

  // The box a grid's table scrolls in.
  function scrollBox(grid, label) {
    const { parts } = grid;
    const scroll = make("div", "layout-scroll-x s-grid-scroll", gridTable(grid));
    // A box that scrolls is reached by the keyboard, to scroll it with the arrows.
    scroll.tabIndex = 0;
    scroll.setAttribute("role", "region");
    scroll.setAttribute("aria-label", label);
    // Each edge the table scrolls under shows a shadow: on the left, the pinned column's
    // border; on the right, a sign that more columns wait there.
    const edges = () => {
      const left = Math.abs(scroll.scrollLeft);
      scroll.classList.toggle("s-grid-scrolled", left > 0);
      scroll.classList.toggle("s-grid-more", left + scroll.clientWidth < scroll.scrollWidth - 1);
    };
    scroll.addEventListener("scroll", edges);
    // A group's title is pinned just under the header row, as tall as cliquet.css is told.
    grid.watch = new ResizeObserver(() => {
      edges();
      scroll.style.setProperty("--s-grid-head", `${parts.head.getBoundingClientRect().height}px`);
    });
    grid.watch.observe(scroll);
    grid.watch.observe(parts.head);
    parts.scroll = scroll;
    return scroll;
  }

  // A grid's table without its rows: the row of its headers, and one of totals when a column
  // has one.
  function gridTable(grid) {
    const { parts } = grid;
    // A compact grid has the short rows of a small table.
    const table = make("table", grid.compact ? "small" : "");
    const head = make("tr");
    parts.headers = grid.columns.map((column) => headerCell(grid, column));
    head.append(...parts.headers);
    // The actions' column has no header of its own, and no sort: its name is for screen readers.
    if (grid.actions.length) {
      const th = make("th", "s-grid-actions");
      th.setAttribute("scope", "col");
      th.setAttribute("aria-label", words.actions);
      head.append(th);
    }
    parts.head = make("thead", "", head);
    table.append(parts.head);
    parts.bodies = [];
    if (grid.columns.some((column) => column.total)) {
      parts.totals = make("tr");
      table.append(make("tfoot", "", parts.totals));
    }
    return table;
  }

  // The header of a grid's column, a button when the grid sorts.
  function headerCell(grid, column) {
    const { parts } = grid;
    const th = make("th", column.kind === "number" ? "layout-end" : "");
    th.setAttribute("scope", "col");
    // The first header ticks every row the search and the filters leave, on every page.
    if (column.index === 0 && grid.bulk.length) {
      parts.all = tick(words.selectAll, () => {
        const matching = grid.matching.filter((row) => row.key !== null);
        const all = matching.every((row) => grid.selected.has(row.key));
        for (const row of matching) {
          if (all) grid.selected.delete(row.key);
          else grid.selected.add(row.key);
        }
        renderSelection(grid);
      });
      th.append(parts.all);
    }
    if (grid.tools.has("sort")) {
      const sort = pageButton("s-grid-sort", column.header, () => sortBy(grid, column.index));
      const arrow = make("span", "s-grid-arrow");
      arrow.setAttribute("aria-hidden", "true");
      sort.append(arrow);
      th.append(sort);
    } else {
      th.append(column.header);
    }
    return th;
  }

  // A grid's pager: which of its rows show, and buttons to its other pages.
  function gridPager(grid) {
    const { parts } = grid;
    const pager = make("div", "s-grid-pager", parts.shown);
    if (grid.rows.length > GRID_PAGE) {
      // Each page button is a chevron named by its label, which a script's click reads too.
      const turn = (name, word, to) => {
        const kind = `outline small icon s-grid-page ${name}`;
        const button = pageButton(kind, "", () => {
          grid.page = to(grid);
          renderGrid(grid);
        });
        button.setAttribute("aria-label", word);
        button.title = word;
        return button;
      };
      parts.previous = turn("s-grid-previous", words.previous, (g) => g.page - 1);
      parts.next = turn("s-grid-next", words.next, (g) => g.page + 1);
      parts.pages = make("div", "group");
      // A grid of more than two pages also goes straight to its first and its last.
      if (grid.rows.length > 2 * GRID_PAGE) {
        parts.first = turn("s-grid-first", words.first, () => 0);
        parts.last = turn("s-grid-last", words.last, () => Infinity);
        parts.pages.append(parts.first, parts.previous, parts.next, parts.last);
      } else {
        parts.pages.append(parts.previous, parts.next);
      }
      pager.append(parts.pages);
    }
    parts.pager = pager;
    return pager;
  }

  // The drawing of an icon a grid shows, as a list to append: none when the screen lacks it.
  function gridIcon(grid, name) {
    return has(grid.icons, name) ? [drawIcon(grid.icons[name])] : [];
  }

  // A checkbox that selects rows, named for screen readers and a script's click.
  function tick(name, onChange) {
    const box = make("input", "s-grid-tick");
    box.type = "checkbox";
    box.setAttribute("aria-label", name);
    box.addEventListener("change", onChange);
    return box;
  }

  // The bar of a grid's selected rows, over its table while it has some: how many, a button
  // that clears them, and the bulk actions, a few as buttons and the rest in a ⋯ menu.
  function selectionBar(grid) {
    const { parts } = grid;
    const bar = make("div", "s-grid-selection");
    parts.selected = make("span", "s-grid-selected");
    parts.selected.setAttribute("aria-live", "polite");
    const clear = pageButton("ghost small icon", "", () => {
      grid.selected.clear();
      renderSelection(grid);
      parts.all.focus();
    });
    clear.setAttribute("aria-label", words.unselect);
    clear.title = words.unselect;
    clear.append(...gridIcon(grid, "x"));
    const acts = actionControls(grid, grid.bulk, {
      buttons: BULK_SHOWN,
      id: `${grid.id}-bulk`,
      named: (text) => text,
      run: (action, control) => runBulk(grid, action, control),
    });
    parts.bulk = acts.shown;
    parts.bulkMore = acts.more;
    bar.append(parts.selected, clear, acts.element);
    bar.hidden = true;
    parts.selection = bar;
    return bar;
  }

  // Show how many of a grid's rows are selected, on its bar and in every box that ticks them,
  // the bulk actions that at least one of them allows, and the header's box: ticked when
  // every row that passes the search and the filters is, and neither when some are.
  function renderSelection(grid) {
    const { parts } = grid;
    if (!grid.bulk.length) return;
    const selected = grid.rows.filter((row) => grid.selected.has(row.key));
    for (const row of grid.rows) if (row.tick) row.tick.checked = grid.selected.has(row.key);
    const matching = grid.matching.filter((row) => row.key !== null);
    const ticked = matching.filter((row) => grid.selected.has(row.key)).length;
    parts.all.checked = ticked > 0 && ticked === matching.length;
    parts.all.indeterminate = ticked > 0 && ticked < matching.length;
    parts.all.disabled = !matching.length;
    parts.selection.hidden = !selected.length;
    parts.selected.textContent = words.selected(selected.length);
    for (const [action, control] of parts.bulk) {
      control.hidden = !selected.some((row) => shows(action, row));
    }
    if (parts.bulkMore) {
      const others = grid.bulk.slice(BULK_SHOWN);
      parts.bulkMore.hidden = others.every((action) => parts.bulk.get(action).hidden);
    }
  }

  // The panel of a grid's filters, behind its Filters button: one for each column that has one.
  function filterPanel(grid, columns) {
    const { parts } = grid;
    const panel = make("div", "s-grid-panel");
    panel.id = `${grid.id}-filters`;
    panel.setAttribute("role", "group");
    panel.setAttribute("aria-label", words.filters);
    const fields = make("div", "s-grid-fields");
    parts.inputs = new Map(); // a column's index -> the panel's fields of its filter
    for (const column of columns) {
      const { kind } = column.filter;
      const fieldset = make("fieldset", "", make("legend", "", column.header));
      if (kind === "values") fieldset.append(valuesFilter(grid, column));
      else if (kind === "range") fieldset.append(rangeFilter(grid, column));
      else fieldset.append(containsFilter(grid, column));
      parts.inputs.set(column.index, fieldset.querySelectorAll("input"));
      fields.append(fieldset);
    }
    parts.clear = pageButton("ghost small", words.clear, () => clearGrid(grid));
    const actions = make("div", "layout-row layout-end", parts.clear);
    panel.append(fields, actions);
    return panel;
  }

  // A filter by a column's values, to tick.
  function valuesFilter(grid, column) {
    const chosen = grid.filters.get(column.index) || new Set();
    grid.filters.set(column.index, chosen);
    const choices = make("div", "s-grid-choices");
    for (const value of column.filter.values) {
      const box = make("input");
      box.type = "checkbox";
      box.checked = chosen.has(value);
      box.addEventListener("change", () => {
        if (box.checked) chosen.add(value);
        else chosen.delete(value);
        renderFirstPage(grid);
      });
      const label = make("label", "s-grid-choice");
      label.append(box, value);
      choices.append(label);
    }
    return choices;
  }

  // A filter from one value to another, for numbers and dates.
  function rangeFilter(grid, column) {
    const range = grid.filters.get(column.index) || { from: "", to: "" };
    grid.filters.set(column.index, range);
    const bounds = make("div", "layout-stack layout-gap-2");
    for (const [end, word] of [["from", words.from], ["to", words.to]]) {
      const input = boundInput(column, end);
      input.value = range[end];
      input.addEventListener("input", () => {
        range[end] = input.value;
        renderFirstPage(grid);
      });
      const label = make("label", "s-grid-bound");
      label.append(make("span", "", word), input);
      bounds.append(label);
    }
    return bounds;
  }

  // The field of one end of a range, "from" or "to", which hints at the column's least value or
  // its most.
  function boundInput({ kind, number, filter }, end) {
    const input = make("input");
    if (kind === "date") {
      input.type = "date";
      input.min = filter.low;
      input.max = filter.high;
      return input;
    }
    input.type = "number";
    input.step = "any";
    const shown = end === "from" ? filter.low : filter.high;
    if (number.duration) {
      // A duration is typed in whole minutes, from the minute its least value is in to the one
      // its most reaches: 95 min.
      const minutes = (end === "from" ? Math.floor : Math.ceil)(shown / 60);
      input.placeholder = `${minutes} ${words.units.minute}`;
    } else {
      // A percent reads as people write it, without a float's last digits: 7, not
      // 7.000000000000001.
      input.placeholder = String(number.percent ? Number((shown * 100).toPrecision(12)) : shown);
    }
    return input;
  }

  // A filter by what a column's text contains.
  function containsFilter(grid, column) {
    const input = make("input");
    input.type = "text";
    input.value = grid.filters.get(column.index) || "";
    input.addEventListener("input", () => {
      grid.filters.set(column.index, input.value);
      renderFirstPage(grid);
    });
    const label = make("label", "s-grid-bound");
    label.append(make("span", "", words.contains), input);
    return label;
  }

  // Sort a grid by a column: ascending, then descending, then as the view sent it.
  function sortBy(grid, column) {
    const sort = grid.sort;
    if (!sort || sort.column !== column) grid.sort = { column, direction: "ascending" };
    else if (sort.direction === "ascending") grid.sort = { column, direction: "descending" };
    else grid.sort = null;
    renderFirstPage(grid);
  }

  // Clear a grid's search and filters.
  function clearGrid(grid) {
    grid.search = "";
    if (grid.parts.search) grid.parts.search.value = "";
    for (const at of grid.filters.keys()) clearFilter(grid, at);
    renderFirstPage(grid);
  }

  // Clear one column's filter, and its fields in the panel. The panel's fields hold on to the
  // filter's set of values or its range, so those are emptied in place.
  function clearFilter(grid, at) {
    const filter = grid.filters.get(at);
    if (filter instanceof Set) filter.clear();
    else if (isObject(filter)) Object.assign(filter, { from: "", to: "" });
    else grid.filters.set(at, "");
    for (const input of grid.parts.inputs?.get(at) ?? []) {
      if (input.type === "checkbox") input.checked = false;
      else input.value = "";
    }
  }

  // The filters that narrow a grid's rows now, each as its column's index and the words of
  // its chip: "Category: Food, Rent", "Amount: €2.00–€20.00", "Paid to: “shop”".
  function filtersOn(grid) {
    const on = [];
    // In the columns' order, whatever order they were set in.
    for (const column of grid.columns) {
      const at = column.index;
      const filter = grid.filters.get(at);
      let shown = null;
      if (filter instanceof Set) {
        // The values in the panel's order, whatever order they were ticked in.
        const values = column.filter.values.filter((value) => filter.has(value));
        if (values.length) shown = values.join(", ");
      } else if (isObject(filter)) {
        // A bound that reads as no value narrows nothing, so it shows nothing either.
        const [from, to] = rangeOf(column, filter).map((b) => b !== null && bound(column, b));
        if (from && to) shown = `${from}–${to}`;
        else if (from) shown = `≥ ${from}`;
        else if (to) shown = `≤ ${to}`;
      } else if (typeof filter === "string" && filter.trim()) {
        shown = words.quoted(filter.trim());
      }
      if (shown !== null) on.push({ at, text: `${column.header}${words.colon}${shown}` });
    }
    return on;
  }

  // A range's bound as its chip writes it: in its column's format, a date always in full and
  // short, as 1 Dec 2026, even in a column that shows only its month.
  function bound(column, value) {
    if (column.kind === "date") return labelStyle("date", "short").format(labelDay("date", value));
    return column.write(value);
  }

  // The chip of a filter on, which removes it. The focus moves to the next chip, or to the
  // Filters button once none is left, so that it never falls back to the page.
  function filterChip(grid, { at, text }, place) {
    const chip = pageButton("small s-grid-chip", make("span", "", text), () => {
      clearFilter(grid, at);
      renderFirstPage(grid);
      const left = grid.parts.chips.children;
      (left[Math.min(place, left.length - 1)] || grid.parts.toggle).focus();
    });
    chip.title = text;
    chip.setAttribute("aria-label", words.remove(text));
    chip.append(...gridIcon(grid, "x"));
    return chip;
  }

  // A range filter's bounds, as its column's values: null for a bound left empty. The person
  // types a percent as they read it, 25 for 25%, and a duration in minutes, 90 for 1 h 30 min.
  function rangeOf(column, range) {
    return [range.from, range.to].map((text) => {
      if (typeof text !== "string" || text.trim() === "") return null;
      if (column.kind === "date") return ISO_DATE.test(text) ? text : null;
      const number = Number(text);
      if (!Number.isFinite(number)) return null;
      if (column.number.duration) return number * 60;
      return column.number.percent ? number / 100 : number;
    });
  }

  // Whether a row passes a grid's search and every filter.
  function passes(grid, row) {
    const search = fold(grid.search.trim());
    // A search matches a row's group too, as its title reads above it.
    const found = (words) => words.includes(search);
    if (search && !row.searched.some(found) && !found(row.group.words)) return false;
    for (const [at, filter] of grid.filters) {
      const value = row.values[at];
      if (filter instanceof Set) {
        if (filter.size && !filter.has(row.shown[at])) return false;
      } else if (isObject(filter)) {
        const [from, to] = rangeOf(grid.columns[at], filter);
        if (from === null && to === null) continue;
        if (value === null || (from !== null && value < from) || (to !== null && value > to)) {
          return false;
        }
      } else {
        const text = fold(String(filter).trim());
        if (text && !row.words[at].includes(text)) return false;
      }
    }
    return true;
  }

  // A group's rows in its grid's sort: numbers and dates by value, text as people sort words,
  // and a custom: column by the value its text stands for. Empty cells go last either way,
  // and rows that tie keep the view's order. A row sits under the nearest row above it with a
  // smaller indent: it sorts among the rows under that one, and moves with it.
  function sorted(grid, rows) {
    if (!grid.sort) return rows;
    const at = grid.sort.column;
    const column = grid.columns[at];
    const sign = grid.sort.direction === "ascending" ? 1 : -1;
    const compare = (a, b) => {
      const x = a.row.values[at];
      const y = b.row.values[at];
      const index = a.row.index - b.row.index;
      if (x === null || y === null) return (x === null) - (y === null) || index;
      let order;
      if (column.kind === "number") order = x - y;
      else if (column.kind === "date") order = x < y ? -1 : x > y ? 1 : 0;
      else if (column.custom) order = byValue(x, y);
      else order = collator.compare(a.row.shown[at], b.row.shown[at]);
      return sign * order || index;
    };
    const top = { indent: -1, under: [] };
    const above = [top];
    for (const row of rows) {
      const node = { row, indent: row.indent, under: [] };
      while (above.at(-1).indent >= row.indent) above.pop();
      above.at(-1).under.push(node);
      above.push(node);
    }
    const order = [];
    const walk = (nodes) => {
      for (const node of nodes.sort(compare)) {
        order.push(node.row);
        walk(node.under);
      }
    };
    walk(top.under);
    return order;
  }

  // How a custom: column sorts its values: numbers as numbers, before text, and text, such
  // as a date written YYYY-MM-DD, as people sort words, so dates fall in their order.
  function byValue(x, y) {
    const number = (value) => typeof value === "number";
    if (number(x) && number(y)) return x - y;
    if (number(x) !== number(y)) return number(x) ? -1 : 1;
    return collator.compare(String(x), String(y));
  }

  // A column's total over these rows, written as its cells are, and the value it writes: null
  // for a count, or when no row has a value.
  function total(column, rows) {
    const values = rows.map((row) => row.values[column.index]).filter((value) => value !== null);
    const written = (value, text = column.write(value)) => ({ text, value });
    if (column.total === "count") return written(null, numberFormat("integer")(values.length));
    if (!values.length) return written(null, "");
    if (column.total === "min") return written(values.reduce((a, b) => (b < a ? b : a)));
    if (column.total === "max") return written(values.reduce((a, b) => (b > a ? b : a)));
    // A sum has the decimals of its values, without the noise floats leave as they add up:
    // 0.1, 0.2 and -0.3 add up to 0.
    const exact = Math.max(...values.map((value) => placesOf(false, value)));
    const sum = Number(values.reduce((a, b) => a + b, 0).toFixed(exact));
    if (column.total === "sum") return written(sum);
    const mean = sum / values.length;
    // An average is written in the column's digits, when it has some. Without, it has one
    // decimal more than its most precise value, and at least two, or one as a percent: an
    // average of whole numbers has decimals too.
    if (column.number.digits || column.number.duration) return written(mean);
    const format = column.number.whole ? "number" : column.format;
    const percent = column.number.percent;
    const places = Math.max(...values.map((value) => placesOf(percent, value)));
    const most = Math.max(percent ? 1 : 2, places + 1);
    return written(mean, numberFormat(format, { most })(mean));
  }

  // The tone that colours a number of a column with a tone by its sign, or "" for none. The
  // number keeps its minus, so the colour is never the only sign. The sign is the number's as
  // its cell shows it: a value its format rounds to zero is zero.
  function signTone(column, value) {
    if (!column.tone || typeof value !== "number") return "";
    const { places } = column.number;
    const shown = places === undefined ? value : Number(value.toFixed(places));
    if (shown < 0) return "error";
    return column.tone === "signed" && shown > 0 ? "success" : "";
  }

  // A cell's text as its column draws it: a value its column gives a tone as a soft badge.
  function cellContent(column, value, text) {
    const tone = column.tones && typeof value === "string" ? column.tones.get(value) : undefined;
    if (!tone) return text;
    const badge = make("span", "badge", text);
    badge.setAttribute("data-variant", tone);
    return badge;
  }

  // The cells of a row of totals over these rows: each column's total, and the label in the
  // first cell when that column has none.
  function totalCells(grid, rows, label) {
    return grid.columns.map((column) => {
      const cell = make(column.index === 0 ? "th" : "td", cellClass(column));
      if (column.index === 0) cell.setAttribute("scope", "row");
      if (column.total) {
        if (TOTAL_WORDS.has(column.total)) {
          cell.append(make("span", "s-grid-total-word", `${words[column.total]} `));
        }
        const { text, value } = total(column, rows);
        cell.append(text);
        const sign = signTone(column, value);
        if (sign) cell.setAttribute("data-variant", sign);
      } else if (column.index === 0) {
        cell.append(label);
        if (label.length > LONG_TEXT) cell.setAttribute("title", label);
      }
      return cell;
    }).concat(grid.actions.length ? [make("td", "s-grid-actions")] : []);
  }

  // A row of a grid's body, its first cell naming it and staying in sight as the table scrolls
  // sideways, in from the left as far as its indent says.
  function gridRow(grid, row) {
    const tr = make("tr");
    for (const column of grid.columns) {
      const at = column.index;
      const first = at === 0;
      const text = row.shown[at];
      const value = row.values[at];
      const detail = row.details[at];
      // A long text or detail is cut short on its line: the whole of both shows on hover.
      const whole = detail ? `${text}\n${detail}` : text;
      const long = text.length > LONG_TEXT || detail.length > LONG_TEXT;
      let content = cellContent(column, value, text);
      if (column.edit) content = editControl(grid, row, column, content);
      else if (row.links[at] && text) {
        content = make("a", "", content);
        wireLink(content, null, null, row.links[at]);
        // The link's own title, which its hover shows over the cell's, says where it goes.
        if (long) content.title = `${whole}\n${content.title}`;
      }
      const cell = make(first ? "th" : "td", cellClass(column), content);
      // The detail is a line of its own, under the text, as a list's detail is.
      if (detail) cell.append(make("small", "muted s-grid-detail", detail));
      const sign = signTone(column, value);
      if (sign) cell.setAttribute("data-variant", sign);
      if (first) cell.setAttribute("scope", "row");
      if (first && row.indent) cell.classList.add(`s-grid-indent-${row.indent}`);
      // A row is selected by a box before its first cell's content, so no column is added. A
      // row no bulk action takes keeps the box's room, empty, so the names line up.
      if (first && grid.bulk.length && row.key === null) {
        cell.prepend(make("span", "s-grid-no-tick"));
      } else if (first && grid.bulk.length) {
        row.tick = tick(rowName(row, words.select), () => {
          if (row.tick.checked) grid.selected.add(row.key);
          else grid.selected.delete(row.key);
          renderSelection(grid);
        });
        row.tick.checked = grid.selected.has(row.key);
        cell.prepend(row.tick);
      }
      if (long) cell.setAttribute("title", whole);
      tr.append(cell);
    }
    if (grid.actions.length) tr.append(actionsCell(grid, row));
    row.tr = tr;
    return tr;
  }

  // The cell of a row's actions, pinned on the right: the first its `when` shows is a button,
  // and the others sit in a menu behind a ⋯ button. Each control is named by its words and the
  // row's first cell: see `rowName`.
  function actionsCell(grid, row) {
    const cell = make("td", "s-grid-actions");
    const shown = grid.actions.filter((action) => shows(action, row));
    if (!shown.length) return cell;
    const { element } = actionControls(grid, shown, {
      buttons: 1,
      id: `${grid.id}-row-${row.index}`,
      named: (text) => rowName(row, text),
      run: (action, control) => runAction(grid, row, action, control),
    });
    // On a phone, the first shows its icon alone: its words are its title too.
    element.firstChild.title = shown[0].label;
    cell.append(element);
    return cell;
  }

  // Whether a row shows an action, or a bulk one takes it: where its `when` is true.
  function shows(action, row) {
    const { when } = action;
    return when === null || (has(row.record, when) && row.record[when] === true);
  }

  // The controls of a few actions: the first `buttons` are buttons, and the others sit in a
  // menu behind a ⋯ button, each named for screen readers by `named` of its words. A click
  // asks the action's question first, if it has one, by an id of its own from `id`, then
  // `run`s it with the control that shows it works: its button, or the ⋯ of a menu, which
  // closes. Gives the element, each action's control, its button or its menu's item, and the
  // ⋯ button, if any.
  function actionControls(grid, actions, { buttons, id, named, run }) {
    const control = (action, className, pressed) => {
      const asks = `${id}-confirm-${actions.indexOf(action)}`;
      const button = pageButton(className, "", () => {
        const works = pressed(button);
        if (action.confirm) confirmAction(grid, action, works, asks, run);
        else run(action, works);
      });
      button.append(...gridIcon(grid, action.icon), make("span", "s-grid-label", action.label));
      button.setAttribute("aria-label", named(action.label));
      return button;
    };
    const element = make("div", "s-grid-acts");
    const shown = new Map();
    let more = null;
    for (const action of actions.slice(0, buttons)) {
      const button = control(action, "outline small s-grid-act", (itself) => itself);
      shown.set(action, button);
      element.append(button);
    }
    const others = actions.slice(buttons);
    if (others.length) {
      more = make("button", "ghost small icon s-grid-menu");
      more.type = "button";
      more.setAttribute("aria-label", named(words.more));
      more.title = words.more;
      more.append(...gridIcon(grid, "ellipsis"));
      const menu = rowMenu(more, `${id}-menu`);
      // A choice closes the menu: its ⋯ button shows that the call works.
      const closing = () => {
        menu.hidePopover();
        return more;
      };
      for (const action of others) {
        const item = make("li", "", control(action, "", closing));
        shown.set(action, item);
        menu.append(item);
      }
      element.append(more, menu);
    }
    return { element, shown, more };
  }

  // The name a row's control gives screen readers: its words and the row's first cell, such
  // as "Seen: Chinatown", so that a screen reader and a script's click tell the rows apart.
  // The colon is a plain one in every language, as a script types it.
  function rowName(row, text) {
    return row.shown[0] ? `${text}: ${row.shown[0]}` : text;
  }

  // A menu of a row's, behind its button `opener`. Each has its id and its anchor, the grid's,
  // the row's and the cell's, given in `id`: the rows are drawn again at each sort, search or
  // page. See `aimPopover` and `placePopover`.
  function rowMenu(opener, id) {
    opener.setAttribute("popovertarget", id);
    opener.style.setProperty("anchor-name", `--${id}`);
    const menu = make("ul", "menu");
    menu.id = id;
    menu.setAttribute("popover", "");
    menu.style.setProperty("position-anchor", `--${id}`);
    return menu;
  }

  // The control of a cell whose column edits its value, named as a row's action is, by the
  // column's header: "For: Chinatown". A yes or no is a checkbox, which calls as it is
  // clicked; a choice, a button that opens a menu of the values the action takes. Once the
  // change is kept, the focus goes back to the same row's control, the row found by its
  // arguments, which name its record, as the first cell may be the one that changed.
  function editControl(grid, row, column, content) {
    const { edit } = column;
    const current = has(row.record, column.field) ? row.record[column.field] : null;
    const name = rowName(row, column.header);
    const key = (one) => JSON.stringify(rowArguments(edit, one.record));
    const same = Object.keys(edit.args).length ? (one) => key(one) === key(row) : null;
    const again = (tr) =>
      tr.children[column.index].querySelector(":is(button, input):not(.s-grid-tick)");
    const call = (value, control, undo) =>
      runAction(grid, row, edit, control, { set: { [edit.arg]: value }, same, again, undo });
    if (edit.options) return choiceMenu(grid, row, column, content, { current, name, call });
    const box = make("input");
    box.type = "checkbox";
    box.checked = current === true;
    box.setAttribute("aria-label", name);
    box.addEventListener("change", () => {
      const now = box.checked;
      call(now, box, () => { box.checked = !now; });
    });
    return box;
  }

  // A cell's choice: a button that shows its value and opens a menu of the values the action
  // takes, the current one checked, written as the column writes its cells. Picking another
  // calls; the current one only closes the menu. Nothing changes the value but a click: the
  // arrows, Home and End only move in the menu, which opens on the current value.
  function choiceMenu(grid, row, column, content, { current, name, call }) {
    const button = make("button", "ghost small s-grid-edit", content);
    button.type = "button";
    button.setAttribute("aria-label", name);
    button.append(...gridIcon(grid, "chevron-down"));
    const menu = rowMenu(button, `${grid.id}-edit-${column.index}-${row.index}`);
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-label", name);
    for (const value of column.edit.options) {
      const chosen = value === current;
      const mark = make("span", "s-grid-mark");
      if (chosen) mark.append(...gridIcon(grid, "check"));
      const item = pageButton("", mark, () => {
        menu.hidePopover();
        if (!chosen) call(value, button, null);
      });
      item.append(cellContent(column, value, column.write(cellValue(column, value))));
      item.setAttribute("role", "menuitemradio");
      item.setAttribute("aria-checked", String(chosen));
      const li = make("li", "", item);
      li.setAttribute("role", "none");
      menu.append(li);
    }
    const items = () => [...menu.querySelectorAll("button")];
    menu.addEventListener("toggle", (event) => {
      if (event.newState !== "open") return;
      (items().find((item) => item.getAttribute("aria-checked") === "true") || items()[0])
        .focus();
    });
    menu.addEventListener("keydown", (event) => moveAlong(items(), event));
    const control = make("span", "s-grid-acts", button);
    control.append(menu);
    return control;
  }

  // Ask before an action that is hard to undo by hand: a popover by the control, with the
  // action's question, a button that `run`s it, and one that doesn't, which has the focus.
  // Escape and a click elsewhere close it too, calling nothing.
  function confirmAction(grid, action, control, id, run) {
    const ask = make("div", "s-grid-confirm");
    ask.id = id;
    ask.setAttribute("popover", "");
    ask.setAttribute("role", "dialog");
    ask.setAttribute("aria-label", action.confirm);
    // By the control's anchor, which a menu's ⋯ has already: see `placePopover` without one.
    let anchor = control.style.getPropertyValue("anchor-name");
    if (!anchor) {
      anchor = `--${ask.id}`;
      control.style.setProperty("anchor-name", anchor);
    }
    ask.style.setProperty("position-anchor", anchor);
    openers.set(ask, control);
    const cancel = pageButton("outline small", words.cancel, () => ask.hidePopover());
    const confirm = pageButton("small", action.label, () => {
      ask.hidePopover();
      run(action, control);
    });
    const buttons = make("div", "s-grid-confirm-buttons");
    buttons.append(cancel, confirm);
    ask.append(make("p", "", action.confirm), buttons);
    ask.addEventListener("toggle", (event) => {
      if (event.newState === "closed") ask.remove();
    });
    control.parentElement.append(ask);
    ask.showPopover();
    cancel.focus();
  }

  // A click on one of a row's actions, or a cell's new value: call the action with the row's
  // values, and `set`, the cell's, then lay the view out again, the grid keeping its sort,
  // search, filters, page and scroll; or `undo` what the click changed and show the refusal in
  // the grid, above its table. Once laid out, the focus goes back to the same row, found by
  // `same`, else by its first cell, wherever it now sits, if it is in sight: to the control
  // `again` finds in it, by default its first action. One that opens a view lays it out
  // afresh with the row's values, as a `data-view` form does.
  async function runAction(grid, row, action, control, options = {}) {
    const { set = {}, same = null, again = firstAction, undo = null } = options;
    clearGridProblem(grid);
    const args = { ...rowArguments(action, row.record), ...set };
    const done = pressing(control);
    let drawn = false;
    try {
      if (action.kind === "view") {
        await layOut(action.name, args);
        return;
      }
      drawn = await callThenLayOut(action.name, args, {
        scrolled: grid.key,
        refused: (text) => {
          if (undo) undo();
          refuseGrid(grid, text);
        },
      });
    } finally {
      done();
    }
    const focused = document.activeElement;
    if (!drawn || (focused && focused !== document.body)) return;
    const laid = gridNow(grid);
    const found = same || ((one) => one.shown[0] === row.shown[0]);
    const now = laid && laid.rows.find((one) => one.tr && found(one));
    const target = now && now.tr.isConnected && again(now.tr);
    if (target) target.focus({ preventScroll: true });
  }

  // A click on a bulk action: call it once, with the list of the values it takes of every row
  // selected that it allows, shown or not, in the view's order; then lay the view out again,
  // the grid keeping its sort, search, filters, page and scroll, the selection cleared and the
  // focus on the header's box. A refusal keeps the selection, and shows in the grid.
  async function runBulk(grid, action, control) {
    clearGridProblem(grid);
    const values = grid.rows
      .filter((row) => grid.selected.has(row.key) && shows(action, row))
      .map((row) => rowArguments(action, row.record)[action.list])
      .filter((value) => value !== undefined);
    const done = pressing(control);
    let kept = false;
    let drawn = false;
    try {
      drawn = await callThenLayOut(action.name, { [action.list]: values }, {
        scrolled: grid.key,
        refused: (text) => refuseGrid(grid, text),
        kept: () => {
          kept = true;
          gridNow(grid)?.selected.clear();
        },
      });
    } finally {
      done();
    }
    const laid = gridNow(grid);
    // A change kept whose view wasn't laid out again still clears its selection.
    if (laid && kept && !drawn) renderSelection(laid);
    const focused = document.activeElement;
    if (!drawn || (focused && focused !== document.body)) return;
    if (laid && laid.parts.all) laid.parts.all.focus({ preventScroll: true });
  }

  // The grid now in the place of this one, which a layout during its call may have replaced.
  function gridNow(grid) {
    return state.grids.find((one) => one.key === grid.key);
  }

  // A row's first action, the control a click on one of its actions gives the focus back to.
  function firstAction(tr) {
    return tr.querySelector(".s-grid-actions button");
  }

  // The arguments a row gives an action, each from its field. A field without a value leaves
  // its argument out, so that its default applies: the check refused a row without one for a
  // required argument.
  function rowArguments(action, record) {
    return Object.fromEntries(Object.entries(action.args)
      .map(([name, field]) => [name, isText(field) && has(record, field) ? record[field] : null])
      .filter(([, value]) => value !== null && value !== undefined));
  }

  // Show the refusal of a grid's call in the grid now in its place, or without one at the top
  // of the screen.
  function refuseGrid(grid, text) {
    const now = gridNow(grid);
    if (now) showGridProblem(now, text);
    else showScreenProblem(text);
  }

  // Show a refusal in a grid, above its table, in place of an earlier one.
  function showGridProblem(grid, text) {
    clearGridProblem(grid);
    grid.parts.problem = problemAlert(text);
    grid.parts.scroll.before(grid.parts.problem);
  }

  // Remove a grid's refusal, if it shows one.
  function clearGridProblem(grid) {
    if (grid.parts.problem) grid.parts.problem.remove();
    grid.parts.problem = null;
  }

  // The row that titles a group, pinned under the header row while the group's rows scroll:
  // one cell across the row, so a long title reads past the first column without widening it.
  function titleRow(grid, title) {
    const tr = make("tr", "s-grid-title");
    const th = make("th", "", make("span", "", title));
    th.colSpan = gridSpan(grid);
    th.setAttribute("scope", "rowgroup");
    if (title.length > LONG_TEXT) th.setAttribute("title", title);
    tr.append(th);
    return tr;
  }

  // Draw a grid from its first page, once its sort, its search or a filter changed.
  function renderFirstPage(grid) {
    grid.page = 0;
    renderGrid(grid);
  }

  // Draw a grid's rows as its sort, search, filters and page say, with its totals and its
  // place among the pages. A grid `laidOut` again after its own call, such as one of its
  // actions, keeps its scroll, whatever rows it shows now.
  function renderGrid(grid, laidOut = false) {
    const parts = grid.parts;
    const groups = grid.groups
      .map((group) => ({ group, rows: sorted(grid, group.rows).filter((r) => passes(grid, r)) }))
      .filter((part) => part.rows.length);
    const matching = groups.flatMap((part) => part.rows);
    grid.matching = matching; // the rows that pass, on every page, which the header ticks
    const paged = Boolean(parts.next);
    const pages = Math.max(1, Math.ceil(matching.length / GRID_PAGE));
    grid.page = Math.max(0, Math.min(grid.page, pages - 1));
    const first = paged ? grid.page * GRID_PAGE : 0;
    const shown = paged ? matching.slice(first, first + GRID_PAGE) : matching;
    const bodies = groupBodies(grid, groups, first, first + shown.length);
    const on = parts.toggle ? filtersOn(grid) : [];
    const active = on.length + (grid.search.trim() ? 1 : 0);
    if (!bodies.length) bodies.push(make("tbody", "", emptyRow(grid, active)));
    for (const body of parts.bodies) body.remove();
    parts.head.after(...bodies);
    parts.bodies = bodies;
    // Other rows, from another page, sort or filter, are read from their top.
    const showing = shown.map((row) => row.index).join(",");
    if (showing !== grid.showing && !laidOut) {
      parts.scroll.scrollTop = 0;
      grid.top = 0;
    }
    grid.showing = showing;
    // Each header of a grid that sorts says how the rows are sorted: cliquet.css draws its
    // arrow from aria-sort.
    if (grid.tools.has("sort")) {
      grid.parts.headers.forEach((th, at) => {
        const direction = grid.sort && grid.sort.column === at ? grid.sort.direction : "none";
        th.setAttribute("aria-sort", direction);
      });
    }
    if (parts.totals) {
      parts.totals.replaceChildren(...totalCells(grid, matching, words.total));
      parts.totals.hidden = !matching.length;
    }
    if (parts.unsearch) parts.unsearch.hidden = grid.search === "";
    if (parts.toggle) renderFilters(grid, on, active);
    if (parts.shown) {
      // The count of a grid without pages stays, to say aloud that no row matches.
      if (parts.pager) parts.pager.hidden = !matching.length;
      if (matching.length) {
        parts.shown.textContent = words.shown(first + 1, first + shown.length, matching.length);
      } else {
        parts.shown.textContent = grid.rows.length ? words.noMatch.trim() : words.none;
      }
    }
    if (paged) renderPages(grid, pages);
    renderSelection(grid);
  }

  // The bodies of a page of a grid, for its matching rows from `first` to before `last`. Each
  // group is one of its own: its title, its rows on this page, and its subtotal where it ends,
  // over all of its rows that pass.
  function groupBodies(grid, groups, first, last) {
    const bodies = [];
    let start = 0; // where the group starts among the matching rows
    for (const { group, rows } of groups) {
      const from = Math.max(first - start, 0);
      const to = Math.min(last - start, rows.length);
      start += rows.length;
      if (from >= to) continue;
      const body = make("tbody");
      // A group cut by a page titles the next one too.
      if (group.title !== null) body.append(titleRow(grid, group.title));
      body.append(...rows.slice(from, to).map((row) => gridRow(grid, row)));
      if (group.title !== null && grid.parts.totals && to === rows.length) {
        const subtotal = make("tr", "s-grid-subtotal");
        subtotal.append(...totalCells(grid, rows, `${words.total} ${group.title}`));
        body.append(subtotal);
      }
      bodies.push(body);
    }
    return bodies;
  }

  // Show which of a grid's filters are `on`, on its Filters button and as chips, and the panel
  // when it is open. `active` counts its search too, which the panel's button clears as well.
  function renderFilters(grid, on, active) {
    const { parts } = grid;
    parts.toggle.setAttribute("aria-expanded", String(grid.open));
    parts.panel.hidden = !grid.open;
    // cliquet.css writes the number, so the button reads as its word alone to a script's click.
    // The badge counts the panel's own filters: the search shows what it holds itself.
    parts.count.setAttribute("data-count", String(on.length));
    parts.count.hidden = on.length === 0;
    const named = on.length ? words.filtersOn(on.length) : words.filters;
    parts.toggle.setAttribute("aria-label", named);
    parts.chips.replaceChildren(...on.map((filter, place) => filterChip(grid, filter, place)));
    parts.chips.hidden = on.length === 0;
    parts.clear.disabled = active === 0;
  }

  // Turn a grid's page buttons on and off for its place among so many pages.
  function renderPages(grid, pages) {
    const { parts } = grid;
    const focused = document.activeElement;
    const back = [parts.first, parts.previous].filter(Boolean);
    const ahead = [parts.next, parts.last].filter(Boolean);
    for (const button of back) button.disabled = grid.page === 0;
    for (const button of ahead) button.disabled = grid.page >= pages - 1;
    // Rows that fit on one page need no page buttons, and the ends only past two pages.
    parts.pages.hidden = pages < 2;
    for (const button of [parts.first, parts.last].filter(Boolean)) button.hidden = pages < 3;
    // A page button that turns off hands the focus to one of the other side.
    if (ahead.includes(focused) && focused.disabled && !parts.previous.disabled) {
      parts.previous.focus();
    } else if (back.includes(focused) && focused.disabled && !parts.next.disabled) {
      parts.next.focus();
    }
  }

  // How many cells a row of the grid holds: its columns', and its actions'.
  function gridSpan(grid) {
    return grid.columns.length + (grid.actions.length ? 1 : 0);
  }

  // The classes of a column's cells: numbers at the end, numbers and dates on one line.
  function cellClass(column) {
    if (column.kind === "number") return "layout-end layout-nowrap";
    return column.kind === "date" ? "layout-nowrap" : "";
  }

  // The row a grid shows when it shows none: it has none, or none matches, with a way to
  // clear the filters.
  function emptyRow(grid, active) {
    const cell = make("td", "s-grid-empty");
    cell.colSpan = gridSpan(grid);
    if (!grid.rows.length || !active) {
      cell.append(words.none);
    } else {
      cell.append(words.noMatch);
      const clear = pageButton("ghost small", words.clear, () => clearGrid(grid));
      cell.append(clear);
    }
    const tr = make("tr");
    tr.append(cell);
    return tr;
  }

  // ---------------------------------------------------------------- Small helpers

  // Whether a value is a plain object, not null nor a list.
  function isObject(value) {
    return typeof value === "object" && value !== null && !Array.isArray(value);
  }

  // Whether a value is an accent colour, as `#rrggbb`.
  function isAccent(value) {
    return typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value);
  }

  // Whether a value is text that says something.
  function isText(value) {
    return typeof value === "string" && value !== "";
  }

  // Whether an object has a key of its own, never one from its prototype.
  function has(object, key) {
    return isObject(object) && Object.hasOwn(object, key);
  }

  // Whether a value is a screen in the format this script draws. Its arguments become {} if
  // they are missing.
  function isScreen(value) {
    if (!isObject(value) || value.screen !== FORMAT || !Array.isArray(value.body)) return false;
    if (!isObject(value.arguments)) value.arguments = {};
    return typeof value.view === "string";
  }

  // A JSON object from an attribute, or an empty one.
  function parseObject(text) {
    if (!isText(text)) return {};
    try {
      const value = JSON.parse(text);
      return isObject(value) ? value : {};
    } catch {
      return {};
    }
  }

  // Whether two field values are the same.
  function same(a, b) {
    return JSON.stringify(a) === JSON.stringify(b);
  }

  // The text of a tool's result.
  function textOf(result) {
    const content = isObject(result) && Array.isArray(result.content) ? result.content : [];
    return content
      .filter((item) => isObject(item) && typeof item.text === "string")
      .map((item) => item.text)
      .join("\n");
  }

  // A fresh id for a request, so the server runs each action once.
  function newRequestId() {
    if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
    return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)]
      .join("-");
  }

  start();
})();
