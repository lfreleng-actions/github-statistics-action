// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: 2026 The Linux Foundation
"use strict";

(function () {
  var storageKey = "github-statistics-theme";
  var root = globalThis.document.documentElement;
  var savedTheme;

  try {
    savedTheme = globalThis.localStorage.getItem(storageKey);
  } catch (error) {
    console.warn("Unable to read the saved theme preference.", error);
  }
  if (savedTheme === "light" || savedTheme === "dark") {
    root.dataset.theme = savedTheme;
  }

  function setButton(button) {
    var light = root.dataset.theme === "light";
    var next = light ? "dark" : "light";
    button.textContent = light ? "Dark" : "Light";
    button.setAttribute("aria-label", "Switch to " + next + " theme");
  }

  function setupToggle() {
    var button = globalThis.document.getElementById("theme-toggle");
    if (!button) {
      return;
    }

    setButton(button);
    button.hidden = false;
    button.addEventListener("click", function () {
      var next = root.dataset.theme === "light" ? "dark" : "light";
      root.dataset.theme = next;
      setButton(button);
      try {
        globalThis.localStorage.setItem(storageKey, next);
      } catch (error) {
        console.warn("Unable to save the theme preference.", error);
      }
    });
  }

  if (globalThis.document.readyState === "loading") {
    globalThis.document.addEventListener("DOMContentLoaded", setupToggle);
  } else {
    setupToggle();
  }
})();
