const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../../static/js/housing.js"), "utf8");

function housingPage({ building = "1", room = "101", entered = "" } = {}) {
  const listeners = {};
  const fields = {
    building: {
      value: building,
      addEventListener(event, listener) { listeners[event] = listener; },
    },
    room_number: {
      value: room,
      addEventListener(event, listener) { listeners[event] = listener; },
    },
    room_number_entered: { value: entered },
  };
  vm.runInNewContext(script, {
    document: {
      querySelector: () => ({
        dataset: { originalBuilding: "1", originalRoom: "101" },
        elements: { namedItem: (name) => fields[name] },
      }),
    },
  });
  return { fields, listeners };
}

test("changing buildings clears the previous room and re-entering marks the new value", () => {
  const { fields, listeners } = housingPage();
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

test("returning to the original building restores its room after changing the new building's room", () => {
  const { fields, listeners } = housingPage();
  fields.building.value = "2";
  listeners.change();
  fields.room_number.value = "B202";
  listeners.input();
  fields.building.value = "1";
  listeners.change();

  assert.equal(fields.room_number.value, "101");
  assert.equal(fields.room_number_entered.value, "");
});

test("deliberately clearing the original room survives a building round trip", () => {
  const { fields, listeners } = housingPage();
  fields.room_number.value = "";
  listeners.input();
  fields.building.value = "2";
  listeners.change();
  fields.building.value = "1";
  listeners.change();

  assert.equal(fields.room_number.value, "");
  assert.equal(fields.room_number_entered.value, "true");
});

test("a form rendered after a rejected move can restore the saved original room", () => {
  const { fields, listeners } = housingPage({ building: "2", room: "B202", entered: "true" });
  fields.building.value = "1";
  listeners.change();

  assert.equal(fields.room_number.value, "101");
  assert.equal(fields.room_number_entered.value, "");
});
