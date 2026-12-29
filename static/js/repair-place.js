// 室外工单沿用“公共区域 / 其他”，保留用户切换地点前已输入的内容。
(() => {
  const place = document.getElementById("id_building");
  const kind = document.getElementById("id_location_kind");
  const room = document.getElementById("id_room_number");
  const area = document.getElementById("id_public_area");
  const detail = document.getElementById("id_public_area_other");
  const other = area.querySelector("option[data-other]");
  const roomOption = kind.querySelector('option[value="room"]');
  const roomLabel = room.labels[0];
  const numbers = new Map();
  let currentPlace = place.value;
  let previous;

  function showField(field, enabled, visible = enabled) {
    const group = field.closest(".field-group");
    field.disabled = !enabled;
    group.hidden = !visible && !group.querySelector(".field-error");
  }

  function update() {
    const selection = place.selectedOptions[0]?.dataset || {};
    const outdoor = !!selection.outdoor;
    if (place.value !== currentPlace) {
      numbers.set(currentPlace, room.value);
      currentPlace = place.value;
      room.value = numbers.get(currentPlace) || "";
    }
    roomOption.textContent = selection.kind || "室内";
    roomLabel.textContent = selection.label || "室内位置";
    room.placeholder = selection.example || "请填写楼层、区域或门牌号";
    if (outdoor && !previous) {
      previous = {kind: kind.value, area: area.value};
      kind.value = "public_area";
      if (other) area.value = other.value;
    } else if (!outdoor && previous) {
      kind.value = previous.kind;
      area.value = previous.area;
      previous = null;
    }
    roomOption.disabled = outdoor;
    roomOption.hidden = outdoor;
    for (const option of area.options) {
      option.disabled = outdoor && !!other && option !== other;
    }
    showField(room, !outdoor && kind.value === "room");
    // 室外固定使用“其他”，保留提交值并省去重复的下拉选择。
    const shared = kind.value === "public_area";
    showField(area, shared, shared && !(outdoor && other));
    showField(detail, shared && area.value === other?.value);
    detail.placeholder = outdoor ? "请填写方位、附近建筑或设施编号" : "";
  }
  for (const field of [place, kind, area]) field.addEventListener("change", update);
  update();

  const date = document.getElementById("id_visit_date");
  const time = document.getElementById("id_preferred_visit_time");
  if (!date || !time) return;
  const clock = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  function updateSlots() {
    const now = new Date();
    const today = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" }).format(now);
    date.min = today;
    const cutoff = date.value === today ? clock.format(now) : "";
    for (const option of time.options) {
      option.disabled = !!option.value && option.value <= cutoff;
    }
    if (time.value && time.value <= cutoff) time.value = "";
  }
  date.addEventListener("change", updateSlots);
  time.addEventListener("focus", updateSlots);
  updateSlots();
})();
