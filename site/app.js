(function () {
  var root = document.documentElement;

  // Language segmented control
  var langButtons = document.querySelectorAll("[data-set-lang]");
  function syncLangButtons() {
    var current = root.getAttribute("data-lang") || "en";
    langButtons.forEach(function (button) {
      button.setAttribute("aria-pressed", String(button.getAttribute("data-set-lang") === current));
    });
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
  function setLang(lang) {
    if (root.getAttribute("data-lang") === lang) return;
    root.setAttribute("data-lang", lang);
    root.lang = lang;
    try {
      localStorage.setItem("lang", lang);
    } catch (e) {}
    syncLangButtons();
  }
  syncLangButtons();

  // Navigation bar: material once content scrolls under it, inline title once the large title is gone.
  var navbar = document.querySelector(".navbar");
  if (navbar) {
    var onScroll = function () {
      navbar.classList.toggle("scrolled", window.scrollY > 1);
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    onScroll();
    var largeTitle = document.querySelector("[data-large-title]");
    if (largeTitle && "IntersectionObserver" in window) {
      new IntersectionObserver(
        function (entries) {
          navbar.classList.toggle("show-title", !entries[0].isIntersecting);
        },
        { rootMargin: "-" + navbar.offsetHeight + "px 0px 0px 0px" }
      ).observe(largeTitle);
    }
  }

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
})();
