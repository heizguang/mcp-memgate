import { defineStore } from "pinia";
import { ref } from "vue";

export type ThemeMode = "light" | "dark";

const STORAGE_KEY = "memgate_theme";

function readInitialTheme(): ThemeMode {
  const saved = localStorage.getItem(STORAGE_KEY);
  return saved === "dark" ? "dark" : "light";
}

function applyThemeClass(mode: ThemeMode): void {
  const root = document.documentElement;
  if (mode === "dark") {
    root.classList.add("dark");
  } else {
    root.classList.remove("dark");
  }
}

export const useThemeStore = defineStore("theme", () => {
  const mode = ref<ThemeMode>(readInitialTheme());
  applyThemeClass(mode.value);

  function setTheme(next: ThemeMode): void {
    mode.value = next;
    localStorage.setItem(STORAGE_KEY, next);
    applyThemeClass(next);
  }

  function toggleTheme(): void {
    setTheme(mode.value === "light" ? "dark" : "light");
  }

  return {
    mode,
    setTheme,
    toggleTheme,
  };
});
