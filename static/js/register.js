(() => {
  const form = document.querySelector("[data-registration-form]");
  if (!form) return;

  const role = form.querySelector('[name="role"]');
  const username = form.querySelector('[name="username"]');
  const phone = form.querySelector('[name="phone"]');
  const verificationGroup = form.querySelector("[data-verification-group]");
  const verificationCode = form.querySelector('[name="verification_code"]');
  const usernameLabel = form.querySelector(`label[for="${username.id}"]`);
  const usernameHelp = document.getElementById(`${username.id}_helptext`);
  const realName = form.querySelector('[name="real_name"]');
  const nameHelp = document.getElementById(`${realName.id}_helptext`);
  const email = form.querySelector('[name="email"]');
  const emailLabel = form.querySelector(`label[for="${email.id}"]`);
  const emailHelp = document.getElementById(`${email.id}_helptext`);
  const phoneError = "请输入 11 位数字手机号";
  const studentError = "请输入 12 位数字学号";

  const feedback = (input) => form.querySelector(`[data-validation-error="${input.name}"]`);
  const validate = (input, message) => {
    input.setCustomValidity("");
    const valid = input.validity.valid;
    if (!valid && message) input.setCustomValidity(message);
    feedback(input).textContent = valid ? "" : message;
  };

  const syncRole = () => {
    const student = role.value === "student";
    const maintenance = role.value === "maintenance";
    if (nameHelp) {
      nameHelp.hidden = !student;
      nameHelp.textContent = student ? "须与学院有效名单中的姓名一致。" : "";
      const descriptions = new Set((realName.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean));
      if (student) descriptions.add(nameHelp.id);
      else descriptions.delete(nameHelp.id);
      if (descriptions.size) realName.setAttribute("aria-describedby", [...descriptions].join(" "));
      else realName.removeAttribute("aria-describedby");
    }
    emailLabel.textContent = student ? "邮箱" : "找回邮箱（选填）";
    emailHelp.textContent = student
      ? "如名单有可信预留邮箱，将只发送至预留邮箱；否则发送至此处填写的邮箱。"
      : "用于接收密码重置链接，请填写本人可访问的邮箱。";
    if (verificationGroup) verificationGroup.hidden = !student;
    if (verificationCode) {
      verificationCode.required = student;
      verificationCode.disabled = !student;
    }
    for (const element of form.querySelectorAll("[data-student-hidden]")) {
      element.hidden = student;
    }
    form.querySelector("[data-username-group]").hidden = maintenance;
    form.querySelector("[data-maintenance-account-note]").hidden = !maintenance;
    const department = form.querySelector('[name="department"]');
    if (department) department.required = role.value === "teacher";
    username.disabled = maintenance;
    username.required = !maintenance;
    username.type = maintenance ? "hidden" : "text";
    if (!maintenance && username.value.startsWith("maint_")) username.value = "";
    username.setCustomValidity("");
    feedback(username).textContent = "";
    username.maxLength = student ? 12 : Number(username.dataset.accountMaxlength);
    username.placeholder = student ? "请输入 12 位学号" : "请输入工号";
    usernameLabel.textContent = student ? "学号" : "工号";
    usernameHelp.textContent = student
      ? "学号须为 12 位半角数字（0–9），前导零会保留。"
      : username.dataset.accountHelp;
    if (maintenance) {
      usernameLabel.textContent = "维修登录账号";
      usernameHelp.textContent = "注册成功后由平台生成登录账号，请在成功提示中查看并保存。";
    }
    if (student) {
      username.setAttribute("minlength", "12");
      username.setAttribute("pattern", "[0-9]{12}");
      username.setAttribute("inputmode", "numeric");
      username.setAttribute("title", studentError);
    } else {
      for (const attribute of ["minlength", "pattern", "inputmode", "title"]) {
        username.removeAttribute(attribute);
      }
    }
  };

  for (const event of ["input", "invalid"]) {
    phone.addEventListener(event, () => validate(phone, phoneError));
    username.addEventListener(event, () => validate(
      username, role.value === "student" ? studentError : ""
    ));
  }
  role.addEventListener("change", syncRole);
  syncRole();

  const sendButton = form.querySelector('button[value="send_code"]');
  const status = form.querySelector("[data-code-status]");
  if (!sendButton || !status) return;

  // Keep the registration form (including both passwords) in the current page.
  sendButton.type = "button";
  let revision = 0;
  function clearStatus() {
    revision++;
    status.textContent = "";
  }
  role.addEventListener("change", clearStatus);
  for (const input of [username, realName, email]) input.addEventListener("input", clearStatus);

  sendButton.addEventListener("click", async () => {
    if (sendButton.disabled || role.value !== "student") return;
    const sentRevision = revision;
    sendButton.disabled = true;
    status.textContent = "正在申请验证码…";
    try {
      // The submit button named "action" shadows form.action in browsers.
      const response = await fetch(form.getAttribute("action"), {
        method: "POST",
        headers: {Accept: "application/json"},
        body: new URLSearchParams({
          csrfmiddlewaretoken: form.querySelector('[name="csrfmiddlewaretoken"]').value,
          action: "send_code",
          username: username.value,
          real_name: realName.value,
          email: email.value,
        }),
      });
      const data = await response.json();
      if (sentRevision !== revision) return;
      status.textContent = data.message || "申请失败，请稍后重试。";
    } catch {
      if (sentRevision === revision) status.textContent = "未能确认验证码发送结果，请稍后重试。";
    } finally {
      sendButton.disabled = false;
    }
  });
})();
