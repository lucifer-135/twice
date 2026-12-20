"use strict";

// Shows window.TWICE_DATA, which `twice scan` and `twice report` write to data.js.
// Text from the data is only ever set as text. The one exception is the introduction,
// an HTML file that the author of the report names on the command line.

const data = window.TWICE_DATA;

const HAZARDS = {
  TW01: "nothing stops a second run from doing it again",
  TW02: "marked as done before the work was done",
  TW03: "two runs read the same old value",
  TW04: "what it remembers is lost with the process",
  TW05: "the message ID stands for the request",
  TW06: "sent before it was marked as sent",
  TW07a: "the whole batch runs again",
  TW07b: "a failed message is reported as done",
  TW08: "the lock of a dead run is never released",
  TW09: "the record of the first run expired too early",
  TW10: "two messages used the same old value",
  TW11: "the second run wrote another result",
};

const VERDICTS = {
  DUPLICATED: "A doubled effect",
  LOST: "A lost effect",
  DIVERGED: "Another value at the end",
  CONFLICT: "Two messages in each other's way",
  RISK: "A risk in the code, although no run went wrong",
};

const KINDS = {
  crash_before: "Crash",
  crash_after: "Crash",
  crash_at_end: "Crash",
  timeout_after: "Time limit",
  error: "Error from AWS",
  error_after_apply: "Error from AWS",
  partial_batch: "Error from AWS",
  duplicate: "Repeat",
  producer_retry: "Sent again by the sender",
  concurrent: "Two at the same moment",
  conflict: "Two different messages",
};

const ORDINALS = ["First", "Second", "Third", "Fourth", "Fifth", "Sixth"];

// How the handler's work can stop part of the way, with the word for the torn line.
const STOPS = {
  crash_before: "Crash",
  crash_after: "Crash",
  crash_at_end: "Crash",
  timeout_after: "Time runs out",
};

const main = document.getElementById("main");
const results = document.getElementById("results");
const findings = new Map(data.findings.map((finding) => [finding.id, finding]));

/** Build an element. An attribute such as `onchange` takes a function. */
function el(tag, attributes = {}, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (typeof value === "function") {
      element.addEventListener(name.slice(2), value);
    } else if (value !== false) {
      element.setAttribute(name, value === true ? "" : value);
    }
  }
  element.append(...children.filter((child) => child !== null));
  return element;
}

function plural(count, noun) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

function capital(text) {
  return text[0].toUpperCase() + text.slice(1);
}

function ordinal(index) {
  return ORDINALS[index] ?? `${index + 1}th`;
}

// Schedules

function cleanOutcome(handler) {
  return data.outcomes[`${handler}-clean-a`];
}

/**
 * Return the run without a fault that a schedule is compared with.
 *
 * Two different messages may be handled in either order. The order whose numbers are
 * nearer to those of the run is the fair one to compare with.
 */
function referenceFor(scheduleId) {
  const { handler, kind } = data.schedules[scheduleId];
  if (kind !== "conflict") return cleanOutcome(handler);
  const { numbers } = data.outcomes[scheduleId];
  const [first, second] = ["ab", "ba"].map((order) => {
    const outcome = data.outcomes[`${handler}-serial-${order}`];
    return { outcome, wrong: changedNames(numbers, outcome.numbers).length };
  });
  return second.wrong < first.wrong ? second.outcome : first.outcome;
}

/** List which delivery made each AWS call of a race, such as [1, 2, 2, 1]. */
function turnsOf(schedule) {
  const racing = schedule.steps.map((step) => step.invocation);
  return data.outcomes[schedule.id].calls
    .map((call) => racing.indexOf(call.invocation) + 1)
    .filter((turn) => turn);
}

function faultOf(schedule) {
  return schedule.steps.find((step) => step.op === "fault");
}

/** Describe what goes wrong, such as "Crash after it writes to Stock". */
function describeMoment(schedule) {
  const fault = faultOf(schedule);
  if (schedule.kind === "duplicate") return "Delivered again after it was handled";
  if (schedule.interleaving) {
    const pairs = { conflict: "different messages", producer_retry: "copies of the request" };
    const what = pairs[schedule.kind] ?? "deliveries";
    const order = turnsOf(schedule).join(", ");
    return `Two ${what} at once, with calls in the order ${order}`;
  }
  if (schedule.kind === "producer_retry") return "Sent again by the sender, as a new message";
  if (!fault) return "Nothing goes wrong";
  if (fault.kind === "crash_at_end") return "Crash after its last call";

  const call = cleanOutcome(schedule.handler)?.calls[fault.call - 1];
  const action = call ? `it ${call.label}` : `call ${fault.call}`;
  const words = {
    crash_before: `Crash before ${action}`,
    crash_after: `Crash after ${action}`,
    timeout_after: `Time runs out after ${action}`,
    error: `Error from AWS when ${action}`,
    error_after_apply: `Error from AWS when ${action}, although the call worked`,
  };
  return words[fault.kind];
}

function describeCall(schedule) {
  const call = faultOf(schedule)?.call;
  if (!call) return "";
  const line = cleanOutcome(schedule.handler)?.calls[call - 1]?.line;
  return line ? `call ${call}, line ${line}` : `call ${call}`;
}

