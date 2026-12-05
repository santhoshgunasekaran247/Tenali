const assert = require("node:assert/strict");
const { existsSync, readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");

const root = path.join(__dirname, "..");
const read = file => readFileSync(path.join(root, "src", file), "utf8");
const guides = ["overview", "detailed"].map(name => JSON.parse(read(`content/tutorials/${name}.json`)));

function load(file, mocks) {
  const exports = {};
  const code = ts.transpileModule(read(file), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
  }).outputText;
  vm.runInNewContext(code, { exports, require: name => mocks[name] || {} });
  return exports;
}

function renderHelp(video) {
  const jsx = (type, props) => ({ type, props });
  const help = load("pages/HelpPage.tsx", {
    "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
    react: { useRef: () => ({ current: video }), useState: initial => [initial, () => {}] },
    "react-router-dom": { Link: "Link" },
    "../content/tutorials/overview.json": guides[0],
    "../content/tutorials/detailed.json": guides[1],
  });
  const nodes = [];
  const visit = node => {
    if (Array.isArray(node)) node.forEach(visit);
    else if (node && typeof node === "object") { nodes.push(node); visit(node.props?.children); }
  };
  visit(help.HelpPage());
  return { help, nodes };
}

test("every guide step points at a real menu entry and its timings run in order", () => {
  const navigation = load("features/portalNavigation.ts", { "./generalLedger": { generalLedgerEnabled: () => true } });
  const paths = new Set(navigation.portalEntries.map(entry => entry.path));
  assert.ok(paths.has("/portal/help"), "Help & Guides must be in the menu");
  const routes = read("App.tsx");
  for (const guide of guides) {
    assert.ok(guide.duration > 0, `${guide.id} video has not been built`);
    let previous = 0;
    for (const chapter of guide.chapters) {
      assert.equal(chapter.start, chapter.steps[0].start);
      for (const step of chapter.steps) {
        assert.ok(step.start >= previous && step.end > step.start, `${guide.id}/${step.id} timing`);
        previous = step.end;
        assert.ok(step.narration.length > 20 && step.explain.length > 0, `${guide.id}/${step.id} needs words`);
        if (step.screen) assert.ok(routes.includes(`path="${step.screen}"`), `${step.screen} has no route`);
      }
    }
    assert.ok(Math.abs(previous - guide.duration) < 0.01);
    for (const file of [guide.video, guide.poster, guide.captions, guide.chaptersTrack, guide.pdf].filter(Boolean)) {
      assert.ok(existsSync(path.join(root, "public", file)), `${file} is missing; run tools/tutorial/build.py`);
    }
  }
  assert.ok(guides[1].pdf, "the detailed guide has a PDF");
  assert.ok(guides[1].chapters.flatMap(chapter => chapter.steps).every(step => !step.screen || step.how?.length),
    "every detailed screen step says what to do");
});

test("help page plays a step from its start time and links to the screen", () => {
  let played = 0;
  const video = { currentTime: 0, scrollIntoView() {}, play: () => { played++; return Promise.resolve(); } };
  const { help, nodes } = renderHelp(video);
  const step = guides[1].chapters[1].steps[0];
  const button = nodes.find(node => node.type === "button" && [].concat(node.props.children).includes(help.clock(step.start))
    && [].concat(node.props.children).some(child => typeof child === "string" && child.includes("Play from")));
  button.props.onClick();
  assert.ok(played === 1 && video.currentTime > 0);
  assert.ok(nodes.some(node => node.type === "Link" && node.props.to === step.screen));
  assert.ok(nodes.some(node => node.type === "a" && node.props.href === guides[1].pdf && "download" in node.props));
});

test("guide search matches every word across the step text", () => {
  const { help } = renderHelp({});
  const step = { title: "Close the day", menu: "Accounting > Store close", explain: ["Count the cash in the drawer."], how: [] };
  assert.ok(help.matchesSearch(step, ""));
  assert.ok(help.matchesSearch(step, "close CASH"));
  assert.ok(!help.matchesSearch(step, "close stock"));
  assert.equal(help.clock(125.4), "2:05");
});
