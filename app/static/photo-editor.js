/* Item photo editor: drag-and-drop reordering + click-to-enlarge lightbox.
   Re-initialises itself whenever HTMX swaps the #photo-grid (upload/delete). */
(function () {
  "use strict";

  // ---------- lightbox ----------
  var lb = document.getElementById("lightbox"),
      lbImg = document.getElementById("lb-img"),
      lbCount = document.getElementById("lb-count");
  var shots = [], idx = 0;

  function show(i) {
    if (!shots.length) return;
    idx = (i + shots.length) % shots.length;
    lbImg.src = shots[idx];
    lbCount.textContent = (idx + 1) + " / " + shots.length;
  }
  function openAt(src) {
    var grid = document.getElementById("photo-sortable");
    if (!grid) return;
    shots = Array.prototype.map.call(grid.querySelectorAll("img"), function (im) { return im.src; });
    var start = Math.max(0, shots.indexOf(src));
    show(start);
    lb.classList.add("open");
  }
  function close() { lb.classList.remove("open"); }

  if (lb) {
    document.getElementById("lb-close").addEventListener("click", close);
    document.getElementById("lb-prev").addEventListener("click", function (e) { e.stopPropagation(); show(idx - 1); });
    document.getElementById("lb-next").addEventListener("click", function (e) { e.stopPropagation(); show(idx + 1); });
    lb.addEventListener("click", function (e) { if (e.target === lb) close(); });
    document.addEventListener("keydown", function (e) {
      if (!lb.classList.contains("open")) return;
      if (e.key === "Escape") close();
      else if (e.key === "ArrowLeft") show(idx - 1);
      else if (e.key === "ArrowRight") show(idx + 1);
    });
  }

  // ---------- drag-and-drop reorder ----------
  var dragEl = null;

  function saveOrder(grid) {
    var ids = Array.prototype.map.call(grid.querySelectorAll(".photo-card"),
      function (c) { return c.getAttribute("data-id"); });
    var body = new URLSearchParams();
    body.set("order", ids.join(","));
    fetch("/items/" + grid.getAttribute("data-item") + "/photos/order", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded", "HX-Request": "true" },
      body: body.toString(),
    }).then(function (r) { return r.text(); }).then(function (html) {
      document.getElementById("photo-grid").innerHTML = html;
      init();  // re-bind on the fresh markup (cover badge moved, etc.)
    });
  }

  function init() {
    var grid = document.getElementById("photo-sortable");
    if (!grid) return;

    grid.querySelectorAll(".photo-card").forEach(function (card) {
      card.addEventListener("dragstart", function () {
        dragEl = card; setTimeout(function () { card.classList.add("dragging"); }, 0);
      });
      card.addEventListener("dragend", function () {
        card.classList.remove("dragging");
        if (dragEl) { dragEl = null; saveOrder(grid); }
      });
      card.addEventListener("dragover", function (e) {
        e.preventDefault();
        if (!dragEl || card === dragEl) return;
        var box = card.getBoundingClientRect();
        var midY = box.top + box.height / 2, midX = box.left + box.width / 2;
        var before = e.clientY < midY - 1 ||
          (Math.abs(e.clientY - midY) <= box.height / 2 && e.clientX < midX);
        grid.insertBefore(dragEl, before ? card : card.nextSibling);
      });

      // click image (not the delete button) to open the lightbox
      var img = card.querySelector("img");
      if (img) img.addEventListener("click", function () { openAt(img.src); });
    });
  }

  init();
  // HTMX swaps #photo-grid on upload/delete/reorder — rebind afterwards.
  document.body.addEventListener("htmx:afterSwap", function (e) {
    if (e.target && e.target.id === "photo-grid") init();
  });
})();
