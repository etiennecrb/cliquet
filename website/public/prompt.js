// Switches the hero's example between processes: its prompt and the scene below.
const text = document.getElementById("pb-text");
const chips = document.querySelector(".pb-chips");
const scenes = document.querySelectorAll(".stage[data-scene]");
if (text && chips) {
  chips.hidden = false;
  for (const chip of chips.querySelectorAll("[data-prompt]")) {
    chip.addEventListener("click", () => {
      for (const other of chips.querySelectorAll("[data-prompt]")) other.setAttribute("aria-pressed", String(other === chip));
      text.textContent = chip.dataset.prompt;
      for (const scene of scenes) scene.hidden = scene.dataset.scene !== chip.dataset.scene;
    });
  }
}
