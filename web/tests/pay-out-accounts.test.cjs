const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");

const source = readFileSync(path.join(__dirname, "..", "src", "features", "payOutAccounts.ts"), "utf8");
const loaded = { exports: {} };
new Function("exports", "module", ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText)(loaded.exports, loaded);
const { payOutAccounts } = loaded.exports;

const accounts = [
  { id: "drawer", payment_channel: "cash" }, { id: "bank", payment_channel: "bank" },
  { id: "upi", payment_channel: "upi" }, { id: "card", payment_channel: "card" },
  { id: "owner-upi", payment_channel: "upi", party_id: "p1" },
];
const ids = list => list.map(account => account.id);

test("business payments never come out of card-machine or UPI collection accounts", () => {
  assert.deepEqual(ids(payOutAccounts(accounts)), ["drawer", "bank", "owner-upi"]);
  assert.deepEqual(ids(payOutAccounts(accounts, "cash")), ["drawer"]);
  assert.deepEqual(ids(payOutAccounts(accounts, "upi")), ["bank", "owner-upi"]);
});

