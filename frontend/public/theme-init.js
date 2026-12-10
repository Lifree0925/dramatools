try {
  if (localStorage.getItem("dramatools-theme") === "dark") {
    document.documentElement.classList.add("dark");
  }
} catch {
  // localStorage 不可用时保持默认浅色
}