// Results of a run

/** Say whether a run ended as it should, in a word and with a symbol. */
function judge(scheduleId) {
  const verdicts = data.outcomes[scheduleId]?.verdicts;
  if (!verdicts || verdicts.includes("UNMODELED")) {
    return { name: "unknown", symbol: "?", text: "Not judged" };
  }
  if (verdicts.length) return { name: "wrong", symbol: "✕", text: "Wrong" };
  return { name: "right", symbol: "✓", text: "Right" };
}

/** Name the numbers that are not what they are when nothing goes wrong. */
function changedNames(numbers, cleanNumbers) {
  const names = new Set([...Object.keys(cleanNumbers), ...Object.keys(numbers)]);
  return [...names].filter((name) => numbers[name] !== cleanNumbers[name]);
}

function showNumber(number) {
  if (number === undefined || number === null) return "none";
  return String(number).replace("-", "\u2212"); // a minus sign, not a hyphen
}

/** List the calls that changed a number, with the number before and after. */
function entriesFor(name, outcome) {
  let before = outcome.start[name];
  return outcome.calls
    .filter((call) => name in call.numbers)
    .map(({ invocation, numbers }) => {
      const entry = { invocation, before, after: numbers[name] };
      before = entry.after;
      return entry;
    });
}

function describeChange({ before, after }) {
  if (typeof before !== "number" || typeof after !== "number") return "";
  return after > before ? `+${after - before}` : `−${before - after}`;
}

/** Choose the number to show for a finding: the one that it is about. */
function numberOf(finding) {
  const clean = referenceFor(finding.schedule_id).numbers;
  const changed = changedNames(data.outcomes[finding.schedule_id].numbers, clean);
  const resource = finding.resource.split(":").pop();
  const keyValues = Object.values(finding.key ? JSON.parse(finding.key) : {});
  const isAbout = (name) =>
    name.startsWith(`${resource} `) &&
    keyValues.every((value) => name.includes(` ${value} `));
  return changed.find(isAbout) ?? changed[0] ?? Object.keys(clean)[0];
}

// The papers on the desk: one slip for each delivery, and a card for the number.

/** List the calls that the handler makes for this batch when nothing goes wrong. */
function plannedCalls(schedule, delivery) {
  const { calls, deliveries } = referenceFor(schedule.id);
  const refs = Object.keys(delivery.receive_counts).join();
  const same = deliveries.find(
    (other) => Object.keys(other.receive_counts).join() === refs,
  );
  return same ? calls.filter((call) => call.invocation === same.invocation) : [];
}

/** List the calls of a delivery, and the planned ones that it did not come to. */
function rowsOf(schedule, delivery) {
  const { calls } = data.outcomes[schedule.id];
  const made = calls
    .map((call, index) => ({ ...call, turn: turnText(schedule, index, calls.length) }))
    .filter((call) => call.invocation === delivery.invocation);
  const planned = plannedCalls(schedule, delivery);
  // After an error the handler may go another way, and then nothing was left out.
  const isOnPlan = made.every(
    ({ label, line }, index) =>
      label === planned[index]?.label && line === planned[index]?.line,
  );
  const missed = isOnPlan ? planned.slice(made.length) : [];
  return [...made, ...missed.map((call) => ({ ...call, applied: false, error: null }))];
}

/** In a race, say when a call ran, because two slips share one order. */
function turnText(schedule, index, count) {
  return schedule.interleaving ? `call ${index + 1} of ${count}` : "";
}

function stateOf(call) {
  const { applied, error } = call;
  if (applied && error) {
    const note = "it worked, but AWS answered with an error";
    return { symbol: "✓", text: "done", note };
  }
  if (applied) return { symbol: "✓", text: "done", note: "" };
  if (error) return { symbol: "✕", text: "refused", note: `refused: ${error}` };
  return { symbol: "", text: "not done", note: "" };
}

function callRow(call) {
  const { symbol, text, note } = stateOf(call);
  const about = [`line ${call.line}`, call.turn, note].filter(Boolean).join(", ");
  return el(
    "div",
    { class: "row" },
    el("span", { class: "box", role: "img", "aria-label": text }, symbol),
    el(
      "span",
      {},
      el("b", {}, capital(call.label)),
      el("small", {}, about),
    ),
  );
}

/** Write the head of a slip: the messages in it, and how often SQS sent them. */
function slipHead(schedule, delivery, index) {
  const fields = data.messages[schedule.handler] ?? [];
  const messages = Object.entries(delivery.receive_counts).map(([ref, count]) => {
    const spec = schedule.messages.find((message) => message.ref === ref);
    return { ref, count, fields: fields[spec?.body_index] ?? {} };
  });
  const allNames = messages.flatMap((message) => Object.keys(message.fields));
  const names = [...new Set(allNames)];
  const headings = names.length ? names : ["Message"];
  const cells = (message) =>
    names.length
      ? names.map((name) => String(message.fields[name] ?? ""))
      : [message.ref.slice(1)];
  return el(
    "div",
    { class: "head" },
    el("h2", {}, `${ordinal(index)} delivery`),
    el(
      "table",
      { class: "fields" },
      el(
        "thead",
        {},
        el("tr", {}, ...[...headings, "Receive count"].map(columnHeading)),
      ),
      el(
        "tbody",
        {},
        ...messages.map((message) =>
          el(
            "tr",
            {},
            ...[...cells(message), message.count].map((cell) => el("td", {}, cell)),
          ),
        ),
      ),
    ),
  );
}

