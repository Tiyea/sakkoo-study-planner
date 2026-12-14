// Instant estimate only. A typed position is never persisted until explicit submit.
document.addEventListener("input", (event) => {
  const input = event.target;
  if (!input.matches(".bookmark input[name=position]")) return;
  const card = input.closest(".bookmark");
  const hint = card.querySelector(".estimate");
  const speed = Number(card.dataset.speed);
  const end = Number(card.dataset.end);
  const old = Number(input.form.elements.expected.value);
  const value = input.value.trim().replace(/[۰-۹٠-٩]/g, c => String(c.charCodeAt(0) % 16));
  const parts = value.split(":").map(Number);
  const seconds = parts.length === 1 ? parts[0] * 60 : parts.reduce((s,n) => s * 60 + n, 0);
  let invalid = "";
  if (value && !/^\d{1,5}(?::[0-5]\d){0,2}$/.test(value)) invalid = "Use minutes, M:SS or H:MM:SS.";
  else if (value && seconds <= old) invalid = "Enter a point after the saved position.";
  else if (seconds > end) invalid = "That is past the end of the video.";
  const left = Math.ceil((end - seconds) / (60 * speed));
  hint.classList.toggle("invalid", Boolean(invalid));
  hint.textContent = invalid || (!value ? "Minutes or M:SS from the video, not time spent studying."
    : seconds === end ? "Saving the end marks this lesson watched."
    : "After saving: " + left + " min left at " + speed + "×.");
});
document.addEventListener("click", event => {
  if (event.target.closest(".bookmark-refresh")) location.reload();
});
