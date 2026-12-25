/* Keep the last searched Riot ID + region in sync between the modern and
   classic frontends, and mirror the active player into shareable profile URLs
   (/summoners/<region>/<GameName-Tagline>) on the modern frontend. */
(function () {
  "use strict";

  var STORAGE_KEY = "mtrack.lastSearch";
  var ALLOWED_REGIONS = ["na1", "euw1", "eun1"];
  var REGION_TO_SLUG = { na1: "na", euw1: "euw", eun1: "eune" };
  var SLUG_TO_REGION = { na: "na1", euw: "euw1", eune: "eun1" };

  function isModernUI() {
    return Boolean(document.getElementById("searchForm"));
  }

  function splitRiotID(riotID) {
    var raw = String(riotID == null ? "" : riotID).trim();
    var hash = raw.lastIndexOf("#");
    if (hash <= 0 || hash >= raw.length - 1) {
      return null;
    }
    var gameName = raw.slice(0, hash).trim();
    var tagLine = raw.slice(hash + 1).trim();
    if (!gameName || !tagLine) {
      return null;
    }
    return { gameName: gameName, tagLine: tagLine };
  }

  function profilePath(region, riotID) {
    var parts = splitRiotID(riotID);
    var slug = REGION_TO_SLUG[region] || "na";
    if (!parts) {
      return "/";
    }
    return (
      "/summoners/" +
      slug +
      "/" +
      encodeURIComponent(parts.gameName) +
      "-" +
      encodeURIComponent(parts.tagLine)
    );
  }

  function parseProfilePath(pathname) {
    var match = /^\/summoners\/(na|euw|eune)\/(.+)$/i.exec(String(pathname || ""));
    if (!match) {
      return null;
    }
    var region = SLUG_TO_REGION[match[1].toLowerCase()];
    if (!region) {
      return null;
    }
    var decoded = match[2];
    try {
      decoded = decodeURIComponent(decoded);
    } catch (error) {
      // Keep raw segment if malformed percent-encoding.
    }
    var dash = decoded.lastIndexOf("-");
    if (dash <= 0 || dash >= decoded.length - 1) {
      return null;
    }
    var gameName = decoded.slice(0, dash).trim();
    var tagLine = decoded.slice(dash + 1).trim();
    if (!gameName || !tagLine) {
      return null;
    }
    return { riotID: gameName + "#" + tagLine, region: region };
  }

  function pushProfile(region, riotID) {
    if (!isModernUI()) {
      return;
    }
    var target = profilePath(region, riotID);
    if (target === "/" || window.location.pathname === target) {
      return;
    }
    try {
      window.history.pushState(
        { riotID: riotID, region: region },
        "",
        target
      );
    } catch (error) {
      // Ignore history API failures.
    }
  }

  function replaceProfile(region, riotID) {
    if (!isModernUI()) {
      return;
    }
    var target = profilePath(region, riotID);
    if (target === "/" || window.location.pathname === target) {
      return;
    }
    try {
      window.history.replaceState(
        { riotID: riotID, region: region },
        "",
        target
      );
    } catch (error) {
      // Ignore history API failures.
    }
  }

  window.MTrackURL = {
    profilePath: profilePath,
    parseProfilePath: parseProfilePath,
    pushProfile: pushProfile,
    replaceProfile: replaceProfile,
  };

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

  function readInitialFromDOM() {
    var body = document.body;
    if (!body || !body.dataset) {
      return null;
    }
    var riotID = (body.dataset.initialRiotId || "").trim();
    var region = (body.dataset.initialRegion || "").trim();
    if (!riotID) {
      return null;
    }
    return {
      riotID: riotID,
      region: ALLOWED_REGIONS.indexOf(region) !== -1 ? region : null,
    };
  }

  function init() {
    if (!document.getElementById("nameInput")) {
      return;
    }

    var params = new URLSearchParams(window.location.search);
    var handoffName = params.get("user");
    var handoffRegion = params.get("region");
    var state = null;
    var fromPath = false;

    // 1. Shareable URL path (/summoners/<region>/<GameName-Tagline>)
    var pathState = isModernUI() ? parseProfilePath(window.location.pathname) || readInitialFromDOM() : null;
    if (pathState) {
      state = pathState;
      fromPath = true;
      saveSearch(state.riotID, state.region);
    } else if (handoffName && handoffName.trim()) {
      // 2. One-time handoff params (e.g. switching from /classic)
      state = {
        riotID: handoffName.trim(),
        region: ALLOWED_REGIONS.indexOf(handoffRegion) !== -1 ? handoffRegion : null,
      };
      saveSearch(state.riotID, state.region);
      try {
        if (isModernUI() && state.riotID.indexOf("#") !== -1) {
          var cleanPath = profilePath(state.region || currentRegion() || "na1", state.riotID);
          window.history.replaceState(state, "", cleanPath);
          fromPath = true;
        } else {
          window.history.replaceState(
            null,
            "",
            window.location.pathname + window.location.hash
          );
        }
      } catch (error) {
        // Ignore.
      }
    } else {
      // 3. Fallback to last search saved in localStorage
      state = readStored();
    }

    if (!state) {
      return;
    }

    applyState(state);

    if (state.riotID.indexOf("#") !== -1) {
      if (fromPath) {
        window.__mtrackSkipPush = true;
      }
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

    if (isModernUI()) {
      window.addEventListener("popstate", function (event) {
        var next =
          (event.state && event.state.riotID && event.state) ||
          parseProfilePath(window.location.pathname);
        if (next && next.riotID && next.riotID.indexOf("#") !== -1) {
          saveSearch(next.riotID, next.region);
          applyState(next);
          window.__mtrackSkipPush = true;
          autoSearch();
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