function columnHeading(text) {
  return el("th", { scope: "col" }, text);
}

function describeEnding(rows, delivery) {
  const refused = rows.some((call) => call.error && !call.applied);
  const wrote = rows.some((call) => call.applied && !call.label.startsWith("reads"));
  if (delivery.outcome === "crashed") return "Cut short. The process ended.";
  if (delivery.outcome === "raised") return "Ended with an error.";
  if (refused && !wrote) return "Refused by AWS. Nothing new was written.";
  if (!wrote) return "Nothing was written. Finished.";
  return "Finished.";
}

/** Draw a delivery without places to tear. */
function slip(schedule, delivery, index) {
  const rows = rowsOf(schedule, delivery);
  return el(
    "section",
    { class: index ? "paper copy" : "paper first" },
    slipHead(schedule, delivery, index),
    ...rows.map(callRow),
    el("p", { class: "note" }, describeEnding(rows, delivery)),
  );
}

/** Say why there is no second slip. */
function missingSlip(delivery) {
  const messages =
    Object.keys(delivery.receive_counts).length > 1 ? "the messages" : "the message";
  const reason =
    delivery.outcome === "returned"
      ? `The handler finished normally, so Lambda removed ${messages} from the queue.`
      : `SQS gave up on ${messages}.`;
  return el(
    "section",
    { class: "missing" },
    el("h2", {}, "No second delivery"),
    el("p", {}, reason),
  );
}

/** Give the number of calls after which a crash or the time limit is planned. */
function plannedStop(schedule, callCount) {
  const fault = faultOf(schedule);
  if (fault.kind === "crash_at_end") return callCount;
  return fault.kind === "crash_before" ? fault.call - 1 : fault.call;
}

/**
 * Draw the first delivery as a slip that tears between two calls.
 *
 * Every line where a run of the timeline stops is a radio button. The elements stay
 * when another one is chosen, so the keyboard focus stays too: call `tear` to update.
 */
function tearSlip(timeline, select) {
  const firstRun = data.schedules[timeline[0]];
  const delivery = data.outcomes[firstRun.id].deliveries[0];
  const planned = rowsOf(firstRun, delivery);
  const scheduleAt = new Map(
    timeline.map((id) => [plannedStop(data.schedules[id], planned.length), id]),
  );
  const word = STOPS[firstRun.kind];

  const parts = [];
  for (let position = 0; position <= planned.length; position += 1) {
    if (position) parts.push({ element: callRow(planned[position - 1]) });
    const id = scheduleAt.get(position);
    if (id) parts.push({ element: tearLine(id, select), position, id });
    else parts.push({ element: el("div", { class: "fold" }), position });
  }
  const rows = parts.filter((part) => part.position === undefined);
  const group = el(
    "div",
    { role: "radiogroup", "aria-label": "Where the first delivery stops" },
    ...parts.map((part) => part.element),
  );

  function tear(scheduleId) {
    const schedule = data.schedules[scheduleId];
    const calls = rowsOf(schedule, data.outcomes[scheduleId].deliveries[0]);
    rows.forEach((row, index) => {
      const updated = callRow(calls[index]);
      row.element.replaceChildren(...updated.childNodes);
    });
    // After the time limit the call in progress still ends, so the slip can tear
    // one call later than the chosen line.
    const made = data.outcomes[scheduleId].calls.filter(
      (call) => call.invocation === delivery.invocation && call.applied,
    ).length;
    const torn = parts.find((part) => part.position === made).element;
    for (const { element, id } of parts) {
      element.classList.toggle("torn", element === torn);
      const isOff = Boolean(
        torn.compareDocumentPosition(element) & Node.DOCUMENT_POSITION_FOLLOWING,
      );
      element.classList.toggle("off", isOff);
      if (!id) continue;
      const isChosen = id === scheduleId;
      element.querySelector(".words").textContent = isChosen
        ? word
        : element === torn
          ? "Stopped here"
          : "Tear here";
      element.querySelector("input").checked = isChosen;
    }
    swing(torn);
  }

  /** Turn everything below the torn line as one rigid piece of paper. */
  function swing(torn) {
    const pivot = torn.offsetTop + torn.offsetHeight;
    for (const { element } of parts) {
      element.style.transformOrigin = `0 ${pivot - element.offsetTop}px`;
    }
  }

  const paper = el(
    "section",
    { class: "paper first" },
    slipHead(firstRun, delivery, 0),
    group,
  );
  // The positions are only known once the paper is on the page, and change with it.
  new ResizeObserver(() => swing(group.querySelector(".torn"))).observe(paper);
  return { paper, tear };
}

