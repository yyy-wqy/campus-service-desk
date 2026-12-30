const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../static/js/ai-suggest.js"), "utf8");

function form({ missing = false, disabled = false, reason, urgent = false } = {}) {
  const button = {
    dataset: { url: "/tickets/ai-suggest/" },
    addEventListener(event, listener) { this[event] = listener; },
  };
  const category = {
    value: "1",
    options: [{ value: "1", matches: () => false }],
    changes: 0,
    dispatchEvent() { this.changes++; },
  };
  if (!missing) category.options.push({ value: "2", matches: selector => disabled && selector === ":disabled" });
  const description = { value: "      " + "水".repeat(494) + "MARKER" };
  const title = { value: "" };
  const message = {};
  const fields = {
    "ai-suggest-btn": button, "ai-suggest-msg": message,
    id_description: description, id_fault_category: category, id_title: title,
  };
  const sent = [];
  vm.runInNewContext(source, {
    Event,
    document: { getElementById: id => fields[id], querySelector: () => null },
    fetch: async (url, request) => {
      sent.push(JSON.parse(request.body).description);
      return { ok: true, json: async () => ({ category_id: 2, category_name: "水电", reason, urgent }) };
    },
  });
  return { button, category, description, title, message, sent };
}

test("separate the suggestion heading and avoid duplicate punctuation", async () => {
  for (const [reason, expected] of [
    ["漏水。", "漏水。"], ["漏水。。 ", "漏水。"], ["漏水", "漏水。"],
    ["请注意！", "请注意！"], ["", ""],
  ]) {
    const { button, message } = form({ reason, urgent: true });
    await button.click();
    assert.equal(message.textContent, "AI 建议：水电（紧急）\n" + expected + "请核对后提交。");
  }
});

test("send the untrimmed description and apply an available suggestion", async () => {
  const { button, category, description, sent } = form();
  await button.click();
  assert.deepEqual(sent, [description.value]);
  assert.equal(category.value, "2");
  assert.equal(category.changes, 1);
});

for (const state of ["missing", "disabled"]) {
  test(`preserve the current selection when the category is ${state}`, async () => {
    const { button, category, title, message } = form({ [state]: true });
    await button.click();
    assert.equal(category.value, "1");
    assert.equal(category.changes, 0);
    assert.equal(title.value, "");
    assert.match(message.textContent, /手动选择/);
    assert.equal(button.disabled, false);
  });
}

test("changing leading whitespace invalidates a pending response", async () => {
  const { button, category, description } = form();
  const pending = button.click();
  description.value = description.value.trim();
  await pending;
  assert.equal(category.value, "1");
  assert.equal(category.changes, 0);
});
