// AI 辅助报修填写：根据故障描述建议故障类别与紧急程度，用户确认后提交。
// AI 不可用时提示手动选择，不影响报修主流程。
(() => {
  const btn = document.getElementById("ai-suggest-btn");
  const msg = document.getElementById("ai-suggest-msg");
  const description = document.getElementById("id_description");
  const category = document.getElementById("id_fault_category");
  const title = document.getElementById("id_title");
  if (!btn || !description || !category) return;

  function csrfToken() {
    const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : "";
  }

  btn.addEventListener("click", async () => {
    const text = description.value;
    if (!text.trim()) {
      msg.textContent = "请先填写故障描述，再让 AI 帮你选类别。";
      description.focus();
      return;
    }
    const previousCategory = category.value;
    btn.disabled = true;
    msg.textContent = "AI 正在分析…";
    try {
      const response = await fetch(btn.dataset.url, {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
        body: JSON.stringify({description: text}),
      });
      const data = await response.json();
      if (!response.ok) {
        msg.textContent = data.error || "AI 暂时无法给出建议，请手动选择。";
        return;
      }
      if (description.value !== text || category.value !== previousCategory) {
        msg.textContent = "描述或类别已修改，已保留你的填写内容。";
        return;
      }
      const id = String(data.category_id);
      const available = Array.from(category.options).some(
        option => option.value === id && !option.matches(":disabled")
      );
      if (!available) {
        msg.textContent = "建议类别在当前页面不可用，请手动选择或刷新页面。";
        return;
      }
      category.value = id;
      category.dispatchEvent(new Event("change", {bubbles: true}));
      if (title && !title.value.trim()) title.value = text.trim().slice(0, 30);
      const heading = `AI 建议：${data.category_name}${data.urgent ? "（紧急）" : ""}`;
      const reason = (data.reason || "").trim().replace(/[。.]+$/, "");
      const ending = /[！？!?]$/.test(reason) ? "" : "。";
      msg.textContent = heading + "\n" + (reason ? reason + ending : "") + "请核对后提交。";
    } catch (error) {
      msg.textContent = "网络异常，请手动选择故障类别。";
    } finally {
      btn.disabled = false;
    }
  });
})();