function tearLine(scheduleId, select) {
  const schedule = data.schedules[scheduleId];
  const { name, symbol, text } = judge(scheduleId);
  return el(
    "label",
    { class: "tear" },
    el("input", {
      type: "radio",
      name: "moment",
      "aria-label": `${describeMoment(schedule)}: ${text}`,
      onchange: () => select(scheduleId),
    }),
    el("span", { class: "words", "aria-hidden": "true" }),
    el("span", { class: `end ${name}`, "aria-hidden": "true" }, symbol),
  );
}

/** Draw the card that follows one number through a run. */
function numberCard(scheduleId, name) {
  const outcome = data.outcomes[scheduleId];
  const clean = referenceFor(scheduleId);
  if (name === undefined) return cardWithoutNumber(scheduleId);

  const value = outcome.numbers[name];
  const expected = clean.numbers[name];
  const isRight = value === expected;
  const entries = entriesFor(name, outcome);
  const names = new Map(
    outcome.deliveries.map(({ invocation }, index) => [
      invocation,
      `${ordinal(index)} delivery`,
    ]),
  );
  const rows = entries.map((entry, index) =>
    el(
      "tr",
      { class: "entry", style: `--at: ${index}` },
      el("td", {}, names.get(entry.invocation)),
      el("td", {}, describeChange(entry)),
      el("td", {}, showNumber(entry.after)),
    ),
  );
  if (!rows.length) {
    const text = el("td", { colspan: 3 }, "No delivery changed this number");
    rows.push(el("tr", { class: `entry nothing ${isRight ? "" : "wrong"}` }, text));
  }
  const others = changedNames(outcome.numbers, clean.numbers).filter(
    (other) => other !== name,
  );
  return el(
    "section",
    { class: "paper card" },
    el("h2", {}, name),
    el(
      "table",
      { class: "entries" },
      el("thead", {}, el("tr", {}, ...["Entry", "Change", "Value"].map(columnHeading))),
      el(
        "tbody",
        {},
        el(
          "tr",
          {},
          el("td", {}, "At the start"),
          el("td", {}),
          el("td", {}, showNumber(outcome.start[name])),
        ),
        ...rows,
      ),
    ),
    el(
      "div",
      { class: "total" },
      el("strong", {}, showNumber(value)),
      isRight ? null : el("span", {}, `should be ${showNumber(expected)}`),
      stamp(isRight, entries.length, entriesFor(name, clean).length),
    ),
    ...others.map((other) =>
      el(
        "p",
        { class: "other" },
        `✕ ${other}: ${showNumber(outcome.numbers[other])}, ` +
          `should be ${showNumber(clean.numbers[other])}`,
      ),
    ),
    sourceLine(scheduleId),
  );
}

/** Say that the result is a simulation, and which schedule gave it. */
function sourceLine(scheduleId) {
  const call = describeCall(data.schedules[scheduleId]);
  return el(
    "p",
    { class: "source" },
    el("span", { class: "run-label" }, "SIMULATED"),
    call ? ` ${capital(call)}` : null,
    el("code", {}, scheduleId),
  );
}

function stamp(isRight, changes, cleanChanges) {
  return el(
    "p",
    { class: `stamp ${isRight ? "right" : "wrong"}` },
    stampText(isRight, changes - cleanChanges, cleanChanges),
  );
}

function stampText(isRight, extraChanges, cleanChanges) {
  // The count of changes explains the result only if it is off when the number is.
  if (isRight !== (extraChanges === 0)) return isRight ? "Right" : "Wrong";
  if (cleanChanges === 1) {
    const changes = cleanChanges + extraChanges;
    const words = ["Never done", "Done once", "Done twice"];
    return words[changes] ?? `Done ${changes} times`;
  }
  if (isRight) return "Right";
  return extraChanges > 0 ? `${extraChanges} too many` : `${-extraChanges} missing`;
}

function cardWithoutNumber(scheduleId) {
  const { name, text } = judge(scheduleId);
  return el(
    "section",
    { class: "paper card" },
    el("h2", {}, "Result"),
    el("p", { class: "other" }, describeVerdicts(scheduleId)),
    el("div", { class: "total" }, el("p", { class: `stamp ${name}` }, text)),
    sourceLine(scheduleId),
  );
}

function describeVerdicts(scheduleId) {
  const verdicts = new Set(data.outcomes[scheduleId].verdicts);
  if (!verdicts.size) return "The same as when nothing goes wrong.";
  return [...verdicts].map((verdict) => `${VERDICTS[verdict] ?? verdict}.`).join(" ");
}

// The line below the papers, which says how the run ended and why

function answerText(scheduleId, name) {
  const { symbol, name: verdict } = judge(scheduleId);
  const outcome = data.outcomes[scheduleId];
  if (verdict === "unknown") return `${symbol} Twice could not judge this run.`;
  const clean = referenceFor(scheduleId).numbers;
  const wrong = changedNames(outcome.numbers, clean);
  if (verdict === "right") {
    if (name === undefined) return `${symbol} The same as when nothing goes wrong.`;
    return `${symbol} ${name}: ${showNumber(outcome.numbers[name])}, as it should be.`;
  }
  if (!wrong.length) return `${symbol} ${describeVerdicts(scheduleId)}`;

  const shown = wrong.includes(name) ? name : wrong[0];
  const value = showNumber(outcome.numbers[shown]);
  return `${symbol} ${shown}: ${value}. It should be ${showNumber(clean[shown])}.`;
}

