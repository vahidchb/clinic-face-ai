/* clinic-face-ai — jQuery frontend.
   Upload -> POST /api/analyze (real gateway analysis, demo JSON without a
   key) -> render Glow Score, metrics, zones and treatment cards. Doctor
   toggles build the plan live; "ساخت عکس واقعی بعد" calls /api/simulate. */

$(function () {
  const INTENSITIES = ["خفیف", "ملایم", "محسوس"];
  // Marker positions (% of the photo box). Tuned for close-up front selfies:
  // the face fills most of the frame, so the lower markers sit higher than
  // before — jawline/chin used to land on the neck/shirt. Fixed % is still
  // approximate without face detection. 2026-12-05: markers 3 and 8 moved
  // inward (3: 70->63, 8: 30->36, y 50->53) — measured against MediaPipe
  // landmarks on 3 photos, the old values sat on/outside the face edge on
  // wider shots (test_woman face spans only 36-64% wide; outer eye 59-67%,
  // cheek apple 25-38%).
  const ZONE_POS = { 1: [50, 18], 2: [50, 34], 3: [63, 44], 4: [50, 48], 5: [62, 60], 6: [60, 70], 7: [50, 66], 8: [36, 53], 9: [50, 72], 10: [50, 78] };
  // Zone -> the treatment that belongs to it. The plan lists ALL 10 zones
  // (plus whole-face skin treatment), each with its own checkbox + intensity;
  // the model's suggestions only pre-check / pre-set the intensity.
  // `unit` is the amount unit the DOCTOR records for the zone (cc for
  // fillers, units for Botox); `unitFa` is its Persian label in the UI.
  // The AI never suggests the amount — the doctor types it, and it rides
  // on the treatment into /api/simulate. Skin treatment has no amount.
  const ZONE_TREATMENT = {
    1: { id: "forehead-botox", name: "بوتاکس پیشانی", unit: "units", unitFa: "یونیت" },
    2: { id: "frown-botox", name: "بوتاکس خط اخم", unit: "units", unitFa: "یونیت" },
    3: { id: "eyes-botox", name: "بوتاکس دور چشم", unit: "units", unitFa: "یونیت" },
    4: { id: "undereye-filler", name: "فیلر زیر چشم", unit: "cc", unitFa: "سی‌سی" },
    5: { id: "nasolabial-filler", name: "فیلر خط خنده", unit: "cc", unitFa: "سی‌سی" },
    6: { id: "marionette-filler", name: "فیلر خط غم", unit: "cc", unitFa: "سی‌سی" },
    7: { id: "lip-filler", name: "فیلر لب", unit: "cc", unitFa: "سی‌سی" },
    8: { id: "cheek-filler", name: "فیلر گونه", unit: "cc", unitFa: "سی‌سی" },
    9: { id: "jawline-filler", name: "فیلر خط فک", unit: "cc", unitFa: "سی‌سی" },
    10: { id: "chin-filler", name: "فیلر چانه", unit: "cc", unitFa: "سی‌سی" },
  };
  const SKIN_TREATMENT = { id: "skin-treatment", name: "درمان‌های جوانسازی پوست", unit: "", unitFa: "" };
  let analysis = null;
  let selectedZone = null;
  // Doctor-added points (11, 12, ...) — 2026-12-05. Treatment, intensity
  // and amount live in the custom row; the array only holds the point.
  let customZones = [];
  let nextCustomNum = 11;
  let addMode = false;
  // Declared up here (not further down) so showPhoto() can run synchronously
  // at startup — a let declared below its first use throws a TDZ error.
  let zoom = 1, panX = 0, panY = 0;
  let realAfter = false; // true once the image model returned a real after-photo
  let glowTimer = null; // the Glow counter interval — cleared on re-render
  let photoFile = null; // the uploaded File (the <input> is cleared on change
  // so the same file can be picked again — analyze/simulate read it here)

  // Escape model text before it goes into HTML: zone names, treatment names
  // and do_not_touch lines come from the model, and interpolating them raw
  // would let a stray "<" break the layout (or worse, inject markup).
  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  // Access token for the paid endpoints (server: APP_ACCESS_TOKEN).
  // Asked once, kept on this phone, sent as a header. When the server
  // has no token set this never appears.
  function authHeaders() {
    const token = localStorage.getItem("clinicAccessToken") || "";
    return token ? { "X-Access-Token": token } : {};
  }
  function askAccessToken() {
    const token = window.prompt("رمز دسترسی برنامه را وارد کنید:");
    if (token) localStorage.setItem("clinicAccessToken", token.trim());
    return !!token;
  }

  // `file` is the uploaded File (or null for the sample): analyze/simulate
  // shrink and send this, not the <input> (which is cleared on change).
  function showPhoto(src, file) {
    photoFile = file || null;
    $("#photoPreview").attr("src", src).prop("hidden", false);
    $("#photoBox").addClass("has-photo");
    $("#photoPlaceholder").hide();
    $("#analyzeBtn").prop("disabled", false);
    $("#uploadHint").text("عکس آماده است — «شروع تحلیل» را بزنید.");
    // Fresh photo = no analysis yet: full-width photo, hide old results
    // and zone markers so the new photo starts clean.
    $(".page").removeClass("split");
    $("#resultCard, #zonesCard, #treatmentsCard, #afterCard, #planCard").prop("hidden", true);
    $("#compareWrap").prop("hidden", true);
    $("#zoneMarkers").empty();
    analysis = null;
    realAfter = false;
    clearCustomZones();
  }

  $("#photoInput").on("change", function () {
    const file = this.files[0];
    if (!file) return;
    // Clear the input so picking the SAME file again still fires change.
    $(this).val("");
    const reader = new FileReader();
    reader.onload = (e) => showPhoto(e.target.result, file);
    reader.readAsDataURL(file);
  });

  // Sample photo: a generated fictional portrait (static/sample.jpg) in the
  // look of the beautiful woman from the SkinSync-style mockup — long wavy
  // dark hair, glamorous natural makeup — so the demo looks like a real
  // patient photo instead of a drawn figure. It is NOT SkinSync's own
  // screenshot (that photo is theirs and cannot ship); this is a new
  // fictional person with the same vibe. Loaded as a data URL so the
  // existing analyze/simulate flow (which expects data URLs) works unchanged.
  function loadSamplePhoto() {
    fetch("/static/sample.jpg").then((r) => {
      if (!r.ok) throw new Error("sample not found");
      return r.blob();
    }).then((b) => {
      const reader = new FileReader();
      reader.onload = (e) => showPhoto(e.target.result);
      reader.readAsDataURL(b);
    }).catch(() => {
      // No sample (or no server): leave the empty placeholder and let the
      // doctor pick a photo — never a broken-image icon or a dead page.
      $("#uploadHint").text("یک عکس انتخاب کنید.");
    });
  }
  $("#sampleBtn").on("click", function () {
    loadSamplePhoto();
  });
  // Show the sample by default when the app opens: the first thing a
  // customer sees is the woman's face, not an empty placeholder.
  loadSamplePhoto();

  // Phone selfies are several MB — shrink to max 1024px before upload so
  // the analysis does not crawl on a slow connection. Falls back to the
  // original file if anything goes wrong.
  function shrinkPhoto(file) {
    return new Promise((resolve) => {
      const reader = new FileReader();
      reader.onload = (e) => {
        const img = new Image();
        img.onload = () => {
          const scale = Math.min(1, 1024 / Math.max(img.width, img.height));
          if (scale === 1) { resolve(file); return; }
          const c = document.createElement("canvas");
          c.width = Math.round(img.width * scale);
          c.height = Math.round(img.height * scale);
          c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
          c.toBlob((b) => resolve(b || file), "image/jpeg", 0.85);
        };
        img.onerror = () => resolve(file);
        img.src = e.target.result;
      };
      reader.onerror = () => resolve(file);
      reader.readAsDataURL(file);
    });
  }

  $("#analyzeBtn").on("click", function () {
    const file = photoFile;
    // Guard against a stale reply: if the doctor picks another photo while
    // this analysis is in flight, the old result must NOT render onto the
    // new photo (it used to — same scores, wrong face).
    const srcAtStart = $("#photoPreview").attr("src");
    $("#scanLine").prop("hidden", false);
    $("#analyzeBtn").prop("disabled", true).text("در حال تحلیل…");
    $("#uploadHint").text("در حال ارسال عکس و تحلیل…");
    const send = (blob, name) => {
      const form = new FormData();
      form.append("file", blob, name);
      $.ajax({
        url: "/api/analyze", method: "POST", data: form,
        headers: authHeaders(),
        processData: false, contentType: false, timeout: 120000,
        success: (data) => {
          if ($("#photoPreview").attr("src") !== srcAtStart) return;
          if (data.error === "unauthorized") {
            $("#uploadHint").text(data.message || "رمز دسترسی لازم است.");
            if (askAccessToken()) $("#analyzeBtn").trigger("click");
            return;
          }
          // A gateway failure comes back as {"error": ...} with no scores.
          // Show the real error instead of rendering it as analysis —
          // otherwise the score counter runs forever (no target to stop at).
          if (data.error) {
            $("#uploadHint").text(data.message || data.error);
            return;
          }
          render(data);
        },
        error: (xhr, status) => $("#uploadHint").text(
          status === "timeout"
            ? "خیلی طول کشید — اینترنت یا درگاه کند است؛ دوباره امتحان کنید."
            : "تحلیل انجام نشد — دوباره امتحان کنید."
        ),
        complete: () => {
          $("#scanLine").prop("hidden", true);
          $("#analyzeBtn").prop("disabled", false).text("شروع تحلیل");
        },
      });
    };
    if (file) {
      shrinkPhoto(file).then((blob) => send(blob, "photo.jpg"));
    } else {
      // No upload: send the preview (sample drawing) as a real image file,
      // so the gateway analyzes it instead of falling back to demo data.
      const src = $("#photoPreview").attr("src");
      if (src) send(dataUrlToBlob(src), "photo.png");
      else send(new Blob(["demo"], { type: "text/plain" }), "demo.txt");
    }
  });

  function dataUrlToBlob(dataUrl) {
    const parts = dataUrl.split(",");
    const mime = parts[0].match(/:(.*?);/)[1];
    const bin = atob(parts[1]);
    const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return new Blob([arr], { type: mime });
  }

  function selectedTreatments() {
    const list = [];
    $(".treatment").each(function () {
      if (!$(this).find(".doctor-check").is(":checked")) return;
      if (!$(this).data("id")) return; // custom row without a treatment chosen yet
      const item = {
        id: $(this).data("id"),
        intensity: $(this).find(".intensity button.active").text(),
      };
      // The doctor's recorded amount (optional): Persian digits normalized,
      // sent as "<number><unit>" ("2cc", "20units") for the prompt.
      const raw = ($(this).find(".amount-input").val() || "").trim()
        .replace(/[۰-۹]/g, (d) => "۰۱۲۳۴۵۶۷۸۹".indexOf(d))
        .replace(/[٠-٩]/g, (d) => "٠١٢٣٤٥٦٧٨٩".indexOf(d));
      const num = parseFloat(raw);
      const unit = $(this).data("unit") || "";
      if (!isNaN(num) && num > 0 && unit) item.amount = num + unit;
      // Doctor-added point: send where it sits on the photo (x/y %),
      // so the simulate prompt can place the treatment there.
      if ($(this).hasClass("custom-treatment")) {
        const point = customZones.find((z) => z.n === Number($(this).data("zone")));
        if (point) { item.x = point.x; item.y = point.y; item.point = point.n; }
      }
      list.push(item);
    });
    return list;
  }

  // The old demo filter preview is gone (2026-12-05): the compare shows
  // ONLY a real after-photo, so there is nothing to preview before simulate.
  // updatePlan no longer calls anything here.

  // Real after-photo: POST /api/simulate with the photo + doctor's plan.
  $("#simulateBtn").on("click", function () {
    const selected = selectedTreatments();
    if (selected.length === 0) {
      $("#simulateStatus").text("اول حداقل یک درمان را انتخاب کنید.");
      return;
    }
    const src = $("#photoPreview").attr("src");
    if (!src) return;
    const btn = $(this);
    btn.prop("disabled", true).text("در حال ساخت عکس بعد…");
    $("#simulateStatus").text("در حال ساخت عکس واقعی… چند ثانیه طول می‌کشد.");
    const sendSimulate = (blob, name) => {
      const form = new FormData();
      form.append("file", blob, name);
      form.append("treatments", JSON.stringify(selected));
      $.ajax({
        url: "/api/simulate", method: "POST", data: form,
        headers: authHeaders(),
        processData: false, contentType: false, timeout: 180000,
        success: (data) => {
          // Same stale guard as analyze: a changed photo drops the reply.
          if ($("#photoPreview").attr("src") !== src) return;
          if (data.error === "unauthorized") {
            $("#simulateStatus").text(data.message || "رمز دسترسی لازم است.");
            if (askAccessToken()) $("#simulateBtn").trigger("click");
            return;
          }
          if (data.error) {
            $("#simulateStatus").text(data.message || data.error);
            return;
          }
          realAfter = true;
          // The compare appears only now that a real after-photo exists.
          $("#compareWrap").prop("hidden", false);
          $("#afterImg").attr("src", data.image).css("filter", "none");
          $("#simulateStatus").text("عکس واقعی ساخته شد — " + (data.disclaimer || ""));
          setCompare(50);
          markCompareBtn("#compareSplitBtn");
          // Bring the result to the doctor: scroll the compare into view.
          $("#afterCard")[0].scrollIntoView({ behavior: "smooth", block: "start" });
        },
        error: (xhr, status) => $("#simulateStatus").text(
          status === "timeout"
            ? "ساخت عکس خیلی طول کشید — دوباره امتحان کنید."
            : "ساخت عکس انجام نشد — دوباره امتحان کنید."
        ),
        complete: () => btn.prop("disabled", false).text("ساخت عکس واقعی «بعد»"),
      });
    };
    const file = photoFile;
    if (file) shrinkPhoto(file).then((blob) => sendSimulate(blob, "photo.jpg"));
    else sendSimulate(dataUrlToBlob(src), "photo.png");
  });

  function applyZoom() {
    $("#zoomSlider").val(zoom);
    $("#zoomLabel").text(`زوم: ${zoom.toLocaleString("fa-IR")}×`);
    $("#compareBox").toggleClass("zoomed", zoom > 1);
    $("#compareBox img, #compareBox .before-wrap").css(
      "transform", `translate(${panX}px, ${panY}px) scale(${zoom})`
    );
  }

  // Before/after slider: value 100 = only "before" visible, 0 = only "after".
  // The compare box is dir="ltr" so the slider is never flipped by RTL.
  function setCompare(v) {
    const val = Math.max(0, Math.min(100, Number(v) || 0));
    $("#compareSlider").val(val);
    $("#beforeWrap").css("clip-path", `inset(0 ${100 - val}% 0 0)`);
    // The divider handle rides on the clip edge (dir=ltr: before occupies
    // the left val% of the box).
    $("#compareDivider").css("left", val + "%");
  }
  // Segmented compare control: the active button is the dark pill.
  function markCompareBtn(btn) {
    $("#compareBeforeBtn, #compareSplitBtn, #compareAfterBtn").removeClass("active");
    if (btn) $(btn).addClass("active");
  }
  $("#compareSlider").on("input", function () { markCompareBtn(null); setCompare(this.value); });
  $("#compareBeforeBtn").on("click", function () { markCompareBtn(this); setCompare(100); });
  $("#compareSplitBtn").on("click", function () { markCompareBtn(this); setCompare(50); });
  $("#compareAfterBtn").on("click", function () { markCompareBtn(this); setCompare(0); });
  $("#zoomIn").on("click", () => { zoom = Math.min(3, zoom + 0.5); applyZoom(); });
  $("#zoomOut").on("click", () => { zoom = Math.max(1, zoom - 0.5); if (zoom === 1) { panX = 0; panY = 0; } applyZoom(); });
  $("#zoomSlider").on("input", function () { zoom = Number(this.value); if (zoom === 1) { panX = 0; panY = 0; } applyZoom(); });
  $("#zoomReset").on("click", () => { zoom = 1; panX = 0; panY = 0; applyZoom(); });
  // Drag to pan while zoomed.
  let dragging = false, startX = 0, startY = 0;
  $("#compareBox").on("mousedown touchstart", function (e) {
    if (zoom <= 1) return;
    dragging = true;
    const p = e.originalEvent.touches ? e.originalEvent.touches[0] : e;
    startX = p.clientX - panX; startY = p.clientY - panY;
  });
  $(document).on("mousemove touchmove", function (e) {
    if (!dragging) return;
    // Stop the page itself from scrolling while the doctor pans the photo.
    if (e.type === "touchmove") e.preventDefault();
    const p = e.originalEvent.touches ? e.originalEvent.touches[0] : e;
    panX = p.clientX - startX; panY = p.clientY - startY;
    applyZoom();
  });
  $(document).on("mouseup touchend", () => { dragging = false; });

  function render(data) {
    analysis = data;
    realAfter = false;
    // Analysis arrived: split the page — photo right, text/doctor left.
    $(".page").addClass("split");
    // The badge used to always say "demo data" even for a real gateway
    // analysis — show the truth: green "real analysis" when demo is false.
    const badge = $("#analysisBadge");
    if (data.demo) {
      badge.removeClass("real-badge").text("داده‌ی نمایشی — تحلیل واقعی بعد از اتصال درگاه");
    } else {
      badge.addClass("real-badge").text("تحلیل واقعی — با درگاه هرموز");
    }
    // The compare stays hidden until a real after-photo exists (2026-12-05):
    // the button below is reachable, the slider is not shown yet.
    $("#resultCard, #zonesCard, #treatmentsCard, #planCard, #afterCard").prop("hidden", false);
    $("#compareWrap").prop("hidden", true);
    $("#uploadHint").text("تحلیل انجام شد — نتیجه را ببینید.");
    const src = $("#photoPreview").attr("src");
    if (src) { $("#afterImg, #beforeImg").attr("src", src); $("#afterImg").css("filter", ""); }
    $("#simulateStatus").text(
      "هنوز عکس بعد ساخته نشده است. " +
      (data.image_cost_note || "هر عکس واقعی با مدل پرو حدود ۰٫۱۳ تا ۰٫۲۵ دلار هزینه دارد.")
    );
    applyZoom();

    // Quality + agreement note: photo problems and run-to-run disagreement
    // are shown plainly instead of hidden behind the score.
    const notes = [];
    if (data.photo_quality && data.photo_quality.note) {
      notes.push(data.photo_quality.ok ? "کیفیت عکس: " + data.photo_quality.note
        : "⚠ کیفیت عکس: " + data.photo_quality.note);
    }
    if (data.agreement_note) notes.push("⚠ " + data.agreement_note);
    if (data.hydration_note) notes.push(data.hydration_note);
    if (notes.length) $("#qualityNote").prop("hidden", false).text(notes.join(" "));
    else $("#qualityNote").prop("hidden", true);

    // Overall clinical impression (the doctor's-eye first look).
    if (data.overall_impression) {
      $("#overallImpression").prop("hidden", false).text(data.overall_impression);
    } else {
      $("#overallImpression").prop("hidden", true);
    }

    // Glow Score ring, animated count. Clamp 0-100 so a bad value can
    // never send the counter running forever. Clear the previous timer
    // first — re-analyzing used to leave two counters fighting over the
    // same ring, so the number flickered between two targets.
    let n = 0;
    const target = Math.max(0, Math.min(100, Number(data.glow_score) || 0));
    const ring = $("#glowRing");
    if (glowTimer) clearInterval(glowTimer);
    glowTimer = setInterval(() => {
      n += 2;
      if (n >= target) { n = target; clearInterval(glowTimer); glowTimer = null; }
      $("#glowScore").text(n);
      ring.css("--p", n);
    }, 24);

    $("#metrics").empty();
    (data.metrics || []).forEach((m) => {
      const v = (m.value == null ? 0 : m.value);
      $("#metrics").append(
        `<div class="metric"><span>${esc(m.label)}</span>` +
        `<span class="bar"><i style="width:${v}%"></i></span>` +
        `<b>${v}٪</b></div>`
      );
    });

    $("#zoneChips").empty(); $("#zoneMarkers").empty();
    (data.zones || []).forEach((z) => {
      $("#zoneChips").append(`<button class="chip" data-id="${z.id}" type="button">${esc(z.name)}</button>`);
      const [left, top] = ZONE_POS[z.id] || [50, 50];
      $("#zoneMarkers").append(
        `<span class="zone-dot" data-id="${z.id}" style="left:${left}%; top:${top}%">${z.id}</span>`
      );
    });
    // Re-analysis wipes the markers above — put the doctor's own points back.
    renderCustomMarkers();
    if ((data.zones || []).length) selectZone(data.zones[0].id);
    else $("#zoneNote").text("");

    buildTreatments(data);
    // What NOT to touch — the doctor's restraint, shown under the plan.
    if (data.do_not_touch && data.do_not_touch.length) {
      $("#doNotTouchList").empty();
      data.do_not_touch.forEach((item) => $("#doNotTouchList").append(`<li>${esc(item)}</li>`));
      $("#doNotTouch").prop("hidden", false);
    } else {
      $("#doNotTouch").prop("hidden", true);
    }
    updatePlan();
  }

  // Plan = ALL 10 zones, each with its own checkbox + 3 intensities, plus
  // the whole-face skin treatment as an extra row. The model's suggestions
  // only pre-check the box, set the intensity and carry the priority badge;
  // the doctor can check any zone and the simulate uses the full selection.
  function buildTreatments(data) {
    const suggested = {};
    (data.treatments || []).forEach((t) => { suggested[t.id] = t; });
    const rows = [];
    (data.zones || []).forEach((z) => {
      const def = ZONE_TREATMENT[z.id];
      if (!def) return;
      const s = suggested[def.id];
      rows.push({
        zoneId: z.id, zoneName: z.name || "", zoneValue: z.value,
        id: def.id, name: def.name, unit: def.unit, unitFa: def.unitFa,
        priority: s ? (s.priority || null) : null,
        intensity: (s && INTENSITIES.includes(s.intensity)) ? s.intensity : "محسوس",
        checked: !!s,
      });
    });
    // Whole-face skin treatment: its own row, ordered by model priority.
    const skin = suggested[SKIN_TREATMENT.id];
    rows.push({
      zoneId: null, zoneName: "کل صورت", zoneValue: null,
      id: SKIN_TREATMENT.id, name: SKIN_TREATMENT.name,
      unit: SKIN_TREATMENT.unit, unitFa: SKIN_TREATMENT.unitFa,
      priority: skin ? (skin.priority || null) : null,
      intensity: (skin && INTENSITIES.includes(skin.intensity)) ? skin.intensity : "محسوس",
      checked: !!skin,
    });
    // Suggested first, in the model's priority order; the rest in zone order.
    rows.sort((a, b) => {
      const pa = a.priority == null ? 99 : a.priority;
      const pb = b.priority == null ? 99 : b.priority;
      if (pa !== pb) return pa - pb;
      const za = a.zoneId == null ? 99 : a.zoneId;
      const zb = b.zoneId == null ? 99 : b.zoneId;
      return za - zb;
    });
    $("#treatments").empty();
    rows.forEach((r) => {
      const buttons = INTENSITIES.map((label) =>
        `<button type="button" data-intensity="${label}" class="${label === r.intensity ? "active" : ""}">${label}</button>`
      ).join("");
      const badge = r.priority != null ? `<span class="priority-badge">اولویت ${r.priority}</span>` : "";
      const sub = r.zoneId != null
        ? `<div class="treatment-zone">ناحیه: ${esc(r.zoneName)}${r.zoneValue != null ? " — " + r.zoneValue + "٪" : ""}</div>`
        : `<div class="treatment-zone">ناحیه: کل صورت</div>`;
      // The doctor's amount for this zone (optional): a number + the unit
      // (cc for fillers, یونیت for Botox). Empty = intensity only.
      const amount = r.unit
        ? `<div class="amount"><label>مقدار پزشک: <input type="text" class="amount-input" inputmode="decimal" placeholder="مثلاً 2" autocomplete="off"> <span class="amount-unit">${esc(r.unitFa)}</span></label></div>`
        : "";
      $("#treatments").append(
        `<div class="treatment" data-id="${r.id}" data-zone="${r.zoneId == null ? "" : r.zoneId}" data-priority="${r.priority == null ? "" : r.priority}" data-unit="${r.unit || ""}">
          <div class="treatment-head"><h3>${esc(r.name)}</h3>${badge}</div>
          ${sub}
          <div class="intensity">${buttons}</div>
          ${amount}
          <label class="doctor-toggle"><input type="checkbox" class="doctor-check"${r.checked ? " checked" : ""}> انتخاب پزشک</label>
        </div>`
      );
    });
  }

  // Clicking a zone marker/chip selects that zone's plan row: check it,
  // scroll it into view and highlight it so the doctor sees the link.
  function focusPlanRow(zoneId) {
    const row = $(`.treatment[data-zone="${zoneId}"]`);
    if (!row.length) return;
    if (!row.find(".doctor-check").is(":checked")) {
      row.find(".doctor-check").prop("checked", true);
    }
    updatePlan();
    row[0].scrollIntoView({ behavior: "smooth", block: "center" });
    $(".treatment").removeClass("highlight");
    row.addClass("highlight");
    clearTimeout(window._planHighlightTimer);
    window._planHighlightTimer = setTimeout(() => row.removeClass("highlight"), 3000);
  }

  function selectZone(id) {
    selectedZone = id;
    $(".chip, .zone-dot").removeClass("active");
    $(`.chip[data-id="${id}"], .zone-dot[data-id="${id}"]`).addClass("active");
    // Compare numerically: the backend coerces ids to int, but a stale or
    // demo payload may still carry "3" as a string — "3" === 3 is false.
    const z = ((analysis && analysis.zones) || []).find((item) => Number(item.id) === Number(id));
    if (!z) { $("#zoneNote").text(""); return; }
    const head = (z.name || "") + (z.value != null ? ": " + z.value + "٪" : "");
    $("#zoneNote").text(z.note ? (head ? head + " — " + z.note : z.note) : head);
  }

  // ---- Doctor-added points (11, 12, ...) — 2026-12-05 ----
  // The doctor can add a point the analysis did not list: arm add-mode,
  // click the photo, then pick the treatment + intensity + amount for the
  // new point. Custom rows reuse the .treatment structure, so
  // selectedTreatments() and the plan list pick them up like the 10
  // analysis rows — the simulate prompt cannot tell them apart.
  function customTreatmentOptions() {
    const opts = ['<option value="">— انتخاب درمان —</option>'];
    Object.values(ZONE_TREATMENT).forEach((t) => {
      opts.push(`<option value="${t.id}">${esc(t.name)} (${esc(t.unitFa)})</option>`);
    });
    opts.push(`<option value="${SKIN_TREATMENT.id}">${esc(SKIN_TREATMENT.name)}</option>`);
    return opts.join("");
  }

  function renderCustomMarkers() {
    $("#zoneMarkers .custom-dot").remove();
    customZones.forEach((z) => {
      $("#zoneMarkers").append(
        `<span class="zone-dot custom-dot" data-custom="${z.n}" style="left:${z.x}%; top:${z.y}%">${z.n}</span>`
      );
    });
  }

  function customRowHtml(z) {
    const buttons = INTENSITIES.map((label) =>
      `<button type="button" data-intensity="${label}" class="${label === "محسوس" ? "active" : ""}">${label}</button>`
    ).join("");
    return `<div class="treatment custom-treatment" data-id="" data-zone="${z.n}" data-unit="">
      <div class="treatment-head"><h3>نقطه‌ی ${z.n} — درمان را انتخاب کنید</h3><button class="btn btn-ghost custom-delete" type="button" data-custom="${z.n}">✕ حذف</button></div>
      <div class="treatment-zone">ناحیه: نقطه‌ی ${z.n} روی عکس</div>
      <select class="custom-select" data-custom="${z.n}">${customTreatmentOptions()}</select>
      <div class="intensity">${buttons}</div>
      <div class="amount" hidden><label>مقدار پزشک: <input type="text" class="amount-input" inputmode="decimal" placeholder="مثلاً 2" autocomplete="off"> <span class="amount-unit"></span></label></div>
      <label class="doctor-toggle"><input type="checkbox" class="doctor-check"> انتخاب پزشک</label>
    </div>`;
  }

  function focusCustomRow(n) {
    const row = $(`.custom-treatment[data-zone="${n}"]`);
    if (!row.length) return;
    row[0].scrollIntoView({ behavior: "smooth", block: "center" });
    $(".treatment").removeClass("highlight");
    row.addClass("highlight");
    clearTimeout(window._planHighlightTimer);
    window._planHighlightTimer = setTimeout(() => row.removeClass("highlight"), 3000);
  }

  function clearCustomZones() {
    customZones = [];
    nextCustomNum = 11;
    addMode = false;
    $("#zoneMarkers .custom-dot").remove();
    $("#customZoneRows").empty();
    $("#photoBox").removeClass("adding");
    $("#addPointHint").prop("hidden", true);
    $("#addPointBtn").removeClass("active").text("+ افزودن نقطه روی عکس");
  }

  $("#addPointBtn").on("click", function () {
    addMode = !addMode;
    $(this).toggleClass("active", addMode);
    $(this).text(addMode ? "لغو افزودن نقطه" : "+ افزودن نقطه روی عکس");
    $("#photoBox").toggleClass("adding", addMode);
    $("#addPointHint").prop("hidden", !addMode);
  });

  // Click on the photo while add-mode is armed = place a new point.
  // A click on an existing marker is not a new point (the marker's own
  // handler runs instead).
  $("#photoBox").on("click", function (e) {
    if (!addMode) return;
    if ($(e.target).closest(".zone-dot").length) return;
    const rect = this.getBoundingClientRect();
    const x = Math.max(0, Math.min(100, ((e.clientX - rect.left) / rect.width) * 100));
    const y = Math.max(0, Math.min(100, ((e.clientY - rect.top) / rect.height) * 100));
    const z = { n: nextCustomNum++, x: +x.toFixed(1), y: +y.toFixed(1) };
    customZones.push(z);
    $("#zoneMarkers").append(
      `<span class="zone-dot custom-dot" data-custom="${z.n}" style="left:${z.x}%; top:${z.y}%">${z.n}</span>`
    );
    $("#customZoneRows").append(customRowHtml(z));
    focusCustomRow(z.n);
  });

  // Picking the treatment wires the row into the plan: data-id/data-unit
  // are what selectedTreatments() reads, the amount box appears only when
  // the treatment has a unit, and the row auto-checks.
  $(document).on("change", ".custom-select", function () {
    const n = $(this).data("custom");
    const row = $(`.custom-treatment[data-zone="${n}"]`);
    const id = $(this).val();
    const def = Object.values(ZONE_TREATMENT).find((t) => t.id === id)
      || (id === SKIN_TREATMENT.id ? SKIN_TREATMENT : null);
    row.attr("data-id", id || "");
    row.attr("data-unit", def ? def.unit : "");
    row.find("h3").text(`نقطه‌ی ${n} — ${def ? def.name : "درمان را انتخاب کنید"}`);
    const amount = row.find(".amount");
    if (def && def.unit) {
      amount.prop("hidden", false);
      amount.find(".amount-unit").text(def.unitFa);
    } else {
      amount.prop("hidden", true);
      amount.find(".amount-input").val("");
    }
    if (def) {
      row.find(".doctor-check").prop("checked", true);
      updatePlan();
    }
  });

  $(document).on("click", ".custom-delete", function () {
    const n = $(this).data("custom");
    customZones = customZones.filter((z) => z.n !== n);
    $(`.custom-dot[data-custom="${n}"]`).remove();
    $(`.custom-treatment[data-zone="${n}"]`).remove();
    updatePlan();
  });

  $(document).on("click", ".custom-dot", function () {
    const n = Number($(this).data("custom"));
    $(".chip, .zone-dot").removeClass("active");
    $(this).addClass("active");
    const row = $(`.custom-treatment[data-zone="${n}"]`);
    $("#zoneNote").text(row.length ? row.find("h3").text() : "");
    focusCustomRow(n);
  });

  $(document).on("click", ".chip, .zone-dot", function () {
    if ($(this).hasClass("custom-dot")) return; // handled by the .custom-dot handler above
    const id = Number($(this).data("id"));
    selectZone(id);
    focusPlanRow(id);
  });

  $(document).on("click", ".intensity button", function () {
    $(this).siblings().removeClass("active");
    $(this).addClass("active");
    updatePlan();
  });

  $(document).on("change", ".doctor-check", updatePlan);

  function updatePlan() {
    let count = 0;
    $("#planList").empty();
    $(".treatment").each(function () {
      const checked = $(this).find(".doctor-check").is(":checked");
      if (!checked) return;
      count += 1;
      const name = $(this).find("h3").text();
      const intensity = $(this).find(".intensity button.active").text();
      const priority = $(this).data("priority");
      $("#planList").append(`<li>${esc(name)} — شدت ${esc(intensity)}${priority ? " — اولویت " + priority : ""}</li>`);
    });
    $("#planSummary").text(
      count === 0 ? "هنوز درمانی انتخاب نشده است." : `${count} درمان انتخاب شده است.`
    );
  }
});


