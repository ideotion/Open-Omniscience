/* Row 1469: the REAL reader page in a real browser, in German: the stored text stays as stored, the interface is translated.
   argv: the page's HTML file, the static folder. Every request is answered from here; nothing leaves the process. */
"use strict";
const fs = require("fs"), path = require("path");
const { chromium } = require("playwright");
(async () => {
  const [, , htmlFile, staticDir] = process.argv;
  const TYPES = { ".js": "text/javascript", ".css": "text/css", ".json": "application/json", ".woff2": "font/woff2" };
  const b = await chromium.launch();
  const p = await b.newPage();
  const errors = [];
  p.on("pageerror", (e) => errors.push(String(e)));
  await p.addInitScript(() => localStorage.setItem("oo.lang", "de"));
  await p.route("**/*", (r) => {
    const u = new URL(r.request().url());
    if (u.pathname === "/view") return r.fulfill({ contentType: "text/html; charset=utf-8", body: fs.readFileSync(htmlFile) });
    if (u.pathname.startsWith("/static/")) {
      const f = path.join(staticDir, u.pathname.slice(8));
      if (fs.existsSync(f)) return r.fulfill({ contentType: TYPES[path.extname(f)] || "application/octet-stream", body: fs.readFileSync(f) });
    }
    if (u.pathname === "/api/insights/corpus-keywords")
      return r.fulfill({ json: { terms: [{ term: "confirmed", mentions: 2 }, { term: "ministry", mentions: 1 }] } });
    return r.fulfill({ status: 404, json: {} });
  });
  await p.goto("http://reader.test/view");
  await p.waitForSelector("#rp-read a.r-kw-mark");
  await p.waitForTimeout(400);
  const read = () => p.evaluate(() => ({
    h1: document.querySelector("h1").textContent,
    body: document.querySelector("#rp-read article").textContent,
    marks: [...document.querySelectorAll("#rp-read a.r-kw-mark")].map((a) => a.textContent),
    hover: document.querySelector("#rp-read a.r-kw-mark").title,
    profile: [...document.querySelectorAll("section .mrow")].map((r) => r.textContent),
    cited: [...document.querySelectorAll(".cites li a")].map((a) => a.textContent),
    meta: document.querySelector("#rp-read .meta").textContent,
    tab: document.querySelector('[data-rtab="keywords"]').textContent,
  }));
  const de = await read();
  await p.evaluate(() => window.OOI18N.setLang("fr"));
  await p.waitForTimeout(400);
  const fr = await read();
  await b.close();
  console.log(JSON.stringify({ de, fr, errors }));
})().catch((e) => { console.error(String(e)); process.exit(3); });