/** Explain a run in up to four short sentences. */
function explain(scheduleId, name) {
  const schedule = data.schedules[scheduleId];
  const outcome = data.outcomes[scheduleId];
  const { deliveries, dlq_count: dlqCount } = outcome;
  const sentences = [`${describeMoment(schedule)}.`];
  if (faultOf(schedule)) {
    sentences.push(
      deliveries.length > 1
        ? "SQS delivered the message again."
        : "SQS did not deliver the message again.",
    );
  }
  if (name !== undefined) {
    const entries = entriesFor(name, outcome);
    const changedBy = new Set(entries.map((entry) => entry.invocation));
    const by = deliveries
      .map(({ invocation }, index) => [invocation, ordinal(index).toLowerCase()])
      .filter(([invocation]) => changedBy.has(invocation))
      .map(([, word]) => word);
    if (!by.length) sentences.push(`No delivery changed ${name}.`);
    if (by.length === 1) sentences.push(`Only the ${by[0]} delivery changed ${name}.`);
    if (by.length > 1) {
      sentences.push(`The ${by.join(" and the ")} delivery each changed ${name}.`);
    }
  }
  if (dlqCount) {
    sentences.push(`${plural(dlqCount, "message")} ended in the dead-letter queue.`);
  }
  return sentences.join(" ");
}

/**
 * Put the papers of a run on the desk, with the ways to choose another moment.
 *
 * `name` is the number that the card follows. `onSelect` hears of every choice.
 */
function desk(scheduleId, name, onSelect = () => {}) {
  const papers = el("div", { class: "desk" });
  const answer = el("div", { class: "answer", "aria-live": "polite" });
  const numbers = el("div");
  const copies = el("div", { class: "copies" });
  const card = el("div");
  let timeline = null;
  let picker = null;
  let torn = null;
  const pickerPlace = el("div");
  const firstPlace = el("div");
  papers.append(firstPlace, copies, card);

  function setTimeline(id) {
    timeline = data.timelines[id];
    if (data.schedules[id].interleaving) timeline = distinctOrders(timeline, id);
    const stops = timeline.every((each) => data.schedules[each].kind in STOPS);
    torn = stops ? tearSlip(timeline, choose) : null;
    if (torn) firstPlace.replaceChildren(torn.paper);
    picker = torn || timeline.length === 1 ? null : choiceList(timeline, choose);
    pickerPlace.replaceChildren(...(picker ? [picker] : []));
  }

  function choose(id) {
    onSelect(id);
    open(id);
  }

  function open(id) {
    const schedule = data.schedules[id];
    // Building the choices again would take the keyboard focus away from them.
    if (!timeline?.includes(id)) setTimeline(id);
    const [first, ...later] = data.outcomes[id].deliveries;
    if (torn) torn.tear(id);
    else firstPlace.replaceChildren(slip(schedule, first, 0));
    if (picker) picker.querySelector(`[value="${CSS.escape(id)}"]`).checked = true;
    copies.replaceChildren(
      ...(later.length
        ? later.map((delivery, index) => slip(schedule, delivery, index + 1))
        : [missingSlip(first)]),
    );
    card.replaceChildren(numberCard(id, name));
    answer.replaceChildren(
      el("p", {}, el("strong", {}, answerText(id, name))),
      el("p", {}, explain(id, name)),
    );
    numbers.replaceChildren(allNumbers(id));
    papers.classList.remove("play");
    void papers.offsetWidth; // Starts the sequence again.
    papers.classList.add("play");
  }

  open(scheduleId);
  return { parts: [pickerPlace, papers, answer], numbers, open };
}

/** List the runs of a timeline that has no place to tear, as radio buttons. */
function choiceList(timeline, select) {
  if (data.schedules[timeline[0]].interleaving) return orderList(timeline, select);
  const title = "Pick the call that fails";
  return el(
    "div",
    { class: "choices", role: "radiogroup", "aria-label": title },
    el("h2", {}, title),
    ...timeline.map((id) => {
      const schedule = data.schedules[id];
      const call = cleanOutcome(schedule.handler).calls[faultOf(schedule).call - 1];
      const [text, about] = [capital(call.label), describeCall(schedule)];
      const words = el("span", {}, el("b", {}, text), el("small", {}, about));
      return choice(id, `${text}, ${about}`, words, select);
    }),
  );
}

/**
 * Keep one run for each order that really happened.
 *
 * A delivery that stops early makes different plans end in the same order.
 */
function distinctOrders(timeline, chosenId) {
  const runs = new Map();
  for (const id of timeline) {
    const order = turnsOf(data.schedules[id]).join();
    if (!runs.has(order) || id === chosenId) runs.set(order, id);
  }
  return [...runs.values()];
}

