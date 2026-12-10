document.querySelectorAll("[data-flash-close]").forEach((button) => {
  button.addEventListener("click", () => button.closest(".flash-toast")?.remove());
});

document.querySelectorAll('.flash-toast[data-auto-dismiss="true"]').forEach((toast) => {
  window.setTimeout(() => toast.remove(), 6500);
});
