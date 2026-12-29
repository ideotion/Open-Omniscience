// Row 1497: the list of unencrypted files, lifted from the shipped page file and run on the server's answers with a small DOM.
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(path.join(__dirname, "..", "src", "static", "app-backup.js"), "utf8");
const cut = (a, b) => { const i = src.indexOf(a), j = src.indexOf(b, i); assert.ok(i > 0 && j > i, a); return src.slice(i, j); };
const code = cut("function _uxSafetyCopiesLine", "async function _uxSafetyCopiesLoad")
  + cut("async function _uxSafetyCopiesLoad", "function _uxLeftoverKind")
  + cut("function _atRestLaneWord", "function _renderAtRest");

function el(tag) {
  return {
    tag, children: [], style: {}, attrs: {}, on: {}, textContent: "",
    append(...c) { this.children.push(...c); }, replaceChildren(...c) { this.children = c; },
    setAttribute(k, v) { this.attrs[k] = v; }, addEventListener(k, f) { this.on[k] = f; },
  };
}
const text = (n) => n.textContent + n.children.map(text).join(" | ");
const buttons = (n) => (n.tag === "button" ? [n] : []).concat(...n.children.map(buttons));

function page({ corpus = "encrypted", atRest, list, safety, yes = true, erase = { removed: true, message: "Overwritten, then deleted." } }) {
  const nodes = { "atrest-unencrypted": el("div"), "ux-imp-copies-list": el("div") };
  const seen = { posts: [], asked: [], toasts: [], reads: 0 };
  const deps = {
    window: {}, OOI18N: undefined, $: (id) => nodes[id], _atRestDoc: { corpus: { state: corpus }, at_rest: atRest },
    document: { createElement: el, getElementById: (id) => nodes[id] }, humanBytes: (n) => n + " B", fmtNum: String,
    confirm: (m) => { seen.asked.push(m); return yes; }, toast: (m, k) => seen.toasts.push([m, k]),
    _uxDeletedToast: (r) => seen.toasts.push([r.message, "ok"]),
    _uxLeftoverKind: String, _uxSafetyCopyDelete: () => {}, _uxLeftoverDelete: () => {},
    api: async (url, o) => {
      if (o) { seen.posts.push([url, JSON.parse(o.body)]); return erase; }
      if (url.endsWith("safety-copies")) return safety;
      seen.reads++;
      if (list instanceof Error) throw list;
      return list;
    },
  };
  const fns = new Function(...Object.keys(deps), code + "\nreturn { _unencryptedPanel, _uxSafetyCopiesLoad };")(...Object.values(deps));
  return { nodes, seen, ...fns };
}
const file = (o) => Object.assign({ place: "data", name: "pre-encrypt-x-custody_log.db", kind: "pre_encrypt", store: "custody", bytes: 5,
  state: "plaintext", changed_at: "2026-12-24T10:11:12+00:00", id: "ab", erase: true, why: null, checks_store: true }, o);
const KEPT = file({ name: "anchors.db", kind: "anchors", store: null, erase: false, why: "The app uses this file.", checks_store: false });
const WHERE = "It cannot find a copy that was moved or made elsewhere.";

