const housingForm = document.querySelector("[data-student-housing-form]");
if (housingForm) {
  const building = housingForm.elements.namedItem("building");
  const roomNumber = housingForm.elements.namedItem("room_number");
  const roomNumberEntered = housingForm.elements.namedItem("room_number_entered");
  const { originalBuilding, originalRoom } = housingForm.dataset;
  const isOriginalBuilding = () => originalBuilding && building.value === originalBuilding;
  let originalRoomDraft = isOriginalBuilding() ? roomNumber.value : originalRoom;
  let originalRoomEntered = isOriginalBuilding() ? roomNumberEntered.value : "";

  building.addEventListener("change", () => {
    roomNumber.value = isOriginalBuilding() ? originalRoomDraft : "";
    roomNumberEntered.value = isOriginalBuilding() ? originalRoomEntered : "";
  });

  roomNumber.addEventListener("input", () => {
    roomNumberEntered.value = "true";
    if (isOriginalBuilding()) {
      originalRoomDraft = roomNumber.value;
      originalRoomEntered = roomNumberEntered.value;
    }
  });
}
