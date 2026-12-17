"use strict";

// The volunteer's page. The address holds the drive after #, so a second phone with
// the same link sees the same depots. This browser remembers only what it sent.

const PER_CLAIM = 40;
const SHELTERS = ["shelter-1", "shelter-2", "shelter-3"];
const BADGES = ["badge-1", "badge-2", "badge-3", "badge-4"];
const UNCONFIRMED_AFTER_MS = 30_000;
const POLL_WAITING_MS = 2_000;
const POLL_IDLE_MS = 5_000;
const POLL_SLOWEST_MS = 40_000;
const SEND_TRIES = 3;

const main = document.getElementById("main");
const news = document.getElementById("news");
const live = document.getElementById("live");
const languageButton = document.getElementById("language");

let language = localStorage.getItem("language") ?? "en";
let choice = { badge: BADGES[0], shelter: SHELTERS[0] };
let driveId = "";
let drive = null;
// What this browser asked for: [{request_id, depot_id, shelter_id, badge, sent_at,
// cancel_sent_at, failed}]. The newest one comes first.
let sent = [];
let timer = 0;
let slowdown = 1;
let drawn = "";

function say(key, values = {}) {
  return STRINGS[language][key].replace(/\{(\w+)\}/g, (_, name) => values[name]);
}

/** Build an element. An attribute such as `onclick` takes a function. */
function el(tag, attributes = {}, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (name.startsWith("on")) element.addEventListener(name.slice(2), value);
    else if (value === true) element.setAttribute(name, "");
    else if (value !== false && value !== undefined) element.setAttribute(name, value);
  }
  element.append(...children.filter((child) => child !== null));
  return element;
}

// The API

/** A failure that may pass, such as a lost connection or a busy server. */
class Trouble extends Error {}

/** The answer of an API that is switched off. */
class SwitchedOff extends Error {}

/** The drive is unknown or older than 24 hours. */
class DriveOver extends Error {}

async function callApi(method, path, body) {
  let response;
  try {
    response = await fetch(`/api${path}`, { method, body: body && JSON.stringify(body) });
  } catch (error) {
    throw new Trouble(error.message);
  }
  if (response.status === 429 || response.status >= 500) {
    throw new Trouble(`status ${response.status}`);
  }
  const answer = await response.json().catch(() => null);
  if (response.ok && answer) return answer;
  // Only the API itself explains a refusal. Without it, nobody is there.
  if (!answer?.error) throw new SwitchedOff(`status ${response.status}`);
  if (response.status === 404) throw new DriveOver(answer.error);
  throw new Error(answer.error);
}

/** Send a claim or a cancel. A repeat has the same ID, so it counts only once. */
async function send(request, isCancel) {
  request.failed = false;
  request[isCancel ? "cancel_sent_at" : "sent_at"] = Date.now();
  remember();
  draw();
  const path = `/drives/${driveId}/claims`;
  const { request_id, depot_id, shelter_id, badge } = request;
  for (let attempt = 1; attempt <= SEND_TRIES; attempt += 1) {
    try {
      if (isCancel) await callApi("POST", `${path}/${request_id}/cancel`);
      else await callApi("POST", path, { request_id, depot_id, shelter_id, badge });
      schedulePoll(400);
      return;
    } catch (error) {
      if (!(error instanceof Trouble)) return handle(error);
      await new Promise((done) => setTimeout(done, attempt * 1_000));
    }
  }
  request.failed = true;
  remember();
  draw();
}

function claim(depotId) {
  const request = {
    request_id: crypto.randomUUID(),
    depot_id: depotId,
    shelter_id: choice.shelter,
    badge: choice.badge,
  };
  sent.unshift(request);
  send(request, false);
}

// Asking for news

function schedulePoll(delay) {
  clearTimeout(timer);
  if (driveId && !document.hidden) timer = setTimeout(poll, delay);
}

async function poll() {
  const asked = driveId;
  try {
    const answer = await callApi("GET", `/drives/${asked}`);
    if (asked !== driveId) return;
    drive = answer;
    slowdown = 1;
    if (news.dataset.kind === "trouble") tell("");
  } catch (error) {
    if (asked !== driveId) return;
    if (!(error instanceof Trouble)) return handle(error);
    slowdown *= 2;
    tell("trouble");
  }
  draw();
  const isWaiting = sent.some((request) => statusOf(request).startsWith("waiting"));
  const delay = (isWaiting ? POLL_WAITING_MS : POLL_IDLE_MS) * slowdown;
  schedulePoll(Math.min(delay, POLL_SLOWEST_MS));
}

