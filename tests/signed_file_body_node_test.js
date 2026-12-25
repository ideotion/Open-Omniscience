// Row 1489: the page hands the server the text of a signed JSON file, not its own reading of it, and says the refusal
// in the reader's language.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// EXTRACTED from the shipped modules rather than re-typed.
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const read = (n) => fs.readFileSync(path.join(__dirname, "..", "src", "static", n), "utf-8");

const core = read("app-core.js");
const at = core.indexOf("function signedFileBody(");
assert.ok(at !== -1, "signedFileBody not found -- was it renamed?");
const signedFileBody = new Function(core.slice(at, core.indexOf("\n    }", at) + 6) + "\nreturn signedFileBody;")();

// both copies of a repeated field reach the server, in the file's own words
const twice = '{"manifest": {"a": 1}, "manifest": {"a": 2}}';
const body = signedFileBody(twice, {trusted_public_key: null});
assert.ok(body.includes(twice), body);
assert.deepStrictEqual(JSON.parse(body), {bundle: {manifest: {a: 2}}, trusted_public_key: null});
assert.deepStrictEqual(JSON.parse(signedFileBody('  {"x": [1.0, "\\ud800"]}\n')), {bundle: {x: [1, "\ud800"]}});

// a file cannot add a field beside "bundle", close it early, or send half a document
for (const bad of ['{}, "trusted_public_key": "aa"', '{}} , {"x": {}', "", "{", '{"a": 1}{"b": 2}', "undefined"]) {
  assert.throws(() => signedFileBody(bad, {trusted_public_key: null}), undefined, JSON.stringify(bad));
}

// both pages that post a signed JSON file use it, and never write their own reading of it
const evidence = read("app-evidence.js"), home = read("app-home.js"), claim = read("app-claim.js");
assert.ok(/evidence\/verify", \{method: "POST", body: signedFileBody\(text, /.test(evidence));
assert.ok(/annotations\/import", \{method:"POST", body: signedFileBody\(text\)/.test(home));
assert.ok(!/JSON\.stringify\(\{bundle/.test(evidence + home));

// one sentence, on all three pages, that is a key of the locale files
const said = "The file gives the same field twice, so two programs could read different content in it. It is refused, whatever its signature says.";
for (const [name, src] of [["evidence", evidence], ["home", home], ["claim", claim]]) assert.ok(src.includes(`t("${said}")`), name);
assert.ok(Object.prototype.hasOwnProperty.call(JSON.parse(read("locales/fr.json")), said));
console.log("all checks passed");
