"use strict";
const raw = document.getElementById("data").textContent, D = JSON.parse(raw), PER = 50;
const $ = (id) => document.getElementById(id), said = new Array(D.items.length).fill(null);
let show = "all", part = "", at = 0;
// The answers so far stay in this browser, so that a closed page or a mistyped passcode costs nobody their work. Only
// yes and no are kept, and the request they belong to: no name and no passcode.
const KEPT = "gtm-review-" + D.request, SIGN = new Map([["y", true], ["n", false]]);
function keep() {
  try { localStorage.setItem(KEPT, said.map((x) => (x === null ? "." : x ? "y" : "n")).join("")); } catch { /* not allowed here */ }
}
try {
  const was = localStorage.getItem(KEPT) || "";
  if (was.length === said.length) [...was].forEach((x, i) => { said[i] = SIGN.get(x) ?? null; });
} catch { /* not allowed here */ }
const HID = new RegExp("(?<!\\p{S})\\ufe0f|[\\p{Cc}\\p{Cf}\\p{Cs}\\p{Co}\\p{Cn}\\p{Zl}\\p{Zp}\\u034f\\u115f\\u1160"
  + "\\u17b4\\u17b5\\u2800\\u3164\\uffa0\\u180b-\\u180f\\ufe00-\\ufe0e\\u{e0100}-\\u{e01ef}]", "gu");
