const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../../static/js/register.js"), "utf8");

// DOM doubles exercise attribute changes and event handlers without a browser
// dependency. Native format rejection is also covered by Django request tests.
function page(initialRole = "student") {
  function input(name, value = "") {
    const attributes = {};
    const listeners = {};
    return {
      name, id: `id_${name}`, value, dataset: {}, attributes,
      nativeValid: true, validationMessage: "",
      setAttribute(name, value) { attributes[name] = String(value); },
      getAttribute(name) { return attributes[name] ?? null; },
      removeAttribute(name) { delete attributes[name]; },
      setCustomValidity(message) { this.validationMessage = message; },
      get validity() { return { valid: this.nativeValid && !this.validationMessage }; },
      set maxLength(value) { attributes.maxlength = String(value); },
      get maxLength() { return Number(attributes.maxlength); },
      addEventListener(event, handler) { listeners[event] = handler; },
      emit(event) { listeners[event](); },
    };
  }
  const role = input("role", initialRole);
  const department = input("department");
  const username = input("username", "000000000001");
  const phone = input("phone", "00000000001");
  const realName = input("real_name");
  const nameHelp = { id: "id_real_name_helptext" };
  const email = input("email");
  const emailLabel = {};
  const emailHelp = { id: "id_email_helptext" };
  username.dataset = { accountMaxlength: "150", accountHelp: "原有账号规则" };
  const label = { textContent: "" };
  const help = { textContent: "" };
  const usernameError = { textContent: "" };
  const phoneError = { textContent: "" };
  const usernameGroup = { hidden: false };
  const maintenanceNote = { hidden: true };
  const verificationGroup = { hidden: initialRole !== "student" };
  const verificationCode = input("verification_code");
  const studentHidden = [department, input("organization_number")];
  const selectors = {
    "[data-username-group]": usernameGroup,
    "[data-maintenance-account-note]": maintenanceNote,
    "[data-verification-group]": verificationGroup,
    '[name="verification_code"]': verificationCode,
    '[name="role"]': role,
    '[name="department"]': department,
    '[name="username"]': username,
    '[name="real_name"]': realName,
    '[name="email"]': email,
    'label[for="id_email"]': emailLabel,
    '[name="phone"]': phone,
    'label[for="id_username"]': label,
    '[data-validation-error="username"]': usernameError,
    '[data-validation-error="phone"]': phoneError,
  };
  const form = {
    querySelector: (selector) => selectors[selector],
    querySelectorAll: (selector) => selector === "[data-student-hidden]" ? studentHidden : [],
  };
  vm.runInNewContext(script, {
    document: {
      querySelector: () => form,
      getElementById: id => ({ id_username_helptext: help, id_real_name_helptext: nameHelp, id_email_helptext: emailHelp })[id],
    },
  });
  return { role, department, username, phone, label, help, usernameError, phoneError, usernameGroup, maintenanceNote, verificationGroup, verificationCode, studentHidden,
    realName, nameHelp, emailLabel, emailHelp };
}

test("teacher uses staff number and only students see roster instructions", () => {
  const s = page("teacher");
  s.realName.setAttribute("aria-describedby", "id_real_name_error");
  for (const role of ["student", "teacher", "maintenance", "teacher", "student"]) {
    s.role.value = role;
    s.role.emit("change");
    if (role === "teacher") {
      assert.equal(s.label.textContent, "工号");
      assert.equal(s.username.placeholder, "请输入工号");
    }
    const student = role === "student";
    assert.equal(s.nameHelp.hidden, !student);
    assert.equal(s.nameHelp.textContent.includes("名单"), student);
    assert.equal(s.emailHelp.textContent.includes("名单"), student);
    assert.equal(s.emailLabel.textContent, student ? "邮箱" : "找回邮箱（选填）");
    assert.equal(s.realName.getAttribute("aria-describedby"),
      student ? "id_real_name_error id_real_name_helptext" : "id_real_name_error");
  }
});

test("hidden verification cannot block teacher or worker registration", () => {
  const state = page();
  for (const role of ["teacher", "maintenance", "student"]) {
    state.role.value = role;
    state.role.emit("change");
    assert.equal(state.verificationCode.disabled, role !== "student");
    assert.equal(state.verificationCode.required, role === "student");
  }
});

