/* Keep the last searched Riot ID + region in sync between the modern and
   classic frontends. Both pages run this same file. */
(function () {
  "use strict";

  var STORAGE_KEY = "mtrack.lastSearch";
  var ALLOWED_REGIONS = ["na1", "euw1", "eun1"];

  function readStored() {
    try {
      var raw = window.localStorage.getItem(STORAGE_KEY);
      if (!raw) {
        return null;
      }
      var parsed = JSON.parse(raw);
      if (!parsed || typeof parsed.riotID !== "string" || !parsed.riotID.trim()) {
        return null;
      }
      return {
        riotID: parsed.riotID.trim(),
        region: ALLOWED_REGIONS.indexOf(parsed.region) !== -1 ? parsed.region : null,
      };
    } catch (error) {
      return null;
    }
  }

  function saveSearch(riotID, region) {
    var name = String(riotID == null ? "" : riotID).trim();
    if (!name) {
      return;
    }
    try {
      window.localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          riotID: name,
          region: ALLOWED_REGIONS.indexOf(region) !== -1 ? region : null,
        })
      );
    } catch (error) {
      // Storage can be unavailable (private mode, disabled, quota). Ignore.
    }
  }

  function currentName() {
    var input = document.getElementById("nameInput");
    return input ? input.value : "";
  }

  function currentRegion() {
    var select = document.getElementById("region");
    var value = select ? select.value : "";
    return ALLOWED_REGIONS.indexOf(value) !== -1 ? value : null;
  }

  function saveCurrent() {
    saveSearch(currentName(), currentRegion());
  }

  function applyState(state) {
    var input = document.getElementById("nameInput");
    var select = document.getElementById("region");
    if (input) {
      input.value = state.riotID;
    }
    if (select && state.region) {
      select.value = state.region;
    }
  }

  function handoffUrl(target, state) {
    var params = ["user=" + encodeURIComponent(state.riotID)];
    if (state.region) {
      params.push("region=" + encodeURIComponent(state.region));
    }
    return target + (target.indexOf("?") === -1 ? "?" : "&") + params.join("&");
  }

  function autoSearch() {
    var form = document.getElementById("searchForm");
    if (form) {
      if (typeof form.requestSubmit === "function") {
        form.requestSubmit();
      } else {
        form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      }
      return;
    }

    // Classic UI has no form; it searches from the button's onclick handler.
    var button = document.getElementById("searchButton");
    if (button) {
      button.click();
    }
  }

  function init() {
    if (!document.getElementById("nameInput")) {
      return;
    }

    var params = new URLSearchParams(window.location.search);
    var handoffName = params.get("user");
    var handoffRegion = params.get("region");
    var state = null;

    if (handoffName && handoffName.trim()) {
      state = {
        riotID: handoffName.trim(),
        region: ALLOWED_REGIONS.indexOf(handoffRegion) !== -1 ? handoffRegion : null,
      };
      saveSearch(state.riotID, state.region);
      // One-time handoff params: drop them so a refresh does not replay them.
      try {
        window.history.replaceState(
          null,
          "",
          window.location.pathname + window.location.hash
        );
      } catch (error) {
        // Ignore.
      }
    } else {
      state = readStored();
    }

    if (!state) {
      return;
    }

    applyState(state);

    if (state.riotID.indexOf("#") !== -1) {
      autoSearch();
    }
  }

  function bindEvents() {
    var form = document.getElementById("searchForm");
    if (form) {
      form.addEventListener("submit", saveCurrent, true);
    }

    var button = document.getElementById("searchButton");
    if (button) {
      button.addEventListener("click", saveCurrent, true);
    }

    // The modern UI's player links search without submitting the form, and its
    // handler stops propagation, so catch the click in the capture phase.
    document.addEventListener(
      "click",
      function (event) {
        var target = event.target;
        var link = target && target.closest ? target.closest(".player-link") : null;
        if (link) {
          saveSearch(
            link.getAttribute("data-riot-id") || currentName(),
            currentRegion()
          );
        }
      },
      true
    );

    var toggle = document.getElementById("uiToggle");
    if (toggle) {
      toggle.addEventListener("click", function () {
        var name = currentName();
        var region = currentRegion();
        saveSearch(name, region);
        if (!name.trim()) {
          return;
        }
        var target = toggle.getAttribute("data-target") || toggle.getAttribute("href");
        if (target) {
          toggle.setAttribute(
            "href",
            handoffUrl(target, { riotID: name.trim(), region: region })
          );
        }
      });
    }
  }

  function start() {
    bindEvents();
    init();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