/** List the orders of a race. Each square is an AWS call, in its slip's color. */
function orderList(timeline, select) {
  const { handler, kind } = data.schedules[timeline[0]];
  const tried = Object.values(data.schedules).filter(
    (schedule) => schedule.handler === handler && schedule.kind === kind,
  ).length;
  const shown = data.timelines[timeline[0]].length;
  const title = "Pick the order of the calls";
  const what = kind === "conflict" ? "Two different messages" : "Both deliveries";
  const hint = `${what} run at once. 1 is a call of the first, 2 of the second.`;
  const rest = tried > shown ? ` Twice tried ${tried} orders. These are the first.` : "";
  return el(
    "div",
    { class: "choices", role: "radiogroup", "aria-label": title },
    el("h2", {}, title),
    el("p", {}, hint + rest),
    ...timeline.map((id) => {
      const turns = turnsOf(data.schedules[id]);
      const squares = turns.map((turn) => el("i", { class: `turn by-${turn}` }, turn));
      const content = el("span", { class: "turns" }, ...squares);
      return choice(id, turns.join(", "), content, select);
    }),
  );
}

function choice(scheduleId, text, content, select) {
  const { name, symbol, text: verdict } = judge(scheduleId);
  return el(
    "label",
    { class: "choice" },
    el("input", {
      type: "radio",
      name: "moment",
      value: scheduleId,
      "aria-label": `${text}: ${verdict}`,
      onchange: () => select(scheduleId),
    }),
    el("span", { class: `end ${name}`, "aria-hidden": "true" }, symbol),
    content,
  );
}

function allNumbers(scheduleId) {
  const { numbers } = data.outcomes[scheduleId];
  const clean = referenceFor(scheduleId).numbers;
  const names = [...new Set([...Object.keys(clean), ...Object.keys(numbers)])];
  if (!names.length) return el("p", {}, "This handler changes no number.");
  return el(
    "details",
    {},
    el("summary", {}, "All numbers at the end of this run"),
    table(
      ["Number", "This run", "Nothing goes wrong"],
      names.map((name) => [name, showNumber(numbers[name]), showNumber(clean[name])]),
    ),
  );
}

/** Build a table whose first column names the rows. */
function table(headings, rows) {
  const body = rows.map(([name, ...cells]) =>
    el(
      "tr",
      {},
      el("th", { scope: "row" }, name),
      ...cells.map((cell) => el("td", {}, cell)),
    ),
  );
  return el(
    "div",
    // Reachable with the keyboard, because a narrow screen has to scroll it.
    { class: "scroll", tabindex: 0, role: "region", "aria-label": "Table" },
    el(
      "table",
      {},
      el("thead", {}, el("tr", {}, ...headings.map(columnHeading))),
      el("tbody", {}, ...body),
    ),
  );
}

// Views. Each one returns its title and its parts.

function heading(title, ...facts) {
  return el(
    "div",
    {},
    el("h1", { tabindex: -1 }, title),
    el("p", { class: "facts" }, ...facts),
  );
}

function fact(...children) {
  return el("span", {}, ...children);
}

/** Say how much was tried, which limits what a result without a finding means. */
function coveragePanel(handler, open) {
  const line = data.coverage[handler];
  if (!line) return null;
  const sentence = capital(line);
  return el(
    "details",
    { open },
    el("summary", {}, "What Twice tried, and what it did not"),
    el("p", {}, sentence.endsWith(".") ? sentence : `${sentence}.`),
  );
}

function findingView(finding, group) {
  const { sentence } = findings.get(group.lead);
  const isRisk = finding.verdict === "RISK";
  const count = plural(group.members.length, "schedule");
  const verdict = VERDICTS[finding.verdict] ?? finding.verdict;
  const title = heading(
    sentence,
    fact(isRisk ? `${verdict}.` : `${verdict}, seen in ${count}.`),
    hazardFact(finding),
    fact("Handler ", el("code", {}, finding.handler)),
  );
  if (isRisk) return [title, el("div", { class: "more" }, codePanel(finding))];

  const proofs = group.members
    .filter((id) => data.confirm[id])
    .map((id) => awsPanel(data.confirm[id]));
  const run = desk(finding.schedule_id, numberOf(finding));
  return [
    title,
    ...run.parts,
    ...proofs,
    el(
      "div",
      { class: "more" },
      codePanel(finding),
      el(
        "section",
        {},
        el("h2", {}, "Behind this result"),
        memberList(group),
        run.numbers,
        coveragePanel(finding.handler, false),
      ),
    ),
  ];
}

function hazardFact(finding) {
  const id = finding.tw_id;
  if (!id) return fact("The cause is not classified.");
  const name = data.hazards.includes(id)
    ? el("a", { href: `hazards/${id}.html` }, id)
    : id;
  const others = finding.secondary.length
    ? ` Also possible: ${finding.secondary.join(", ")}.`
    : "";
  return fact(name, `: ${HAZARDS[id]}.${others}`);
}

function codePanel(finding) {
  const title =
    finding.verdict === "LOST" ? "The line that was lost" : "The line behind it";
  const panel = el(
    "section",
    {},
    el("h2", {}, title),
    el("p", { class: "file" }, el("code", {}, `${finding.file}:${finding.line}`)),
  );
  if (!finding.context.length) return panel;

  const lines = finding.context.map(([number, text]) => {
    const isEffect = number === finding.line;
    return el(
      "li",
      { class: isEffect && "effect" },
      el("span", { class: "number" }, isEffect ? `▶ ${number}` : `${number}`),
      text,
    );
  });
  panel.append(
    el(
      "div",
      { class: "code", tabindex: 0, role: "region", "aria-label": "Source code" },
      el("ol", {}, ...lines),
    ),
  );
  return panel;
}

