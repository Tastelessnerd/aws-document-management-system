// Progressive enhancement only - every feature works without JavaScript.
document.addEventListener("DOMContentLoaded", () => {
  // Confirmation before destructive actions: <form data-confirm="Are you sure?">
  document.querySelectorAll("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!window.confirm(form.dataset.confirm)) event.preventDefault();
    });
  });

  // Upload drop zone: show the chosen file and reject oversized files early.
  document.querySelectorAll("[data-dropzone]").forEach((zone) => {
    const input = zone.querySelector("input[type=file]");
    const label = zone.querySelector("[data-dz-text]");
    const defaultText = label.textContent;
    const maxBytes = Number(input.dataset.maxBytes || 0);

    const formatSize = (bytes) =>
      bytes < 1024 * 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;

    const update = () => {
      const file = input.files && input.files[0];
      if (!file) {
        label.textContent = defaultText;
        zone.classList.remove("has-file");
        return;
      }
      if (maxBytes && file.size > maxBytes) {
        window.alert(`"${file.name}" is ${formatSize(file.size)}. The limit is ${formatSize(maxBytes)}.`);
        input.value = "";
        update();
        return;
      }
      label.textContent = `${file.name} · ${formatSize(file.size)}`;
      zone.classList.add("has-file");
    };

    input.addEventListener("change", update);
    ["dragenter", "dragover"].forEach((type) =>
      zone.addEventListener(type, () => zone.classList.add("is-dragover"))
    );
    ["dragleave", "drop"].forEach((type) =>
      zone.addEventListener(type, () => zone.classList.remove("is-dragover"))
    );
  });
});
