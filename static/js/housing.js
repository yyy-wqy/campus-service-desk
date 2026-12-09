const housingForm = document.querySelector("[data-student-housing-form]");
if (housingForm) {
  const building = housingForm.elements.namedItem("building");
  const roomNumber = housingForm.elements.namedItem("room_number");
  const roomNumberEntered = housingForm.elements.namedItem("room_number_entered");

  building.addEventListener("change", () => {
    roomNumber.value = "";
    roomNumberEntered.value = "";
  });

  roomNumber.addEventListener("input", () => {
    roomNumberEntered.value = "true";
  });
}