test("student verification fields and roster-owned fields follow the selected role", () => {
  const state = page("student");
  assert.equal(state.verificationGroup.hidden, false);
  assert.equal(state.department.hidden, true);
  assert.equal(state.studentHidden[1].hidden, true);
  state.role.value = "teacher";
  state.role.emit("change");
  assert.equal(state.verificationGroup.hidden, true);
  assert.equal(state.department.hidden, false);
  state.role.value = "maintenance";
  state.role.emit("change");
  assert.equal(state.verificationGroup.hidden, true);
  assert.equal(state.department.hidden, false);
  state.role.value = "student";
  state.role.emit("change");
  assert.equal(state.verificationGroup.hidden, false);
  assert.equal(state.department.hidden, true);
});

test("student inputs have exact digit constraints and keep leading zeros", () => {
  const { username, label } = page();
  assert.equal(username.attributes.pattern, "[0-9]{12}");
  assert.equal(username.attributes.minlength, "12");
  assert.equal(username.maxLength, 12);
  assert.equal(username.attributes.inputmode, "numeric");
  assert.equal(username.placeholder, "请输入 12 位学号");
  assert.equal(username.value, "000000000001");
  assert.equal(label.textContent, "学号");
});

test("teacher and maintenance accounts retain their usual limits", () => {
  for (const role of ["teacher", "maintenance"]) {
    const { username, help } = page(role);
    assert.equal(username.maxLength, 150);
    assert.equal(username.attributes.pattern, undefined);
    assert.equal(username.attributes.minlength, undefined);
    assert.equal(username.attributes.inputmode, undefined);
    if (role === "teacher") assert.equal(help.textContent, "原有账号规则");
    else {
      assert.equal(username.disabled, true);
      assert.equal(username.type, "hidden");
      assert.match(help.textContent, /平台生成/);
    }
  }
});

test("switching roles removes stale student errors and restores constraints", () => {
  const state = page();
  state.username.value = "teacher.account";
  state.username.nativeValid = false;
  state.username.emit("invalid");
  assert.equal(state.username.validationMessage, "请输入 12 位数字学号");
  assert.equal(state.usernameError.textContent, "请输入 12 位数字学号");
  state.role.value = "teacher";
  state.role.emit("change");
  assert.equal(state.username.validationMessage, "");
  assert.equal(state.usernameError.textContent, "");
  assert.equal(state.username.attributes.pattern, undefined);
  assert.equal(state.username.maxLength, 150);
  assert.equal(state.username.value, "teacher.account");
  state.role.value = "student";
  state.role.emit("change");
  assert.equal(state.username.attributes.pattern, "[0-9]{12}");
  assert.equal(state.username.maxLength, 12);
  assert.equal(state.username.value, "teacher.account");
});

test("phone validation shows a local error and clears it after correction", () => {
  const { phone, phoneError } = page("maintenance");
  phone.nativeValid = false;
  phone.emit("invalid");
  assert.equal(phone.validationMessage, "请输入 11 位数字手机号");
  assert.equal(phoneError.textContent, "请输入 11 位数字手机号");
  phone.nativeValid = true;
  phone.emit("input");
  assert.equal(phone.validationMessage, "");
  assert.equal(phoneError.textContent, "");
  assert.equal(phone.value, "00000000001");
});


test("teacher department requirement toggles with role", () => {
  const state = page("teacher");
  assert.equal(state.department.required, true);
  state.role.value = "student";
  state.role.emit("change");
  assert.equal(state.department.required, false);
});

test("maintenance credentials are not submitted and normal role restores input", () => {
  const state = page("maintenance");
  assert.equal(state.username.disabled, true);
  assert.equal(state.username.required, false);
  state.username.value = "maint_generated";
  state.role.value = "teacher";
  state.role.emit("change");
  assert.equal(state.username.disabled, false);
  assert.equal(state.username.required, true);
  assert.equal(state.username.type, "text");
  assert.equal(state.username.value, "");
});


test("maintenance hides the complete account group and shows only a note", () => {
  const state = page("student");
  assert.equal(state.usernameGroup.hidden, false);
  assert.equal(state.maintenanceNote.hidden, true);
  state.role.value = "maintenance";
  state.role.emit("change");
  assert.equal(state.usernameGroup.hidden, true);
  assert.equal(state.maintenanceNote.hidden, false);
  state.role.value = "teacher";
  state.role.emit("change");
  assert.equal(state.usernameGroup.hidden, false);
  assert.equal(state.maintenanceNote.hidden, true);
});