function handle(error) {
  if (error instanceof SwitchedOff) tell("off");
  else if (error instanceof DriveOver) {
    tell("over");
    localStorage.removeItem(`sent:${driveId}`);
    driveId = "";
    drive = null;
  } else throw error;
  draw();
}

function tell(key, values) {
  news.dataset.kind = key;
  news.textContent = key ? say(key, values) : "";
}

// What became of a request

function storedRequest(requestId) {
  return drive?.requests.find((request) => request.request_id === requestId);
}

/** Return the state of a request that this browser sent. */
function statusOf(request) {
  const status = storedRequest(request.request_id)?.status;
  const isOpen = request.cancel_sent_at ? status !== "cancelled" : !status;
  if (!isOpen || (request.cancel_sent_at && status === "refused")) return status;
  const age = Date.now() - (request.cancel_sent_at ?? request.sent_at);
  if (request.failed || age > UNCONFIRMED_AFTER_MS) return "unconfirmed";
  return "waiting";
}

/** Say what became of a request of this browser. */
function answerTo(request) {
  const status = statusOf(request);
  return say(status === "claimed" ? "yours" : status);
}

// Drawing

function draw() {
  const others = (drive?.requests ?? []).filter(
    (stored) => !sent.some((request) => request.request_id === stored.request_id),
  );
  const slips = [
    ...sent.map((request) => ({ ...request, status: statusOf(request), mine: true })),
    ...others,
  ];
  // Most answers bring nothing new, and drawing again would disturb a screen reader.
  const picture = JSON.stringify([language, choice, driveId, drive?.depots, slips]);
  if (picture === drawn) return;
  drawn = picture;
  // A screen reader hears the answer to the newest claim without looking for it.
  const answer = sent.length ? `${say(sent[0].depot_id)}: ${answerTo(sent[0])}` : "";
  if (live.textContent !== answer) live.textContent = answer;

  const focused = document.activeElement?.id;
  main.replaceChildren(...(driveId ? driveView(slips) : startView()));
  if (focused) document.getElementById(focused)?.focus();
}

function startView() {
  return [
    el(
      "section",
      { class: "paper start" },
      el("p", {}, say("intro")),
      el("button", { type: "button", id: "start", onclick: startDrive }, say("start")),
      el("p", { class: "soft" }, say("start_note")),
    ),
  ];
}

function driveView(slips) {
  return [
    el(
      "section",
      { class: "who", "aria-label": say("who") },
      picker("badge", BADGES),
      picker("shelter", SHELTERS),
    ),
    el(
      "section",
      { class: "depots", "aria-label": say("depots") },
      ...(drive?.depots ?? []).map(depotCard),
    ),
    el(
      "section",
      { class: "slips" },
      el("h2", {}, say("slips")),
      slips.length ? null : el("p", {}, say("no_slips")),
      ...slips.map(slip),
    ),
    el(
      "div",
      { class: "more" },
      el("button", { type: "button", id: "share", onclick: share }, say("share")),
      el("button", { type: "button", id: "renew", onclick: startDrive }, say("new_drive")),
    ),
  ];
}

function picker(name, values) {
  return el(
    "label",
    {},
    el("span", {}, say(name)),
    el(
      "select",
      {
        id: `pick-${name}`,
        onchange: (event) => {
          choice = { ...choice, [name]: event.target.value };
          localStorage.setItem("choice", JSON.stringify(choice));
        },
      },
      ...values.map((value) =>
        el("option", { value, selected: choice[name] === value }, say(value)),
      ),
    ),
  );
}