(async () => {
  { // one line per file, each with what it is; a button only where the server offers it, and never one for all
    const p = page({ list: { files: [file(), KEPT], unread: 1, busy: [], kept: { n: 2, bytes: 70 } } });
    await p._unencryptedPanel();
    const box = p.nodes["atrest-unencrypted"], said = text(box);
    for (const s of ["Files that are not encrypted, or whose encryption could not be checked: 2", "pre-encrypt-x-custody_log.db", "copy made just before an encryption · Custody log",
      "5 B · changed 2026-12-24 10:11:12 UTC", "not encrypted", "Safety copies kept until a later import or restore has completed and been checked: 2 (70 B).", "anchors.db", "The app uses this file.", "Files or folders that could not be looked at: 1", WHERE]) {
      assert.ok(said.includes(s), s);
    }
    assert.strictEqual(buttons(box).length, 1);
    await buttons(box)[0].on.click();
    assert.deepStrictEqual(p.seen.posts, [["/api/backup/unencrypted-files/erase", { place: "data", name: "pre-encrypt-x-custody_log.db", id: "ab", confirm: true }]]);
    for (const s of ["pre-encrypt-x-custody_log.db", "5 B", "2026-12-24", "is checked first, which can take minutes", "On an SSD"]) assert.ok(p.seen.asked[0].includes(s), s);
    assert.deepStrictEqual(p.seen.toasts, [["Overwritten, then deleted.", "ok"]]);
    assert.strictEqual(p.seen.reads, 2, "the list is read again after an erase");
  }
  { // "no" sends nothing; a refusal is said as one
    const no = page({ list: { files: [file()], unread: 0, busy: [] }, yes: false });
    await no._unencryptedPanel();
    await buttons(no.nodes["atrest-unencrypted"])[0].on.click();
    assert.deepStrictEqual([no.seen.posts, no.seen.toasts], [[], []]);
    const kept = page({ list: { files: [file()], unread: 0, busy: [] }, erase: { removed: false, message: "It is kept." } });
    await kept._unencryptedPanel();
    await buttons(kept.nodes["atrest-unencrypted"])[0].on.click();
    assert.deepStrictEqual(kept.seen.toasts, [["It is kept.", "err"]]);
  }
  { // second part: "Encrypt" where the server offers it, beside "Erase" or alone, asked first, its answer said, the list read again
    const p = page({ list: { files: [file({ encrypt: true }), file({ name: "pre-restore-1.db", kind: "pre_restore", store: "corpus", erase: false, why: "It is kept.", encrypt: true })],
      unread: 0, busy: [] }, erase: { encrypted: true, message: "Encrypted. The unencrypted version was overwritten, then deleted.", note: "On an SSD." } });
    await p._unencryptedPanel();
    const b = buttons(p.nodes["atrest-unencrypted"]);
    assert.deepStrictEqual(b.map((x) => x.attrs["aria-label"]), ["Encrypt pre-encrypt-x-custody_log.db", "Erase pre-encrypt-x-custody_log.db", "Encrypt pre-restore-1.db"]);
    await b[2].on.click();
    assert.deepStrictEqual(p.seen.posts, [["/api/backup/unencrypted-files/encrypt", { place: "data", name: "pre-restore-1.db", id: "ab", confirm: true }]]);
    for (const s of ["pre-restore-1.db", "5 B", "2026-12-24", "the passphrase your library is open with", "It keeps its name", "about as much free space", "On an SSD"]) assert.ok(p.seen.asked[0].includes(s), s);
    assert.deepStrictEqual(p.seen.toasts, [["Encrypted. The unencrypted version was overwritten, then deleted. On an SSD.", undefined]]);
    assert.strictEqual(p.seen.reads, 2);
    const no = page({ list: { files: [file({ encrypt: true })], unread: 0, busy: [] }, erase: { encrypted: false, message: "It could not be encrypted, so it stays as it was." } });
    await no._unencryptedPanel();
    await buttons(no.nodes["atrest-unencrypted"])[0].on.click();
    assert.deepStrictEqual(no.seen.toasts, [["It could not be encrypted, so it stays as it was.", "err"]]);
    const busy = page({ list: { files: [file({ encrypt: true, erase: false, why: "It is kept." })], unread: 0, busy: ["import"] } });
    await busy._unencryptedPanel();
    assert.ok(!buttons(busy.nodes["atrest-unencrypted"]).length && text(busy.nodes["atrest-unencrypted"]).includes("Nothing can be encrypted while"));
  }
  { // nothing found is said with where the app looked; a failed look is never said as nothing found
    const none = page({ list: { files: [], unread: 0, busy: [] } });
    await none._unencryptedPanel();
    assert.ok(text(none.nodes["atrest-unencrypted"]).includes("No unencrypted copy was found in the places the app looks."));
    assert.ok(text(none.nodes["atrest-unencrypted"]).includes(WHERE));
    for (const list of [new Error("503"), { files: [], unread: null }]) {
      const bad = page({ list });
      await bad._unencryptedPanel();
      const said = text(bad.nodes["atrest-unencrypted"]);
      assert.ok(said.includes("The app could not look for unencrypted copies.") && !said.includes("No unencrypted copy"), said);
    }
  }
  { // row 1642: an unencrypted library the panel names above: never "none was found" under it, and the places are still said
    const old = page({ atRest: { old_library: { path: "/d/open_omniscience.db" } }, list: { files: [], unread: 0, busy: [] } });
    await old._unencryptedPanel();
    const said = text(old.nodes["atrest-unencrypted"]);
    assert.ok(said.includes(WHERE) && !said.includes("No unencrypted copy was found"), said);
  }
  { // no button while something runs, and why; nothing at all for a library that is itself unencrypted
    const busy = page({ list: { files: [file()], unread: 0, busy: ["import"] } });
    await busy._unencryptedPanel();
    assert.strictEqual(buttons(busy.nodes["atrest-unencrypted"]).length, 0);
    assert.ok(text(busy.nodes["atrest-unencrypted"]).includes("Nothing can be erased while"));
    const plain = page({ corpus: "plaintext", list: { files: [file()], unread: 0, busy: [] } });
    await plain._unencryptedPanel();
    assert.deepStrictEqual([plain.nodes["atrest-unencrypted"].children.length, plain.seen.reads], [0, 0]);
  }
  { // Import, Safety copies: the same lines, without the two kinds that section already lists
    const p = page({ safety: { copies: [], count: 0, leftovers: [], unrecorded: 0, busy: [] },
      list: { files: [file(), file({ kind: "pre_restore", name: "pre-restore-1.db" }), file({ kind: "export", name: "a.db.enc-1" })], unread: 0, busy: [] } });
    await p._uxSafetyCopiesLoad();
    const said = text(p.nodes["ux-imp-copies-list"]);
    assert.ok(said.includes("Other files that are not encrypted, or whose encryption could not be checked: 1") && said.includes("pre-encrypt-x-custody_log.db"), said);
    assert.ok(!said.includes("pre-restore-1.db") && !said.includes("a.db.enc-1"), said);
  }
})().catch((e) => { console.error(e); process.exit(1); });
