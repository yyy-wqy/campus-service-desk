document.querySelectorAll("[data-department-assignment]").forEach((form) => {
  const department = form.elements.namedItem("department");
  const worker = form.elements.namedItem("worker");

  function updateCandidates() {
    for (const option of worker.options) {
      if (!option.value) continue;
      const departments = option.dataset.departments.split(" ");
      option.disabled = !departments.includes(department.value);
      option.hidden = option.disabled;
    }
    if (worker.selectedOptions[0]?.disabled) worker.value = "";
  }

  department.addEventListener("change", updateCandidates);
  updateCandidates();
});