/** Draw a depot: the number, and the same number as bundles on a shelf. */
function depotCard({ depot_id: depotId, blankets, count_check: check }) {
  const name = say(depotId);
  const bundles = Array.from({ length: check.start / PER_CLAIM }, (_, index) =>
    el("i", { class: index < blankets / PER_CLAIM ? "bundle" : "bundle gone" }),
  );
  const isEmpty = blankets < PER_CLAIM;
  const sum = check.claimed ? `${check.start} − ${check.claimed}` : `${check.start}`;
  const values = { sum, on_shelf: check.on_shelf };
  const newest = sent.find((request) => request.depot_id === depotId);
  return el(
    "article",
    { class: "paper depot" },
    el("h2", {}, name),
    el("div", { class: "shelf", "aria-hidden": "true" }, ...bundles.reverse()),
    el("p", { class: "count" }, el("strong", {}, String(blankets)), say("on_shelf")),
    el(
      "button",
      {
        type: "button",
        id: `claim-${depotId}`,
        disabled: isEmpty,
        "aria-label": `${isEmpty ? say("empty") : say("claim")}, ${name}`,
        onclick: () => claim(depotId),
      },
      isEmpty ? say("empty") : say("claim"),
    ),
    newest
      ? el("p", { class: "answer" }, say("your_claim"), " ", stamp(newest))
      : null,
    el(
      "p",
      { class: check.matches ? "check" : "check wrong" },
      check.matches ? `${say("check", values)} ✓` : say("check_wrong", values),
    ),
  );
}

/** Draw the answer to a request of this browser. */
function stamp(request) {
  const look = STAMPS[statusOf(request)] ?? "plain";
  return el("b", { class: `stamp ${look}` }, answerTo(request));
}

const STAMPS = { claimed: "good", refused: "bad", unconfirmed: "bad" };

function slip(request) {
  const { status, mine, request_id: requestId } = request;
  const isCancel = Boolean(request.cancel_sent_at);
  const note = isCancel ? "unconfirmed_cancel_note" : "unconfirmed_note";
  const own = sent.find((one) => one.request_id === requestId);
  return el(
    "article",
    { class: `paper slip${mine ? " mine" : ""}` },
    el(
      "div",
      {},
      el(
        "h3",
        {},
        request.depot_id
          ? say("slip", { depot: say(request.depot_id) })
          : say("slip_unknown"),
      ),
      request.depot_id
        ? el(
            "p",
            {},
            say("slip_for", {
              badge: say(request.badge),
              shelter: say(request.shelter_id),
            }),
          )
        : null,
      status === "unconfirmed" ? el("p", { class: "warning" }, say(note)) : null,
      mine && status === "unconfirmed"
        ? slipButton(`again-${requestId}`, "send_again", () => send(own, isCancel))
        : null,
      mine && status === "claimed"
        ? slipButton(`cancel-${requestId}`, "cancel", () => send(own, true))
        : null,
    ),
    mine
      ? stamp(own)
      : el("b", { class: `stamp ${STAMPS[status] ?? "plain"}` }, say(status)),
  );
}

function slipButton(id, key, onclick) {
  return el("button", { type: "button", id, onclick }, say(key));
}

// What the visitor does

async function startDrive() {
  try {
    const answer = await callApi("POST", "/drives");
    tell("");
    // This raises "hashchange", which opens the drive.
    location.hash = answer.drive_id;
  } catch (error) {
    if (error instanceof Trouble) tell("trouble");
    else handle(error);
  }
}

async function share() {
  try {
    await navigator.clipboard.writeText(location.href);
    tell("shared");
  } catch {
    // Some browsers forbid it. The visitor can still copy the address.
    tell("share_by_hand", { link: location.href });
  }
}

function remember() {
  localStorage.setItem(`sent:${driveId}`, JSON.stringify(sent));
}

function openDrive() {
  driveId = /^#[a-z0-9]{10}$/.test(location.hash) ? location.hash.slice(1) : "";
  drive = null;
  sent = JSON.parse(localStorage.getItem(`sent:${driveId}`) ?? "[]");
  draw();
  if (driveId) poll();
}

function setLanguage(chosen) {
  language = chosen;
  localStorage.setItem("language", chosen);
  document.documentElement.lang = chosen;
  document.title = say("title");
  for (const element of document.querySelectorAll("[data-text]")) {
    element.textContent = say(element.dataset.text);
  }
  languageButton.textContent = chosen === "en" ? "हिन्दी" : "English";
  languageButton.lang = chosen === "en" ? "hi" : "en";
  const shown = news.dataset.kind;
  if (shown) tell(shown, { link: location.href });
  draw();
}

languageButton.addEventListener("click", () =>
  setLanguage(language === "en" ? "hi" : "en"),
);
addEventListener("hashchange", openDrive);
document.addEventListener("visibilitychange", () => schedulePoll(0));

const savedChoice = JSON.parse(localStorage.getItem("choice") ?? "null");
if (savedChoice) choice = savedChoice;
setLanguage(language);
openDrive();