function el(tag, cls, ...kids) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  e.append(...kids);
  return e;
}
function text(s) {  // as it is, with whatever would hide or reorder it spelled out
  const b = el("bdi");
  let from = 0;
  for (const m of s.matchAll(HID)) {
    if (m[0] === "\n" || m[0] === "\t") continue;
    b.append(s.slice(from, m.index), el("span", "hid", "[hidden character " + m[0].codePointAt(0).toString(16) + "]"));
    from = m.index + m[0].length;
  }
  b.append(s.slice(from));
  return b;
}
function day(iso) { return iso ? new Date(iso).toLocaleString("en-US", {dateStyle: "long", timeStyle: "short"}) : ""; }
const W = D.words.one, plural = (n, w) => n + " " + w + (n === 1 ? "" : "s");
function table(heads, rows) {
  const t = el("table"), h = el("tr");
  heads.forEach((x) => h.append(el("th", "", x)));
  t.append(h);
  rows.forEach((r) => { const tr = el("tr"); r.forEach((x) => tr.append(el("td", "", text(x)))); t.append(tr); });
  return t;
}
// Which part of the list is on the screen: every change, only the merges, or one detail such as the job titles.
const within = (i) => !part || (part === "merges" ? !D.items[i].field : D.items[i].field === part.slice(1));
const KINDS = {
  all: () => true, doubt: (i) => D.items[i].doubt !== "", skipped: (i) => said[i] === false,
  open: (i) => said[i] === null,
};
function chosen() { return D.items.map((_, i) => i).filter((i) => within(i) && KINDS[show](i)); }
function choice(i, value, label, cls) {
  const b = el("button", cls, label);
  b.type = "button";
  b.setAttribute("aria-pressed", String(said[i] === value));
  b.addEventListener("click", () => {
    said[i] = value;
    b.parentElement.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    keep();
    counts();
  });
  return b;
}
function change(x) {  // a detail that gets another value
  const box = (label, s) => el("div", "", el("small", "", label), s ? text(s) : el("i", "", "(empty)"));
  return [el("p", "", el("b", "", text(x.name)), " (" + x.what + "), ", text(x.field)),
    el("div", "two", box("Now", x.goes), box("After", x.stays))];
}
function card(i) {
  const x = D.items[i], c = el("div", "card");
  c.append(el("span", x.doubt ? "pill y" : "pill", x.doubt ? "Check first" : "Looks safe"));
  if (x.doubt) c.append(el("p", "", text(x.doubt)));
  if (x.field) {
    c.append(...change(x));
    if (x.why) c.append(el("small", "", text("Why: " + x.why)));
  } else c.append(el("div", "two", el("div", "", el("small", "", "This " + x.what + " " + D.words.goes), text(x.goes)),
    el("div", "", el("small", "", D.words.stays), text(x.stays))));
  if (x.field) { /* it loses nothing: the old value is saved */ } else if (x.lost.length) {
    const d = el("details", "", el("summary", "", plural(x.lost.length, "value") + " not kept, because the two disagree"));
    d.append(table(["Detail", "Not kept", "Stays"], x.lost));
    d.open = x.lost.length <= 4;
    c.append(d);
  } else c.append(el("small", "", "They disagree on nothing."));
  c.append(el("div", "row", choice(i, true, "Approve", "yes"), choice(i, false, "Skip", "no")));
  return c;
}
function list() {
  const some = chosen(), pages = Math.max(1, Math.ceil(some.length / PER));
  at = Math.min(at, pages - 1);
  $("list").replaceChildren(...some.slice(at * PER, (at + 1) * PER).map(card));
  if (!some.length) $("list").append(el("p", "", "Nothing here."));
  $("where").textContent = "Page " + (at + 1) + " of " + pages;
  $("back").disabled = at === 0;
  $("more").disabled = at === pages - 1;
  $("turn").hidden = pages === 1;
}
function named(some) {  // "12 merges and 3 corrections"
  const n = [0, 0];
  D.items.forEach((x, i) => { if (some(i)) n[x.field ? 1 : 0] += 1; });
  return [n[0] ? plural(n[0], W) : "", n[1] ? plural(n[1], "correction") : ""].filter(Boolean).join(" and ") || plural(0, W);
}
function counts() {
  for (const k of Object.keys(KINDS)) {
    $("n-" + k).textContent = D.items.filter((_, i) => within(i) && KINDS[k](i)).length.toLocaleString("en-US");
    $("t-" + k).setAttribute("aria-pressed", String(show === k));
  }
  const open = said.filter((x) => x === null).length, yes = said.filter((x) => x === true).length;
  $("yes").disabled = open > 0 || yes === 0;
  $("yes").textContent = open ? "Approve" : "Approve " + named((i) => said[i] === true);
  $("left").textContent = open ? named((i) => said[i] === null) + " still to answer." :
    yes === 0 ? "You skipped every one. Send it back instead." : "";
}
function all(value, some) {
  said.forEach((x, i) => { if (x === null && within(i) && some(i)) said[i] = value; });
  keep();
  counts();
  list();
}
const b64 = (bytes) => {
  let s = "";
  for (let i = 0; i < bytes.length; i += 4096) s += String.fromCharCode(...bytes.subarray(i, i + 4096));
  return btoa(s).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
};
const hex = (bytes) => [...bytes].map((x) => x.toString(16).padStart(2, "0")).join("");
function problem(s) { $("problem").textContent = s; $("problem").hidden = !s; }
async function sign(answer) {
  problem("");
  const pass = $("pass").value.normalize("NFKC"), utf = new TextEncoder();
  if (!globalThis.crypto || !crypto.subtle) return problem("This browser can't sign. Open the page in Chrome, Edge, Safari or Firefox.");
  if (pass.length < 8) return problem(D.first ? "Choose a passcode of 8 characters or more." : "Type your passcode.");
  if (D.first && pass !== $("again").value.normalize("NFKC")) return problem("The two passcodes are not the same.");
  if (answer === "back" && !$("why").value.trim()) return problem("Say what should change, so they know.");
  const salt = Uint8Array.from(D.salt.match(/../g), (x) => parseInt(x, 16));
  const from = await crypto.subtle.importKey("raw", utf.encode(pass), "PBKDF2", false, ["deriveBits"]);
  const key = new Uint8Array(await crypto.subtle.deriveBits(
    {name: "PBKDF2", hash: "SHA-256", salt, iterations: D.rounds}, from, 256));
  const no = new Uint8Array(Math.ceil(said.length / 8));
  said.forEach((x, i) => { if (x === false) no[i >> 3] |= 1 << (i & 7); });
  const body = {r: D.request, a: answer, s: b64(no), t: new Date().toISOString(), n: $("why").value.trim().slice(0, 500),
    d: hex(new Uint8Array(await crypto.subtle.digest("SHA-256", utf.encode(raw))))};
  if (D.first) body.k = hex(key);
  const words = b64(utf.encode(JSON.stringify(body)));
  const mac = await crypto.subtle.importKey("raw", key, {name: "HMAC", hash: "SHA-256"}, false, ["sign"]);
  const code = "GTM-REVIEW." + words + "." + b64(new Uint8Array(await crypto.subtle.sign("HMAC", mac, utf.encode(words)))) + ".END";
  if ($("here")) {
    $("here").elements.answer.value = code;
    return $("here").submit();
  }
  $("code").value = code;
  $("work").hidden = true;
  $("done").hidden = false;
  $("done").scrollIntoView();
}
$("title").textContent = "Approve " + named(() => true) + "?";
$("who").append(text(D.asked_by), " asked you, ", text(D.manager), ", on " + day(D.asked_at) + ". It is about ", text(D.where), ".");
const merges = D.items.some((x) => !x.field), fields = [...new Set(D.items.map((x) => x.field).filter(Boolean))];
$("warning").textContent = [merges ? D.words.warning : "",
  fields.length ? "A correction writes over one detail. The old value is saved, and can be put back"
    + (merges ? ", except on a record that is then merged." : ".") : ""].filter(Boolean).join(" ");
