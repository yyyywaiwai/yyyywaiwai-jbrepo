(function () {
  var root = document.documentElement;

  // Text cut after a few lines, with a "more" button when it overflows.
  var clamps = document.querySelectorAll(".clamp");
  function updateClamps() {
    clamps.forEach(function (clamp) {
      if (clamp.classList.contains("is-open")) return;
      var more = clamp.querySelector(".more");
      if (more) more.hidden = clamp.scrollHeight <= clamp.clientHeight + 2;
    });
  }
  clamps.forEach(function (clamp) {
    var more = clamp.querySelector(".more");
    if (!more) return;
    more.addEventListener("click", function () {
      clamp.classList.add("is-open");
      more.hidden = true;
    });
  });

  // Language segmented control
  var langButtons = document.querySelectorAll("[data-set-lang]");
  function syncLangButtons() {
    var current = root.getAttribute("data-lang") || "en";
    langButtons.forEach(function (button) {
      button.setAttribute("aria-pressed", String(button.getAttribute("data-set-lang") === current));
    });
  }
  function setLang(lang) {
    if (root.getAttribute("data-lang") === lang) return;
    root.setAttribute("data-lang", lang);
    root.lang = lang;
    try {
      localStorage.setItem("lang", lang);
    } catch (e) {}
    syncLangButtons();
    updateClamps();
  }
  langButtons.forEach(function (button) {
    // Switch on press, like a native segmented control.
    button.addEventListener("pointerdown", function () {
      setLang(button.getAttribute("data-set-lang"));
    });
    button.addEventListener("click", function () {
      setLang(button.getAttribute("data-set-lang"));
    });
  });
  syncLangButtons();
  updateClamps();
  window.addEventListener("load", updateClamps);

  // Navigation: the scroll-edge fade appears once content passes under the
  // controls (below the header image, if any); the icon and Get button move
  // into the bar once the product header is gone.
  var navbar = document.querySelector(".navbar");
  if (navbar) {
    var hero = document.querySelector(".hero");
    var header = document.querySelector(".product-actions") || document.querySelector("[data-large-title]");
    var onScroll = function () {
      var bar = navbar.offsetHeight;
      var edge = hero ? hero.offsetHeight - bar : 1;
      navbar.classList.toggle("scrolled", window.scrollY > edge);
      if (header) navbar.classList.toggle("compact", header.getBoundingClientRect().bottom < bar);
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onScroll);
    onScroll();
  }

  // Pull-down menus of the split buttons
  document.querySelectorAll("[data-menu]").forEach(function (split) {
    var toggle = split.querySelector(".split-toggle");
    var menu = split.querySelector(".menu");
    var setOpen = function (open) {
      if (split.classList.contains("open") === open) return;
      split.classList.toggle("open", open);
      toggle.setAttribute("aria-expanded", String(open));
    };
    toggle.addEventListener("click", function (event) {
      event.stopPropagation();
      setOpen(!split.classList.contains("open"));
      if (split.classList.contains("open") && event.detail === 0) {
        var first = menu.querySelector(".menu-item");
        if (first) first.focus();
      }
    });
    menu.addEventListener("click", function (event) {
      var item = event.target.closest(".menu-item");
      if (!item) return;
      setTimeout(function () {
        setOpen(false);
      }, item.hasAttribute("data-copy") ? 900 : 0);
    });
    document.addEventListener("click", function (event) {
      if (!split.contains(event.target)) setOpen(false);
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && split.classList.contains("open")) {
        setOpen(false);
        toggle.focus();
      }
    });
    window.addEventListener("scroll", function () {
      setOpen(false);
    }, { passive: true });
  });

  // Copy buttons
  var live = document.querySelector(".live");
  function legacyCopy(text) {
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    try {
      document.execCommand("copy");
    } catch (e) {}
    document.body.removeChild(area);
  }
  document.querySelectorAll("[data-copy]").forEach(function (button) {
    var timer;
    button.addEventListener("click", function () {
      var text = button.getAttribute("data-copy");
      var done = function () {
        button.classList.add("is-done");
        if (live) live.textContent = root.getAttribute("data-lang") === "ja" ? "コピーしました" : "Copied";
        clearTimeout(timer);
        timer = setTimeout(function () {
          button.classList.remove("is-done");
          if (live) live.textContent = "";
        }, 1800);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, function () {
          legacyCopy(text);
          done();
        });
      } else {
        legacyCopy(text);
        done();
      }
    });
  });

  // One request for all rows, including repeated packages in Latest Releases.
  var counters = document.querySelectorAll("[data-downloads]");
  if (counters.length) {
    fetch(new URL("debs/downloads.json", document.currentScript.src))
      .then(function (response) {
        if (response.ok) return response.json();
      })
      .then(function (counts) {
        if (!counts || typeof counts !== "object" || Array.isArray(counts)) return;
        counters.forEach(function (node) {
          var id = node.getAttribute("data-downloads");
          var count = Object.prototype.hasOwnProperty.call(counts, id) ? counts[id] : 0;
          if (!Number.isSafeInteger(count) || count < 0) return;
          node.textContent = count.toLocaleString(root.lang);
          node.parentElement.hidden = false;
        });
      })
      .catch(function () {}); // Keep the static page usable when the counter is offline.
  }
})();