function awsPanel(proof) {
  if (proof.status === "NOT_CONFIRMABLE") {
    return el(
      "section",
      { class: "paper proof" },
      el("h2", {}, "Not tried on AWS"),
      el("p", {}, `Reason: ${proof.note}.`),
    );
  }
  const isConfirmed = proof.status === "CONFIRMED";
  const ranAt = new Date(proof.ran_at);
  const date = ranAt.toLocaleDateString("en-GB", { dateStyle: "long" });
  const rows = changedNames(proof.local_faulted, proof.local_clean).map((name) => [
    name,
    showNumber(proof.aws_numbers[name]),
    showNumber(proof.local_faulted[name]),
    showNumber(proof.local_clean[name]),
  ]);
  return el(
    "section",
    { class: "paper proof" },
    el("h2", {}, isConfirmed ? "✓ Confirmed on AWS" : "✕ Not reproduced on AWS"),
    el(
      "p",
      {},
      el("span", { class: "run-label" }, "RECORDED ON AWS"),
      ` Region ${proof.region}, ${date}`,
    ),
    // The panel shows on every schedule of the bug, and only this one ran on AWS.
    el("p", {}, "The run on AWS: ", el("code", {}, proof.finding_id)),
    table(["Number", "On AWS", "Simulated", "Nothing goes wrong"], rows),
    proof.receive_count_2_seen
      ? el("p", {}, "The function's log shows the second delivery (receive count 2).")
      : null,
    proof.evidence ? evidencePanel(proof.evidence) : null,
  );
}

/** What AWS showed besides the numbers: each delivery, and the item that changed. */
function evidencePanel(evidence) {
  const deliveries = evidence.log_lines.map((line) => [
    line["@timestamp"] || "",
    line.messageId,
    line.receiveCount,
  ]);
  const names = [
    ...new Set([...Object.keys(evidence.item_before), ...Object.keys(evidence.item_after)]),
  ].sort();
  const items = names.map((name) => [
    name,
    showValue(evidence.item_before[name]),
    showValue(evidence.item_after[name]),
  ]);
  return el(
    "details",
    {},
    el("summary", {}, "What AWS showed"),
    deliveries.length
      ? table(["Time (UTC)", "Message", "Receive count"], deliveries)
      : el("p", {}, `No log lines: ${evidence.note || "the query found none"}.`),
    items.length ? table(["Attribute", "Before", "After"], items) : null,
    ...evidence.console_links.map((link) =>
      el("p", {}, el("a", { href: link, rel: "noopener" }, link)),
    ),
  );
}

function showValue(value) {
  return value === undefined ? "missing" : JSON.stringify(value);
}

function memberList(group) {
  const items = group.members.map((id) => {
    const schedule = data.schedules[findings.get(id).schedule_id];
    return el(
      "li",
      {},
      el("a", { href: `#${id}` }, describeMoment(schedule)),
      el("code", {}, id),
    );
  });
  return el(
    "details",
    {},
    el("summary", {}, `Every schedule that shows this (${items.length})`),
    el("ul", {}, ...items),
  );
}

/** Show a handler that passed, with one mark for each of its schedules. */
function cleanView(handler) {
  const scheduleIds = data.clean[handler];
  const marks = new Map(scheduleIds.map((id) => [id, mark(id)]));
  const idsOfKind = new Map();
  for (const id of scheduleIds) {
    const kind = KINDS[data.schedules[id].kind];
    idsOfKind.set(kind, [...(idsOfKind.get(kind) ?? []), id]);
  }

  function mark(id) {
    const moment = describeMoment(data.schedules[id]);
    return el(
      "label",
      { class: "mark", title: moment },
      el("input", {
        type: "radio",
        name: "run",
        "aria-label": `${moment}, ${data.schedules[id].env} start: Right`,
        onchange: () => run.open(id),
      }),
      el("span", { "aria-hidden": "true" }, "✓"),
    );
  }

  function check(id) {
    marks.get(id).querySelector("input").checked = true;
  }

  // A crash after the last call shows best how the second delivery is stopped.
  const first =
    scheduleIds.findLast((id) => data.schedules[id].kind === "crash_after") ??
    scheduleIds[0];
  const name = Object.keys(cleanOutcome(handler).numbers)[0];
  const run = desk(first, name, check);
  check(first);

  return [
    heading(
      `No lost or doubled effect in ${plural(scheduleIds.length, "schedule")}`,
      fact("Handler ", el("code", {}, handler)),
    ),
    ...run.parts,
    el(
      "div",
      { class: "more" },
      el(
        "section",
        { role: "radiogroup", "aria-label": "Every schedule" },
        el("h2", {}, "Every schedule, one mark each"),
        ...[...idsOfKind].map(([kind, ids]) =>
          el(
            "div",
            { class: "marks" },
            el("h3", {}, kind),
            ...ids.map((id) => marks.get(id)),
          ),
        ),
      ),
      el(
        "section",
        {},
        el("h2", {}, "Behind this result"),
        coveragePanel(handler, true),
        run.numbers,
      ),
    ),
  ];
}

