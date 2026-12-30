// Scan page: camera via BarcodeDetector when available, manual entry always.
// Only our own label format is accepted, and navigation is always to same-origin /s/<code>/.
(function () {
  "use strict";

  var CODE_RE = /^[PLI][A-Z2-7]{8}$/;
  var URL_CODE_RE = /\/s\/([PLI][A-Z2-7]{8})\/?(?:[?#].*)?$/;

  // Returns a valid label code from a bare code or a label URL, else null.
  // The URL's host is ignored on purpose: labels may carry HOARDWARE_BASE_URL.
  function parseScan(text) {
    if (typeof text !== "string") return null;
    var t = text.trim();
    if (CODE_RE.test(t.toUpperCase()) && t.indexOf("/") === -1) return t.toUpperCase();
    var m = URL_CODE_RE.exec(t);
    return m ? m[1] : null;
  }

  function scanPath(code) {
    return "/s/" + code + "/";
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { parseScan: parseScan, scanPath: scanPath };
  }
  if (typeof document === "undefined") return;

  var status = document.getElementById("scan-status");
  var form = document.getElementById("manual-form");
  var input = document.getElementById("manual-code");
  var error = document.getElementById("code-error");
  var toggle = document.getElementById("camera-toggle");
  var video = document.getElementById("preview");
  var stream = null;
  var timer = null;
  var generation = 0; // bumped on every stop so a late getUserMedia result is discarded

  function say(message) {
    status.textContent = message;
  }

  // One button: "idle", "starting" (spinner, presses ignored) or "on".
  function showToggle(state) {
    toggle.querySelectorAll("[data-state]").forEach(function (el) {
      el.hidden = el.getAttribute("data-state") !== state;
    });
    toggle.setAttribute("aria-busy", String(state === "starting"));
  }

  function go(code) {
    stopCamera();
    say("Opening " + code + "...");
    window.location.assign(scanPath(code));
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var code = parseScan(input.value);
    if (code) return go(code);
    error.querySelector("span").textContent = input.value.trim()
      ? "That is not a Hoardware code. Codes have 9 letters and numbers and start with P, L or I."
      : "Enter the code printed on the label.";
    error.hidden = false;
    input.setAttribute("aria-invalid", "true");
    input.focus();
  });

  function stopCamera() {
    generation++;
    if (timer) clearTimeout(timer);
    timer = null;
    if (stream) stream.getTracks().forEach(function (t) { t.stop(); });
    stream = null;
    video.srcObject = null;
    video.hidden = true;
    showToggle("idle");
  }

  if (!("BarcodeDetector" in window) || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    say("Camera scanning is not available here. Type the code or use your phone camera on the label.");
    return;
  }

  toggle.hidden = false;
  var detector = new window.BarcodeDetector({ formats: ["qr_code"] });

  function tick() {
    if (!stream) return;
    detector.detect(video).then(function (found) {
      for (var i = 0; i < found.length; i++) {
        var code = parseScan(found[i].rawValue);
        if (code) return go(code);
      }
      if (found.length) say("That QR code is not a Hoardware label.");
      timer = setTimeout(tick, 250);
    }).catch(function () {
      timer = setTimeout(tick, 500);
    });
  }

  // Camera is requested only here, on a user click.
  toggle.addEventListener("click", function () {
    if (toggle.getAttribute("aria-busy") === "true") return;
    if (stream) {
      stopCamera();
      say("Camera stopped.");
      return;
    }
    showToggle("starting");
    var mine = ++generation;
    navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false })
      .then(function (s) {
        if (mine !== generation) {
          s.getTracks().forEach(function (t) { t.stop(); });
          return Promise.reject(new Error("cancelled"));
        }
        stream = s;
        video.srcObject = s;
        video.hidden = false;
        return video.play();
      })
      .then(function () {
        if (mine !== generation) return;
        showToggle("on");
        say("Point the camera at a label.");
        tick();
      })
      .catch(function () {
        if (mine !== generation) return;
        stopCamera();
        say("The camera did not start. Allow camera access, or type the code below.");
      });
  });

  window.addEventListener("pagehide", stopCamera);
})();
