const assert = require("node:assert/strict");
const { readFileSync, statSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");

const root = path.join(__dirname, "..");
const read = file => readFileSync(path.join(root, "src", file), "utf8");
const overview = JSON.parse(read("content/tutorials/overview.json"));

function track(file) {
  const content = readFileSync(path.join(root, "public", file), "utf8").replace(/\r\n/g, "\n");
  assert.ok(content.startsWith("WEBVTT\n"));
  const seconds = value => value.split(":").map(Number).reduce((total, part) => total * 60 + part, 0);
  return content.trim().split(/\n\n+/).slice(1).map(block => {
    const [timing, ...lines] = block.split("\n");
    const match = /^((?:\d{2}:)?\d{2}:\d{2}\.\d{3}) --> ((?:\d{2}:)?\d{2}:\d{2}\.\d{3})$/.exec(timing);
    assert.ok(match, `Invalid cue: ${timing}`);
    return { start: seconds(match[1]), end: seconds(match[2]), text: lines.join(" ").replace(/\s+/g, " ").trim() };
  });
}

function renderRoot(auth, base = "", customApi = "") {
  const exports = {};
  const jsx = (type, props) => ({ type, props });
  const mocks = {
    "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
    react: { createContext: () => ({}), useContext: () => auth },
    "react-router-dom": { Navigate: "Navigate" },
    "./tenantTransport": { tenantBase: () => base, tenantApiOrigin: () => customApi },
    "../pages/PlatformHomePage": { PlatformHomePage: "PlatformHomePage" },
  };
  const code = ts.transpileModule(read("features/auth.tsx"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  vm.runInNewContext(code, { exports, require: name => mocks[name] || {} });
  return exports.StorefrontRoot({ children: "storefront" });
}

test("platform home is public for visitors and signed-in users", () => {
  for (const user of [null, { tenant_slug: "acme" }]) {
    assert.equal(renderRoot({ loading: false, storefront: null, user }).type, "PlatformHomePage");
  }
});

test("tenant storefronts and tenant redirects remain intact", () => {
  assert.equal(renderRoot({ loading: false, storefront: { id: "c" }, user: null }, "/c/acme").props.children, "storefront");
  const missing = renderRoot({ loading: false, storefront: null, user: { tenant_slug: "acme" } }, "/c/acme");
  assert.equal(missing.type, "Navigate");
  assert.equal(missing.props.to, "/portal");
  const custom = renderRoot({ loading: false, storefront: null, user: { tenant_slug: "acme" } }, "", "https://api.store.test");
  assert.notEqual(custom.type, "PlatformHomePage");
});

test("marketing page has real routes and a video-only demo", () => {
  const page = read("pages/PlatformHomePage.tsx");
  for (const section of ["what-we-do", "how-it-works", "demo", "about", "contact"]) assert.match(page, new RegExp(`id="${section}"`));
  assert.match(page, /to="\/register"/);
  assert.match(page, /to="\/login"/);
  assert.match(page, /policyPath\("platform", "contact"\)/);
  assert.match(page, /policyRequest<PublicPolicy>\("\/legal\/platform\/contact"\)/);
  assert.match(page, /<video controls preload="metadata" playsInline/);
  assert.doesNotMatch(page, /<video[^>]*autoPlay/);
  assert.match(page, /import overview from "..\/content\/tutorials\/overview.json"/);
  assert.match(page, /<source src=\{overview.video\} type="video\/mp4"\/>/);
  assert.match(page, /<track kind="captions" src=\{overview.captions\} srcLang="en" label="English"\/>/);
  assert.match(page, /poster=\{overview.poster\}/);
  assert.doesNotMatch(page, /demo-transcript|demo-chapters|product-tour/);
  assert.match(page, /Help &amp; Guides/);
  for (const feature of ["bulk upload", "Books without the jargon", "Close each shop's day", "return goods to a supplier",
    "card machine payouts", "Queries", "Ask Tenali AI for help", "Nothing to install"]) assert.ok(page.includes(feature), feature);
  assert.ok(statSync(path.join(root, "public", "tenali-workspace-preview.jpg")).size > 10000);
});

test("overview video is a seekable local MP4 with captions and chapters inside its length", () => {
  const video = readFileSync(path.join(root, "public", overview.video));
  assert.equal(video.toString("ascii", 4, 8), "ftyp");
  assert.ok(video.includes(Buffer.from("avc1")), "video must contain H.264 media");
  assert.ok(video.includes(Buffer.from("mp4a")), "video must include narration and music");
  assert.ok(video.indexOf(Buffer.from("moov")) < video.indexOf(Buffer.from("mdat")), "metadata must precede media");
  const header = video.indexOf(Buffer.from("mvhd"));
  const duration = video.readUInt32BE(header + 20) / video.readUInt32BE(header + 16);
  assert.ok(Math.abs(duration - overview.duration) < 1, `video ${duration}s vs guide ${overview.duration}s`);
  assert.ok(overview.duration >= 240 && overview.duration <= 360, "overview should be about five minutes");
  assert.ok(statSync(path.join(root, "public", overview.poster)).size > 10000);
  const cues = track(overview.captions);
  assert.ok(cues.length >= overview.chapters.flatMap(chapter => chapter.steps).length);
  let previous = 0;
  for (const cue of cues) {
    assert.ok(cue.start >= previous - 0.01 && cue.end > cue.start && cue.end <= overview.duration + 0.01);
    previous = cue.end;
  }
  const chapters = track(overview.chaptersTrack);
  assert.deepEqual(chapters.map(chapter => chapter.text), overview.chapters.map(chapter => chapter.title));
  for (const [index, chapter] of overview.chapters.entries()) assert.ok(Math.abs(chapters[index].start - chapter.start) < 0.01);
});

test("marketing footer headings and links have explicit contrasting colors", () => {
  const css = read("pages/platform-home.css");
  assert.match(css, /\.marketing \.footer-grid strong \{ color: #172d4a;/);
  assert.match(css, /\.marketing \.footer-grid a, \.marketing \.footer-bottom a \{ color: #425f7d;/);
});