/* PWA (2026-12-19): installable web app for iPhone/Android.
   The service worker caches only the app shell; /api/* always goes live,
   so patient photos and Hormouz results are never cached. */
(function () {
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js").catch(function () {
        /* PWA is an enhancement — the page works without it too. */
      });
    });
  }

  var deferredInstall = null;
  var card = document.getElementById("installCard");
  var btn = document.getElementById("installBtn");
  var hint = document.getElementById("installHint");
  if (!card) return;

  var isStandalone =
    window.matchMedia("(display-mode: standalone)").matches ||
    window.navigator.standalone === true;
  if (isStandalone) return;

  var ua = window.navigator.userAgent || "";
  var isIOS = /iphone|ipad|ipod/i.test(ua);
  var isSafari = /safari/i.test(ua) && !/crios|fxios|chrome/i.test(ua);

  if (isIOS && isSafari) {
    // iOS has no install prompt: teach Add to Home Screen instead.
    if (hint) {
      hint.textContent =
        "برای نصب روی آیفون: دکمه Share را بزنید، بعد Add to Home Screen را انتخاب کنید تا مثل یک اپ روی صفحه اصلی بیاید.";
    }
    card.hidden = false;
  }

  window.addEventListener("beforeinstallprompt", function (event) {
    event.preventDefault();
    deferredInstall = event;
    if (btn) btn.hidden = false;
    card.hidden = false;
  });

  if (btn) {
    btn.addEventListener("click", function () {
      if (!deferredInstall) return;
      deferredInstall.prompt();
      deferredInstall.userChoice.then(function () {
        deferredInstall = null;
        card.hidden = true;
      });
    });
  }

  window.addEventListener("appinstalled", function () {
    deferredInstall = null;
    card.hidden = true;
  });
})();
