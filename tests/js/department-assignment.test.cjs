const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../static/js/department-assignment.js"), "utf8");

test("switching department clears an ineligible worker and keeps a shared member eligible", () => {
  const options = [
    { value: "" },
    { value: "worker-one", dataset: { departments: "1" } },
    { value: "worker-two", dataset: { departments: "2" } },
    { value: "shared-worker", dataset: { departments: "1 2" } },
  ];
  const department = {
    value: "1",
    addEventListener(event, listener) { this[event] = listener; },
  };
  const worker = {
    value: "worker-one",
    options,
    get selectedOptions() { return options.filter(({ value }) => value === this.value); },
  };
  const form = { elements: { namedItem: (name) => ({ department, worker })[name] } };
  vm.runInNewContext(source, { document: { querySelectorAll: () => [form] } });
  assert.equal(worker.value, "worker-one");
  assert.equal(options[2].disabled, true);

  department.value = "2";
  department.change();
  assert.equal(worker.value, "");
  assert.equal(options[1].hidden, true);
  assert.equal(options[2].disabled, false);
  assert.equal(options[3].disabled, false);

  worker.value = "shared-worker";
  department.value = "1";
  department.change();
  assert.equal(worker.value, "shared-worker");
});
