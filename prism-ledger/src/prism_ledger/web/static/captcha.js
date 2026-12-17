// Cloudflare Turnstile on the sign-in, sign-up and reset pages, only when the server turned it on.
// (No inline scripts are allowed, so this file adds the widget's script element.)
(function () {
  "use strict";
  var body = document.body;
  var boxes = document.querySelectorAll(".captcha");
  if (!body || body.dataset.captcha !== "on") {
    for (var i = 0; i < boxes.length; i++) boxes[i].hidden = true;
    return;
  }
  var script = document.createElement("script");
  script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js";
  script.async = true;
  script.defer = true;
  document.head.appendChild(script);
})();
