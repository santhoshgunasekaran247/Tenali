const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const vm = require("node:vm");

function compile(file, overrides) {
  const source = readFileSync(path.join(__dirname, "..", "src", file), "utf8").replaceAll("import.meta.env", "__testEnv");
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2020 } }).outputText;
  const exports = {};
  vm.runInNewContext(code, { exports, Error, BigInt, __testEnv: {}, require: name => overrides[name] || require(name) });
  return exports;
}
const helper = compile("features/testInventoryReceipts.ts", { "./tenantTransport": {} });
const feature = compile("features/testGoodsInvoice.ts", { "./testInventoryReceipts": helper });
const { company, input, responses } = JSON.parse(readFileSync(0, "utf8"));
assert.equal(feature.validGoodsInput(input), true);
for (const response of responses) {
  assert.equal(typeof response.invoice.total, "number");
  assert.equal(typeof response.invoice.document_data.lines[0].quantity, "string");
  assert.equal(typeof response.invoice.document_data.lines[0].rate, "string");
  assert.equal(feature.validateGoodsResult(response, company, input), response.invoice.invoice_number);
  assert.throws(() => feature.validateGoodsResult({ ...response, voucher_id: null }, company, input));
}