$("each").textContent = "Say yes or no to each one";
$("signer").append("Signing as ", text(D.manager));
$("pass-words").textContent = D.first ? "Choose a passcode (8 characters or more)" : "Your passcode";
$("again-box").hidden = !D.first;
$("set").textContent = D.first
  ? (D.cleared_at ? "Your last passcode was cleared on " + day(D.cleared_at) + ". If you didn't ask for that, find out who did before you answer."
    : "This is your first time. You'll use this passcode for every request after this one, so nobody can answer for you.")
  : "You set it on " + day(D.set_at) + ". If that wasn't you, don't answer, and tell the person who set up GTM Stack.";
const parts = [["", "Everything"], ...(merges ? [["merges", "Merges"]] : []), ...fields.map((f) => ["=" + f, f])];
for (const [value, label] of parts) {
  const o = el("option", "", text(label).textContent);
  o.value = value;
  $("part").append(o);
}
$("part-box").hidden = parts.length < 3;
$("part").addEventListener("change", () => { part = $("part").value; at = 0; counts(); list(); });
for (const k of Object.keys(KINDS)) $("t-" + k).addEventListener("click", () => { show = k; at = 0; counts(); list(); });
$("safe").addEventListener("click", () => all(true, (i) => !D.items[i].doubt));
$("rest-yes").addEventListener("click", () => all(true, () => true));
$("rest-no").addEventListener("click", () => all(false, () => true));
const turn = (by) => () => { at += by; list(); $("merges").scrollIntoView(); };
$("back").addEventListener("click", turn(-1));
$("more").addEventListener("click", turn(1));
for (const [id, answer] of [["yes", "yes"], ["send-back", "back"]]) {
  $(id).addEventListener("click", () => {
    $(id).disabled = true;
    sign(answer).catch(() => problem("This browser can't sign. Open the page in Chrome, Edge, Safari or Firefox."))
      .finally(() => { $(id).disabled = false; });
  });
}
$("copy").addEventListener("click", async () => {
  $("code").select();
  try { await navigator.clipboard.writeText($("code").value); } catch { document.execCommand("copy"); }
  $("copy").textContent = "Copied";
});
counts();
list();
$("work").hidden = false;