function unmodeledView(handler) {
  const reasons = data.unmodeled[handler];
  return [
    heading(
      "Twice could not judge this handler",
      fact("Handler ", el("code", {}, handler)),
    ),
    el(
      "section",
      { class: "paper proof" },
      el("h2", {}, "What Twice could not simulate"),
      el("ul", {}, ...reasons.map((reason) => el("li", {}, el("code", {}, reason)))),
    ),
  ];
}

const BASELINE_NAMES = {
  naive: "A second delivery alone",
  invocation: "Crashes of whole runs",
};

function benchView() {
  const { rows } = data.bench;
  const bugs = rows.filter((row) => row.expected_tw);
  const correct = rows.filter((row) => !row.expected_tw);
  const alarms = correct.filter((row) => row.false_positive);
  const countFound = (table) =>
    table.filter((row) => row.expected_tw && row.detected).length;
  // The spaces do not break, so a mark stays on the line of its word.
  const result = (row) => {
    if (!row) return "";
    if (row.expected_tw) return row.detected ? "✓\u00a0found" : "✕\u00a0missed";
    return row.false_positive ? "✕\u00a0false\u00a0alarm" : "✓\u00a0no\u00a0alarm";
  };
  const baselines = Object.entries(data.baselines);
  return [
    heading(
      `Twice finds ${countFound(rows)} of ${bugs.length} known bugs`,
      ...baselines.map(([name, baseline]) =>
        fact(`${BASELINE_NAMES[name]}: ${countFound(baseline.rows)}`),
      ),
      fact(`False alarms on ${correct.length} correct handlers: ${alarms.length}`),
      fact("Measured on this benchmark only."),
    ),
    el(
      "section",
      { class: "paper proof" },
      table(
        [
          "Case",
          "Bug in it",
          "Twice",
          "Named as",
          ...baselines.map(([name]) => BASELINE_NAMES[name]),
          "Note",
        ],
        rows.map((row) => [
          row.case_id,
          row.expected_tw ?? "none",
          result(row),
          row.found_tw ?? "none",
          ...baselines.map(([, baseline]) =>
            result(baseline.rows.find(({ case_id }) => case_id === row.case_id)),
          ),
          row.note,
        ]),
      ),
    ),
  ];
}

// Navigation. The part of the address after # names the view.

/** Return the elements of a view, and the address of its entry in the list. */
function openView(address) {
  const group = data.groups.find(({ members }) => members.includes(address));
  if (group) return [findingView(findings.get(address), group), group.lead];
  if (address === "bench" && data.bench) return [benchView(), address];

  const [kind, handler] = address.split(":");
  if (kind === "clean" && data.clean[handler]) return [cleanView(handler), address];
  if (kind === "unmodeled" && data.unmodeled[handler]) {
    return [unmodeledView(handler), address];
  }
  return null;
}

function show(address) {
  const links = [...results.querySelectorAll("a")];
  const firstAddress = data.default_finding ?? links[0]?.dataset.address ?? "";
  const opened = openView(address) ?? openView(firstAddress);
  if (!opened) {
    const advice = fact("Add a handler to twice.toml, then run twice scan.");
    main.replaceChildren(heading("No results yet", advice));
    return;
  }
  const [view, entry] = opened;
  main.replaceChildren(...view);
  for (const link of links) {
    if (link.dataset.address === entry) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

function resultLink(address, symbol, title, about) {
  return el(
    "li",
    {},
    el(
      "a",
      { href: `#${address}`, "data-address": address },
      el("span", { "aria-hidden": "true" }, symbol),
      el("span", {}, el("b", {}, title), el("small", {}, about)),
    ),
  );
}

function groupLink({ lead, members }) {
  const { sentence, handler, verdict } = findings.get(lead);
  if (verdict === "RISK") return resultLink(lead, "!", sentence, `${handler}, a risk`);
  const about = `${handler}, seen in ${plural(members.length, "schedule")}`;
  return resultLink(lead, "✕", sentence, about);
}

function buildResults() {
  const items = data.groups.map(groupLink);
  for (const [handler, ids] of Object.entries(data.clean)) {
    const title = `No lost or doubled effect in ${plural(ids.length, "schedule")}`;
    items.push(resultLink(`clean:${handler}`, "✓", title, handler));
  }
  for (const handler of Object.keys(data.unmodeled)) {
    items.push(
      resultLink(`unmodeled:${handler}`, "?", "Could not be judged", handler),
    );
  }
  if (data.bench) {
    items.push(resultLink("bench", "#", "Benchmark", "known bugs, found and missed"));
  }
  results.append(el("h2", {}, "All results"), el("ul", {}, ...items));
}

function currentAddress() {
  return decodeURIComponent(location.hash.slice(1));
}

if (data.intro) {
  const intro = document.getElementById("intro");
  intro.innerHTML = data.intro;
  intro.hidden = false;
}
buildResults();
show(currentAddress());

window.addEventListener("hashchange", () => {
  const address = currentAddress();
  // "#results" is a place on the page and not a view.
  if (document.getElementById(address)) return;
  show(address);
  main.querySelector("h1").focus({ preventScroll: true });
  window.scrollTo(0, 0);
});
