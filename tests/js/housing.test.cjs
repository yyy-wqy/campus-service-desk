const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../../static/js/housing.js"), "utf8");

test("changing buildings clears the previous room and re-entering marks the new value", () => {
  const listeners = {};
  const fields = {
    building: {
      value: "1",
      addEventListener(event, listener) { listeners[event] = listener; },
    },
    room_number: {
      value: "101",
      addEventListener(event, listener) { listeners[event] = listener; },
    },
    room_number_entered: { value: "" },
  };
  vm.runInNewContext(script, {
    document: {
      querySelector: () => ({ elements: { namedItem: (name) => fields[name] } }),
    },
  });

  assert.equal(fields.room_number.value, "101");
  fields.building.value = "2";
  listeners.change();
  assert.equal(fields.room_number.value, "");
  assert.equal(fields.room_number_entered.value, "");

  fields.room_number.value = "101";
  listeners.input();
  assert.equal(fields.room_number.value, "101");
  assert.equal(fields.room_number_entered.value, "true");

  fields.building.value = "3";
  listeners.change();
  assert.equal(fields.room_number.value, "");
  assert.equal(fields.room_number_entered.value, "");
});
